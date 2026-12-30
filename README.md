# COMSOL MCP

[中文安装手册](docs/lan.md) · [English setup guide](docs/lan.en.md) · [v0.4.0 Release](https://github.com/Everwalker/comsol-mcp/releases/tag/v0.4.0) · [验证范围 / Tested scope](docs/v0.4.0-validation.md)

用一个 `comsol` 入口选择计算机和 COMSOL 版本。可从 Mac 连接 Windows，在不同机器并行求解、复制已保存的模型、查看任务，或在 Windows 使用 COMSOL 2027 官方 MCP 的 Java Shell。

Use one MCP server to run COMSOL locally or over SSH. Choose a target per request, transfer saved project files and track jobs across disconnects. [Jump to English](#english).

## 下载与安装

选择与你的部署方式对应的文件。离线包包含项目、锁定的 Python 依赖、配置模板和中英文说明。请自备 **64 位 CPython 3.12**，以及计算机上已安装并获准使用的 COMSOL 和对应 Java 工具链。仅转发远程请求的 Mac 只需 Python、客户端包和 OpenSSH。

| 使用场景 | 下载 | 从哪里开始 |
| --- | --- | --- |
| 在 Windows x64 上运行 Codex 或 Hermes | [Windows ZIP](https://github.com/Everwalker/comsol-mcp/releases/download/v0.4.0/comsol-mcp-v0.4.0-win-amd64-offline.zip) | [Windows 安装](docs/lan.md#windows) → [Codex](examples/lan/windows/codex.toml) 或 [Hermes](examples/lan/windows/hermes.json) |
| 在 Apple Silicon Mac 上控制 Windows | [Mac ZIP](https://github.com/Everwalker/comsol-mcp/releases/download/v0.4.0/comsol-mcp-v0.4.0-macos-arm64-offline.zip) 和 [Windows ZIP](https://github.com/Everwalker/comsol-mcp/releases/download/v0.4.0/comsol-mcp-v0.4.0-win-amd64-offline.zip) | 先部署 Windows，再[配置 Mac 和 SSH](docs/lan.md#mac) |
| 只在 Apple Silicon Mac 上运行 6.4 | [Mac ZIP](https://github.com/Everwalker/comsol-mcp/releases/download/v0.4.0/comsol-mcp-v0.4.0-macos-arm64-offline.zip) | [单机配置](docs/lan.md#mac-local) |

每台机器只解压自身对应的 ZIP。先用 [SHA256SUMS.txt](https://github.com/Everwalker/comsol-mcp/releases/download/v0.4.0/SHA256SUMS.txt) 核对摘要。GitHub 自动生成的 Source code 压缩包只含源码，离线安装请选择上述带 `offline` 的文件。

## 选对节点和工作流

| 目标 | 运行位置 | Java 工具链 | 适用场景 |
| --- | --- | --- | --- |
| `win2027` | Windows COMSOL v2027 | Java 21，含 javac | 统一入口默认目标，支持官方 MCP 和受管作业 |
| `win64` | Windows COMSOL 6.4 | JDK 11 | 6.4 模型、长时间求解 |
| `mac64` | Mac COMSOL 6.4 | JDK 11 | Mac 本机建模、求解和复核 |

**只安装 6.4 的用户**请将统一入口参数加上 `"--default", "win64"` 或 `"--default", "mac64"`。独立单机入口 `comsol-mcp` 使用本机环境变量。Windows 客户端只控制 Windows 本机。目标不可用时不会静默切换机器。

**第一次使用**，按[使用手册](docs/lan.md#first-run)将配置合并至客户端，替换示例账户、安装目录和 SSH 别名。使用新会话，先让 Agent 执行只读检查。

> 使用 comsol 的 compute_overview，只查询 win2027。确认默认目标、状态和当前作业。不要启动仿真或修改模型。

之后根据任务选择一种工作流。

- **2027 交互建模**。让 Agent 通过 `native_session` 启动专用会话，读取官方指引，用 `native_java_shell` 建模。该工具可执行 Java，请仅在可信环境中使用，关闭前保存并核对模型。
- **受管求解**。用 `compute_target` 指定节点，通过 `operation_describe` 和 `operation_call` 查询并执行目录操作。先记录作业 ID，再查询状态或恢复连接。停机、取消和断开必须明确指定节点。
- **跨机传输**。Mac 上用 `project_transfer` 复制已保存的文件，校验摘要后在目标项目重新登记。两个工作流的内存模型独立。保留 6.4 原件，避免用新版覆盖旧版模型。

可直接试用这条提示词。

> 在 win64 上新建独立测试项目，建立 1 m × 1 m 的二维稳态导热模型，左右边界分别为 300 K 和 400 K，上下绝热。求解并核对中心温度是否接近 350 K。用新文件名保存模型，导出温度图，核对完成后只关闭本次启动的实例。

## English

**Choose your installation.** Download the [Windows x64 bundle](https://github.com/Everwalker/comsol-mcp/releases/download/v0.4.0/comsol-mcp-v0.4.0-win-amd64-offline.zip) for a Windows workstation, the [Apple Silicon bundle](https://github.com/Everwalker/comsol-mcp/releases/download/v0.4.0/comsol-mcp-v0.4.0-macos-arm64-offline.zip) for a standalone Mac, or both for a Mac controlling Windows. Verify the [checksums](https://github.com/Everwalker/comsol-mcp/releases/download/v0.4.0/SHA256SUMS.txt) before extracting. The offline bundles include pinned Python dependencies. Install 64-bit CPython 3.12 separately. Compute hosts need COMSOL and an appropriate JDK.

1. Follow the [English installation and configuration guide](docs/lan.en.md). Windows users should run [install.ps1](examples/lan/install.ps1) from the extracted Windows bundle. Mac users can choose local 6.4 or connect to Windows with an existing, verified SSH account.
2. Configure one `comsol` entry. The default target is `win2027`. For a 6.4-only unified setup, append `"--default", "win64"` or `"--default", "mac64"`. The Windows client targets its own machine.
3. Open a new client session. Ask the agent to call `compute_overview` for your configured targets, check `server_info`, and report the node and active jobs before starting a simulation.
4. Use a dedicated official `native_session` for interactive Java Shell work in 2027. Use managed jobs for long solves, reconnecting and explicit ownership checks. Save and verify a copy before handing it off. Never replay a write after losing its response.

**Try it.** Ask the agent to solve a steady 1 m square heat-conduction problem on the selected node with 300 K on the left, 400 K on the right and insulated horizontal edges. Check that the center is near 350 K, export a PNG, save to a fresh file and close only the server created for this test.

## 开发与参考 / Development

- [客户端配置模板 / Client templates](examples/lan/) · [Agent 使用指南 / Optional companion skill](skills/comsol-mcp/SKILL.md) · [操作示例 / Operation examples](skills/comsol-mcp/references/operations-cheatsheet.md)
- [大日志读取 / Large job logs](docs/job-log-oversize-recovery.md) · [数据集绑定 / Dataset binding](docs/result-dataset-binding-contract.md) · [v0.2.0 历史验收 / Earlier evidence](docs/new_session_continuation_20261126/evidence/20261216/ACCEPTANCE.md)

[Earlier setup and audit history](https://github.com/Everwalker/comsol-mcp/blob/ae496ee6865d740580d0813194b311391d8ca4b7/README.md) · [Previous handoff](docs/new_session_continuation_20261126/MASTER_GOAL.md)

For a source checkout of this release, install with `uv sync --locked --extra dev --python 3.12`. For online dependency resolution, use the [application wheel](https://github.com/Everwalker/comsol-mcp/releases/download/v0.4.0/comsol_mcp-0.4.0-py3-none-any.whl) in a compatible virtual environment. A wheel alone does not create a Windows node configuration. The [offline builder](tools/build_lan_release.py) expects the two original v0.2.0 dependency archives and verifies their digests.

The project is distributed under the [MIT license](LICENSE). COMSOL software, vendor JARs and licenses are not bundled. The numerical examples test software behavior. Validate engineering assumptions independently.
