# 工程与环境规范

本文件只在涉及环境、依赖、脚本、中文文本、日志或发布时读取。项目应在此补充真实环境名称和命令，未配置前不得猜测。

## 项目环境

- 开发环境：Windows PowerShell 5.1；Python >= 3.11（`pyproject.toml` 声明）；需加 `-B` / `PYTHONDONTWRITEBYTECODE=1` 与 `PYTHONUTF8=1`
- 测试环境：`python -B -X utf8 -m pytest -q -ra`（`pyproject.toml` 已配 `testpaths = ["tests"]`、`pythonpath = ["src"]`、`addopts = "-p no:cacheprovider"`）
- 构建命令：标准 Python 包（`pyproject.toml` 定义 `qq-digest = "qq_digest.cli:main"`），支持 `pip install -e .` 或直接通过 `PYTHONPATH=src` 运行
- 本地运行命令：`python -B -X utf8 -m qq_digest.cli doctor --json`；`python -B -X utf8 -m qq_digest.cli preview --date <YYYY-MM-DD> --no-ai`；阅读器 `pythonw -B scripts/open_digest.pyw`
- 发布入口：Windows 计划任务通过 `scripts/run_daily.ps1` 调度正式运行，安装/校验入口为 `scripts/install_task.ps1`

使用项目指定的运行时与零缓存执行方式，保持代码仓与数据区（`%LOCALAPPDATA%\qq-group-digest\` 或 `QQ_DIGEST_DATA_DIR`）物理隔离，不把本地密钥、调试开关、SQLite 数据库或缓存带入项目目录。

## 版本控制与代码索引基线

- 本项目为独立 Git 仓库（默认分支 `main`）；`.gitignore` 排除 `config/groups.yaml`、`config/settings.local.yaml`、`digests/`、`.codegraph/`、密钥与 Python 缓存。
- 本地密钥、个人白名单群号、SQLite 反馈库（`feedback.sqlite3`）、状态账本（`digest_state.json`、`notice_ledger.json`）及每日早朝输出均落入 `%LOCALAPPDATA%\qq-group-digest\`，不写入仓库。
- 严禁在项目目录内生成 `__pycache__`、`.pytest_cache`、`.pyc` 或 `.venv`。

## 文本编码

- 项目源码、Markdown、JSON、夹具和文本报告统一保存为 UTF-8（无 BOM）。
- 读写文本显式指定 UTF-8，不依赖系统 ANSI/OEM 代码页、PowerShell profile 或工具默认值。
- Python 读写文本使用 encoding="utf-8"。
- PowerShell 5.1 读取无 BOM UTF-8 文件时使用 Get-Content -Encoding UTF8；修改现有文本优先使用能保留编码的补丁方式。
- 不用 PowerShell 5.1 的重定向、Tee-Object 或默认 Out-File 生成程序要读取的文本、JSON 或日志。必须由 PowerShell 落盘时，明确写入 UTF-8 无 BOM 并验证。

## Windows 中文标准流

运行 Python、测试或会输出中文的子进程前：

- 设置 PYTHONUTF8=1。
- 需要稳定标准流时同时设置 PYTHONIOENCODING=utf-8。
- 确认 Console 输入、输出编码和 PowerShell OutputEncoding 均为 UTF-8。
- chcp 65001 只改变控制台代码页，不能代替进程和文件编码设置。

后台进程、日志捕获和启动脚本也必须固定子进程环境及日志文件编码，不能因当前终端显示正常就假定其他机器或生产环境一致。

## 乱码排查

按以下层次定位，不做未经确认的批量转码：

1. 检查文件 BOM、原始字节和严格 UTF-8 解码结果。
2. 检查子进程 stdout/stderr 的实际编码。
3. 检查管道和重定向是否改变编码。
4. 最后检查终端显示层。

记录控制台代码页、Console 输入/输出编码、PowerShell OutputEncoding、实际 Python 路径、sys.stdout.encoding 和 UTF-8 mode。若文件能按 UTF-8 解码但内容已乱码，说明错误文字已被保存，应从可靠原文逐处恢复。

## 用户界面

- 用户可见文案使用准确、自然的中文。
- 内部字段、枚举、版本和错误码先映射为用户能理解的语义。
- 调试信息进入日志或诊断界面，不直接泄露到常规用户界面。
