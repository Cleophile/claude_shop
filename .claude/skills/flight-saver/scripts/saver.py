#!/usr/bin/env python3
"""flight-saver：编排 ctrip-flights 查询，对比多种省钱策略的真实机票价格。

所有机票价格均为携程实时查询的含税价（每人，经济舱）；高铁耗时/票价为静态
估算（以 12306 为准）。策略按默认优先级从高到低：

  baseline   基准往返 A⇄B（结果内同时拆出直飞/中转最低价）
  oneway     单程拆买 A→B + B→A（常比往返打包便宜，且可混搭航司）
  dateshift  日期网格（去/回偏移笛卡尔积，近基准优先）
  nearby     临近城市出发/到达（交通方便优先，含高铁耗时与票价估算）
  combo      组合查询：出发地×到达地×日期自由组合（--combo 显式 / --auto-combo 自动）
  openjaw    开口程三变体：去程换城 C→B+B→A / 回程换城 A→B+D→A / 双开口 C→B+D→A
  stopover   中转停留 A→C + C→B + B→A（需 --stopover-city，C 停留游玩）

查询预算 --max-queries（默认 6）按优先级贪心填充；相同 (航线,日期,单程/往返)
的查询自动去重复用。频控红线继承 ctrip-flights：同一航线一天 ≤2-3 次查询，
完整 hunt 建议一天 ≤1-2 次，勿并行、勿高频轮询。
"""
import argparse
import json
import random
import re
import shutil
import subprocess
import sys
import time
import unicodedata
from datetime import datetime, timedelta
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[4]
CTRIP = REPO_ROOT / ".claude" / "skills" / "ctrip-flights" / "scripts" / "ctrip.py"

# 临近城市表：城市 → [(临近出发城市, IATA, 高铁耗时分钟, 二等座票价估算元)]
# 原则：看交通方便与否（高铁约 5h 内，如京沪 4.5h），不是地理距离；耗时/票价为估算。
NEARBY = {
    "北京": [("天津", "tsn", 30, 55), ("石家庄", "sjw", 65, 130)],
    "天津": [("北京", "bjs", 30, 55)],
    "石家庄": [("北京", "bjs", 65, 130), ("郑州", "cgo", 95, 190)],
    "上海": [("杭州", "hgh", 55, 73), ("南京", "nkg", 70, 135), ("北京", "bjs", 270, 553),
             ("无锡", "wux", 45, 60)],
    "苏州": [("上海", "sha", 30, 40), ("无锡", "wux", 15, 20)],
    "杭州": [("上海", "sha", 55, 73), ("南京", "nkg", 80, 118)],
    "南京": [("上海", "sha", 70, 135), ("杭州", "hgh", 80, 118), ("合肥", "hfe", 55, 67)],
    "合肥": [("南京", "nkg", 55, 67), ("上海", "sha", 140, 160)],
    "无锡": [("上海", "sha", 45, 60), ("南京", "nkg", 60, 80)],
    "广州": [("深圳", "szx", 35, 75), ("珠海", "zuh", 60, 70), ("香港", "hkg", 60, 215)],
    "深圳": [("香港", "hkg", 18, 75), ("广州", "can", 35, 75)],
    "珠海": [("澳门", "mfm", 0, 0), ("广州", "can", 60, 70)],
    "香港": [("深圳", "szx", 18, 75), ("澳门", "mfm", 60, 160)],
    "澳门": [("珠海", "zuh", 0, 0)],
    "成都": [("重庆", "ckg", 70, 155), ("绵阳", "mig", 40, 45)],
    "重庆": [("成都", "ctu", 70, 155)],
    "西安": [("郑州", "cgo", 120, 240)],
    "郑州": [("西安", "sia", 120, 240), ("石家庄", "sjw", 95, 190), ("武汉", "wuh", 120, 245)],
    "武汉": [("长沙", "csx", 80, 165), ("郑州", "cgo", 120, 245), ("合肥", "hfe", 110, 134)],
    "长沙": [("武汉", "wuh", 80, 165)],
    "厦门": [("福州", "foc", 100, 85), ("泉州", "jjn", 25, 25)],
    "福州": [("厦门", "xmn", 100, 85)],
    "青岛": [("济南", "tna", 120, 120), ("烟台", "ynt", 70, 60)],
    "济南": [("青岛", "tao", 120, 120), ("北京", "bjs", 90, 195)],
    "沈阳": [("大连", "dlc", 100, 180)],
    "大连": [("沈阳", "she", 100, 180)],
    "哈尔滨": [("长春", "cgq", 60, 110)],
    "长春": [("哈尔滨", "hrb", 60, 110), ("沈阳", "she", 70, 145)],
    "昆明": [("大理", "dlu", 120, 145)],
    "海口": [("三亚", "syx", 90, 100)],
    "三亚": [("海口", "hak", 90, 100)],
    "南宁": [("桂林", "kwl", 135, 105)],
    "桂林": [("南宁", "nng", 135, 105)],
    "贵阳": [("遵义", "zyi", 50, 50)],
}

# IATA → 中文（用于显示）
IATA2CN = {}
for _cn, _lst in NEARBY.items():
    for _name, _iata, _m, _c in _lst:
        IATA2CN[_iata] = _name
IATA2CN.update({
    "bjs": "北京", "sha": "上海", "can": "广州", "szx": "深圳", "ctu": "成都",
    "ckg": "重庆", "hkg": "香港", "mfm": "澳门", "tsn": "天津", "wuh": "武汉",
    "csx": "长沙", "cgo": "郑州", "sia": "西安", "nkg": "南京", "hgh": "杭州",
    "tao": "青岛", "tna": "济南", "xmn": "厦门", "foc": "福州", "kmg": "昆明",
    "urc": "乌鲁木齐", "dlc": "大连", "she": "沈阳", "hrb": "哈尔滨",
    "cgq": "长春", "hak": "海口", "syx": "三亚", "nng": "南宁", "kwl": "桂林",
    "kwe": "贵阳", "dlu": "大理", "zuh": "珠海",
    # 国际常用
    "tbs": "第比利斯", "bus": "巴统", "mow": "莫斯科", "led": "圣彼得堡",
    "cai": "开罗", "ist": "伊斯坦布尔", "dxb": "迪拜", "doh": "多哈",
    "bkk": "曼谷", "sin": "新加坡", "tyo": "东京", "sel": "首尔", "par": "巴黎",
    "lon": "伦敦", "ala": "阿拉木图", "ath": "雅典", "ams": "阿姆斯特丹",
    "fra": "法兰克福", "tpe": "台北", "xmn": "厦门", "mfm": "澳门",
})

DEFAULT_ORDER = ["baseline", "oneway", "dateshift", "nearby", "openjaw", "combo", "stopover"]


def cn(city):
    """IATA/中文 → 显示名。"""
    if re.fullmatch(r"[A-Za-z]{3}", city or ""):
        return IATA2CN.get(city.lower(), city.upper())
    return city


def fmt(v):
    if v is None:
        return "N/A"
    return "{:,}".format(v)


def wlen(s):
    """终端显示宽度（中日韩全角按 2 计）。"""
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in str(s))


def pad(s, w):
    return s + " " * max(0, w - wlen(s))


def shift(date_str, days):
    """YYYY-MM-DD 加减天数。"""
    return (datetime.strptime(date_str, "%Y-%m-%d") + timedelta(days=days)).strftime("%Y-%m-%d")


def date_grid(window):
    """日期网格：去程偏移 × 返程偏移的笛卡尔积（不含 0,0），
    按距基准距离近→远、返程偏后优先排序，上限 12 组。
    注意：不能只取对角线组合——(-1,0)（提前一天走、原日回）这类混合组合常是最优。"""
    pairs = [(sd, sr)
             for sd in range(-window, window + 1)
             for sr in range(-window, window + 1)
             if (sd, sr) != (0, 0)]
    pairs.sort(key=lambda p: (abs(p[0]) + abs(p[1]), -p[1]))
    return pairs[:12]


def get_nearby(city, override):
    """返回 [(名称, IATA/原名, 高铁分钟或 None, 票价估算或 None)]；override 时无高铁数据。"""
    if override is not None:
        return [(cn(c.strip()), c.strip(), None, None) for c in override.split(",") if c.strip()]
    if re.fullmatch(r"[A-Za-z]{3}", city):
        city = IATA2CN.get(city.lower(), city)
    return list(NEARBY.get(city, []))


class Query:
    def __init__(self, strategy, dep, arr, dep_date, ret_date=None, oneway=False):
        self.strategy = strategy
        self.dep, self.arr = dep, arr
        self.dep_date, self.ret_date, self.oneway = dep_date, ret_date, oneway

    @property
    def key(self):
        return (self.dep, self.arr, self.dep_date, self.ret_date, self.oneway)

    @property
    def desc(self):
        if self.oneway:
            return "%s→%s %s 单程" % (cn(self.dep), cn(self.arr), self.dep_date)
        return "%s⇄%s %s / %s" % (cn(self.dep), cn(self.arr), self.dep_date, self.ret_date)


def build_plan(args, dep, arr, d1, d2):
    """按优先级 + 预算贪心生成查询计划（相同查询自动去重）。"""
    budget = args.max_queries
    plan = {}
    order = args.strategy.split(",") if args.strategy else DEFAULT_ORDER
    unknown = [s for s in order if s not in DEFAULT_ORDER]
    if unknown:
        sys.exit("未知策略：%s（可选：%s）" % (",".join(unknown), ",".join(DEFAULT_ORDER)))
    enabled = set(order)

    def add_all(strategy, legs):
        for q in legs:
            if q.key in plan:
                continue
            if len(plan) >= budget:
                return False
            plan[q.key] = q
        return True

    def room(legs):
        return len(plan) + len([q for q in legs if q.key not in plan]) <= budget

    if "baseline" in enabled:
        add_all("baseline", [Query("baseline", dep, arr, d1, d2)])

    if "oneway" in enabled:
        legs = [Query("oneway", dep, arr, d1, oneway=True),
                Query("oneway", arr, dep, d2, oneway=True)]
        if room(legs):
            add_all("oneway", legs)

    # 用户显式指定中转停留城市时，优先于通用策略（仅晚于 baseline/oneway）
    if "stopover" in enabled and args.stopover_city:
        c = args.stopover_city
        if c in (dep, arr):
            sys.exit("中转停留城市不能等于出发或到达城市")
        legs = [Query("stopover", dep, c, d1, oneway=True),
                Query("stopover", c, arr, shift(d1, args.stopover_nights), oneway=True),
                Query("stopover", arr, dep, d2, oneway=True)]
        if room(legs):
            add_all("stopover", legs)

    # 显式组合查询：3 段=城市,去程,返程；4 段=出发地,到达地,去程,返程（完全自由），
    # 优先于通用策略。4 段形式允许任意换城组合（含单端换城、双端换城）。
    if "combo" in enabled and args.combo:
        dep_near = get_nearby(dep, args.nearby_dep)
        arr_near = get_nearby(arr, args.nearby_arr)

        def near_hit(city, cands):
            return any(city == c[1] or city == c[0] for c in cands)

        for spec in args.combo:
            parts = [p.strip() for p in spec.split(",")]
            if len(parts) == 3:
                city, x, y = parts
                if city in (dep, arr):
                    sys.exit("组合城市不能等于出发或到达城市")
                # 城市是 B 侧临近 → 到达侧组合（飞过去再高铁）；否则按出发侧处理
                if near_hit(city, arr_near) and not near_hit(city, dep_near):
                    cd, ca = dep, city
                else:
                    cd, ca = city, arr
            elif len(parts) == 4:
                cd, ca, x, y = parts
                if cd == ca:
                    sys.exit("组合出发地与到达地不能相同：%s" % spec)
            else:
                sys.exit("--combo 格式：城市,去程,返程（3 段）或 出发地,到达地,去程,返程（4 段）")
            if not all(re.fullmatch(r"\d{4}-\d{2}-\d{2}", p) for p in (x, y)):
                sys.exit("--combo 日期应为 YYYY-MM-DD：%s" % spec)
            if y < x:
                sys.exit("组合日期返程不能早于去程：%s" % spec)
            q = Query("combo", cd, ca, x, y)
            if q.key in plan:
                continue
            if len(plan) >= budget:
                break
            plan[q.key] = q

    if "dateshift" in enabled:
        # 自动模式下日期微调最多占 2 次查询，给 nearby 留预算；显式指定时不受限
        max_shifts = 99 if (args.strategy and "dateshift" in enabled) else 2
        for sd, sr in date_grid(args.date_window)[:max_shifts]:
            q = Query("dateshift", dep, arr, shift(d1, sd), shift(d2, sr))
            if q.key in plan:
                continue
            if len(plan) >= budget:
                break
            plan[q.key] = q

    if "nearby" in enabled:
        for cand in get_nearby(dep, args.nearby_dep)[:3]:
            q = Query("nearby", cand[1], arr, d1, d2)
            if q.key in plan:
                continue
            if len(plan) >= budget:
                break
            plan[q.key] = q
        for cand in get_nearby(arr, args.nearby_arr)[:3]:
            q = Query("nearby", dep, cand[1], d1, d2)
            if q.key in plan:
                continue
            if len(plan) >= budget:
                break
            plan[q.key] = q

    # 开口程三变体（结构 × 城市）：回程换城 / 去程换城 / 双开口（单程腿自动去重复用）
    if "openjaw" in enabled:
        arr_c = get_nearby(arr, args.nearby_arr)
        dep_c = get_nearby(dep, args.nearby_dep)
        if arr_c:
            legs = [Query("openjaw", dep, arr, d1, oneway=True),
                    Query("openjaw", arr_c[0][1], dep, d2, oneway=True)]
            if room(legs):
                add_all("openjaw", legs)
        if dep_c:
            legs = [Query("openjaw", dep_c[0][1], arr, d1, oneway=True),
                    Query("openjaw", arr, dep, d2, oneway=True)]
            if room(legs):
                add_all("openjaw", legs)
        if dep_c and arr_c:
            legs = [Query("openjaw", dep_c[0][1], arr, d1, oneway=True),
                    Query("openjaw", arr_c[0][1], dep, d2, oneway=True)]
            if room(legs):
                add_all("openjaw", legs)

    # 自动组合（--auto-combo 深度 1/2/3）：城市×日期 → +双端换城 → +双端换城×日期
    if "combo" in enabled and args.auto_combo > 0:
        dep_near = get_nearby(dep, args.nearby_dep)[:2]
        arr_near = get_nearby(arr, args.nearby_arr)[:2]
        pairs = date_grid(args.date_window)[:2]
        cands = []
        for c in dep_near:
            for sd, sr in pairs:
                cands.append(Query("combo", c[1], arr, shift(d1, sd), shift(d2, sr)))
        for c in arr_near:
            for sd, sr in pairs:
                cands.append(Query("combo", dep, c[1], shift(d1, sd), shift(d2, sr)))
        if args.auto_combo >= 2:
            for cd in dep_near:
                for ca in arr_near:
                    cands.append(Query("combo", cd[1], ca[1], d1, d2))
        if args.auto_combo >= 3:
            for cd in dep_near:
                for ca in arr_near:
                    for sd, sr in pairs:
                        cands.append(Query("combo", cd[1], ca[1], shift(d1, sd), shift(d2, sr)))
        for q in cands:
            if q.key in plan:
                continue
            if len(plan) >= budget:
                break
            plan[q.key] = q

    return list(plan.values())


def card_line(price, c):
    """最低班次卡片 → 单行描述。"""
    segs = "/".join(c.get("flights", [])[:4])
    times = " ".join(c.get("times", [])[:4])
    return "%s %s %s ¥%s" % (c.get("airline", ""), segs, times, fmt(price))


def run_query(q, out_dir, idx, args):
    """执行一次携程查询，返回解析结果 dict 或 None（失败）。"""
    tag = "q%02d_%s_%s_%s" % (idx, q.strategy, cn(q.dep), cn(q.arr))
    tag = re.sub(r"[^0-9A-Za-z一-鿿]+", "_", tag)
    qdir = out_dir / tag
    cmd = [sys.executable, str(CTRIP), "--dep", q.dep, "--arr", q.arr,
           "--dep-date", q.dep_date]
    if q.oneway:
        cmd.append("--oneway")
    else:
        cmd += ["--ret-date", q.ret_date]
    cmd += ["--out", str(qdir)]
    if args.headless:
        cmd += ["--headless"]
    elif args.hidden:
        if shutil.which("xvfb-run"):
            cmd = ["xvfb-run", "-a"] + cmd
        else:
            cmd += ["--offscreen"]
    print("\n--- [%s] %s ---" % (q.strategy, q.desc))
    t0 = time.time()
    proc = subprocess.run(cmd)
    if proc.returncode != 0:
        print("!! 查询失败（exit %d），可能无航班或被风控拦截" % proc.returncode)
        return None
    files = sorted(qdir.glob("ctrip_flights_*.json"), key=lambda p: p.stat().st_mtime)
    if not files:
        print("!! 未生成结果文件")
        return None
    with open(files[-1], encoding="utf-8") as f:
        payload = json.load(f)
    cards = payload.get("cards", [])
    prices = [(c.get("price"), c) for c in cards if c.get("price")]
    if not prices:
        print("!! 卡片无价格信息")
        return None
    # 中转识别：卡片文本含"转N次/中转/经停"，或含多个航班号（如 CZ8804/CZ341）
    def is_transit(c):
        raw = c.get("raw", "")
        if re.search(r"转\s*\d+\s*次|中转|经停", raw):
            return True
        return len(c.get("flights", []) or []) >= 2

    direct = [(p, c) for p, c in prices if not is_transit(c)]
    transit = [(p, c) for p, c in prices if is_transit(c)]
    price_min = min(p[0] for p in prices)
    direct_min = min((p[0] for p in direct), default=None)
    transit_min = min((p[0] for p in transit), default=None)
    top = sorted(prices, key=lambda t: t[0])[:3]
    print("   最低 ¥%s | 直飞 ¥%s | 中转 ¥%s（%d 张卡片，用时 %ds）"
          % (fmt(price_min), fmt(direct_min), fmt(transit_min),
             len(cards), int(time.time() - t0)))
    return {
        "price_min": price_min,
        "direct_min": direct_min,
        "transit_min": transit_min,
        "cards": len(cards),
        "file": str(files[-1]),
        "top": [card_line(p, c) for p, c in top],
    }


def analyze(args, dep, arr, d1, d2, plan, results, queried):
    """组合各查询结果 → 策略行。"""
    def rnd(dc, ac, x, y):   # 往返结果
        return results.get((dc, ac, x, y, False))

    def one(dc, ac, x):      # 单程结果
        return results.get((dc, ac, x, None, True))

    def leg_desc(dc, ac, x):
        return "%s→%s %s" % (cn(dc), cn(ac), x)

    rows = []
    base = rnd(dep, arr, d1, d2)
    base_min = base["price_min"] if base else None

    def add(name, total, notes=None, top=None):
        rows.append({"name": name, "total": total, "savings": None,
                     "notes": notes or [], "top": top or []})

    # 基准往返（结果内同时拆出直飞/中转最低价）
    if (dep, arr, d1, d2, False) in queried:
        if base:
            notes = []
            dm, tm = base["direct_min"], base["transit_min"]
            if dm is not None:
                notes.append("直飞最低 ¥%s" % fmt(dm))
            if tm is not None and (dm is None or tm < dm):
                notes.append("中转最低 ¥%s" % fmt(tm))
            add("基准往返", base_min, notes, base["top"])
        else:
            add("基准往返", None, ["查询失败（可能无航班或被风控）"])

    # 单程拆买（两条腿都实际查询过才输出，避免开口程单腿误触发）
    if (dep, arr, d1, None, True) in queried and (arr, dep, d2, None, True) in queried:
        r1, r2 = one(dep, arr, d1), one(arr, dep, d2)
        if r1 and r2:
            add("单程拆买", r1["price_min"] + r2["price_min"],
                ["去 ¥%s + 回 ¥%s" % (fmt(r1["price_min"]), fmt(r2["price_min"]))],
                r1["top"][:1] + r2["top"][:1])
        else:
            missing = leg_desc(dep, arr, d1) if not r1 else leg_desc(arr, dep, d2)
            add("单程拆买", None, ["%s 查询失败" % missing])

    # 日期微调（记录已处理的键，避免与组合查询的纯日期行重复输出）
    handled = set()
    for sd, sr in date_grid(args.date_window):
        x, y = shift(d1, sd), shift(d2, sr)
        if (dep, arr, x, y, False) in queried:
            handled.add((dep, arr, x, y, False))
            r = rnd(dep, arr, x, y)
            if r:
                add("日期微调（去%+d/回%+d）" % (sd, sr), r["price_min"],
                    ["%s ⇄ %s" % (x, y)], r["top"][:1])
            else:
                add("日期微调（去%+d/回%+d）" % (sd, sr), None, ["查询失败"])

    # 临近城市出发 / 到达
    for side, cands in (("出发", get_nearby(dep, args.nearby_dep)),
                        ("到达", get_nearby(arr, args.nearby_arr))):
        for cand in cands[:3]:
            key = (cand[1], arr, d1, d2, False) if side == "出发" else (dep, cand[1], d1, d2, False)
            if key not in queried:
                continue
            r = rnd(*key[:4])
            name = "临近城市%s·%s" % (side, cand[0])
            if r:
                if side == "出发":
                    notes = ["从 %s 出发" % cand[0]]
                else:
                    notes = ["飞到 %s 再高铁" % cand[0]]
                if cand[2] is not None:
                    if cand[2] == 0:
                        notes.append("口岸过关")
                    else:
                        notes.append("高铁 %d 分钟（2×¥%s 估算，以12306为准）" % (cand[2], fmt(cand[3])))
                total = r["price_min"] + (2 * cand[3] if cand[3] else 0)
                add(name, total, notes, r["top"][:1])
            else:
                add(name, None, ["查询失败"])

    # 组合查询：出发地×到达地×日期任意自由组合（--combo 显式 / --auto-combo 自动）
    def near_entry(cands, city):
        for c in cands:
            if city == c[1] or city == c[0]:
                return c
        return None

    for q in [q for q in plan if q.strategy == "combo"]:
        # 纯日期变化（未换城）→ 归入日期微调行，避免与 dateshift 重复
        if q.dep == dep and q.arr == arr:
            if q.key in handled:
                continue
            r = results.get(q.key)
            if r:
                add("日期微调（%s ⇄ %s）" % (q.dep_date, q.ret_date), r["price_min"],
                    ["%s ⇄ %s" % (q.dep_date, q.ret_date)], r["top"][:1])
            elif q.key in queried:
                add("日期微调（%s ⇄ %s）" % (q.dep_date, q.ret_date), None, ["查询失败"])
            continue
        r = results.get(q.key)
        city_parts, date_part, notes = [], "", ["%s ⇄ %s" % (q.dep_date, q.ret_date)]
        hsr_total = 0
        if q.dep != dep:
            city_parts.append("%s出发" % cn(q.dep))
            e = near_entry(get_nearby(dep, args.nearby_dep), q.dep)
            if e is not None and e[2] is not None:
                if e[2] == 0:
                    notes.append("口岸过关")
                else:
                    notes.append("高铁 %d 分钟（2×¥%s 估算，以12306为准）" % (e[2], fmt(e[3])))
                    hsr_total += 2 * e[3]
            else:
                notes.append("%s 高铁费用未估算（请自行查12306）" % cn(q.dep))
        if q.arr != arr:
            city_parts.append("到达%s" % cn(q.arr))
            e = near_entry(get_nearby(arr, args.nearby_arr), q.arr)
            if e is not None and e[2] is not None:
                if e[2] == 0:
                    notes.append("口岸过关")
                else:
                    notes.append("高铁 %d 分钟（2×¥%s 估算，以12306为准）" % (e[2], fmt(e[3])))
                    hsr_total += 2 * e[3]
            else:
                notes.append("%s 高铁费用未估算（请自行查12306）" % cn(q.arr))
        if (q.dep_date, q.ret_date) != (d1, d2):
            date_part = "%s⇄%s" % (q.dep_date, q.ret_date)
        label = "组合·" + "+".join(city_parts + ([date_part] if date_part else []))
        if r:
            add(label, r["price_min"] + hsr_total, notes, r["top"][:1])
        elif q.key in queried:
            add(label, None, ["查询失败"])

    # 开口程三变体（结构 × 城市）：回程换城 A→B+D→A / 去程换城 C→B+B→A / 双开口 C→B+D→A
    def oj_row(name, l1, l2, hsrs):
        """l1/l2 = (dep, arr, date) 单程腿；hsrs = [(分钟或 None, 票价或 None, 描述)] 单程高铁。"""
        k1 = (l1[0], l1[1], l1[2], None, True)
        k2 = (l2[0], l2[1], l2[2], None, True)
        if k1 not in queried and k2 not in queried:
            return
        r1, r2 = one(l1[0], l1[1], l1[2]), one(l2[0], l2[1], l2[2])
        if r1 and r2:
            total = r1["price_min"] + r2["price_min"]
            notes = ["%s→%s + %s→%s" % (cn(l1[0]), cn(l1[1]), cn(l2[0]), cn(l2[1]))]
            for m, c, desc in hsrs:
                if m is None:
                    notes.append("%s 高铁费用未估算" % desc)
                elif m == 0:
                    notes.append("口岸过关")
                else:
                    notes.append("%s 高铁 %d 分钟（¥%s 估算）" % (desc, m, fmt(c)))
                    total += c
            add(name, total, notes, r1["top"][:1] + r2["top"][:1])
        elif k1 in queried and k2 in queried:
            add(name, None, ["查询失败"])

    dep_c = get_nearby(dep, args.nearby_dep)
    arr_c = get_nearby(arr, args.nearby_arr)
    if arr_c:
        e = arr_c[0]
        oj_row("开口程·回程换城", (dep, arr, d1), (e[1], dep, d2),
               [(e[2], e[3], "B→%s" % e[0])])
    if dep_c:
        e = dep_c[0]
        oj_row("开口程·去程换城", (e[1], arr, d1), (arr, dep, d2),
               [(e[2], e[3], "A→%s" % e[0])])
    if dep_c and arr_c:
        e1, e2 = dep_c[0], arr_c[0]
        oj_row("双开口程", (e1[1], arr, d1), (e2[1], dep, d2),
               [(e1[2], e1[3], "A→%s" % e1[0]), (e2[2], e2[3], "B→%s" % e2[0])])

    # 中转停留 A→C + C→B + B→A
    if args.stopover_city:
        c = args.stopover_city
        mid = shift(d1, args.stopover_nights)
        if ((dep, c, d1, None, True) in queried or (c, arr, mid, None, True) in queried
                or (arr, dep, d2, None, True) in queried):
            r1, r2, r3 = one(dep, c, d1), one(c, arr, mid), one(arr, dep, d2)
            if r1 and r2 and r3:
                total = r1["price_min"] + r2["price_min"] + r3["price_min"]
                notes = ["%s 停留 %d 晚（住宿另计）" % (cn(c), args.stopover_nights)]
                add("中转停留·%s" % cn(c), total, notes,
                    r1["top"][:1] + r2["top"][:1] + r3["top"][:1])
            else:
                add("中转停留·%s" % cn(c), None, ["查询失败"])

    if base_min is not None:
        for r in rows:
            if r["total"] is not None:
                r["savings"] = base_min - r["total"]
    valid = sorted([r for r in rows if r["total"] is not None], key=lambda r: r["total"])
    return rows, valid, base_min


def summary_text(rows, valid, base_min, args, dep, arr, d1, d2, stats):
    lines = []
    lines.append("=" * 74)
    lines.append("flight-saver 结果：%s ⇄ %s  %s 去 / %s 回（携程含税价/人）"
                 % (cn(dep), cn(arr), d1, d2))
    lines.append("=" * 74)
    lines.append("执行 %s" % stats)
    lines.append("")
    if not valid:
        lines.append("没有成功的查询结果。")
        return "\n".join(lines)
    lines.append("%s|%s|%s|%s" % (pad("方案", 26), pad("总价", 10), pad("较基准", 12), "说明"))
    for r in rows:
        total = "¥" + fmt(r["total"]) if r["total"] is not None else "失败"
        if r["savings"] is None:
            sav = "—"
        elif r["savings"] > 0:
            sav = "省 ¥%s" % fmt(r["savings"])
        elif r["savings"] < 0:
            sav = "贵 ¥%s" % fmt(-r["savings"])
        else:
            sav = "基准"
        lines.append("%s|%s|%s|%s" % (pad(r["name"], 26), pad(total, 10),
                                      pad(sav, 12), "；".join(r["notes"])))
    lines.append("")
    lines.append("各方案最低班次：")
    for r in valid[:5]:
        lines.append("  %s：%s" % (r["name"], " / ".join(r["top"])))
    rec = None
    if base_min is not None:
        for r in valid:
            if r["savings"] and r["savings"] > 0:
                rec = r
                break
    lines.append("")
    if rec:
        lines.append("✅ 推荐：%s，总价 ¥%s（较基准省 ¥%s）"
                     % (rec["name"], fmt(rec["total"]), fmt(rec["savings"])))
        lines.append("   注意：高铁费用为估算（以 12306 为准）；中转停留方案住宿另计；以出票支付页为准。")
    else:
        lines.append("ℹ️ 基准往返已是最便宜（或所有策略均查询失败）。")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description="flight-saver：省钱策略 × 携程真实票价")
    ap.add_argument("--dep", required=True, help="出发城市（中文名或 IATA 三字码）")
    ap.add_argument("--arr", required=True, help="到达城市（中文名或 IATA 三字码）")
    ap.add_argument("--dep-date", required=True, help="去程日期 YYYY-MM-DD")
    ap.add_argument("--ret-date", required=True, help="返程日期 YYYY-MM-DD")
    ap.add_argument("--strategy", default=None,
                    help="只跑指定策略（逗号分隔）：%s；默认按优先级 + 预算自动" % ",".join(DEFAULT_ORDER))
    ap.add_argument("--max-queries", type=int, default=6, help="查询预算（默认 6，单次查询 40-60 秒）")
    ap.add_argument("--stopover-city", default=None, help="中转停留城市 C（启用 stopover 策略）")
    ap.add_argument("--stopover-nights", type=int, default=1, help="在 C 停留几晚（默认 1）")
    ap.add_argument("--nearby-dep", default=None, help="覆盖出发侧临近城市（逗号分隔，中文名或 IATA）")
    ap.add_argument("--nearby-arr", default=None, help="覆盖到达侧临近城市")
    ap.add_argument("--combo", action="append", default=None,
                    help="显式组合查询（可多次）：城市,去程,返程 或 出发地,到达地,去程,返程，"
                         "如 --combo 南京,2026-10-06,2026-10-11 或 --combo 南京,重庆,2026-10-06,2026-10-11")
    ap.add_argument("--auto-combo", type=int, default=0,
                    help="自动组合深度 1-3：1=城市×日期；2=+双端换城；3=+双端换城×日期"
                         "（默认 0 关闭，建议配合 --max-queries ≥ 10）")
    ap.add_argument("--date-window", type=int, default=2, help="日期网格窗口 ±N 天（去/回偏移笛卡尔积，默认 2，上限 12 组）")
    ap.add_argument("--cooldown-min", type=int, default=20, help="查询间冷却下限秒（默认 20）")
    ap.add_argument("--cooldown-max", type=int, default=35, help="查询间冷却上限秒（默认 35）")
    ap.add_argument("--headless", action="store_true", help="无头模式查询（不弹浏览器窗口）")
    ap.add_argument("--hidden", action="store_true",
                    help="隐藏浏览器窗口：优先 xvfb 虚拟显示（需安装 xvfb），未安装自动回退 headless")
    ap.add_argument("--out", default="flight_saver_data", help="输出目录")
    ap.add_argument("--dry-run", action="store_true", help="只打印查询计划，不实际查询")
    args = ap.parse_args()

    for s in (args.dep_date, args.ret_date):
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
            sys.exit("日期格式应为 YYYY-MM-DD，例如 2026-09-04")
    d1, d2 = args.dep_date, args.ret_date
    if d2 < d1:
        sys.exit("返程日期不能早于去程日期")
    if args.max_queries < 1:
        sys.exit("--max-queries 至少为 1")
    if args.stopover_nights < 0:
        sys.exit("--stopover-nights 不能为负")
    if not 0 <= args.auto_combo <= 3:
        sys.exit("--auto-combo 取值 0-3（0=关闭，1=城市×日期，2=+双端换城，3=+双端换城×日期）")
    if not CTRIP.is_file():
        sys.exit("找不到 ctrip.py：%s" % CTRIP)

    dep, arr = args.dep, args.arr
    plan = build_plan(args, dep, arr, d1, d2)
    print("查询计划（%d 次查询，预算 %d）：" % (len(plan), args.max_queries))
    for i, q in enumerate(plan, 1):
        print("  %2d. [%s] %s" % (i, q.strategy, q.desc))
    if args.dry_run:
        print("\n--dry-run：未执行实际查询。")
        return 0
    if not plan:
        print("没有可执行的查询（预算或策略配置问题）。")
        return 1

    if args.headless:
        print("隐藏模式：headless（无窗口；实测易被携程反爬拦截，谨慎使用）")
    elif args.hidden:
        if shutil.which("xvfb-run"):
            print("隐藏模式：xvfb 虚拟显示（完全不可见，渲染与有头一致）")
        else:
            print("隐藏模式：窗口移出屏幕（有头渲染可过反爬；装 xvfb 后完全不可见：sudo apt install xvfb）")

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    results, queried, failed = {}, set(), []
    fail_streak = 0
    t0 = time.time()
    for i, q in enumerate(plan):
        if i:
            sleep = random.randint(args.cooldown_min, args.cooldown_max)
            print("\n冷却 %d 秒..." % sleep)
            time.sleep(sleep)
        queried.add(q.key)
        r = run_query(q, out, i + 1, args)
        if r:
            results[q.key] = r
            fail_streak = 0
        else:
            failed.append(q.desc)
            fail_streak += 1
            if fail_streak >= 2:
                print("!! 连续 %d 次查询失败，可能触发风控，中止剩余 %d 次查询。"
                      % (fail_streak, len(plan) - i - 1))
                break
    elapsed_sec = int(time.time() - t0)
    elapsed = "%d 秒" % elapsed_sec if elapsed_sec < 60 else "%d 分钟" % (elapsed_sec // 60)

    rows, valid, base_min = analyze(args, dep, arr, d1, d2, plan, results, queried)
    fail_note = "，失败 %d 次" % len(failed) if failed else ""
    stats = "完成 %d/%d 次查询%s，用时 %s" % (
        len(results), len(plan), fail_note, elapsed)
    text = summary_text(rows, valid, base_min, args, dep, arr, d1, d2, stats)
    print("\n" + text)

    rec = None
    if base_min is not None:
        for r in valid:
            if r["savings"] and r["savings"] > 0:
                rec = r
                break
    payload = {
        "query": {"dep": dep, "arr": arr, "dep_date": d1, "ret_date": d2},
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "budget": args.max_queries,
        "queried": len(plan), "completed": len(results), "failed": failed,
        "strategies": rows,
        "recommendation": rec,
    }
    with open(out / "summary.json", "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    with open(out / "summary.txt", "w", encoding="utf-8") as f:
        f.write(text + "\n")
    print("\n已保存：%s（summary.json / summary.txt 及各查询原始 JSON）" % out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
