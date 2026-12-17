# COMSOL MCP v0.2.0 离线安装与使用

选本机对应的一个 ZIP 即可。Windows 两版共用一个包，每次只选一个 COMSOL 版本，分开配置项目和运行目录。受管 API 可独立使用，无需打开 Desktop。

|平台|历史实测版本|离线包（仅本地交付）|
|---|---|---|
|Mac Apple 芯片|6.4.0.293|`macos_arm64/offline.zip`|
|Windows x64|6.3.0.290、6.4.0.293|`win_amd64/offline.zip`|

## 1　只校验所选平台

从可信交付渠道取得指南和对应 ZIP。进入含该 `offline.zip` 的目录，按平台计算 SHA-256，与下列对应值逐位比较，忽略字母大小写。无需另一平台包或完整清单。

**Mac**　`shasum -a 256 offline.zip`

```text
1fa021fb02afbae7e376a51ea1fc97d87dc154d6412c6c4f15dec1bee0c285d2
```

**Windows PowerShell**　`(Get-FileHash -Algorithm SHA256 -LiteralPath .\offline.zip).Hash`

```text
7eb5e2bbdb343448c5b6f85bd36996f471b3c2b4bba9b4cc52a0fe3cab633b20
```

将所选 ZIP 解压到全新空目录，进入含 README_OFFLINE_INSTALL.txt、wheelhouse 和 locks 的那层。Mac 用 `shasum -a 256 wheelhouse/comsol_mcp-0.2.0-py3-none-any.whl`，Windows 用 `Get-FileHash .\wheelhouse\comsol_mcp-0.2.0-py3-none-any.whl -Algorithm SHA256`。两包产品 wheel 均应为

```text
37e97a891421e3728d030a174d31c07bbeeb117b380ab817fb7d641426cfe02d
```

任一摘要不符即停。v0.2.0 获批源码提交为 `7e54879cf789a9c32a58ebb4b794dda30170326e`。Mac ARM64 已验证离线安装和 stdio 静态检查，Windows x64 安装待验证。

## 2　离线安装

自备同架构 CPython 3.12、有效 COMSOL 许可、匹配版本的完整 JDK（含 java 和 javac）及支持 stdio 的 MCP 客户端。按本机平台逐行执行，失败即停。末行只检查 Python 依赖。

**Mac 终端**
```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install --no-index --only-binary=:all: --find-links wheelhouse --require-hashes -r locks/requirements.lock
.venv/bin/python -m pip check
```

**Windows PowerShell**
```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --no-index --only-binary=:all: --find-links wheelhouse --require-hashes -r locks\requirements.lock
.\.venv\Scripts\python.exe -m pip check
```

## 3　新增客户端配置

保留原配置，合并以下示例中的 comsol-v020 条目。路径全部替换成实际绝对路径。项目根和本人私有运行根分别用新的空目录，与安装目录分开。仅在已有授权覆盖的专属实例使用此启停开关，开关本身不授予权限。

```json
{"mcpServers":{"comsol-v020":{"command":"/安装目录/.venv/bin/comsol-mcp","args":[],"env":{
  "COMSOL_ROOT":"/目标版本/Multiphysics",
  "COMSOL_JAVA_HOME":"/完整JDK根",
  "COMSOL_PROJECT_ROOT":"/新项目根",
  "COMSOL_SERVER_MCP_HOME":"/新私有运行根",
  "COMSOL_MCP_HOST_CONTROL":"1"
}}}}
```

Windows 将 command 改为 `"C:\\安装目录\\.venv\\Scripts\\comsol-mcp.exe"`，其他路径同样双写反斜杠。只读确认长路径可用，选短运行根，启动器和恢复文件全路径含结尾空字符不超过 260 个 UTF-16 单元。仅在该进程 env 中将 TEMP、TMP 指向工作区外的私有临时目录，不更改系统设置。

## 4　从一个陌生任务开始

先写清输入、允许的改动、要核对的量和停止条件。例如，收到一个陌生的同版 MPH 文件，可以把下面这段交给客户端。

> 只处理我指定的副本。先报告实际版本、现有参数及单位、组件和研究结构。请找出图纸中宽度对应的参数，说明依据。无法唯一对应时停下问我，不猜参数名。先不改值、不求解，只另存到新文件，再从新文件读回并列出差异。

这类任务通过客户端组合已有操作即可，无需修改服务端。参数读回一致只能说明这次保存保留了所核对的数据。即使宽度与图纸一致，也没有验证几何关联、材料、边界条件或计算结果的物理正确性。

先用 `operation_describe(operation_id)` 查每步参数，再用 `operation_call` 提交 operation_id 和 arguments。每个新操作使用新的 request_id 和 idempotency_key，arguments 与外层 execution 的同名身份字段必须一致。保存每步回执，遇错转第 5 节。

**桌面交接才需要的准备**　先在相同版本的 Desktop 中明确另存到新文件，确认保存完成并正常关闭。保留原件和新件，核对新件与独立副本的 SHA-256 和字节数一致。以下第 3 步只加载这个副本，对照桌面实际改值及单位，刷新后复核参数和结构，然后跳过第 4 步。受管模型的 dirty=false 无法证明桌面先前的修改状态，窗口标题也无法证明模型绑定。

1. 用 `runtime.discover` 找到目标版本，以对应 runtime_id 做 `runtime.doctor`。配置异常就停。静态诊断不检查实际许可席位。
2. 用 `project.create` 建独立项目，指定 label、项目根下的新 workspace 和 policy.permissions（inspect、project_write、host_control）。用 `project.inspect` 核实项目和权限。用返回的 project_id 和目标 runtime_id 调用 `session.start`，再用原 session_id、runtime_id 和返回的 endpoint 调用 `session.connect`。只连接本次专属实例。
3. **登记与回读**。有可信同版模型时，仅将获准的独立副本放入项目工作区。用 `artifact.register` 登记相对 path，指定 role=model、classification=project_local，外层 execution 带 project_id 和 session_id。用返回的 artifact_id 调用 `model.load`。记录版本、参数和结构。仅在另行练习时可用 `model.create` 创建空模型练习保存，不能代替指定文件。
4. **受管另存**。绑定返回的 model_ref 和最新 expected_revision，用 `model.save` 指定尚不存在的 destination=first.mph、overwrite=false。确认 WRITTEN、size_bytes 大于零。按上一步登记新件，核对 sha256 和 size（应等于保存的 size_bytes）。在同项目同会话用新 artifact_id 重开，核对文件摘要、版本、参数和结构。重开后使用新引用和修订，正式指纹可能变化。
5. 按下一节退出。只报告相对路径、摘要、修订和操作结果，保留原件。

## 5　退出和恢复

- **正常退出**　确认没有在途或未决作业。带原 project_id、session_id 调用 `session.disconnect`，设 retire_worker=true。核对 DISCONNECTED、client_state=RETIRED、worker_retirement 身份匹配且状态 RETIRED、server_stopped=false。再带相同身份和既有有效 authorization_ref 调用 `session.stop`，核对 STOPPED、server_stopped=true 及 stop_evidence 中 exit_confirmed、child_reaped、listener_absent 均为真。仅停本次受管自有实例。关闭 stdio 不会停服，勿手动结束控制守护进程。
- **拒绝、超时、断连或 UNKNOWN**　停止后续写入，保留原目录、身份和回执。若已收到作业标识，按原 job_id 查 `job.status`，按需用 `job.reconcile` 核对，仅在满足操作前提时以原会话做 `session.recover`，重新核实模型身份、版本与修订。结果不明时不重放、不覆盖、不强退、不另开替代会话。没有作业标识时不要编造。权限拒绝后先核实项目范围，勿自行扩大权限。若已断开但停止未确认，保留 UNKNOWN，先核实原实例状态和归属，勿重复启动或盲目重发停止请求。
- **回退**　确认专属实例退出后停用新增客户端条目，恢复原配置。保留项目、运行目录和未决记录，勿覆盖旧环境。

## 6　历史读回结果与适用边界

表中三个目标都曾用同版旧 API 保存件的独立副本，完成受管登记、加载、另存新件及重开，核对版本、参数和结构后退出。

Mac Apple 芯片 6.4.0.293、Windows x64 6.3.0.290 和 6.4.0.293 也都完成了桌面明确另存、正常关闭及同版受管回读新件副本。Windows 桌面是否已修改、保存后是否恢复为未修改状态，依据操作行为和文件核对推定，内部脏态标志未知。正式指纹由原机驱动复算，本地未独立复算。

这两条路径均未重新求解。不能据此推断跨版本兼容、任意桌面接管、所有外部依赖都已随文件保存或物理结果正确。
