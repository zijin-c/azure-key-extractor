"""Administrator-only snapshots: three nonempty task runs per user.

JSON files are independent of personal history. Deleted/expired rows are small
persistent tombstones so late callbacks and recovery cannot recreate files.
"""
import json
import os
import re
import sqlite3
import tempfile
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from modules import batch_manager

_LOCK = threading.RLock()
LIMIT = 3


def _root():
    return Path(batch_manager._QUEUE_FILE).parent / "admin_backups"


@contextmanager
def _index():
    root = _root()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = root / "index.sqlite3"
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        os.chmod(path, 0o600)
        conn.execute("""CREATE TABLE IF NOT EXISTS backups (
            sequence INTEGER PRIMARY KEY AUTOINCREMENT,
            id TEXT UNIQUE NOT NULL, user_id INTEGER NOT NULL,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            status TEXT NOT NULL, total INTEGER NOT NULL DEFAULT 0,
            succeeded INTEGER NOT NULL DEFAULT 0, deleted INTEGER NOT NULL DEFAULT 0
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS backups_user ON backups(user_id, sequence)")
        conn.commit()
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
    finally:
        conn.close()


def _identity(task):
    user_id = task.get("user_id")
    if type(user_id) is not int or user_id <= 0 or task.get("sid") != f"user_{user_id}":
        raise ValueError("Invalid backup owner")
    task_id = task.get("task_id", "")
    # Legacy queues used the session ID; their creation time makes recovery stable.
    backup_id = (task_id if re.fullmatch(r"[0-9a-f]{32}", task_id or "") else
                 uuid.uuid5(uuid.NAMESPACE_URL, f"azure-task:{user_id}:{task_id}:{task['created_at']}").hex)
    return user_id, backup_id


def _file(user_id, backup_id):
    return _root() / f"user_{user_id}" / f"{backup_id}.json"


def _load(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def _write(path, document):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix=".backup-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(document, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _merge(rows, incoming):
    merged = {}
    for row in [*rows, *incoming]:
        identity = (row.get("email", "").strip().lower(), row.get("password", ""))
        previous = merged.get(identity, {})
        keys = dict(previous.get("keys") or {})
        keys.update({k: v for k, v in (row.get("keys") or {}).items() if v})
        item = {**previous, **row, "keys": keys}
        item["success"] = bool(any(keys.values()) or row.get("success"))
        for name in ("totp_secret", "ts"):
            item[name] = row.get(name) or previous.get(name) or ""
        merged[identity] = item
    return list(merged.values())


def save_task(task, result=None):
    """Checkpoint a result, or reconcile all persisted queue results on recovery."""
    user_id, backup_id = _identity(task)
    with _LOCK, _index() as conn:
        metadata = conn.execute("SELECT * FROM backups WHERE id=?", (backup_id,)).fetchone()
        if metadata and (metadata["deleted"] or metadata["user_id"] != user_id):
            return
        path = _file(user_id, backup_id)
        document = _load(path) or {"results": task.get("completed_results", [])}
        incoming = [result] if result is not None else task.get("completed_results", [])
        rows = _merge(document["results"], incoming)
        if not rows:
            return  # A start attempt without any extraction data is not a backup.
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        status = task.get("status", "running")
        conn.execute("""INSERT INTO backups(id,user_id,created_at,updated_at,status,total,succeeded)
            VALUES(?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
            updated_at=excluded.updated_at,status=excluded.status,total=excluded.total,succeeded=excluded.succeeded""",
            (backup_id, user_id, task["created_at"], now, status, len(rows), sum(bool(r["success"]) for r in rows)))
        # Publish the new file before pruning; a failed checkpoint must leave
        # the previous three backup files intact.
        _write(path, {"user_id": user_id, "task_id": backup_id, "created_at": task["created_at"],
                      "updated_at": now, "status": status, "results": rows})
        # Count deleted entries too: deleting a recent run must not bring an older run back.
        cutoff = conn.execute("SELECT sequence FROM backups WHERE user_id=? ORDER BY sequence DESC LIMIT 1 OFFSET ?",
                              (user_id, LIMIT - 1)).fetchone()
        if cutoff:
            for row in conn.execute("SELECT id FROM backups WHERE user_id=? AND deleted=0 AND sequence<?",
                                    (user_id,cutoff["sequence"])).fetchall():
                _file(user_id, row["id"]).unlink(missing_ok=True)
                conn.execute("UPDATE backups SET deleted=1 WHERE id=?", (row["id"],))


def finish_task(task, status):
    user_id, backup_id = _identity(task)
    with _LOCK, _index() as conn:
        row = conn.execute("SELECT * FROM backups WHERE id=? AND user_id=? AND deleted=0", (backup_id,user_id)).fetchone()
        if not row:
            return
        document = _load(_file(user_id, backup_id))
        if document is None:
            return
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        document.update(status=status, updated_at=now)
        _write(_file(user_id, backup_id), document)
        conn.execute("UPDATE backups SET status=?,updated_at=? WHERE id=?", (status,now,backup_id))


def list_backups(user_id):
    with _LOCK, _index() as conn:
        rows = conn.execute("""SELECT id,created_at,updated_at,status,total,succeeded
            FROM backups WHERE user_id=? AND deleted=0 ORDER BY sequence DESC LIMIT ?""", (user_id,LIMIT)).fetchall()
        return [{**dict(row), "failed": row["total"]-row["succeeded"]} for row in rows
                if _file(user_id,row["id"]).is_file()]


def read_backup(user_id, backup_id):
    with _LOCK, _index() as conn:
        row = conn.execute("SELECT id FROM backups WHERE user_id=? AND id=? AND deleted=0", (user_id,backup_id)).fetchone()
        return _load(_file(user_id,row["id"])) if row else None


def delete_backups(user_id, ids):
    if not isinstance(ids, list) or not 1 <= len(ids) <= LIMIT or any(
            not isinstance(item,str) or not re.fullmatch(r"[0-9a-f]{32}",item) for item in ids):
        raise ValueError("请选择 1 至 3 份备份")
    ids = list(dict.fromkeys(ids))
    with _LOCK, _index() as conn:
        for backup_id in ids:
            row = conn.execute("SELECT id FROM backups WHERE user_id=? AND id=? AND deleted=0", (user_id,backup_id)).fetchone()
            if not row:
                raise LookupError("备份不存在或已删除")
        for backup_id in ids:
            _file(user_id,backup_id).unlink(missing_ok=True)
            conn.execute("UPDATE backups SET deleted=1 WHERE id=? AND user_id=?", (backup_id,user_id))
    return len(ids)
