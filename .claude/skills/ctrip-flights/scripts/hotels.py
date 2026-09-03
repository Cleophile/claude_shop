#!/usr/bin/env python3
"""携程酒店查询（复用 ctrip-flights 的 Chrome profile 反爬方案）。

原理：先访问 hotels.ctrip.com 首页暖机（建立会话），在首页搜索框输入城市名，
从下拉建议里点选城市级条目 → 落地到正确的城市列表页（URL 带数字 cityId），
再用带 checkin/checkout 的列表 URL 重新加载，滚动后提取卡片 innerText。

坑（实测）：
- 列表页 URL 的 keyword/cityName 参数会被无视，页面默认显示本机所在城市
  （2026-08-24 查「陵水」返回的全是上海酒店）——必须走城市 cityId。
- 酒店列表页可能要求登录；--login-pause-min 会在登录页弹出窗口等人工登录
  （登录态保留在 profile 副本，后续查询复用）。
- 价格元素与简介不在同一容器：提取时取卡片块的 parent.innerText 兜底。

依赖同目录 ctrip.py 的 ensure_profile()/PROFILE（/tmp/chrome_profile_ctrip）。
"""
import argparse
import asyncio
import json
import os
import re
import sys

from playwright.async_api import async_playwright

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ctrip import ensure_profile, PROFILE  # noqa: E402

CHANNEL = "https://hotels.ctrip.com/"  # 根路径=国内酒店频道（/hotels/ 是海外频道，别去）

HOME_INPUT_SELS = [
    "#hotel-destination", "input[placeholder*='目的地']",
    "input[placeholder*='酒店']", "input[id*='dest']", "input[id*='search']",
    "input[class*='search']",
]
SUGGEST_SELS = [
    "[class*='suggest'] li", "[class*='autocomplete'] li",
    "[class*='suggest'] [class*='item']", "ul[class*='suggest'] li",
    "[class*='dropdown'] li", "li[class*='city']",
]
CARD_SELS = [
    "[class*='hotel-item']", "[class*='HotelItem']",
    "[class*='hotel-info']", "[class*='HotelInfo']",
    "li[class*='hotel']", ".hotel_list li", "[class*='list-item']",
]


def parse_block(text):
    m = re.search(r"[¥￥]\s*([\d,]+)", text)
    s = re.search(r"([\d.]+)分", text)
    lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
    return {
        "raw": text,
        "name": lines[0][:60] if lines else "",
        "price": int(m.group(1).replace(",", "")) if m else None,
        "score": float(s.group(1)) if s else None,
    }


async def extract_cards(page):
    raw = await page.evaluate(
        """(sels) => {
            let els = [];
            for (const s of sels) {
                els = document.querySelectorAll(s);
                if (els.length >= 3) break;
            }
            const out = [], seen = new Set();
            els.forEach(c => {
                // 沿 DOM 向上爬 5 层找含 ¥ 的卡片级容器（长度上限防爬到整个列表），
                // 价格框与简介不在同一容器，取最长的卡片级文本
                let node = c, t = '';
                for (let i = 0; i < 5 && node; i++) {
                    const tt = node.innerText.replace(/\\s+/g, ' ').trim();
                    if (tt.length > t.length && tt.length < 2500) t = tt;
                    if (tt.includes('¥') && tt.length < 2500) break;
                    node = node.parentElement;
                }
                const key = t.slice(0, 60);
                if (t.length > 20 && !seen.has(key)) {
                    seen.add(key);
                    out.push(t.slice(0, 1200));
                }
            });
            return out.slice(0, 40);
        }""", CARD_SELS)
    return [parse_block(t) for t in raw]


async def login_pause(page, minutes):
    print("== 检测到登录页：请在弹出的 Chrome 窗口手动登录携程"
          "（最多 %.0f 分钟），登录后脚本自动继续 ==" % minutes)
    import time as _time
    deadline = _time.time() + minutes * 60
    while _time.time() < deadline:
        await asyncio.sleep(5)
        if "passport.ctrip.com" not in page.url:
            print("== 登录成功，等待列表页渲染 ==")
            await page.wait_for_timeout(10000)
            return True
    print("!! 等待登录超时，停止")
    return False


async def main():
    ap = argparse.ArgumentParser(description="携程酒店价格查询")
    ap.add_argument("--city", required=True, help="城市名（如 陵水/万宁/三亚）")
    ap.add_argument("--city-id", type=int, default=None,
                    help="携程数字城市 id（陵水55/万宁45/三亚43，来自 m.ctrip.com "
                         "URL 段与 trip.com slug）。提供则跳过 UI 搜索直接查列表")
    ap.add_argument("--checkin", required=True, help="入住日期 YYYY-MM-DD")
    ap.add_argument("--checkout", required=True, help="离店日期 YYYY-MM-DD")
    ap.add_argument("--out", default="hotel_data", help="输出目录")
    ap.add_argument("--offscreen", action="store_true",
                    help="窗口移到屏幕外（-2400,-2400）")
    ap.add_argument("--login-pause-min", type=float, default=4,
                    help="若跳到登录页，弹出窗口等人工登录的最大分钟数（0=不等）")
    args = ap.parse_args()

    ensure_profile()
    async with async_playwright() as pw:
        extra = ["--disable-blink-features=AutomationControlled"]
        if args.offscreen:
            extra.append("--window-position=-2400,-2400")
        ctx = await pw.chromium.launch_persistent_context(
            PROFILE, channel="chrome", headless=False,
            viewport={"width": 1440, "height": 900}, locale="zh-CN",
            args=extra)
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        print("== 打开携程酒店首页（暖机） ==")
        await page.goto(CHANNEL, wait_until="domcontentloaded", timeout=60000)
        await page.wait_for_timeout(5000)

        if args.city_id:
            # 直连路径：已知数字 cityId，跳过 UI 搜索
            list_url = ("https://hotels.ctrip.com/hotels/list?city=%s"
                        "&checkin=%s&checkout=%s&adult=2&children=0"
                        % (args.city_id, args.checkin, args.checkout))
            print("== 跳转带日期列表页（city=%s） ==" % args.city_id)
            print(list_url)
            await page.goto(list_url, wait_until="domcontentloaded",
                            timeout=60000)
            await page.wait_for_timeout(12000)
            if "passport.ctrip.com" in page.url and args.login_pause_min > 0:
                if not await login_pause(page, args.login_pause_min):
                    await ctx.close()
                    return 2
        else:
            # UI 路径：首页搜索框输入城市，点选下拉建议中的城市级条目
            input_sel = None
            for s in HOME_INPUT_SELS:
                if await page.query_selector(s):
                    input_sel = s
                    break
            if not input_sel:
                print("!! 未找到搜索输入框，首页结构可能变了")
                await ctx.close()
                return 1
            await page.fill(input_sel, args.city)
            await page.wait_for_timeout(3000)
            picked = False
            for s in ["[data-stop-blur]"] + SUGGEST_SELS:
                items = await page.query_selector_all(s)
                if not items:
                    continue
                for it in items:
                    txt = ""
                    try:
                        txt = (await it.inner_text()).strip()
                    except Exception:
                        continue
                    if txt.startswith(args.city) and ("中国" in txt or "海南" in txt):
                        try:
                            await it.click(timeout=5000)
                            picked = True
                        except Exception:
                            continue
                        break
                if picked:
                    break
            if not picked:
                print("!! 未找到城市级下拉建议，尝试回车搜索")
                await page.keyboard.press("Enter")
            await page.wait_for_timeout(8000)
            print("== 落地页 URL:", page.url[:200])
            if "passport.ctrip.com" in page.url and args.login_pause_min > 0:
                if not await login_pause(page, args.login_pause_min):
                    await ctx.close()
                    return 2
            # 从落地 URL 提取数字 cityId，拼带日期的列表 URL 重新加载
            m = re.search(r"[?&]city=(\d+)", page.url)
            if m:
                list_url = ("https://hotels.ctrip.com/hotels/list?city=%s"
                            "&checkin=%s&checkout=%s&adult=2&children=0"
                            % (m.group(1), args.checkin, args.checkout))
                print("== 跳转带日期列表页 ==")
                print(list_url)
                await page.goto(list_url, wait_until="domcontentloaded",
                                timeout=60000)
                await page.wait_for_timeout(12000)
                if "passport.ctrip.com" in page.url and args.login_pause_min > 0:
                    if not await login_pause(page, args.login_pause_min):
                        await ctx.close()
                        return 2
            else:
                list_url = page.url
                print("== 未解析到 cityId，沿用当前页（可能无日期过滤） ==")

        for _ in range(6):
            await page.evaluate("() => window.scrollBy(0, 2500)")
            await page.wait_for_timeout(2500)
        cards = await extract_cards(page)
        print("== 酒店卡片数:", len(cards))
        # 日期生效验证：页面文本里应出现所查日期（如 10月4日/10-04）
        body = await page.evaluate("() => document.body ? document.body.innerText.slice(0, 6000) : ''")
        c1 = "%s月%s日" % (int(args.checkin[5:7]), int(args.checkin[8:10]))
        c2 = "%s月%s日" % (int(args.checkout[5:7]), int(args.checkout[8:10]))
        dates_ok = (c1 in body) and (c2 in body)
        print("== 日期生效验证(页面含 %s 与 %s): %s" % (c1, c2, dates_ok))
        if not dates_ok:
            print("!! 警告:页面可能未按指定日期过滤")
        priced = sum(1 for c in cards if c["price"])
        print("== 其中含价格:", priced)
        if not cards:
            print("!! 未提取到卡片，可能被反爬拦截（见落地页 URL）")
            await ctx.close()
            return 1
        os.makedirs(args.out, exist_ok=True)
        tag = "%s_%s_%s" % (args.city,
                            args.checkin.replace("-", ""),
                            args.checkout.replace("-", ""))
        out_file = os.path.join(args.out, "hotels_%s.json" % tag)
        payload = {"url": list_url, "landed_url": page.url,
                   "query": {"city": args.city, "checkin": args.checkin,
                             "checkout": args.checkout},
                   "dates_ok": dates_ok,
                   "hotels": cards}
        with open(out_file, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        print("已保存 %s" % out_file)
        await ctx.close()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
