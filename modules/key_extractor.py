"""
Azure Education Software Key 提取模块
---------------------------------------
流程:
  1. 访问 portal.azure.com Education Software 页面
  2. 若出现「Terms Acceptance」→ 勾选 checkbox → 点「Accept and continue」
  3. 等待软件列表加载
  4. 对每个目标产品：搜索 → 点击产品名 → 点「View Key」→ 提取 key
  5. 返回 dict {产品名: key}
"""

from utils.task_scope import scoped_data_path

import asyncio
import base64
import logging
import os
import random
import re
import sys
from typing import Callable, Optional, Any
from urllib.parse import urlsplit

import pyotp
from playwright.async_api import Page, BrowserContext, TimeoutError as PWTimeout

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config
from utils.totp_cache import save_totp_cache, get_cached_totp

log = logging.getLogger(__name__)
ProgressCallback = Optional[Callable[[str], None]]

# 同一判定用于搜索、清空、页面就绪及保护 Software 根 blade。
_SOFTWARE_SEARCH_JS = """(i) => {
    const r = i.getBoundingClientRect();
    if (!r.width || !r.height || i.disabled || i.readOnly) return false;
    // 关键：坚决排除顶部全局导航栏与全局搜索框
    if (i.closest('.fxs-topbar, .fxs-header, nav, [role="banner"], [class*="topbar" i]')) return false;
    const label = ((i.placeholder || '') + ' ' + (i.getAttribute('aria-label') || '') + ' ' + (i.name || '') + ' ' + (i.id || '')).toLowerCase();
    if (/search resources|global search|搜索资源|全局搜索/.test(label)) return false;
    // 若当前处于含有顶栏的真实 Azure Portal 中，处于顶栏高度内（top < 55）的输入框一律排除
    if (document.querySelector('.fxs-topbar, .fxs-header, [class*="topbar" i]') && r.top < 55) return false;
    return /search|搜索|筛选|filter/.test(label) || i.type === 'search' ||
        !!i.closest('.ms-SearchBox, [role="search"], [class*="searchBox" i]');
}"""


def _page_targets(page):
    # Playwright 的 frames 已含 main_frame，避免对同一 DOM 执行两次关闭。
    return list(page.frames) or [page]


async def _has_software_search(page):
    for frame in _page_targets(page):
        try:
            if await frame.evaluate(f"() => [...document.querySelectorAll('input')].some({_SOFTWARE_SEARCH_JS})"):
                return True
        except Exception:
            pass
    return False


_TERMS_BANNER_JS = r"""
    () => {
        const txt = (document.body ? document.body.innerText : '') || '';
        const lower = txt.toLowerCase();
        if (lower.includes("couldn't confirm you have accepted") ||
            lower.includes("could not confirm you have accepted") ||
            lower.includes("accept the terms here") ||
            lower.includes("please accept the terms") ||
            lower.includes("terms acceptance") ||
            txt.includes("接受条款") ||
            txt.includes("请在此处接受条款")) {
            return { found: true, text: txt.substring(0, 150) };
        }
        return { found: false };
    }
"""


async def _find_terms_banner(page: Page) -> str:
    """扫描主页面与所有 iframe，返回命中的 Terms 横幅文本摘要，未命中返回空串。"""
    for frame in [page] + list(page.frames):
        try:
            r = await frame.evaluate(_TERMS_BANNER_JS)
            if isinstance(r, dict) and r.get("found"):
                return str(r.get("text") or "Terms Acceptance")
        except Exception:
            pass
    return ""


async def _has_software_products(page: Page) -> bool:
    """判断 Software 列表是否已真正渲染出产品行（且当前不存在 Terms 横幅）。"""
    if await _find_terms_banner(page):
        return False
    _PRODUCTS_JS = """() => {
        const txt = (document.body ? document.body.innerText : '') || '';
        const lower = txt.toLowerCase();
        if (lower.includes("couldn't confirm you have accepted") ||
            lower.includes("could not confirm you have accepted") ||
            lower.includes("accept the terms here") ||
            lower.includes("please accept the terms") ||
            lower.includes("terms acceptance") ||
            txt.includes("接受条款") ||
            txt.includes("请在此处接受条款")) {
            return false;
        }
        const hasTopbar = !!document.querySelector('.fxs-topbar, .fxs-header, [class*="topbar" i]');
        const isVisible = (el) => {
            if (!el) return false;
            const r = el.getBoundingClientRect();
            if (!r.width || !r.height) return false;
            if (el.closest('.fxs-topbar, .fxs-header, nav, [role="banner"], [class*="topbar" i]')) return false;
            if (hasTopbar && r.top < 55) return false;
            return true;
        };

        // Signal 2: 显式微软教育软件产品名（需处于 Software 搜索框或表头上下文中）
        const isSearch = """ + _SOFTWARE_SEARCH_JS + """;
        const inSoftwareView = [...document.querySelectorAll('input')].some(isSearch) ||
            lower.includes('product category') ||
            lower.includes('operating system') ||
            txt.includes('产品类别') ||
            txt.includes('操作系统');
        const productRe = /\\b(windows\\s+(server|11|10)|visual\\s+studio|sql\\s+server|visio\\s+professional|project\\s+professional|access\\s+20\\d\\d|sharepoint\\s+server|system\\s+center|biztalk\\s+server)\\b/i;
        if (inSoftwareView) {
            const items = document.querySelectorAll('a, button, [role="link"], [role="gridcell"], td');
            for (const el of items) {
                if (!isVisible(el)) continue;
                const t = (el.innerText || el.textContent || '').trim();
                if (t && t.length <= 200 && productRe.test(t)) return true;
            }
        }

        // Signal 1: 真实数据行（排除表头、空状态与 0 Items）
        if (/\\b0\\s*items\\b/i.test(lower) || /0\\s*项/.test(txt)) {
            return false;
        }
        const emptyRe = /^(loading|正在加载|no results|no items|0 items|无结果|暂无)/i;
        const rows = document.querySelectorAll('[role="grid"] [role="row"], [role="table"] [role="row"], .ms-DetailsList .ms-DetailsRow, .ms-DetailsRow, table tbody tr');
        for (const row of rows) {
            if (!isVisible(row)) continue;
            if (row.getAttribute('role') === 'columnheader' ||
                row.querySelector('[role="columnheader"], th') ||
                row.closest('thead, .ms-DetailsHeader, [class*="header" i]')) {
                continue;
            }
            const rowTxt = (row.innerText || row.textContent || '').trim();
            if (!rowTxt || emptyRe.test(rowTxt)) continue;
            const cells = [...row.querySelectorAll('[role="gridcell"], td')].filter(isVisible);
            if (cells.length >= 2) return true;
            if (row.classList && row.classList.contains('ms-DetailsRow')) {
                const interactive = [...row.querySelectorAll('a, button, [role="link"], [role="gridcell"], td')].some(
                    el => isVisible(el) && ((el.innerText || el.textContent || '').trim().length >= 5)
                );
                if (interactive) return true;
            }
        }
        return false;
    }"""
    for frame in _page_targets(page):
        try:
            if await frame.evaluate(_PRODUCTS_JS):
                return True
        except Exception:
            pass
    return False

# 目标产品搜索关键词映射（搜索词 → 精确产品名）
_PRODUCT_SEARCH_MAP = {
    "Visio Professional 2021": "Visio",
    "Project Professional 2021 - DVD": "Project",
    "Project Professional 2019": "Project Professional",
    "Windows Server 2025 Standard": "Windows Server 2025 Standard",
    "Windows Server 2022 Standard (updated July 2023)": "Windows Server 2022 Standard",
    "Windows Server 2019 Standard (updated Mar 2023)": "Windows Server 2019 Standard",
    "Windows Server 2025 Datacenter": "Windows Server 2025 Datacenter",
    "Windows Server 2022 Datacenter": "Windows Server 2022 Datacenter",
    "Windows Server 2019 Datacenter": "Windows Server 2019 Datacenter",
    "Windows 11 Education, version 25H2": "Windows 11 Education",
}


def _emit(cb: ProgressCallback, msg: str):
    log.info(msg)
    if cb:
        cb(msg)


class PortalLoadError(RuntimeError):
    """Azure Portal / Education Software 页面因网络/代理卡顿无法正常加载（可换代理重试）。"""
    def __init__(self, msg: str, totp: str = ""):
        super().__init__(msg)
        self.totp = totp or ""


class AzureRiskBlockedError(PortalLoadError):
    """微软系统级风控拦截（无法验证访问权限 / IP风控拒发 Key）。"""
    pass


async def _wait_for_portal_ready(page: Page, cb: ProgressCallback, timeout: int = 45,
                                   totp_secret: str = "", ms_email: str = "", proxy_ctrl: Optional[Any] = None) -> tuple[bool, str]:
    """等待 Azure Portal 完全加载（出现导航栏或搜索框）。
    在等待过程中实时感知 2FA / 登录重定向并自动输入 TOTP 验证码。
    如果超过 30 秒没响应，强制重新导航到 Education Software 页面。
    """
    _EDU_SW_URL = (
        "https://portal.azure.com/#view/Microsoft_Azure_Education"
        "/EducationMenuBlade/~/software"
    )
    _emit(cb, f"  ⏳ 等待 Azure Portal 加载（最多 {timeout} 秒）...")
    start_time = asyncio.get_event_loop().time()
    deadline = start_time + timeout
    retry_done = False
    current_totp = totp_secret

    async def handle_login():
        nonlocal current_totp, start_time
        try:
            new_totp = await asyncio.wait_for(
                _handle_portal_login(page, current_totp, ms_email, cb),
                timeout=max(0, deadline - asyncio.get_running_loop().time()),
            )
        except asyncio.TimeoutError as exc:
            raise PortalLoadError(
                f"Portal 登录/2FA 在 {timeout} 秒内未完成，请检查当前验证页面", totp=current_totp
            ) from exc
        if new_totp:
            current_totp = new_totp
            if ms_email:
                save_totp_cache(ms_email, current_totp)
        start_time = asyncio.get_running_loop().time()

    while asyncio.get_event_loop().time() < deadline:
        cur_url = (page.url or "").lower()

        # 1. 实时检测是否触发微软登录/OAuth/2FA 验证页 (如 login.microsoftonline.com/organizations/oauth2/...)
        if any(k in cur_url for k in ("login.microsoftonline", "login.live.com", "mysignins.microsoft.com")) or await _is_mfa_login_prompt(page):
            _emit(cb, "  🔑 检测到 Portal 登录/2FA 重定向，正在自动处理...")
            # 仅重置渲染等待起点；总截止时间固定，避免登录重定向无限续期。
            await handle_login()
            await asyncio.sleep(1)
            continue

        # 2. 检测 Portal 是否已真正渲染就绪 (排除 bare skeleton)，并检查是否命中风控或待注册
        try:
            eval_res = await page.evaluate("""
                () => {
                    const u = window.location.href.toLowerCase();
                    const is_login = u.includes('login.microsoftonline') ||
                                     u.includes('login.live.com') ||
                                     u.includes('mysignins');
                    if (is_login) return { is_login: true };
                    const txt = (document.body ? document.body.innerText : '') || '';
                    const lower = txt.toLowerCase();

                    // 检测微软风控红条
                    if (lower.includes('unable to validate your access') ||
                        lower.includes('detecting a problem with your account') ||
                        lower.includes('are a detecting a problem') ||
                        lower.includes('sorry but our systems are detecting a problem') ||
                        lower.includes('sorry but our systems are a detecting a problem') ||
                        lower.includes('无法验证您的访问权限') ||
                        lower.includes('无法验证你的访问权限') ||
                        lower.includes('检测到您的帐户存在问题') ||
                        lower.includes('检测到你的帐户存在问题')) {
                        const txMatch = txt.match(/Transaction\\s*Id:\\s*([a-zA-Z0-9-]+)/i) || txt.match(/事务\\s*ID:\\s*([a-zA-Z0-9-]+)/i);
                        return { risk_blocked: true, tx_id: txMatch ? txMatch[1] : '' };
                    }

                    // 尚未开通学生资格提示
                    if (lower.includes('sign up for azure for students') ||
                        (lower.includes('sign up now') && (lower.includes('students') || lower.includes('education') || lower.includes('credit'))) ||
                        (lower.includes('面向学生的 azure') && lower.includes('立即注册'))) {
                        return { needs_signup: true };
                    }

                    const is_ready = !!(
                        document.querySelector('[placeholder*="Search" i]') ||
                        document.querySelector('[aria-label*="Search" i]') ||
                        document.querySelector('[placeholder*="搜索"]') ||
                        document.querySelector('[aria-label*="搜索"]') ||
                        document.querySelector('.fxs-topbar') ||
                        document.querySelector('[class*="topbar"]') ||
                        document.querySelector('input[type="search"]') ||
                        document.querySelector('[class*="education"]') ||
                        document.querySelector('[class*="software"]') ||
                        txt.includes('Education') ||
                        txt.includes('Software') ||
                        txt.includes('教育') ||
                        txt.includes('软件') ||
                        txt.includes('Microsoft Azure')
                    );
                    return { ready: is_ready };
                }
            """)
            if isinstance(eval_res, dict):
                if eval_res.get("risk_blocked"):
                    tx_id = eval_res.get("tx_id", "")
                    err_msg = f"微软风控拦截: 检测到账号访问校验失败 (unable to validate your access)"
                    if tx_id:
                        err_msg += f" [Transaction Id: {tx_id}]"
                    _emit(cb, f"  ❌ {err_msg}")
                    _emit(cb, "  💡 提示: 微软系统判定当前出口 IP 或账号环境存在异常（请检查代理纯净度或更换优质住宅代理）")
                    raise AzureRiskBlockedError(err_msg, totp=current_totp)
                if eval_res.get("needs_signup"):
                    _emit(cb, "  ⚠️ 当前处于 Education 但页面提示需 [Sign up now]（该账号尚未开通学生资格）")
                    raise PortalLoadError("该账号尚未开通 Azure for Students 学生资格（页面提示需点击 Sign up now 注册开通）", totp=current_totp)
                if eval_res.get("ready"):
                    _emit(cb, "  ✅ Azure Portal 已加载")
                    return True, current_totp
        except (AzureRiskBlockedError, PortalLoadError):
            raise
        except Exception:
            pass

        # 超过 30 秒未就绪，强制重新导航/刷新（只重试一次）
        elapsed = asyncio.get_event_loop().time() - start_time
        if elapsed > 30 and not retry_done:
            retry_done = True
            _emit(cb, "  ⚠️  Portal 加载超过 30 秒未就绪，尝试重新导航/刷新...")
            try:
                await page.goto(_EDU_SW_URL, wait_until="domcontentloaded", timeout=25000)
                _emit(cb, "  🔄 已重新导航到 Education Software 页面")
            except Exception as e:
                _emit(cb, f"  ⚠️  重新导航异常: {e}")
            await asyncio.sleep(1.5)

            # 重新导航后可能触发 MFA 登录流程，用已有 secret 处理
            _emit(cb, "  🔍 检查是否需要重新 MFA...")
            if await _is_mfa_login_prompt(page) or urlsplit(page.url).hostname in (
                "login.microsoftonline.com", "login.live.com", "mysignins.microsoft.com"
            ):
                await handle_login()
            continue

        await asyncio.sleep(1)

    if await _is_mfa_login_prompt(page) or urlsplit(page.url).hostname in (
        "login.microsoftonline.com", "login.live.com", "mysignins.microsoft.com"
    ):
        raise PortalLoadError(f"Portal 登录/2FA 在 {timeout} 秒内未完成", totp=current_totp)
    _emit(cb, f"  ⚠️  Portal 加载超过 {timeout} 秒仍未就绪，尝试继续提取...")
    return False, current_totp


async def _is_mfa_setup_page(page: Page) -> bool:
    """检测当前页面是否为 MFA 注册/绑定向导（ProofUp / mysignins / 安装验证器 / 扫码等）。
    注意：严格排除常规登录页（KMSI / Stay signed in / 验证码输入页 / 账号选择器），
    避免将包含安全声明页脚的常规登录页误判为向导。
    """
    try:
        # 不匹配整个 URL：登录页的 returnUrl/redirect_uri 经常包含 proofup。
        # mysignins 域名也会承载登录挑战，必须按可见 DOM 区分。
        return await page.evaluate("""
            () => {
                const bodyTxt = (document.body ? document.body.innerText : '').toLowerCase();
                const isKmsi = bodyTxt.includes('stay signed in') || bodyTxt.includes('保持登录') ||
                               document.querySelector('#idSIButton9') && bodyTxt.includes('do this to reduce the number of times');
                const hasCodeBox = [...document.querySelectorAll(
                    "input[name='otc'], input#idTxtBx_SAOTCC_OTC, input#idTxtBx_OTC, input[name='VerificationCode'], input[autocomplete='one-time-code']"
                )].some(el => el.getClientRects().length && !el.disabled && !el.readOnly);
                if (isKmsi || hasCodeBox) return false;

                const headings = [...document.querySelectorAll('h1, h2, h3, #loginHeader, .text-title, [role="heading"], label, p')]
                    .filter(el => el.getClientRects().length)
                    .map(el => (el.innerText || '').trim().toLowerCase())
                    .filter(t => t.length > 0 && t.length < 150);
                const hText = headings.join(' | ');

                const isHeaderMatch = (
                    hText.includes("let's keep your account secure") ||
                    hText.includes("more information required") ||
                    hText.includes("需要详细信息") ||
                    hText.includes("需要更多信息") ||
                    hText.includes("保护帐户安全") ||
                    hText.includes("保护账户安全") ||
                    hText.includes("install microsoft authenticator") ||
                    hText.includes("start by getting the app") ||
                    hText.includes("获取应用") ||
                    hText.includes("set up your account in app") ||
                    hText.includes("在应用中设置") ||
                    hText.includes("scan the qr code") ||
                    hText.includes("扫描二维码") ||
                    hText.includes("setting up your passkey") ||
                    hText.includes("enter the following into authenticator") ||
                    hText.includes("secret key")
                );
                if (isHeaderMatch) return true;

                const specialBtns = [
                    "input#idSubmit_ProofUp_Redirect",
                    "[data-automationid='set-up-authenticator-app-next-button']"
                ];
                for (const s of specialBtns) {
                    const el = document.querySelector(s);
                    if (el && el.getClientRects().length && !el.disabled) return true;
                }
                // querySelector 不支持 Playwright 的 :has-text()。
                return [...document.querySelectorAll('a, button')].some(el =>
                    el.getClientRects().length && !el.disabled &&
                    /can't scan (the qr code|image)|i want to set up a different method|i want to use a different authenticator app/i.test(el.innerText || '')
                );
            }
        """)
    except Exception:
        return False


async def _is_totp_input_page(page: Page) -> bool:
    """检测页面是否为标准的 2FA 验证码输入/登录挑战页"""
    try:
        return await page.evaluate("""
            () => {
                const sels = [
                    "input[name='otc']", "input#idTxtBx_SAOTCC_OTC", "input#idTxtBx_OTC",
                    "input[name='VerificationCode']", "input#VerificationCode",
                    "input[autocomplete='one-time-code']", "input#otc",
                    "input[data-automationid='otc-input']",
                    "input[placeholder*='code' i]", "input[placeholder*='代码' i]", "input[placeholder*='验证码' i]",
                    "input[aria-label*='code' i]", "input[aria-label*='代码' i]", "input[aria-label*='验证码' i]"
                ];
                for (const s of sels) {
                    const els = document.querySelectorAll(s);
                    for (const el of els) {
                        if (el && (el.offsetWidth > 0 || el.offsetHeight > 0) && !el.disabled && !el.readOnly) return true;
                    }
                }
                return false;
            }
        """)
    except Exception:
        return False


async def _is_mfa_login_prompt(page: Page) -> bool:
    """检测当前页面是否包含 2FA 验证码输入框或 MFA / 登录相关特征。"""
    if (await _is_mfa_setup_page(page)) or (await _is_totp_input_page(page)):
        return True
    try:
        return await page.evaluate("""() => /approve a request|sign in another way|use a verification code|其他登录方式|其他验证方式|使用验证码/i.test(document.body ? document.body.innerText : '')""")
    except Exception:
        return False



async def _search_product(page: Page, search_term: str, cb: ProgressCallback) -> bool:
    """
    在 Education Software 内部搜索框输入产品名。
    关键：排除顶部全局搜索框（'Search resources, services, and docs'）。
    支持多框架穿透 + 彻底清空旧搜索词 + 真实键盘输入与 React 状态同步。
    """
    _FIND_SEARCH_JS = """
        () => {
            const inputs = [...document.querySelectorAll('input')].filter(""" + _SOFTWARE_SEARCH_JS + """);
            if (inputs.length === 0) return false;
            inputs.sort((a, b) => a.getBoundingClientRect().top - b.getBoundingClientRect().top);
            const target = inputs[inputs.length - 1];
            target.focus();
            target.click();
            // 先通过 JS 原生 prototype 清空旧搜索值并触发事件
            const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
            if (setter) setter.call(target, '');
            else target.value = '';
            target.dispatchEvent(new Event('input', {bubbles: true}));
            target.dispatchEvent(new Event('change', {bubbles: true}));
            return true;
        }
    """

    for attempt in range(10):  # 最多等待 5 秒
        if attempt in (2, 5):
            await _close_panel(page)
            await _ensure_software_blade_active(page, cb)
            if attempt == 5 and not await _has_software_search(page):
                _emit(cb, "  🔄 软件搜索框仍不可用，重新加载 Software 页...")
                try:
                    await page.goto(config.AZURE_EDU_SOFTWARE_URL, wait_until="domcontentloaded", timeout=25000)
                except Exception:
                    pass
            await asyncio.sleep(0.2)
        for frame in [page] + list(page.frames):
            try:
                found = await frame.evaluate(_FIND_SEARCH_JS)
                if found:
                    _emit(cb, f"  🔍 搜索: {search_term}")
                    # 键盘全选清空旧搜索词后键入新词
                    await page.keyboard.press("Control+A")
                    await page.keyboard.press("Backspace")
                    await asyncio.sleep(0.08)
                    await page.keyboard.type(search_term, delay=25)
                    await asyncio.sleep(0.08)
                    await page.keyboard.press("Enter")
                    # 等待搜索结果过滤（最多 1.2 秒）
                    await asyncio.sleep(1.2)
                    return True
            except Exception:
                pass
        await asyncio.sleep(0.5)

    _emit(cb, f"  ⚠️  搜索失败: 未能定位到软件搜索输入框 ({search_term})")
    return False


async def _click_product_row(page: Page, product_name: str, cb: ProgressCallback) -> bool:
    """点击产品列表中的产品名（蓝色链接），打开右侧详情面板。支持跨 iframe 与直接定位。"""
    await asyncio.sleep(0.3)

    candidates = []
    candidates.append(product_name)
    short = product_name.split("(")[0].split("-")[0].strip()
    candidates.append(short)
    if "visio" in product_name.lower():
        candidates.extend(["Visio Professional 2021", "Visio Professional", "Visio"])
    if "project" in product_name.lower():
        if "2019" in product_name:
            candidates.extend([
                "Project Professional 2019 - DVD",
                "Project Professional 2019",
                "Project Professional",
                "Project",
            ])
        else:
            candidates.extend(["Project Professional 2021 - DVD", "Project Professional 2021", "Project Professional", "Project"])
    if "windows server" in product_name.lower():
        is_dc = "datacenter" in product_name.lower()
        if is_dc:
            if "2025" in product_name:
                candidates.extend(["Windows Server 2025 Datacenter"])
            if "2022" in product_name:
                candidates.extend(["Windows Server 2022 Datacenter (updated July 2023)", "Windows Server 2022 Datacenter"])
            if "2019" in product_name:
                candidates.extend(["Windows Server 2019 Datacenter (updated Mar 2023)", "Windows Server 2019 Datacenter"])
        else:
            if "2025" in product_name:
                candidates.extend(["Windows Server 2025 Standard"])
            if "2022" in product_name:
                candidates.extend(["Windows Server 2022 Standard (updated July 2023)", "Windows Server 2022 Standard"])
            if "2019" in product_name:
                candidates.extend(["Windows Server 2019 Standard (updated Mar 2023)", "Windows Server 2019 Standard"])
    if "windows 11" in product_name.lower():
        candidates.extend(["Windows 11 Education, version 25H2", "Windows 11 Education", "Windows 11"])

    # 去重保持顺序
    candidates = list(dict.fromkeys(c for c in candidates if c))
    want_azure_edition = "azure edition" in product_name.lower()
    want_datacenter = "datacenter" in product_name.lower()
    want_standard = "standard" in product_name.lower()

    def _row_text_allowed(txt: str) -> bool:
        low = (txt or "").lower()
        if "azure edition" in low and not want_azure_edition:
            return False
        if want_datacenter and "standard" in low and "datacenter" not in low:
            return False
        if want_standard and "datacenter" in low and "standard" not in low:
            return False
        return True

    # 1. 优先使用 Playwright 原生定位器（优先点击 <a>、<button>、[role=link]，防止点到普通表格行空白处）
    for scope in [page] + list(page.frames):
        for cand in candidates:
            for selector in [
                f"a:has-text('{cand}')",
                f"button:has-text('{cand}')",
                f"[role='link']:has-text('{cand}')",
                f"[role='gridcell'] a:has-text('{cand}')",
                f"[role='gridcell'] span:has-text('{cand}')",
                f"text='{cand}'",
            ]:
                try:
                    locator_all = scope.locator(selector)
                    count = min(await locator_all.count(), 5)
                    for idx in range(count):
                        loc = locator_all.nth(idx)
                        if await loc.is_visible(timeout=300):
                            row_txt = (await loc.inner_text(timeout=300) or "").strip()
                            if not _row_text_allowed(row_txt):
                                continue
                            await loc.scroll_into_view_if_needed()
                            await loc.click(force=True)
                            _emit(cb, f"  ✅ 点击产品: {row_txt or cand}")
                            await asyncio.sleep(1.2)
                            return True
                except Exception:
                    pass

    # 2. JS 兜底深度查找与点击
    _CLICK_ROW_JS = """
        (name) => {
            const rows = [...document.querySelectorAll('a, button, [role="link"], [role="gridcell"], span, td')];
            const visible = rows.filter(a => {
                const r = a.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
            });
            const clean = (s) => (s || '').toLowerCase().replace(/[,()\\-–—]/g, ' ').replace(/\\s+/g, ' ').trim();
            const lower = clean(name);
            const wantAzureEdition = lower.includes('azure edition');
            const matches = visible.filter(a => {
                const raw = (a.innerText || a.textContent || '').trim();
                const t = clean(raw);
                if (!t || t.length < 3 || t.length > 250) return false;
                if (t === 'software' || t === 'learning' || t === 'roles'
                    || t === 'github' || t === 'overview' || t === 'need help?' || t === 'education') return false;
                if (t.includes('azure edition') && !wantAzureEdition) return false;
                return t === lower || t.includes(lower);
            });
            if (matches.length > 0) {
                // 优先点击 a、button、[role=link] 等可交互元素
                matches.sort((a, b) => {
                    const tagA = (a.tagName || '').toLowerCase();
                    const tagB = (b.tagName || '').toLowerCase();
                    const scoreA = (tagA === 'a' || tagA === 'button' || a.getAttribute('role') === 'link') ? 0 : 1;
                    const scoreB = (tagB === 'a' || tagB === 'button' || b.getAttribute('role') === 'link') ? 0 : 1;
                    if (scoreA !== scoreB) return scoreA - scoreB;
                    return (a.innerText || '').length - (b.innerText || '').length;
                });
                const target = matches[0];
                target.scrollIntoView({block:'center'});
                target.dispatchEvent(new MouseEvent('mousedown', {bubbles: true, cancelable: true}));
                target.dispatchEvent(new MouseEvent('mouseup', {bubbles: true, cancelable: true}));
                target.click();
                return { ok: true, text: (target.innerText || target.textContent || '').trim().substring(0, 60) };
            }
            return { ok: false };
        }
    """

    for attempt in range(6):
        for frame in page.frames:
            for cand in candidates:
                try:
                    clicked = await frame.evaluate(_CLICK_ROW_JS, cand)
                    if isinstance(clicked, dict) and clicked.get("ok"):
                        _emit(cb, f"  ✅ 点击产品 (JS): {clicked.get('text','')}")
                        await asyncio.sleep(1.2)
                        return True
                except Exception:
                    pass
        await asyncio.sleep(0.5)

    _emit(cb, f"  ⚠️  未找到产品: {product_name[:50]}")
    return False


async def _extract_key_from_panel(page: Page, product_name: str, cb: ProgressCallback,
                                  existing_keys: set[str] | list[str] | None = None) -> str:
    """
    从右侧详情面板提取 Product key。
    特点：
      1. 穿透所有 page.frames（应对 Azure Education 跨域 iframe）
      2. 穿透所有 Shadow DOM（Fast Foundation / Fluent UI 9 现代组件）
      3. 排除已有 key 集合（existing_keys），防止旧产品面板残留在 DOM 中导致误提取
      4. 即使未捕获 View Key 按钮也绝不提前关闭，全程保持动态监控轮询
    """
    _emit(cb, f"  🔑 提取 key: {product_name[:40]}...")

    existing_set = set(k.strip().upper() for k in existing_keys if k) if existing_keys else set()

    # 全方位检查 DOM、Shadow DOM、input、textarea、属性的提取 JS
    _EXTRACT_ALL_KEYS_JS = """
        () => {
            const pattern = /[A-Za-z0-9]{5}[\\s\\u00A0]*[-–—][\\s\\u00A0]*[A-Za-z0-9]{5}[\\s\\u00A0]*[-–—][\\s\\u00A0]*[A-Za-z0-9]{5}[\\s\\u00A0]*[-–—][\\s\\u00A0]*[A-Za-z0-9]{5}[\\s\\u00A0]*[-–—][\\s\\u00A0]*[A-Za-z0-9]{5}/gi;
            const clean = (m) => m ? m.replace(/[\\s\\u00A0\\u200B]+/g, '').replace(/[–—]/g, '-').toUpperCase() : '';
            const results = new Set();

            const addMatches = (text) => {
                if (!text || typeof text !== 'string') return;
                const matches = text.match(pattern);
                if (matches) {
                    for (const m of matches) {
                        const c = clean(m);
                        if (c && c.length === 29) results.add(c);
                    }
                }
            };

            // 1. 直接 innerText 快速扫描
            try {
                if (document.body) addMatches(document.body.innerText);
            } catch(e) {}

            // 2. 递归 DOM 与 Shadow DOM 深度扫描
            function walk(node) {
                if (!node) return;

                if (node.nodeType === Node.TEXT_NODE) {
                    addMatches(node.textContent);
                    return;
                }

                if (node.nodeType === Node.ELEMENT_NODE) {
                    if (node.tagName === 'INPUT' || node.tagName === 'TEXTAREA') {
                        addMatches(node.value);
                        addMatches(node.getAttribute('value'));
                    }

                    for (const attr of ['data-key', 'data-clipboard-text', 'data-value', 'aria-label', 'title']) {
                        addMatches(node.getAttribute(attr));
                    }

                    if (node.shadowRoot) {
                        walk(node.shadowRoot);
                    }
                }

                for (let child = node.firstChild; child; child = child.nextSibling) {
                    walk(child);
                }
            }

            try {
                walk(document.body || document.documentElement);
            } catch(e) {}

            // 3. 检查 5 个连续独立输入框（部分 UI 采用 5x5 分格输入框）
            try {
                const inputs = Array.from(document.querySelectorAll('input')).filter(i => {
                    const v = (i.value || '').trim();
                    return /^[A-Za-z0-9]{5}$/.test(v);
                });
                if (inputs.length >= 5) {
                    for (let i = 0; i <= inputs.length - 5; i++) {
                        const combo = inputs.slice(i, i + 5).map(x => x.value.trim().toUpperCase()).join('-');
                        if (/^[A-Z0-9]{5}-[A-Z0-9]{5}-[A-Z0-9]{5}-[A-Z0-9]{5}-[A-Z0-9]{5}$/.test(combo)) {
                            results.add(combo);
                        }
                    }
                }
            } catch(e) {}

            return Array.from(results);
        }
    """

    # 递归查找并点击 View Key 按钮的 JS（支持 Shadow DOM 穿透与强力事件分发）
    _CLICK_VIEW_KEY_JS = """
        () => {
            const isTarget = (t) => {
                if (!t) return false;
                const lower = t.toLowerCase().replace(/[\\s\\u00A0]+/g, ' ').trim();
                return lower === 'view key' || lower === 'view license key' ||
                       lower === 'get key' || lower === 'show key' ||
                       lower === 'generate key' || lower === 'view product key' ||
                       lower === 'claim key' || lower === 'reveal key' ||
                       lower === '查看密钥' || lower === '查看产品密钥' ||
                       lower === '获取密钥' || lower === '生成密钥' ||
                       lower.includes('view key') || lower.includes('查看密钥') ||
                       lower.includes('get key') || lower.includes('获取密钥') ||
                       lower.includes('generate key') || lower.includes('生成密钥');
            };

            const triggerClick = (b) => {
                b.scrollIntoView({block:'center', behavior:'instant'});
                b.dispatchEvent(new MouseEvent('mousedown', {bubbles: true, cancelable: true}));
                b.dispatchEvent(new MouseEvent('mouseup', {bubbles: true, cancelable: true}));
                b.click();
            };

            function findBtn(root) {
                if (!root) return null;
                const candidates = root.querySelectorAll('button, a, [role="button"], [role="link"], input[type="button"], input[type="submit"], [tabindex="0"]');
                for (const b of candidates) {
                    const r = b.getBoundingClientRect();
                    if (r.width === 0 || r.height === 0) continue;
                    const txt = (b.innerText || b.value || b.textContent || b.getAttribute('aria-label') || b.getAttribute('title') || '').trim();
                    if (isTarget(txt)) {
                        return { btn: b, text: txt };
                    }
                }
                const allEls = root.querySelectorAll('*');
                for (const el of allEls) {
                    if (el.shadowRoot) {
                        const found = findBtn(el.shadowRoot);
                        if (found) return found;
                    }
                }
                return null;
            }

            const found = findBtn(document.body || document.documentElement);
            if (found) {
                triggerClick(found.btn);
                return { ok: true, text: found.text.substring(0, 60) };
            }
            return { ok: false };
        }
    """

    async def _scan_all_frames_for_key() -> str:
        # 0. 优先检测网络层是否遭遇微软 Education 接口风控拒发
        risk_rej = getattr(page, "_network_risk_rejection", None)
        if risk_rej and risk_rej.get("error"):
            ip_str = f" [IP: {risk_rej['ip']}]" if risk_rej.get("ip") else ""
            sess_str = f" [Session: {risk_rej['session'][:8]}]" if risk_rej.get("session") else ""
            err_msg = f"微软风控拦截: Education 提 Key 接口被拒 (GetProductOfferKey rejected because of risk rejection, errorID: 1751){ip_str}{sess_str}"
            _emit(cb, f"  ❌ {err_msg}")
            _emit(cb, "  💡 提示: 微软系统判定当前出口 IP 或账号环境存在异常，接口直接拒绝发 Key（请更换优质住宅代理）")
            raise AzureRiskBlockedError(err_msg)

        # 1. 优先读取网络层实时嗅探到的密钥（不受 DOM 渲染与 Fluent UI 组件库版本影响）
        page_sniffed = getattr(page, "_sniffed_keys", None)
        if page_sniffed:
            for k in reversed(page_sniffed):
                if k and k not in existing_set:
                    _emit(cb, f"  ⚡ 网络层嗅探命中 Product Key: {k}")
                    return k
        ctx = getattr(page, "context", None)
        if ctx and hasattr(ctx, "_sniffed_keys"):
            for k in reversed(ctx._sniffed_keys):
                if k and k not in existing_set:
                    _emit(cb, f"  ⚡ 网络层嗅探命中 Product Key: {k}")
                    return k

        # 2. DOM 与多框架深度扫描
        for frame in page.frames:
            try:
                found_list = await frame.evaluate(_EXTRACT_ALL_KEYS_JS)
                if isinstance(found_list, list):
                    for k in found_list:
                        if k and k not in existing_set:
                            return k
            except Exception:
                pass
        return ""

    async def _click_view_key_in_any_frame() -> dict | None:
        # 1. 优先使用 Playwright 原生 Locator 穿透所有框架
        for scope in [page] + list(page.frames):
            for btn_sel in [
                "button:has-text('View Key')",
                "button:has-text('View key')",
                "button:has-text('Generate Key')",
                "button:has-text('Generate key')",
                "button:has-text('Get Key')",
                "button:has-text('Get key')",
                "button:has-text('View product key')",
                "button:has-text('查看密钥')",
                "button:has-text('生成密钥')",
                "button:has-text('获取密钥')",
                "[role='button']:has-text('View Key')",
                "[role='button']:has-text('View key')",
                "[role='button']:has-text('查看密钥')",
                "a:has-text('View Key')",
                "a:has-text('View key')",
                "a:has-text('查看密钥')",
                "[data-automation-id*='viewKey']",
                "[data-telemetry-id*='view-key']",
            ]:
                try:
                    loc = scope.locator(btn_sel).first
                    if await loc.is_visible(timeout=150):
                        await loc.scroll_into_view_if_needed()
                        await loc.click(force=True)
                        return {"ok": True, "text": btn_sel}
                except Exception:
                    pass

        # 2. JS 穿透 Shadow DOM 兜底
        for frame in page.frames:
            try:
                res = await frame.evaluate(_CLICK_VIEW_KEY_JS)
                if isinstance(res, dict) and res.get("ok"):
                    return res
            except Exception:
                pass
        return None

    # ── 第一阶段：等右侧面板渲染 + 直接尝试提取 key（很多产品打开即展示 key）──
    for attempt in range(6):
        await asyncio.sleep(0.5)
        val = await _scan_all_frames_for_key()
        if val:
            _emit(cb, f"  ✅ 提取到 key（直接可见）: {val}")
            return val

    # ── 第二阶段：查找并点击 View Key 按钮 ──────────────────────
    view_key_clicked = False
    for attempt in range(6):
        click_res = await _click_view_key_in_any_frame()
        if click_res:
            _emit(cb, f"  🔘 已点击 View Key 按钮: '{click_res.get('text')}'")
            view_key_clicked = True
            break
        await asyncio.sleep(0.5)

    if not view_key_clicked:
        _emit(cb, "  ℹ️  未直接匹配到 View Key 按钮，保持面板打开并持续轮询提取...")

    # ── 第三阶段：持续轮询提取 key（最多 36 次 * 0.5s = 18 秒，应对网络延迟）───
    for attempt in range(36):
        await asyncio.sleep(0.5)

        # 扫描所有框架提取 key
        val = await _scan_all_frames_for_key()
        if val:
            _emit(cb, f"  ✅ 提取到 key: {val}")
            return val

        # 若此前未能点击 View Key，后续每隔 3 次尝试重新探测一次按钮（应对按钮延迟加载）
        if not view_key_clicked and attempt % 3 == 0:
            click_res = await _click_view_key_in_any_frame()
            if click_res:
                _emit(cb, f"  🔘 延迟发现并点击 View Key 按钮: '{click_res.get('text')}'")
                view_key_clicked = True
        elif view_key_clicked and attempt > 0 and attempt % 6 == 0:
            # 已点击但 key 迟迟未下发，再次尝试触发点击（防止首次点击事件偶发丢失）
            re_click = await _click_view_key_in_any_frame()
            if re_click:
                _emit(cb, f"  🔘 再次触发 View Key 点击响应...")

    # 失败截图
    ss_dir = scoped_data_path(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "screenshots"))
    os.makedirs(ss_dir, exist_ok=True)
    slug = product_name.replace(" ", "_").replace("/", "_")[:30]
    try:
        await page.screenshot(path=os.path.join(ss_dir, f"key_fail_{slug}.png"))
    except Exception:
        pass
    _emit(cb, f"  ❌ 点击 View Key 后仍未提取到 key")
    return ""


async def _close_panel(page: Page):
    """一次只关闭可确认的产品详情层，保护包含软件搜索框的根 blade。"""
    for frame in _page_targets(page):
        try:
            closed = await frame.evaluate("""(products) => {
                const isSearch = """ + _SOFTWARE_SEARCH_JS + """;
                const layers = [...document.querySelectorAll('.fxs-blade, .ms-Panel, [role="dialog"]')]
                    .filter(el => { const r = el.getBoundingClientRect(); return r.width && r.height; });
                for (const layer of layers.reverse()) {
                    if ([...layer.querySelectorAll('input')].some(isSearch)) continue;
                    const text = layer.innerText || '';
                    const hasProductTitle = [...layer.querySelectorAll('h1, h2, h3, [role="heading"], .fxs-blade-title, .ms-Panel-headerText')]
                        .some(el => products.includes((el.innerText || '').trim()));
                    // 根 Education 层不含产品详情，不能仅凭 blade 数量判断可关闭。
                    if (!hasProductTitle && !/View Key|查看密钥|Product Key|产品密钥|[A-Z0-9]{5}(?:-[A-Z0-9]{5}){4}/i.test(text)) continue;
                    const btn = layer.querySelector('.fxs-blade-close, [data-telemetry-id="blade-close"], .ms-Panel-closeButton, button[aria-label="Close"], button[aria-label="关闭"], button[title="Close"], button[title="关闭"]');
                    if (btn && btn.closest('.fxs-blade, .ms-Panel, [role="dialog"]') === layer) {
                        btn.click();
                        return true;
                    }
                }
                return false;
            }""", list(config.get_products_to_extract()))
            if closed:
                await asyncio.sleep(0.2)
                return
        except Exception:
            pass


async def _clear_search(page: Page):
    """只清空可见的软件搜索框，不点击全局 Clear/Cancel 图标。"""
    for frame in _page_targets(page):
        try:
            focused = await frame.evaluate("""() => {
                const inputs = [...document.querySelectorAll('input')].filter(""" + _SOFTWARE_SEARCH_JS + """);
                if (!inputs.length) return false;
                inputs.sort((a, b) => a.getBoundingClientRect().top - b.getBoundingClientRect().top);
                inputs[inputs.length - 1].focus();
                return true;
            }""")
            if not focused:
                continue
            await page.keyboard.press("Control+A")
            await page.keyboard.press("Backspace")
            await frame.evaluate("""() => {
                const input = document.activeElement;
                if (!input || input.tagName !== 'INPUT' || !(""" + _SOFTWARE_SEARCH_JS + """)(input)) return;
                const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
                setter.call(input, '');
                input.dispatchEvent(new Event('input', {bubbles: true}));
                input.dispatchEvent(new Event('change', {bubbles: true}));
            }""")
            await asyncio.sleep(0.2)
            return
        except Exception:
            pass


_PORTAL_SKIP_SELS = [
    "a#iShowSkip",
    "a:has-text('Skip for now')",
    "button:has-text('Skip for now')",
    "a:has-text('Ask later')",
    "button:has-text('Ask later')",
    "a:has-text('Skip setup')",
    "button:has-text('Skip setup')",
    "a:has-text('Not now')",
    "button:has-text('Not now')",
    "a:has-text('以后再说')",
    "button:has-text('以后再说')",
    "a:has-text('暂不')",
    "button:has-text('暂不')",
    "a:has-text('暂时跳过')",
    "button:has-text('暂时跳过')",
    "a:has-text('稍后再说')",
    "button:has-text('稍后再说')",
]


async def _handle_portal_login(page: Page, totp_secret: str,
                                ms_email: str, cb: ProgressCallback) -> str:
    """
    处理进入 Azure Portal 过程中的微软验证 / 2FA 流程：
    1. 若已在 Azure Portal 业务页面，直接返回；
    2. 若检测到处于 MFA 注册/绑定向导（ProofUp / mysignins / 安装验证器 / 扫码等）：
       - 直接启动完整 _handle_mfa_setup 响应式状态机进行 2FA 注册绑定，捕获并保存 Secret；
    3. 若处于常规 2FA 登录挑战页（Enter code / KMSI 保持登录 / 账号选择）且已有 2FA 密钥：
       - 若出现「以其他方式登录 / Sign in another way」，自动选择「使用验证码 / Use a verification code」；
       - 若出现验证码输入框，通过 pyotp 生成 TOTP 码填入并提交；
       - 若出现「保持登录 (Stay signed in)」，点击「Yes」；
    4. 仅在确认注册向导后调用 _handle_mfa_setup；登录等待超时抛出异常。
    """
    from modules.azure_login import _handle_mfa_setup, _azure_destination_ready, _fill_totp_code

    secret = totp_secret or (get_cached_totp(ms_email) if ms_email else "") or getattr(getattr(page, "context", None), "_captured_totp_secret", "")
    _EDU_SW_URL = (
        "https://portal.azure.com/#view/Microsoft_Azure_Education"
        "/EducationMenuBlade/~/software"
    )

    cur_u = (page.url or "").lower()
    if await _azure_destination_ready(page, cur_u):
        return secret

    async def run_setup():
        res = await _handle_mfa_setup(page, cb, existing_secret=secret, ms_email=ms_email)
        result_secret = res or secret
        if res and ms_email:
            save_totp_cache(ms_email, res)
        # 状态机返回 Secret 只代表持有密钥；它在轮询耗尽时也会这样返回。
        if await _is_mfa_setup_page(page):
            raise PortalLoadError("MFA 注册向导尚未完成，已停止重复启动注册流程", totp=result_secret)
        if result_secret and urlsplit(page.url or "").hostname == "mysignins.microsoft.com" and not await _is_mfa_login_prompt(page):
            _emit(cb, "  🔄 MFA 向导已退出，导航进入 Azure Education Software 页面...")
            try:
                await page.goto(_EDU_SW_URL, wait_until="domcontentloaded", timeout=25000)
            except Exception:
                pass
        return result_secret

    # 两类账号共用页面等待：已有密钥走登录挑战，首次绑定等待真实注册界面。
    if secret:
        _emit(cb, "  🔑 已有 2FA 密钥，执行快速 TOTP 登录验证...")
    else:
        _emit(cb, "  ⏳ 尚无 2FA 密钥，等待登录跳转或首次 MFA 注册页面...")
    last_submitted_code = ""
    for _attempt in range(90):  # 为慢速重定向保留等待时间；外层还有总超时。
        await asyncio.sleep(0.5)
        cur_u = (page.url or "").lower()

        # 1. 业务页就绪
        if await _azure_destination_ready(page, cur_u):
            _emit(cb, "  ✅ 已进入 Azure Portal")
            return secret

        try:
            body_lower = (await page.evaluate("() => (document.body ? document.body.innerText : '').toLowerCase()")) or ""
        except Exception:
            body_lower = ""

        # 2. 账号选择器 (Pick an account)
        if "pick an account" in body_lower or "choose an account" in body_lower:
            _emit(cb, "  👆 出现账号选择器，选择已登录账号...")
            for sel in [f"div:has-text('{ms_email}')", f"small:has-text('{ms_email}')", "[data-test='account-item']", "#tilesHolder .table"]:
                try:
                    loc = page.locator(sel).first
                    if await loc.is_visible(timeout=200):
                        await loc.click(force=True)
                        await asyncio.sleep(0.8)
                        break
                except Exception:
                    pass
            continue

        # 3. 保持登录 (Stay signed in / KMSI)
        if "stay signed in" in body_lower or "kmsi" in cur_u or "保持登录" in body_lower:
            _emit(cb, "  ✅ 点击「保持登录 (Yes)」...")
            await _click_first_visible(page, [
                "input#idSIButton9", "button#idSIButton9",
                "input[type='submit'][value='Yes']", "button:has-text('Yes')",
                "input[type='submit'][value='是']", "button:has-text('是')"
            ], timeout=2000)
            await asyncio.sleep(1.0)
            if await _azure_destination_ready(page, page.url or ""):
                _emit(cb, "  ✅ 已进入 Azure Portal")
                return secret
            continue

        # 3b. 安全信息确认 (Looks good!)
        if any(k in body_lower for k in (
            "is your security info still accurate",
            "security info still accurate",
            "安全信息是否仍然准确",
            "安全信息是否仍然正确",
            "安全信息仍是最新的吗",
            "安全信息是否仍为最新",
        )):
            if await _click_first_visible(page, [
                "input#iLooksGood",
                "input[value*='Looks good']",
                "button:has-text('Looks good')",
                "button:has-text('看起来不错')",
                "button:has-text('确认')",
            ], timeout=1000):
                _emit(cb, "  ✅ 已确认安全信息仍然有效（Looks good!）")
                await asyncio.sleep(0.8)
                continue

        # 3c. Passkey 通行密钥引导页跳过
        if "/fido/" in cur_u or (
            "passkey" in body_lower and any(k in body_lower for k in (
                "set up a passkey", "create a passkey", "add a passkey",
                "set up passkey", "passkey setup", "setting up your passkey",
                "设置通行密钥",
            ))
        ):
            if await _click_first_visible(
                page,
                _PORTAL_SKIP_SELS + [
                    "button:has-text('Skip')",
                    "button:has-text('Cancel')",
                    "button:has-text('No thanks')",
                    "a:has-text('Skip')",
                    "button:has-text('跳过')",
                    "button:has-text('取消')",
                ],
                timeout=1000,
            ):
                _emit(cb, "  ⏭️ 已跳过 Portal 通行密钥（passkey）提示")
                await asyncio.sleep(0.8)
                continue

        # 3d. 已有 2FA 密钥时，优先跳过额外的安全提示 / ProofUp 引导页
        if secret and any(k in body_lower for k in (
            "skip for now", "ask later", "skip setup",
            "以后再说", "暂不", "暂时跳过", "稍后再说",
            "let's keep your account secure", "more information required",
            "需要详细信息", "需要更多信息", "保护帐户安全", "保护账户安全",
        )):
            if await _click_first_visible(page, _PORTAL_SKIP_SELS, timeout=800):
                _emit(cb, "  ⏭️ 已有 2FA 密钥，点击「Skip for now / 暂不」跳过额外安全引导...")
                await asyncio.sleep(1.0)
                if await _azure_destination_ready(page, page.url or ""):
                    _emit(cb, "  ✅ 已进入 Azure Portal")
                    return secret
                continue

        # 4. 切换到「使用验证码」选项 (若停留在 Authenticator 手机推送界面)
        if any(k in body_lower for k in ("approve a request", "check your mobile device", "sign in another way", "其他登录方式", "其他验证方式")):
            for sw_sel in [
                "a:has-text('Sign in another way')", "button:has-text('Sign in another way')",
                "a:has-text('其他登录方式')", "a:has-text('其他验证方式')",
                "a:has-text('I can\\'t use my Microsoft Authenticator app right now')",
                "button:has-text('I can\\'t use my Microsoft Authenticator app right now')",
            ]:
                try:
                    loc = page.locator(sw_sel).first
                    if await loc.is_visible(timeout=150):
                        _emit(cb, "  🔀 点击「以其他方式登录 / Sign in another way」...")
                        await loc.click(force=True)
                        await asyncio.sleep(0.8)
                        break
                except Exception:
                    pass

            for pick_sel in [
                "[data-value='PhoneAppOTP']",
                "div:has-text('Use a verification code')", "span:has-text('Use a verification code')",
                "div:has-text('使用验证码')", "span:has-text('使用验证码')",
                "a:has-text('Enter a code from an authenticator app')",
                "a:has-text('Use a verification code')",
            ]:
                try:
                    loc = page.locator(pick_sel).first
                    if await loc.is_visible(timeout=150):
                        _emit(cb, "  🔀 选择「使用验证码 / Use a verification code」...")
                        await loc.click(force=True)
                        await asyncio.sleep(0.8)
                        break
                except Exception:
                    pass

        # 5. 已绑定账号使用原密钥验证；没有密钥的挑战页不能当成注册页。
        if await _is_totp_input_page(page):
            if not secret:
                raise PortalLoadError("页面要求已有 2FA 验证码，但未找到该账号的密钥，请提供原 2FA 密钥")
            code = pyotp.TOTP(secret).now()
            if code == last_submitted_code:
                continue
            filled = await _fill_totp_code(page, code, cb, submit=False)
            if filled:
                last_submitted_code = code
                _emit(cb, "  🔢 已填入 TOTP 码，正在提交验证...")
                await asyncio.sleep(0.3)
                submitted = await _click_first_visible(page, [
                    "button#idSubmit_SAOTCC_Continue", "input#idSubmit_SAOTCC_Continue",
                    "input#idSIButton9", "button#idSIButton9",
                    "button:has-text('Verify')", "input[value='Verify']",
                    "button:has-text('Next')", "input[value='Next']",
                    "button:has-text('验证')", "button:has-text('下一步')"
                ], timeout=2000)
                if not submitted:
                    await page.keyboard.press("Enter")
                # 提交后实时监测后续状态（进入 Portal、出现 KMSI 或跳过安全引导，最多 6 秒）
                for _wait_post in range(12):
                    await asyncio.sleep(0.5)
                    cur_u_post = (page.url or "").lower()
                    if await _azure_destination_ready(page, cur_u_post):
                        _emit(cb, "  ✅ TOTP 验证通过，已进入 Azure Portal")
                        return secret
                    try:
                        body_post = (await page.evaluate("() => (document.body ? document.body.innerText : '').toLowerCase()")) or ""
                    except Exception:
                        body_post = ""
                    if "stay signed in" in body_post or "kmsi" in cur_u_post or "保持登录" in body_post:
                        _emit(cb, "  ✅ 出现「保持登录 (Stay signed in)」，点击「Yes」...")
                        await _click_first_visible(page, [
                            "input#idSIButton9", "button#idSIButton9",
                            "input[type='submit'][value='Yes']", "button:has-text('Yes')",
                            "input[type='submit'][value='是']", "button:has-text('是')"
                        ], timeout=2000)
                        await asyncio.sleep(1.0)
                        if await _azure_destination_ready(page, page.url or ""):
                            _emit(cb, "  ✅ 已进入 Azure Portal")
                            return secret
                        break
                    if secret and any(k in body_post for k in (
                        "skip for now", "ask later", "skip setup",
                        "以后再说", "暂不", "暂时跳过", "稍后再说",
                    )):
                        if await _click_first_visible(page, _PORTAL_SKIP_SELS, timeout=800):
                            _emit(cb, "  ⏭️ 已有 2FA 密钥，点击「Skip for now / 暂不」跳过额外安全引导...")
                            await asyncio.sleep(1.0)
                            if await _azure_destination_ready(page, page.url or ""):
                                _emit(cb, "  ✅ 已进入 Azure Portal")
                                return secret
                            break
                continue

        # 6. 只有可见的注册界面才进入首次绑定流程。
        if await _is_mfa_setup_page(page):
            _emit(cb, "  🔐 页面重定向至 MFA 注册向导，启动 MFA 注册流程...")
            return await run_setup()
    # 加载中、登录验证超时都不代表需要重新注册。
    location = urlsplit(page.url or "")
    raise PortalLoadError(
        f"Portal 登录验证未完成（{location.hostname or ''}{location.path}），未检测到可完成的验证流程", totp=secret
    )


async def _click_first_visible(page: Page, selectors: list, timeout: int = 4000) -> bool:
    """按顺序尝试点击第一个可见的选择器，带超时保护与 force 点击。"""
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if await loc.is_visible(timeout=timeout):
                await loc.scroll_into_view_if_needed()
                await loc.click(timeout=timeout, force=True)
                return True
        except Exception:
            continue
    return False


_TOTP_SECRET_BLACKLIST_WORDS = (
    "SKIP", "MAIN", "CONTENT", "AUTHENTICATOR", "AUTHENTICAT", "MICROSOFT",
    "ACCOUNT", "SETUP", "CANTSCAN", "QRCODE", "COPY", "ENTER",
    "CODE", "MANUALLY", "ENGLISH", "PRIVACY", "TERMS", "HELP",
    "ENABLE", "JAVASCRIPT", "RUNTHISAPP", "BROWSER", "SIGNIN",
    "PASSWORD", "SECURITY", "NOTIFICATION", "VERIFICATION",
    "IDENTITY", "CONDITIONS", "FEEDBACK", "LANGUAGE", "MORE",
    "OPTIONS", "CONTINUE", "CANCEL", "SUBMIT", "FINISH", "DONE",
    "BACK", "NEXT", "PROTECTION", "REGISTER", "PORTAL",
    "UNIVERSITY", "STUDENT", "EDUCATION", "AZURE", "COMMUNITY",
    "SUPPORT", "LEGAL", "CONTACT", "OFFICE", "WINDOWS", "DEFAULT",
    "BUTTON", "TITLE", "LABEL", "INPUT", "ACTION", "NOSCRIPT",
    "YOUNEEDTOENABLE", "FOLLOWING", "SCANNER", "SELECT", "ACCOUNTNAME",
    "SECRETKEY", "COPYNAME", "COPYKEY", "ENTERCODE", "OPENTHEQR"
)


def _is_valid_totp_secret(candidate: str | None) -> bool:
    """校验候选字符串是否为合法的 TOTP Base32 密钥。"""
    if not candidate:
        return False
    clean = re.sub(r"[\s-]+", "", candidate.upper())
    clean = re.sub(r"^SECRET\s*KEY\s*:?\s*", "", clean)
    clean = re.sub(r"(?:COPYKEY|COPY|COPYNAME)$", "", clean)
    if len(clean) < 16 or len(clean) > 64:
        return False
    if not re.fullmatch(r"[A-Z2-7]+", clean):
        return False
    if any(bw in clean for bw in _TOTP_SECRET_BLACKLIST_WORDS):
        return False
    try:
        padding = "=" * ((8 - len(clean) % 8) % 8)
        decoded = base64.b32decode(clean + padding, casefold=True)
        if len(decoded) < 10:
            return False
        pyotp.TOTP(clean).now()
        return True
    except Exception:
        return False


async def _extract_secret_key_robust(page: Page, cb: ProgressCallback) -> str:
    """从「Enter the following into Authenticator」页提取 Secret key (优先使用网络层捕获，若无则精确定位 Secret Key 标签/容器，严格排除任何长文本与黑名单单词)。"""
    captured = getattr(getattr(page, "context", None), "_captured_totp_secret", "") or getattr(page, "_captured_totp_secret", "")
    if captured and _is_valid_totp_secret(captured):
        return captured
    for try_i in range(15):
        await asyncio.sleep(1)
        try:
            candidate = await page.evaluate(r"""
                () => {
                    const BLACKLIST = [
                        'SKIP', 'MAIN', 'CONTENT', 'AUTHENTICATOR', 'AUTHENTICAT', 'MICROSOFT',
                        'ACCOUNT', 'SETUP', 'CANTSCAN', 'QRCODE', 'COPY', 'ENTER',
                        'CODE', 'MANUALLY', 'ENGLISH', 'PRIVACY', 'TERMS', 'HELP',
                        'ENABLE', 'JAVASCRIPT', 'RUNTHISAPP', 'BROWSER', 'SIGNIN',
                        'PASSWORD', 'SECURITY', 'NOTIFICATION', 'VERIFICATION',
                        'IDENTITY', 'CONDITIONS', 'FEEDBACK', 'LANGUAGE', 'MORE',
                        'OPTIONS', 'CONTINUE', 'CANCEL', 'SUBMIT', 'FINISH', 'DONE',
                        'BACK', 'NEXT', 'PROTECTION', 'REGISTER', 'PORTAL',
                        'UNIVERSITY', 'STUDENT', 'EDUCATION', 'AZURE', 'COMMUNITY',
                        'SUPPORT', 'LEGAL', 'CONTACT', 'OFFICE', 'WINDOWS', 'DEFAULT',
                        'BUTTON', 'TITLE', 'LABEL', 'INPUT', 'ACTION', 'NOSCRIPT',
                        'YOUNEEDTOENABLE', 'FOLLOWING', 'SCANNER', 'SELECT', 'ACCOUNTNAME',
                        'SECRETKEY', 'COPYNAME', 'COPYKEY', 'ENTERCODE', 'OPENTHEQR'
                    ];
                    const clean = (s) => (s || '').trim().replace(/[\s-]+/g, '').toUpperCase();
                    const isBase32 = (s) => {
                        if (!s || s.length < 16 || s.length > 64) return false;
                        if (!/^[A-Z2-7]+$/.test(s)) return false;
                        for (const w of BLACKLIST) {
                            if (s.includes(w)) return false;
                        }
                        return true;
                    };

                    const allEls = [...document.querySelectorAll('*')];

                    // 策略1: 定位「Secret key:」文字节点，从其相邻兄弟元素或父容器中提取密钥值
                    for (const el of allEls) {
                        if (el.children.length > 3) continue;
                        const txt = (el.innerText || el.textContent || '').trim().toLowerCase();
                        if (txt === 'secret key:' || txt === 'secret key' || txt.startsWith('secret key:')) {
                            // 1.1 检查后续兄弟节点
                            let sib = el.nextElementSibling;
                            while (sib) {
                                const sTxt = clean(sib.innerText || sib.textContent || sib.value || '');
                                if (isBase32(sTxt)) return sTxt;
                                const innerEls = sib.querySelectorAll('*');
                                for (const inner of innerEls) {
                                    if (inner.children.length === 0) {
                                        const cTxt = clean(inner.innerText || inner.textContent || '');
                                        if (isBase32(cTxt)) return cTxt;
                                    }
                                }
                                sib = sib.nextElementSibling;
                            }

                            // 1.2 检查父级容器中排除 "Secret key" 后的文本
                            let parent = el.parentElement;
                            for (let depth = 0; depth < 4 && parent; depth++) {
                                const pText = parent.innerText || parent.textContent || '';
                                const m = pText.match(/secret\s*key\s*[:：]?\s*([a-zA-Z2-7\s-]{16,64})/i);
                                if (m) {
                                    const candidate = clean(m[1].replace(/copy.*$/i, '').replace(/复制.*$/i, ''));
                                    if (isBase32(candidate)) return candidate;
                                }
                                for (const child of parent.querySelectorAll('*')) {
                                    if (child.children.length === 0) {
                                        const cTxt = clean(child.innerText || child.textContent || '');
                                        if (isBase32(cTxt)) return cTxt;
                                    }
                                }
                                parent = parent.parentElement;
                            }
                        }
                    }

                    // 策略2: 定位「Copy key」/「复制密钥」按钮，取其前序或关联容器元素
                    for (const el of allEls) {
                        const txt = (el.innerText || el.textContent || el.getAttribute('aria-label') || '').trim().toLowerCase();
                        if (txt === 'copy key' || txt === '复制密钥' || txt.includes('copy key')) {
                            let prev = el.previousElementSibling;
                            while (prev) {
                                const pTxt = clean(prev.innerText || prev.textContent || prev.value || '');
                                if (isBase32(pTxt)) return pTxt;
                                prev = prev.previousElementSibling;
                            }
                            let parent = el.parentElement;
                            if (parent) {
                                for (const child of parent.querySelectorAll('*')) {
                                    if (child.children.length === 0) {
                                        const cTxt = clean(child.innerText || child.textContent || '');
                                        if (isBase32(cTxt)) return cTxt;
                                    }
                                }
                            }
                        }
                    }

                    // 策略3: 优先从专有属性与元素查找
                    const specificEls = document.querySelectorAll(
                        "[id*='secret' i], [data-bind*='secret' i], [data-testid*='secret' i], code, pre, .secret-key, input[readonly], [aria-label*='secret' i]"
                    );
                    for (const el of specificEls) {
                        if (el.closest('noscript, script, style, header, footer, nav')) continue;
                        const val = clean(el.value || el.innerText || el.textContent || el.getAttribute('data-value') || el.getAttribute('aria-label') || '');
                        if (isBase32(val)) return val;
                    }

                    // 策略4: 全文严格正则匹配 "Secret key: XXXXX"
                    const bodyText = (document.body ? (document.body.innerText || document.body.textContent || '') : '');
                    const m = bodyText.match(/Secret\s*key\s*[:：]?\s*([a-zA-Z2-7\s-]{16,64})/i);
                    if (m) {
                        const candidate = clean(m[1].replace(/copy.*$/i, '').replace(/复制.*$/i, ''));
                        if (isBase32(candidate)) return candidate;
                    }

                    // 策略5: 单独独立的叶子文本节点（内容完全就是 16~32 位的纯 Base32，绝不从句子中切词）
                    const walker = document.createTreeWalker(
                        document.body || document.documentElement,
                        NodeFilter.SHOW_TEXT,
                        {
                            acceptNode: (node) => {
                                const p = node.parentElement;
                                if (!p) return NodeFilter.FILTER_REJECT;
                                const tag = p.tagName.toLowerCase();
                                if (tag === 'script' || tag === 'noscript' || tag === 'style' || tag === 'header' || tag === 'footer' || tag === 'nav') {
                                    return NodeFilter.FILTER_REJECT;
                                }
                                const r = p.getBoundingClientRect();
                                if (r.width === 0 || r.height === 0) return NodeFilter.FILTER_REJECT;
                                const s = window.getComputedStyle(p);
                                if (s.display === 'none' || s.visibility === 'hidden' || s.opacity === '0') {
                                    return NodeFilter.FILTER_REJECT;
                                }
                                return NodeFilter.FILTER_ACCEPT;
                            }
                        }
                    );
                    let node;
                    while (node = walker.nextNode()) {
                        const raw = (node.textContent || '').trim();
                        const c = clean(raw);
                        if (/^[A-Z2-7]{16,32}$/.test(c) && isBase32(c)) {
                            return c;
                        }
                    }

                    return '';
                }
            """)
            if candidate and _is_valid_totp_secret(candidate):
                return candidate.replace(" ", "").replace("-", "").upper()
        except Exception as e:
            if try_i == 0:
                _emit(cb, f"  ⚠️  JS 提取异常: {e}")

    return ""


async def _ensure_software_blade_active(page: Page, cb: ProgressCallback = None) -> bool:
    """
    确保当前处于 Education 的 Software (软件) 子页面。
    若停留在 Overview (概览) 或其他标签，自动在左侧菜单中定位并点击「Software / 软件」。
    """
    for frame in [page] + list(page.frames):
        try:
            res = await frame.evaluate("""
                () => {
                    // 1. 如果内部软件搜索框已存在，说明已经在 Software 页面
                    const isSoftwareSearch = """ + _SOFTWARE_SEARCH_JS + """;
                    if ([...document.querySelectorAll('input')].some(isSoftwareSearch)) {
                        return { already_active: true };
                    }

                    // 2. 在左侧菜单栏寻找并点击 Software / 软件
                    const candidates = [...document.querySelectorAll('a, button, [role="menuitem"], [role="treeitem"], [role="tab"], [role="listitem"], li, span, div')];
                    for (const el of candidates) {
                        const txt = (el.innerText || el.textContent || '').trim();
                        if (/^(Software|软件)$/i.test(txt)) {
                            const r = el.getBoundingClientRect();
                            if (r.width > 0 && r.height > 0 && r.left < 500 && r.top > 30) {
                                el.scrollIntoView({ block: 'center', behavior: 'instant' });
                                el.click();
                                return { clicked: true, text: txt };
                            }
                        }
                    }
                    return null;
                }
            """)
            if res and isinstance(res, dict):
                if res.get("clicked"):
                    if cb:
                        _emit(cb, f"  🖱️ 自动点击 Education 菜单项「{res.get('text')}」以切换至软件列表...")
                    return True
                elif res.get("already_active"):
                    return True
        except Exception:
            pass
    return False


async def extract_all_keys(
    page: Page,
    ctx: BrowserContext,
    totp_secret: str,
    ms_email: str,
    cb: ProgressCallback = None,
    proxy_str: str | None = None,
    proxy_ctrl: Optional[Any] = None,
    keys_out: Optional[dict] = None,
    on_key: Optional[Callable[[dict, str], None]] = None,
) -> tuple[dict, str]:
    """
    提取所有目标产品的 key。
    复用当前 page 页面避免重复冷加载。
    """
    keys = keys_out if keys_out is not None else {}
    totp_secret = totp_secret or (get_cached_totp(ms_email) if ms_email else "")
    _EDU_SW_URL = (
        "https://portal.azure.com/#view/Microsoft_Azure_Education"
        "/EducationMenuBlade/~/software"
    )

    if page and not page.is_closed():
        sw_page = page
    else:
        _emit(cb, "  🌐 新开标签页 → Azure Education Software...")
        sw_page = await ctx.new_page()

    sw_page.set_default_timeout(15000)

    # 挂载网络层实时嗅探器（自动嗅探发包返回的 Product Key 与 403 风控拒发）
    if not hasattr(sw_page, "_sniffed_keys"):
        sw_page._sniffed_keys = []
    if not hasattr(sw_page, "_network_risk_rejection"):
        sw_page._network_risk_rejection = {}

    async def _on_key_response(response):
        try:
            url_lower = response.url.lower()
            if any(k in url_lower for k in ("educationhub", "batch", "getproductkey", "productcatalog")):
                body = await response.text()
                if "risk rejection" in body or '"errorid": 1751' in body.lower() or '"isriskblocked":true' in body.lower():
                    m_ip = re.search(r'IPAddress=([\d\.]+)', body)
                    m_tx = re.search(r'SessionId=([a-fA-F0-9-]+)', body)
                    sw_page._network_risk_rejection["error"] = "risk rejection"
                    sw_page._network_risk_rejection["ip"] = m_ip.group(1) if m_ip else ""
                    sw_page._network_risk_rejection["session"] = m_tx.group(1) if m_tx else ""
                found_keys = re.findall(r'[A-Z0-9]{5}-[A-Z0-9]{5}-[A-Z0-9]{5}-[A-Z0-9]{5}-[A-Z0-9]{5}', body)
                for fk in found_keys:
                    if fk not in sw_page._sniffed_keys:
                        sw_page._sniffed_keys.append(fk)
        except Exception:
            pass

    try:
        sw_page.on("response", _on_key_response)
    except Exception:
        pass

    # 如果不在 Education Software 页面，则导航
    if "EducationMenuBlade" not in (sw_page.url or ""):
        for attempt in range(3):
            try:
                await sw_page.goto(_EDU_SW_URL, wait_until="domcontentloaded",
                                   timeout=config.PAGE_LOAD_TIMEOUT)
                break
            except Exception as e:
                if attempt < 2:
                    _emit(cb, f"  ⚠️  导航失败（第{attempt+1}次）: {str(e)[:60]}，重试...")
                    await asyncio.sleep(3)
                else:
                    raise PortalLoadError(f"Education Software 页面导航失败（网络/代理卡顿）: {str(e)[:120]}", totp=totp_secret)

    # 登录与 MFA 统一交给下面的有界等待，避免前置处理另起一轮超时。
    updated_totp = totp_secret

    try:
        # 等待 portal SPA 加载完成，期间持续响应 2FA 验证
        _, updated_totp = await _wait_for_portal_ready(
            sw_page, cb, timeout=config.PORTAL_WAIT,
            totp_secret=updated_totp, ms_email=ms_email, proxy_ctrl=proxy_ctrl
        )
        if updated_totp and ms_email:
            save_totp_cache(ms_email, updated_totp)
        await asyncio.sleep(0.5)

        # ── 处理 Terms Acceptance ────────────────────────────
        await _handle_terms_flow(sw_page, cb)

        # ── 等待软件列表加载（支持侧边栏自动点击切换与秒级就绪）─────────────
        _emit(cb, "  ⏳ 等待软件列表加载（最多 25 秒）...")
        list_ready = False
        loop = asyncio.get_running_loop()
        list_deadline = loop.time() + 25
        list_started = loop.time()
        w = -1
        while loop.time() < list_deadline:
            w += 1
            await asyncio.sleep(1)

            # 优先在主页面检测风控横幅与需注册提示（优先级最高）
            try:
                page_status = await sw_page.evaluate("""
                    () => {
                        const txt = (document.body ? document.body.innerText : '') || '';
                        const lower = txt.toLowerCase();

                        // 微软账号/教育授权系统级风控红条
                        if (lower.includes('unable to validate your access') ||
                            lower.includes('detecting a problem with your account') ||
                            lower.includes('are a detecting a problem') ||
                            lower.includes('sorry but our systems are detecting a problem') ||
                            lower.includes('sorry but our systems are a detecting a problem') ||
                            lower.includes('无法验证您的访问权限') ||
                            lower.includes('无法验证你的访问权限') ||
                            lower.includes('检测到您的帐户存在问题') ||
                            lower.includes('检测到你的帐户存在问题')) {
                            const txMatch = txt.match(/Transaction\\s*Id:\\s*([a-zA-Z0-9-]+)/i) || txt.match(/事务\\s*ID:\\s*([a-zA-Z0-9-]+)/i);
                            return {
                                risk_blocked: true,
                                tx_id: txMatch ? txMatch[1] : '',
                                raw_text: txt.substring(0, 180)
                            };
                        }

                        // 显式检测是否尚未开通学生资格（页面提示 Sign up now）
                        if (lower.includes('sign up for azure for students') ||
                            (lower.includes('sign up now') && (lower.includes('students') || lower.includes('education') || lower.includes('credit'))) ||
                            (lower.includes('面向学生的 azure') && lower.includes('立即注册'))) {
                            return { needs_signup: true };
                        }

                        return null;
                    }
                """)
                if isinstance(page_status, dict):
                    if page_status.get("risk_blocked"):
                        tx_id = page_status.get("tx_id", "")
                        err_desc = f"微软风控拦截: 检测到账号访问校验失败 (unable to validate your access)"
                        if tx_id:
                            err_desc += f" [Transaction Id: {tx_id}]"
                        _emit(cb, f"  ❌ {err_desc}")
                        _emit(cb, "  💡 提示: 微软系统判定当前出口 IP 或账号环境存在异常（请检查代理纯净度或更换优质住宅代理）")
                        ss_dir = scoped_data_path(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "screenshots"))
                        os.makedirs(ss_dir, exist_ok=True)
                        try:
                            await sw_page.screenshot(path=os.path.join(ss_dir, "risk_blocked.png"))
                        except Exception:
                            pass
                        raise AzureRiskBlockedError(err_desc, totp=updated_totp)

                    if page_status.get("needs_signup"):
                        _emit(cb, "  ⚠️ 当前处于 Education 但页面提示需 [Sign up now]（该账号尚未开通学生资格）")
                        from modules.azure_signup import fill_azure_profile_form
                        try:
                            _emit(cb, "  🚀 尝试自愈：正在导航至 Azure 学生认证入口执行 SheerID 资格开通...")
                            await sw_page.goto(config.AZURE_SIGNUP_URL, wait_until="domcontentloaded", timeout=35000)
                            verified = await fill_azure_profile_form(sw_page, ms_email, cb)
                            if verified:
                                _emit(cb, "  ✅ 自愈开通学生资格成功！正在重新导航至软件列表...")
                                await sw_page.goto(_EDU_SW_URL, wait_until="domcontentloaded", timeout=35000)
                                list_deadline = loop.time() + 25
                                continue
                        except Exception as ex:
                            _emit(cb, f"  ⚠️ 自动开通学生资格失败: {ex}")
                        raise PortalLoadError("该账号尚未开通 Azure for Students 学生资格（页面提示需点击 Sign up now 注册开通）", totp=updated_totp)
            except (AzureRiskBlockedError, PortalLoadError):
                raise
            except Exception:
                pass

            # 在第 1, 4, 8, 14 秒主动尝试点击左侧 Education 菜单中的「Software / 软件」
            if w in (1, 4, 8, 14):
                await _ensure_software_blade_active(sw_page, cb)

            for frame in [sw_page] + list(sw_page.frames):
                try:
                    status = await frame.evaluate("""
                        () => {
                            const txt = (document.body ? document.body.innerText : '') || '';
                            const lower = txt.toLowerCase();

                            // 1. 显式检测是否无软件授权或无可用产品
                            if (lower.includes('no software available') || lower.includes('无可用软件') ||
                                lower.includes('没有可用的软件') || lower.includes('no packages available') ||
                                lower.includes('no software packages') || lower.includes('无软件授权') ||
                                lower.includes('you do not have access to software')) {
                                return { no_software: true };
                            }

                            // 2. 内部软件搜索框（排除顶部全局搜索）
                            const searchInputs = [...document.querySelectorAll('input')].filter(""" + _SOFTWARE_SEARCH_JS + """);
                            const has_search = searchInputs.length > 0;

                            return {
                                ready: has_search,
                                no_software: false
                            };
                        }
                    """)
                    if isinstance(status, dict):
                        if status.get("no_software"):
                            _emit(cb, "  ℹ️  该账号无可用 Education 软件授权，直接记录并跳过")
                            return {}, updated_totp
                        if status.get("ready"):
                            list_ready = True
                            break
                except Exception:
                    pass

            if list_ready:
                _emit(cb, f"  ✅ 软件列表/搜索框已就绪（{loop.time() - list_started:.0f}s）")
                break

            # 如果 8 秒后仍未就绪且出现红条横幅，自动重试一次条款接受
            if w == 8:
                try:
                    if await _find_terms_banner(sw_page):
                        _emit(cb, "  ⚠️ 检测到条款横幅依然存在，重新触发条款接受...")
                        await _handle_terms_flow(sw_page, cb)
                        list_deadline = loop.time() + 25
                except Exception:
                    pass

            # 仅重新刷新/导航一次；结束后给完整的 25 秒加载时间。
            if w == 16:
                _emit(cb, "  🔄 软件列表 16 秒未加载，刷新页面重新加载...")
                try:
                    await sw_page.reload(wait_until="domcontentloaded", timeout=25000)
                except Exception:
                    try:
                        await sw_page.goto(_EDU_SW_URL, wait_until="domcontentloaded", timeout=20000)
                    except Exception as e:
                        _emit(cb, f"  ⚠️ 重新加载异常: {str(e)[:80]}")
                finally:
                    list_deadline = loop.time() + 25

        if not list_ready:
            raise PortalLoadError("软件列表等待超时（重新导航后仍未就绪；尚不能确定是否代理故障）", totp=updated_totp)

        await asyncio.sleep(0.5)

        # ── 对每个产品提取 key ───────────────────────────────
        failed_products = []
        _risk_swap_count = 0
        _MAX_RISK_SWAPS = 3

        async def _hot_swap_proxy_on_risk(sw_pg, label=""):
            """风控拦截时通过 ProxyController 热切换代理并刷新页面，避免重启浏览器。"""
            nonlocal _risk_swap_count
            if not proxy_ctrl or not hasattr(proxy_ctrl, 'switch_next'):
                return False
            if _risk_swap_count >= _MAX_RISK_SWAPS:
                _emit(cb, f"  ⚠️ 已热切换 {_risk_swap_count} 次代理仍被风控，放弃热切换")
                return False
            old = proxy_ctrl.bridge.get_current_proxy() if hasattr(proxy_ctrl, 'bridge') and proxy_ctrl.bridge else None
            new_proxy = await proxy_ctrl.switch_next()
            if not new_proxy:
                return False
            _risk_swap_count += 1
            _emit(cb, f"  🔄 [风控热切换 {_risk_swap_count}/{_MAX_RISK_SWAPS}] 代理已切换: {old or '直连'} → {new_proxy}{label}")
            sw_pg._network_risk_rejection = {}
            sw_pg._sniffed_keys = []
            await asyncio.sleep(random.uniform(2.0, 4.0))
            try:
                await sw_pg.goto(_EDU_SW_URL, wait_until="domcontentloaded", timeout=30000)
                await asyncio.sleep(2)
            except Exception:
                pass
            return True

        for product_name in config.get_products_to_extract():
            has_sw_dom = await _has_software_search(sw_page)
            if not has_sw_dom:
                _emit(cb, "  ⚠️ 未检测到软件列表 DOM，尝试激活 Software 菜单或重新导航...")
                switched = await _ensure_software_blade_active(sw_page, cb)
                if not switched:
                    try:
                        await sw_page.goto(config.AZURE_EDU_SOFTWARE_URL, wait_until="domcontentloaded", timeout=25000)
                        await asyncio.sleep(1.5)
                    except Exception:
                        pass

            _emit(cb, f"\n  📦 处理产品: {product_name}")
            search_term = _PRODUCT_SEARCH_MAP.get(product_name, product_name.split()[0])

            searched = await _search_product(sw_page, search_term, cb)
            if not searched:
                _emit(cb, f"  ⚠️  搜索失败，跳过: {product_name}")
                keys[product_name] = ""
                failed_products.append(product_name)
                continue

            await asyncio.sleep(0.5)

            # 点击产品行
            clicked = await _click_product_row(sw_page, product_name, cb)
            if not clicked:
                _emit(cb, f"  ⚠️  未找到产品行，跳过: {product_name}")
                keys[product_name] = ""
                failed_products.append(product_name)
                await _clear_search(sw_page)
                continue

            # 提取 key（遇风控时热切换代理重试）
            key = ""
            try:
                key = await _extract_key_from_panel(sw_page, product_name, cb, existing_keys=list(keys.values()))
            except AzureRiskBlockedError:
                swapped = await _hot_swap_proxy_on_risk(sw_page, f"（产品: {product_name[:20]}）")
                if swapped:
                    _emit(cb, f"  🔁 热切换代理后重试提取: {product_name[:30]}")
                    try:
                        await _close_panel(sw_page)
                        await _clear_search(sw_page)
                        await asyncio.sleep(1)
                        searched2 = await _search_product(sw_page, search_term, cb)
                        if searched2:
                            await asyncio.sleep(0.5)
                            clicked2 = await _click_product_row(sw_page, product_name, cb)
                            if clicked2:
                                key = await _extract_key_from_panel(sw_page, product_name, cb, existing_keys=list(keys.values()))
                    except AzureRiskBlockedError:
                        _emit(cb, f"  ❌ 热切换代理后仍被风控拦截: {product_name[:30]}")
                else:
                    raise

            keys[product_name] = key

            if key:
                if on_key:
                    on_key(dict(keys), updated_totp)
                _emit(cb, f"  🎉 {product_name[:40]}: {key}")
            else:
                _emit(cb, f"  ❌ {product_name[:40]}: 未获取到 key")
                failed_products.append(product_name)

            # 关闭详情面板并清空搜索框准备下一个产品
            await _close_panel(sw_page)
            await _clear_search(sw_page)
            # 拟人化自然交互停顿，防止触发微软 RP 高频风控
            await asyncio.sleep(random.uniform(0.8, 1.8))

        # ── 二次重试冗余机制（若有失败产品且仍在软件页，自动重新尝试一次） ──
        if failed_products:
            _emit(
                cb,
                f"\n  🔄 [二次重试机制] 发现 {len(failed_products)} 个产品未获取成功，正在重新尝试: "
                + ", ".join(p[:20] for p in failed_products)
                + "..."
            )
            await _close_panel(sw_page)
            await _clear_search(sw_page)

            for product_name in list(failed_products):
                _emit(cb, f"\n  📦 [二次重试] 处理产品: {product_name}")
                search_term = _PRODUCT_SEARCH_MAP.get(product_name, product_name.split()[0])

                searched = await _search_product(sw_page, search_term, cb)
                if not searched:
                    _emit(cb, f"  ⚠️  [二次重试] 搜索失败，跳过: {product_name}")
                    await _close_panel(sw_page)
                    await _clear_search(sw_page)
                    continue

                await asyncio.sleep(0.5)

                clicked = await _click_product_row(sw_page, product_name, cb)
                if not clicked:
                    _emit(cb, f"  ⚠️  [二次重试] 未找到产品行，跳过: {product_name}")
                    await _close_panel(sw_page)
                    await _clear_search(sw_page)
                    continue

                try:
                    key = await _extract_key_from_panel(sw_page, product_name, cb, existing_keys=list(keys.values()))
                except AzureRiskBlockedError:
                    swapped = await _hot_swap_proxy_on_risk(sw_page, f"（二次重试: {product_name[:20]}）")
                    if swapped:
                        try:
                            await _clear_search(sw_page)
                            s2 = await _search_product(sw_page, search_term, cb)
                            if s2:
                                await asyncio.sleep(0.5)
                                c2 = await _click_product_row(sw_page, product_name, cb)
                                if c2:
                                    key = await _extract_key_from_panel(sw_page, product_name, cb, existing_keys=list(keys.values()))
                        except AzureRiskBlockedError:
                            _emit(cb, f"  ❌ [二次重试] 热切换后仍被风控: {product_name[:30]}")
                            key = ""
                    else:
                        raise

                if key:
                    keys[product_name] = key
                    if on_key:
                        on_key(dict(keys), updated_totp)
                    _emit(cb, f"  🎉 [二次重试成功] {product_name[:40]}: {key}")
                else:
                    _emit(cb, f"  ❌ [二次重试仍然失败] {product_name[:40]}: 未获取到 key")

                await _close_panel(sw_page)
                await _clear_search(sw_page)

    except PortalLoadError:
        raise
    except Exception as e:
        _emit(cb, f"  ❌ 提取 key 过程异常: {e}")
        ss_dir = scoped_data_path(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "screenshots"))
        os.makedirs(ss_dir, exist_ok=True)
        try:
            await sw_page.screenshot(path=os.path.join(ss_dir, "key_extract_error.png"))
        except Exception:
            pass

    success_count = len([k for k, v in keys.items() if v])
    _emit(cb, f"  ℹ️  当前账号 key 提取流程结束（成功获取 {success_count}/{len(config.get_products_to_extract())} 个产品 key），直接进入下一步")

    if updated_totp and ms_email:
        save_totp_cache(ms_email, updated_totp)
    return keys, updated_totp


async def _handle_terms_flow(sw_page: Page, cb: ProgressCallback):
    """
    处理 Terms 流程：
    1. Software 页检测红色横幅（最多等待 45 秒）
    2. 若 45 秒未检测到，自动刷新页面 (reload) 并重新检测 45 秒
    3. 若检测到横幅 → 点击「Please accept the terms here.」或进入 TermsAcceptanceBlade
    4. 进入 Terms Acceptance 页 → 勾选 checkbox（真实触发 React synthetic event） → 点「Accept and continue」
    5. 等待后端处理生效 → 返回 Software 页并验证横幅消失
    """
    has_banner = False
    detected_text = ""

    _emit(cb, "  🔍 正在检测 Terms 协议横幅（持续监测以确保协议签署完成）...")
    await _ensure_software_blade_active(sw_page, cb)
    products_ready_streak = 0
    for w in range(30):
        await asyncio.sleep(1)
        banner_text = await _find_terms_banner(sw_page)
        if banner_text:
            has_banner = True
            detected_text = banner_text
            break

        # 定期尝试切换到 Software 标签，确保 Terms 横幅与产品列表尽早显现
        if w in (2, 6, 10, 16, 22):
            await _ensure_software_blade_active(sw_page, cb)

        if await _has_software_products(sw_page):
            products_ready_streak += 1
        else:
            products_ready_streak = 0
        if products_ready_streak >= 2:
            _emit(cb, f"  ℹ️  检测到软件产品列表已加载且无 Terms 横幅（{w+1}s），条款已生效，直接进入软件提取")
            return

    if not has_banner:
        _emit(cb, f"  ℹ️  已确认无 Terms 横幅（条款已生效或无需签署），进入软件提取")
        return

    _emit(cb, f"  📋 检测到 Terms 横幅/页面: {detected_text[:120]}")

    # 1. 检查是否已经在 Terms Acceptance 页面，若不是则点击链接
    on_terms = False
    for frame in [sw_page] + list(sw_page.frames):
        try:
            on_terms = await frame.evaluate("""
                () => {
                    const txt = (document.body ? document.body.innerText : '') || '';
                    return txt.includes('Terms Acceptance') ||
                           txt.includes('Please accept the terms and conditions') ||
                           txt.includes('Accept and continue');
                }
            """)
            if on_terms:
                break
        except Exception:
            pass

    if not on_terms:
        _emit(cb, "  🖱️  点击 Terms 链接...")
        clicked = False
        for frame in [sw_page] + list(sw_page.frames):
            for sel in [
                "text=/Please accept the terms here/i",
                "text=Please accept the terms here.",
                "text=/accept the terms here/i",
                "a:has-text('accept the terms')",
                "a:has-text('terms')",
                "button:has-text('accept the terms')",
            ]:
                try:
                    loc = frame.locator(sel).first
                    if await loc.is_visible(timeout=1000):
                        await loc.scroll_into_view_if_needed()
                        await loc.click(force=True)
                        clicked = True
                        _emit(cb, "  ✅ 已点击 Terms 链接")
                        break
                except Exception:
                    continue
            if clicked:
                break

        # 2. 等待 Terms Acceptance 页加载
        _emit(cb, "  ⏳ 等待 Terms Acceptance 页加载...")
        for w in range(20):
            await asyncio.sleep(1)
            for frame in [sw_page] + list(sw_page.frames):
                try:
                    on_terms = await frame.evaluate("""
                        () => {
                            const txt = (document.body ? document.body.innerText : '') || '';
                            return txt.includes('Terms Acceptance') ||
                                   txt.includes('Please accept the terms and conditions') ||
                                   txt.includes('Accept and continue');
                        }
                    """)
                    if on_terms:
                        _emit(cb, f"  ✅ Terms Acceptance 页已加载（{w+1}s）")
                        break
                except Exception:
                    pass
            if on_terms:
                break

    await asyncio.sleep(1)

    # 3. 勾选 checkbox（精准点击复选框方块与触发 React 状态）
    _emit(cb, "  ☑️  勾选协议复选框...")
    for attempt in range(5):
        # A. 优先直接点击方块图标或 input
        for frame in [sw_page] + list(sw_page.frames):
            for sel in [
                ".ms-Checkbox-checkbox",
                "input[type='checkbox']",
                "[role='checkbox']",
                ".ms-Checkbox",
            ]:
                try:
                    loc = frame.locator(sel).first
                    if await loc.is_visible(timeout=500):
                        await loc.scroll_into_view_if_needed()
                        await loc.click(force=True)
                        _emit(cb, f"  ✅ 点击复选框元素: {sel}")
                        break
                except Exception:
                    pass

        # B. JS 穿透触发 click() 驱动 React 合成事件
        for frame in [sw_page] + list(sw_page.frames):
            try:
                await frame.evaluate("""
                    () => {
                        const inputs = [...document.querySelectorAll('input[type=checkbox], [role=checkbox]')];
                        inputs.forEach(cb => {
                            if (!cb.checked && cb.getAttribute('aria-checked') !== 'true') {
                                cb.scrollIntoView({block: 'center'});
                                cb.click();
                                cb.dispatchEvent(new Event('input', {bubbles: true}));
                                cb.dispatchEvent(new Event('change', {bubbles: true}));
                            }
                        });
                        const boxes = [...document.querySelectorAll('.ms-Checkbox-checkbox')];
                        boxes.forEach(b => {
                            b.dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true}));
                        });
                    }
                """)
            except Exception:
                pass

        await asyncio.sleep(0.5)

        # 检查是否已勾选
        is_checked = False
        for frame in [sw_page] + list(sw_page.frames):
            try:
                is_checked = await frame.evaluate("""
                    () => {
                        const cb = document.querySelector('input[type=checkbox], [role=checkbox]');
                        if (!cb) return false;
                        return cb.checked === true || cb.getAttribute('aria-checked') === 'true' || !!cb.closest('.is-checked');
                    }
                """)
                if is_checked:
                    _emit(cb, "  ✅ 协议复选框已确认处于勾选状态")
                    break
            except Exception:
                pass
        if is_checked:
            break

    await asyncio.sleep(0.8)

    # 4. 点 Accept and continue 提交
    _emit(cb, "  🔘 点击「Accept and continue」提交协议...")
    accept_clicked = False
    for attempt in range(10):
        for frame in [sw_page] + list(sw_page.frames):
            for sel in [
                "button:has-text('Accept and continue')",
                "button:has-text('Accept')",
                "button:has-text('接受并继续')",
                "button:has-text('接受')",
                "[role=button]:has-text('Accept and continue')",
                "[role=button]:has-text('Accept')",
            ]:
                try:
                    btn_loc = frame.locator(sel).first
                    if await btn_loc.is_visible(timeout=500):
                        await btn_loc.scroll_into_view_if_needed()
                        await btn_loc.click(force=True)
                        accept_clicked = True
                        _emit(cb, f"  ✅ 已点击提交按钮: {sel}")
                        break
                except Exception:
                    pass
            if accept_clicked:
                break

            # JS 兜底点击
            try:
                clicked_js = await frame.evaluate("""
                    () => {
                        const btns = [...document.querySelectorAll('button, [role=button], input[type=submit]')];
                        const target = btns.find(b => {
                            const t = (b.innerText || b.value || b.textContent || '').trim().toLowerCase();
                            return (t.includes('accept and continue') || t === 'accept' || t.includes('接受并继续') || t === '接受') && !t.includes('cancel');
                        });
                        if (target) {
                            target.removeAttribute('disabled');
                            target.removeAttribute('aria-disabled');
                            target.disabled = false;
                            target.scrollIntoView({block: 'center'});
                            target.dispatchEvent(new MouseEvent('mousedown', {bubbles: true, cancelable: true}));
                            target.dispatchEvent(new MouseEvent('mouseup', {bubbles: true, cancelable: true}));
                            target.click();
                            return true;
                        }
                        return false;
                    }
                """)
                if clicked_js:
                    accept_clicked = True
                    _emit(cb, "  ✅ 已点击提交按钮 (JS)")
                    break
            except Exception:
                pass

        if accept_clicked:
            break
        await asyncio.sleep(0.5)

    # 5. 等待后台协议确认完成（至少等待 5 秒让微软后端完成入库）
    _emit(cb, "  ⏳ 等待微软后台确认协议生效（5s）...")
    await asyncio.sleep(5)

    # 6. 等待软件搜索框出现（协议接受后页面自动刷新，无需手动 reload）
    for _w in range(30):
        await asyncio.sleep(0.5)
        try:
            ready = await sw_page.evaluate("""
                () => {
                    const inputs = [...document.querySelectorAll('input')].filter(i => {
                        const r = i.getBoundingClientRect();
                        if (r.width === 0 || r.height === 0) return false;
                        const ph = (i.placeholder || '').toLowerCase();
                        return ph.includes('search') || i.type === 'search';
                    });
                    return inputs.length > 0;
                }
            """)
            if ready:
                break
        except Exception:
            pass


