# v0.4.0 统一入口 comsol 使用与升级

[English](lan.en.md) · [下载 v0.4.0](https://github.com/Everwalker/comsol-mcp/releases/tag/v0.4.0) · [实测范围](v0.4.0-validation.md)

| 你要做什么 | 需要下载 | 部署顺序 |
| --- | --- | --- |
| Windows 本机使用 Codex 或 Hermes | Windows x64 ZIP | [安装 Windows](#windows)，再[接入客户端](#win-client)，跳过 SSH |
| Mac 控制 Windows，可同时本机计算 | 两个平台的 ZIP | [Windows](#windows) → [Mac](#mac) → [SSH](#ssh) → [客户端](#mac-client) |
| Mac 单机运行 6.4 | Mac ARM64 ZIP | [安装 Mac](#mac)，再用[单机入口](#mac-local) |

Mac 可在本机运行 6.4（`mac64`），也可经 SSH 调用 Windows 6.4（`win64`）和 2027（`win2027`）。Windows 客户端只访问本机这两个 Windows 节点。无需给 Windows 授予登录 Mac 的权限。两端新任务默认 `win2027`，目标不可用时不会自动切换。仅装 6.4 时请在统一入口启动参数末尾追加 `"--default", "mac64"` 或 `"--default", "win64"`，按所在平台选择。

- 交互式 2027 建模优先用 `native_session` 和官方 Java Shell，使用专用 Windows Desktop。SSH 后台启动不保证登录桌面可见。
- 6.4、持久作业、无人值守和文件交接使用受管工具。受管 Java Worker 连接 mphserver，无需预开 Desktop。两条路径的内存模型和会话独立，只通过已保存的副本交接，禁止同时写同一文件。

## 首次部署

从同一 Release 下载所需 ZIP 和 `SHA256SUMS.txt`。在下载目录运行对应命令，逐字核对同名文件的完整 SHA-256。记录缺失、命令失败或摘要不符时停止。不要用 GitHub 自动生成的 Source code ZIP 代替离线包。

离线指 Python 依赖可从压缩包安装。计算节点需要另外安装 COMSOL Multiphysics、适用模块和 Java 工具链，并确认许可适用于预期用途。双机使用需要网络连通。v0.4.0 的官方 MCP 接入针对 Windows 2027。

```sh
shasum -a 256 comsol-mcp-v0.4.0-macos-arm64-offline.zip
```

```powershell
Get-FileHash .\comsol-mcp-v0.4.0-win-amd64-offline.zip -Algorithm SHA256
```

<a id="windows"></a>

### Windows 安装

使用安装 COMSOL 的 Windows 账户打开 PowerShell。需要双机时，SSH 使用同一账户。先确认 64 位 CPython 3.12 和磁盘空间。安装根目录必须全新且位于私有父目录下。如果用户名含空格或非 ASCII 字符，请改用合规的短路径并检查访问权限。

```powershell
$ErrorActionPreference = "Stop"
py -3.12 -c "import sys,struct; print(sys.version, struct.calcsize('P')*8)"
Expand-Archive .\comsol-mcp-v0.4.0-win-amd64-offline.zip -DestinationPath .\cm40-bundle
Set-Location .\cm40-bundle
$root = "$env:LOCALAPPDATA\cm40"
$j11 = "$env:USERPROFILE\jdk11"
$c64 = "$env:ProgramFiles\COMSOL\COMSOL64\Multiphysics"
$c27 = "$env:ProgramFiles\COMSOL\COMSOLv2027\Multiphysics"
```

先按实际安装位置修改路径变量。特别检查 `$c27`。如果存在多个目录，选择含 `bin\win64\comsolmphserver.exe` 的有效安装。官方模式还需 `comsolmphclient.exe` 和 `comsolmcpserver.exe`。在同一窗口按需求**只执行下面的一条安装命令**。

```powershell
# 仅 2027
.\examples\lan\install.ps1 -Root $root -Comsol63 "" -Comsol64 "" -Comsol2027 $c27

# 仅 6.4
.\examples\lan\install.ps1 -Root $root -Comsol63 "" -Comsol64 $c64 -Jdk $j11

# 6.4 和 2027
.\examples\lan\install.ps1 -Root $root -Comsol63 "" -Comsol64 $c64 -Jdk $j11 -Comsol2027 $c27
```

安装脚本会建立虚拟环境和节点配置。确认每个已选版本的初始状态为 `STOPPED`，再检查实际版本和依赖。

```powershell
& "$root\venv\Scripts\python.exe" -m pip show comsol-mcp
& "$root\venv\Scripts\python.exe" -m pip check
```

- 只用 2027 时，提供 `-Comsol2027`，省略 `-Jdk` 和旧版本路径。选择含 `bin\win64\comsolmphserver.exe`、`readme.txt` 和 `apiplugins` 的实际根目录，重复安装时可能是 `Multiphysics_copy1`。默认取该目录的 `java\win64\jre`，需包含 Java 21 和 javac。可用 `-Jdk2027` 指定独立 JDK 21。
- 仅用旧版本时，提供 `-Jdk` 指向完整 JDK 11，省略 `-Comsol2027`。6.3 和 6.4 默认查找标准安装目录，可传入 `-Comsol63`、`-Comsol64` 更换路径，传入空字符串跳过相应版本。
- Root 必须不存在，使用短盘符绝对路径，每级只用英文字母、数字、下划线、连字符。核对 `lan.json` 的 `jdks` 和 `installations`，以及每版独立的项目和运行目录，如 `p2027` 和 `r2027`。旧配置的 `jdk` 只适用于 63 和 64。状态检查失败时排查安装路径、实际版本、账户、ACL、Python x64、java、javac 和 comsolmphserver.exe，保留失败目录，在新目录重试。

安装器会检查或初始化当前用户的标准 `.comsol-mcp\locks`，各版本共用端点互斥。现存目录权限不合格时停止，请单独核对所有者。遇到旧版临时锁，先检查是否仍有旧服务、Worker 或客户端正在运行。无法确认时停止。确认旧版已停用并禁止同时运行后，可在新目录安装时加 `-PrivateTemp`。该选项使用私有临时目录，逐项只读核实原有标准锁文件并记录清单摘要，连接前重新核对原清单及占用。发现新增、变动、被占用或不明条目时拒绝连接。保留旧目录，不删除旧锁。

<a id="mac"></a>

### Mac 安装

Mac Apple Silicon 使用 Python 3.12、OpenSSH 和独立的 v0.4.0 环境。本机计算另需 COMSOL 6.4 和完整 JDK 11。运行目录须放在强制执行所有权的本机文件系统。首次安装前确认下列目录尚不存在。

```sh
base="$HOME/.local/share/comsol-mcp/v0.4.0"
mkdir -p -m 700 "$base/projects" "$base/runtime"
unzip -q comsol-mcp-v0.4.0-macos-arm64-offline.zip -d "$base/bundle"
python3.12 -m venv "$base/.venv"
"$base/.venv/bin/python" -m pip install --no-index --only-binary=:all: --require-hashes --find-links "$base/bundle/wheelhouse" -r "$base/bundle/locks/requirements.lock"
"$base/.venv/bin/python" -m pip check
```

使用 `"$base/.venv/bin/python" -m pip show comsol-mcp` 检查版本为 0.4.0。两个系统均应通过 `pip check`。

<a id="mac-local"></a>

### Mac 单机 6.4

没有远程 Windows 主机时，使用[独立 Codex 配置](../examples/codex_config.macos.toml)。如使用其他客户端，在对应模板中把 command 设为 `/Users/Demo/.local/share/comsol-mcp/v0.4.0/.venv/bin/comsol-mcp`，参数设为空数组，保留四个本机目录变量并添加 `COMSOL_MCP_HOST_CONTROL = "1"`。按实际情况替换用户名与软件路径。单机模式没有目标路由和原生 2027 工具，不要传 compute_target。直接调用 server_info，然后通过 operation_call 执行 runtime.discover 和 runtime.doctor。

## 连接和客户端

<a id="ssh"></a>

### 仅双机需要的 SSH 配置

Windows 需要已启用的 OpenSSH Server 和获授权的密钥登录。先确认 Mac 能以安装 Windows 节点的账户登录。将下面示例合并进 Mac 的 `~/.ssh/config`，用真实主机名和 Windows 账户替换示例值。

```sshconfig
Host comsol-win
    HostName windows.example.org
    User Demo
    BatchMode yes
    StrictHostKeyChecking yes
    ForwardAgent no
    ClearAllForwardings yes
```

核对指纹后，用 `ssh -T comsol-win whoami` 验证免交互连接，输出应当是安装账户。无需给 Windows 账户授予登录 Mac 的权限。

请通过独立可信渠道核验主机密钥并预置 known_hosts。确认客户端运行账户能非交互使用密钥。入口强制严格校验、BatchMode，关闭代理转发和端口转发。密钥变化、认证失败或超时应核对目标、账户和 SSH 服务，禁止跳过校验或回退本机。保持 RPC、Worker 和受管 mphserver 私有，不开放额外 LAN 端口。远程 shell 启动脚本不得向 stdout 打印欢迎信息。

<a id="mac-client"></a>

### Mac 统一入口

Codex 默认使用 `~/.codex/config.toml`，Hermes 使用当前配置目录中的 `config.yaml`。先备份，保留其他服务，不要将整个文件覆盖成示例。

将下列片段合并到相应配置，保留其他服务。替换 Mac 可执行文件绝对路径、SSH 别名、Windows Root 和四个环境变量。不要把密钥或令牌写入示例。

- [Codex TOML](../examples/lan/codex.toml) 合并到 config.toml。
- [Claude Desktop JSON](../examples/lan/claude.json) 和 [Antigravity JSON](../examples/lan/antigravity.json) 分别合并到各自 MCP 配置的 mcpServers。
- [Hermes JSON](../examples/lan/hermes.json) 使用 YAML 兼容的 JSON 表示。将 comsol 对象作为当前 profile 的 config.yaml 中 mcp_servers 下的条目。

用模板替换原 `comsol` 条目，停用重复的 `comsol_lan` 注册。`Demo` 是占位账户，两端分别替换，使用绝对路径。`COMSOL_ROOT` 指向含版本与构建号的 `readme.txt` 所在目录，`COMSOL_JAVA_HOME` 下必须有可执行的 `bin/java` 和 `bin/javac`。`COMSOL_PROJECT_ROOT` 和 `COMSOL_SERVER_MCP_HOME` 分别用于项目和私有运行状态，目录须已存在且互不包含。

Mac 只用作远程入口时，可以省略 `COMSOL_ROOT` 和 `COMSOL_JAVA_HOME`，不要调用本机计算目标。保留 `COMSOL_PROJECT_ROOT` 用于传输，查询时用 `targets` 指定 Windows 节点。

<a id="win-client"></a>

### Windows 本机客户端

[下载 Windows Codex 模板](../examples/lan/windows/codex.toml) · [下载 Windows Hermes 模板](../examples/lan/windows/hermes.json)

Codex 默认配置文件是 `%USERPROFILE%\.codex\config.toml`，Hermes 请确认当前 profile 实际使用的 `config.yaml`。路径中的 `Demo` 须替换为 Windows 账户名。若修改了安装目录，替换整个解释器路径。

使用安装器创建的 `Root\venv\Scripts\python.exe`，将下例路径换为实际路径。默认从虚拟环境推导 Root，不需要 SSH 参数。Codex 的 config.toml 使用以下条目。

```toml
[mcp_servers.comsol]
startup_timeout_sec = 90
tool_timeout_sec = 360
command = "C:\\Users\\Demo\\AppData\\Local\\cm40\\venv\\Scripts\\python.exe"
args = ["-I", "-B", "-X", "utf8", "-m", "comsol_mcp.unified", "--actor", "codex"]
```

Hermes 当前 profile 的 config.yaml 可合并以下 JSON 对象。

```json
{
  "mcp_servers": {
    "comsol": {
      "connect_timeout": 90,
      "timeout": 360,
      "command": "C:\\Users\\Demo\\AppData\\Local\\cm40\\venv\\Scripts\\python.exe",
      "args": [
        "-I",
        "-B",
        "-X",
        "utf8",
        "-m",
        "comsol_mcp.unified",
        "--actor",
        "hermes"
      ]
    }
  }
}
```

<a id="first-run"></a>

### 首次检查与路由

使用新会话，先给 Agent 一条不改模型的任务。

> 请用 comsol 只检查 win2027。先调用 compute_overview 和 server_info，再通过 operation_call 调用 runtime.discover。核对目标安装路径及构建号，用找到的 runtime_id 做 runtime.doctor，告诉我是否为 PASS_STATIC。不要启动求解。

下面是 `operation_call` 的请求参数示例。仅安装 6.4 时请改用对应目标。发现结果可能列出多套安装，选择同一机器和版本的 `runtime_id`。

```json
{"compute_target":"win2027","operation_id":"runtime.discover","arguments":{}}
```

```json
{"compute_target":"win2027","operation_id":"runtime.doctor","arguments":{"runtime_id":"<上一步返回的 runtime_id>"}}
```

`PASS_STATIC` 仅证明静态条件满足。第一次真实计算时建议使用测试项目，从独立 6.4 或 2027 实例完成一轮启动、保存、重开与关停。

在两端分别用配置中的解释器运行 `python -m pip show comsol-mcp` 核对 0.4.0。重载客户端，检查 `comsol` 工具列表。调用 `compute_overview`，例如 `{"targets":["win2027"]}`，只检查已部署目标。此操作可能启动控制服务。核对 `server_info` 的目标和身份，`UNAVAILABLE` 时不能把未知任务数当作零。

受管调用在顶层传 `compute_target`，不要放进 `arguments`、`execution` 或 `model_ref`。例如 `server_info` 传 `{"compute_target":"win64"}`。同一连接中已知且唯一的句柄可自动定位。重连后、ID 未知或有歧义时显式指定原节点，取消、断开、停止也必须指定。目标与已知身份冲突时先核对原回执。用 `operation_describe` 核对参数，再用 `operation_call` 调用受管操作。

## 原生 2027 会话

原生 Java Shell 可以运行有副作用的代码。只使用可信代码，不要让其他客户端同时修改该会话的模型。启动会占用计算资源。可先用下列提示词验证官方接口。

> 请在 win2027 启动独立原生会话，记下实例 ID，读取官方说明。只在确认新建的空白模型上将参数 h 设为 17.25[mm]，回读 SI 数值并报告，预期为 0.01725。暂不关闭实例。

确认结果后，按下面第 3 步处理未保存内容。

1. 调用 `native_session`，传 `{"action":"start"}`。确认成功且为 `READY`，记录返回的 32 位小写十六进制 `instance_id`。Mac 模板共用 `mac` 身份，Windows 分用 `codex` 和 `hermes`。同一身份可能已有实例，先核实归属，遇到 `NOT_READY` 或已被占用时勿抢占或关停。冷启动可能需要一两分钟。仅在确定是自己刚创建的测试会话且没有其他客户端占用时，再次执行 start，核对返回的原 ID。
2. 在同一连接调用 `native_session`，传 `{"action":"status","instance_id":"<返回的ID>"}`。所有后续原生工具都带该 ID。先读 `native_get_agent_instructions`。按需用 `native_get_model_java_history` 查看重建代码，该操作会压缩模型历史。再给 `native_java_shell` 传 `code`。求解时可查 `native_get_solver_log`。`native_cancel_command` 和 `native_stop_command` 只请求中断，须另查求解终态。
3. 先另存并核验成果，确认无在途命令、归属无误且允许丢弃未保存修改，再调用 `native_session`，传 `{"action":"stop","instance_id":"<返回的ID>","discard":true}`。核对同一 ID 和 `STOPPED`。退出客户端只断开前端。重连后需显式 start 并比对原 ID，身份变化或结果未知时停止操作，勿重放写入或强关进程。

## 独立 LAN CLI

在 Mac 的同一终端执行，CLI 使用 `--root`，统一入口使用 `--win-root`，替换示例账户和别名。6.3 使用 `63`，6.4 使用 `64`，v2027 使用 `2027`。下例选用 2027，6.3 仅通过独立入口使用。

```sh
lan() {
  "$base/.venv/bin/comsol-mcp-lan" --host comsol-win --root 'C:\Users\Demo\AppData\Local\cm40' --version 2027 "$@"
}
lan status
lan start
lan status
```

冷态预期 STOPPED，启动后检查 READY、version、pid、birth、code 和 active_jobs。重复 start 应保持同一身份。stdio 也会确保 daemon 就绪，再以 attach-only 接入。让客户端管理 stdio 的 stdin/stdout。

## 受管会话、文件和关停

先用 `runtime.discover` 指定目标版本的安装根目录，核对构建号，连接后检查 `remote_engine_version`。不要跨版本复用 `runtime_id`。

首选由 `session.start` 创建专用实例，用返回的 endpoint、session_id 和 runtime_id 连接。要连接已存在的外部共享实例，须由 Windows 本地所有者预先同意，并使用该版本私有运行目录下独立的偏好目录启动共享实例。由所有者在对应 r63、r64 或 r2027 下提供私有 `shared.json`，仅含整型 pid、birth（进程创建时间 Unix 毫秒）、port 和字符串 preferences（该偏好目录的绝对路径）。使用唯一 IPv4 回环监听，传 `127.0.0.1`、实际端口和匹配的 runtime_id，不传 session_id。登录文件留在该目录内。连接前后核验身份，不允许对共享实例执行 session.stop。实例更换后须重新核对绑定。不要把登录文件或控制目录放进工程。

1. `project.create` 仅授予必要权限。专用实例用 `session.start`、`session.connect`，核验主机、版本、PID、出生时间、端口和归属。已有共享实例仅连接和断开。
2. 用 `model.create` 新建，或先上传再用 `artifact.register`（role=model，classification=project_local）和 `model.load` 加载。保存 model_ref 和 revision。传输两个方向均为 **LOCAL REMOTE**，远端从对应 p63、p64 或 p2027 下实际项目目录起算。以下示例假设项目目录为 demo，输入文件已存在，下载在保存并确认输出路径后执行。

```sh
lan put "./输入 模型.mph" "demo/输入 模型.mph"
lan get "./复核 模型.mph" "demo/结果 模型.mph"
shasum -a 256 "./复核 模型.mph"
```

使用非空普通文件、已有父目录和新目标名。远端只用正斜杠相对路径，拒绝越界、隐藏组件和覆盖。核对字节数及 SHA-256 与源文件一致。中断、摘要错误或上传回执丢失时先核查目标，可下载到新文件比对。未确认前不要覆盖、登记或重发。

3. 修改并读回参数，检查几何、材料、物理场、网格、研究、求解日志和数值结果，导出图片并另存模型。按预设判据和容差复核，单独记录物理验证状态。
4. 确认无未保存修改和未决任务，调用 `session.disconnect(retire_worker=true)`。仅对本任务归属已核实的专用实例调用 `session.stop` 并传入有效 authorization_ref。确认 exit_confirmed、child_reaped、listener_absent 和其他实例未受影响。关闭前端后，Windows 受管节点可从 Mac 执行 `lan stop`、`lan status`，核对 daemon 退出、STOPPED 和无孤儿进程。Mac 本机用模板中的四个环境变量和同一解释器执行 `python -I -B -m comsol_mcp._unified_nodes stop`，再以 `status` 复核。SSH 断开本身不证明关停。重启复核时检查新进程身份，同版重开保存文件并读回参数和结果。

### 从 Mac 发起项目复制

`project_transfer` 只在 Mac 入口提供，必须一端为 `mac64`，另一端为 Windows。两端使用各自项目根目录下的相对路径，扩展名一致，目标必须是新文件。例如经确认后传入以下参数。

```json
{"source":"mac64","destination":"win2027","source_path":"demo/input.mph","destination_path":"demo/input-copy.mph","allow_upgrade":true}
```

6.4 → 2027 的 `.mph` 必须显式确认升级，仅复制文件，加载和另存由目标版本完成。保留 6.4 原件。2027 → 6.4 的 `.mph` 被拒绝，可回传 CSV 或图片。6.4 两端可双向复制。核对摘要后在目标项目重新登记再加载。CLI 传输也不能转换模型版本。

## 诊断、升级和卸载

| 现象 | 先检查什么 |
| --- | --- |
| 工具重复、缺少 compute_overview | 确认启用了统一入口并停用旧 comsol_lan。独立单机入口没有此工具。打开新会话重新枚举 |
| TARGET_UNAVAILABLE 或 UNAVAILABLE | 对照目标检查安装路径、代码版本和 SSH 账户。不要重发刚才的写入 |
| TARGET_REQUIRED、TARGET_CONFLICT | 核对作业所属节点，在最外层传 compute_target，重连后不要复用其他节点的句柄 |
| Windows 安装或权限检查失败 | 检查路径字符、父目录权限、JDK 和历史锁。不要放宽权限或删除未知锁 |
| 原生会话冷启动超时 | 确认选择 Windows 2027，检查 Desktop、官方组件和客户端超时。先核实旧实例状态，避免启动重复任务 |



- 提交前持久记录请求身份、幂等键、项目和会话，收到 job ID 后立即记录。仅明确未提交才重新提交。断线、超时、取消请求或回执丢失时先查同一目标的 status，重连 stdio，用 `job.status`、`job.reconcile` 和 `session.recover` 核对原任务、模型和结果。取消须确认终态。UNKNOWN 时保留现场，禁止重放求解和写入。
- 端口冲突时确认监听者，保留原服务，另选可用回环端口。失效连接先核对进程身份。LAN_DAEMON_BUSY 时排查在途请求、任务、连接和句柄，完成正常关停后再试。LAN_DAEMON_MISMATCH 或 LAN_DAEMON_EXIT_UNKNOWN 时核对原包、Root、版本、PID 和出生时间，独立核查进程和监听。不要删除端点、强杀或按进程名清理。
- 升级前暂停提交，完成对账和关停，备份客户端条目、项目、配置和运行记录。保留旧环境，在全新 Mac 目录和 Windows Root 并行安装，切换 `comsol` 的 command、参数和环境变量，用项目副本验证。失败时先安全停用新实例，保留新增数据和日志，恢复旧条目及原目录，重载后复核 status、版本和项目。首次安装无旧版本时只移除新增条目。不要混用运行库或覆盖原项目，身份未明时暂停切换。

- 卸载时先安全关停并备份数据，再移除新增的 MCP 配置项。重载客户端确认后，仅移除确认不再使用的应用环境和解压目录。保留工程、运行记录和共享锁。
