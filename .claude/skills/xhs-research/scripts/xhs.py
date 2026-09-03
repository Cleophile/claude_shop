#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
xhs-research: 复用本机浏览器中已登录的小红书会话，抓取搜索结果、笔记正文与评论。

用法:
  python3 xhs.py check-login [--browser auto] [--headed] [--profile-dir DIR]
  python3 xhs.py search --keyword "A-Level 出分" [--max-notes 20] [--out DIR] [--browser auto] [--headed] [--profile-dir DIR] [--scroll-passes 5]
  python3 xhs.py note --url "<带 xsec_token 的完整笔记链接>" [--out DIR]

设计要点（详见 SKILL.md）:
- 不直连 API（接口带 X-s/X-t 签名），只驱动真实页面 DOM。
- 笔记详情必须带 xsec_token；token 只出现在搜索结果卡片 a.cover 的 href 里。
- 登录有效性：检查 localStorage 的 RWP_LOGIN_TOKEN（站方 JS 写入），不看 __INITIAL_STATE__。
- 反爬保护：串行、随机 1.5-4s 间隔、单次 ≤30 篇、验证码/连续失败自动中止；
  验证码页默认弹出窗口由账号本人手动完成（1 分钟，未完成仍中止），
  --captcha-pause 0 可关闭人工流程。
- 实例互斥：启动时获取机器级 flock 锁，拒绝与其它 xhs-research 实例并行
  （双实例并行曾直接触发账号风控）。
"""

import argparse
import asyncio
import base64
import fcntl
import glob
import hashlib
import json
import os
import random
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.parse
from datetime import datetime

from playwright.async_api import async_playwright

UA_CHROME = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
             "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
UA_FIREFOX = ("Mozilla/5.0 (X11; Linux x86_64; rv:128.0) "
              "Gecko/20100101 Firefox/128.0")

STEALTH_JS = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
window.chrome = window.chrome || {runtime: {}};
Object.defineProperty(navigator, 'languages', {get: () => ['zh-CN', 'zh']});
"""

RISK_WORDS = ["安全验证", "滑动验证", "点选验证", "验证码", "风控", "访问频繁"]

LOCK_FILE = "/tmp/xhs_research.lock"


def acquire_lock():
    """机器级互斥锁：防止多个 xhs-research 实例并行跑同一账号（红线；历史上
    双实例并行 10 分钟即触发风控）。flock 随进程退出自动释放，无需清理；
    锁文件记录持有者 PID，供冲突时提示。"""
    f = open(LOCK_FILE, "a+")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.seek(0)
        holder = f.read().strip() or "未知"
        print("!! 另一个 xhs-research 实例正在运行（持有锁的 PID: %s）。\n"
              "   并行跑同一账号会触发平台风控（2026-08-24 已发生过），"
              "请等它结束后再运行。" % holder)
        sys.exit(3)
    f.seek(0)
    f.truncate()
    f.write(str(os.getpid()))
    f.flush()
    return f


# --------------------------------------------------------------------------
# cookie 提取
# --------------------------------------------------------------------------

def _firefox_cookie_dbs():
    roots = [
        os.path.expanduser("~/.mozilla/firefox"),
        os.path.expanduser("~/snap/firefox/common/.mozilla/firefox"),
    ]
    dbs = []
    for r in roots:
        for p in glob.glob(os.path.join(r, "*/")):
            f = os.path.join(p, "cookies.sqlite")
            if os.path.isfile(f):
                dbs.append(f)
    return dbs


def cookies_from_firefox():
    """选 mtime 最新且含小红书 cookie 的 profile。

    注意：Firefox 运行时锁着 cookies.sqlite，直接连接可能被拒，
    所以先复制（含 -wal/-shm）再读副本。
    """
    best_cookies, best_src, best_m = [], None, 0
    for f in _firefox_cookie_dbs():
        try:
            tmp = tempfile.mkdtemp(prefix="xhs_ff_")
            dst = os.path.join(tmp, "cookies.sqlite")
            shutil.copy2(f, dst)
            for ext in ("-wal", "-shm"):
                if os.path.exists(f + ext):
                    shutil.copy2(f + ext, dst + ext)
            conn = sqlite3.connect(dst)
            rows = conn.execute(
                "SELECT name, value, host, path, expiry, isSecure, isHttpOnly "
                "FROM moz_cookies WHERE host LIKE '%xiaohongshu%'"
            ).fetchall()
            conn.close()
            shutil.rmtree(tmp, ignore_errors=True)
            if not rows:
                continue
            m = os.path.getmtime(f)
            if m > best_m:
                best_m = m
                best_src = f
                best_cookies = [{"name": n, "value": v, "domain": h,
                                 "path": p or "/",
                                 "expires": e // 1000 if e and e > 0 else -1,
                                 "secure": bool(s), "httpOnly": bool(o),
                                 "sameSite": "Lax"}
                                for n, v, h, p, e, s, o in rows]
        except Exception:
            continue
    if not best_src:
        raise RuntimeError("未找到含小红书 cookie 的 Firefox profile")
    return best_cookies, best_src


def _aes128cbc_decrypt(data, key_hex):
    iv_hex = ("20" * 16)  # Chrome 固定 16 个空格 IV
    r = subprocess.run(
        ["openssl", "enc", "-aes-128-cbc", "-d", "-K", key_hex, "-iv", iv_hex],
        input=data, capture_output=True)
    return r.stdout


def _chrome_keyring_password(app):
    pw = os.environ.get("XHS_CHROME_KEYRING_PASSWORD")
    if pw:
        return pw
    try:
        r = subprocess.run(["secret-tool", "lookup", "application", app],
                           capture_output=True, text=True, timeout=10)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except FileNotFoundError:
        pass
    try:
        r = subprocess.run(
            ["security", "find-generic-password", "-w", "-s", "Chrome Safe Storage"],
            capture_output=True, text=True, timeout=10)  # macOS（未验证）
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except FileNotFoundError:
        pass
    return None


def cookies_from_chrome(kind="chrome"):
    """读取 Chrome/Chromium 的加密 cookie（v10）。v11 或 keyring 不可用则报错。"""
    roots = {
        "chrome": os.path.expanduser("~/.config/google-chrome"),
        "chromium": os.path.expanduser("~/.config/chromium"),
        "brave": os.path.expanduser("~/.config/BraveSoftware/Brave-Browser"),
    }
    root = roots[kind]
    local_state = json.load(open(os.path.join(root, "Local State"), encoding="utf-8"))
    os_crypt = local_state.get("os_crypt") or {}
    if not os_crypt.get("encrypted_key"):
        raise RuntimeError("%s 的 Local State 中没有 os_crypt.encrypted_key"
                           "（浏览器未启用 cookie 加密），请改用 --curl-cmd-file。" % kind)
    enc_key = base64.b64decode(os_crypt["encrypted_key"])
    if enc_key.startswith(b"DPAPI"):
        enc_key = enc_key[5:]
    app = "chrome" if kind == "chrome" else "chromium"
    pw = _chrome_keyring_password(app)
    if not pw:
        raise RuntimeError(
            "无法读取 keyring 密码（secret-tool/security 不可用且未设置 "
            "XHS_CHROME_KEYRING_PASSWORD）。请改用 --curl-cmd-file 手动方式，"
            "或在能访问 keyring 的桌面会话中运行。")
    master = _aes128cbc_decrypt(enc_key, hashlib.pbkdf2_hmac(
        "sha1", pw.encode(), b"saltysalt", 1, 16).hex())
    if not master:
        raise RuntimeError("keyring 密码无法解开 Chrome 密钥，请改用 --curl-cmd-file。")
    key_hex = master.hex()

    dbs = [os.path.join(root, "Default", "Network", "Cookies"),
           os.path.join(root, "Default", "Cookies")]
    db = next((d for d in dbs if os.path.isfile(d)), None)
    if not db:
        raise RuntimeError("未找到 Chrome cookie 数据库")
    tmp = tempfile.mkdtemp(prefix="xhs_ch_")
    dst = os.path.join(tmp, "cookies")
    shutil.copy2(db, dst)
    conn = sqlite3.connect(dst)
    rows = conn.execute(
        "SELECT host_key, name, encrypted_value, path, expires_utc, is_secure, "
        "is_httponly FROM cookies WHERE host_key LIKE '%xiaohongshu%'"
    ).fetchall()
    conn.close()
    shutil.rmtree(tmp, ignore_errors=True)
    cookies = []
    for host, name, enc, path, exp, sec, httponly in rows:
        if not enc:
            continue
        if enc.startswith(b"v11"):
            raise RuntimeError("检测到 v11 应用绑定加密，暂不支持，请改用 --curl-cmd-file。")
        value = _aes128cbc_decrypt(enc[3:], key_hex)  # 去掉 v10 前缀
        value = value.decode("utf-8", errors="ignore")
        cookies.append({"name": name, "value": value, "domain": host,
                        "path": path or "/",
                        "expires": (exp // 1000000 - 11644473600) if exp else -1,
                        "secure": bool(sec), "httpOnly": bool(httponly),
                        "sameSite": "Lax"})
    return cookies, db


def cookies_from_curl_file(path):
    """手动兜底：F12 → Network → 任一 xiaohongshu.com 请求 → Copy as cURL → 存文件。"""
    text = open(path, encoding="utf-8", errors="ignore").read()
    m = re.search(r"(?i)(?:-H\s*['\"]?cookie:\s*)([^'\"]+)", text)
    if not m:
        raise RuntimeError("文件中未找到 cookie 头，请确认是 'Copy as cURL' 的完整内容")
    cookies = []
    for pair in m.group(1).split(";"):
        if "=" in pair:
            k, v = pair.strip().split("=", 1)
            cookies.append({"name": k, "value": v, "domain": ".xiaohongshu.com",
                            "path": "/", "expires": -1, "secure": False,
                            "httpOnly": False, "sameSite": "Lax"})
    return cookies, path


def extract_cookies(args):
    """按 --browser 参数依次尝试，返回 (cookies, source_desc)。"""
    attempts = {"firefox": cookies_from_firefox,
                "chrome": lambda: cookies_from_chrome("chrome"),
                "chromium": lambda: cookies_from_chrome("chromium"),
                "brave": lambda: cookies_from_chrome("brave")}
    order = ["firefox", "chrome", "chromium", "brave"]
    if args.browser != "auto":
        order = [args.browser]
    if args.curl_cmd_file:
        return cookies_from_curl_file(args.curl_cmd_file)
    errors = []
    for b in order:
        try:
            cookies, src = attempts[b]()
            if any(c["name"] in ("web_session", "a1") for c in cookies):
                return cookies, src
            errors.append("%s: cookie 不完整（缺少 web_session/a1）: %s"
                          % (b, src))
        except Exception as e:
            errors.append("%s: %s" % (b, str(e)[:120]))
    raise RuntimeError("未能从浏览器提取小红书登录 cookie。\n" + "\n".join(errors) +
                       "\n手动兜底：浏览器 F12 → Network → 右键任一 xiaohongshu.com 请求"
                       " → Copy as cURL → 存文件 → 传 --curl-cmd-file <文件>")


# --------------------------------------------------------------------------
# 浏览器上下文
# --------------------------------------------------------------------------

async def launch_ctx(pw, args, cookies):
    launch = {"headless": not args.headed,
              "args": ["--disable-blink-features=AutomationControlled",
                       "--no-sandbox", "--disable-dev-shm-usage"]}
    ua = UA_CHROME
    ctx = None
    if args.profile_dir:
        ctx = await pw.chromium.launch_persistent_context(
            args.profile_dir, viewport={"width": 1280, "height": 960},
            locale="zh-CN", user_agent=ua, **launch)
    else:
        browser = await pw.chromium.launch(**launch)
        ctx = await browser.new_context(
            viewport={"width": 1280, "height": 960}, locale="zh-CN", user_agent=ua)
    await ctx.add_init_script(STEALTH_JS)
    if cookies:
        await ctx.add_cookies(cookies)
    return ctx


async def text_of(page, sels):
    for s in sels:
        el = await page.query_selector(s)
        if el:
            try:
                t = (await el.inner_text()).strip()
                if t:
                    return t
            except Exception:
                pass
    return ""


def page_has_risk(text):
    return any(w in text for w in RISK_WORDS)


# --------------------------------------------------------------------------
# checkpoint 与提醒确认（大批量运行的节奏控制）
# --------------------------------------------------------------------------

def checkpoint_path(out, keyword):
    return os.path.join(out, ".checkpoint_%s.json" % _norm(keyword)[:20])


def save_checkpoint(path, state):
    state["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def load_checkpoint(path):
    if not os.path.isfile(path):
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def confirm(prompt, yes_flag):
    """提醒确认：--yes 自动继续；无 TTY/EOF 视为否（保守，安全停止）。"""
    if yes_flag:
        print(prompt + "（--yes 自动继续）")
        return True
    try:
        ans = input(prompt + " [y/N] ").strip().lower()
        return ans in ("y", "yes")
    except EOFError:
        print("（无交互输入，视为否，安全停止）")
        return False


# --------------------------------------------------------------------------
# 子命令
# --------------------------------------------------------------------------

async def cmd_check_login(args):
    cookies, src = extract_cookies(args)
    names = {c["name"] for c in cookies}
    print("cookie 来源: %s" % src)
    print("关键 cookie: %s" % ", ".join(sorted(n for n in names
          if n in ("a1", "web_session", "webId", "xsecappid", "websectiga")) or ["无"]))
    async with async_playwright() as pw:
        ctx = await launch_ctx(pw, args, cookies)
        page = await ctx.new_page()
        await page.goto("https://www.xiaohongshu.com/",
                        wait_until="domcontentloaded", timeout=60000)
        await page.wait_for_timeout(5000)
        info = await page.evaluate("""() => {
            let uid = null;
            for (let i = 0; i < localStorage.length; i++) {
                const m = localStorage.key(i).match(/xhs-pc-search-history-(.+)/);
                if (m) { uid = m[1]; break; }
            }
            const avatar = document.querySelector(
                'a[href*="/user/profile/"], .user .avatar, #user-avatar');
            return {rwp: !!localStorage.getItem('RWP_LOGIN_TOKEN'),
                    uid, avatar: !!avatar};
        }""")
        await ctx.close()
    print("localStorage RWP_LOGIN_TOKEN: %s" % ("存在" if info["rwp"] else "缺失"))
    print("用户ID(UID): %s" % (info["uid"] or "未获取"))
    print("头部头像元素: %s" % ("存在" if info["avatar"] else "缺失"))
    if info["rwp"]:
        print("结论: 登录有效 ✅")
        return 0
    elif info["avatar"]:
        print("结论: 登录状态可疑 ⚠️（token 缺失但页面有登录痕迹，建议在浏览器里重新登录）")
        return 1
    else:
        print("结论: 登录失效 ❌ 请在 Firefox/Chrome 中重新登录 www.xiaohongshu.com 后重试")
        return 1


def _norm(s):
    return re.sub(r"[^0-9a-z一-鿿]", "", s.lower())


def _tokens(keyword):
    toks = [_norm(t) for t in re.split(r"[\s/]+", keyword) if len(_norm(t)) >= 2]
    whole = _norm(keyword)
    if len(whole) >= 2 and whole not in toks:
        toks.append(whole)
    return [t for t in toks if t]


async def collect_cards(page, keyword, scroll_passes, min_cards,
                        max_candidates=None):
    """收集搜索结果卡片。

    返回 (cards, rendered)：cards 为关键词匹配的候选（去重保序），
    rendered 为搜索页累计渲染过的卡片总数（含被过滤的无关推荐，即 m）。
    """
    toks = _tokens(keyword)
    cards, seen = [], set()
    stop_at = max_candidates or min_cards
    for _ in range(max(1, scroll_passes)):
        # 链接提取要点（见 SKILL.md「链接提取原理」）：
        # 卡片里有 display:none 的 /explore/<id> 短链（无 token，点击无效），
        # 真正可用的链接是 a.cover / a.title 的 href：
        #   /search_result/<id>?xsec_token=...
        # 直接访问 /explore/<id> 会返回「当前笔记暂时无法浏览」，
        # 所以必须取这里的完整 href。
        # 性能：单次 evaluate 批量读取全部卡片（原来每张卡片多次协议往返，很慢）。
        batch = await page.evaluate("""() => {
            const out = [];
            document.querySelectorAll('section.note-item').forEach(it => {
                const cover = it.querySelector('a.cover');
                const titleEl = it.querySelector('.title');
                const authorEl = it.querySelector(
                    '[class*="author"] [class*="name"]');
                const likeEl = it.querySelector(
                    '[class*="like"] [class*="count"]');
                out.push({
                    href: cover ? cover.getAttribute('href') || '' : '',
                    title: titleEl ? titleEl.innerText.trim() : '',
                    author: authorEl ? authorEl.innerText.trim() : '',
                    like: likeEl ? likeEl.innerText.trim() : '',
                });
            });
            return out;
        }""")
        for b in batch:
            if not b["href"] or b["href"] in seen:
                continue
            seen.add(b["href"])
            if toks and not any(t in _norm(b["title"]) for t in toks):
                continue  # 过滤掉推荐流里无关内容
            cards.append(b)
        if len(cards) >= stop_at:
            break
        # 用 window.scrollBy 滚动：新页面 mouse.wheel 在 (0,0) 位置可能滚不动
        await page.evaluate("() => window.scrollBy(0, 2500)")
        await asyncio.sleep(random.uniform(1.5, 2.5))
    return cards, len(seen)


async def open_note(ctx, href):
    # href 形如 /search_result/<id>?xsec_token=...，
    # goto 后站内 302 到 /explore/<id>?xsec_token=...，再提取详情页 DOM。
    url = href if href.startswith("http") else "https://www.xiaohongshu.com" + href
    page = await ctx.new_page()
    out = {"url": url}
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=45000)
        await page.wait_for_timeout(3500)
        try:
            await page.keyboard.press("Escape")
        except Exception:
            pass
        body = await page.evaluate(
            "() => document.body ? document.body.innerText.slice(0, 3000) : ''")
        title = await text_of(page, ["#detail-title", ".title"])
        desc = await text_of(page, ["#detail-desc", ".note-content", ".desc"])
        if not desc and "当前笔记暂时无法浏览" in body:
            out["blocked"] = True
            return out
        if page_has_risk(body):
            out["risk"] = True
            return out
        author = await text_of(page, [".author-wrapper .name", ".author .name"])
        date = await text_of(page, [".date"])
        # 评论区：页面加载时即已渲染，滚太深会被虚拟化卸载（实测滚到 ~1 万 px 后消失），
        # 因此先立即提取，再浅滚两轮触发懒加载后合并。
        comments = []
        for _ in range(3):
            for c in await page.query_selector_all(
                    ".comment-item .note-text, .comment-item .content, "
                    "[class*='parent-comment'] [class*='note-text']"):
                try:
                    t = (await c.inner_text()).strip().replace("\n", " ")
                    if t and t not in comments:
                        comments.append(t[:200])
                except Exception:
                    pass
            if len(comments) >= 30:
                break
            await page.evaluate("() => window.scrollBy(0, 1200)")
            await asyncio.sleep(random.uniform(0.8, 1.5))
        for s in ["[class*='more-comment']", "text=展开更多评论"]:
            el = await page.query_selector(s)
            if el:
                try:
                    await el.click()
                    await asyncio.sleep(1)
                except Exception:
                    pass
        # 展开后再收集一轮（可能有新增评论）
        for c in await page.query_selector_all(
                ".comment-item .note-text, .comment-item .content, "
                "[class*='parent-comment'] [class*='note-text']"):
            try:
                t = (await c.inner_text()).strip().replace("\n", " ")
                if t and t not in comments:
                    comments.append(t[:200])
            except Exception:
                pass
        m = re.search(r"/(?:explore|search_result)/([0-9a-f]+)", page.url)
        out.update({"note_id": m.group(1) if m else None, "title": title,
                    "author": author, "date": date, "desc": desc,
                    "comments": comments[:30]})
        return out
    except Exception as e:
        out["error"] = str(e)[:150]
        return out
    finally:
        await page.close()


async def wait_captcha(ctx, href, timeout_min):
    """验证码人工处理：在脚本自己的浏览器窗口打开页面，由账号本人手动完成
    验证（不自动打码——红线）。轮询检测页面恢复正常后返回 True；超时 False。
    需有头模式（调用方已强制切换），否则窗口不可见。"""
    print("!! 检测到风控/验证码页面。已弹出浏览器窗口，请账号本人手动完成验证"
          "（最多 %d 分钟）。" % timeout_min)
    url = href if href.startswith("http") else "https://www.xiaohongshu.com" + href
    pg = await ctx.new_page()
    try:
        await pg.goto(url, wait_until="domcontentloaded", timeout=60000)
        await pg.wait_for_timeout(4000)
        deadline = time.time() + timeout_min * 60
        last_note = 0
        while time.time() < deadline:
            try:
                body = await pg.evaluate(
                    "() => document.body ? document.body.innerText.slice(0, 3000) : ''")
            except Exception:
                await asyncio.sleep(5)
                continue
            if len(body) > 30 and not page_has_risk(body):
                print("✓ 验证码已通过")
                return True
            if time.time() - last_note >= 30:
                last_note = time.time()
                print("  等待人工验证中… 剩余约 %.0f 分钟"
                      % max(0, (deadline - time.time()) / 60))
            await asyncio.sleep(5)
        print("!! 等待人工验证超时（%d 分钟）" % timeout_min)
        return False
    except Exception as e:
        print("  验证码窗口打开失败: %s" % str(e)[:120])
        return False
    finally:
        await pg.close()


async def cmd_search(args):
    cookies, src = extract_cookies(args)
    print("cookie 来源: %s" % src)
    os.makedirs(args.out, exist_ok=True)
    run_ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_file = os.path.join(
        args.out, "xhs_%s_%s.jsonl" % (_norm(args.keyword)[:20], run_ts))
    ckpt_path = args.checkpoint or checkpoint_path(args.out, args.keyword)

    # 断点续抓
    state = None
    if args.resume:
        state = load_checkpoint(ckpt_path)
        if state is None:
            print("未找到 checkpoint（%s），从头开始" % ckpt_path)
        else:
            out_file = state["out_file"]
            print("从 checkpoint 续抓：已成功 %d 篇，继续写入 %s"
                  % (state["done"], out_file))

    q = urllib.parse.quote(args.keyword)
    search_url = ("https://www.xiaohongshu.com/search_result?keyword=%s&type=51" % q)
    async with async_playwright() as pw:
        ctx = await launch_ctx(pw, args, cookies)
        page = await ctx.new_page()
        await page.goto(search_url, wait_until="domcontentloaded", timeout=60000)
        await page.wait_for_timeout(5000)
        try:
            await page.keyboard.press("Escape")
        except Exception:
            pass
        cards, rendered = await collect_cards(page, args.keyword,
                                              args.scroll_passes, args.max_notes,
                                              args.max_candidates)
        n_read = min(len(cards), args.max_notes)
        print("搜索页累计渲染卡片 m=%d 篇, 关键词匹配候选 %d 篇, 将读取 n=%d 篇"
              % (rendered, len(cards), n_read))
        for i, c in enumerate(cards[:n_read]):
            print("  %2d. %s | %s | %s" % (i + 1, c["title"][:36],
                                           c["author"][:16], c["like"]))

        processed = set(state["processed"]) if state else set()
        ok = state["done"] if state else 0
        blocked = 0
        stopped = None
        mode = "a" if state else "w"

        def _save():
            save_checkpoint(ckpt_path, {
                "keyword": args.keyword,
                "out_file": out_file,
                "run_ts": state["run_ts"] if state else run_ts,
                "processed": sorted(processed),
                "done": ok,
                "remind_at": args.remind_at,
                "remind_every": args.remind_every,
            })

        try:
            with open(out_file, mode, encoding="utf-8") as f:
                for i, c in enumerate(cards[:n_read], start=1):
                    m = re.search(r"/(?:explore|search_result)/([0-9a-f]+)",
                                  c["href"])
                    note_id = m.group(1) if m else None
                    if note_id and note_id in processed:
                        print("  ↷ 跳过已抓: %s" % c["title"][:30])
                        continue
                    await asyncio.sleep(random.uniform(1.5, 4.0))
                    r = await open_note(ctx, c["href"])
                    if r.get("risk") and args.captcha_pause > 0:
                        cleared = await wait_captcha(ctx, c["href"], args.captcha_pause)
                        if not cleared:
                            print("!! 人工验证未通过，停止（checkpoint 已保存，隔天再试）")
                            stopped = "risk"
                            break
                        print("  ↻ 已通过验证，冷却 60 秒后重试当前笔记")
                        await asyncio.sleep(60)
                        r = await open_note(ctx, c["href"])
                    if r.get("risk"):
                        print("!! 检测到风控/验证码页面，立即停止（请勿绕过验证码，隔天再试）")
                        stopped = "risk"
                        break
                    if r.get("blocked"):
                        blocked += 1
                        print("  ✗ 无法浏览: %s" % c["title"][:30])
                        if blocked >= 3:
                            print("!! 连续 3 篇无法浏览，session 疑似被风控，中止")
                            stopped = "blocked"
                            break
                        continue
                    if r.get("error"):
                        print("  ✗ 错误: %s %s" % (c["title"][:30], r["error"]))
                        continue
                    blocked = 0
                    ok += 1
                    if note_id:
                        processed.add(note_id)
                    r.update({"keyword": args.keyword,
                              "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
                    f.flush()
                    print("  ✓ %s | %s | 评论 %d 条" % (
                        r["title"][:34], r["author"][:14], len(r["comments"])))

                    # 提醒阈值 a / b：b>0 在 a、a+b、a+2b… 手动确认；b<=0 到 a 硬停
                    if args.remind_at and ok >= args.remind_at:
                        if args.remind_every <= 0:
                            print("!! 已达硬阈值 %d 篇，停止" % args.remind_at)
                            stopped = "threshold"
                            break
                        if (ok - args.remind_at) % args.remind_every == 0:
                            _save()
                            if not confirm("已读 %d 篇，是否继续？" % ok, args.yes):
                                stopped = "user"
                                break

                    # 批间动作：落盘 checkpoint + 冷却 + 重测登录（最后一批不冷却）
                    if i < n_read and i % args.batch_size == 0:
                        _save()
                        cool = random.uniform(args.cool_down_min,
                                              args.cool_down_max)
                        print("[%s] 批次完成 %d/%d，冷却 %.0f 秒，checkpoint 已保存"
                              % (datetime.now().strftime("%H:%M:%S"), ok, n_read,
                                 cool))
                        await asyncio.sleep(cool)
                        pg2 = await ctx.new_page()
                        await pg2.goto("https://www.xiaohongshu.com/",
                                       wait_until="domcontentloaded",
                                       timeout=60000)
                        await pg2.wait_for_timeout(3000)
                        login_ok = await pg2.evaluate(
                            "() => !!localStorage.getItem('RWP_LOGIN_TOKEN')")
                        await pg2.close()
                        if not login_ok:
                            print("!! 登录已失效，停止（checkpoint 已保存）")
                            stopped = "login"
                            break
        except KeyboardInterrupt:
            print("\n!! 收到中断信号，保存 checkpoint 后退出")
            _save()
            await ctx.close()
            print("可用 --resume 从 %s 继续" % ckpt_path)
            return 130

        _save()  # 收尾保存（无论何种停止方式）
        await ctx.close()
    if stopped:
        print("已停止（%s）。已完成 %d 篇，checkpoint: %s，可用 --resume 继续"
              % (stopped, ok, ckpt_path))
    else:
        print("完成: 成功 %d 篇, 输出 %s" % (ok, out_file))
    return 0


async def cmd_note(args):
    cookies, src = extract_cookies(args)
    print("cookie 来源: %s" % src)
    async with async_playwright() as pw:
        ctx = await launch_ctx(pw, args, cookies)
        r = await open_note(ctx, args.url)
        await ctx.close()
    print(json.dumps(r, ensure_ascii=False, indent=2))
    if args.out:
        os.makedirs(args.out, exist_ok=True)
        f = os.path.join(args.out, "xhs_note_%s.json" %
                         datetime.now().strftime("%Y%m%d_%H%M%S"))
        with open(f, "w", encoding="utf-8") as fp:
            json.dump(r, fp, ensure_ascii=False, indent=2)
        print("已保存: %s" % f)
    return 0


def main():
    ap = argparse.ArgumentParser(description="小红书登录态抓取（见 SKILL.md）")
    ap.add_argument("--browser", default="auto",
                    choices=["auto", "firefox", "chrome", "chromium", "brave"])
    ap.add_argument("--headed", action="store_true", help="有头模式（需桌面会话）")
    ap.add_argument("--profile-dir", default=None,
                    help="Playwright 持久化 profile 目录，跨次运行保留指纹/localStorage")
    ap.add_argument("--curl-cmd-file", default=None,
                    help="手动模式：浏览器 Copy as cURL 存的文件")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p1 = sub.add_parser("check-login", help="检测浏览器中的小红书登录是否有效")
    p1.set_defaults(func=cmd_check_login)

    p2 = sub.add_parser("search", help="搜索关键词并抓取笔记正文+评论")
    p2.add_argument("--keyword", required=True)
    p2.add_argument("--max-notes", type=int, default=20,
                    help="最终读取全文的笔记数 n（无硬上限，大批量建议配合提醒阈值）")
    p2.add_argument("--max-candidates", type=int, default=None,
                    help="搜索阶段最多收集的候选数 m（默认等于 --max-notes，"
                         "想浏览更多标题再读可调大）")
    p2.add_argument("--scroll-passes", type=int, default=5,
                    help="搜索页滚动加载轮数（也约束 m 的上限）")
    p2.add_argument("--remind-at", type=int, default=0,
                    help="提醒阈值 a：读到 a 篇时触发提醒（0=不启用）")
    p2.add_argument("--remind-every", type=int, default=0,
                    help="提醒间隔 b：b>0 在 a、a+b、a+2b… 每次手动确认继续；"
                         "b<=0 表示到 a 硬停")
    p2.add_argument("--yes", action="store_true",
                    help="自动确认所有提醒（后台运行用，风险自负）")
    p2.add_argument("--batch-size", type=int, default=25,
                    help="批次大小：每批结束后冷却 + 落盘 checkpoint")
    p2.add_argument("--cool-down-min", type=float, default=30,
                    help="批间冷却随机下限（秒）")
    p2.add_argument("--cool-down-max", type=float, default=45,
                    help="批间冷却随机上限（秒）")
    p2.add_argument("--captcha-pause", type=float, default=1,
                    help="遇到验证码页时弹出浏览器窗口，等待账号本人手动完成"
                         "（默认 1 分钟；0=关闭）。自动切换有头模式；自动打码仍禁止")
    p2.add_argument("--resume", action="store_true",
                    help="从 checkpoint 续抓（跳过已处理的 note_id）")
    p2.add_argument("--checkpoint", default=None,
                    help="checkpoint 文件路径（默认按 out 目录+关键词自动生成）")
    p2.add_argument("--out", default="xhs_data")
    p2.set_defaults(func=cmd_search)

    p3 = sub.add_parser("note", help="抓取单篇笔记（需带 xsec_token 的链接）")
    p3.add_argument("--url", required=True)
    p3.add_argument("--out", default=None)
    p3.set_defaults(func=cmd_note)

    args = ap.parse_args()
    lock_f = acquire_lock()  # 机器级互斥锁：拒绝与其它实例并行（见函数注释）
    if getattr(args, "captcha_pause", 0) > 0 and not args.headed:
        args.headed = True
        print("验证码人工处理已启用（%.0f 分钟）：自动切换有头模式"
              "（验证码窗口需要可见，需桌面会话）" % args.captcha_pause)
    try:
        sys.exit(asyncio.run(args.func(args)))
    except RuntimeError as e:
        print("错误: %s" % e, file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
