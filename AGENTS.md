# 项目协作协议

## 启动入口

每次开始工作默认先读取：

1. 本文件。
2. [README.md](README.md) 与 [HANDOFF.md](HANDOFF.md)。
3. 若为新环境初始化/本地适配任务，优先阅读 [SETUP_FOR_AGENT.md](SETUP_FOR_AGENT.md)。

按需读取 [docs/engineering.md](docs/engineering.md)、[docs/testing.md](docs/testing.md) 与 [docs/architecture.md](docs/architecture.md)。

## 核心规则

- 只处理用户当前明确的工作单元，遵循现有目录、框架、命名和测试习惯。
- 先读相关导出、直接调用方、共享工具和测试，再写代码（若项目存在 `.codegraph/` 索引，优先用结构化代码索引定位符号定义与调用链）。
- 采用解决问题所需的最小改动，不做无关重构或推测性抽象。
- 面向用户的界面和提示使用准确中文，不直接暴露内部字段名、枚举、版本标识或错误码。
- **仓库与运行时数据双区隔离**：个人群白名单 `config/groups.yaml`、本地覆写 `config/settings.local.yaml` 与生成的 `digests/` 由 `.gitignore` 忽略；运行态大体积媒体、AI 缓存、SQLite 数据库与日志必须落在 `%LOCALAPPDATA%\qq-group-digest\`（或 `QQ_DIGEST_DATA_DIR`），严禁将缓存、数据库或本地虚拟环境写入项目目录。
- **零缓存执行约束**：项目内运行 Python 或 pytest 时，必须使用 `-B` / `PYTHONDONTWRITEBYTECODE=1`（`pyproject.toml` 已配置 `-p no:cacheprovider`），禁止在项目内残留 `__pycache__`、`.pytest_cache` 或 `.pyc`。
- **白名单与零密钥边界**：`config/groups.yaml` 保持 `unlisted_policy: skip`；密钥与个人 QQ 数据仅存本机环境或外部数据目录，严禁写入仓库跟踪文件。
- **正式提交与增量水印保护**：仅正式 `run`（非 `preview`、`--no-ai` 或手动测试）可推进 `digest_state.json` 增量水印。

## 变更边界

- **Green**：目标内、可逆、无外部行为变化的内部实现和测试，可直接执行。
- **Yellow**：共享 API/DTO、依赖、兼容策略、文件迁移或相邻模块契约变化，必须先说明影响、回退和验证，再执行。
- **Red**：产品目标、用户可见语义、核心算法目标、数据迁移、安全/隐私/成本或不可逆操作变化，必须先取得用户确认。

## 完成定义

1. 目标范围内的代码或交付物完成。
2. 相关测试、检查、构建或真实运行已验证；任何未运行项都明确说明。
3. 未向 Git 跟踪文件写入任何真实群号、QQ 号、API Key、QCE Token 或本机私人路径。
