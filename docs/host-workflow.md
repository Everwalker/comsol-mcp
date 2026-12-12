# 从 Host 发现工具并跟踪一次求解

先读取同一连接的 `initialize`、完整 `tools/list`、`registry_manifest` 和 `session_health`。按下表选择 Host 启动时的 `COMSOL_MCP_TOOL_PROFILE`。直连工具数随候选变化，调用前核对名字和参数。变更 profile 需要重启该 Host 的 MCP 进程。

| profile | 本轮直连清单基准 | 调用示例 |
| --- | ---: | --- |
| full | 116 | `operation_describe`、`get_parameters`、`job_status` |
| domain | 54 | `get_parameters`、`job_wait` |
| expert | 23 | `registry_manifest`、`session_health`、`operation_call` |

`registry_manifest` 的 `profile` 过滤逻辑操作清单，`publication_profile` 表示实际发布的直连工具集合。三种 profile 都可先调用 `operation_describe({"operation_id":"study.run"})`，再用 `operation_call` 访问当前可执行且已获授权的操作。专家操作也走这个入口。读取 `effect` 时同时检查 `domain_effect`，后者标明领域执行路径的分类。当前 `study.sweep_manage` 走 COMPUTE，`validate.solution` 走 READ。

## 核对已安装服务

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
