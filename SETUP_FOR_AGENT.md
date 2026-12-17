# AI 智能体本地适配指南 (`SETUP_FOR_AGENT.md`)

本文档面向帮助用户在 Windows 本地部署与适配 `qq-group-digest` 的 AI 编码智能体。请严格区分**可自动探测/执行的步骤**与**必须向用户确认的决策项**，严禁跳过安全边界或将个人配置提交至 Git。

---

## 一、运行前提与环境要求

1. **操作系统**：Windows 10 / 11（PowerShell 5.1+）。
2. **Python 环境**：Python 3.11+，需能正常调用 `python.exe` 与 `pythonw.exe`（若有多套 Python，可通过环境变量 `QQ_DIGEST_PYTHON` / `QQ_DIGEST_PYTHONW` 指定）。
3. **QQ 数据源（QCE HTTP 服务）**：
   - 本项目通过 **QQChatExporter (QCE) Framework 模式**（基于 NapCat，与桌面版 QQNT GUI 共存）读取本地群聊消息，默认监听 `http://127.0.0.1:40653`。
   - 鉴权令牌文件默认位于 `%USERPROFILE%\.qq-chat-exporter\security.json`（含 `accessToken` 字段）。
   - `qqdata` CLI 为可选增强组件（用于断线自愈与命令行快速检索）；**仅配置好 QCE HTTP 服务即可完整运行 `doctor`、`groups-sync`、`preview` 与 `run`**。
4. **大模型 API Key（至少配置一个）**：
   - 默认主模型链使用环境变量 `DASHSCOPE_API_KEY`（`qwen3.5-plus` + `qwen3-vl-plus`），备选模型使用 `DEEPSEEK_API_KEY` / `KIMI_API_KEY`。
   - 也可在 `config/settings.local.yaml` 中覆写 `ai.text_primary`、`ai.text_fallbacks`、`ai.vlm_primary` 接入任意 OpenAI 兼容接口。

---

## 二、智能体可自动探测与执行的步骤

以下操作只读或生成本地未跟踪文件，可直接顺序执行：

### 1. 检查 Python 与项目依赖

```powershell
# 查看当前探测到的 Python 版本
python -B -X utf8 --version

# 安装运行依赖（可编辑模式或直接安装 pyproject.toml 依赖）
python -B -X utf8 -m pip install -e .
```

> 所有 Python / pytest 调用均应带上 `-B`（或设置 `PYTHONDONTWRITEBYTECODE=1`）与 `PYTHONUTF8=1`，保持仓库内无 `__pycache__`、`.pyc` 残留。

### 2. 检查 QCE 服务连通性与令牌文件

```powershell
# 只读探测 QCE /health（不打印、不复制 accessToken）
Invoke-RestMethod -Uri "http://127.0.0.1:40653/health" -TimeoutSec 5

# 检查令牌文件是否存在且包含非空 accessToken（严禁输出 token 明文）
python -B -X utf8 -c "import json, pathlib; p = pathlib.Path.home() / '.qq-chat-exporter' / 'security.json'; d = json.loads(p.read_text(encoding='utf-8')) if p.is_file() else {}; print('exists=', p.is_file(), 'has_token=', bool(str(d.get('accessToken') or '').strip()))"
```

- **若 QCE 端口 `40653` 不通**：提示用户先启动已注入 QCE / NapCat 插件的桌面 QQ，或按 QCE 文档完成安装与注入后再继续。
- **若返回未登录 / `online: false`**：提示用户打开桌面 QQ 扫码登录；刚登录后的 1–2 分钟内 QQ 本地消息库处于懒加载阶段，属于正常现象。

### 3. 拉取群列表生成 `config/groups.yaml`

在 QCE 就绪后，运行：

```powershell
.\scripts\run_daily.ps1 groups-sync
```

- 若尚无 `config/groups.yaml`，该命令会自动创建它，并将拉取到的全部群聊默认为 `profile: skip`、`enabled: false`（严禁擅自开启采集）。
- 若用户暂未启动 QCE，也可先复制 `config/groups.example.yaml` 为 `config/groups.yaml` 了解字段格式。

### 4. 运行环境自检

```powershell
.\scripts\run_daily.ps1 doctor --json
```

核对返回 JSON：
- `qce_http_health.ok == true`（`qqdata_health` 未安装时可忽略，不影响退出码 0）。
- `qce_security_file.exists == true` 且 `access_token_present == true`。
- `api_keys_present` 至少有一项为 `true`。
- `nt_data.found == true`（若为 `false` 且用户 QQ 聊天记录保存在自定义目录，可向用户确认路径后写入 `config/settings.local.yaml` 的 `ingest.qq_nt_data_root`）。

### 5. 离线预演验证（不推进正式游标）

在用户确认群白名单与 API Key 后：

```powershell
# 先做无 AI 预演（验证抓取、图片解析与 HTML/MD 渲染，输出至 %LOCALAPPDATA%\qq-group-digest\preview\）
.\scripts\run_daily.ps1 preview --hours 24 --no-ai

# 再做完整 AI 预演
.\scripts\run_daily.ps1 preview --hours 24
```

### 6. 安装 Windows 计划任务、协议与桌面快捷方式

按用户确认的每日推送时间（如 `21:00`）执行免 UAC 安装脚本并校验：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\install_task.ps1 -DailyTime "21:00"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\install_task.ps1 -Verify
```

---

## 三、必须向用户确认的决策项

在修改任何个人偏好或开启采集前，必须向用户逐项确认以下内容（不要替用户做隐私或费用决定）：

1. **白名单群聊与群类型（`config/groups.yaml`）**：
   - 将 `groups-sync` 同步出的群聊名单展示给用户，请用户选择要启用的群，并为每个启用的群指定 `profile`：
     - `study_notice`：课程/班级/实验室通知群（保留 `@全体成员` 强提醒、DDL、文件与群精华）。
     - `tech_curated`：技术交流/工具群（去噪、提炼干货与工具经验）。
     - `fun_social`：同学闲聊/整活群（分轨提炼趣闻、表情包与聊天记录分享）。
   - 未经确认的群必须保持 `profile: skip`、`enabled: false`。
2. **大模型服务商与 API Key**：
   - 确认用户使用默认模型链（Qwen / DeepSeek / Kimi）还是自定义 OpenAI 兼容接口（如需修改，写入 gitignored 的 `config/settings.local.yaml`）。
   - 引导用户通过系统环境变量或用户级环境变量配置对应 API Key（例如 `[Environment]::SetEnvironmentVariable("DASHSCOPE_API_KEY", "<key>", "User")`），**严禁把 Key 写入仓库任何文件或日志**。
3. **每日自动生成时间**：
   - 默认 `21:00`，确认用户期望的 `HH:mm`（同步写入 `config/settings.local.yaml` 的 `schedule.daily_time` 与 `install_task.ps1 -DailyTime`）。
4. **可选集成项**：
   - **Obsidian 联动**：询问用户是否需要 Toast 通知中的「Obsidian 查看」按钮；若需要，请在 `config/settings.local.yaml` 配置 `notify.obsidian_vault_name` 与 `notify.obsidian_rel_path`（默认均为空，不显示该按钮）。
   - **非标准 QQ 数据目录**：若 `doctor` 未自动扫到 `nt_data`，询问用户 QQ 文件保存位置并写入 `config/settings.local.yaml` 的 `ingest.qq_nt_data_root`。

---

## 四、验收标准与隐私红线

完成适配后，向用户汇报以下实测结果：
- `.\scripts\run_daily.ps1 doctor --json` 退出码为 `0`。
- `.\scripts\run_daily.ps1 preview --hours 24` 生成成功，告知用户预览 HTML 路径供审阅。
- `.\scripts\install_task.ps1 -Verify` 4 项全部 `[PASS]`。
- 若用户同意立即出第一期正式日报，可运行 `.\scripts\run_daily.ps1 run --hours 24`。

**隐私红线**：
- 绝不在终端输出、日志或文档中打印 `accessToken`、API Key 或真实群聊内容。
- `config/groups.yaml`、`config/settings.local.yaml`、`digests/` 均已加入 `.gitignore`，切勿强制提交到远端仓库。
