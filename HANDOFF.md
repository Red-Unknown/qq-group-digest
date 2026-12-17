# qq-group-digest · 架构与接手说明

本文用于快速恢复项目代码上下文；新机器部署与环境适配请直接查看 [SETUP_FOR_AGENT.md](SETUP_FOR_AGENT.md)。

## 30 秒了解项目

这是一个在 Windows 上运行的 QQ 群日报与本机阅读器。它通过 QCE（及可选 `qqdata`）从启用的群白名单中提取课程通知、文件、技术讨论和趣闻，输出浏览器图文日报及 Markdown 摘要。关键设计原则是少翻群、重要通知能看原话、采集失败不会伪装成「没有新消息」。

- 先读 [README.md](README.md)，再按下表定位代码；不要为了恢复上下文先运行正式抓取或查看用户真实群聊。
- 仓库不追踪 `config/groups.yaml`、`config/settings.local.yaml` 与 `digests/`；所有用户个人设置与状态均与仓库隔离。

## 从哪里读起

| 想知道什么 | 文件和入口 |
| --- | --- |
| 怎么从抓取跑到发布 | `src/qq_digest/cli.py`：`_build_and_render_single_digest`、`_publish_digest`，以及 `run`、`preview`、`backfill`、`doctor`、`groups-sync` |
| 配置分层与路径隔离 | `src/qq_digest/config.py`（`settings.yaml` + `settings.local.yaml` 深度合并）、`src/qq_digest/paths.py` |
| 白名单、原消息、增量 | `config/groups.example.yaml`、`ingest/qce_client.py`、`ingest/qqdata_cli.py`、`ingest/normalize.py`、`state.py` |
| 怎样得出一条摘要 | `pipeline/prefilter.py` → `pipeline/editorial.py` → `pipeline/threader.py` → `ai/synthesizer.py`；输出结构见 `models.py` 的 `UsefulEntry`、`DailyDigest` |
| 本机阅读、生成 HTML / Markdown | `src/qq_digest/reader.py`、`src/qq_digest/render/`、`templates/`、`scripts/open_digest.pyw`；公共插画抽至 `digests/assets/shared/` |
| 收藏、待办、设置与排序偏好 | `src/qq_digest/feedback.py` 的 `FeedbackStore`（含 `inbox_triage`、`global_todos`、`user_settings`）、`ReadingPreferences`；个人反馈数据库在项目外 |
| Windows 通知 | `src/qq_digest/notify/win_toast.py`（Obsidian 按钮按 `notify.obsidian_vault_name` 可选开启） |
| 现有护栏怎么测 | `tests/test_digest_quality.py`、`tests/test_editorial.py`、`tests/test_amendments.py`、`tests/test_cli_e2e.py`、`tests/test_reader.py`、`tests/test_render_notify.py` |

## 脚本说明与 CLI Help

| 脚本 | 用途 | 查看帮助（CLI Help） |
| --- | --- | --- |
| `scripts/run_daily.ps1` | PowerShell 5.1 包装脚本：自动探测 Python、配置 UTF-8、`PYTHONPATH` 与零缓存，默认转发 `run --since-cursor` | `Get-Help .\scripts\run_daily.ps1 -Detailed` 或 `.\scripts\run_daily.ps1 --help` |
| `scripts/run_daily.pyw` | 无窗口 `pythonw.exe` 定时任务/快捷方式入口：默认 `run --since-cursor`，结果写入 `logs/daily.log`，异常弹错误 Toast | `python -B .\scripts\run_daily.pyw --help` |
| `scripts/open_digest.pyw` | 无窗口阅读器与 `qqdigest://` 协议启动器：支持 `qqdigest://open`、`qqdigest://date/YYYY-MM-DD` 或 `YYYY-MM-DD`，缺失时回退 `latest.html` | `python -B .\scripts\open_digest.pyw --help` |
| `scripts/install_task.ps1` | 免 UAC Windows 集成安装器：注册 `HKCU qqdigest://` 协议、每日计划任务与桌面双快捷方式，支持 `-Verify` / `-Uninstall` | `Get-Help .\scripts\install_task.ps1 -Detailed` 或 `.\scripts\install_task.ps1 -Help` |
| `src/qq_digest/cli.py` | 主 CLI（`run` / `preview` / `backfill` / `doctor` / `groups-sync` / `index-history`） | `$env:PYTHONPATH="src"; python -B -m qq_digest.cli --help` |
