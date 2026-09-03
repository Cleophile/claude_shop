---
name: xhs-research
description: 复用本机浏览器（Firefox/Chrome）中已登录的小红书会话，抓取小红书搜索结果、笔记正文与评论，含登录有效性检测与反爬保护。当需要研究小红书上的真实用户反馈/笔记内容时使用。
---

# xhs-research（项目级 skill）

## 适用场景

需要在项目内研究小红书（xiaohongshu.com）上的真实内容，例如：某次考试出分后的考生反馈、某产品的用户评价、某目的地的旅行笔记。输出 JSONL，由调用方（人/Claude）归纳总结。

## 前置条件

```bash
pip3 install playwright
python3 -m playwright install chromium
```

Linux 桌面环境（cookie 来源为 Firefox/Chrome）；Windows 未验证。python3 ≥ 3.8。

## 登录要求（重要）

必须在 Firefox 或 Chrome/Chromium 中**手动登录** www.xiaohongshu.com。本 skill 不自动登录，也禁止自动登录（自动输入账号密码会触发风控，可能封号——OpenClaw 官方对同类场景的明确建议）。

## 登录有效性判定（check-login）

不只看 cookie 是否存在，而是加载首页后检查**三个信号**：

1. `localStorage.RWP_LOGIN_TOKEN` 存在（站方 JS 在登录成功后写入，登出即清除）——**主判据**；
2. 用户 ID：`localStorage` 中 `xhs-pc-search-history-<uid>` 键（登录后由站方写入）；
3. 页面头部有用户头像/主页链接元素。

三者全缺 → 判定**登录失效**，退出码 1，提示用户在浏览器里重新登录。

> 注意：`window.__INITIAL_STATE__` 不稳定（有时为 null），**不能**作为登录判据。

## 快速开始

```bash
# 1) 先确认登录状态（必须先过这步）
python3 .claude/skills/xhs-research/scripts/xhs.py check-login

# 2) 搜索并抓取
python3 .claude/skills/xhs-research/scripts/xhs.py search \
  --keyword "A-Level 出分" --max-notes 20 --out xhs_data

# 3) 单篇笔记（需要带 xsec_token 的链接，可从搜索结果卡片拿到）
python3 .claude/skills/xhs-research/scripts/xhs.py note \
  --url "https://www.xiaohongshu.com/search_result/6a7b1b8a000000002403ee24?xsec_token=..."

# 4) 验证码人工处理（默认已开启，1 分钟）：遇到验证码页时弹出浏览器窗口，
#    等账号本人手动完成；脚本只轮询等待不碰验证码；自动切换有头模式；
#    1 分钟内未完成则按红线停止、隔天再试。关闭：--captcha-pause 0；调时长：--captcha-pause 5
```

> 实例互斥锁：每次运行自动获取 `/tmp/xhs_research.lock`（flock，进程退出自动释放）。另一个实例运行时直接退出（退出码 3）——双实例并行跑同一账号是实测触发风控的直接原因，切勿用 `--profile-dir` 等参数绕锁。

选项：`--browser auto|firefox|chrome|chromium|brave`、`--headed`（有头模式，需桌面会话）、`--profile-dir DIR`（持久化浏览器 profile）、`--curl-cmd-file FILE`（手动 cookie 兜底）。

## 数量控制（m 与 n）与节奏参数

- **n = 最终读取全文的笔记数**：`--max-notes`（默认 20）。**无硬上限**，任意正整数。
- **m = 搜索页累计渲染的卡片数**（含被关键词过滤掉的无关推荐）：受 `--scroll-passes`（默认 5 轮）约束；滚动会在「关键词匹配候选 ≥ `--max-candidates`（默认 = `--max-notes`）」时提前停止。
- 想先浏览更多标题再决定读哪些：调大 `--max-candidates`（如 50），`--max-notes` 不变。`search` 输出会明确打印：`搜索页累计渲染卡片 m=X 篇, 关键词匹配候选 Y 篇, 将读取 n=Z 篇`。

| 参数 | 默认 | 语义 |
|---|---|---|
| `--remind-at` (a) | 0（不启用） | 读到 a 篇时触发提醒 |
| `--remind-every` (b) | 0 | b>0：在 a、a+b、a+2b… 每次**手动确认**（y 继续 / n 停并保存 checkpoint）；b≤0：到 a **硬停** |
| `--yes` | 关 | 自动确认所有提醒（后台运行用，风险自负） |
| `--batch-size` | 25 | 批次大小：每批结束后冷却 + 落盘 checkpoint |
| `--cool-down-min` / `--cool-down-max` | 30 / 45 秒 | 批间冷却随机区间（最后一批不冷却） |
| `--resume` / `--checkpoint` | 关 / 自动 | 断点续抓：跳过已处理 note_id，计数继续 |

- 耗时构成：搜索阶段 ≈ 初始等待 5 秒 + 滚动节拍 1.5–2.5 秒/轮（两者是防反爬节奏，保留）+ 卡片批量读取（已优化为单次 DOM 读取，可忽略）；读取阶段每篇 1.5–4 秒 + 批间冷却。

## 大批量后台运行（100 篇以上）

示例（读 200 篇，每 100 篇手动确认一次）：

```bash
python3 .claude/skills/xhs-research/scripts/xhs.py search \
  --keyword "A-Level 出分" --max-notes 200 \
  --remind-at 100 --remind-every 100 --out xhs_data

# 纯后台 + 自动确认（风险自负）：
nohup python3 .claude/skills/xhs-research/scripts/xhs.py search \
  --keyword "A-Level 出分" --max-notes 200 --yes --out xhs_data \
  > xhs_data/run.log 2>&1 &

# 硬阈值示例：到 500 篇直接停（b 默认 0 即硬停）
python3 ... search --keyword "..." --max-notes 1000 --remind-at 500
```

- 每批（默认 25 篇）结束后自动：落盘 JSONL + 保存 checkpoint + 冷却 30–45 秒 + **重测登录有效性**（失效即停）。
- **Ctrl+C 安全退出**：自动保存 checkpoint；之后 `--resume` 续抓（跳过已抓 note_id，计数续算）。
- 无 TTY 的确认提示（nohup 且未加 `--yes`）读到 EOF 视为"否"，安全停止并保存 checkpoint——所以纯后台要么用 `--yes`，要么用 b≤0 硬阈值，要么放 tmux/screen 里随时确认。

## 链接提取原理（核心机制：搜索 → 笔记详情）

搜索页里每篇笔记是一个 `section.note-item`，卡片内挂了多个 `<a>`：

```html
<section class="note-item" data-note-id="<noteId>">
  <a href="/explore/<noteId>" style="display: none;"></a>
  <!-- ⚠️ 陷阱1：隐藏短链，无 token，点击无效 -->
  <a class="cover" target="_self"
     href="/search_result/<noteId>?xsec_token=AB...&xsec_source=">…</a>
  <!-- ✅ 封面链接，带 token -->
  <a class="title" target="_self"
     href="/search_result/<noteId>?xsec_token=AB...&xsec_source=">…</a>
  <!-- ✅ 标题链接，带 token -->
</section>
```

**链接 = 卡片 `a.cover`（或 `a.title`）的 `href`**，格式 `/search_result/<noteId>?xsec_token=…`。读取步骤：

1. `goto` 该 href（带登录 cookie）→ 站内 302 到 `/explore/<noteId>?xsec_token=…`；
2. 等页面 JS 渲染约 3.5 秒；
3. 从详情页 DOM 提取：

| 字段 | 选择器 |
|---|---|
| 标题 | `#detail-title`、`.title` |
| 作者 | `.author-wrapper .name`、`.author .name` |
| 日期 | `.date` |
| 正文 | `#detail-desc`、`.note-content`、`.desc` |
| 评论 | `.comment-item .note-text`、`.comment-item .content` |

**三个坑（全部实测踩过，接手者务必注意）**：

1. **不要用 `a[href*='/explore/']` 定位链接**——会匹配到卡片里 `display:none` 的隐藏短链：点击无效、不发生跳转（第一次开发就卡在这里）。
2. **不要直接访问 `/explore/<noteId>` 短链**——详情页强制校验 `xsec_token`，缺 token 一律返回「当前笔记暂时无法浏览」。
3. **`xsec_token` 无法由脚本自造**——它是搜索页的站内 JS 调签名 API（请求头带 `X-s`/`X-t`）后渲染进 DOM 的。所以永远从搜索页 DOM 里拿现成 href，脚本不直连 API。

评论区实测：页面加载时即已渲染；滚动超过约 1 万像素会被虚拟化卸载——所以先立即提取，只浅滚两轮触发懒加载。

## 浏览器支持矩阵

| 浏览器 | cookie 来源 | 说明 |
|---|---|---|
| Firefox | `cookies.sqlite`（明文） | 自动扫描 `~/.mozilla/firefox` 与 snap 目录（`~/snap/firefox/common/.mozilla/firefox`），取**最近更新且含小红书 cookie** 的 profile |
| Chrome / Chromium / Brave | `Default/Network/Cookies`（v10 AES 加密） | 用 keyring 密码（`secret-tool lookup application chrome`）+ `openssl` 解密；macOS 走 Keychain（未验证）。**v11 应用绑定加密不支持** |
| 手动兜底（任何浏览器） | Copy as cURL | F12 → Network → 右键任一 xiaohongshu.com 请求 → Copy → Copy as cURL → 存文件 → 传 `--curl-cmd-file` |

解密失败/不支持时，脚本会明确报错并提示手动兜底方式，不会静默失败。

## 反爬机制分析（本机实测观察到）

1. **登录墙**：无有效会话时，搜索页只有站点框架，不渲染任何笔记。
2. **xsec_token 门槛**：笔记详情页必须带 token；token 只出现在搜索结果卡片 `a.cover` 的 href（`/search_result/{noteId}?xsec_token=...`，访问后 302 到 `/explore/{noteId}?xsec_token=...`）。**直接访问 `/explore/{noteId}` 短链会返回"当前笔记暂时无法浏览"**——所以永远从搜索页拿 href，不要手拼短链。
3. **API 签名**：`edith.xiaohongshu.com` 的 JSON 接口带 `X-s`/`X-t` 签名头（站内 JS 依据 cookie+参数+时间戳计算）。脚本直连 API 必被 461 拒绝。**本 skill 只驱动真实页面 DOM，不调任何 API**——签名由页面自己的 JS 完成。
4. **风控面**：`navigator.webdriver` 检测、UA 一致性、"全新浏览器 profile"特征、行为节奏分析、IP 频控、`acw_tc`/`websectiga` 反爬 cookie、滑块/点选验证码、账号级风控。

## 安全红线（三层模型）

**第一层 tripwire（永远硬停，不可配置）**：检测到验证码/风控页 → 默认弹出浏览器窗口由**账号本人**手动完成验证（脚本只轮询等待页面恢复，不碰验证码输入），**1 分钟**内未完成则立即停止并保存 checkpoint、隔天再试（`--captcha-pause 0` 关闭人工流程=检测即停；数值可调，如 `--captcha-pause 5`）；通过后冷却 60 秒重试当前笔记。连续 3 篇「无法浏览」→ 停止；批间冷却后重测登录失效 → 停止。请勿绕过验证码、勿自动打码。**实例互斥锁**：启动时获取 `/tmp/xhs_research.lock`，另一个实例运行时直接退出（退出码 3）——并行多实例是 2026-08-24 风控的直接原因。

**第二层 节奏（默认开启，参数可调）**：笔记之间串行 + 随机 1.5–4 秒；每 `--batch-size`（默认 25）篇后冷却 30–45 秒并落盘 checkpoint。这是防触发风控的主要手段，**不建议调小**（测试例外）。

**第三层 提醒阈值（默认关闭，用户自选）**：`--remind-at a` / `--remind-every b`。b>0：读到 a、a+b、a+2b… 时手动确认（无 TTY 且未加 `--yes` 时视为"否"，安全停止）；b≤0：到 a 硬停。

其他约束：**不要**并行开多个实例跑同一账号；只抓取账号本人在浏览器中可见的公开内容，仅用于研究用途；大批量任务建议分天进行。

## 若仍被风控（升级阶梯，参考 OpenClaw 社区实践）

| 层级 | 手段 | 效果 |
|---|---|---|
| 1 | 加大随机间隔 | 中 |
| 2 | `--profile-dir` 持久化 profile（减少"全新浏览器"特征，跨次运行保留指纹与 localStorage） | 中高 |
| 3 | `--headed` 有头模式（真实渲染，检测面更小） | 中高 |
| 4 | 换用账号本人真实浏览器会话（本 skill 默认即此） | 中 |
| 5 | 代理/IP 轮换（住宅代理优先） | 高（有成本） |
| 6 | 验证码页 → 默认弹出窗口由账号本人手动完成（1 分钟，`--captcha-pause N` 调时长 / 0 关闭；不自动打码） | 中高 |

参考：<https://thunderbit.com/zh-Hans/blog/openclaw-browser-automation-setup>、<https://github.com/openclaw/openclaw/blob/main/docs/tools/browser-login.md>

## 输出格式

`--out` 目录（默认 `./xhs_data/`）下的 JSONL，每行一篇笔记：

```json
{"note_id": "...", "keyword": "...", "url": "...(带token)", "title": "...",
 "author": "...", "date": "...", "desc": "正文", "comments": ["...", "..."],
 "fetched_at": "2026-08-17 12:00:00"}
```

评论最多 30 条（含楼中楼，按出现顺序去重）。抓取结束后由调用方归纳成总结。

## 故障排查

| 现象 | 原因与处理 |
|---|---|
| 搜索页一个笔记都没有 | 登录失效 → 先跑 `check-login` |
| "当前笔记暂时无法浏览" | token 缺失/过期 → 重新从搜索页卡片拿 href；不要手拼 `/explore/` 短链 |
| `check-login` 报失效 | 在浏览器里重新登录 xiaohongshu.com，等页面完全加载后再运行 |
| 连续 3 篇无法浏览自动中止 | session 疑似被风控 → 停止，隔天再试 |
| Chrome cookie 解密失败 | keyring 不可用或 v11 加密 → 用 `--curl-cmd-file` 手动模式 |
| 验证码页面 | 默认弹出窗口等人工完成（1 分钟），未完成则停止、隔天再试；`--captcha-pause 0` 关闭人工流程 |
| 启动即退出「另一个 xhs-research 实例正在运行」（退出码 3） | 有并行实例在跑同一账号 → 等它结束；确认没有其他会话/定时任务在跑 XHS |
| 运行中途停止/中断 | checkpoint 已自动保存 → 用 `--resume` 续抓（跳过已抓的 note_id） |
