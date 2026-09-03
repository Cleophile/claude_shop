#!/usr/bin/env python3
"""携程机票查询（ctrip-flights skill）。

原理：携程结果页 URL 直接带日期参数（往返 depdate=YYYY-MM-DD_YYYY-MM-DD），
先访问频道页暖机（建立会话），再跳结果页，滚动加载全部卡片后提取。

必须复用本机真实 Chrome profile 副本，否则被 whaleguard 反爬拦截。
"""
import argparse
import asyncio
import json
import os
import re
import subprocess
import sys

from playwright.async_api import async_playwright

CHANNEL = "https://flights.ctrip.com/online/channel"
PROFILE = "/tmp/chrome_profile_ctrip"

# 中文城市名 → 携程三字码（IATA）。不在表内的城市直接传 IATA 三字码。
CITY_MAP = {
    # 国内主要城市
    "上海": "sha", "北京": "bjs", "广州": "can", "深圳": "szx",
    "成都": "ctu", "杭州": "hgh", "南京": "nkg", "重庆": "ckg",
    "厦门": "xmn", "青岛": "tao", "昆明": "kmg", "乌鲁木齐": "urc",
    "西安": "sia", "武汉": "wuh", "长沙": "csx", "天津": "tsn",
    "香港": "hkg", "澳门": "mfm", "台北": "tpe",
    # 国际常用
    "第比利斯": "tbs", "巴统": "bus", "伊斯坦布尔": "ist", "迪拜": "dxb",
    "雅典": "ath", "多哈": "doh", "阿拉木图": "ala", "曼谷": "bkk",
    "新加坡": "sin", "东京": "tyo", "首尔": "sel", "巴黎": "par",
    "伦敦": "lon", "莫斯科": "mow", "法兰克福": "fra", "阿姆斯特丹": "ams",
}


def to_code(s):
    s = s.strip()
    if s in CITY_MAP:
        return CITY_MAP[s]
    if re.fullmatch(r"[A-Za-z]{3}", s):
        return s.lower()
    sys.exit("无法识别的城市「%s」：请用中文名（见 CITY_MAP）或 IATA 三字码" % s)


def ensure_profile():
    """首次运行：从本机 Chrome 复制一份 profile 到 /tmp（运行中的 Chrome 有锁，
    只能玩副本；副本里带真实 cookie 与浏览器指纹，是过 whaleguard 的关键）。"""
    if os.path.isdir(os.path.join(PROFILE, "Default")):
        return
    src = os.path.expanduser("~/.config/google-chrome")
    if not os.path.isdir(src):
        sys.exit("未找到 Chrome profile（~/.config/google-chrome），"
                 "请先安装并使用过一次 Chrome。")
    print("首次运行：复制本机 Chrome profile → %s ..." % PROFILE)
    subprocess.run(["rm", "-rf", PROFILE], check=True)
    subprocess.run(["rsync", "-a",
                    "--exclude=Cache*", "--exclude=Code Cache",
                    "--exclude=GPUCache", "--exclude=Service Worker",
                    "--exclude=*.tmp",
                    src + "/", PROFILE + "/"], check=True)
    # 副本里残留的 Singleton 锁会让 Chrome 拒绝启动
    for f in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        p = os.path.join(PROFILE, f)
        if os.path.exists(p):
            os.remove(p)


def parse_card(text):
    """从卡片文本提取结构化字段（raw 为完整文本，解析失败以 raw 为准）。"""
    m = re.search(r"¥([\d,]+)起", text)
    left = re.search(r"剩(\d+)张", text)
    return {
        "raw": text,
        "airline": text.split()[0] if text else "",
        "flights": re.findall(r"\b[A-Z0-9]{2}\d{2,4}\b", text),
        "times": re.findall(r"\b\d{2}:\d{2}\b", text),
        "price": int(m.group(1).replace(",", "")) if m else None,
        "tickets_left": int(left.group(1)) if left else None,
    }


async def extract_cards(page):
    raw = await page.evaluate("""() => {
        const out = [];
        const sels = ['div.flight-box', '[class*="flight-box"]',
                      '[class*="FlightItem"]'];
        let els = [];
        for (const s of sels) {
            els = document.querySelectorAll(s);
            if (els.length >= 3) break;
        }
        els.forEach(c => {
            const t = c.innerText.replace(/\\s+/g, ' ').trim();
            if (t.length > 10) out.push(t);
        });
        return out;
    }""")
    return [parse_card(t) for t in raw]


async def main():
    ap = argparse.ArgumentParser(description="携程机票价格查询")
    ap.add_argument("--dep", required=True, help="出发城市（中文名或 IATA 三字码）")
    ap.add_argument("--arr", required=True, help="到达城市（中文名或 IATA 三字码）")
    ap.add_argument("--dep-date", required=True, help="去程日期 YYYY-MM-DD")
    ap.add_argument("--ret-date", default=None, help="返程日期 YYYY-MM-DD（往返必填）")
    ap.add_argument("--oneway", action="store_true", help="单程查询")
    ap.add_argument("--headless", action="store_true",
                    help="无头模式（不弹窗口）。实测被 whaleguard 拦截（0 卡片），仅留作实验")
    ap.add_argument("--offscreen", action="store_true",
                    help="窗口移到屏幕外（-2400,-2400）：有头渲染不变、过反爬，但屏幕上看不到")
    ap.add_argument("--out", default="ctrip_data", help="输出目录（默认 ctrip_data）")
    args = ap.parse_args()

    dep, arr = to_code(args.dep), to_code(args.arr)
    d = args.dep_date
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", d):
        sys.exit("--dep-date 格式应为 YYYY-MM-DD")
    if args.oneway:
        list_url = ("https://flights.ctrip.com/online/list/oneway-%s-%s"
                    "?depdate=%s&cabin=y_s&adult=1&child=0&infant=0"
                    % (dep, arr, d))
        tag = d.replace("-", "")
    else:
        r = args.ret_date
        if not r or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", r):
            sys.exit("往返查询需 --ret-date（YYYY-MM-DD），或加 --oneway")
        list_url = ("https://flights.ctrip.com/online/list/round-%s-%s"
                    "?depdate=%s_%s&cabin=y_s&adult=1&child=0&infant=0"
                    % (dep, arr, d, r))
        tag = "%s_%s" % (d.replace("-", ""), r.replace("-", ""))

    ensure_profile()
    async with async_playwright() as pw:
        extra = ["--disable-blink-features=AutomationControlled"]
        if args.offscreen:
            extra.append("--window-position=-2400,-2400")
        ctx = await pw.chromium.launch_persistent_context(
            PROFILE, channel="chrome", headless=args.headless,
            viewport={"width": 1440, "height": 900}, locale="zh-CN",
            args=extra)
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        print("== 打开携程机票频道页（暖机，建立会话） ==")
        await page.goto(CHANNEL, wait_until="domcontentloaded", timeout=60000)
        await page.wait_for_timeout(6000)
        print("== 跳转结果页 ==")
        print(list_url)
        await page.goto(list_url, wait_until="domcontentloaded", timeout=60000)
        await page.wait_for_timeout(15000)
        for _ in range(6):
            await page.evaluate("() => window.scrollBy(0, 2500)")
            await page.wait_for_timeout(2500)
        cards = await extract_cards(page)
        print("== 卡片总数:", len(cards))
        if not cards:
            print("!! 未提取到卡片，可能被反爬拦截")
            await ctx.close()
            return 1
        os.makedirs(args.out, exist_ok=True)
        out_file = os.path.join(args.out, "ctrip_flights_%s.json" % tag)
        payload = {"url": list_url,
                   "query": {"dep": dep, "arr": arr,
                             "dep_date": d, "ret_date": args.ret_date},
                   "cards": cards}
        with open(out_file, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        for c in cards:
            print("-", c["raw"][:200])
        print("已保存", out_file)
        await ctx.close()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
