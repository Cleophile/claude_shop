---
name: ctrip-flights
description: 复用本机 Chrome 真实 profile 查询携程（flights.ctrip.com）机票价格与航班信息，支持往返/单程、国内/国际航线，城市用中文名或 IATA 三字码，输出 JSON。当需要查询某航线某日期的机票价格、航班时刻或比价时使用。
---

# ctrip-flights（项目级 skill）

## 适用场景

需要查某条航线在特定日期的实时机票价格，例如：上海 ⇄ 第比利斯 2026-10-04 去 / 10-11 回。输出 JSON（含每张卡片的航司、航班号、时刻、价格），由调用方归纳总结。

## 前置条件

```bash
pip3 install playwright
python3 -m playwright install chromium   # 已装过则跳过
```

- Linux 桌面环境，**本机装有 Chrome 且至少打开使用过一次**（profile 是过反爬的关键，见「核心原理」）。Windows/macOS 未验证。
- python3 ≥ 3.8。
- **查价不需要登录携程**；如需预订或看退改规则，请在弹出的浏览器窗口手动登录（脚本复用真实 profile，登录态会保留在副本里，重新复制 profile 即回到最新登录态）。

## 快速开始

```bash
# 往返：上海 → 第比利斯，2026-10-04 去 / 2026-10-11 回
python3 .claude/skills/ctrip-flights/scripts/ctrip.py \
  --dep 上海 --arr 第比利斯 --dep-date 2026-10-04 --ret-date 2026-10-11

# 单程：北京 → 东京，2026-09-15
python3 .claude/skills/ctrip-flights/scripts/ctrip.py \
  --dep 北京 --arr 东京 --dep-date 2026-09-15 --oneway

# 自定义输出目录（默认 ctrip_data）
python3 ... --out travel
```

- 城市参数：中文名（见脚本内 `CITY_MAP`，含国内主要城市与常用国际城市）或 IATA 三字码（如 `tbs`、`ist`）均可，大小写不限。不在表内的城市直接传 IATA 码。
- 单次运行约 40–60 秒（暖机 6s + 结果页渲染 15s + 6 轮滚动加载）。
- 期间会弹出一个 Chrome 窗口（复用 profile 的持久化上下文必须是有头模式），属正常现象，运行结束自动关闭。**运行期间不要手动操作该窗口**，否则可能干扰提取。
- **不想看到窗口**：加 `--offscreen`（窗口移到屏幕外 -2400,-2400，渲染方式不变、实测可过反爬）；或 `xvfb-run -a python3 ... ctrip.py ...` 完全无窗口（需 `sudo apt install xvfb`）。`--headless` 实测被 whaleguard 拦截（0 卡片），勿用。

## 核心原理（全部实测踩坑记录，接手者务必阅读）

1. **反爬 whaleguard**：`flights.ctrip.com` 有 whaleguard 风控。Playwright 默认 context（无论有头无头）访问任何机票深链都会被拦：页面重定向到 `https://flights.ctrip.com/online/channel`，body 只有 "whaleguard block"。**解法：复用本机真实 Chrome profile 副本**（`launch_persistent_context` + `channel="chrome"`），真实 cookie + 浏览器指纹可通过检查。新 profile/隐身窗口必被拦。
2. **profile 必须用副本**：运行中的 Chrome 锁着 profile（SingletonLock），且直接用它有损坏风险。脚本首次运行自动 `rsync` 副本到 `/tmp/chrome_profile_ctrip`（排除 Cache 等），并**删除副本里的 `Singleton*` 锁文件**——不删的话 Chrome 启动即报 ProcessSingleton 错误退出。
3. **深链直达无效，URL 参数才是正道**：`/international/search/...` 等深链一律被重定向到频道页；正确姿势是**先访问频道页暖机（建立会话），再访问结果页 URL**，日期直接写在 URL 参数里：
   - 往返：`https://flights.ctrip.com/online/list/round-sha-tbs?depdate=2026-10-04_2026-10-11&cabin=y_s&adult=1&child=0&infant=0`
   - 单程：`https://flights.ctrip.com/online/list/oneway-sha-tbs?depdate=2026-10-04&cabin=y_s&adult=1&child=0&infant=0`
   - 注意 `depdate` 往返格式是**下划线连接去返程日期**。
4. **不要走频道页表单**（踩过的坑，作为后备知识）：
   - 日期输入框是 readonly + React 受控组件：`fill()` 超时、JS 原生 setter 注入后 React 会立刻用旧值覆盖——只有日历点选才生效，而日历翻月点选稳定性差（实测第一次就点空）。**URL 传参彻底绕开此问题，不要回到表单方案。**
   - 表单城市框选择器必须限定 `#searchForm input[name="owDCity"]`——页面上其他 tab 的隐藏表单有同名 input，不限定会 strict mode violation。城市框输入中文 + 回车可自动带出 `第比利斯(TBS)` 格式。
   - 表单提交后结果页 URL 即上述格式，故可直接拼接 URL 查询。
5. **卡片提取**：结果页卡片选择器 `div.flight-box`（备选 `[class*="flight-box"]`、`[class*="FlightItem"]`）。每张卡 `innerText` 一行内包含：航司、航班号、机型、起降时刻与机场、中转信息、`¥XXXX起 往返含税价`、余票提示。懒加载：滚动 6 轮（每轮 2500px + 2.5s）基本加载全部卡片。卡片只展示去程时刻 + 往返打包价，回程时刻需在页面里选完去程后才展示（本 skill 不深入到那一步）。

## 安全红线

- **个人旅行查询用途，低频使用**（同一航线建议一天 ≤ 2–3 次）。不要高频轮询价格、不要批量采集多日期多航线——携程有价格监控风控，频率过高会被拉黑/弹验证码。
- 检测到验证码/风控页 → 停止。**不要绕过验证码、不要自动打码**；如必须，账号本人在真实浏览器手动完成。
- 不要并行开多个实例跑同一个 profile 副本。
- 价格仅供个人参考，预订请以官网最终支付价为准。

## 输出格式

`--out` 目录（默认 `./ctrip_data/`）下的 JSON，文件名 `ctrip_flights_<日期>.json`：

```json
{
  "url": "...list URL...",
  "query": {"dep": "sha", "arr": "tbs", "dep_date": "2026-10-04", "ret_date": "2026-10-11"},
  "cards": [
    {
      "raw": "东方航空 MU285 ... ¥8062起 往返含税价 ...",
      "airline": "东方航空",
      "flights": ["MU285"],
      "times": ["12:50", "19:00"],
      "price": 8062,
      "tickets_left": null
    }
  ]
}
```

`price` 为「起」价（往返含税打包价）；`tickets_left` 只在有「剩X张」提示时非空；解析失败以 `raw` 为准。

## 故障排查

| 现象 | 原因与处理 |
|---|---|
| body 只有 "whaleguard block" | profile 副本失效/不存在 → 删除 `/tmp/chrome_profile_ctrip` 后重跑（自动重新复制）；确认本机 Chrome 真实使用过 |
| 卡片数为 0 | 反爬拦截或页面结构变化 → 隔几分钟重试；确认结果页 URL 拼写（`depdate` 下划线格式） |
| ProcessSingleton 报错 | 副本里有 `Singleton*` 锁文件 → `rm -f /tmp/chrome_profile_ctrip/Singleton*`（脚本已自动处理，手动复制 profile 时注意） |
| 查询结果为空航线 | 城市码不对 → 用中文名或核对 IATA 码 |
| 登录后才想看的页面（预订/退改） | 在弹窗里手动登录携程；登录态在 profile 副本中保留 |
