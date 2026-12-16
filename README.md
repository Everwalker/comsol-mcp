# COMSOL MCP

中文 | [English](#english)

`comsol-mcp` 是连接 AI 助手与 COMSOL Multiphysics 的通用 MCP 服务。它提供受管理的项目、会话、模型、任务、结果和文件工作流，也保留连接已有 COMSOL Server 并由 Desktop 查看同一服务端模型的入口。它面向具体任务输入和项目级代码；不针对固定科学案例，也不保证 COMSOL 未支持的功能、许可证或物理结论。

超出普通行内范围的持久化 `job.log` 事件恢复步骤见[中文指南](docs/job-log-oversize-recovery.md) / [English guide](docs/job-log-oversize-recovery.md#english)。

## 当前状态与适用范围（v0.2.0）

**通用核心限定范围已获独立验收（`UNIVERSAL_CORE_VERIFIED_SCOPED`）**，并在 `v0.2.0` 中修复了表达式/边界条件验证误判、`docs_examples` 过滤与 `code.*` 身份校验等缺陷，同时补齐全部 **275/275** 目录动作的回归测试关联（默认 `full` profile 暴露 **116** 个工具名）。

- **已覆盖实机目标**：Windows x64 + COMSOL `6.3.0.290` / `6.4.0.293`，以及 macOS ARM64 + COMSOL `6.4.0.293`。
- **明确边界与未覆盖项**：物理验证与专项科学案例（W22/W23/W24）仍为 `UNVERIFIED`；Desktop 仅覆盖“明确另存、关闭及同版受管重开”，未认证自动接管活动窗口或系统级拒权；Windows SCM 常驻后台服务、跨版本迁移与 Intel Mac / Mac 6.3 均不在本次认证范围内。
- **当前入口**：请查看 [交付验收索引](docs/new_session_continuation_20261126/evidence/20261216/ACCEPTANCE.md)、[离线安装与恢复指南](docs/new_session_continuation_20261126/evidence/20261216/START.md)、[工具发现、身份核对与作业示例](docs/host-workflow.md)、[当前任务账本](docs/new_session_continuation_20261126/state/CURRENT.json) 与 [独立审签记录](docs/universal_mcp_execution/state/REVIEW.json)。

`0.2.0` 与早期 `0.1.16` 开发快照在构建指纹上有严格区分，请以源码提交与 wheel SHA-256 为准。

### 历史构件记录

历史 **0.1.16** 构件对应较早源码快照 `660eda98`。[构件证据](docs/universal_mcp_execution/evidence/coherent-016-distribution-bytes-20261029.json)核验了当时的应用 wheel、三个架构的离线包及单独组装的源码包的字节和元数据；构件归档保存在私有位置，公开仓库提供源码和紧凑证据。[Mac ARM64 运行证据](docs/universal_mcp_execution/evidence/public-mcp-0.1.16-macos-arm64-20261029.json)记录了 0.1.16 一次实际离线安装和限定范围的公开 stdio MCP 交互，包括 112 个工具 schema；这不代表全部工具均已执行。该次未验证 COMSOL 原生运行、许可证或卸载。Windows 0.1.16 的第二阶段[传输终态未知](docs/universal_mcp_execution/evidence/windows-normal-016-stage2-transfer-unknown-20261031.json)，正常安装和公开 MCP 尚未执行。

下述记录只适用于当时冻结的 0.1.16 wheel，彼时 wheel 的描述元数据和源码包内 README 仍误写当前候选为 0.1.15，详见[限定证据](docs/universal_mcp_execution/evidence/0.1.16-artifact-documentation-drift-20261031.json)。历史构件字节未修改。

[0.1.11 发行字节证据](docs/universal_mcp_execution/evidence/distribution-0.1.11-20261027.json)和 [Mac ARM64 安装与卸载证据](docs/universal_mcp_execution/evidence/mac-arm64-normal-lifecycle-0.1.11-20261027.json)是较早版本的限定记录，不能替代 0.1.16 卸载验证。0.1.15 的 [Python runtime 兼容修复](docs/universal_mcp_execution/evidence/windows-bootstrap-empty-runtime-data-0.1.15-20261028.json)与[Mac 软件运行证据](docs/universal_mcp_execution/evidence/public-mcp-0.1.15-macos-arm64-20261028.json)也保留为历史记录。源码软件检查不能替代运行验收。全原生、T044、完整矩阵及最终验收均未通过。查看[当前状态](docs/new_session_continuation_20261126/state/CURRENT.json)、[历史交接](docs/universal_mcp_execution/CURRENT_HANDOFF.md)、[目标平台范围](docs/new_session_continuation_20261126/config/TARGETS.json)和[主任务](docs/new_session_continuation_20261126/MASTER_GOAL.md)。

Java 运行条件取决于 COMSOL 安装及目标版本。JDK 11 有特定环境的证据；不能据此承诺任意更高 Java 版本。请在使用前查看对应 COMSOL 版本的系统要求与本机配置。

## 安装并连接 MCP Host

使用为目标操作系统和架构生成的离线发布包。发布包包含应用 wheel、锁定依赖清单和 wheelhouse；支持离线安装，不需要运行时联网。将包解压到本机专用目录，在其中创建 Python 虚拟环境，并按包内 `locks/requirements.lock` 和 `wheelhouse/` 安装依赖。实际安装使用 pip 的 `--no-index`、`--only-binary=:all:` 和 `--require-hashes`；不要从其他环境复制虚拟环境。上述 0.1.16 构件证据涵盖三个目标包的字节验证；实际正常安装证据目前覆盖 macOS ARM64，0.1.16 卸载及 Windows 安装尚未验证。

以下安装命令模式对应上述 macOS ARM64 离线包；尖括号内容须替换为绝对路径，不是可原样执行的命令。解压该目标平台的离线包后，在 Host 将使用的虚拟环境中运行：

```sh
<absolute-path-to-venv-python> -I -B -m pip install --no-index --only-binary=:all: --disable-pip-version-check --no-input --find-links <absolute-path-to-unpacked-bundle/wheelhouse> --require-hashes --requirement <absolute-path-to-unpacked-bundle/locks/requirements.lock>
```

这个锁文件包含应用本身 `comsol-mcp` 和依赖；0.1.16 应用 wheel 与 Mac 包的 SHA-256 见上述构件证据。安装后准备 MCP 进程专用的运行状态目录与授权项目根目录，配置实际的 COMSOL 安装路径。Java 编译所用的 `COMSOL_JAVA_HOME` 应指向完整 JDK 根目录，其中应有 `bin/java` 和 `bin/javac`（Windows 对应 `bin\java.exe` 和 `bin\javac.exe`）；不要把含义不明的 COMSOL 聚合目录或仅含运行时的 JRE 当作 JDK。JDK 版本须符合目标 COMSOL 安装要求；本项目的 JDK 11 证据只覆盖特定环境。项目根目录应存在且只包含允许该 MCP 项目访问的文件。实际安装的控制台入口名为 `comsol-mcp`：Unix 类环境通常位于虚拟环境的 `bin/comsol-mcp`，Windows 位于 `Scripts\comsol-mcp.exe`。在 Host 的 MCP 配置中，将 `command` 设为当前操作系统上该入口的绝对路径，`args` 设为空数组，并在 `env` 中传入上述变量。Host 启动进程后，通过其 MCP 连接初始化并读取当前工具/操作 schema；不要从旧 README 或旧运行快照复制固定工具数量或过期签名。

公开只读诊断操作为 `runtime.discover`、`runtime.inspect`、`runtime.doctor` 与 `runtime.compatibility_report`。这四项是控制面操作 id，工具列表中没有同名工具（`runtime` 前缀只有 `runtime_poc_v64`），不能按工具名直接调用。正确路由：可先（建议）用 `operation_describe(operation_id)` 读取 schema，再以 `operation_call` 或 `registry_call`（二者互为兼容别名）提交 `operation_id` 与 `arguments`。参数要求：`runtime.discover` 无必填项，可选 `roots`，其中每个根必须是绝对路径，缺失或不可访问的根逐项返回原因；`runtime.inspect` 需要 `runtime_id`；`runtime.doctor` 无必填项，可选 `runtime_id` 与 `checks`；`runtime.compatibility_report` 需要 `runtime_ids` 与 `requirements`。缺参回执只限定于已提交进入派发记账、且 `arguments` 内缺必填字段的既测请求（`runtime.compatibility_report` 实测）：返回 `INVALID_REQUEST` 且 `safe_retry=false`，其 `execution` 记账含 `job_id`，不能据此推断请求已执行；控制预检拒绝（如无效 `COMSOL_SERVER_MCP_CONTROL_MODE` 的 `CONTROL_REQUEST_NOT_SUBMITTED`）只有 `request_id` 与 `idempotency_key`、没有 job 标识；工具层参数校验错误属另一类 JSON-RPC 错误，不适用该记账口径。安装或配置后运行 `runtime.doctor`：它静态核对发现的安装、启动器、架构、捆绑 Java 以及已配置的 `COMSOL_ROOT` 与 `COMSOL_JAVA_HOME`（后者须同时提供 `bin/java` 与 `bin/javac`），配置错误时指名具体变量与修法；未发现安装时返回被扫描的根与逐项失败原因。doctor 不启动 COMSOL、不占用许可证席位；许可证、端口与渲染的实机检查需使用各自操作。这些静态检查不构成任何原生验收。退出与关停归属分开的：关闭 Host 的前端 stdin 只结束前端（MCP stdio 传输）进程本身，不停止共享控制守护进程，也不关停已启动的 COMSOL Server；`server_disconnect` 属旧直连路径（受管后端对其返回 PERMISSION_DENIED），它只断开 MCP 客户端与 COMSOL Server 之间的连接，仅当 `shutdown_server=true` 且该 server 由 MCP 自行启动时才会关停它，不会结束 Host 的 MCP 传输进程；受管路径先 `session.disconnect`（参数 `project_id`、`session_id`，如需退役 Worker 再加 `retire_worker=true`），核对回执 `state=DISCONNECTED`、`client_state=RETIRED`、`server_stopped=false` 及 `worker_retirement` 的出生身份核对与 `status=RETIRED`；再 `session.stop`（参数 `project_id`、`session_id`、`authorization_ref`，凭项目 host_control 授权核验），核对回执 `state=STOPPED`、`server_stopped=true` 及 `stop_evidence` 字段（exit_confirmed、child_reaped、listener_absent、pid、returncode、birth）；未完成断开或退役前，`session.stop` 以 SESSION_CLIENT_NOT_RETIRED 或 WORKER_BINDING_UNKNOWN 拒绝；`session.stop` 只停该会话 MCP 托管自有的 Server，对共享或用户自有 Server 返回 SERVER_OWNERSHIP_MISMATCH，也不会停止控制守护进程；控制守护进程在工具列表中没有公开停止入口，请勿手动结束该进程。

MCP Host 配置形状示例（将路径换成实际路径）：

```json
{
  "mcpServers": {
    "comsol-mcp": {
      "command": "/absolute/path/to/venv/bin/comsol-mcp",
      "args": [],
      "env": {
        "COMSOL_ROOT": "/path/to/COMSOL/Multiphysics",
        "COMSOL_JAVA_HOME": "/absolute/path/to/full-jdk-11-home",
        "COMSOL_PROJECT_ROOT": "/path/to/authorized/projects",
        "COMSOL_SERVER_MCP_HOME": "/path/to/private/mcp-runtime"
      }
    }
  }
}
```

这是 macOS/Unix 风格路径的 MCP Host 配置片段，不是可直接执行的 shell 命令；Windows 请使用 `Scripts\comsol-mcp.exe` 和 Windows 格式的 JDK/项目路径。不同 Host 的配置文件位置各异；请使用其 MCP server 配置方式。不要把令牌、许可证凭据或个人目录写入共享配置或项目文件。

`COMSOL_SERVER_MCP_CONTROL_MODE` 未设置或为 `auto` 时沿用现有自动启动行为；`attach-only` 只连接已有本地 control，要求配置的 `COMSOL_SERVER_MCP_HOME/control-private` 已存在、私有、由当前用户拥有且不是符号链接，并通过认证健康预检，不创建或修复目录、不查询 PID、不启动 daemon。其他值（包括空字符串）在提交前拒绝。只要存在 `COMSOL_SERVER_MCP_SCM_ENDPOINT_CONFIG`，原 Windows SCM 选择优先，即使其值为空或格式错误。这些是预检，不证明 Windows ACL 或实际 Windows 运行；提交后的失败仍为执行状态未知，不重试。

如果启用了可信磁盘或内存资源配置，升级后须为所用的 `model_load`、`load_visible_main_model` 和 `load_current_main_model` 分别配置允许操作及可信估算；缺项时相应加载会在执行前拒绝。未启用资源配置时保留原有行为。这些检查是按估算进行容量准入，不是操作系统强制配额。

## 常规项目工作流

通用操作使用 `operation_describe` 读取当前操作的输入 schema，再以 `operation_call` 提交请求。先确认描述与当前安装版本匹配；新建项目和启动会话可能需要明确授权。典型流程如下：

1. 用 `runtime.discover` / `runtime.inspect` 检查可用 COMSOL 安装和运行条件；用 `project.create` 创建授权项目，之后通过 `project.inspect` 核对项目。
2. 通过 `session.start` 启动该项目的受管会话，或用 `session.connect` 连接已运行的 Server。保留服务返回的项目、会话与模型身份信息。
3. 创建新模型、按下述登记流程加载项目中的 `.mph`，或在受支持且已授权时采用现有模型。后续请求绑定返回的 `ModelRef` 和最新 `expected_revision`；不要猜测或复用其他会话的身份。
4. 先查领域操作和对象/API 描述。可用领域操作时优先使用；对任务所需的其他公开 COMSOL API，先查 `api.describe`，再通过受管 API 入口调用。实际可用性受 COMSOL 版本、许可、接口与授权约束。
5. 项目 Java 源文件放在授权项目目录内。用 `code.describe_java` 查看入口要求，以 `code.compile_java` 编译，再用 `code.execute_java` 针对指定会话和模型执行。项目代码应操作传入的绑定模型；不要用模型创建/切换代码绕过模型身份边界。Java 代码权限需要 Host/项目显式授权，且不等同于操作系统沙箱。
6. 用结果操作回读明确指定模型与解的数据；需要图像时使用绘图/渲染操作，并把输出保存在项目授权的产物目录。保存模型时明确目标相对路径与覆盖策略，再回读结果及产物状态。
7. 长作业通过任务状态接口观察原任务。等待超时或连接中断时，先查询并协调原任务；只有确认原请求未提交时才可另作提交。对执行结果未知的请求，不要重放求解或 Java 操作；按接口要求使用同一请求身份恢复，并在会话恢复后重新核对模型身份、版本和状态。

结果求值的 dataset_binding 字段、全模型 tag 清单暴露范围及 project_write 权限要求，见[数据集绑定响应说明](docs/result-dataset-binding-contract.md)。

加载已有 `.mph` 前，先用 `artifact.register` 登记授权项目内的文件，设置 `role="model"`、`classification="project_local"`。把服务已返回的 `project_id`、`session_id` 放在 outer `execution`，让登记使用目标会话已授予的 `project_write` 权限；不要猜默认会话。按当前 schema，body 的 `project_id`、`idempotency_key` 也须提供，并与 outer 对应值完全相同。

以下是传给 `operation_call` 的参数形状；尖括号内容是占位符，须替换为已返回的身份、新请求标识及授权项目内实际 `.mph` 相对路径：

```json
{
  "operation_id": "artifact.register",
  "arguments": {
    "project_id": "<returned-project-id>",
    "idempotency_key": "<new-idempotency-key>",
    "path": "<project-relative-model-path>.mph",
    "role": "model",
    "classification": "project_local"
  },
  "execution": {
    "project_id": "<returned-project-id>",
    "session_id": "<returned-session-id>",
    "request_id": "<new-request-id>",
    "idempotency_key": "<new-idempotency-key>"
  }
}
```

登记成功后保留 `data.artifact_id`、`data.sha256`、`data.size`，随后以返回的 artifact id 和同一 project/session 发起新的 `model.load` 请求。`model.save` 成功结果仍使用 `size_bytes`。同一 digest 的已有登记不能通过重注册修改 classification 或身份；保留旧记录，出错先核对当前 schema 和原 job，不手改 state。

此流程描述的是公开接口的正常使用方式，不代表所有功能在每个平台均已完成原生验证。已有受控 Java 实际运行、结果回读、图像生成和模型保存记录；另有恢复结果保持 `UNKNOWN` 或 `PARTIAL_UNRESOLVED` 的记录。不要把一次成功响应推断为整个恢复生命周期通过。执行、数值与物理验证应分别判断；软件返回数值本身不证明物理假设正确。

## 连接已有 Server 与 Desktop

对于已有的 COMSOL Multiphysics Server，可使用当前运行时描述的连接、模型加载和 visible-main 操作。连接前确认目标主机、端口、模型文件和操作授权。Desktop 可以作为同一 Server 模型的可视客户端；MCP 不会自动识别 Desktop 当前窗口，也不会替用户决定应采用哪个模型。旧的 attach-first 工作流和脚本仍作为兼容入口保留，见[历史使用说明](continuation/README.md)及[设计文档](docs/comsol_mcp_design_v1/README.md)。

## 保留的历史记录

仓库曾包含多个按日期记录的阶段快照、案例验收和暂停说明。它们用于追溯当时的源码、环境和验收边界，不是当前项目状态，也不能作为当前平台、发布包或通用核心的验收声明。本 README 的[原始已发布版本（历史文档）](https://github.com/Everwalker/comsol-mcp/blob/e4daac8f35cadd6fd6776466ef2e964aef43a36f/README.md)保留原有日期快照；当前状态请以本页顶部链接为准。

## English

See the [current candidate and review status](docs/new_session_continuation_20261126/state/CURRENT.json) and [Host workflow](docs/host-workflow.md). Match development builds by source commit and wheel SHA-256. The artifact records below describe historical snapshots.

`comsol-mcp` is a general MCP service connecting an AI host to COMSOL Multiphysics. It exposes managed project, session, model, job, result, and artifact workflows, while retaining a path for connecting to an existing COMSOL Server that Desktop can view. Work is driven by task inputs and project-level code, not a fixed set of scientific examples. Availability depends on COMSOL, its license, supported APIs, platform, and explicit authorization; returned values do not certify physical correctness.

## Current Status & Scope (`v0.2.0`)

The universal core has passed scoped independent review (**`UNIVERSAL_CORE_VERIFIED_SCOPED`**), and **`v0.2.0`** further resolves W20 `validate.expressions` / `validate.boundary_conditions` false-pass defects, `docs_examples` filtering parity, `code.*` envelope identity conflict checks, and completes **275/275** catalog-action regression mappings (exposing **116** tool names in the default `full` profile).

- **Verified native targets**: Windows x64 with COMSOL `6.3.0.290` / `6.4.0.293`, and macOS ARM64 with COMSOL `6.4.0.293`.
- **Scoped boundaries**: Physical validation and domain science cases (W22/W23/W24) remain `UNVERIFIED`. Desktop handoff covers explicit Save As, clean close, and same-version managed reopen only (not arbitrary active-window takeover or OS-level refusal). Windows SCM background service, cross-version migration, and Intel Mac / Mac 6.3 are outside this scoped approval.
- **Entrypoints**: See [Acceptance Index](docs/new_session_continuation_20261126/evidence/20261216/ACCEPTANCE.md), [Offline Install & Recovery Guide](docs/new_session_continuation_20261216/evidence/20261216/START.md), [Host Workflow](docs/host-workflow.md), [Current Task Ledger](docs/new_session_continuation_20261126/state/CURRENT.json), and [Independent Review](docs/universal_mcp_execution/state/REVIEW.json). Historical `0.1.16` artifact records below remain dated snapshots only.

The current work branch continues from the fixed `cd2c9cdc` baseline and includes later unfinished changes; use the development branch HEAD for the current source revision, and consult the [master goal](docs/new_session_continuation_20261126/MASTER_GOAL.md) and its sole writable [current ledger](docs/new_session_continuation_20261126/state/CURRENT.json). The [older progress record](PROGRESS.md) preserves dated conclusions for their respective candidates. The historical **0.1.16** artifacts correspond to the earlier `660eda98` source snapshot. The [artifact evidence](docs/universal_mcp_execution/evidence/coherent-016-distribution-bytes-20261029.json) verifies the bytes and metadata of the application wheel, offline bundles for three architectures, and a separately assembled source archive. The archives remain private; source and compact evidence are public. The [Mac ARM64 runtime evidence](docs/universal_mcp_execution/evidence/public-mcp-0.1.16-macos-arm64-20261029.json) records one actual 0.1.16 offline installation and scoped public stdio MCP interactions, including 112 tool schemas; it does not establish execution of every tool. That run did not verify native COMSOL, licensing, or uninstall. The Windows 0.1.16 second-stage [transfer outcome is unknown](docs/universal_mcp_execution/evidence/windows-normal-016-stage2-transfer-unknown-20261031.json); normal installation and public MCP have not been run.

This page was updated after the artifacts were frozen. The existing 0.1.16 wheel description metadata and source archive README still incorrectly name 0.1.15 as the current candidate; see the [scoped evidence](docs/universal_mcp_execution/evidence/0.1.16-artifact-documentation-drift-20261031.json). The frozen artifacts are unchanged; a subsequent build needs to include this documentation correction.

The [0.1.11 distribution evidence](docs/universal_mcp_execution/evidence/distribution-0.1.11-20261027.json) and [Mac ARM64 installation and uninstall evidence](docs/universal_mcp_execution/evidence/mac-arm64-normal-lifecycle-0.1.11-20261027.json) apply to an older version and do not verify 0.1.16 uninstall. The 0.1.15 [Python runtime compatibility fix](docs/universal_mcp_execution/evidence/windows-bootstrap-empty-runtime-data-0.1.15-20261028.json) and [Mac software runtime evidence](docs/universal_mcp_execution/evidence/public-mcp-0.1.15-macos-arm64-20261028.json) remain historical records. Source and software checks do not replace runtime acceptance. Full native, T044, the complete matrix, and final acceptance have not passed. JDK 11 evidence is specific to one environment and does not certify arbitrary newer Java versions. See the linked progress, handoff, target matrix, and execution goal above.

Install the offline release built for the target OS and architecture. The macOS ARM64 command pattern is shown above; its lock file installs the application wheel together with dependencies from the bundle wheelhouse using `--no-index`, `--only-binary=:all:`, and `--require-hashes`. The 0.1.16 application-wheel and bundle hashes are in the artifact evidence linked above; actual normal installation is evidenced on macOS ARM64, while 0.1.16 uninstall and Windows installation remain unverified. Configure the MCP host to run the absolute path to the environment's entrypoint (`bin/comsol-mcp` on Unix-like systems or `Scripts\comsol-mcp.exe` on Windows) with an empty argument list. Set `COMSOL_ROOT`, a full JDK home in `COMSOL_JAVA_HOME` containing both `bin/java` and `bin/javac` (Windows `.exe` names), an existing authorized `COMSOL_PROJECT_ROOT`, and a private `COMSOL_SERVER_MCP_HOME` in the host process environment. JDK 11 is evidenced only in a specific environment; verify the target COMSOL version requirements. The host-configuration JSON above uses macOS/Unix paths and is not a shell command. The original dated README remains available at the immutable historical link above. After connecting, inspect the live operation schemas instead of relying on a stale tool list.

If trusted disk or memory resource configuration is enabled, include each legacy load operation you use (`model_load`, `load_visible_main_model`, or `load_current_main_model`) and its trusted estimate in the relevant configuration after upgrading. Missing entries cause the corresponding load to be refused before execution. With no resource configuration, existing behavior is retained. These are estimate-based capacity checks, not OS-enforced quotas.

The public read-only diagnostics are the control-scope operation ids `runtime.discover`, `runtime.inspect`, `runtime.doctor`, and `runtime.compatibility_report`. The tool list exposes no tools with these names (the only runtime-prefixed tool is `runtime_poc_v64`), so they cannot be called as tool names. Correct route: optionally but preferably read the schema with `operation_describe(operation_id)`, then submit `operation_id` and `arguments` through `operation_call` or `registry_call` (compatibility aliases of each other). Requirements: `runtime.discover` has no required argument and accepts optional `roots`, where every root must be an absolute path and missing or inaccessible roots are reported per root; `runtime.inspect` requires `runtime_id`; `runtime.doctor` has no required argument and accepts optional `runtime_id` and `checks`; `runtime.compatibility_report` requires `runtime_ids` and `requirements`. The missing-arguments receipt statement applies only to the tested requests that were submitted into dispatch accounting with a required field missing inside `arguments` (`runtime.compatibility_report` measured): they return `INVALID_REQUEST` with `safe_retry=false` and their `execution` accounting carries a `job_id`, which is not evidence that the request executed; control-preflight refusals (such as `CONTROL_REQUEST_NOT_SUBMITTED` for an invalid `COMSOL_SERVER_MCP_CONTROL_MODE`) carry only `request_id` and `idempotency_key` and no job id; tool-layer argument validation errors are a separate JSON-RPC error class outside this accounting. After installing or configuring, run `runtime.doctor`: it statically checks discovered installations, launchers, architecture, bundled Java, and the configured `COMSOL_ROOT` and `COMSOL_JAVA_HOME` (which must provide both `bin/java` and `bin/javac`), naming the offending variable and the fix when a value is wrong; when no installation is found it returns the scanned roots with per-root reasons. Doctor never starts COMSOL or checks out a license seat, and live license, port, and render checks require their own operations. These static checks are not native acceptance. Exit and shutdown ownership are separate layers: closing the Host front-end stdin ends only the front-end (MCP stdio transport) process itself; it neither stops the shared control daemon nor stops a started COMSOL Server; `server_disconnect` belongs to the legacy direct path (the managed backend refuses it with PERMISSION_DENIED) and only disconnects the MCP client from the COMSOL Server, shutting that server down only when `shutdown_server=true` and MCP started it, never ending the Host MCP transport process; on the managed path call `session.disconnect` first (arguments `project_id`, `session_id`, plus `retire_worker=true` when the Worker must be retired) and check the receipt for `state=DISCONNECTED`, `client_state=RETIRED`, `server_stopped=false`, and a `worker_retirement` birth-identity match with `status=RETIRED`; then call `session.stop` (arguments `project_id`, `session_id`, `authorization_ref`, validated against the project host_control authorization) and check `state=STOPPED`, `server_stopped=true`, and the `stop_evidence` fields (exit_confirmed, child_reaped, listener_absent, pid, returncode, birth); until the disconnect and retire states are reached, `session.stop` is refused with SESSION_CLIENT_NOT_RETIRED or WORKER_BINDING_UNKNOWN; `session.stop` only stops that session's MCP-managed Server, returns SERVER_OWNERSHIP_MISMATCH for a shared or user-owned Server, and does not stop the control daemon; the control daemon has no public stop entry in the tool list, so do not kill that process by hand.

`COMSOL_SERVER_MCP_CONTROL_MODE` selects local control behavior. When unset or set to `auto`, the existing automatic startup behavior applies. Set it to `attach-only` to require an already running local control service: the configured `COMSOL_SERVER_MCP_HOME/control-private` must already be private, owned by the current user and not a symlink, and its existing endpoint must pass the authenticated health preflight. This mode does not create or repair that directory, inspect a PID, or start a daemon; invalid values, including an empty string, fail before submission. If `COMSOL_SERVER_MCP_SCM_ENDPOINT_CONFIG` is present, its existing Windows SCM selection takes precedence even when the value is blank or malformed. These checks are preflight checks, not proof of Windows ACLs or Windows runtime behavior. A failure after submission remains an unknown execution state and is not retried.

For a normal task, describe an operation before calling it; inspect runtime availability; create and inspect an authorized project; start or connect a managed session; then create/load/adopt a model and carry forward the returned model identity and revision. Use domain operations where they fit, and inspect public API metadata before other API calls. Put new Java under the authorized project, inspect its entrypoint contract, compile it, and execute it against the explicitly bound model. Read back results for the intended solution, render and store requested outputs under the project, and save the model with an explicit destination and overwrite policy. On timeout or interruption, reconcile the original job and session before considering any new request. An unknown result must not be replayed as a new solve. Native recovery remains subject to the documented state and evidence; some recorded outcomes are still `UNKNOWN` or `PARTIAL_UNRESOLVED`.

For the current dataset_binding response fields, full-model tag-list exposure, and project_write requirement, see the [dataset binding response note](docs/result-dataset-binding-contract.md).

For an existing `.mph`, first call `artifact.register` with `role="model"` and `classification="project_local"`. Put the returned `project_id` and `session_id` in outer `execution` so registration uses the intended session's granted `project_write` permission; do not guess a default session. The current schema also requires body `project_id` and `idempotency_key`, exactly matching their outer values. Use the `operation_call` example above with every placeholder replaced. Keep successful registration's `data.artifact_id`, `data.sha256` and `data.size`, then make a new `model.load` request with that artifact id and the same project/session. Successful `model.save` still uses `size_bytes`. An existing digest registration cannot be reclassified or rebound by re-registering it: preserve the old record, check the actual schema and original job on error, and do not edit state by hand.
