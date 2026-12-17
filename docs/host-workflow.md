# 从 Host 发现工具并跟踪一次求解

先读取同一连接的 `initialize`、完整 `tools/list`、`registry_manifest` 和 `session_health`。按下表选择 Host 启动时的 `COMSOL_MCP_TOOL_PROFILE`。直连工具数随候选变化，调用前核对名字和参数。变更 profile 需要重启该 Host 的 MCP 进程。

| profile | 本轮直连清单基准 | 调用示例 |
| --- | ---: | --- |
| full | 116 | `operation_describe`、`get_parameters`、`job_status` |
| domain | 54 | `get_parameters`、`job_wait` |
| expert | 23 | `registry_manifest`、`session_health`、`operation_call` |

`registry_manifest` 的 `profile` 过滤逻辑操作清单，`publication_profile` 表示实际发布的直连工具集合。三种 profile 都可先调用 `operation_describe({"operation_id":"study.run"})`，再用 `operation_call` 访问当前可执行且已获授权的操作。专家操作也走这个入口。读取 `effect` 时同时检查 `domain_effect`，后者标明领域执行路径的分类。当前 `study.sweep_manage` 走 COMPUTE，`validate.solution` 走 READ。

## 核对已安装服务

按 [v0.2.0 安装指南](new_session_continuation_20261126/evidence/20261216/START.md)核对 ZIP。下方 WHEEL 指向 `comsol_mcp-0.2.0-py3-none-any.whl`，SHA256 使用 wheel 摘要 `37e97a891421e3728d030a174d31c07bbeeb117b380ab817fb7d641426cfe02d`。Mac ARM64 已验证安装，实装代码摘要为 `8e68d6d506dd42a8bfe96b2fd470bc0ca6086428866b8f31d73bc3818b07c831`。Windows x64 目标机安装待验证。

在对应源码检出中，使用可信构建清单中的摘要和同一个 Host 的私有 JSON 回执。示例使用 macOS，Windows 回执请设 `--host-os windows`。目录和 SHA-256 用本次候选的实际值替换。

```sh
python tools/verify_wheel_install.py identity \
  --wheel "$WHEEL" --wheel-sha256 "$SHA256" --host-os posix --profile full \
  --initialize "$H/initialize.json" --tools-list "$H/tools-list.json" \
  --registry-manifest "$H/registry-manifest.json" --session-health "$H/session-health.json"
```

退出码 0 表示包代码身份和工具名匹配，1 表示冲突，2 表示证据不足。版本号、工具数量和离线匹配都无法证明引擎在线或模型正确。保留原始回执在本机，勿公开项目路径、端点或授权信息。

### 区分默认连接和项目会话

直连 `session_health` 报告控制服务代码身份和默认后端的缓存。默认后端的 `worker_connected` 为 false 时，独立项目会话仍可能处于 CONNECTED。通过 `operation_call` 分别调用 `session.health` 和 `session.inspect`，在 body 和外层传入同一项目与会话。核对 `live_context`、`runtime_live` 以及 `worker_binding.worker_instance_id` 与连接回执的一致性。缓存健康检查不主动探测 Worker，实际引擎版本以对应会话的 `session.connect` 和原生操作证据为准。

调用直连 `desktop_status` 时传入 `project_id`。系统权限可用仍需核对 `selector_profile`、`control_status` 和项目模型绑定。仅凭工具出现或窗口可见无法证明能选节点和截图。

## 在启动求解前核对工作目录

- 在 Windows 上为本次安装选用短的专属本地根目录，完整任务 ID 保留在记录中。除了启动器本身，COMSOL 自动生成的恢复文件也受路径长度限制。实测一套目录布局的恢复文件预算为 268 个 UTF-16 单元，超过 260（含结尾空字符），在创建服务器之前被拒绝。同一布局把根路径从 39 个单元缩短到 15 个后，预算降到 244。不同布局应按实际路径核算。
- 使用实际运行守护进程的普通用户预检私有临时目录和上级路径。Windows 上为该进程单独设置位于工作区外的 `TEMP` 和 `TMP`。暂存目录和文件应归运行用户所有，且只允许该用户、系统和管理员访问。目录创建成功仍需通过权限复核。不要对已有目录放宽权限。
- Windows 虚拟环境的启动器和实际 Python 进程可能拥有不同 PID。若需证明客户端连到了本轮守护进程，将 `session_health` 返回的控制 PID 与启动记录、父子关系、解释器路径、进程出生时间、用户、登录会话和专属控制目录共同核对。身份不明时保留现场。
- 在授权项目中确认 `model.save` 的目标父目录已经存在。新建输出建议使用 `{"destination":"data/result.mph","overwrite":false,"include_solution":true}`，前提是该项目下已有普通目录 `data`，目标文件尚不存在。父目录缺失会触发 `INVALID_DESTINATION`。同名文件冲突时不要自动开启覆盖。

重开验证应保存原模型和复制后文件的 SHA-256。用另一项目、会话和 Worker 注册及加载相同字节，读取已存解及其数据集，核实单位、采样坐标、解身份和数值。验证期间不得重算。PNG 的完整性、像素内容、同解归属和验收任务特有的分块要求应逐项记录。

若保存状态为 `UNKNOWN`，保留原会话、作业和操作标识，在原项目按权限调用 `job.status`、`job.reconcile` 和 `session.recover`。核对 `resolved_jobs`、`unresolved_items` 及模型修订证据。即使 Worker 已结束请求，保存结果仍可能未知。不要自动重放、覆盖目标或把未知标记成成功。

## 多模型和相机操作

为每个对象单独保存完整的 `model_ref` 及最新 `revision`。创建第二个模型后，操作第一个模型时仍使用第一个模型的引用。遇到 `REVISION_CONFLICT` 时先核实当前修订和目标状态。不要拿另一个模型的最新修订直接覆盖。

要更改根标签，可用 `node.label_set`，传入 `{"path":{"segments":[]},"label":"Sample A"}`。用同一模型的新修订调用 `api.invoke` 读回，参数为 `{"path":{"segments":[]},"method":"label","arguments":[],"declared_effect":"READ"}`。部分运行环境下，直接用通用接口写标签后无法证明返回的是同一个 Java 对象。若已返回 `UNKNOWN`，须保留原请求和现场，此时不要改用另一写入接口重试。

已有三维视图可通过 `plot.view_manage` 调整相机。下列内容仅为 `arguments`。将组件和视图替换为从目标模型读出的实际标签。

```json
{
  "action": "update",
  "path": {"segments": [
    {"collection": "component", "tag": "comp1"},
    {"collection": "view", "tag": "view1"}
  ]},
  "definition": {"camera": {"projection": "perspective", "zoomanglefull": 37}}
}
```

检查 `readback_match`、`camera` 和返回修订。出图时另行核对图组所用视图、数据集、解和参数。

## 预算、验证与导出

- 扫描、实验设计或有界优化可在 `definition` 中设置 `"retry_policy":{"max_retries":1}`。它只允许对派发前的只读作业或实验登记检查所遇到的 SQLite 忙、锁定错误再试一次。每次冲突均计入预算。查看 `attempt_history` 区分准入失败与已运行的算例。
- 用 `validate.solution` 的 `criteria.physical_rules` 列出所需规则。查看 `physical_rule_coverage` 中的 `NOT_COVERED` 与 `UNVERIFIED`。数值通过不能证明物理验证通过。
- 导出时核对每个成员的来源、修订、解及摘要。项目历史可以包含不同解。即使包内类别齐全，也需另行审阅可否公开及是否可迁移。已登记的 MPH 和本次自动保存的副本须通过格式检查，才允许包含已知产品名称清单，独立的许可文件和未识别的二进制输入会被拒绝。

## 最小调用顺序

下例给出传给 `operation_call` 的参数。尖括号标识须替换。每个操作生成新的请求 ID 和幂等键。描述中要求的 body 字段若同时放入外层 `execution`，两处值必须相同。项目创建、契约和策略更新可以只在 body 提供幂等键。冲突键会被拒绝。

```json
{
  "operation_id": "project.create",
  "arguments": {
    "label": "demo",
    "workspace": "demo",
    "policy": {"permissions": ["inspect", "project_write", "compute", "host_control"]},
    "idempotency_key": "<create-key>"
  },
  "execution": {"request_id": "<create-request>"}
}
```

1. 从创建回执的 `data.project` 读取项目身份。先用 `project.permissions` 确认实际授权，预先确认能停止本次专用会话。用 `runtime.discover` 获取安装对应的 `runtime_id`。
2. 依次调用 `session.start` 和 `session.connect`。两次都带项目、运行时和各自的幂等键。连接时使用启动回执里的 `session_id` 和 `endpoint` 的 host、port。把项目和已取得的会话身份放入外层。
3. 按 [README 的模型登记步骤](../README.md)加载已有可求解模型，或在新模型中完成建模。读取实际研究标签、最新 `execution.model_ref` 对象和整数 `execution.revision`。下例的 `std1` 只适用于确有该研究的模型。代码中的变量均取自上述回执或本次请求。

```js
const solve = {
  operation_id: "study.run",
  arguments: {study: {segments: [{collection: "study", tag: "std1"}]}},
  execution: {project_id, session_id, model_ref, expected_revision: revision,
              request_id, idempotency_key, rpc_timeout_s: 300}
}
```

4. 只提交一次。用返回的 `execution.job_id` 查询原作业。以下是只读等待请求，直连 `job_wait` 时去掉 `operation_id` 并把 `arguments` 展开到与 `execution` 同级。

```json
{
  "operation_id": "job.wait",
  "arguments": {"job_id": "<original-job-id>", "timeout_s": 60},
  "execution": {"project_id": "<returned-project-id>", "request_id": "<wait-request>"}
}
```

默认 RPC 预算可随等待延长至 300 秒，另外保留 5 秒传输余量。显式较短的 RPC 预算会缩短本次等待。收到 `wait_expired` 可继续查原作业。断连或执行状态未知时，用同项目的 `job.status` 查原 ID。没有可靠 ID 时保留原请求标识和运行现场，按恢复协议核销。不要重放求解、另起替代作业或推定已经停止。

5. 正常结束或确认失败且作业已终结后，保存所需结果。对本次专用会话依次执行 `session.disconnect`（`retire_worker: true`）和 `session.stop`。两次均带项目、会话及各自的幂等键，停止还要求 body 中有效的 `authorization_ref`。核对 Worker 退出和 `server_stopped`。缺授权或停止结果不明时保留现场。连接他人的已有 Server 不授予停止权。
