"""
Azure Key 提取主流水线
-----------------------
每个账号完整流程:
  1. 启动带代理+指纹的浏览器
  2. 打开 Azure for Students 注册链接
  3. 登录（选「Use a different account」→ 输入 edu 邮箱+密码）
  4. 处理 MFA 注册（提取 TOTP secret）
  5. 填写 Your profile 表单（edu 邮箱直接填入，无需验证码）
  6. 等待账户确认 → 进入 portal
  7. 新开标签页访问 Education Software 页面
  8. 处理 Terms Acceptance
  9. 逐一搜索并提取 6 个产品的 key
  10. 保存结果到 JSONL + Excel
"""

import asyncio
import json
import logging
import os
import random
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, Optional
from urllib.parse import urlparse

from playwright.async_api import async_playwright, TimeoutError as PWTimeout

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config
from modules.azure_login import do_azure_login, LoginNetworkError, EmailInputTimeoutError, AzureCaptchaError
from modules.azure_signup import fill_azure_profile_form, SheerIDVerificationError
from modules.key_extractor import extract_all_keys, PortalLoadError, AzureRiskBlockedError
from modules.ms_http_login import HttpMsLogin
from utils.fingerprint import new_fingerprint_context, warmup_static_cache
from utils.traffic_diagnostics import proxy_report_lines
from utils.xray_proxy import XrayProxyChain
from utils.captcha_detector import check_captcha_present
from utils.process_manager import BrowserProcessManager, get_playwright_driver_pid, safe_close_playwright
from utils.totp_cache import save_totp_cache, get_cached_totp
from utils.task_scope import scoped_data_path

log = logging.getLogger(__name__)
ProgressCallback = Optional[Callable[[str], None]]

_RESULTS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "results")


class ProxyRotator:
    """并发安全的代理池轮换调度器。"""
    def __init__(self, proxy_pool: list[str]):
        self.proxy_pool = proxy_pool
        self._idx = 0
        self._lock = asyncio.Lock()

    async def get_next_proxy(self) -> tuple[str | None, int]:
        """获取下一个可用代理节点及其索引。"""
        if not self.proxy_pool:
            return None, 0
        async with self._lock:
            curr_idx = self._idx % len(self.proxy_pool)
            p = self.proxy_pool[curr_idx]
            self._idx += 1
            return p, curr_idx


# ── 数据类 ────────────────────────────────────────────────────
@dataclass
class Account:
    email:              str   # edu 邮箱/微软账号邮箱
    password:           str
    totp_secret:        str = ""
    recovery_email:     str = ""   # 微软登录辅助邮箱（Verify your email 收码地址）
    recovery_inbox_url: str = ""   # 该辅助邮箱的网页收件地址（含 JWT）



@dataclass
class KeyResult:
    account:     Account
    success:     bool
    totp_secret: str = ""
    keys:        dict = field(default_factory=dict)   # {产品名: key}
    message:     str = ""
    ts:          str = field(default_factory=lambda: datetime.now().strftime("%Y-%m-%d %H:%M:%S"))


def _emit(cb: ProgressCallback, msg: str):
    log.info(msg)
    if cb:
        cb(msg)


def _emit_traffic_summary(stats, proxy_obj, cb: ProgressCallback):
    """正常模式只输出一行汇总；诊断开关不改变流量测量和省流规则。"""
    _emit(cb, f"  📊 本次账号{stats.transfer_source()}约 {stats.get_transfer_mb():.2f} MB | "
              f"缓存命中 {stats.cache_hit_count} 次，已知节省 {stats.get_cache_saved_mb():.2f} MB | "
              f"拦截资源 {stats.blocked_count} 次，遥测本地响应 {stats.telemetry_blocked_count} 次")
    if os.getenv('TRAFFIC_DIAGNOSTICS', 'false').strip().lower() not in ('1', 'true', 'yes', 'on'):
        return

    if stats.cache_size_unknown_hits:
        _emit(cb, f"  ℹ️ {stats.cache_size_unknown_hits} 次缓存命中缺少原压缩尺寸，未计入节省 MB；"
                  f"缓存复用内容总计（解压后）{stats.cache_replayed_bytes / 1048576:.2f} MB")
    if stats.transfer_size_unknown_responses:
        _emit(cb, f"  ℹ️ {stats.transfer_size_unknown_responses} 个网络响应仍缺少传输尺寸，HTTP 统计未完整包含其响应体")
    try:
        for line in stats.diagnostics.report_lines():
            _emit(cb, line)
        for line in proxy_report_lines(proxy_obj, stats.net_transfer_bytes,
                                       getattr(stats, 'proxy_warmup_bytes', 0),
                                       getattr(stats, 'proxy_startup_bytes', 0)):
            _emit(cb, line)
    except Exception as error:
        log.warning('流量诊断汇总失败（不影响业务）: %s', type(error).__name__)
    mfa_diag = getattr(stats, 'mfa_diag', None)
    if mfa_diag:
        _emit(cb, f"  🔬 [2FA 诊断] initializemobileapp 共调用 {len(mfa_diag)} 次:")
        for i, entry in enumerate(mfa_diag, 1):
            _emit(cb, f"    #{i} 传输≈{entry.get('size', 0)/1024:.1f}KB "
                      f"解压后={entry.get('raw_len', 0)/1024:.1f}KB "
                      f"压缩={entry.get('enc')} 状态={entry.get('status')}")
            _emit(cb, f"       请求体: {entry.get('post', '')}")
            _emit(cb, f"       响应字段: {entry.get('fields', '')}")


def _persist_result(result: KeyResult):
    """追加写入 JSONL 结果文件（含密码，方便后续重新导出）。"""
    fpath = os.path.join(scoped_data_path(_RESULTS_DIR), f"keys_{datetime.now().strftime('%Y%m%d')}.jsonl")
    try:
        os.makedirs(scoped_data_path(_RESULTS_DIR), exist_ok=True)
        entry = {
            "ts":          result.ts,
            "email":       result.account.email,
            "password":    result.account.password,
            "success":     result.success,
            "totp_secret": result.totp_secret,
            "keys":        result.keys,
            "message":     result.message,
        }
        with open(fpath, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
        return True
    except Exception as e:
        log.warning(f"写入结果失败: {e}")
        return False


class DynamicProxyBridge:
    """全功能动态本地代理桥接器：
    支持 Chromium 零重启无感热切换上游代理 (SOCKS5 / SOCKS4 / HTTP / Direct)。
    """
    def __init__(self, initial_proxy: str | None = None):
        import socket, threading, socketserver
        import socks as _socks
        self._socket = socket
        self._threading = threading
        self._socketserver = socketserver
        self._socks_mod = _socks
        self._lock = threading.Lock()
        self._active_sockets = set()
        self._server = None
        self.local_port = None
        self._xray_chain = None
        self._total_bytes_transferred = 0
        self._domain_stats = {}
        self._set_upstream_locked(initial_proxy)

    def _domain_locked(self, host):
        return self._domain_stats.setdefault(host or '[unknown]', {
            'host': host or '[unknown]', 'upload_bytes': 0, 'download_bytes': 0,
            'connections': 0, 'failed_connections': 0,
        })

    def record_connection(self, host, failed=False):
        with self._lock:
            row = self._domain_locked(host)
            row['failed_connections' if failed else 'connections'] += 1

    def get_domain_stats(self):
        with self._lock:
            return [dict(row) for row in self._domain_stats.values()]

    def record_bytes(self, num_bytes: int, direction='upload', host=''):
        if num_bytes > 0:
            with self._lock:
                self._total_bytes_transferred += num_bytes
                self._domain_locked(host)['download_bytes' if direction == 'download' else 'upload_bytes'] += num_bytes

    def get_total_bytes(self) -> int:
        with self._lock:
            return self._total_bytes_transferred

    def get_total_mb(self) -> float:
        with self._lock:
            return self._total_bytes_transferred / (1024 * 1024)

    def _set_upstream_locked(self, proxy_str: str | None):
        self._raw_proxy = proxy_str
        if not proxy_str:
            self._scheme = "direct"
            self._host = None
            self._port = None
            self._user = None
            self._pwd = None
            return

        from urllib.parse import unquote
        p = urlparse(proxy_str)
        self._scheme = (p.scheme or "http").lower()
        self._host = p.hostname
        self._port = p.port or (1080 if "socks" in self._scheme else 80)
        self._user = unquote(p.username) if p.username else None
        self._pwd = unquote(p.password) if p.password else None

    def switch_upstream(self, new_proxy: str | None):
        """热切换上游代理并主动断开旧连接。"""
        with self._lock:
            if new_proxy == self._raw_proxy:
                return False
            self._set_upstream_locked(new_proxy)
            sockets_to_close = list(self._active_sockets)
        
        for s in sockets_to_close:
            try:
                s.shutdown(self._socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                s.close()
            except Exception:
                pass
        return True

    def get_current_proxy(self) -> str | None:
        with self._lock:
            return self._raw_proxy

    def start(self) -> int:
        bridge = self
        socket = self._socket
        threading = self._threading
        ss = self._socketserver

        class Handler(ss.BaseRequestHandler):
            def handle(self):
                client_sock = self.request
                upstream_sock = None
                t_host = ''
                connected = False
                with bridge._lock:
                    bridge._active_sockets.add(client_sock)
                    scheme = bridge._scheme
                    host = bridge._host
                    port = bridge._port
                    user = bridge._user
                    pwd = bridge._pwd

                try:
                    # 读取 HTTP / CONNECT 请求
                    raw = b""
                    while b"\r\n\r\n" not in raw:
                        chunk = client_sock.recv(4096)
                        if not chunk:
                            return
                        raw += chunk
                        if len(raw) > 65536:
                            return

                    first_line = raw.split(b"\r\n")[0].decode(errors="ignore")
                    parts = first_line.split()
                    if len(parts) < 2:
                        bridge.record_bytes(len(raw))
                        return

                    method = parts[0].upper()
                    target = parts[1]

                    if method == "CONNECT":
                        t_host, _, t_port_s = target.rpartition(":")
                        t_port = int(t_port_s) if t_port_s else 443
                    else:
                        p_target = urlparse(target)
                        t_host = p_target.hostname or target
                        t_port = p_target.port or 80

                    bridge.record_connection(t_host)
                    bridge.record_bytes(len(raw), 'upload', t_host)

                    # 向上游建立连接
                    if scheme in ("socks5", "socks5h", "socks4", "socks4a") and host:
                        stype = bridge._socks_mod.SOCKS4 if "4" in scheme else bridge._socks_mod.SOCKS5
                        sock = bridge._socks_mod.socksocket()
                        sock.set_proxy(stype, host, port, True, user, pwd)
                        sock.settimeout(30)
                        sock.connect((t_host, t_port))
                        upstream_sock = sock
                    elif scheme in ("http", "https") and host:
                        import base64
                        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                        sock.settimeout(20)
                        sock.connect((host, port))
                        connect_req = f"CONNECT {t_host}:{t_port} HTTP/1.1\r\nHost: {t_host}:{t_port}\r\n"
                        if user and pwd:
                            auth_str = base64.b64encode(f"{user}:{pwd}".encode()).decode()
                            connect_req += f"Proxy-Authorization: Basic {auth_str}\r\n"
                        connect_req += "\r\n"
                        sock.sendall(connect_req.encode())
                        resp = b""
                        while b"\r\n\r\n" not in resp:
                            c = sock.recv(4096)
                            if not c:
                                break
                            resp += c
                        if b" 200 " not in resp.split(b"\r\n")[0]:
                            bridge.record_connection(t_host, failed=True)
                            sock.close()
                            return
                        upstream_sock = sock
                    else:
                        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                        sock.settimeout(30)
                        sock.connect((t_host, t_port))
                        upstream_sock = sock

                    with bridge._lock:
                        bridge._active_sockets.add(upstream_sock)
                    connected = True

                    # 建连超时只约束握手，不能变成 HTTPS 隧道的空闲读取超时。
                    # Azure 请求及 HTTP/2 长连接可能超过 15 秒没有返回数据。
                    upstream_sock.settimeout(None)

                    if method == "CONNECT":
                        client_sock.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                    else:
                        upstream_sock.sendall(raw)

                    def relay(src, dst, direction):
                        try:
                            while True:
                                data = src.recv(65536)
                                if not data:
                                    break
                                bridge.record_bytes(len(data), direction, t_host)
                                dst.sendall(data)
                        except Exception as exc:
                            log.debug(
                                "Proxy relay to %s:%s ended (%s)",
                                t_host, t_port, type(exc).__name__,
                            )
                        try:
                            dst.shutdown(socket.SHUT_WR)
                        except Exception:
                            pass

                    t1 = threading.Thread(target=relay, args=(client_sock, upstream_sock, 'upload'), daemon=True)
                    t2 = threading.Thread(target=relay, args=(upstream_sock, client_sock, 'download'), daemon=True)
                    t1.start()
                    t2.start()
                    t1.join()
                    t2.join()

                except Exception as e:
                    if t_host and not connected:
                        bridge.record_connection(t_host, failed=True)
                    try:
                        client_sock.sendall(f"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\nContent-Type: text/plain\r\n\r\nProxy Error: {e}".encode())
                    except Exception:
                        pass
                finally:
                    with bridge._lock:
                        bridge._active_sockets.discard(client_sock)
                        if upstream_sock:
                            bridge._active_sockets.discard(upstream_sock)
                    try:
                        client_sock.close()
                    except Exception:
                        pass
                    if upstream_sock:
                        try:
                            upstream_sock.close()
                        except Exception:
                            pass

        class _Server(ss.ThreadingMixIn, ss.TCPServer):
            allow_reuse_address = True
            daemon_threads = True

        srv = _Server(("127.0.0.1", 0), Handler)
        self.local_port = srv.server_address[1]
        self._server = srv
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        return self.local_port

    def stop(self):
        with self._lock:
            active = list(self._active_sockets)
        for s in active:
            try:
                s.shutdown(self._socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                s.close()
            except Exception:
                pass
        if self._server:
            try:
                self._server.shutdown()
                self._server.server_close()
            except Exception:
                pass
            self._server = None
        if self._xray_chain:
            try:
                self._xray_chain.stop()
            except Exception:
                pass
            self._xray_chain = None


class ProxyController:
    """代理热切换控制器：支持在页面卡顿/超时时无需重启浏览器动态轮换上游代理。"""
    def __init__(self, bridge: DynamicProxyBridge | None = None, rotator: ProxyRotator | None = None):
        self.bridge = bridge
        self.rotator = rotator

    async def switch_next(self) -> str | None:
        """热切换到下一个代理，返回新代理地址字符串。"""
        if not self.bridge or not self.rotator:
            return None
        next_proxy, _ = await self.rotator.get_next_proxy()
        if next_proxy:
            if self.bridge.switch_upstream(next_proxy):
                return next_proxy
        return None


def _build_proxy_config(proxy_str: str | None, vless_str: str | None):
    """构建 Playwright proxy 配置，统一使用 DynamicProxyBridge 实现零重启热切换。"""
    if not proxy_str and not vless_str:
        return None, None

    if vless_str and proxy_str:
        chain = XrayProxyChain(vless_str, proxy_str)
        local_url = chain.start()
        bridge = DynamicProxyBridge(local_url)
        bridge._xray_chain = chain
        local_port = bridge.start()
        return {"server": f"http://127.0.0.1:{local_port}"}, bridge

    bridge = DynamicProxyBridge(proxy_str)
    local_port = bridge.start()
    return {"server": f"http://127.0.0.1:{local_port}"}, bridge





# ── 单账号处理 ────────────────────────────────────────────────
async def process_account(
    account: Account,
    headless: bool = False,
    proxy_str: str | None = None,
    vless_str: str | None = None,
    cb: ProgressCallback = None,
    mode: str = "azure_student",
    raise_network_retry: bool = True,
    proxy_rotator: ProxyRotator | None = None,
    keys_out: Optional[dict] = None,
) -> KeyResult:
    """处理单个账号，返回 KeyResult。支持 azure_student 与 direct_ms 两种模式。"""
    _emit(cb, f"\n{'═'*50}")
    _emit(cb, f"🚀 开始处理: {account.email} (模式: {'微软账号直提' if mode == 'direct_ms' else 'Azure学生认证'})")
    _emit(cb, f"{'═'*50}")

    proxy_config, proxy_obj = None, None
    proxy_ctrl = None
    pw = None
    browser = None
    driver_pid = None
    keys = keys_out if keys_out is not None else {}

    def _save_key_checkpoint(snapshot, secret):
        if secret:
            account.totp_secret = secret
        checkpoint = KeyResult(
            account=account, success=True, totp_secret=secret,
            keys=snapshot, message=f"即时保存 {sum(bool(v) for v in snapshot.values())} 个 key（提取中）",
        )
        if _persist_result(checkpoint):
            _emit(cb, "  💾 已提取的 key 已即时写入本地结果文件")
        else:
            _emit(cb, "  ⚠️ key 写入结果文件失败，已保留在内存，流程结束时将再次保存")

    try:
        # 构建代理配置
        if proxy_str or vless_str:
            proxy_config, proxy_obj = _build_proxy_config(proxy_str, vless_str)
            if isinstance(proxy_obj, DynamicProxyBridge):
                proxy_ctrl = ProxyController(bridge=proxy_obj, rotator=proxy_rotator)
            _emit(cb, f"  🌐 代理: {'VLESS链式' if vless_str else proxy_str}")
        else:
            _emit(cb, "  🖥️  直连模式（无代理）")

        # 登录优先走纯 HTTP：比浏览器少一次完整 OAuth 页面交互。
        # 成功后只把 cookie 注入浏览器，后续学生认证/Key 提取完全沿用原流程。
        http_cookies = None
        if config.MS_HTTP_LOGIN:
            proxy_url = (proxy_config or {}).get("server")
            try:
                _emit(cb, "  ⚡ 尝试纯 HTTP 微软登录...")
                http_login = HttpMsLogin(
                    account.email, account.password, cb=cb, proxy=proxy_url,
                    recovery_email=account.recovery_email,
                    recovery_inbox_url=account.recovery_inbox_url,
                )
                final_resp = await http_login.run_async()
                final_url = (final_resp.url or "").lower()
                if "signup.azure.com" not in final_url or "/api/user/login" in final_url:
                    raise RuntimeError(
                        f"HTTP 登录未落到 signup.azure.com 会话: "
                        f"{final_resp.status_code} {final_resp.url[:120]}"
                    )
                http_cookies = http_login.pw_cookies()
                _emit(cb, f"  ✅ HTTP 登录完成，待注入 {len(http_cookies)} 个 cookie")
            except Exception as exc:
                _emit(cb, f"  ⚠️ HTTP 登录失败，回退浏览器登录: {str(exc)[:160]}")
                http_cookies = None

        # 启动浏览器
        pw = await async_playwright().start()
        driver_pid = get_playwright_driver_pid(pw)
        BrowserProcessManager.register_driver(driver_pid)

        chromium_path = config.get_chromium_path()
        exe_path = chromium_path if chromium_path and os.path.exists(chromium_path) else None

        warmup_before = proxy_obj.get_total_bytes() if proxy_obj else 0
        if config.ENABLE_SAVE_DATA:
            await warmup_static_cache(pw, proxy_config=proxy_config, exe_path=exe_path, cb=cb)
        warmup_after = proxy_obj.get_total_bytes() if proxy_obj else 0

        browser, ctx, fp, stats = await new_fingerprint_context(
            pw, headless=headless,
            proxy_config=proxy_config,
            exe_path=exe_path,
            slow_mo=config.SLOW_MO,
            enable_save_data=config.ENABLE_SAVE_DATA,
        )
        if stats and proxy_obj and hasattr(stats, "set_proxy_bridge"):
            stats.set_proxy_bridge(proxy_obj)
            stats.proxy_warmup_bytes = warmup_after - warmup_before
            stats.proxy_startup_bytes = proxy_obj.get_total_bytes() - warmup_after
        BrowserProcessManager.record_descendants(driver_pid)

        # 启动账号时确保从缓存载入历史 2FA 密钥并挂载实时捕获回调
        if not getattr(account, "totp_secret", ""):
            cached_totp = get_cached_totp(account.email)
            if cached_totp:
                account.totp_secret = cached_totp
                _emit(cb, f"  💾 从本地持久化缓存载入 2FA 密钥: {cached_totp[:4]}***")
        if getattr(account, "totp_secret", ""):
            ctx._cached_totp_for_mfa = account.totp_secret

        def _on_secret_captured(secret_val: str):
            if secret_val:
                account.totp_secret = secret_val
                ctx._cached_totp_for_mfa = secret_val
                save_totp_cache(account.email, secret_val)
                _emit(cb, f"  💾 实时捕获并保存 2FA 密钥: {secret_val}")

        ctx._on_totp_captured = _on_secret_captured

        c_ver = fp.get('chrome_ver', fp.get('major_ver', '152'))
        vp_info = fp.get('viewport', {'width': 1920, 'height': 1080})
        tz_info = fp.get('timezone', 'UTC')
        _emit(cb, f"  🖥️  指纹: Chrome/{c_ver} | {vp_info['width']}x{vp_info['height']} | TZ={tz_info}")
        _emit(cb, "  📦 浏览器组件更新/默认应用后台下载已禁用（仅本次浏览器进程）")
        if config.ENABLE_SAVE_DATA:
            _emit(cb, "  🚀 省流量模式已开启（公共静态资源缓存复用，媒体/安装包拦截，认证/API 放行）")
        else:
            _emit(cb, "  🌐 全量资源模式已开启（无拦截，完整下载 Angular 前端、字体及所有依赖资源）")

        page = await ctx.new_page()
        page.set_default_timeout(config.ELEMENT_TIMEOUT)
        try:
            vp_w = fp.get('viewport', {}).get('width', 1920)
            vp_h = fp.get('viewport', {}).get('height', 1080)
            await page.mouse.move(
                random.randint(int(vp_w * 0.3), int(vp_w * 0.7)),
                random.randint(int(vp_h * 0.25), int(vp_h * 0.65)),
                steps=random.randint(3, 6)
            )
        except Exception:
            pass

        http_login_ok = False
        if http_cookies:
            injected = 0
            for cookie in http_cookies:
                try:
                    await ctx.add_cookies([cookie])
                    injected += 1
                except Exception:
                    continue
            if injected:
                http_login_ok = True
                _emit(cb, f"  🍪 已注入 {injected}/{len(http_cookies)} 个 HTTP 登录 cookie")
            else:
                _emit(cb, "  ⚠️ HTTP cookie 全部注入失败，回退浏览器登录")

        if mode == "direct_ms":
            # ── 微软账号直提模式：跳过学生认证填表，直接登录 Education Software 页面 ──
            _emit(cb, "  ⚡ 模式: 微软账号 Key 直提（免 Azure 认证）")
            if http_login_ok:
                totp_secret = account.totp_secret or ""
                _emit(cb, "  ⚡ 使用 HTTP 登录会话，跳过浏览器登录")
            else:
                totp_secret = await do_azure_login(
                    page, ctx, account.email, account.password, cb,
                    target_url=config.AZURE_EDU_SOFTWARE_URL,
                    existing_totp_secret=account.totp_secret,
                    proxy_ctrl=proxy_ctrl,
                    recovery_email=account.recovery_email,
                    recovery_inbox_url=account.recovery_inbox_url,
                )
            _emit(cb, "  🔑 登录就绪，直接提取 6 个目标产品的 Key...")
            keys, totp_secret = await extract_all_keys(page, ctx, totp_secret, account.email, cb, proxy_str=proxy_str, proxy_ctrl=proxy_ctrl, keys_out=keys, on_key=_save_key_checkpoint)
            if totp_secret:
                account.totp_secret = totp_secret
                save_totp_cache(account.email, totp_secret)
            got_keys = {k: v for k, v in keys.items() if v}
            failed_keys = [k for k, v in keys.items() if not v]
            _emit(cb, f"\n  📊 提取结果: {len(got_keys)}/{len(config.get_products_to_extract())} 个 key")
            for prod, key in got_keys.items():
                _emit(cb, f"    ✅ {prod[:40]}: {key}")
            for prod in failed_keys:
                _emit(cb, f"    ❌ {prod[:40]}: 未获取")
            success = len(got_keys) > 0
            msg = f"获取 {len(got_keys)}/{len(config.get_products_to_extract())} 个 key"
            if failed_keys:
                msg += f"，失败: {', '.join(p[:20] for p in failed_keys)}"
            result = KeyResult(account=account, success=success,
                               totp_secret=totp_secret, keys=keys, message=msg)
            _persist_result(result)
            return result

        # ── 步骤1: Azure 登录 (Azure 学生认证模式) ─────────────
        if http_login_ok:
            totp_secret = account.totp_secret or ""
            _emit(cb, "  ⚡ 使用 HTTP 登录会话，跳过浏览器登录")
        else:
            totp_secret = await do_azure_login(
                page, ctx, account.email, account.password, cb,
                target_url=getattr(config, "AZURE_SIGNUP_LOGIN_URL", config.AZURE_SIGNUP_URL),
                existing_totp_secret=account.totp_secret,
                proxy_ctrl=proxy_ctrl,
                recovery_email=account.recovery_email,
                recovery_inbox_url=account.recovery_inbox_url,
            )
        if totp_secret:
            account.totp_secret = totp_secret
            save_totp_cache(account.email, totp_secret)

        # ── 步骤2: 确保主动定向到学生认证入口 ──────────────
        # 必须带上 returnUrl 到 studentverification，使微软账号上下文与学生认证严格绑定
        cur_pipeline_url = page.url.lower()
        if "studentverification" not in cur_pipeline_url and "signup?offer=" not in cur_pipeline_url and "signup.azure.com/signup" not in cur_pipeline_url:
            target_redir = config.AZURE_SIGNUP_URL
            _emit(cb, f"  🌐 主动定向至学生认证入口: {target_redir[:80]}")
            try:
                await page.goto(target_redir, wait_until="domcontentloaded", timeout=45000)
            except Exception as e:
                _emit(cb, f"  ⚠️ 导航学生认证入口异常: {e}")

        # 每1秒检测一次，直到出现关键状态字符（最多等3分钟）
        _emit(cb, "  🔍 检测页面状态（每秒轮询，支持卡顿自动刷新）...")
        page_title = ""
        page_headings = ""
        current_url = page.url
        is_already_registered = False
        is_unregistered = False

        last_state_snapshot = ""
        last_change_time = asyncio.get_event_loop().time()
        refresh_count = 0

        for poll_i in range(180):
            current_url = page.url

            # 实时检测是否触发人机拼图验证码
            is_captcha, cap_msg = await check_captcha_present(page)
            if is_captcha:
                raise AzureCaptchaError(f"触发 Azure 人机拼图验证 ({cap_msg})")

            # portal / education 平台检测：排查风控红条与是否需要 Sign up now
            if "portal.azure.com" in current_url or "education.azure.com" in current_url or "azureforeducation" in current_url:
                try:
                    portal_eval = await page.evaluate("""
                        () => {
                            const txt = (document.body ? document.body.innerText : '') || '';
                            const lower = txt.toLowerCase();

                            // 1. 微软账号/教育授权系统级风控红条
                            if (lower.includes('unable to validate your access') ||
                                lower.includes('detecting a problem with your account') ||
                                lower.includes('are a detecting a problem') ||
                                lower.includes('sorry but our systems are detecting a problem') ||
                                lower.includes('sorry but our systems are a detecting a problem') ||
                                lower.includes('无法验证您的访问权限') ||
                                lower.includes('无法验证你的访问权限') ||
                                lower.includes('检测到您的帐户存在问题') ||
                                lower.includes('检测到你的帐户存在问题')) {
                                const m = txt.match(/Transaction\\s*Id:\\s*([a-zA-Z0-9-]+)/i) || txt.match(/事务\\s*ID:\\s*([a-zA-Z0-9-]+)/i);
                                return { risk_blocked: true, tx_id: m ? m[1] : '' };
                            }

                            // 2. 页面明确提示 Sign up now（尚未开通学生订阅 MS-AZR-0170P）
                            if (lower.includes('sign up for azure for students') ||
                                (lower.includes('sign up now') && (lower.includes('students') || lower.includes('education') || lower.includes('credit'))) ||
                                (lower.includes('面向学生的 azure') && lower.includes('立即注册'))) {
                                return { needs_signup: true };
                            }

                            // 3. 检查 Portal 是否真正加载就绪（排除初期的空白骨架 DOM）
                            const isLoaded = !!(
                                document.querySelector('.fxs-topbar') ||
                                document.querySelector('.fxs-blade') ||
                                document.querySelector('[class*="education" i]') ||
                                lower.includes('learning resources') ||
                                lower.includes('学习资源') ||
                                lower.includes('software') ||
                                lower.includes('软件')
                            );
                            return { is_loaded: isLoaded, needs_signup: false, risk_blocked: false };
                        }
                    """)
                except Exception:
                    portal_eval = {}

                if portal_eval.get("risk_blocked"):
                    tx_id = portal_eval.get("tx_id", "")
                    err_msg = f"微软风控拦截: 检测到账号访问校验失败 (unable to validate your access)"
                    if tx_id:
                        err_msg += f" [Transaction Id: {tx_id}]"
                    _emit(cb, f"  ❌ {err_msg}")
                    _emit(cb, "  💡 提示: 微软系统判定当前出口 IP 或账号环境存在异常（请检查代理纯净度或更换优质住宅代理）")
                    raise AzureRiskBlockedError(err_msg, totp=totp_secret)

                if portal_eval.get("needs_signup"):
                    _emit(cb, f"  ⚠️ 处于 Azure 平台但检测到 [Sign up now]（该账号尚未开通学生资格），转入学生认证流程...")
                    is_unregistered = True
                    break

                if portal_eval.get("is_loaded") and poll_i >= 4:
                    # 确保页面渲染稳定（至少经过 4 秒），且无 sign up now 与风控提示
                    is_already_registered = True
                    _emit(cb, f"  ✅ 检测到 Azure 业务管理平台已开通就绪（{poll_i+1}s）: {current_url[:60]}")
                    break

            # 优先通过 DOM 表单节点高频检测未注册 SheerID 学术表单（穿透所有 Frame）
            try:
                targets = [page] + list(page.frames)
                for tgt in targets:
                    fname_loc = tgt.locator(
                        "#sse-vnext-fname-input, #first-name-input, input[id*='fname' i], input[placeholder*='First' i], "
                        "button:has-text('Verify academic status'), button:has-text('验证学术状态'), "
                        "#sse-vnext-submit-button"
                    ).first
                    if await fname_loc.is_visible(timeout=80):
                        is_unregistered = True
                        _emit(cb, f"  ✅ 检测到 SheerID 学术认证表单节点（{poll_i+1}s）")
                        break
                if is_unregistered:
                    break
            except Exception:
                pass

            try:
                info = await page.evaluate("""
                    () => {
                        const title = document.title || '';
                        const headings = [...document.querySelectorAll('h1,h2,h3')]
                            .map(el => el.innerText.trim())
                            .filter(t => t.length > 0 && t.length < 200)
                            .join(' | ');
                        const bodyText = (document.body ? document.body.innerText : '').slice(0, 3000);
                        return { title, headings, bodyText };
                    }
                """)
                page_title    = info.get("title", "").lower()
                page_headings = info.get("headings", "").lower()
                body_sample   = info.get("bodyText", "").lower()
            except Exception:
                page_title = ""
                page_headings = ""
                body_sample = ""

            combined = f"{page_title} {page_headings} {body_sample}"

            # 检查页面是否有推进（在 studentverification 确认中时允许更长等待，避免打断 Angular 异步通信）
            is_confirming = any(k in combined.lower() for k in ("正在确认", "confirming", "setting up", "正在设置"))
            current_snapshot = f"{current_url}|{combined[:200]}"
            if current_snapshot != last_state_snapshot:
                last_state_snapshot = current_snapshot
                last_change_time = asyncio.get_event_loop().time()
            else:
                stagnant = asyncio.get_event_loop().time() - last_change_time
                max_stagnant = 45 if is_confirming else 25
                if stagnant >= max_stagnant and refresh_count < 1:
                    refresh_count += 1
                    last_change_time = asyncio.get_event_loop().time()
                    switched_p = None
                    if proxy_ctrl:
                        try:
                            switched_p = await proxy_ctrl.switch_next()
                        except Exception:
                            pass
                    p_msg = f"，已热切换至代理: {switched_p}" if switched_p else ""
                    _emit(cb, f"  ⚠️ [网络延迟适配] 界面 {int(stagnant)} 秒无响应{p_msg}，重新加载学生认证页面 ({refresh_count}/1)...")
                    try:
                        await page.goto(config.AZURE_SIGNUP_URL, wait_until="domcontentloaded", timeout=25000)
                    except Exception as e:
                        _emit(cb, f"  ⚠️ 重新导航异常: {e}")
                elif stagnant >= max_stagnant and refresh_count >= 1:
                    if account.email and account.totp_secret:
                        save_totp_cache(account.email, account.totp_secret)
                    raise LoginNetworkError("学生认证界面停滞超过 25 秒无响应（疑似网络/代理卡顿），换代理重试", totp=account.totp_secret)

            # 已注册就绪标志 (必须已脱离 studentverification 注册入口，或直接在 Portal 中且无 Sign up now)
            if ("portal.azure.com" in current_url or (
                "studentverification" not in current_url and any(k in combined for k in (
                    "get started", "overview", "welcome", "概览", "欢迎", "开始使用"
                ))
            )):
                try:
                    eval_reg = await page.evaluate("""
                        () => {
                            const txt = (document.body ? document.body.innerText : '') || '';
                            const lower = txt.toLowerCase();

                            // 1. 微软账号/教育授权系统级风控红条
                            if (lower.includes('unable to validate your access') ||
                                lower.includes('detecting a problem with your account') ||
                                lower.includes('are a detecting a problem') ||
                                lower.includes('sorry but our systems are detecting a problem') ||
                                lower.includes('sorry but our systems are a detecting a problem') ||
                                lower.includes('无法验证您的访问权限') ||
                                lower.includes('无法验证你的访问权限') ||
                                lower.includes('检测到您的帐户存在问题') ||
                                lower.includes('检测到你的帐户存在问题')) {
                                const m = txt.match(/Transaction\\s*Id:\\s*([a-zA-Z0-9-]+)/i) || txt.match(/事务\\s*ID:\\s*([a-zA-Z0-9-]+)/i);
                                return { risk_blocked: true, tx_id: m ? m[1] : '' };
                            }

                            // 2. 页面明确提示 Sign up now（尚未开通学生订阅 MS-AZR-0170P）
                            if (lower.includes('sign up for azure for students') ||
                                (lower.includes('sign up now') && (lower.includes('students') || lower.includes('education') || lower.includes('credit'))) ||
                                (lower.includes('面向学生的 azure') && lower.includes('立即注册'))) {
                                return { needs_signup: true };
                            }

                            return { ready: true };
                        }
                    """)
                except Exception:
                    eval_reg = {}

                if eval_reg.get("risk_blocked"):
                    tx_id = eval_reg.get("tx_id", "")
                    err_msg = f"微软风控拦截: 检测到账号访问校验失败 (unable to validate your access)"
                    if tx_id:
                        err_msg += f" [Transaction Id: {tx_id}]"
                    _emit(cb, f"  ❌ {err_msg}")
                    _emit(cb, "  💡 提示: 微软系统判定当前出口 IP 或账号环境存在异常（请检查代理纯净度或更换优质住宅代理）")
                    raise AzureRiskBlockedError(err_msg, totp=totp_secret)

                if eval_reg.get("needs_signup"):
                    _emit(cb, "  ⚠️ 页面提示需开通学生资格 (Sign up now)，转入 SheerID 学生认证流程...")
                    is_unregistered = True
                    break
                elif poll_i >= 4:
                    is_already_registered = True
                    _emit(cb, f"  ✅ 检测到已注册就绪状态（{poll_i+1}s）")
                    break

            # 检测 SheerID 学术核验阶段 或 Your profile 个人资料阶段
            if "signup?offer=" in current_url.lower() or ("signup.azure.com/signup" in current_url.lower() and "/studentverification" not in current_url.lower()) or any(k in (page_headings + " " + page_title.lower()) for k in (
                "academic verification", "verify your academic status", "check your info",
                "学术验证", "验证学术状态", "学生验证", "your profile", "你的个人资料",
                "面向学生的 azure", "azure for students"
            )):
                is_unregistered = True
                _emit(cb, f"  ✅ 检测到需填写学生认证表单（{poll_i+1}s）")
                break

            # 停留超过 20 秒且在 signup.azure.com 页面：判定为待认证学生账号，转入填表
            if poll_i >= 20 and "signup.azure.com" in current_url and "portal.azure.com" not in current_url:
                is_unregistered = True
                _emit(cb, f"  ✅ 页面停留在 Azure 学生注册入口，转入表单自适应填写（{poll_i+1}s）")
                break

            if poll_i % 10 == 0 and poll_i > 0:
                _emit(cb, f"  ⏳ [{poll_i}s] 等待认证页面跳转... url={current_url[:60]}")

            await asyncio.sleep(1)

        _emit(cb, f"  🔍 URL: {current_url[:80]}")
        _emit(cb, f"  🔍 Title: {page_title}")
        _emit(cb, f"  🔍 Headings: {page_headings[:150]}")

        if is_already_registered:
            _emit(cb, "  ℹ️  账号已完成注册，直接提取 key")
            keys, totp_secret = await extract_all_keys(page, ctx, totp_secret, account.email, cb, proxy_str=proxy_str, proxy_ctrl=proxy_ctrl, keys_out=keys, on_key=_save_key_checkpoint)
            if totp_secret and not account.totp_secret:
                account.totp_secret = totp_secret
                _emit(cb, f"  💾 成功捕获并保存 2FA 密钥: {totp_secret}")
            got_keys = {k: v for k, v in keys.items() if v}
            failed_keys = [k for k, v in keys.items() if not v]
            _emit(cb, f"\n  📊 提取结果: {len(got_keys)}/{len(config.get_products_to_extract())} 个 key")
            for prod, key in got_keys.items():
                _emit(cb, f"    ✅ {prod[:40]}: {key}")
            for prod in failed_keys:
                _emit(cb, f"    ❌ {prod[:40]}: 未获取")
            success = len(got_keys) > 0
            msg = f"获取 {len(got_keys)}/{len(config.get_products_to_extract())} 个 key"
            if failed_keys:
                msg += f"，失败: {', '.join(p[:20] for p in failed_keys)}"
            result = KeyResult(account=account, success=success,
                               totp_secret=totp_secret, keys=keys, message=msg)
            _persist_result(result)
            return result

        else:
            # 执行第一阶段 SheerID 学术资格核验与 Offer 订阅开通
            _emit(cb, "  📝 执行 SheerID 学术资格认证...")
            verified = await fill_azure_profile_form(page, account.email, cb)
            if not verified:
                raise SheerIDVerificationError("SheerID 学术资格核验未通过，终止提 Key 流程")
            _emit(cb, "  ✅ 学生学术认证与资格已确认通过，准备进入 Azure Portal 提取 Key...")

        # ── 步骤3: 新开标签页提取所有产品 key ────────────────
        # 直接调用 extract_all_keys，新开标签页直接导航到 software 页面
        _emit(cb, "  🌐 开始提取 key（新开标签页）...")
        keys, totp_secret = await extract_all_keys(page, ctx, totp_secret, account.email, cb, proxy_str=proxy_str, proxy_ctrl=proxy_ctrl, keys_out=keys, on_key=_save_key_checkpoint)
        if totp_secret:
            account.totp_secret = totp_secret
            save_totp_cache(account.email, totp_secret)

        # 统计结果
        got_keys = {k: v for k, v in keys.items() if v}
        failed_keys = [k for k, v in keys.items() if not v]

        _emit(cb, f"\n  📊 提取结果: {len(got_keys)}/{len(config.get_products_to_extract())} 个 key")
        for prod, key in got_keys.items():
            _emit(cb, f"    ✅ {prod[:40]}: {key}")
        for prod in failed_keys:
            _emit(cb, f"    ❌ {prod[:40]}: 未获取")

        success = len(got_keys) > 0
        msg = f"获取 {len(got_keys)}/{len(config.get_products_to_extract())} 个 key"
        if failed_keys:
            msg += f"，失败: {', '.join(p[:20] for p in failed_keys)}"

        result = KeyResult(
            account=account,
            success=success,
            totp_secret=totp_secret,
            keys=keys,
            message=msg,
        )

    except (EmailInputTimeoutError, LoginNetworkError, SheerIDVerificationError, AzureCaptchaError, PortalLoadError) as e:
        saved_totp = getattr(e, 'totp', '') or (totp_secret if ('totp_secret' in locals() and totp_secret) else getattr(account, 'totp_secret', '')) or get_cached_totp(account.email)
        if saved_totp:
            account.totp_secret = saved_totp
            save_totp_cache(account.email, saved_totp)
            _emit(cb, f"  💾 已保存当前账号 2FA 密钥: {saved_totp}")
        if raise_network_retry and not any(keys.values()):
            raise
        _emit(cb, f"  ❌ 处理异常: {e}")
        saved_keys = keys if ('keys' in locals() and isinstance(keys, dict)) else {}
        got_any_keys = bool(any(saved_keys.values()))
        result = KeyResult(
            account=account,
            success=got_any_keys,
            totp_secret=saved_totp,
            keys=saved_keys,
            message=(f"提取到 {len([k for k, v in saved_keys.items() if v])} 个 key，后续异常: {e}" if got_any_keys else str(e))[:200],
        )
    except Exception as e:
        _emit(cb, f"  ❌ 处理异常: {e}")
        saved_totp = (totp_secret if ('totp_secret' in locals() and totp_secret) else getattr(account, 'totp_secret', '')) or get_cached_totp(account.email)
        if saved_totp:
            account.totp_secret = saved_totp
            save_totp_cache(account.email, saved_totp)
            _emit(cb, f"  💾 已保存当前账号 2FA 密钥: {saved_totp}")
        saved_keys = keys if ('keys' in locals() and isinstance(keys, dict)) else {}
        got_any_keys = bool(any(saved_keys.values()))
        result = KeyResult(
            account=account,
            success=got_any_keys,
            totp_secret=saved_totp,
            keys=saved_keys,
            message=(f"提取到 {len([k for k, v in saved_keys.items() if v])} 个 key，后续异常: {e}" if got_any_keys else str(e))[:200],
        )

    finally:
        if 'stats' in locals() and stats:
            try:
                await stats.diagnostics.drain()
            except Exception as error:
                log.debug('流量尺寸收尾失败: %s', type(error).__name__)
            _emit_traffic_summary(stats, proxy_obj, cb)
        
        # 安全优雅关闭（使用 shield 保护不受取消中断）+ 强制杀死所有底层浏览器/驱动子进程
        await safe_close_playwright(
            browser=browser,
            ctx=ctx if 'ctx' in locals() else None,
            pw=pw,
            driver_pid=driver_pid,
            timeout=3.0,
        )

        if proxy_obj:
            try:
                proxy_obj.stop()
            except Exception:
                pass

    # 持久化结果
    _persist_result(result)
    return result


# ── 批量流水线 ────────────────────────────────────────────────
async def run_pipeline(
    accounts: list[Account],
    headless: bool = False,
    proxy_str: str | None = None,
    vless_str: str | None = None,
    cb: ProgressCallback = None,
    account_timeout: int = 900,
    on_result: object = None,
    concurrency: int = 1,
    mode: str = "azure_student",
    batch_index: int = 0,
    total_batches: int = 1,
    overall_offset: int = 0,
    overall_total: int | None = None,
) -> list[KeyResult]:
    """
    批量流水线（支持多进程/多协程并发与代理池轮询分发）。
    mode: 'azure_student' (学生认证+提取) 或 'direct_ms' (微软账号直提)。
    concurrency: 同时并发运行的账号数（默认1，建议2-5）。
    account_timeout: 单账号最大耗时（秒），默认 15 分钟。
    on_result: 单账号完成后的即时回调函数。
    """
    if not accounts:
        return []

    # 解析代理池列表
    proxy_pool = config.parse_proxy_list(proxy_str)
    rotator = ProxyRotator(proxy_pool)
    total = len(accounts)
    concurrency = max(1, min(int(concurrency), 20))

    if proxy_pool:
        _emit(cb, f"🌐 代理池构建完成: 共 {len(proxy_pool)} 个代理节点，将按轮询方式分发给各并发进程")
    else:
        _emit(cb, "🖥️ 代理池为空，将使用直连模式处理")

    batch_tag = f"[批次 {batch_index + 1}/{total_batches}] " if total_batches > 1 else ""
    _emit(cb, f"⚡ {batch_tag}并发限制已设为: {concurrency} 个任务同步进行，当前模式: {'微软账号直提' if mode == 'direct_ms' else 'Azure学生认证'}")

    sem = asyncio.Semaphore(concurrency)
    stop_pipeline_event = asyncio.Event()
    results: list[KeyResult] = []
    results_lock = asyncio.Lock()

    async def _process_single_account(idx: int, account: Account):
        if stop_pipeline_event.is_set():
            return None

        async with sem:
            if stop_pipeline_event.is_set():
                return None

            prefix = f"[{account.email.split('@')[0]}]"

            # 自定义打日志回调，为多并发日志添加前缀标识
            def _account_cb(msg: str):
                _emit(cb, f"{prefix} {msg}")

            curr_proxy, _ = await rotator.get_next_proxy()
            proxy_info = f" | 代理: {curr_proxy}" if curr_proxy else " | 直连"
            display_idx = (overall_offset + idx + 1) if overall_total else (idx + 1)
            display_total = overall_total if overall_total else total
            batch_prefix = f"[批次 {batch_index + 1}/{total_batches}] " if total_batches > 1 else ""
            _emit(cb, f"\n{batch_prefix}{prefix} 🚀 启动任务 ({display_idx}/{display_total}){proxy_info}")
            _emit(cb, f"[{display_idx}/{display_total}] 处理账号: {account.email} 开始处理: {account.email}")

            result = None
            pool_size = len(rotator.proxy_pool)
            # 代理池仅 1 个节点或直连时，无冗余节点可切，在同一卡顿节点上反复重试只会浪费数倍时间；直接 0 重试快速推进
            if pool_size <= 1:
                max_network_retries = 0
                max_login_retries = 0
            else:
                max_network_retries = min(int(getattr(config, "NETWORK_PROXY_RETRIES", 3)), max(2, pool_size - 1))
                max_login_retries = 1
            verify_retry = 0
            network_retry = 0
            partial_keys = {}
            while True:
                try:
                    result = await asyncio.wait_for(
                        process_account(
                            account,
                            headless=headless,
                            proxy_str=curr_proxy,
                            vless_str=vless_str,
                            cb=_account_cb,
                            mode=mode,
                            raise_network_retry=True,
                            proxy_rotator=rotator,
                            keys_out=partial_keys,
                        ),
                        timeout=account_timeout,
                    )
                    break
                except asyncio.CancelledError:
                    _emit(cb, f"{prefix} ⚠️ 任务被取消")
                    raise
                except asyncio.TimeoutError:
                    _emit(cb, f"{prefix} ⏰ 账号处理超时（>{account_timeout}s），已放弃")
                    result = KeyResult(
                        account=account, success=any(partial_keys.values()),
                        totp_secret=getattr(account, 'totp_secret', ''),
                        keys=dict(partial_keys),
                        message=f"账号超时（>{account_timeout}s），保留 {sum(bool(v) for v in partial_keys.values())} 个 key"
                    )
                    _persist_result(result)
                    break
                except Exception as e:
                    saved_totp = getattr(account, 'totp_secret', '') or getattr(e, 'totp', '') or get_cached_totp(account.email)
                    if saved_totp:
                        account.totp_secret = saved_totp
                        save_totp_cache(account.email, saved_totp)
                    totp_msg = f"，已留存 2FA 密钥 ({saved_totp[:6]}...)" if saved_totp else ""
                    err_msg = str(e)
                    err_lower = err_msg.lower()

                    is_captcha_or_sheerid = isinstance(e, (SheerIDVerificationError, AzureCaptchaError))
                    if is_captcha_or_sheerid:
                        if verify_retry < max_login_retries:
                            verify_retry += 1
                            curr_proxy, _ = await rotator.get_next_proxy()
                            retry_proxy_info = f"代理: {curr_proxy}" if curr_proxy else "直连"
                            _account_cb(f"⚠️ [新开浏览器重试] {e}，已关闭旧浏览器{totp_msg}，正在启动全新浏览器重试 ({verify_retry}/{max_login_retries}) | {retry_proxy_info}...")
                            await asyncio.sleep(random.uniform(2.5, 4.0))
                            continue
                        if max_login_retries > 0:
                            _account_cb(f"❌ 全新浏览器重试后仍未通过: {e}")
                        else:
                            _account_cb(f"❌ 遇到验证异常，跳过重试以快速推进后续账号: {e}")
                        result = KeyResult(
                            account=account, success=False, totp_secret=saved_totp,
                            message=f"验证异常: {e}"[:200]
                        )
                        _persist_result(result)
                        break

                    is_net_err = isinstance(e, (EmailInputTimeoutError, LoginNetworkError, PortalLoadError)) or any(
                        k in err_lower for k in (
                            "net::err_", "err_tunnel_connection_failed", "err_connection_reset",
                            "err_connection_closed", "err_proxy_connection_failed", "err_timed_out",
                            "err_connection_refused", "err_empty_response", "err_http2_protocol_error",
                            "err_name_not_resolved", "err_internet_disconnected",
                            "502 bad gateway", "target closed", "browser has been closed",
                            "proxy error", "connection closed", "connection reset", "socket",
                            "timeout", "navigation timeout"
                        )
                    )

                    if is_net_err:
                        is_tunnel_err = any(k in err_msg for k in ["ERR_TUNNEL_CONNECTION_FAILED", "ERR_EMPTY_RESPONSE", "ERR_PROXY", "502 Bad Gateway"])
                        if is_tunnel_err and curr_proxy:
                            _account_cb(f"⚠️  [代理隧道断开/认证失败] 当前代理 {curr_proxy} 拒绝连接或无法访问目标网站！")
                        if isinstance(e, AzureRiskBlockedError):
                            stage = "微软风控拦截"
                        elif isinstance(e, PortalLoadError):
                            stage = "Portal/提 Key 页面"
                        else:
                            stage = "登录页面" if isinstance(e, (EmailInputTimeoutError, LoginNetworkError)) else "网络连接"
                        if network_retry < max_network_retries:
                            network_retry += 1
                            old_proxy = curr_proxy
                            curr_proxy, _ = await rotator.get_next_proxy()
                            retry_proxy_info = f"代理: {curr_proxy}" if curr_proxy else "直连"
                            if old_proxy and curr_proxy == old_proxy:
                                retry_proxy_info += "（代理池仅此一个节点）"
                            _account_cb(f"⚠️ [网络/代理中断] {stage}异常 ({err_msg[:100]}){totp_msg}，关闭浏览器并切换代理重试 ({network_retry}/{max_network_retries}) | {retry_proxy_info}...")
                            await asyncio.sleep(random.uniform(1.5, 3.0))
                            continue
                        if is_tunnel_err and curr_proxy:
                            _account_cb(f"❌ 代理连接失败: 多个代理节点均无法建立连接 (SOCKS5 认证拒绝/流量耗尽)，请检查代理套餐！{totp_msg}")
                        elif max_network_retries > 0:
                            _account_cb(f"❌ 已切换 {max_network_retries} 个代理重试仍失败: {err_msg[:120]}{totp_msg}")
                        else:
                            _account_cb(f"❌ 处理失败，跳过重试以快速推进后续账号: {err_msg[:120]}{totp_msg}")
                        result = KeyResult(
                            account=account, success=False, totp_secret=saved_totp,
                            message=f"{'换代理重试仍' if max_network_retries > 0 else ''}失败: {err_msg}"[:200]
                        )
                        _persist_result(result)
                        break

                    _emit(cb, f"{prefix} ❌ 账号处理异常: {e}")
                    result = KeyResult(
                        account=account, success=False,
                        totp_secret=saved_totp,
                        message=str(e)[:200]
                    )
                    _persist_result(result)
                    break

            if result is not None:
                async with results_lock:
                    results.append(result)

                if on_result and callable(on_result):
                    try:
                        on_result(result)
                    except Exception:
                        pass

                # 检测学校封控——标志熔断停止
                if result.message and "学校已被微软封控" in result.message:
                    _emit(cb, f"\n🚫 [{account.email}] 检测到学校封控，停止后续任务")
                    stop_pipeline_event.set()

            return result

    # 并发并发任务组
    tasks = [asyncio.create_task(_process_single_account(i, acc)) for i, acc in enumerate(accounts)]
    try:
        await asyncio.gather(*tasks, return_exceptions=False)
    except asyncio.CancelledError:
        _emit(cb, "⚠️ 批量并发任务响应中止指令，正在清理退出...")
        for t in tasks:
            if not t.done():
                t.cancel()
        raise
    finally:
        # 全量清理所有可能残留的浏览器与驱动进程
        BrowserProcessManager.cleanup_all()

    return results
