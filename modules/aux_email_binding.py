"""Microsoft 登录阶段的辅助邮箱自动化。

1. 「Help protect your account → Add email」：登录时微软要求绑定备用邮箱，自动创建/复用临时邮箱、
   取验证码、完成绑定。
2. 「Verify your email」：已绑定辅助邮箱后再次登录时，填回该邮箱并收取新的登录验证码。
3. 登录后的「Is your security info still accurate?」确认与 passkey 引导跳过放在 azure_login 中处理。

验证码只取本次提交之后到达的邮件；旧邮件一律排除，没收到就点 Resend code 催发。
"""
from __future__ import annotations

import asyncio
import calendar
import email as email_lib
import hashlib
import json
import os
import re
import threading
import time
import uuid
from email.policy import default as email_policy
from typing import Callable, Optional

import requests
from playwright.async_api import Page

import config

ProgressCallback = Optional[Callable[[str], None]]


def _emit(cb: ProgressCallback, msg: str) -> None:
    if cb:
        try:
            cb(msg)
            return
        except Exception:
            pass
    print(msg)


# ── 地址派生与持久化映射 ─────────────────────────────────────
def _mail_domain() -> str:
    domain = (getattr(config, "TEMP_MAIL_DOMAIN", "") or "").strip().lower()
    if not domain:
        raise RuntimeError("未配置 TEMP_MAIL_DOMAIN，无法生成辅助邮箱地址")
    return domain


def extract_prefix(ms_email: str) -> str:
    return ms_email.split("@", 1)[0].lower()


def aux_local_part(ms_email: str) -> str:
    """由登录邮箱派生稳定前缀；短哈希避免不同域同名账号撞车。

    临时邮箱服务端会把地址名里的非字母数字字符去掉（prefix-xxxxxxxx → prefixxxxxxxxx），
    所以本地部分直接按服务端的规范形式生成，才能与已创建地址对上、复用而不是重复创建。
    """
    prefix = re.sub(r"[^a-z0-9]", "", extract_prefix(ms_email))[:24] or "ms"
    digest = hashlib.sha1(ms_email.strip().lower().encode("utf-8")).hexdigest()[:8]
    return f"{prefix}{digest}"


def aux_address(ms_email: str) -> str:
    return f"{aux_local_part(ms_email)}@{_mail_domain()}"


def _mail_client() -> "TempMailClient":
    host = (getattr(config, "TEMP_MAIL_API_HOST", "") or "").strip().rstrip("/")
    auth = (getattr(config, "TEMP_MAIL_ADMIN_AUTH", "") or "").strip()
    if not host:
        raise RuntimeError("未配置 TEMP_MAIL_API_HOST，无法使用辅助邮箱服务")
    if not auth:
        raise RuntimeError("未配置 TEMP_MAIL_ADMIN_AUTH，无法使用辅助邮箱服务（在 .env 填写后台 x-admin-auth 密码）")
    return TempMailClient(host, auth, _mail_domain())


def _store_path() -> str:
    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, "data", "aux_mailboxes.json")


class AuxMailStore:
    """ms_email → aux_email 的持久映射；同一账号再次登录复用同一地址。"""

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        self._data: dict = {}
        self._load()

    def _load(self) -> None:
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return
        if isinstance(data, dict):
            self._data = data

    def get(self, ms_email: str) -> dict:
        with self._lock:
            entry = self._data.get(ms_email.strip().lower())
            return dict(entry) if isinstance(entry, dict) else {}

    def put(self, ms_email: str, aux_email: str, inbox_url: str = "") -> None:
        key = ms_email.strip().lower()
        with self._lock:
            entry = self._data.get(key)
            if not isinstance(entry, dict):
                entry = {}
            entry["aux_email"] = aux_email
            if inbox_url:
                entry["inbox_url"] = inbox_url
            entry.setdefault("created_at", time.strftime("%Y-%m-%d %H:%M:%S"))
            self._data[key] = entry
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = f"{self.path}.tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self._data, fh, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)


_STORES: dict[str, AuxMailStore] = {}
_STORES_LOCK = threading.Lock()


def _store() -> AuxMailStore:
    path = _store_path()
    with _STORES_LOCK:
        store = _STORES.get(path)
        if store is None:
            store = AuxMailStore(path)
            _STORES[path] = store
        return store


def stored_aux_email(ms_email: str) -> str:
    """返回该微软账号已记录的辅助邮箱；没有记录时返回空串。"""
    return (str(_store().get(ms_email).get("aux_email") or "")).strip()


def aux_inbox_url(ms_email: str, address: str = "") -> str:
    """辅助邮箱的网页收件地址（https://mail.<域名>/?jwt=...）。

    后台 /admin/show_password/<id> 按地址签发 JWT，mail 前端拿它直接读该地址的收件箱。
    未绑定过辅助邮箱的账号返回空串；取链接失败也返回空串，不影响登录主流程。
    """
    aux = (address or stored_aux_email(ms_email) or "").strip()
    if not aux:
        return ""
    cached = str(_store().get(ms_email).get("inbox_url") or "").strip()
    if cached:
        return cached
    try:
        jwt = _mail_client().address_jwt(aux)
    except Exception:
        return ""
    if not jwt:
        return ""
    base = (getattr(config, "TEMP_MAIL_WEB_URL", "") or f"https://mail.{_mail_domain()}").rstrip("/")
    url = f"{base}/?jwt={jwt}"
    try:
        _store().put(ms_email, aux, inbox_url=url)
    except Exception:
        pass
    return url


def emit_aux_mailbox(ms_email: str, cb: ProgressCallback = None, address: str = "",
                     inbox_url: str = "") -> str:
    """输出辅助邮箱和它的网页收件地址（mail.<域名>/?jwt=...）。"""
    addr = (address or stored_aux_email(ms_email) or aux_address(ms_email)).strip()
    url = (inbox_url or "").strip() or aux_inbox_url(ms_email, addr)
    _emit(cb, f"  📮 辅助邮箱: {addr}")
    _emit(cb, f"  📥 收件地址: {url or '（收件链接获取失败）'}")
    return addr


# ── 验证码提取 ───────────────────────────────────────────────
_CODE_PATTERNS = (
    r"security\s+code[^\d]{0,20}(\d{4,8})",
    r"安全代码[^\d]{0,20}(\d{4,8})",
    r"verification\s+code[^\d]{0,20}(\d{4,8})",
    r"验证码[^\d]{0,20}(\d{4,8})",
    r"sign[-\s]*in\s+code\s+is[^\d]{0,20}(\d{4,8})",
    r"登录代码[^\d]{0,20}(\d{4,8})",
    r"(?:use|enter)\s+(?:this\s+)?code[^\d]{0,25}(\d{4,8})",
    r"单次使用代码[^\d]{0,20}(\d{4,8})",
    r"一次性代码[^\d]{0,20}(\d{4,8})",
    r"one[-\s]?time\s+code[^\d]{0,20}(\d{4,8})",
    r"single[-\s]?use\s+code[^\d]{0,20}(\d{4,8})",
    r"code\s+(?:to|for)\s+verif\w*[^\d]{0,25}(\d{4,8})",
)
_STANDALONE_CODE_RE = re.compile(r"(?<![\d-])(\d{6,8})(?![\d-])")


def _decode_raw(raw: str) -> str:
    """把 MIME 原文解成可读文本（text/plain + text/html 去标签），失败退回原文。"""
    if not raw:
        return ""
    try:
        msg = email_lib.message_from_string(raw, policy=email_policy)
    except Exception:
        return raw

    chunks: list[str] = []

    def collect(part):
        if part.is_multipart():
            for child in part.iter_parts():
                collect(child)
            return
        ctype = part.get_content_type()
        if ctype not in ("text/plain", "text/html"):
            return
        if "attachment" in (part.get("Content-Disposition") or "").lower():
            return
        try:
            content = part.get_content()
        except Exception:
            payload = part.get_payload(decode=True) or b""
            content = payload.decode("utf-8", "ignore")
        if isinstance(content, str):
            if ctype == "text/html":
                content = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", content, flags=re.I | re.S)
                content = re.sub(r"<[^>]+>", " ", content)
            chunks.append(content)

    try:
        collect(msg)
    except Exception:
        pass
    text = "\n".join(chunks) or raw
    # 部分邮件正文是字面量 \uXXXX 转义（MIME 里就是反斜杠+u），不还原会匹配不到中文关键词
    if "\\u" in text:
        text = re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), text)
    return text


def extract_code(mail: dict) -> str | None:
    subject = str(mail.get("subject") or "")
    raw = str(mail.get("raw") or mail.get("source") or "")
    combined = subject + "\n" + _decode_raw(raw)
    for pattern in _CODE_PATTERNS:
        match = re.search(pattern, combined, re.IGNORECASE)
        if match:
            return match.group(1)
    # 微软邮件里验证码常以独立数字块出现；只有在唯一候选时才采用，避免误抓电话号码
    candidates = {m.group(1) for m in _STANDALONE_CODE_RE.finditer(combined)}
    if len(candidates) == 1:
        return candidates.pop()
    return None


_FROM_HEADER_RE = re.compile(r"^from:.*$", re.IGNORECASE | re.MULTILINE)


def sender_address(mail: dict) -> str:
    sender = str(mail.get("from") or "")
    if not sender:
        raw = str(mail.get("raw") or mail.get("source") or "")
        found = _FROM_HEADER_RE.search(raw)
        sender = found.group(0)[5:] if found else ""
    return sender.lower()


def is_microsoft_sender(mail: dict) -> bool:
    sender = sender_address(mail)
    return "microsoft" in sender or "accountprotection" in sender


class TempMailClient:
    """临时邮箱后端管理 API 客户端；只建不删，复用已有地址。"""

    def __init__(self, api_host: str, admin_auth: str, domain: str):
        self.api_host = api_host.rstrip("/")
        self.admin_auth = admin_auth
        self.domain = domain.lower()

    def _headers(self, json_body: bool = False) -> dict:
        headers = {"x-admin-auth": self.admin_auth}
        if json_body:
            headers["Content-Type"] = "application/json"
        return headers

    def list_mails(self, address: str, limit: int = 20) -> list[dict]:
        try:
            resp = requests.get(
                f"{self.api_host}/admin/mails",
                headers=self._headers(),
                params={"address": address, "limit": limit, "offset": 0},
                timeout=20,
            )
        except requests.RequestException:
            return []
        if resp.status_code != 200:
            return []
        try:
            payload = resp.json()
        except ValueError:
            return []
        if isinstance(payload, dict):
            mails = payload.get("results") or payload.get("mails") or []
        elif isinstance(payload, list):
            mails = payload
        else:
            mails = []
        return [m for m in mails if isinstance(m, dict)]

    def find_address_id(self, local_part: str):
        local = local_part.lower()
        target = f"{local}@{self.domain}"
        offset = 0
        while True:
            try:
                resp = requests.get(
                    f"{self.api_host}/admin/address",
                    headers=self._headers(),
                    params={"limit": 100, "offset": offset},
                    timeout=15,
                )
            except requests.RequestException as exc:
                raise RuntimeError(f"查询辅助邮箱列表失败: {exc}") from exc
            if resp.status_code != 200:
                raise RuntimeError(f"查询辅助邮箱列表失败 (HTTP {resp.status_code})")
            try:
                results = resp.json().get("results", [])
            except ValueError as exc:
                raise RuntimeError("查询辅助邮箱列表失败: 响应不是 JSON") from exc
            if not results:
                return None
            for item in results:
                names = {
                    str(item.get("address") or "").lower(),
                    str(item.get("name") or "").lower(),
                }
                if target in names or local in names:
                    return item.get("id")
            if len(results) < 100:
                return None
            offset += 100

    def ensure_address(self, local_part: str) -> dict:
        """返回 {address, created}。已存在时直接复用，永不删除重灌。"""
        local = local_part.lower()
        address = f"{local}@{self.domain}"
        if self.find_address_id(local) is not None:
            return {"address": address, "created": False}
        try:
            resp = requests.post(
                f"{self.api_host}/admin/new_address",
                headers=self._headers(json_body=True),
                json={"enablePrefix": False, "name": local, "domain": self.domain},
                timeout=30,
            )
        except requests.RequestException as exc:
            raise RuntimeError(f"创建辅助邮箱失败: {exc}") from exc
        if resp.status_code == 200:
            try:
                data = resp.json()
            except ValueError as exc:
                raise RuntimeError("创建辅助邮箱失败: 响应不是 JSON") from exc
            return {"address": data.get("address") or address, "created": True}
        # 并发冲突等情形下地址已存在：复用，绝不删除。
        if self.find_address_id(local) is not None:
            return {"address": address, "created": False}
        raise RuntimeError(f"创建辅助邮箱失败 (HTTP {resp.status_code}): {resp.text[:200]}")

    def address_jwt(self, address: str) -> str:
        """取该地址的收件 JWT：后台 /admin/show_password/<id> 签发。"""
        local = address.split("@", 1)[0].lower()
        address_id = self.find_address_id(local)
        if address_id is None:
            return ""
        try:
            resp = requests.get(
                f"{self.api_host}/admin/show_password/{address_id}",
                headers=self._headers(), timeout=15,
            )
        except requests.RequestException:
            return ""
        if resp.status_code != 200:
            return ""
        try:
            return str(resp.json().get("jwt") or "")
        except ValueError:
            return ""


# ── 页面交互 ─────────────────────────────────────────────────
_ADD_EMAIL_BUTTON_SELS = (
    "button:has-text('Add email')",
    "input[value='Add email']",
    "button:has-text('添加电子邮件')",
    "button:has-text('添加邮箱')",
)
_EMAIL_INPUT_SELS = (
    "input#floatingLabelInput9",
    "input[id^='floatingLabelInput']",
    "input[name='EmailAddress']",
    "input[type='email']",
    "input[type='text']",
)
_NEXT_BUTTON_SELS = (
    "button[type='submit']",
    "button#idSubmit_SAOTCC_Continue",
    "input#idSubmit_SAOTCC_Continue",
    "button:has-text('Next')",
    "input[value='Next']",
    "button:has-text('Verify')",
    "button:has-text('下一步')",
    "button:has-text('验证')",
    "button:has-text('继续')",
    "button:has-text('Continue')",
    "button:has-text('Done')",
    "button:has-text('完成')",
)

_ERR_MARKERS = (
    "already in use", "already been added", "already added",
    "we can't use this email", "can't use this email", "couldn't use this email",
    "enter a valid email", "invalid email", "email address is invalid",
    "code is incorrect", "incorrect code", "that code didn't work",
    "too many attempts", "try again later",
    "已被使用", "已被添加", "无法使用此电子邮件", "无效的电子邮件",
    "验证码不正确", "代码不正确", "验证码错误", "尝试次数过多",
)
_SUCCESS_MARKERS = (
    "your email was added", "email was added", "your email address was added",
    "we've added your email", "you're all set", "you’re all set",
    "security info was added", "已添加电子邮件", "电子邮件已添加",
    "你已全部设置完成", "全部设置完成",
)


async def _page_text(page: Page) -> str:
    try:
        return await page.locator("body").inner_text(timeout=1500) or ""
    except Exception:
        return ""


async def _first_visible(page: Page, selectors, timeout: int = 800):
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if await loc.is_visible(timeout=timeout):
                return loc
        except Exception:
            continue
    return None


async def _click_first(page: Page, selectors, timeout: int = 800) -> bool:
    loc = await _first_visible(page, selectors, timeout)
    if loc is None:
        return False
    try:
        await loc.click(timeout=2000, force=True)
        return True
    except Exception:
        try:
            await loc.evaluate("el => el.click()")
            return True
        except Exception:
            return False


async def _click_button_by_text(page: Page, labels) -> bool:
    """按可见文本点按钮，兜底覆盖不在选择器里的动态按钮。"""
    try:
        return bool(await page.evaluate(
            """
            (labels) => {
                const norm = s => (s || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                const els = [...document.querySelectorAll(
                    'button, input[type=submit], input[type=button], a, [role=button]'
                )];
                for (const el of els) {
                    const r = el.getBoundingClientRect();
                    if (r.width === 0 || r.height === 0 || el.disabled) continue;
                    const txt = norm(el.innerText || el.value || el.getAttribute('aria-label') || '');
                    if (labels.some(l => txt === l || txt.includes(l))) {
                        el.click();
                        return true;
                    }
                }
                return false;
            }
            """,
            [label.lower() for label in labels],
        ))
    except Exception:
        return False


def is_aux_email_prompt(body_lower: str, url_lower: str = "") -> bool:
    """判断当前是否处于「Help protect your account → Add email」或「Add an email address」。"""
    if "add an email address" in body_lower:
        return True
    if "add an email so you can safely sign in" in body_lower:
        return True
    if "/interrupt/credentialaction" in url_lower and any(
        k in body_lower for k in ("add email", "add an email", "添加电子邮件", "添加邮箱")
    ):
        return True
    if "help protect your account" in body_lower and any(
        k in body_lower for k in ("add email", "add an email", "添加电子邮件", "添加邮箱")
    ):
        return True
    return False


async def _diagnose(page: Page, tag: str, cb: ProgressCallback) -> None:
    """失败时留一份截图供后续核对页面结构（不阻断主流程）。"""
    try:
        base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        ss_dir = os.path.join(base, "screenshots")
        os.makedirs(ss_dir, exist_ok=True)
        path = os.path.join(ss_dir, f"aux_bind_{tag}_{uuid.uuid4().hex[:8]}.png")
        await page.screenshot(path=path, full_page=False)
        _emit(cb, f"  📸 辅助邮箱界面截图: {path}")
    except Exception:
        pass


def _mail_created_ts(mail: dict) -> float | None:
    """解析邮件接口的 created_at（UTC），返回 epoch 秒。"""
    raw_ts = mail.get("created_at") or mail.get("createdAt") or mail.get("date")
    if isinstance(raw_ts, (int, float)):
        value = float(raw_ts)
        return value / 1000.0 if value > 1e12 else value
    if isinstance(raw_ts, str) and raw_ts.strip():
        text = raw_ts.strip().replace("T", " ").split(".")[0].rstrip("Z")
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                return float(calendar.timegm(time.strptime(text[:19], fmt)))
            except ValueError:
                continue
    return None


async def _poll_code(client: TempMailClient, address: str, not_before: float,
                     timeout: float, cb: ProgressCallback, page: Page | None = None) -> str:
    """只取本次提交之后到达的微软验证码邮件；旧邮件一律排除。

    微软在已有待验证邮件时再次提交同一地址不一定会重发，所以看不到新邮件就点
    「Resend code」催发，最多两次；仍没有就失败，绝不拿旧验证码去填。
    """
    deadline = time.time() + timeout
    started = time.time()
    resend_clicks = 0
    next_resend_at = 12.0
    fresh_cutoff = not_before - 5  # 允许秒级时钟偏差
    _emit(cb, f"  ⏳ 等待微软验证码邮件: {address}")
    while time.time() < deadline:
        mails = await asyncio.to_thread(client.list_mails, address)
        fresh = []
        for mail in mails:
            if not is_microsoft_sender(mail):
                continue
            code = extract_code(mail)
            if not code:
                continue
            created = _mail_created_ts(mail)
            if created is None or created < fresh_cutoff:
                continue  # 没有时间或早于本次提交的邮件都是旧邮件，不采用
            fresh.append((created, code, mail))

        if fresh:
            _created, code, mail = max(fresh, key=lambda item: item[0])
            _emit(cb, f"  ✅ 收到验证码: {code} (发件人: {sender_address(mail)[:60]})")
            return code

        waited = time.time() - started
        if page is not None and resend_clicks < 2 and waited > next_resend_at:
            resend_clicks += 1
            next_resend_at = waited + 30
            if await _click_button_by_text(page, ["resend code", "重新发送代码", "重新发送验证码", "发送新代码"]):
                _emit(cb, f"  🔁 未收到新邮件，点击「Resend code」（{resend_clicks}/2）...")

        await asyncio.sleep(3)
    raise RuntimeError(f"{int(timeout)} 秒内未收到本次登录的新验证码邮件")


async def _code_entry_state(page: Page) -> dict | None:
    """返回验证码输入区状态：微软新版 UI 是 6 个独立的 #codeEntry-N 单字符输入框。"""
    try:
        return await page.evaluate(
            """
            () => {
                const vis = el => {
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0 && !el.disabled && !el.readOnly;
                };
                const boxes = [...document.querySelectorAll("input[id^='codeEntry-']")].filter(vis);
                if (boxes.length >= 4) return { mode: "multi", count: boxes.length };
                const sels = [
                    "input[name='iOttText']", "input#iOttText", "input#idTxtBx_SAOTCC_OTC",
                    "input[name='otc']", "input[id^='idTxtBx']",
                    "input[autocomplete='one-time-code']",
                    "input[placeholder*='code' i]", "input[placeholder*='代码']"
                ];
                for (const s of sels) {
                    let el = null;
                    try { el = document.querySelector(s); } catch (e) { continue; }
                    if (el && vis(el)) return { mode: "single", selector: s };
                }
                return null;
            }
            """
        )
    except Exception:
        return None


async def _enter_code(page: Page, code: str, state: dict, cb: ProgressCallback) -> None:
    """填入验证码；多格 UI 逐字符键入并让页面自动提交。"""
    if state.get("mode") == "multi":
        boxes = page.locator("input[id^='codeEntry-']")
        try:
            await boxes.first.click()
            await page.keyboard.type(code, delay=90)
        except Exception as exc:
            raise RuntimeError(f"输入多格验证码失败: {exc}") from exc
        await asyncio.sleep(1.0)
        cur = await _code_entry_state(page)
        if cur and cur.get("mode") == "multi":
            # 键入最后一位后页面可能已自动提交并开始跳转，这种 navigation race
            # 会让 evaluate 抛 "Execution context was destroyed"——此时验证码已经提交，按成功处理。
            try:
                joined = await page.evaluate(
                    """() => [...document.querySelectorAll("input[id^='codeEntry-']")]
                           .map(el => el.value || '').join('')"""
                )
            except Exception:
                joined = code
            if joined != code:
                try:
                    # 自动跳格未生效时用原生 setter 写入并触发 React onChange
                    await page.evaluate(
                        """(code) => {
                            const setter = Object.getOwnPropertyDescriptor(
                                window.HTMLInputElement.prototype, 'value').set;
                            const boxes = [...document.querySelectorAll("input[id^='codeEntry-']")];
                            boxes.forEach((el, i) => {
                                setter.call(el, code[i] || '');
                                el.dispatchEvent(new Event('input', { bubbles: true }));
                            });
                        }""",
                        code,
                    )
                    await page.keyboard.press("Enter")
                except Exception:
                    pass
        return
    loc = page.locator(state["selector"]).first
    await loc.fill(code)
    if not await _click_first(page, _NEXT_BUTTON_SELS, timeout=500):
        await _click_button_by_text(page, ["next", "下一步", "verify", "验证"])


def is_email_verify_prompt(body_lower: str) -> bool:
    """登录时的二次邮箱验证：Verify your email（填入已绑定辅助邮箱 → Send code）。"""
    if "verify your email" in body_lower and (
            "send a code" in body_lower or "enter it here" in body_lower or "use your password" in body_lower):
        return True
    if ("验证你的电子邮件" in body_lower or "验证你的邮箱" in body_lower) and (
            "发送代码" in body_lower or "在此输入" in body_lower or "使用密码" in body_lower):
        return True
    return False


async def verify_email_with_aux(page: Page, ms_email: str, cb: ProgressCallback = None,
                                timeout_s: float = 200, address: str = "",
                                inbox_url: str = "") -> str:
    """处理「Verify your email」：填入已绑定辅助邮箱 → Send code → 取码填 6 格验证码。

    address 优先于本地映射：同一账号的辅助邮箱可能来自账号输入行而不是历史记录。
    """
    address = (address or str(_store().get(ms_email).get("aux_email") or "")).strip()
    if not address:
        raise RuntimeError(f"账号 {ms_email} 没有已记录的辅助邮箱，无法完成 Verify your email")
    if inbox_url:
        _store().put(ms_email, address, inbox_url=inbox_url)
    client = _mail_client()
    deadline = time.time() + timeout_s
    submit_time = 0.0
    sent = False
    _emit(cb, f"  ✉️ 登录要求验证邮箱：使用已绑定辅助邮箱 {address}")

    while time.time() < deadline:
        state = await _code_entry_state(page)
        if state is not None:
            code = await _poll_code(
                client, address, submit_time or time.time(),
                max(30.0, deadline - time.time()), cb, page=page,
            )
            try:
                await _enter_code(page, code, state, cb)
            except Exception as exc:
                raise RuntimeError(f"填写邮箱验证码失败: {exc}") from exc
            _emit(cb, "  ✅ 已提交邮箱验证码，等待登录继续...")
            await asyncio.sleep(2.0)
            return address

        body = (await _page_text(page)).lower()
        if any(m in body for m in _ERR_MARKERS):
            raise RuntimeError("Microsoft 提示辅助邮箱地址或验证码错误")

        if not sent:
            email_box = await _first_visible(page, (
                "#proof-confirmation-email-input",
                "input[name='EmailAddress']",
                "input[name='Email']",
                "input[type='email']",
            ), timeout=500)
            if email_box is not None:
                try:
                    await email_box.fill(address)
                except Exception as exc:
                    raise RuntimeError(f"填写辅助邮箱地址失败: {exc}") from exc
                submit_time = time.time()
                sent = True
                submitted = await page.evaluate(
                    """
                    () => {
                        const input = document.querySelector('#proof-confirmation-email-input');
                        const form = input && input.form;
                        if (!form) return false;
                        form.requestSubmit();
                        return true;
                    }
                    """
                )
                if not submitted:
                    clicked = await _click_first(page, (
                        "button[type='submit']",
                        "button:has-text('Send code')",
                        "input[type='submit']",
                    ), timeout=800)
                    if not clicked:
                        await _click_button_by_text(page, ["send code", "发送代码"])
                _emit(cb, "  👉 已提交辅助邮箱地址，等待微软发送验证码...")
                await asyncio.sleep(1.5)
                continue
        await asyncio.sleep(0.8)

    raise RuntimeError(f"{int(timeout_s)} 秒内未完成邮箱二次验证")


async def bind_aux_email_for_login(page: Page, ms_email: str, cb: ProgressCallback = None,
                                   timeout_s: float = 240, address: str = "") -> str:
    """在「Help protect your account → Add email」流程中完成辅助邮箱绑定，返回地址。

    前置条件：当前页面处于微软的辅助邮箱提示页。成功返回时绑定已确认；
    失败抛出带页面诊断信息的 RuntimeError。address 为空时按账号派生/复用历史地址。
    """
    _emit(cb, "  📧 检测到 Microsoft 要求添加辅助邮箱 (Help protect your account)")
    deadline = time.time() + timeout_s
    address = (address or "").strip()
    client: TempMailClient | None = None
    submit_time = 0.0
    email_submitted = False

    async def _fail(reason: str) -> None:
        body = await _page_text(page)
        _emit(cb, f"  ⚠️ 辅助邮箱绑定失败: {reason} | URL: {(page.url or '')[:120]}")
        _emit(cb, f"  ⚠️ 页面文本: {body[:300].replace(chr(10), ' | ')}")
        await _diagnose(page, "fail", cb)
        raise RuntimeError(f"辅助邮箱绑定失败: {reason}")

    while time.time() < deadline:
        url = page.url or ""
        url_l = url.lower()
        body = await _page_text(page)
        b = body.lower()

        if any(m in b for m in _ERR_MARKERS):
            await _fail("Microsoft 提示辅助邮箱或验证码错误")

        # 离开 interrupt 流程即代表该绑定步骤已通过
        if "interrupt/credentialaction" not in url_l:
            if address:
                _emit(cb, f"  ✅ 辅助邮箱绑定完成: {address} (URL: {url[:80]})")
                return address
            # 没开始绑定就离开提示页：交给外层决定
            return ""

        if not email_submitted:
            # 1. Help protect your account → Add email
            add_btn = await _first_visible(page, _ADD_EMAIL_BUTTON_SELS, timeout=400)
            if add_btn is None and "add an email address" not in b:
                pass
            if add_btn is not None and "add an email address" not in b:
                if await _click_first(page, _ADD_EMAIL_BUTTON_SELS, timeout=400) or \
                        await _click_button_by_text(page, ["add email", "添加电子邮件", "添加邮箱"]):
                    _emit(cb, "  👉 点击「Add email」...")
                    await asyncio.sleep(1.0)
                    continue

            # 2. Add an email address 输入页
            email_box = await _first_visible(page, _EMAIL_INPUT_SELS, timeout=500)
            if email_box is not None:
                if not address:
                    store = _store()
                    entry = store.get(ms_email)
                    address = (entry.get("aux_email") or "").strip() or aux_address(ms_email)
                store = _store()
                client = _mail_client()
                res = await asyncio.to_thread(client.ensure_address, address.split("@", 1)[0])
                address = res.get("address") or address
                store.put(ms_email, address)
                _emit(cb, f"  📮 使用辅助邮箱: {address}"
                          f"（{'新建' if res.get('created') else '复用'}）")
                try:
                    await email_box.fill(address)
                except Exception as exc:
                    await _fail(f"填写辅助邮箱地址失败: {exc}")
                _emit(cb, "  👉 提交辅助邮箱地址...")
                submit_time = time.time()
                if not await _click_first(page, _NEXT_BUTTON_SELS, timeout=500):
                    await _click_button_by_text(page, ["next", "下一步"])
                email_submitted = True
                await asyncio.sleep(1.2)
                continue

        else:
            # 3. 验证码页（同 URL 的下一步；微软新版为 6 个 #codeEntry-N 单字符输入框）
            code_state = await _code_entry_state(page)
            if code_state is not None:
                assert client is not None
                code = await _poll_code(
                    client, address, submit_time or time.time(),
                    max(30.0, deadline - time.time()), cb, page=page,
                )
                try:
                    await _enter_code(page, code, code_state, cb)
                except Exception as exc:
                    await _fail(f"填写验证码失败: {exc}")
                _emit(cb, "  👉 已提交验证码，等待绑定结果...")
                # 等待进入验证结果页
                result_deadline = time.time() + 40
                while time.time() < result_deadline:
                    await asyncio.sleep(1.0)
                    cur_url = (page.url or "").lower()
                    cur_body = (await _page_text(page)).lower()
                    if any(m in cur_body for m in _ERR_MARKERS):
                        await _fail("验证码未通过")
                    if "interrupt/credentialaction" not in cur_url:
                        _emit(cb, f"  ✅ 辅助邮箱绑定完成: {address} (URL: {(page.url or '')[:80]})")
                        return address
                    if any(m in cur_body for m in _SUCCESS_MARKERS):
                        _emit(cb, "  ✅ 页面提示辅助邮箱已添加")
                        # 部分提示页需要再点一次 Next/Done 才回到 OAuth
                        await _click_first(page, _NEXT_BUTTON_SELS, timeout=500)
                        await _click_button_by_text(page, ["next", "下一步", "done", "完成", "continue", "继续"])
                        await asyncio.sleep(1.5)
                        if "interrupt/credentialaction" not in (page.url or "").lower():
                            _emit(cb, f"  ✅ 辅助邮箱绑定完成: {address}")
                            return address
                await _fail("提交验证码后 40 秒内未确认绑定成功")

        # 还在提示页但未出现可操作控件：可能处于加载或跳转中
        await asyncio.sleep(0.8)

    await _fail(f"{int(timeout_s)} 秒内未完成辅助邮箱绑定")
    return ""
