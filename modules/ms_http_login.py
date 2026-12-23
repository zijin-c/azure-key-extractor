"""纯 HTTP 微软账号登录（requests，无浏览器）。

流程：signup.azure.com 登录入口 → AAD → GetCredentialType → MSA 页面
  - 已绑辅助邮箱（OtcLoginEligibleProofs 有 data）→ GetOneTimeCode → 收码 → post.srf(type=27)
  - 否则 → checkpassword → post.srf(type=11) → interrupt/credentialaction → 加邮箱 API → 收码 → activate → 回跳
之后：passkey 跳过 / 安全信息确认 / KMSI / 自动表单链 → signup.azure.com 会话 cookie。

产出的 requests.Session 直接用于后续 Azure studentverification 的 JSON API：
`GET /api/FrontendSettings` 可拿到 sessionId（同时作为 correlationId 请求头）。
"""
from __future__ import annotations

import asyncio
import html as htmllib
import json
import os
import re
import time
from html.parser import HTMLParser
from urllib.parse import parse_qs, quote, urljoin, urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

import config
from modules.aux_email_binding import (_mail_client, aux_address, _poll_code, _store,
                                        emit_aux_mailbox, stored_aux_email)

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

AZURE_SIGNUP_STUDENT_URL = "https://signup.azure.com/studentverification?offerType=1"
AZURE_SIGNUP_LOGIN_URL = (
    "https://signup.azure.com/api/user/login"
    "?returnUrl=https%3A%2F%2Fsignup.azure.com%2Fstudentverification%3FofferType%3D1"
)

AAD_CLIENT = "8e0e8db5-b713-4e91-98e6-470fed0aa4c2"
MSA_SITE_ID = "293577"
MSA_CLIENT = "000000004417ACAE"


# ---------- 页面解析 ----------

def brace_end(s: str, start: int) -> int:
    depth = 0
    instr = False
    esc = False
    for k in range(start, len(s)):
        ch = s[k]
        if instr:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                instr = False
        else:
            if ch == '"':
                instr = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return k
    return -1


def extract_obj_containing(page: str, needle: str) -> dict | None:
    idx = page.find(needle)
    if idx < 0:
        return None
    starts = [i for i, c in enumerate(page[:idx]) if c == "{"]
    for start in reversed(starts[-200:]):
        end = brace_end(page, start)
        if end < 0:
            continue
        frag = page[start:end + 1]
        if needle not in frag:
            continue
        try:
            obj = json.loads(frag)
        except Exception:
            continue
        if isinstance(obj, dict):
            return obj
    return None


def cfg_from_page(page: str) -> dict:
    i = page.find("$Config=")
    if i < 0:
        i = page.find("$Config =")
    if i >= 0:
        start = page.find("{", i)
        end = brace_end(page, start)
        try:
            obj = json.loads(page[start:end + 1])
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    return extract_obj_containing(page, "sPOST_Username") or extract_obj_containing(page, "urlPost") or {}


def raw_field(page: str, name: str) -> str | None:
    m = re.search(r'"%s":"((?:[^"\\]|\\.)*)"' % re.escape(name), page)
    if not m:
        return None
    try:
        return json.loads('"' + m.group(1) + '"')
    except Exception:
        return m.group(1)


def ppft_from_cfg(cfg: dict) -> str:
    tag = cfg.get("sFTTag") or ""
    m = re.search(r'name="PPFT"[^>]*value="([^"]*)"', tag) or \
        re.search(r'value="([^"]*)"[^>]*name="PPFT"', tag)
    return htmllib.unescape(m.group(1)) if m else ""


class FormParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.forms: list[dict] = []
        self._cur: dict | None = None

    def handle_starttag(self, tag, attrs):
        a = {k: (v or "") for k, v in attrs}
        if tag == "form":
            self._cur = {"action": a.get("action", ""), "method": a.get("method", "get").lower(),
                         "id": a.get("id", ""), "name": a.get("name", ""), "inputs": {}}
            self.forms.append(self._cur)
        elif tag == "input" and self._cur is not None:
            name = a.get("name")
            if name:
                self._cur["inputs"][name] = a.get("value", "")

    def handle_endtag(self, tag):
        if tag == "form":
            self._cur = None


def parse_forms(page: str) -> list[dict]:
    p = FormParser()
    try:
        p.feed(page)
    except Exception:
        pass
    return p.forms


def server_data(page: str) -> dict | None:
    i = page.find("var ServerData=")
    if i < 0:
        return None
    start = page.find("{", i)
    end = brace_end(page, start)
    try:
        return json.loads(page[start:end + 1])
    except Exception:
        return None


def is_login_interrupt_page(page: str, url: str) -> bool:
    """ACMA / 邮箱验证等中断页：login.live.com 或 account.live.com/interrupt 域名。"""
    low_url = (url or "").lower()
    if "interrupt" in low_url or "acma" in low_url:
        return True
    return "acmaInitialResponse" in page


class HttpMsLogin:
    """requests 版微软登录；run() 成功后 session 已带 signup.azure.com 会话。"""

    def __init__(self, email: str, password: str, cb=None, proxy: str | None = None,
                 recovery_email: str = "", recovery_inbox_url: str = ""):
        self.email = email
        self.email_l = email.strip().lower()
        self.pwd = password
        self.cb = cb
        self.proxy = proxy
        self.recovery_email = (recovery_email or "").strip()
        self.recovery_inbox_url = (recovery_inbox_url or "").strip()
        self.s = requests.Session()
        self.s.headers.update({
            "User-Agent": UA,
            "Accept-Language": "en-US,en;q=0.9",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        })
        # 代理出口偶发连接抖动时，只对 GET/HEAD 的建连做有限重试；
        # POST 不重试，避免验证码/登录提交被重复发送。
        retry = Retry(
            total=2, connect=2, read=0, status=0,
            allowed_methods=frozenset({"GET", "HEAD"}),
            backoff_factor=0.8,
            raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retry)
        self.s.mount("http://", adapter)
        self.s.mount("https://", adapter)
        # 当前项目的代理统一由本地 DynamicProxyBridge 提供，登录请求复用同一出口。
        if proxy:
            self.s.proxies = {"http": proxy, "https": proxy}
        self.msa_url = ""
        self.logs: list[str] = []

    def say(self, msg: str) -> None:
        self.logs.append(msg)
        if self.cb:
            try:
                self.cb(msg)
            except Exception:
                pass

    # ---------- AAD → MSA ----------
    def aad_to_msa(self) -> tuple[dict, str]:
        r = self.s.get(AZURE_SIGNUP_LOGIN_URL, timeout=40)
        cfg = cfg_from_page(r.text)
        if "urlMsaSignUp" not in r.text:
            r = self.s.get(urljoin(r.url, cfg.get("urlPost", "")), timeout=40)
            cfg = cfg_from_page(r.text)
        self.say(f"  AAD {r.status_code} {r.url[:90]} len={len(r.text)}")
        url_login = cfg.get("urlLogin") or ""
        ctx = url_login.split("ctx=", 1)[1].split("&", 1)[0] if "ctx=" in url_login else ""
        body = {
            "username": self.email_l, "isOtherIdpSupported": True, "checkPhones": False,
            "isRemoteNGCSupported": True, "isCookieBannerShown": False, "isFidoSupported": True,
            "originalRequest": ctx, "country": "US", "forceotclogin": False,
            "isExternalFederationDisallowed": False, "isRemoteConnectSupported": False,
            "federationFlags": 0, "isSignup": False, "flowToken": cfg.get("sFT") or "",
        }
        gct = self.s.post(
            "https://login.microsoftonline.com/common/GetCredentialType?mkt=en-US",
            headers={"canary": cfg.get("apiCanary") or "",
                     "client-request-id": cfg.get("correlationId") or "",
                     "hpgid": "0", "hpgact": "0", "Accept": "application/json",
                     "Content-Type": "application/json; charset=UTF-8",
                     "Origin": "https://login.microsoftonline.com", "Referer": r.url},
            data=json.dumps(body), timeout=40)
        try:
            if_exists = gct.json().get("IfExistsResult")
        except Exception:
            if_exists = "?"
        self.say(f"  GCT {gct.status_code} IfExists={if_exists}")
        idp = raw_field(r.text, "IdpSignInUrl") or cfg.get("urlMsaSignUp") or ""
        msa_url = idp + "&username=" + quote(self.email_l) + "&login_hint=" + quote(self.email_l)
        r = self.s.get(msa_url, timeout=40)
        self.msa_url = r.url
        mcfg = cfg_from_page(r.text)
        self.say(f"  MSA {r.status_code} len={len(r.text)}")
        return mcfg, r.url

    # ---------- 分支 A：密码 + 加辅助邮箱 ----------
    def password_post(self, mcfg: dict):
        cp = self.s.post("https://login.live.com/checkpassword.srf", headers={
            "Accept": "application/json", "Content-Type": "application/json; charset=utf-8",
            "Origin": "https://login.live.com"}, data=json.dumps({
                "username": self.email_l, "password": self.pwd, "checkpasswordflowtoken": "",
            }), timeout=40)
        try:
            vtoken = cp.json().get("vanguardflowtoken", "")
        except Exception:
            vtoken = ""
        self.say(f"  checkpassword {cp.status_code} vanguard={'yes' if vtoken else 'no'}")
        if not vtoken:
            raise RuntimeError("checkpassword failed: " + cp.text[:200])
        ppft = ppft_from_cfg(mcfg)
        form = {
            "ps": "2", "psRNGCDefaultType": "", "psRNGCEntropy": "", "psRNGCSLK": "",
            "canary": "", "ctx": "", "hpgrequestid": "", "PPFT": ppft, "PPSX": "Passport",
            "NewUser": "1", "FoundMSAs": "", "fspost": "0", "i21": "0",
            "CookieDisclosure": "0", "IsFidoSupported": "1", "isSignupPost": "0",
            "isRecoveryAttemptPost": "0", "i13": "0", "login": self.email_l, "loginfmt": self.email_l,
            "type": "11", "LoginOptions": "3", "lrt": "", "lrtPartition": "",
            "hisRegion": "", "hisScaleUnit": "", "cpr": "0", "passwd": self.pwd,
            "vanguardflowtoken": vtoken,
        }
        pr = self.s.post(mcfg["urlPost"], headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Origin": "https://login.live.com"}, data=form, timeout=40)
        self.say(f"  post.srf(password) {pr.status_code} len={len(pr.text)}")
        return pr

    # ---------- 分支 B：Verify your email（辅助邮箱 OTP） ----------
    def verify_email_post(self, mcfg: dict):
        creds = ((mcfg.get("oGetCredTypeResult") or {}).get("Credentials")) or {}
        proofs = creds.get("OtcLoginEligibleProofs") or []
        proof = next((p for p in proofs if p.get("otcEnabled") and p.get("data")), None)
        if not proof:
            return None
        data_token = proof["data"]
        uaid = parse_qs(urlparse(mcfg.get("urlPost") or "").query).get("uaid", [""])[0]
        ppft = ppft_from_cfg(mcfg)
        address = (
            self.recovery_email
            or str(_store().get(self.email).get("aux_email") or "").strip()
            or aux_address(self.email)
        )
        if self.recovery_inbox_url:
            _store().put(self.email, address, inbox_url=self.recovery_inbox_url)
        client = _mail_client()
        not_before = time.time()
        flow_token = ""
        sent = False
        state = None
        for attempt in range(1, 3):
            r = self.s.post(
                "https://login.live.com/GetOneTimeCode.srf",
                params={"id": MSA_SITE_ID, "client_id": MSA_CLIENT, "fci": AAD_CLIENT},
                headers={"Content-Type": "application/x-www-form-urlencoded",
                         "Origin": "https://login.live.com", "Referer": self.msa_url},
                data={"login": self.email_l, "flowtoken": ppft, "purpose": "eOTT_OtcLogin",
                      "channel": "Email", "ChallengeViewSupported": "1", "uaid": uaid,
                      "AltEmailE": data_token, "lcid": "1033", "ProofConfirmation": address},
                timeout=40)
            try:
                j = r.json()
            except Exception:
                j = {}
            state = j.get("State")
            flow_token = j.get("FlowToken") or ""
            self.say(f"  GetOneTimeCode #{attempt} {r.status_code} State={state}")
            if state == 201 and flow_token:
                sent = True
                break
            # 206 = 同账号验证码还在冷却/频控，等一会儿再试一次，不反复打
            if attempt < 2:
                self.say("  ⏳ 验证码冷却中，60 秒后重试一次...")
                time.sleep(60)
        if not sent:
            raise RuntimeError(f"GetOneTimeCode 未放行 (State={state})，验证码冷却中，稍后再试")
        code = asyncio.run(_poll_code(client, address, not_before, 180.0, self.say, page=None))
        self.say(f"  验证码 {code}")
        form = {
            "SentProofIDE": data_token, "ProofConfirmation": address, "ProofType": "1",
            "otc": code, "ps": "3", "psRNGCDefaultType": "", "psRNGCEntropy": "",
            "psRNGCSLK": "", "canary": "", "ctx": "", "hpgrequestid": "",
            "PPFT": flow_token, "PPSX": "Pas", "NewUser": "1", "FoundMSAs": "",
            "fspost": "0", "i21": "0", "CookieDisclosure": "0", "IsFidoSupported": "1",
            "isSignupPost": "0", "isRecoveryAttemptPost": "0", "i13": "0",
            "login": self.email_l, "loginfmt": self.email_l, "type": "27",
            "LoginOptions": "3", "lrt": "", "lrtPartition": "", "hisRegion": "",
            "hisScaleUnit": "", "cpr": "0",
        }
        pr = self.s.post(mcfg["urlPost"], headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Origin": "https://login.live.com", "Referer": self.msa_url}, data=form, timeout=40)
        self.say(f"  post.srf(otc) {pr.status_code} len={len(pr.text)}")
        return pr

    # ---------- 跟随自动表单 ----------
    def follow_forms(self, r: requests.Response, max_steps: int = 20) -> requests.Response:
        for _step in range(max_steps):
            page = r.text or ""
            forms = parse_forms(page)
            # passkey 创建页 → 直接回传 NotAllowedError
            auto = next((f for f in forms if f["inputs"].get("fidoPostUrl")), None)
            if auto:
                pb = auto["inputs"].get("postBackUrl", "")
                data = {
                    "canary": auto["inputs"].get("canary", ""), "authenticator": "",
                    "transports": "", "aaguid": "", "credentialDeviceType": "",
                    "credentialBackedUp": "", "attestationParseError": "",
                    "error_code": "NotAllowedError", "suberror_code": "",
                    "error_message": "The operation either timed out or was not allowed.",
                    "mediation": "", "clientDataJson": "", "attestationObject": "",
                    "credentialId": "", "clientExtensionResults": "", "i19": "",
                }
                self.say("  -> passkey skip")
                r = self.s.post(pb, data=data, headers={
                    "Content-Type": "application/x-www-form-urlencoded"}, timeout=40)
                continue
            # 安全信息确认页（Looks good!）
            if "ProofFreshnessAction" in page and "LooksGood" in page:
                f = next((f for f in forms if "ProofFreshnessAction" in f["inputs"]), None)
                if f is None:
                    raise RuntimeError("LooksGood form not found")
                data = {"ProofFreshnessAction": "LooksGood",
                        "canary": f["inputs"].get("canary", "")}
                self.say("  -> Looks good!")
                r = self.s.post(r.url, data=data, headers={
                    "Content-Type": "application/x-www-form-urlencoded"}, timeout=40)
                continue
            # KMSI「Stay signed in?」
            if '"sPageId":"i5245"' in page:
                kcfg = cfg_from_page(page)
                ppft = ppft_from_cfg(kcfg) or (kcfg.get("sFT") or "")
                action = kcfg.get("urlPost") or r.url
                data = {"PPFT": ppft, "canary": "", "LoginOptions": "1", "type": "28",
                        "hpgrequestid": "", "ctx": ""}
                self.say("  -> KMSI Yes")
                r = self.s.post(action, data=data, headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Origin": "https://login.live.com", "Referer": r.url}, timeout=40)
                continue
            # AAD BssoInterrupt（Redirecting 页）：oPostParams 再次 POST
            if '"oPostParams"' in page:
                pcfg = cfg_from_page(page)
                params = pcfg.get("oPostParams") or {}
                target = pcfg.get("urlPost") or ""
                if target.startswith("/"):
                    target = "https://login.microsoftonline.com" + target
                if params and target:
                    self.say(f"  -> BssoInterrupt {target[:90]}")
                    r = self.s.post(target, data=params, headers={
                        "Content-Type": "application/x-www-form-urlencoded",
                        "Referer": r.url}, timeout=40)
                    continue
            # ACMA 中断页 → 交给 acma() 处理
            if "ServerData" in page and "acmaInitialResponse" in page:
                self.say("  -> ACMA page")
                return r
            cand = self._auto_form(page, forms)
            if cand is not None and cand.get("inputs"):
                action = urljoin(r.url, cand["action"]) if cand["action"] else r.url
                self.say(f"  -> auto form POST {action[:100]}")
                r = self.s.post(action, data=cand["inputs"], headers={
                    "Content-Type": "application/x-www-form-urlencoded"}, timeout=40)
                continue
            self.say(f"  -> stop at {r.status_code} {r.url[:110]} len={len(page)}")
            break
        return r

    @staticmethod
    def _auto_form(page: str, forms: list[dict]) -> dict | None:
        auto_flag = ("DoSubmit" in page or 'name="fmHF"' in page or "name='fmHF'" in page)
        for f in forms:
            if f.get("id") == "fmHF" or f.get("name") == "fmHF":
                return f
        if auto_flag and forms:
            return forms[0]
        for f in forms:
            if f["inputs"] and any(k in f["inputs"] for k in (
                    "error", "state", "code", "pprid", "ipt", "uaid", "canary")):
                return f
        return None

    # ---------- ACMA（Add email） ----------
    def acma(self, r: requests.Response):
        sd = server_data(r.text)
        if not sd:
            return None
        init = sd.get("acmaInitialResponse") or {}
        self.say(f"  acma state={init.get('state')} action={init.get('action')} type={init.get('type')}")
        if init.get("state") != "interactionRequired":
            return "done"
        canary = ((sd.get("acmaInitialConfig") or {}).get("canary")) or sd.get("apiCanary")
        cont = init.get("continuationToken", "")
        methods = (init.get("_embedded") or {}).get("methods") or []
        enroll = None
        for m in methods:
            link = (m.get("_links") or {}).get("enroll") or {}
            if link.get("href"):
                enroll = link["href"]
                break
        if not enroll:
            raise RuntimeError("no enroll link in ACMA page")
        address = self.recovery_email or aux_address(self.email)
        client = _mail_client()
        res = client.ensure_address(address.split("@", 1)[0])
        address = res.get("address") or address
        _store().put(self.email, address, inbox_url=self.recovery_inbox_url)
        self.say(f"  aux address {address} (created={res.get('created')})")
        emit_aux_mailbox(self.email, self.say, address, self.recovery_inbox_url)
        base = "https://account.live.com"
        h = {"canary": canary, "Content-Type": "application/json; charset=utf-8",
             "Accept": "application/json", "Origin": "https://account.live.com",
             "x-ms-apitransport": "fetch", "x-ms-apiversion": "3"}
        not_before = time.time()
        rr = self.s.post(base + enroll, headers=h, data=json.dumps(
            {"email": address, "continuationToken": cont}), timeout=40)
        self.say(f"  enroll {rr.status_code} {rr.text[:140]}")
        j = rr.json()
        code = asyncio.run(_poll_code(client, address, not_before, 180.0, self.say, page=None))
        self.say(f"  验证码 {code}")
        activate = base + ((((j.get("_links") or {}).get("activate") or {}).get("href"))
                           or "/api/v1.0/auth/methods/email/activate")
        ra = self.s.post(activate, headers=h, data=json.dumps({
            "activationDetails": {"displayName": address, "id": address, "otp": code},
            "otp": code, "continuationToken": j.get("continuationToken", cont)}), timeout=40)
        self.say(f"  activate {ra.status_code}")
        ja = ra.json()
        slt = ""
        for hint in (ja.get("clientHints") or []):
            if hint.startswith("slt="):
                slt = hint.split("=", 1)[1]
                break
        cont2 = ja.get("continuationToken") or cont
        r2 = self.s.post(cont2, data={"slt": slt, "canary": canary, "continuationToken": cont2},
                         headers={"Content-Type": "application/x-www-form-urlencoded"}, timeout=40)
        self.say(f"  post-back {r2.status_code} len={len(r2.text)}")
        return r2

    def run_sync(self) -> requests.Response:
        """同步入口：在没有运行中事件循环的线程里调用（内部用 asyncio.run 轮询验证码）。"""
        if self.recovery_email or stored_aux_email(self.email):
            emit_aux_mailbox(self.email, self.say, self.recovery_email, self.recovery_inbox_url)
        mcfg, _ = self.aad_to_msa()
        r = self.verify_email_post(mcfg)
        if r is None:
            r = self.password_post(mcfg)
        r = self.follow_forms(r)
        if server_data(r.text or ""):
            nxt = self.acma(r)
            if isinstance(nxt, requests.Response):
                r = self.follow_forms(nxt)
        self.say(f"  FINAL {r.status_code} {r.url[:140]} len={len(r.text)}")
        return r

    async def run_async(self) -> requests.Response:
        """异步入口：把同步流程丢进线程，事件循环里可直接 await。"""
        import asyncio as _asyncio
        return await _asyncio.to_thread(self.run_sync)

    # 兼容旧调用名
    run = run_sync

    # ---------- 会话产物 ----------
    def cookies(self) -> list[dict]:
        return [{"name": c.name, "value": c.value, "domain": c.domain, "path": c.path}
                for c in self.s.cookies]

    def frontend_settings(self) -> dict:
        """拿 signup.azure.com 的 frontendSettings；其中 sessionId 同时是 correlationId 请求头。"""
        r = self.s.get("https://signup.azure.com/api/FrontendSettings", timeout=40)
        r.raise_for_status()
        return r.json()

    def pw_cookies(self) -> list[dict]:
        """requests cookie jar → Playwright ctx.add_cookies 可接受的列表。"""
        return pw_cookies_from_jar(self.s.cookies)


def pw_cookies_from_jar(jar) -> list[dict]:
    """把 requests 的 cookie jar 转成 Playwright 能接收的 cookie 列表。"""
    out: list[dict] = []
    for c in jar:
        if c.name.startswith("__Host-"):
            # __Host- 前缀必须是 host-only + secure，Playwright 用 url 形式写。
            host = (c.domain or "").lstrip(".")
            out.append({
                "name": c.name, "value": c.value,
                "url": f"https://{host}/", "secure": True,
            })
            continue
        out.append({
            "name": c.name, "value": c.value,
            "domain": c.domain, "path": c.path or "/", "secure": True,
        })
    return out
