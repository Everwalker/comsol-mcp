# v0.3.0 LAN · Mac → Windows

v0.3.0 增加 Windows COMSOL v2027 受管运行支持。Mac 通过 SSH stdio 调用 Windows 控制服务和 Java Worker，无需预开桌面或注册官方 MCP。保留本机 `comsol`，另设 `comsol_lan`。服务运行在 SSH 后台会话，无法据此确认交互桌面可见。需要在交互式 Windows 桌面上另行验证 GUI 操作。

## 首次部署

使用同一批次的两个离线 ZIP。分别在 Mac 和 Windows 计算摘要，逐字核对可信 `SHA256SUMS.txt` 中对应文件的 SHA-256。记录缺失或不符就停止。

```sh
shasum -a 256 comsol-mcp-v0.3.0-macos-arm64-offline.zip
```

```powershell
Get-FileHash .\comsol-mcp-v0.3.0-win-amd64-offline.zip -Algorithm SHA256
```

Windows x64 使用已有 SSH 公钥账户，确认私有父目录 ACL、可用磁盘和内存、允许远程使用的许可、对应的 Java 工具链和至少一个 COMSOL 版本。以该账户在新目录解压安装，逐步执行，出错即停。下例同时选择 6.4 和 2027。

```powershell
py -3.12 -V
Expand-Archive .\comsol-mcp-v0.3.0-win-amd64-offline.zip -DestinationPath .\cm30-bundle
Set-Location .\cm30-bundle
$roots = @(Get-ChildItem -Directory "$env:ProgramFiles\COMSOL\COMSOLv2027\Multiphysics*" |
    Where-Object { Test-Path -LiteralPath "$($_.FullName)\bin\win64\comsolmphserver.exe" })
if ($roots.Count -ne 1) { throw 'Select exactly one verified v2027 installation root.' }
.\examples\lan\install.ps1 -Root "$env:LOCALAPPDATA\cm30" -Jdk "$env:USERPROFILE\jdk11" -Comsol2027 $roots[0].FullName
```

- 只用 2027 时，提供 `-Comsol2027`，省略 `-Jdk` 和旧版本路径。选择含 `bin\win64\comsolmphserver.exe`、`readme.txt` 和 `apiplugins` 的实际根目录，重复安装时可能是 `Multiphysics_copy1`。默认取该目录的 `java\win64\jre`，需包含 Java 21 和 javac。可用 `-Jdk2027` 指定独立 JDK 21。
- 仅用旧版本时，提供 `-Jdk` 指向完整 JDK 11，省略 `-Comsol2027`。6.3 和 6.4 默认查找标准安装目录，可传入 `-Comsol63`、`-Comsol64` 更换路径，传入空字符串跳过相应版本。
- Root 必须不存在，使用短盘符绝对路径，每级只用英文字母、数字、下划线、连字符。核对 `lan.json` 的 `jdks` 和 `installations`，以及每版独立的项目和运行目录，如 `p2027` 和 `r2027`。旧配置的 `jdk` 只适用于 63 和 64。状态检查失败时排查安装路径、实际版本、账户、ACL、Python x64、java、javac 和 comsolmphserver.exe，保留失败目录，在新目录重试。

安装器会检查或初始化当前用户的标准 `.comsol-mcp\locks`，各版本共用端点互斥。现存目录权限不合格时停止，请单独核对所有者。遇到旧版临时锁，先检查是否仍有旧服务、Worker 或客户端正在运行。无法确认时停止。确认旧版已停用并禁止同时运行后，可在新目录安装时加 `-PrivateTemp`。该选项使用私有临时目录，逐项只读核实原有标准锁文件并记录清单摘要，连接前重新核对原清单及占用。发现新增、变动、被占用或不明条目时拒绝连接。保留旧目录，不删除旧锁。

Mac Apple Silicon 只需 Python 3.12、OpenSSH 和客户端包。使用新目录安装，已有同批次环境可复用。

```sh
base="$HOME/.local/share/comsol-mcp/v0.3.0"
mkdir -p "$base"
unzip -q comsol-mcp-v0.3.0-macos-arm64-offline.zip -d "$base/bundle"
python3.12 -m venv "$base/.venv"
"$base/.venv/bin/python" -m pip install --no-index --only-binary=:all: --require-hashes --find-links "$base/bundle/wheelhouse" -r "$base/bundle/locks/requirements.lock"
"$base/.venv/bin/python" -m pip check
```

## 连接和客户端

在本机 SSH 配置中准备别名 `comsol-win`，经独立可信渠道核验主机密钥并预置 known_hosts。确认客户端运行账户能非交互使用密钥。入口强制严格校验、BatchMode，关闭代理转发和端口转发。密钥变化、认证失败或超时应核对目标、账户和 SSH 服务，禁止跳过校验或回退本机。保持 RPC、Worker 和受管 mphserver 私有，不开放额外 LAN 端口。远程 shell 启动脚本不得向 stdout 打印欢迎信息。

在 Mac 的同一终端执行，替换示例账户和别名。6.3 使用 `63`，6.4 使用 `64`，v2027 使用 `2027`。下例选用 2027，四个配置模板保留 6.4。

```sh
lan() {
  "$base/.venv/bin/comsol-mcp-lan" --host comsol-win --root 'C:\Users\Demo\AppData\Local\cm30' --version 2027 "$@"
}
lan status
lan start
lan status
```

冷态预期 STOPPED，启动后检查 READY、version、pid、birth、code 和 active_jobs。重复 start 应保持同一身份。stdio 也会确保 daemon 就绪，再以 attach-only 接入。让客户端管理 stdio 的 stdin/stdout。

将下列片段合并到相应配置，保留其他服务。替换 Mac 可执行文件绝对路径、SSH 别名、Windows Root 和版本。不要把密钥或令牌写入示例。

- [Codex TOML](../examples/lan/codex.toml) 合并到 config.toml。
- [Claude Desktop JSON](../examples/lan/claude.json) 和 [Antigravity JSON](../examples/lan/antigravity.json) 分别合并到各自 MCP 配置的 mcpServers。
- [Hermes JSON](../examples/lan/hermes.json) 使用 YAML 兼容的 JSON 表示。将 comsol_lan 对象作为当前 profile 的 config.yaml 中 mcp_servers 下的条目。

在各自虚拟环境中用 `python -m pip show comsol-mcp` 核对版本 0.3.0。重载客户端，选中 comsol_lan，检查 `server_info` 的控制服务身份和工具清单。用 `operation_describe` 核对输入，再通过 `operation_call` 调用。

## 会话、文件和关停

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
4. 确认无未保存修改和未决任务，调用 `session.disconnect(retire_worker=true)`。仅对本任务归属已核实的专用实例调用 `session.stop` 并传入有效 authorization_ref。确认 exit_confirmed、child_reaped、listener_absent 和其他实例未受影响。关闭前端后执行 `lan stop`、`lan status`，核对 daemon 退出、STOPPED 和无孤儿进程。SSH 断开本身不证明关停。重启复核时检查新进程身份，同版重开保存文件并读回参数和结果。

## v2027 官方 MCP 的使用边界

本版通过受管 Java Worker 连接专用 mphserver。无需向项目提供官方 MCP 的登录凭据，也不需要开放 HTTP 或对外监听。选择版本后用 `runtime.discover` 指定该版本的真实根目录，核对构建号，连接后检查 `remote_engine_version`。避免把其他版本发现的 runtime_id 用于当前连接。保留原文件，用新副本试验跨版本加载。

Build 305 隔离试验中，已连接 Java API 客户端仍无法满足官方 `java-shell` 对 Multiphysics 客户端的要求。官方停算请求得到回执后，测试求解仍正常完成。v0.3.0 不将这些请求作为取消或关机依据。若单独使用[官方 MCP](https://www.comsol.com/support/learning-center/article/setting-up-the-comsol-mcp-server-to-integrate-ai-agents-168382)，请使用独立实例和模型副本，禁止两套客户端同时写同一受管模型。

## 异常和回滚

- 提交前持久记录请求身份、幂等键、项目和会话，收到 job ID 后立即记录。仅明确未提交才重新提交。断线、超时、取消请求或回执丢失时先查同一目标的 status，重连 stdio，用 `job.status`、`job.reconcile` 和 `session.recover` 核对原任务、模型和结果。取消须确认终态。UNKNOWN 时保留现场，禁止重放求解和写入。
- 端口冲突时确认监听者，保留原服务，另选可用回环端口。失效连接先核对进程身份。LAN_DAEMON_BUSY 时排查在途请求、任务、连接和句柄，完成正常关停后再试。LAN_DAEMON_MISMATCH 或 LAN_DAEMON_EXIT_UNKNOWN 时核对原包、Root、版本、PID 和出生时间，独立核查进程和监听。不要删除端点、强杀或按进程名清理。
- 升级前暂停提交，完成对账和关停，备份客户端条目、项目、配置和运行记录。保留旧环境，在全新 Mac 目录和 Windows Root 并行安装，切换 comsol_lan 的 command 和参数，用项目副本验证。失败时先安全停用新实例，保留新增数据和日志，恢复旧条目及原目录，重载后复核 status、版本和项目。首次安装无旧版本时只移除新增条目。不要混用运行库或覆盖原项目，身份未明时暂停切换。
