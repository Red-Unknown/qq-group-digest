# QQ 群每日图文日报 (`qq-group-digest`)

从启用的白名单群里提取课程通知、文件、技术讨论和趣闻，生成桌面图文日报与 Markdown 摘要。有引用的条目可以展开查看群聊原话。遇到考试、截止时间和临时调课，请以群内最新通知为准。

## 快速开始（或交给 AI 智能体一键适配）

如果你正在使用 AI 编程智能体（如 Claude Code、Codex、Cursor、Antigravity 等），可以直接将本仓库克隆到本地，让智能体阅读 **[SETUP_FOR_AGENT.md](SETUP_FOR_AGENT.md)** 并按指引完成本机适配。

手动配置流程概览：
1. 确保本地运行 Windows 10/11、Python 3.11+，以及已注入 **QQChatExporter (QCE)** 的桌面版 QQNT（默认监听 `http://127.0.0.1:40653`）。
2. 安装依赖：`python -B -X utf8 -m pip install -e .`
3. 配置至少一个大模型环境变量（默认支持 `DASHSCOPE_API_KEY`、`DEEPSEEK_API_KEY`、`KIMI_API_KEY`），如需自定义模型链或 Obsidian 联动，可在 gitignored 的 `config/settings.local.yaml` 中覆写 `config/settings.yaml`。
4. 同步群列表或复制模板：运行 `.\scripts\run_daily.ps1 groups-sync`（或复制 `config/groups.example.yaml` 为 `config/groups.yaml`），手动将需要收集的群改为 `enabled: true` 并选择 `profile`。
5. 自检与试跑：`.\scripts\run_daily.ps1 doctor` → `.\scripts\run_daily.ps1 preview --hours 24`。
6. 注册计划任务与桌面快捷方式：`powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\install_task.ps1`。

## 阅读与切换日期

双击桌面 **今日QQ群日报**，或在项目目录运行 `python -B .\scripts\open_digest.pyw`。浏览器会打开本机阅读器。页脚出现绿色的「已接入本机偏好」时，收藏、评论和阅读记录可跨期使用。

| 想做什么 | 操作 |
|---|---|
| 切换栏目 | 点顶部的**主页、奏折、正事、趣闻**，或按 `[` 向左、`]` 向右循环切换。主页显示待批入口和两栏精选，点标题直达正文。书签图标打开「御览藏书」，群组图标查看「各部报备」。从这两个辅助页按任一方括号会回到主页。 |
| 批阅奏折 | 按 `J` / `K` 选下一条或上一条，`A` 纳入待办，`X` 留中不发。处理后自动选中相邻项，可在提示中撤销。「御批待办录」支持跨期追踪、改期与撤回同步、勾完、删除和导出 `.ics`。 |
| 精读正事和趣闻 | 桌面左侧为目录，右侧显示当前条目和原话。长信息在各自栏内滚动。点目录、前后箭头或按 `J` / `K` 逐条翻阅。窄屏每次显示一条正文。点击图片放大，方向键翻图。 |
| 点赞、点踩和评论 | `Q` 赏（点赞）、`W` 退（点踩），再按一次撤销。`E` 聚焦朱批评论框，`Ctrl + Enter` 提交，限 600 字。`Esc` 退出输入。奏折页也可按 `Q` / `W` 评价选中项，`E` 会打开对应正事并聚焦评论框。正文里按 `S` 收藏或取消收藏。 |
| 搜索本期 | 按 `/` 搜索，空格分隔的词须同时匹配。可按群聊、提醒、文件与链接、图片筛选。另一栏有匹配时可保留搜索词切过去。匹配原话时自动展开。输入框中直接打字不会触发栏目或评价操作。 |
| 切换日期 | 按 `-` 查看上一期，`=` 查看下一期。也可点顶部日历，蓝点表示未读，灰色日期暂无日报。点「未读」直达最早未读期。 |
| 调整偏好 | 按 `T` 切换晨批与夜批。按 `,` 或点齿轮打开「朝政设置」，可改 15 项快捷键、调整屏蔽词、查看批阅记录、开关动效与重演上朝开屏。新标签页首次进入主页时会展示「上朝」开屏仪式，鼠标单击宫门（或按 `Enter`/`Space`）启殿上朝，按 `Esc` 或点右下角按钮可即时跳过；同标签页切期、重载或直达条目不重复打扰，随时可点封面右下角「重演上朝」再次观看。系统的「减少动态效果」优先。 |

以上为默认按键。若自定义键占用了新增操作的默认键，阅读器优先保留自定义键，冲突操作改用空闲键。以页面按键提示和「朝政设置 → 快捷键配置」为准，可一键恢复默认。

首次使用时没有旧版阅读记录。阅读器按日期记录已读，仅当该期页面在前台显示时写入。打开日历、后台预加载、同一天重新生成不会把其他日期标为已读。日历只收录 `digests/YYYY-MM-DD.html`，跳过空文件、无效日期、预演和分群版，`latest.html` 不重复计数。

**直接打开 HTML** 也能阅读、搜索、看图与导出 `.ics`。保留同目录的 `assets/`（含当日群聊图片与 `assets/shared/` 公共插画）。文件模式下待办、快捷键与互动记录保存在当前页面的浏览器本地存储中。需要迁移到本机阅读器时，在「朝政设置 → 批阅记录与数据」导出本页反馈 JSON，再通过本机阅读器导入。重复记录会自动跳过，导出文件含私人评论。

## 反馈如何影响下一期

生成程序读取最近修改的 200 条有效互动记录与本机选材设置。赞为 +2，踩为 −2，收藏为 +1，在「待批奏折」中「留中不发」计温和负向信号（−1）。明确表示「多看」或「少推」的评论按最后一次明确表达加 1 或减 1，普通笔记不计作偏好。相近标题、群聊和分类会影响候选选择及同一优先级内的顺序。强提醒、群文件和群精华另有保留检查，点踩不直接屏蔽消息。

「太长了」「多讲步骤」「请给出处」等建议会在本机转换成预设写作要求，可在「朝政设置 → 选材与屏蔽旨意」核对，同时可开关「跳过本人已参与话题」「屏蔽拼车/倒卖号广告」及维护自定义屏蔽词。评论原文不作为提示词发给模型，也不会发送到 QQ 群。撤销操作后，下一次生成会重新计算偏好。已生成的摘要保持原样。

## 摘要与出处

模型按会话和消息行号引用依据，程序从这些消息取原话、文件和链接。无效行号、跨群引用及缺少依据的时间会被拒绝。程序按原文中的截止语境提取时间，未确认、已作废或相互矛盾的时间一般不显示截止标记。保留项若被模型漏掉，会按原消息补录，并在页面标注。部分群抓取失败时，请按「群况」中的异常提示回 QQ 复核。

- **技术群去噪、个人参与感知与趣闻收敛**：`tech_curated` 群自动过滤 429/503 排查、状态页监控、工单流水以及拼车/批量账号倒卖广告（含引用回复链），仅在学习通知群允许 `@全体成员` 触发高优强提醒；支持识别 `@我` 未回复消息标注「点名待复」并默认跳过本人已深度参与且无新进展的话题。趣闻按「场景对话 / 一图一乐 / 聊天记录分享」分轨限额，合并转发自动过滤「仅含媒体或嵌套卡片」空壳并在文末注明省略数，弱语境反应图自动降噪，展开原话支持 QQ 式头像气泡、`reply_to` 跳转和合并转发查看。
- **跨日改期与撤回核对**：正式全量 `run` 会将强提醒与截止通知登记到库外 `state/notice_ledger.json`（与阅读反馈库分离），并同步更新「御批待办录」中已纳入待办的状态。次日仅在同群内通过显式回复或结构化事件标识关联更新，区分「已改期」「已撤回」「待核对」与「抓取不全（保留旧时间不误报无变化）」，在速览与待办录中同时展示原通知与今日变动两条依据。预演（`preview`）、分群（`--group`）与历史补跑（`backfill`）不改动正式跨日台账。

---

## 架构与存储隔离

项目将代码模板、个人配置与本机运行数据分开保存。日报含群名、摘要、原话和图片，请按私密资料管理。

1. **项目目录 — Git 仅追踪代码、模板与默认配置（`config/groups.yaml`、`config/settings.local.yaml` 与 `digests/` 已由 `.gitignore` 忽略）**：
   - `config/`：`settings.yaml`（通用默认配置）、`settings.local.yaml`（可选本机覆写，gitignored）、`groups.example.yaml`（白名单样例）与 `groups.yaml`（本机白名单）。
   - `templates/`：HTML、Markdown 模板和内嵌的样式、脚本及[日夜插画](templates/art/README.md)。
   - `scripts/`：无窗口日报生成入口（`run_daily.pyw`、`run_daily.ps1`）、协议打开器（`open_digest.pyw`）、计划任务安装器（`install_task.ps1`）。
   - `digests/`：日报产物（`latest.html`、`latest.md`、`YYYY-MM-DD.{html,md}`）、公共复用插画 `digests/assets/shared/` 及经去重压缩的精选图片 `digests/assets/YYYY-MM-DD/`（默认保留 21 天 / 上限 150 MB）。如使用 Obsidian，可通过设置 `config/settings.local.yaml` 的 `notify.obsidian_vault_name` 与 `notify.obsidian_rel_path` 开启通知直达按钮。
2. **本机运行目录**默认为 `%LOCALAPPDATA%\qq-group-digest\`。环境变量 `QQ_DIGEST_DATA_DIR` 优先于配置文件。
   - `raw/`：临时导出的原始 JSONL 与当日增量缓存（7 天自动清理）。
   - `media_staging/`：QCE 导出拉取的暂存图片（7 天 / 500 MB 自动清理）。
   - `state/`：`digest_state.json`（分群增量游标与消息去重环）、`notice_ledger.json`（跨日改期/撤回台账）、`vlm_cache.json`、`run.lock` 单实例锁。
   - `state/feedback.sqlite3`：保存阅读日期、外观选择、条目标题、群信息、评价、收藏、个人评论、待批分拣记录、全局待办（`global_todos`）及快捷键/选材设置（`user_settings`）。迁移或备份前请先关闭本机阅读器。
   - `preview/`：`preview` 命令预演输出（HTML / Markdown / 资产），不污染正式日报。
   - `logs/`：执行日志（`runs.log`、`daily.log`、`open_digest.log`）与结构化 `receipts/*.json`。

---

## 隐私与安全边界

- 阅读器只在 `127.0.0.1` 的临时端口提供日报和互动接口，空闲约 30 分钟退出。过期后重新双击快捷方式即可，浏览器地址栏的临时网址不适合作为书签。阅读页面不依赖外部素材服务，点开群内外链会访问目标网站。
- 正式生成和预演在开启 AI 时会把入选的群消息及部分图片发给已配置的模型服务。指定 `--no-ai` 会关闭文本和图片模型，抓取仍会访问本机 QQ 相关工具。
- **严格群组白名单**：`config/groups.yaml` 默认 `unlisted_policy: skip`，未收录群聊与所有私聊消息永不读取。`groups-sync` 发现的新群默认置为 `profile: skip`、`enabled: false`，需人工确认后才会纳入采集。
- **凭据不入库不落日志**：QCE `accessToken` 仅在内存中读取 `~/.qq-chat-exporter/security.json`；大模型密钥仅读取系统环境变量（`DASHSCOPE_API_KEY`、`DEEPSEEK_API_KEY`、`KIMI_API_KEY`），严禁写入仓库、日志或终端输出。
- **无缓存污染**：所有启动脚本强制 `PYTHONDONTWRITEBYTECODE=1` 与 `pythonw.exe -B`，`pyproject.toml` 禁用 `.pytest_cache`。

---

## CLI 命令速查

使用 PowerShell 5.1 包装脚本（自动探测 Python、配置 UTF-8 与 `PYTHONPATH`，零 `__pycache__`）：

```powershell
# 1. 环境自检（检查 Python、QCE、qqdata(可选)、API Key 存在性、nt_data、资产占用、协议与计划任务）
.\scripts\run_daily.ps1 doctor
.\scripts\run_daily.ps1 doctor --json

# 2. 安全同步群列表（支持 qqdata 或 QCE HTTP，新群默认 skip + disabled）
.\scripts\run_daily.ps1 groups-sync --dry-run
.\scripts\run_daily.ps1 groups-sync

# 3. 预演生成（仅输出到 %LOCALAPPDATA%\qq-group-digest\preview\，不改游标）
.\scripts\run_daily.ps1 preview --hours 24 --no-ai
.\scripts\run_daily.ps1 preview --hours 24

# 4. 正式增量生成（写入 digests/、验证产物、推进游标并发送 WinRT Toast）
.\scripts\run_daily.ps1 run --since-cursor
.\scripts\run_daily.ps1 run --hours 24 --force
.\scripts\run_daily.ps1 run --hours 24 --no-notify

# 5. 按日期补跑历史日报
.\scripts\run_daily.ps1 run --date 2026-12-14 --hours 24 --no-ai --no-notify
.\scripts\run_daily.ps1 backfill --from 2026-12-13 --to 2026-12-14 --no-ai
```

> 也可直接设置 `$env:PYTHONPATH = "src"` 后运行 `python -B -m qq_digest.cli <subcommand>`。

---

## 定时任务、协议与桌面快捷方式

运行一次免 UAC 安装脚本即可完成全部 Windows 集成（幂等可重复执行）：

```powershell
# 安装/更新：HKCU qqdigest:// 协议 + 每日 21:00 计划任务 + 桌面双快捷方式
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\install_task.ps1

# 仅校验安装状态
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\install_task.ps1 -Verify

# 彻底卸载（删除计划任务、HKCU 协议键与桌面快捷方式）
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\install_task.ps1 -Uninstall
```

安装后包含：
- **计划任务 `QQGroupDailyDigest`**：每日 21:00（可用 `-DailyTime` 自定义）本地时间静默运行 `pythonw.exe -B scripts\run_daily.pyw`（`StartWhenAvailable`、允许电池运行、20 分钟超时限制）。
- **自定义 URI 协议 `qqdigest://`**：注册在 `HKCU:\Software\Classes\qqdigest`，支持 `qqdigest://open` 与 `qqdigest://date/YYYY-MM-DD`，由 `open_digest.pyw` 无黑框拉起默认浏览器（目标日期缺失时自动回退至 `digests/latest.html`）。
- **桌面快捷方式**：`今日QQ群日报.lnk` 通过 `open_digest.pyw` 打开本机阅读器，`立即生成QQ群日报.lnk` 通过 `run_daily.pyw` 执行生成。

---

## 故障排查

1. **退出码 `3` / Toast 提示「请扫码」**
   - 桌面 QQ 登录态失效或离线。请打开桌面 QQ 完成扫码登录，随后运行 `.\scripts\run_daily.ps1 doctor` 确认健康检查通过，再双击桌面 `立即生成QQ群日报.lnk`。本次中止不会推进游标。
2. **QCE 刚启动时消息抓不全或连接超时**
   - 桌面 QQ 冷启动后本地消息库存在数分钟懒加载窗口；`run` 已内置 `cold_start_retries` 与 `qqdata` 自动回退。可等待 1–2 分钟后使用 `--force` 补跑。
3. **AI 服务超时或欠费**
   - 主模型失败时自动依次切换备选模型；若全部不可用或指定 `--no-ai`，自动进入「降级直出模式」，保留 `@全体成员`、文件、链接与精选图片。
4. **本地测试**
   - 在项目根目录执行：
     ```powershell
     $env:PYTHONUTF8 = "1"
     $env:PYTEST_DISABLE_PLUGIN_AUTOLOAD = "1"
     python -B -X utf8 -m pytest -q -ra
     ```
   - 交互回归需要 Playwright 和 Chromium。
