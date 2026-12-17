# COMSOL MCP Server

[中文说明](#中文说明) | [English](#english)

[![Version](https://img.shields.io/badge/version-v0.2.0-blue.svg)](https://github.com/Everwalker/comsol-mcp/releases/tag/v0.2.0)
[![Python](https://img.shields.io/badge/python-3.10%2B%20%7C%203.12%20offline-green.svg)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-lightgrey.svg)](LICENSE)

`comsol-mcp` 是连接 AI 客户端（**Codex**、**Claude Desktop**、**Cursor** 等）与 **COMSOL Multiphysics** 的受管 MCP（Model Context Protocol）服务端。它将 COMSOL 建模与计算能力封装为标准化、可追踪、可恢复的工程工作流，同时支持连接已有 COMSOL Server 并交由 COMSOL Desktop 查看同一模型。

---

## 中文说明

### 核心能力

- **全流程仿真控制（275 个目录动作 / 默认 116 个直连工具）**：覆盖项目授权（`project.*`）、会话生命周期（`session.*`）、模型读写与 `.mph` 工件登记（`model.*`、`artifact.*`）、几何/参数/材料/物理场/网格/求解器操作、结果提取与绘图导出，以及受控 Java 编译与执行（`code.*`）。
- **内置前后端校验与安全边界**：提供 `validate.expressions`（实时 COMSOL 参数求值与单位/语法失败精确分类）与 `validate.boundary_conditions`（实时物理场边界特征检查），并在连接中断/超时时支持原请求身份核对与 `job.reconcile` / `session.recover` 恢复，避免 blind replay。
- **可控资源与桌面交接**：支持显式“另存为 → 安全关闭 → 同版受管重开”的 COMSOL Desktop 交接流程，以及基于私有控制目录（`COMSOL_SERVER_MCP_HOME`）和授权工作区（`COMSOL_PROJECT_ROOT`）的隔离运行。

> **重要边界声明**：`comsol-mcp` 不自带 COMSOL 软件、商业 JAR 或许可证；物理规律及专项科学结论（`physical_validation_status`）需由工程师结合物理判据自行审核，软件数值返回本身不构成物理解正确性认证。

---

### 环境要求

| 组件 | 要求 | 说明 |
| --- | --- | --- |
| **COMSOL Multiphysics** | **6.3** 或 **6.4**（本机已安装且具可用许可） | 已实机验证：macOS Apple Silicon `6.4.0.293`；Windows x64 `6.3.0.290` / `6.4.0.293` |
| **完整 JDK** | **JDK 11**（需同时包含 `bin/java` 与 `bin/javac`） | 仅 JRE 无法编译 Java Worker；推荐使用 Amazon Corretto 11 或同级 JDK 11 |
| **Python** | **CPython 3.12**（离线包方式）或 **3.10+**（源码方式） | Windows 与 macOS ARM64 离线包已锁定 CPython 3.12 依赖哈希 |
| **操作系统** | macOS ARM64 / Windows x64 | Intel Mac、macOS 6.3 与 Windows SCM 服务模式不在当前认证范围 |

---

### 快速部署（3 种安装方式）

#### 方式 A：使用 GitHub Release 离线包（推荐，零外网依赖）

适合生产环境、离线工作站或希望一键锁定完全一致依赖版本的用户。

1. 前往 [GitHub Releases (`v0.2.0`)](https://github.com/Everwalker/comsol-mcp/releases/tag/v0.2.0) 下载对应平台包与校验文件：
   - **macOS Apple Silicon**：`comsol-mcp-v0.2.0-macos-arm64-offline.zip`
   - **Windows x64**：`comsol-mcp-v0.2.0-win-amd64-offline.zip`
   - 校验清单：`SHA256SUMS.txt`

2. 校验压缩包 SHA-256（与下表一致后再解压）：

   | 工件 | SHA-256 |
   | --- | --- |
   | `comsol-mcp-v0.2.0-macos-arm64-offline.zip` | `1fa021fb02afbae7e376a51ea1fc97d87dc154d6412c6c4f15dec1bee0c285d2` |
   | `comsol-mcp-v0.2.0-win-amd64-offline.zip` | `7eb5e2bbdb343448c5b6f85bd36996f471b3c2b4bba9b4cc52a0fe3cab633b20` |
   | `comsol_mcp-0.2.0-py3-none-any.whl` | `37e97a891421e3728d030a174d31c07bbeeb117b380ab817fb7d641426cfe02d` |

3. **macOS Apple Silicon 安装命令**：

```sh
INSTALL_ROOT="$HOME/.local/share/comsol-mcp/v0.2.0"
mkdir -p "$INSTALL_ROOT/bundle" "$INSTALL_ROOT/projects"
mkdir -m 700 -p "$INSTALL_ROOT/runtime"

shasum -a 256 -c SHA256SUMS.txt --ignore-missing
unzip -q comsol-mcp-v0.2.0-macos-arm64-offline.zip -d "$INSTALL_ROOT/bundle"

python3.12 -m venv "$INSTALL_ROOT/.venv"
"$INSTALL_ROOT/.venv/bin/python" -I -B -m pip install \
  --no-index --only-binary=:all: --disable-pip-version-check --no-input \
  --find-links "$INSTALL_ROOT/bundle/wheelhouse" \
  --require-hashes --requirement "$INSTALL_ROOT/bundle/locks/requirements.lock"

"$INSTALL_ROOT/.venv/bin/python" -m pip check
test -x "$INSTALL_ROOT/.venv/bin/comsol-mcp"
```

4. **Windows x64 (PowerShell) 安装命令**（建议放在较短目录，如 `C:\comsol-mcp\v0.2.0`，避免 COMSOL 恢复文件触及 260 字符路径上限）：

```powershell
$InstallRoot = "C:\comsol-mcp\v0.2.0"
New-Item -ItemType Directory -Force "$InstallRoot\bundle", "$InstallRoot\projects", "$InstallRoot\runtime" | Out-Null

(Get-FileHash -Algorithm SHA256 .\comsol-mcp-v0.2.0-win-amd64-offline.zip).Hash.ToLowerInvariant()
# 核对等于 7eb5e2bbdb343448c5b6f85bd36996f471b3c2b4bba9b4cc52a0fe3cab633b20

Expand-Archive -Path .\comsol-mcp-v0.2.0-win-amd64-offline.zip -DestinationPath "$InstallRoot\bundle" -Force
py -3.12 -m venv "$InstallRoot\.venv"
& "$InstallRoot\.venv\Scripts\python.exe" -I -B -m pip install `
  --no-index --only-binary=:all: --disable-pip-version-check --no-input `
  --find-links "$InstallRoot\bundle\wheelhouse" `
  --require-hashes --requirement "$InstallRoot\bundle\locks\requirements.lock"

& "$InstallRoot\.venv\Scripts\python.exe" -m pip check
Test-Path "$InstallRoot\.venv\Scripts\comsol-mcp.exe"
```

#### 方式 B：直接安装独立 Wheel（联网环境）

```sh
python3.12 -m venv comsol-mcp-venv
comsol-mcp-venv/bin/python -m pip install comsol_mcp-0.2.0-py3-none-any.whl
# 如需桌面交互/截图可选依赖：
comsol-mcp-venv/bin/python -m pip install "comsol_mcp-0.2.0-py3-none-any.whl[desktop]"
```

#### 方式 C：从源码克隆部署（适合二次开发与调试）

```sh
git clone https://github.com/Everwalker/comsol-mcp.git
cd comsol-mcp
uv sync                # 或 python3 -m venv .venv && .venv/bin/pip install -e .
# 如需桌面辅助额外依赖：uv sync --extra desktop
```

安装完成后都会提供统一的可执行入口：`comsol-mcp`（Unix 位于 `<venv>/bin/comsol-mcp`，Windows 位于 `<venv>\Scripts\comsol-mcp.exe`）。

---

### 配置 MCP 客户端

模板文件已收在仓库 [examples/](examples) 目录中，替换其中的绝对路径为你的本机路径即可。

#### 1. Codex CLI / Codex App (`~/.codex/config.toml`)

- macOS 示例（完整文件见 [examples/codex_config.macos.toml](examples/codex_config.macos.toml)）：

```toml
[mcp_servers.comsol]
command = "/Users/<YOUR_USER>/.local/share/comsol-mcp/v0.2.0/.venv/bin/comsol-mcp"
args = []
cwd = "/Users/<YOUR_USER>/.local/share/comsol-mcp/v0.2.0"
startup_timeout_sec = 30
tool_timeout_sec = 180
enabled = true

[mcp_servers.comsol.env]
COMSOL_ROOT = "/Applications/COMSOL64/Multiphysics"
COMSOL_JAVA_HOME = "/Library/Java/JavaVirtualMachines/amazon-corretto-11.jdk/Contents/Home"
COMSOL_PROJECT_ROOT = "/Users/<YOUR_USER>/.local/share/comsol-mcp/v0.2.0/projects"
COMSOL_SERVER_MCP_HOME = "/Users/<YOUR_USER>/.local/share/comsol-mcp/v0.2.0/runtime"
COMSOL_MCP_HOST_CONTROL = "1"
```

- Windows 示例（完整文件见 [examples/codex_config.windows.toml](examples/codex_config.windows.toml)）：使用 `C:\comsol-mcp\v0.2.0\.venv\Scripts\comsol-mcp.exe` 与本机 `C:\Program Files\COMSOL\COMSOL64\Multiphysics` / JDK 11 路径。

#### 2. Claude Desktop / Cursor / 通用 MCP Host JSON（见 [examples/claude_desktop_config.json](examples/claude_desktop_config.json)）

```json
{
  "mcpServers": {
    "comsol-mcp": {
      "command": "/absolute/path/to/.venv/bin/comsol-mcp",
      "args": [],
      "env": {
        "COMSOL_ROOT": "/Applications/COMSOL64/Multiphysics",
        "COMSOL_JAVA_HOME": "/Library/Java/JavaVirtualMachines/amazon-corretto-11.jdk/Contents/Home",
        "COMSOL_PROJECT_ROOT": "/absolute/path/to/authorized/projects",
        "COMSOL_SERVER_MCP_HOME": "/absolute/path/to/private/runtime",
        "COMSOL_MCP_HOST_CONTROL": "1"
      }
    }
  }
}
```

#### 环境变量说明

| 变量 | 必需 | 默认值 / 说明 |
| --- | --- | --- |
| `COMSOL_ROOT` | 是 | COMSOL Multiphysics 安装根目录 |
| `COMSOL_JAVA_HOME` | 是 | 完整 **JDK** 根目录，必须同时含 `bin/java` 与 `bin/javac`（`.exe`） |
| `COMSOL_PROJECT_ROOT` | 是 | 预先创建好的已授权项目根目录（所有 `.mph`、导出结果与项目 Java 均限制在此目录下） |
| `COMSOL_SERVER_MCP_HOME` | 是 | MCP 私有运行态与控制面目录（macOS/Linux 建议权限 `0700`） |
| `COMSOL_MCP_HOST_CONTROL` | 推荐设为 `"1"` | 允许通过 Host 控制面启动、连接并停止本会话托管的 COMSOL Server |
| `COMSOL_MCP_TOOL_PROFILE` | 可选 | `full`（默认，116 工具）/ `domain`（54 工具）/ `expert`（23 工具）；全部 275 个操作均可通过 `operation_call` 访问 |
| `COMSOL_SERVER_MCP_CONTROL_MODE` | 可选 | `auto`（默认，按需启动本地守护进程）或 `attach-only`（仅连接已运行的私有控制服务） |

---

### 验证部署是否成功

重启你的 MCP Host（Codex / Claude Desktop / Cursor）后，在对话或调试客户端中按以下顺序只读体检（**不启动 COMSOL、不占用许可证席位**）：

1. 查看服务端信息：调用 `server_info`，确认版本为 `0.2.0` 且工具清单正常加载。
2. 发现本机 COMSOL 安装：通过 `operation_call` 调用 `operation_id = "runtime.discover"`（参数 `{}`），确认返回 `status = "OBSERVED"` 与本机安装包路径。
3. 静态体检：通过 `operation_call` 调用 `operation_id = "runtime.doctor"`（参数 `{}`），确认返回 `PASS_STATIC`（若环境变量缺 `javac` 或路径不对，`doctor` 会直接指出具体变量名与修法）。

> 注意：`runtime.discover`、`runtime.inspect`、`runtime.doctor` 与 `runtime.compatibility_report` 属于控制面操作 ID，须通过 `operation_describe` + `operation_call`（或兼容别名 `registry_call`）调用。

---

### 安装配套 Agent Skill（推荐）

仓库内置配套技能 [skills/comsol-mcp](skills/comsol-mcp/SKILL.md)，用于指导 Codex / Claude / Gemini / Hermes 等 Agent 正确调用 `comsol-mcp`（Schema 先行、`TypedValue` 格式、超时对账不盲重放、干净关停），并在日常使用出现 MCP 报错或能力缺失时，自动将脱敏诊断写入本地优化日志：

```sh
# 安装到 Codex / Agents / Gemini 等本地技能目录（按需选择）
mkdir -p ~/.codex/skills ~/.agents/skills ~/.gemini/config/skills
cp -R skills/comsol-mcp ~/.codex/skills/comsol-mcp
cp -R skills/comsol-mcp ~/.agents/skills/comsol-mcp
cp -R skills/comsol-mcp ~/.gemini/config/skills/comsol-mcp
```

日常报错与能力缺口默认记录在 `~/.local/share/comsol-mcp/issue-logs/`（含结构化 `issues.jsonl` 与可读版 `issues.md`，自动脱敏常见 token/密钥），可随时查看统计：

```sh
python3 ~/.codex/skills/comsol-mcp/scripts/log_mcp_issue.py stats
python3 ~/.codex/skills/comsol-mcp/scripts/log_mcp_issue.py list --limit 20
```

---

### 常规建模与关停工作流

1. **查看 Schema**：先调用 `operation_describe(operation_id)` 确认输入格式，再调用 `operation_call`（或直接使用对应的直连工具）。
2. **项目与会话**：`project.create`（按需授予 `inspect`、`project_write`、`compute`、`host_control`）→ `session.start` → `session.connect`。
3. **创建或加载模型**：
   - 新建模型：`model.create`，后续携带返回的 `model_ref` 与 `expected_revision`；
   - 已有 `.mph`：须先放到 `COMSOL_PROJECT_ROOT` 对应项目目录内，调用 `artifact.register`（`role="model"`、`classification="project_local"`，outer `execution` 与 body 中的 `project_id`、`idempotency_key` 须保持一致），再用返回的 `artifact_id` 调用 `model.load`。
4. **建模、求解与校验**：构建几何、物理场、材料、网格后运行求解或用 `validate.expressions` / `validate.boundary_conditions` 校验；项目 Java 源码放在授权项目目录内，经 `code.describe_java` → `code.compile_java` → `code.execute_java` 执行。
5. **异常恢复与干净退出**：
   - 请求超时或返回 `EXECUTION_STATE_UNKNOWN` 时，**不要重放求解或写入**，应先调用 `job.status`、`job.reconcile` 与 `session.recover` 对账。
   - 结束工作流时，依次调用 `session.disconnect(retire_worker=True)` → `session.stop(authorization_ref="...")`，确认回执 `exit_confirmed=true`、`child_reaped=true`、`listener_absent=true`；仅关闭 Host 前端 stdin 不会停止已启动的 COMSOL Server。

---

### `v0.2.0` 认证状态与已知限制

| 维度 | 当前状态 |
| --- | --- |
| **审批结论** | `APPROVED`（范围：`UNIVERSAL_CORE_VERIFIED_SCOPED`），审签提交 `77e61a43` / 源码 `7e54879c` / 台账 `f98a5bda` |
| **软件与台账回归** | `21,630` 项台账检查 0 失败、**275/275** 目录动作完成回归映射；23 个核心测试模块在 `pytest 9.2.0` 与 `9.1.1` 下 `1,549 passed, 1 expected Windows skip, 0 failed` |
| **macOS ARM64 (`6.4.0.293`)** | 已完成 `v0.2.0` 离线安装、stdio 冒烟与原生 COMSOL 6.4 U09 验证（`w0*2` `PASS`、`missing_var_xyz` 确定性 `FAIL`、caller-only 与空物理 `UNVERIFIED`、`temp1` 边界 `PASS`、零残留） |
| **Windows x64 (`6.3.0.290` / `6.4.0.293`)** | 具备前期核心原生验证；`v0.2.0` 离线包 `win_amd64/offline.zip` 完整性与依赖校验通过，待 Windows 目标机实机安装复测 |
| **明确排除/未验证项** | 物理验证 `physical_validation_status=UNVERIFIED`；全 275 动作原生逐项状态仍为 `UNVERIFIED`；Desktop 交接限显式另存/关闭/同版重开；Intel Mac、macOS 6.3 与 Windows SCM 服务模式不在本次范围内；`T48` 历史前置失败记录保持 `BLOCKED` |

---

### 升级与卸载

- **升级**：建议将新版本安装到独立目录（如 `.../v0.3.0/`），更新 Host 配置里的 `command` 与 `cwd` 并重启 Host，验证通过后再清理旧版本虚拟环境；可继续复用授权的 `projects/` 目录。
- **卸载**：从 MCP Host 配置中移除 `[mcp_servers.comsol]` / `"comsol-mcp"` 条目并重启 Host，确认无遗留 COMSOL 进程后直接删除安装目录（`<install-root>/.venv`、`bundle/`、`runtime/`）即可，注意保留你自己的工程 `.mph` 文件。

---

### 常见问题排查

- **`runtime.doctor` 报错 JDK 缺失或缺少 `javac`**：检查 `COMSOL_JAVA_HOME` 是否指向完整 **JDK 11** 根目录（而不是仅含 `java` 的 JRE 目录或 COMSOL 安装目录）。
- **`INVALID_DESTINATION`（保存模型失败）**：`model.save` 的目标父目录必须先存在于项目目录内（如先创建 `data/` 子目录再保存到 `data/result.mph`）。
- **Windows 路径超限**：Windows 下将安装根目录、工作区与 `TEMP`/`TMP` 尽量放在短路径（如 `C:\comsol-mcp\`），避免 COMSOL 自动恢复路径超过 260 UTF-16 字符限制。
- **`job.log` 超大事件恢复**：见 [超大 job.log 恢复指南](docs/job-log-oversize-recovery.md)；数据集绑定返回规范见 [数据集绑定响应说明](docs/result-dataset-binding-contract.md)。

---

### 相关文档与历史快照

- [交付验收索引 (ACCEPTANCE.md)](docs/new_session_continuation_20261126/evidence/20261216/ACCEPTANCE.md) · [离线安装与恢复指南 (START.md)](docs/new_session_continuation_20261126/evidence/20261216/START.md) · [Round-5 独立审查报告](docs/new_session_continuation_20261126/evidence/20261216/v020-review.md)
- [Host 工作流与校验命令 (`verify_wheel_install.py`)](docs/host-workflow.md) · [独立审签状态 (`REVIEW.json`)](docs/universal_mcp_execution/state/REVIEW.json) · [任务台账 (`CURRENT.json`)](docs/new_session_continuation_20261126/state/CURRENT.json)
- [项目目标 (`MASTER_GOAL.md`)](docs/new_session_continuation_20261126/MASTER_GOAL.md) · [目标平台矩阵 (`TARGETS.json`)](docs/new_session_continuation_20261126/config/TARGETS.json) · [设计文档](docs/comsol_mcp_design_v1/README.md) · [历史 attach-first 说明](continuation/README.md)

<details>
<summary>保留的历史版本构建与审计快照（0.1.11 / 0.1.15 / 0.1.16，仅作追溯，非当前发布）</summary>

- `0.1.16` 对应历史快照 `660eda98`：[构件证据](docs/universal_mcp_execution/evidence/coherent-016-distribution-bytes-20261029.json)、[Mac ARM64 运行证据](docs/universal_mcp_execution/evidence/public-mcp-0.1.16-macos-arm64-20261029.json)、[Windows 第二阶段未知记录](docs/universal_mcp_execution/evidence/windows-normal-016-stage2-transfer-unknown-20261031.json)、[元数据漂移记录](docs/universal_mcp_execution/evidence/0.1.16-artifact-documentation-drift-20261031.json)。
- `0.1.15` / `0.1.11` 历史记录：[0.1.11 发行证据](docs/universal_mcp_execution/evidence/distribution-0.1.11-20261027.json)、[0.1.11 生命周期证据](docs/universal_mcp_execution/evidence/mac-arm64-normal-lifecycle-0.1.11-20261027.json)、[0.1.15 Windows 引导修复](docs/universal_mcp_execution/evidence/windows-bootstrap-empty-runtime-data-0.1.15-20261028.json)、[0.1.15 Mac 软件证据](docs/universal_mcp_execution/evidence/public-mcp-0.1.15-macos-arm64-20261028.json)。
- 历史中文发布前文档快照：[原始发布前 README 快照](https://github.com/Everwalker/comsol-mcp/blob/e4daac8f35cadd6fd6776466ef2e964aef43a36f/README.md)。

</details>

---

## English

`comsol-mcp` is a managed Model Context Protocol (MCP) server connecting AI hosts (**Codex**, **Claude Desktop**, **Cursor**, etc.) to **COMSOL Multiphysics**. It exposes governed project, session, model, job, validation, result, and artifact workflows, while preserving a path to connect to an existing COMSOL Server that COMSOL Desktop can inspect concurrently.

### Key Capabilities

- **Full Simulation Control (275 catalog operations / 116 default `full` tools)**: Authorized projects (`project.*`), managed session lifecycle (`session.*`), `.mph` artifact registration and model read/write (`artifact.*`, `model.*`), geometry/parameters/materials/physics/mesh/study execution, result & plot exports, and project-scoped Java compile/execute (`code.*`).
- **Deterministic Validation & Safe Recovery**: Live COMSOL expression checks (`validate.expressions`, classifying deterministic parameter/syntax/unit errors without spurious `EXECUTION_STATE_UNKNOWN`), live boundary feature checks (`validate.boundary_conditions`), and idempotent job reconciliation (`job.status`, `job.reconcile`, `session.recover`) instead of blind solve replay.
- **Scoped Isolation & Desktop Handoff**: Supports explicit Save As -> clean close -> same-version managed reopen handoff with COMSOL Desktop, enforced via private control home (`COMSOL_SERVER_MCP_HOME`) and authorized project root (`COMSOL_PROJECT_ROOT`).

> **Scope Disclaimer**: `comsol-mcp` does not bundle COMSOL Multiphysics, commercial JARs, or licenses. Numerical outputs do not certify physical validity (`physical_validation_status` remains `UNVERIFIED` unless verified against physical benchmarks).

---

### Requirements

| Component | Requirement | Notes |
| --- | --- | --- |
| **COMSOL Multiphysics** | **6.3** or **6.4** (local install + valid license) | Verified targets: macOS Apple Silicon `6.4.0.293`; Windows x64 `6.3.0.290` / `6.4.0.293` |
| **Full JDK** | **JDK 11** containing both `bin/java` and `bin/javac` | A JRE alone cannot compile the Java Worker; Amazon Corretto 11 recommended |
| **Python** | **CPython 3.12** (offline bundles) or **3.10+** (source) | Offline bundles enforce exact CPython 3.12 wheel hashes |
| **OS Scope** | macOS ARM64 / Windows x64 | Intel Mac, macOS 6.3, and Windows SCM service mode are outside this scope |

---

### Quick Deployment (3 Options)

#### Option A: GitHub Release Offline Bundle (Recommended, Zero Internet Needed)

1. Download the matching target archive and `SHA256SUMS.txt` from [GitHub Releases (`v0.2.0`)](https://github.com/Everwalker/comsol-mcp/releases/tag/v0.2.0):
   - **macOS Apple Silicon**: `comsol-mcp-v0.2.0-macos-arm64-offline.zip` (`1fa021fb02afbae7e376a51ea1fc97d87dc154d6412c6c4f15dec1bee0c285d2`)
   - **Windows x64**: `comsol-mcp-v0.2.0-win-amd64-offline.zip` (`7eb5e2bbdb343448c5b6f85bd36996f471b3c2b4bba9b4cc52a0fe3cab633b20`)
   - **Shared wheel**: `comsol_mcp-0.2.0-py3-none-any.whl` (`37e97a891421e3728d030a174d31c07bbeeb117b380ab817fb7d641426cfe02d`)

2. **Install on macOS Apple Silicon**:

```sh
INSTALL_ROOT="$HOME/.local/share/comsol-mcp/v0.2.0"
mkdir -p "$INSTALL_ROOT/bundle" "$INSTALL_ROOT/projects"
mkdir -m 700 -p "$INSTALL_ROOT/runtime"

shasum -a 256 -c SHA256SUMS.txt --ignore-missing
unzip -q comsol-mcp-v0.2.0-macos-arm64-offline.zip -d "$INSTALL_ROOT/bundle"

python3.12 -m venv "$INSTALL_ROOT/.venv"
"$INSTALL_ROOT/.venv/bin/python" -I -B -m pip install \
  --no-index --only-binary=:all: --disable-pip-version-check --no-input \
  --find-links "$INSTALL_ROOT/bundle/wheelhouse" \
  --require-hashes --requirement "$INSTALL_ROOT/bundle/locks/requirements.lock"

"$INSTALL_ROOT/.venv/bin/python" -m pip check
test -x "$INSTALL_ROOT/.venv/bin/comsol-mcp"
```

3. **Install on Windows x64 (PowerShell)** (prefer a short install root such as `C:\comsol-mcp\v0.2.0` to stay well below COMSOL recovery's 260-char path ceiling):

```powershell
$InstallRoot = "C:\comsol-mcp\v0.2.0"
New-Item -ItemType Directory -Force "$InstallRoot\bundle", "$InstallRoot\projects", "$InstallRoot\runtime" | Out-Null

(Get-FileHash -Algorithm SHA256 .\comsol-mcp-v0.2.0-win-amd64-offline.zip).Hash.ToLowerInvariant()
# Must equal 7eb5e2bbdb343448c5b6f85bd36996f471b3c2b4bba9b4cc52a0fe3cab633b20

Expand-Archive -Path .\comsol-mcp-v0.2.0-win-amd64-offline.zip -DestinationPath "$InstallRoot\bundle" -Force
py -3.12 -m venv "$InstallRoot\.venv"
& "$InstallRoot\.venv\Scripts\python.exe" -I -B -m pip install `
  --no-index --only-binary=:all: --disable-pip-version-check --no-input `
  --find-links "$InstallRoot\bundle\wheelhouse" `
  --require-hashes --requirement "$InstallRoot\bundle\locks\requirements.lock"

& "$InstallRoot\.venv\Scripts\python.exe" -m pip check
Test-Path "$InstallRoot\.venv\Scripts\comsol-mcp.exe"
```

#### Option B: Install Standalone Wheel (Online Environment)

```sh
python3.12 -m venv comsol-mcp-venv
comsol-mcp-venv/bin/python -m pip install comsol_mcp-0.2.0-py3-none-any.whl
# Optional desktop extras:
comsol-mcp-venv/bin/python -m pip install "comsol_mcp-0.2.0-py3-none-any.whl[desktop]"
```

#### Option C: Source Install

```sh
git clone https://github.com/Everwalker/comsol-mcp.git
cd comsol-mcp
uv sync                # or: python3 -m venv .venv && .venv/bin/pip install -e .
```

The installed console entrypoint is `<venv>/bin/comsol-mcp` (Unix) or `<venv>\Scripts\comsol-mcp.exe` (Windows).

---

### Configure Your MCP Host

Ready-to-edit templates live in [examples/](examples):
- **Codex (macOS)**: [examples/codex_config.macos.toml](examples/codex_config.macos.toml)
- **Codex (Windows)**: [examples/codex_config.windows.toml](examples/codex_config.windows.toml)
- **Claude Desktop / Cursor JSON**: [examples/claude_desktop_config.json](examples/claude_desktop_config.json)

| Environment Variable | Required | Purpose |
| --- | --- | --- |
| `COMSOL_ROOT` | Yes | COMSOL Multiphysics installation root |
| `COMSOL_JAVA_HOME` | Yes | Full **JDK** home containing both `bin/java` and `bin/javac` (`.exe`) |
| `COMSOL_PROJECT_ROOT` | Yes | Pre-existing authorized project directory (`.mph`, exports, project Java) |
| `COMSOL_SERVER_MCP_HOME` | Yes | Private runtime & control state directory (`0700` recommended on Unix) |
| `COMSOL_MCP_HOST_CONTROL` | Set `"1"` | Enables managed `session.start` / `session.stop` host control |
| `COMSOL_MCP_TOOL_PROFILE` | Optional | `full` (default, 116 tools), `domain` (54), or `expert` (23); all 275 ops remain callable via `operation_call` |
| `COMSOL_SERVER_MCP_CONTROL_MODE` | Optional | `auto` (default) or `attach-only` |

---

### Companion Agent Skill (Recommended)

A bundled skill at [skills/comsol-mcp](skills/comsol-mcp/SKILL.md) teaches AI agents the safe `comsol-mcp` workflow (`operation_describe` first, `TypedValue` payloads, `job.reconcile` recovery without blind replay, clean worker retirement/stop) and automatically records sanitized MCP errors or capability gaps during daily COMSOL usage for future optimization:

```sh
mkdir -p ~/.codex/skills ~/.agents/skills ~/.gemini/config/skills
cp -R skills/comsol-mcp ~/.codex/skills/comsol-mcp
cp -R skills/comsol-mcp ~/.agents/skills/comsol-mcp
cp -R skills/comsol-mcp ~/.gemini/config/skills/comsol-mcp
```

Diagnostics are appended (with credential/token redaction) to `~/.local/share/comsol-mcp/issue-logs/` (`issues.jsonl` + `issues.md`):

```sh
python3 ~/.codex/skills/comsol-mcp/scripts/log_mcp_issue.py stats
python3 ~/.codex/skills/comsol-mcp/scripts/log_mcp_issue.py list --limit 20
```

---

### Verify Installation & Typical Workflow

After restarting your MCP host, run these read-only checks (no COMSOL license consumed):
1. Call `server_info` -> confirms `0.2.0` is active.
2. Call `operation_call` with `operation_id = "runtime.discover"`, `arguments = {}` -> `status = "OBSERVED"`.
3. Call `operation_call` with `operation_id = "runtime.doctor"`, `arguments = {}` -> `status = "PASS_STATIC"`.

For a simulation run:
1. `operation_describe` -> `project.create` -> `session.start` -> `session.connect`.
2. `model.create` (or `artifact.register` + `model.load` for an existing `.mph` inside `COMSOL_PROJECT_ROOT`).
3. Geometry / physics / mesh / solve / `validate.expressions` / `validate.boundary_conditions` / results / `model.save`.
4. Clean shutdown: `session.disconnect(retire_worker=True)` followed by `session.stop(authorization_ref="...")`. On timeout or `EXECUTION_STATE_UNKNOWN`, call `job.status`, `job.reconcile`, and `session.recover` instead of replaying.

---

### Verification Summary & Scope Limits (`v0.2.0`)

- **Approval**: `APPROVED` (`UNIVERSAL_CORE_VERIFIED_SCOPED`, source `7e54879c`, ledgers `f98a5bda`, release commit `77e61a43` -> synced on `main`).
- **Automated Checks**: `21,630` ledger checks passed with `0` mismatches (**275/275** actions mapped); `1,549 passed, 1 expected Windows skip, 0 failed` across 23 modules under both `pytest 9.2.0` and `9.1.1`.
- **Native Verification**: macOS ARM64 (`6.4.0.293`) `v0.2.0` offline install + stdio smoke + bounded native U09 passed cleanly (`0` leftover processes). Windows `6.3.0.290`/`6.4.0.293` core evidence exists from Freeze5; `v0.2.0` `win_amd64/offline.zip` bundle integrity and lock hashes are verified, pending target-host install.
- **Retained Limits**: `physical_validation_status=UNVERIFIED`; all 275 catalog action statuses remain `UNVERIFIED` in the ledger; Desktop handoff is Save As / clean close / same-version reopen only; Intel Mac, macOS 6.3, and Windows SCM are excluded; historical `T48` stays `BLOCKED`.
- **Wheel / Install Docs**: [Acceptance Index](docs/new_session_continuation_20261126/evidence/20261216/ACCEPTANCE.md) · [Offline Install & Recovery](docs/new_session_continuation_20261126/evidence/20261216/START.md) · [Round-5 Review](docs/new_session_continuation_20261126/evidence/20261216/v020-review.md) · [Host Workflow](docs/host-workflow.md) · [REVIEW.json](docs/universal_mcp_execution/state/REVIEW.json) · [CURRENT.json](docs/new_session_continuation_20261126/state/CURRENT.json).

---

## License

[MIT](LICENSE)
