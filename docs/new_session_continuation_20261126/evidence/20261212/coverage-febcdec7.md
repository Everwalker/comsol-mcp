# febcdec7 软件证据联结索引：275 个动作 / 427 条原子断言

本索引把逐条内部复核过的软件行为回执与其公开源码定位记录在同一张表里。公开材料用于按固定提交定位源码、阅读分级与限定，并允许任何人重跑公开测试；历史执行回执本身（分片 XML、逐实例身份、逐文件摘要及其联结）保存在私有工作区，仅在授权范围内可复核，本文不是供公众独立复算历史批次通过状态的通道。所有源码位置都固定在下述提交；分级、判定与限定沿用此前各批复核的原始结论，未作更改，也未新增任何通过声明。

## 1. 版本锚点与适用范围

- 源码提交 `febcdec714af31ed0ffa6a0fd7335c5a33a47746`（树 `d07b8308ea97cd28cc82ed81e6cca2d4139cadb0`），仓库 `Everwalker/comsol-mcp`。
- 正文源码定位的测试用例写作 `tests/<文件>:<行>`；完整链接为 `https://github.com/Everwalker/comsol-mcp/blob/febcdec714af31ed0ffa6a0fd7335c5a33a47746/<路径>#L<行>`。
- 备注中的处理函数位置写作 `_<模块>.py:<行>`，一律指同一提交下 `comsol_mcp/` 目录中的同名文件，链接时补全为 `comsol_mcp/_<模块>.py` 并套用同一链接格式。
- 13 条专项的原条件位置为设计文档行区间，写作 `docs/comsol_mcp_design_v1/03_ACCEPTANCE.md:<起>–<止>`，对应链接锚点为 `#L<起>-L<止>`；逐行链接见 5.8 节。三类定位均已在本地固定版本逐条核对可取。
- §1–§8 的行为证据只来自该候选的交付套件 A 批（正常批与慢批共 222 个分片）；§9 的补充软件复核属后续候选范围，其归属与边界自见 §9。本次离线复算：20,279 个用例节点，其中 315 个带跳过标记；带失败、错误或跳过标记的节点一律不作为证据。该计数为基于私有分片的内部复核统计，公开材料无法单独复算。
- 账本状态未改动：275 个动作在账本中仍为 `UNVERIFIED`，60 个原测试与 427 条断言仍为 `NOT_RUN`，这些是生成器固定的静态初始值。本索引登记的是可按源码定位的软件行为下限，不构成原生、实机、桌面或产品通过。
- 初版（§1–§8）不含后续候选 `67a08814` 及其账本头；§9 的三动作软件补验单独绑定 `67a08814` 与账本头 `50773738`，归属与边界以 §9 范围条为准。各版本证据分别保留、不相互冒充。

## 2. 定位与分级方法

- 私有分片指针（正常批/慢批 + 分片号 + 该分片内第 N 个用例）逐条解析到上述提交中测试源码的定义行（用例记录的 file 与 line 加一，遇装饰器核到同一定义）。私有指针与逐文件摘要保存在私有工作区，不随本文发布。
- 原文个别行的限定文字里曾出现“分片字母+编号”形式的私有指针，标记当时未联结的跳过回执；本发布版已把该指针掩去，改为不带编号的描述，其仅作背景说明、不构成本文正向证据的限定保持不变。
- 分级含义：`linked` 为首批 115 个动作，逐行核对过调用对象与结果断言，保留当时的分组与实际行为限定；`direct` 直接检查原要求的行为或断言条件；`partial` 只覆盖原条件的一部分或场景不同；`artifact` 只核证据内容本身；`unverified` 指初版（§1–§8）当时未找到可定位且已联结的通过回执，属当时的联结状态判定，不是交付套件未执行的结论，三动作的联结勘误见 §9，其余 unverified 行的 A 批联结状态未复核；`specialized` 为 13 条专项案例判据，另行单列。
- † 表示该动作在静态账本登记的 regression_tests 与本行证据位置没有交集（共 41 个，其中 5 个完全无静态引用），不代表该行为未发生。
- 默认边界：模型、引擎、许可与 Java 端点使用测试替身；部分测试另用真实临时文件、SQLite 或 stdio。拒绝分支只支持该保护行为本身。

## 3. 汇总

| 类别 | linked | direct | partial | artifact | unverified | specialized | 合计 |
|---|---:|---:|---:|---:|---:|---:|---:|
| 动作 | 115 | 156 | 1 | 0 | 3 | 0 | 275 |
| 断言 | 0 | 89 | 202 | 71 | 52 | 13 | 427 |

## 4. 动作（275）

### 4.1 首批 115 个（linked，保留分组与实际行为限定）

| 动作 | 源码定位（febcdec7） | 调用与实际检查 |
|---|---|---|
| `function.validate`† | `tests/test_g3_definition_validation.py:553` | 直调 `function_validate`，跳变 100 触发 VALIDATION_FAILED，全局连续性仍 UNVERIFIED。<br>处理函数位于 `_g3_definition_validation.py:165`。 |
| `selection.rebind`† | `tests/test_g3_definition_validation.py:625` `tests/test_g3_definition_validation.py:660` | 直调 `selection_rebind` 后读回实体 8、9。过期几何或错误类型时 setter 零次。未主张跨修订编号稳定。<br>处理函数位于 `_g3_definition_validation.py:1038`。 |
| `definition.mapping_validate`† | `tests/test_g3_definition_validation.py:241` | 直调 `definition_mapping_validate`，替代采样端核 spatial、m 和解绑定。采样符合，网格覆盖无证，总体 PARTIAL_UNVERIFIED。<br>处理函数位于 `_g3_definition_validation.py:825`。 |
| `geometry.repair`† | `tests/test_g3_model_domains.py:224` `tests/test_g3_model_domains.py:246` | 直调 `geometry_repair`，自有分支只构建一次，读回容差 0.02。创建后读回不符保留 UNKNOWN、部分修改、不可安全重试。<br>处理函数位于 `_g3_model_domains.py:389`。 |
| `mesh.export`† | `tests/test_g3_model_domains.py:463` | 直调 `mesh_export`，临时输出非空，网格未完成时在写前拒绝。<br>处理函数位于 `_g3_model_domains.py:958`。 |
| `runtime.discover` `runtime.inspect` | `tests/test_runtime_installation.py:165` | 控制分发核临时安装根和版本 6.4.0，未启动引擎或签出许可。该例对 doctor 的注册断言不计。 |
| `runtime.license_inspect`† `runtime.capabilities`† | `tests/test_g3_runtime.py:296` `tests/test_g3_runtime.py:318` `tests/test_g3_runtime.py:396` `tests/test_g3_c05_license_marshalling.py:220` `tests/test_g3_c05_license_marshalling.py:229` | 替身产品逐项真假、探测不可用报 BLOCKED_LICENSE，刷新时保留参数和绑定的运行时。 |
| `registry.describe`† `docs.index` `docs.search` | `tests/test_mcp_gateway.py:270` `tests/test_g3_r06_docs_query.py:53` | 真实 stdio，控制客户端替换。实际调用描述函数、校验、合成索引和查询，区分 NOT_FOUND、UNAVAILABLE 和错参。 |
| `registry.manifest`† | `tests/test_w26_release_negative_controls.py:91` | 调用清单函数比对三种 profile 的静态回退和动态开关。仅此清单行为。 |
| `registry.call`† `session.list` `session.inspect` `session.health` `session.connect` | `tests/test_control_daemon_sessions.py:153` `tests/test_control_daemon_sessions.py:197` `tests/test_control_daemon_sessions.py:5763` `tests/test_model_catalog_adapters.py:86` | 直调与 registry_call 包装列表一致，健康度 CACHED、无 worker RPC。异项目和活跃时再连拒绝，注入连接超时后保留 UNKNOWN，同键不重连。 |
| `project.create`† | `tests/test_project_authority.py:95` | 同键重试只有一个项目目录、一行登记，换正文拒绝。 |
| `model.create` `model.list` `model.tree` `model.save` `model.load` `model.clone` `model.close` | `tests/test_g3_managed_models.py:1361` `tests/test_g3_managed_models.py:766` `tests/test_g3_managed_models.py:821` `tests/test_g3_managed_models.py:906` `tests/test_universal_domain_file_budget_t19.py:112` | 守护进程和替身 Worker。核模型标签、列表、树、保存摘要、按产物加载、克隆保留源、关闭重放无二次删除。覆盖或回滚异常保留恢复证据，磁盘预算不足提前拒绝。 |
| `model.adopt` `model.inspect` | `tests/test_model_catalog_adapters.py:86` `tests/test_model_catalog_adapters.py:164` | 三入口传递模型标签，核身份、解与隐藏路径。依赖枚举明确不完整，未授权读取拒绝。 |
| `model.dependencies` `model.package` | `tests/test_g3_model_delivery.py:802` `tests/test_g3_model_delivery.py:685` | 已绑定模型及部分函数、CAD 依赖核摘要。注入缺失或外部依赖时禁止打包，无模型访问。 |
| `node.create` `node.remove` | `tests/test_t20_create_daemon_route_parent_20261109.py:59` `tests/test_t13_consented_remove_portable_20261110.py:199` | 四个入口区分项目内创建一次与越界零创建。授权嵌套删除一次，核保留节点的可见字段，依赖检查仍 INCOMPLETE。 |
| `node.property_get`† `node.property_set`† | `tests/test_t008_matrix_signature_roundtrip.py:63` `tests/test_t008_matrix_signature_roundtrip.py:103` `tests/test_t12_typed_property_roundtrip.py:76` `tests/test_t12_typed_property_roundtrip.py:88` `tests/test_t12_typed_property_roundtrip.py:130` `tests/test_t12_typed_property_roundtrip.py:161` `tests/test_t12_typed_property_roundtrip.py:169` `tests/test_t12_typed_property_roundtrip.py:180` | G2 处理函数与替身节点。四类矩阵、标量、空向量、单元素读回，非法签名、越界、形状错误写前拒绝。 |
| `api.describe` `api.invoke` `api.probe` | `tests/test_unit_a_node_public_api.py:185` `tests/test_unit_a_node_public_api.py:282` `tests/test_dynamic_project_auth_qwen_20261109.py:570` `tests/test_unit_b_checkpoint_probe.py:183` | 受管后端与替身。核签名策略、根节点 typed 返回，未授权写零调用。私有探针核源不变、读回与清理。 |
| `code.compile_java` `code.execute_java`† | `tests/test_t18_java_diagnostic_20261124.py:406` `tests/test_t18_java_diagnostic_20261124.py:446` `tests/test_universal_project_grant_budget_t19.py:125` | 替身区分编译和执行，后者读回 7。运行异常保留 UNKNOWN，核主机和项目授权。 |
| `parameter.list`† `parameter.get`† `parameter.set`† | `tests/test_g3_w13.py:871` `tests/test_g3_w13.py:923` `tests/test_g3_w13.py:930` `tests/test_g3_w13.py:951` `tests/test_g3_w13.py:960` `tests/test_g3_w13.py:969` | 分组、表达式、标量和单位读回，写前单位冲突拒绝，写后不符如实报告。 |
| `variable.set`† `function.create`† | `tests/test_g3_w13.py:1159` `tests/test_g3_w13.py:1378` | 同组写入 X、Y 并核变量名，创建插值函数并核属性。 |
| `function.data_import` `function.data_reload` | `tests/test_t20_artifact_boundary.py:297` `tests/test_t20_artifact_boundary.py:376` `tests/test_t20_artifact_boundary.py:839` | 登记路径覆盖假路径，未登记或越项目零导入，刷新一次核摘要与大小。 |
| `geometry.sequence_create` `geometry.inspect` `geometry.feature_create` `geometry.workplane_create` `geometry.build`† | `tests/test_g3_w14.py:974` `tests/test_g3_w14.py:1077` `tests/test_g3_w14.py:1136` `tests/test_g3_w14.py:1145` `tests/test_g3_w14.py:1411` `tests/test_g3_w14.py:1676` | 核维数、嵌套 wp1/r1、同标签冲突、yz 工作面和父序列构建范围。feature_create 此处只取冲突分支。 |
| `definition.component_manage` | `tests/test_dynamic_project_auth_qwen_20261109.py:477` | 旧 revision 拒绝组件写入，零引擎调用。 |
| `definition.coordinate_manage`† `definition.coupling_manage`† `definition.pair_manage`† | `tests/test_t21_public_g3_list_parent_20261109.py:15` `tests/test_t21_public_g3_list_parent_20261109.py:34` `tests/test_t21_pair_selection_20261108.py:196` `tests/test_t21_public_read_unknown_parent_20261109.py:14` `tests/test_t21_public_read_unknown_parent_20261109.py:50` | 三类组件列表及多余组件拒绝。Pair 两端名称读回，源端未知与正常结果分开。 |
| `material.list`† `material.create`† `material.set_properties`† `material.validate`† | `tests/test_g3_w15.py:1173` `tests/test_g3_w15.py:1226` `tests/test_g3_w15.py:1440` `tests/test_g3_w15.py:1787` `tests/test_g3_w15.py:1825` | 核组件材料、密度和各向异性张量回读，缺导热率判违规，规则未覆盖判 UNKNOWN。 |
| `physics.list`† `physics.selection_set`† | `tests/test_g3_w15.py:1858` `tests/test_g3_w15.py:2176` `tests/test_g3_w15.py:2196` `tests/test_g3_w15.py:2239` | 列接口，分别核父与子节点实体、命名选择和继承写失败。 |
| `mesh.create` `mesh.feature_create` `mesh.build` `mesh.quality` | `tests/test_g3_w16.py:1018` `tests/test_g3_w16.py:1079` `tests/test_g3_w16.py:1205` `tests/test_g3_w16.py:1232` `tests/test_g3_w16.py:1369` | 核 FreeTet、元素数 0 到 2684、缺读回时 DISPATCHED_UNVERIFIED，skewness 四组分布，最差位置仍不可用。 |
| `study.create` `study.step_create` `study.solver_generate` `study.run`† | `tests/test_g3_w16.py:1471` `tests/test_g3_w16.py:1556` `tests/test_g3_w16.py:1620` `tests/test_g3_w16.py:1635` `tests/test_g3_w16.py:1650` | 核空研究及步骤、已挂序列拒绝和生成新序列，替身运行后计算时间戳变化。 |
| `study.sweep_manage`† | `tests/test_t24_case_retry.py:54` `tests/test_t24_case_retry.py:274` | 持久库忙后一次派发，模拟已验证缓存命中不写参数。求解端与部分身份取值由替身提供。 |
| `solver.create` `solver.inspect` `solver.feature_update` `solver.run` | `tests/test_g3_w16.py:1835` `tests/test_g3_w16.py:1734` `tests/test_g3_w16.py:1876` `tests/test_g3_w16.py:1939` | 核研究关联、嵌套树和 stol 读回，runAll 一次，按运行前后证据区分 APPLIED 与 DISPATCHED_UNVERIFIED。 |
| `dataset.list` `dataset.create` `dataset.inspect` `dataset.update` `dataset.remove` | `tests/test_g3_w17.py:746` | 解数据集列表，CutPoint3D 创建、冲突、读取、改值和移除后复核。 |
| `dataset.solution_indices`† | `tests/test_g3_w17.py:819` `tests/test_g3_w17.py:888` `tests/test_g3_w17.py:911` | 核时间序列、内层索引和模拟外层轴。信息读取被拒时返回空轴及不完整标志。 |
| `result.evaluate`† | `tests/test_g3_w17.py:933` `tests/test_g3_w17.py:1433` `tests/test_g3_w17.py:1607` `tests/test_g3_w17.py:1889` `tests/test_g3_w17.py:1985` `tests/test_g3_w17.py:2044` | 核复数分量、测度、索引、加权与清理故障。未证明真实多外层求值。 |
| `result.at_points`† `result.sample_path` | `tests/test_g3_w17.py:1658` `tests/test_g3_w17.py:1798` `tests/test_g3_results.py:2444` `tests/test_g3_results.py:5317` | 核坐标与清理。维数错误只在已确定无副作用时明确拒绝，已写、待决、未知回复仍 UNKNOWN。 |
| `result.numerical_manage` `result.table_manage` | `tests/test_g3_w17.py:1837` | 数值节点创建、列表、删除，表格取值、清空再读和移除。 |
| `result.field_export`† | `tests/test_g3_artifact_hardening.py:122` `tests/test_g3_artifact_hardening.py:138` `tests/test_g3_w17.py:1908` | 直接导出核显式覆盖、失败不落目标、1500 个值与完整摘要。文件层并发另列。 |
| `plot.group_create` `plot.feature_create` `plot.list` `plot.update` `plot.remove` `plot.render` `plot.view_manage` | `tests/test_g3_w18_plot.py:216` `tests/test_g3_w18_plot.py:340` `tests/test_g3_w18_plot.py:403` `tests/test_g3_w18_plot.py:466` | 核图组和 Surface 生命周期、合成图像进入 MCP ImageContent、相机读回与不符状态。 |
| `export.create` `export.list` `export.update` `export.run` `export.remove` | `tests/test_g3_w18_plot.py:518` | 模拟 Image 导出全流程，文件存在，删除后列表为空。 |
| `artifact.register` `artifact.read`† | `tests/test_g3_managed_models.py:1361` `tests/test_artifact_registration_import.py:299` `tests/test_artifact_registration_import.py:416` `tests/test_artifact_registration_import.py:430` `tests/test_g3_artifact_hardening.py:249` `tests/test_g3_artifact_hardening.py:263` | 登记临时件、不同正文与路径违规拒绝，读整件摘要，读取期间替换则不给分块。 |
| `job.cancel`† | `tests/test_g3_5_w19_control.py:208` | 接受请求后仍 RUNNING，底层未停，原生取消不可用，拒绝强停共享服务器。 |
| `job.status`† `job.reconcile` `job.wait` | `tests/test_control_daemon.py:131` `tests/test_t35_bounded_status_wait_20261123.py:116` `tests/test_t35_bounded_status_wait_20261123.py:460` | 回调丢失重开保留 UNKNOWN，无重放，异项目拒绝。模拟轮询中存储到达终态并返回完整结果。 |
| `job.log` `job.result` | `tests/test_t35_event_field_read.py:41` | 合成历史记录触发日志缺口，核终态和存储结果。 |
| `job.log.event.read`† `job.result.read`† `solver.log_read` | `tests/test_mcp_gateway.py:15` | 真实 stdio 与文件 SQLite，控制转接在进程内。重组事件和结果核双摘要、solver 日志终态与异项目拒绝。 |
| `transaction.apply` `checkpoint.restore` | `tests/test_g2_review_regressions.py:783` `tests/test_g2_security_guards.py:239` `tests/test_g2_security_guards.py:257` | 内部 UNKNOWN 持久化，旧 revision 写前拒绝。篡改的检查点摘要触发拒绝，未替换模型。 |
| `validate.solution` `validate.report`† `validate.boundary_conditions` `validate.convergence` | `tests/test_t30_current_provenance.py:81` `tests/test_t30_current_provenance.py:109` `tests/test_t30_current_provenance.py:122` `tests/test_w21_closure.py:125` | 外部数据不认证当前模型，报告重算覆盖，边界规则保留未知，收敛调用方数组不产生原生通过。 |

### 4.2 差集 160 个中的 direct（156）

| 动作 | 源码定位（febcdec7） | 覆盖范围限定 |
|---|---|---|
| `runtime.doctor` | `tests/test_runtime_installation.py:212` `tests/test_runtime_installation.py:257` | 静态安装替身核对诊断通过、配置脱敏及错误根目录和编译器缺失原因。 |
| `runtime.license_checkout` | `tests/test_runtime_control.py:50` `tests/test_runtime_control.py:80` | 工作进程替身分别验证获准、未获准和未决签出，单次请求，未决不重试。 |
| `runtime.render_probe` | `tests/test_runtime_control.py:481` `tests/test_runtime_control.py:288` | 渲染替身核验图像解码与模型清单恢复，权限或隔离证据不足时拒绝。 |
| `runtime.compatibility_report` | `tests/test_runtime_installation.py:140` `tests/test_runtime_installation.py:113` | 临时安装元数据验证版本尾零等价、构建号单独判定及版本冲突保留未知。 |
| `registry.list` | `tests/test_registry_discussion_routes.py:71` | 受管后端按域列举，核对返回操作所属域和详情一致，不调用工作进程。 |
| `registry.search` | `tests/test_registry_discussion_routes.py:71` | 注册表搜索核对大小写归一、首项匹配分值和跨域无命中。 |
| `project.inspect` | `tests/test_control_daemon_projects.py:178` `tests/test_project_authority.py:61` | 控制层核对项目身份、幂等键与业务参数分离，重开存储后合约与修订一致。 |
| `project.contract_set` | `tests/test_project_authority.py:61` | 写入项目合约后核对规范化摘要、修订递增及重开数据库后的内容。 |
| `project.policy_set` | `tests/test_project_authority.py:178` | 授权替身验证越权更新被拒且原策略不变，获准后修订递增且仅留授权摘要。 |
| `project.permissions` | `tests/test_project_authority.py:61` | 重开临时项目库后调用权限查询，核对生效权限集合。 |
| `project.state_export` | `tests/test_project_authority.py:279` | 导出持久化摘要，核对未知作业与模型修订，排除其他项目和敏感内容。 |
| `session.start` | `tests/test_session_server_control.py:518` `tests/test_session_server_control.py:711` | 回环进程替身核对受管启动、监听范围及进程出生时间，同键只启动一次。 |
| `session.reconnect` | `tests/test_control_daemon_sessions.py:1922` `tests/test_control_daemon_sessions.py:4066` | 连接替身核对重连复用工作进程、提升连接代次并失效旧句柄。 |
| `session.disconnect` | `tests/test_control_daemon_sessions.py:1922` `tests/test_session_server_control.py:518` | 验证仅断开时保留工作进程且服务器不停，显式退役时回收测试子进程。 |
| `session.stop` | `tests/test_session_server_control.py:518` `tests/test_session_server_control.py:1008` | 回环进程替身核对未退役时拒停、正常停止后监听消失，未知时保留句柄。 |
| `session.recover` | `tests/test_control_daemon_sessions.py:2742` | 用工作进程替身核对原请求静止证据，历史未知记录不改写且不重放。 |
| `model.rebuild_target` | `tests/test_g3_model_delivery.py:299` `tests/test_g3_model_delivery.py:261` | 控制队列以模型替身验证重建步骤、研究调用及修订，同键重复提交不重复执行。 |
| `model.compare` | `tests/test_unit_c_model_compare.py:161` | 比较两个模型替身，核对双方身份、完整相等及未申请写入或创建临时模型。 |
| `code.inspect_run` | `tests/test_t35_py310_memory_batch2.py:1086` `tests/test_t35_py310_memory_batch2.py:1304` | 按项目读取作业和事件，模拟旧数据库路径及跨项目拒绝，拒绝时不返回内容。 |
| `code.recipe_register` | `tests/test_g3_managed_models.py:1361` | 受管分发核对注册后的执行证据、源文件摘要及篡改证明被拒，使用工作进程替身。 |
| `code.recipe_run` | `tests/test_g3_managed_models.py:1361` `tests/test_g3_managed_models.py:1057` | 核对执行参数、源字节和目标模型，成功回执不匹配时保留未知并停止后续读取。 |
| `job.list` | `tests/test_registry_job_control_fallback.py:192` | 控制分发核对项目筛选和分页游标，直接与嵌套入口返回同一页，重复筛选被拒。 |
| `job.resume` | `tests/test_job_resume_contract.py:275` | 恢复替身从已核失败作业派生唯一子作业，核对引用、原失败保留及同键不重放。 |
| `job.cleanup` | `tests/test_job_cleanup_contract.py:53` | 压缩指定终态作业元数据，保留结果、原始事件及产物，重复清理不重复写入。 |
| `desktop.status` | `tests/test_desktop_service_public.py:34` `tests/test_desktop_service.py:352` | 模拟窗口验证可用引用仍标绑定未知，身份不全不发引用，缺权明确拒绝。 |
| `desktop.bind` | `tests/test_desktop_control_wiring.py:461` `tests/test_desktop_service.py:405` | 窗口和工作进程替身核对端点冲突拒绝、标签挑战恢复及绑定模型引用。 |
| `desktop.show_model` | `tests/test_desktop_service.py:625` `tests/test_desktop_service.py:504` | 显示替身验证成功分支，动作后端点变化时保留未知并禁止安全重试。 |
| `desktop.select_node` | `tests/test_desktop_service.py:713` `tests/test_desktop_service.py:591` | 验证类型化节点路径读回，非法路径拒绝，模型指纹漂移时不执行选择回调。 |
| `desktop.capture` | `tests/test_desktop_control_wiring.py:755` | 窗口替身核对限定窗口的图像字节、产物摘要、项目私有属性和目标模型引用。 |
| `desktop.action` | `tests/test_desktop_control_wiring.py:715` | 控制层经适配器替身解析并调用一次动作，核对非模型变更声明与持久终态。 |
| `desktop.shell_execute` | `tests/test_desktop_service.py:625` `tests/test_desktop_service.py:846` `tests/test_desktop_service.py:591` | 桌面替身核对源码摘要和执行后模型复查，缺权拒绝，指纹变化保留未知。 |
| `desktop.migrate_standalone` | `tests/test_desktop_service.py:625` `tests/test_desktop_service.py:969` `tests/test_desktop_service.py:1022` | 模拟保存副本并加载，核对源窗口与原状态保留，完成未确认时不发布或加载。 |
| `docs.get` | `tests/test_managed_backend_docs_security.py:63` | 受管后端读取本地索引片段，核对内容原样返回、权限不变且无工作进程调用。 |
| `docs.examples` | `tests/test_g3_r06_docs_query.py:136` `tests/test_g3_r06_docs_query.py:151` | 本地语料和查询替身验证示例检索成功及示例检索词扩展。 |
| `docs.error_search` | `tests/test_g3_r06_docs_query.py:136` `tests/test_g3_r06_docs_query.py:151` | 本地语料和查询替身核对错误检索成功、节点类型过滤与产品字段分离。 |
| `node.inspect` | `tests/test_w23_r21_direction_discovery.py:210` `tests/test_fix13b_nonfinite.py:108` | 节点替身默认枚举属性并标明元数据已知。非有限值读取明确失败，未发出修改。 |
| `node.children` | `tests/test_g3_r02_discovery.py:552` `tests/test_g3_r02_discovery.py:571` | 替身子节点分页后按序取全，模型修订变化后拒绝旧游标。 |
| `node.find` | `tests/test_g3_r02_discovery.py:619` `tests/test_g3_r02_discovery.py:662` | 递归找到嵌套工作平面中的节点，核对完整路径。探查失败时空结果标为不完整。 |
| `node.copy` | `tests/test_unit_a_node_public_api.py:438` `tests/test_unit_a_node_public_api.py:426` | 同模型替身核对复制调用、目标类型和原模型引用，依赖检查仍不完整。重名目标在写入前拒绝。 |
| `node.label_set` | `tests/test_unit_a_node_public_api.py:432` | 受管替身修改标签，核对写后标签、节点标识不变及仅一次写入记录。 |
| `node.active_set` | `tests/test_unit_a_node_public_api.py:432` `tests/test_unit_a_node_public_api.py:426` | 受管替身停用节点并核对布尔读回。非布尔参数在写入前被拒绝。 |
| `node.move` | `tests/test_unit_a_node_public_api.py:432` `tests/test_unit_a_node_public_api.py:426` | 替身移动节点后核对完整顺序和节点标识，以自身为锚点时拒绝写入。 |
| `node.property_schema` | `tests/test_unit_a_node_public_api.py:760` `tests/test_unit_a_node_public_api.py:779` | 先检查属性是否存在，再核对类型和允许值。属性不存在与探查未知分别返回，均未写入。 |
| `node.property_index_set` | `tests/test_g3_r03_indexed.py:606` `tests/test_g3_r03_indexed.py:583` | 受管替身按下标修改并核对完整数组。写入无效时报告验证失败和可能的局部变化。 |
| `node.property_entry_set` | `tests/test_g3_r03_indexed.py:402` `tests/test_g3_r03_indexed.py:448` `tests/test_g3_r03_indexed.py:625` | 核对按键写入的回读值及相邻项不变。误改相邻项判失败，缺可靠读回时拒绝写入且修订不变。 |
| `node.selection_get` | `tests/test_unit_a_node_public_api.py:542` `tests/test_unit_a_node_public_api.py:747` | 替身读回显式实体列表且未增加写入记录，非整数实体使结果标为不完整并返回错误。 |
| `node.selection_set` | `tests/test_unit_a_node_public_api.py:542` `tests/test_unit_a_node_public_api.py:536` | 替身设置显式选择后再独立读取，核对实体编号一致。无效编号在写入前拒绝。 |
| `parameter.remove` | `tests/test_g3_w13.py:1012` `tests/test_g3_w13.py:1019` | 参数集合替身核对删除后剩余项和引用风险未扫描。遇缺失名称停止并列出未执行项。 |
| `parameter.group_manage` | `tests/test_g3_w13.py:1031` `tests/test_g3_w13.py:1070` `tests/test_g3_w13.py:1053` | 分例核对替身参数组创建、跨组移动和删除后的组及参数归属。 |
| `parameter.case_manage` | `tests/test_dynamic_project_auth_qwen_20261109.py:358` `tests/test_dynamic_project_auth_qwen_20261109.py:402` | 参数工况列表请求在有项目写权限时成功并入账，仅有查看权限时被拒绝且无引擎调用。仅覆盖列表授权。 |
| `parameter.import` | `tests/test_artifact_registration_import.py:1181` `tests/test_artifact_registration_import.py:1725` | 受管替身从登记的两种格式读入分组参数，核对单位与写回。中途写入失败保留未知，同键请求不重复写入。 |
| `parameter.export` | `tests/test_artifact_registration_import.py:1181` `tests/test_artifact_registration_import.py:1355` | 核对导出表的分组、行数、空单位、文件摘要和来源，已存在及受保护目标在引擎读取前拒绝。 |
| `variable.list` | `tests/test_g3_w13.py:1111` `tests/test_g3_w13.py:1119` | 核对替身全局变量组及变量名，另核组件范围和组路径。 |
| `variable.group_create` | `tests/test_g3_w13.py:1223` `tests/test_g3_w13.py:1261` | 在组件替身创建变量组，分别核对命名选择引用、显式实体及组件归属。 |
| `variable.get` | `tests/test_g3_w13.py:1132` | 在含多项的变量组替身中按名称读取，核对仅返回一项及对应表达式。 |
| `variable.remove` | `tests/test_g3_w13.py:1193` `tests/test_g3_w13.py:1200` | 分别核对按名称删除后的变量列表及整组删除后容器内已无该组。 |
| `variable.selection_set` | `tests/test_g3_w13.py:1276` `tests/test_g3_w13.py:1300` | 核对变量组的命名选择引用和全选时的实体读回，使用几何与变量组替身。 |
| `function.list` | `tests/test_g3_w13.py:1358` `tests/test_g3_w13.py:1368` | 核对插值函数替身的类型、名称与数量，名称接口不可用时保留空值和错误。 |
| `function.inspect` | `tests/test_g3_w13.py:1437` | 读取插值函数替身，核对类型、函数名、文件属性及参数个数的元数据类型。 |
| `function.update` | `tests/test_g3_w13.py:1499` | 更新插值方法后核对成功状态及替身节点保存的属性值。 |
| `function.remove` | `tests/test_g3_w13.py:1531` | 核对函数从替身集合移除，明确保留引用风险未扫描。 |
| `function.evaluate` | `tests/test_function_evaluate_contract.py:264` `tests/test_function_evaluate_contract.py:320` | 替身按函数名与参数单位求值，核对复数和返回单位。工作进程回复仍在运行时保留未知。 |
| `selection.list` | `tests/test_g3_w13.py:1671` | 核对组件替身返回的选择数量、显式选择类型及实体计数。 |
| `selection.create` | `tests/test_g3_w13.py:1688` `tests/test_g3_w13.py:1699` | 分别创建显式选择和框选，核对替身实体列表、维数和区域属性。 |
| `selection.inspect` | `tests/test_g3_w13.py:1747` | 核对选择替身返回的实体编号、维数与所属几何。 |
| `selection.update` | `tests/test_g3_w13.py:1762` | 更新显式选择，核对新增、移除的实体差集和替身最终列表。 |
| `selection.remove` | `tests/test_g3_w13.py:1781` | 核对从组件替身删除选择，并标明引用风险未扫描。 |
| `selection.entities` | `tests/test_g3_w13.py:1806` | 同一命名选择按游标连续翻页，核对各页实体顺序及末页终止标记。 |
| `selection.query_spatial` | `tests/test_g3_w13.py:1935` `tests/test_g3_w13.py:1985` | 替身框选核对区域单位、命中实体和临时节点移除，清理未证实时保留未知。 |
| `selection.measure` | `tests/test_g3_w13.py:1868` `tests/test_g3_w13.py:1897` | 替身核对面积、体积、面积的长度单位幂及隔离要求。测量不可用时按指标报错。 |
| `selection.adjacency` | `tests/test_g3_w13.py:2013` `tests/test_g3_w13.py:2022` | 按实体读取替身邻接矩阵，核对分项和去重并集，索引越界保留未知。 |
| `selection.validate` | `tests/test_g3_w13.py:2061` `tests/test_g3_w13.py:2088` | 替身核对非空、维数、计数和面积容差的逐项判定，面积单位不匹配时判失败。 |
| `geometry.feature_update` | `tests/test_g3_w14.py:1312` | 用几何替身更新矩形尺寸，核对返回属性与节点实存数组一致。 |
| `geometry.feature_remove` | `tests/test_g3_w14.py:1379` | 删除替身几何特征，核剩余工作面标签及依赖未扫描标记。 |
| `geometry.workplane_edit` | `tests/test_g3_w14.py:1447` | 在替身工作面创建阵列并构建，核兄弟特征保留、输入绑定和父序列调用。 |
| `geometry.array_create` | `tests/test_g3_w14.py:1600` | 创建矩形阵列，核替身返回的阵列类型、总尺寸及输入对象。 |
| `geometry.import` | `tests/test_g3_w14.py:1792` | 用文件属性替身核几何导入文件名和布尔选项的写入及读回顺序，未解析真实文件。 |
| `geometry.export` | `tests/test_g3_model_domains.py:209` | 替换路径与发布辅助函数，核几何导出字节数及不支持的局部导出写前拒绝。 |
| `geometry.finalize` | `tests/test_g3_w14.py:1687` | 核替身创建联合终结特征，读回类型并比对节点动作属性。 |
| `geometry.measure` | `tests/test_g3_w14.py:2115` `tests/test_g3_w14.py:2135` | 对替身对象核体积、包围盒与单位，对实体核所选集合及测量来源。 |
| `geometry.validate` | `tests/test_g3_w14.py:2241` | 替身执行维数、单位、实体数、边界框、标签及面积体积检查，核九项结果和选择顺序。 |
| `material.inspect` | `tests/test_g3_w15.py:1365` | 核替身材料属性组、密度、导热矩阵元素以及覆盖域和几何绑定。 |
| `material.group_manage` | `tests/test_g3_w15.py:1627` `tests/test_g3_w15.py:1644` | 在材料替身上增删属性组，核枚举结果及默认组保留。 |
| `material.selection_set` | `tests/test_g3_w15.py:1726` | 为替身材料绑定显式域选择，核选择结果与写入回执中的实体顺序。 |
| `material.remove` | `tests/test_g3_w15.py:1757` | 删除组件材料，核替身列表清空和失去材料的域。 |
| `material.import` | `tests/test_g3_model_domains.py:313` | 以合成文件和登记替身导入材料，核新增标签及来源字节、单位和拓扑核验状态。 |
| `physics.create` | `tests/test_g3_w15.py:1893` | 在指定几何上创建传热接口，核替身类型、标签列表及几何读回。 |
| `physics.inspect` | `tests/test_g3_w15.py:1973` | 检查替身物理接口的类型、几何、特征树和子节点选择。 |
| `physics.remove` | `tests/test_g3_w15.py:2018` | 从替身组件删除接口，核列表清空及关联耦合属性报告。 |
| `physics.feature_create` | `tests/test_g3_w15.py:2046` | 向替身接口添加边界特征，核创建后标签序列及类型依据。 |
| `physics.feature_update` | `tests/test_g3_w15.py:2114` | 更新嵌套物理特征初温，核替身属性读回保留请求值和单位。 |
| `physics.feature_remove` | `tests/test_g3_w15.py:2146` | 删除替身物理接口下的子特征，核操作状态及剩余标签。 |
| `physics.multiphysics_manage` | `tests/test_g3_w15.py:2279` `tests/test_g3_w15.py:2334` | 创建并更新替身耦合，核耦合类型、标签和参考温度读回。 |
| `physics.pde_manage` | `tests/test_g3_model_domains.py:349` | 路径与写入使用替身，核弱形式属性更新及未允许属性在写前拒绝。 |
| `physics.initial_values_set` | `tests/test_g3_w15.py:2376` | 对已有初值特征写入温度，核命中标签及属性读回。 |
| `physics.validate` | `tests/test_g3_w15.py:2454` | 构造特征引用另一几何的替身，核物理校验报告几何不匹配。 |
| `mesh.list` | `tests/test_g3_w16.py:992` | 枚举替身网格序列，核组件、几何、维数、控制模式、计数及路径。 |
| `mesh.inspect` | `tests/test_g3_w16.py:1059` | 检查替身网格树，核四面体特征及其下尺寸节点的类型和层级。 |
| `mesh.feature_update` | `tests/test_g3_w16.py:1158` | 更新嵌套网格尺寸，核整数类型、数值和需重建提示。 |
| `mesh.feature_remove` | `tests/test_g3_w16.py:1188` | 删除替身网格子特征，核删除标志及操作前后标签清单。 |
| `mesh.clear` | `tests/test_g3_w16.py:1245` | 核替身调用清空网格方法，操作前后配置特征保持不变。 |
| `mesh.statistics` | `tests/test_g3_w16.py:1262` | 构建替身网格后核单元数、顶点数、类型、最低质量及自由度估计不可用。 |
| `mesh.import` | `tests/test_g3_model_domains.py:477` | 以合成文件和登记替身导入网格，核导入与运行各一次、来源摘要及单位。 |
| `mesh.validate` | `tests/test_g3_w16.py:1414` `tests/test_g3_w16.py:1432` | 替身网格核完整性、维数、单元类型和质量阈值，另核提高阈值后判失败。 |
| `mesh.convergence_study` | `tests/test_g3_model_domains.py:560` | 替身分级执行器核预检顺序、指标差值及仅比较结论，失败或观测修订漂移即停止后续级别。 |
| `study.list` | `tests/test_g3_w16.py:1460` | 替身模型列出两项研究，核各自求解序列关联及首步类型。 |
| `study.inspect` | `tests/test_g3_w16.py:1485` | 检查替身研究的步骤、方程生成标志、物理场激活状态和挂接序列。 |
| `study.remove` | `tests/test_g3_w16.py:1535` `tests/test_g3_w16.py:1543` | 替身有挂接序列时默认拒删并保留研究，显式联删后两者均消失。 |
| `study.step_update` | `tests/test_g3_w16.py:1575` `tests/test_g3_w16.py:1587` | 替身更新研究步容差并核回值和挂接序列，拒绝未知属性。 |
| `study.step_remove` | `tests/test_g3_w16.py:1593` | 删除替身研究步，核删除标志、原标签列表和剩余步骤为空。 |
| `study.physics_activation` | `tests/test_g3_w16.py:1602` `tests/test_g3_w16.py:1614` | 替身记录物理场停用调用并读回关闭状态，未知分组被拒。 |
| `study.initial_solution_set` | `tests/test_g3_solver_ops.py:414` `tests/test_w26_solver_action_routes.py:189` | 替身按时间定位源解，核初始化设置和解序号，未派发求解或清空源解。 |
| `solver.list` | `tests/test_g3_w16.py:1724` | 替身列出求解器及关联研究，再按研究筛选并核唯一匹配。 |
| `solver.feature_create` | `tests/test_g3_w16.py:1856` `tests/test_g3_w16.py:1870` | 替身创建求解特征及嵌套特征，核类型和父路径，未确认类型被拒。 |
| `solver.feature_remove` | `tests/test_g3_w16.py:1892` | 删除替身求解特征，核删除标志和操作前后标签列表。 |
| `solver.solution_inspect` | `tests/test_w26_solver_action_routes.py:135` | 受管调用用替身解索引按带单位时间匹配内外序号和解号，修订不变。 |
| `solver.solution_clear` | `tests/test_w26_solver_action_routes.py:189` `tests/test_w26_solver_action_routes.py:275` | 替身清空解数据一次，读回不充分或派发后异常均保留未知状态和脏标记。 |
| `solver.solution_transfer` | `tests/test_w21_canonical_contracts.py:224` `tests/test_w21_canonical_contracts.py:267` | 替身核指定解序号与初始化读回，拒绝歧义及读回不符。只配置，未求解或验证历史传递。 |
| `solver.resource_configure` | `tests/test_w26_solver_action_routes.py:189` | 受管分发在替身直接求解器上应用三项配置，核属性值及进程资源未改变的回执。 |
| `result.sample_grid` | `tests/test_g3_solver_ops.py:536` `tests/test_w26_solver_action_routes.py:189` | 点求值用替身，核笛卡尔网格形状、点序、点数及未作科学验收。 |
| `result.mode_overlap` | `tests/test_w23_native_results.py:192` `tests/test_w23_native_results.py:259` `tests/test_w23_native_results.py:316` | 核四次替身积分、复振幅和归一化重叠，缺自有隔离凭据时拒绝数值派发。 |
| `result.mode_overlap_basis_v2` | `tests/test_w23_mode_basis_v2_registry.py:105` `tests/test_w23_mode_basis_v2_registry.py:141` | 受管分发核八项积分和八次法向检查的替身记录，无求解，缺隔离凭据时拒绝。 |
| `probe.list` | `tests/test_probe_semantics.py:466` | 同一替身探针在根和组件两处可见，列表去重并保留组件归属。 |
| `probe.create` | `tests/test_probe_semantics.py:265` | 替身创建全局探针，核显式组件绑定读回及列表中的归属。 |
| `probe.update` | `tests/test_probe_semantics.py:303` `tests/test_probe_semantics.py:466` | 拒绝同名歧义与错误路径，按带类型的组件路径更新替身表达式并核实值。 |
| `probe.history` | `tests/test_probe_semantics.py:347` | 替身复数表按标注时间列分页，核单位、时间轴、游标终止且未触发结果生成。 |
| `plot.geometry_render` | `tests/test_registry_discussion_routes.py:90` | 几何渲染分发遇已有临时目标时拒绝并保持原字节，仅证防覆盖。 |
| `export.report` | `tests/test_g3_exports.py:167` `tests/test_g3_exports.py:902` | 替身模型导出报告，核模型绑定、树和执行记录、文件摘要、登记角色及防覆盖。 |
| `export.evidence_bundle` | `tests/test_g3_exports.py:535` `tests/test_g3_exports.py:902` | 替身模型打包后核各成员摘要、大小与日志脱敏，同键重提未再保存，完整性限指定成员类别。 |
| `metric.define` | `tests/test_g3_metrics.py:342` | 受管调用在临时数据库重复定义同一指标，核两次返回相同初版。 |
| `metric.list` | `tests/test_g3_metrics.py:342` | 临时数据库核单次读快照、默认隐藏已移除指标及显式查询移除版本。 |
| `metric.evaluate` | `tests/test_g3_metrics.py:342` | 两个通用入口调用替身求值，核数值、观察摘要字段、调用次数及落盘件数。 |
| `metric.remove` | `tests/test_g3_metrics.py:342` | 移除指标后核失活、默认列表为空、包含已移除项时可见新版本。 |
| `metric.compare` | `tests/test_g3_metrics.py:342` `tests/test_g3_metrics.py:513` | 按容差比较持久化替身结果，篡改观察字节后拒绝比较，未向工作进程发请求。 |
| `validate.preflight` | `tests/test_g3_7_w20_validation.py:331` | 对比不完整与完整的外部结构描述，核求解就绪标志由否变是，未求解。 |
| `validate.structure` | `tests/test_g3_7_w20_validation.py:314` | 对给定结构清单分发检查，核执行通过、数值不适用、物理验证未确认。 |
| `validate.expressions` | `tests/test_g3_7_w20_validation.py:356` | 核带值表达式通过及错误表达式组失败，输入由测试提供，未调用引擎求值。 |
| `validate.conservation` | `tests/test_g3_7_w20_validation.py:469` `tests/test_t30_caller_provenance_20261123.py:34` | 拒绝空守恒定义，核外部收支残差与容差判定，模型验证保持未确认。 |
| `experiment.design` | `tests/test_experiment_durable_reads.py:609` | 直调实验设计生成四组参数，经公开查询逐项核顺序和值。参数校验和用例执行由替身提供。 |
| `experiment.run` | `tests/test_experiment_durable_reads.py:609` | 直调实验运行，替身核对持久尝试标识，实际调用四次，回读状态为完整。 |
| `experiment.inspect` | `tests/test_experiment_durable_reads.py:609` `tests/test_experiment_durable_reads.py:315` | 公开查询持久实验，核四组参数顺序，缺用例记录时区分已完成和未记录并标为部分完成。 |
| `experiment.case_result` | `tests/test_experiment_durable_reads.py:609` `tests/test_experiment_durable_reads.py:315` | 按用例标识核对序号、结果和记录来源，缺记录返回空结果，拒绝数字别名。 |
| `experiment.stage_define` | `tests/test_stage_definition.py:487` | 公开直调及通用入口登记同一阶段计划，复用摘要，重开库核定义和索引，未调用工作进程或求解。 |
| `experiment.stage_run` | `tests/test_stage_definition.py:956` `tests/test_stage_definition.py:2332` | 预检异常持久保留未知状态，重放不重复派发。模拟阶段输出缺少核验证据时拒绝通过。 |
| `experiment.state_map` | `tests/test_stage_definition.py:2200` | 两种公开入口核选择器写入及求解器挂接回读，替身未求解，变量映射未应用，单位未验证。 |
| `checkpoint.create` | `tests/test_g2_review_regressions.py:690` `tests/test_g2_review_regressions.py:706` | 直调检查点创建函数。替身保存一次，重名时另存有效文件，发布失败保留候选并报告状态未知。 |
| `checkpoint.diff` | `tests/test_unit_c_checkpoint_diff.py:155` `tests/test_unit_c_checkpoint_diff.py:265` | 受管后端与替身比较完整模型，核相等且无写入。属性读取异常时保留差异，不判相等。 |
| `checkpoint.branch` | `tests/test_unit_b_checkpoint_probe.py:73` | 从历史检查点生成独立模型，核副本字节、修订及持久绑定，替身分支修改未波及源节点。 |
| `transaction.preview` | `tests/test_g2_w08_w12.py:365` | 直调事务预览函数，核返回静态预览及未调用引擎的标志。 |
| `transaction.trial` | `tests/test_g2_review_regressions.py:541` | 受管试验加载已绑定检查点副本，替身未保存主模型。核源摘要、副本大小、清理及源文件不变。 |
| `transaction.verify` | `tests/test_g3_r04_invariants.py:513` `tests/test_g3_r04_invariants.py:530` | 核持久记录和写入时模型状态的验证范围，明确未实时复读，拒绝跨模型验证。 |
| `artifact.list` | `tests/test_artifact_registration_import.py:678` | 核项目内元数据分页顺序及只读范围，拒绝跨项目和过滤条件变更后的游标。 |
| `artifact.inspect` | `tests/test_artifact_registration_import.py:799` | 按登记标识核文件摘要、大小、固定身份和生产作业，未改库，未将文件完整性当作包验证。 |
| `artifact.preview` | `tests/test_artifact_preview.py:215` | 三种入口预览登记图像，解码并核缩放像素、尺寸和源文件及预览摘要。 |
| `artifact.publish` | `tests/test_g3_exports.py:811` `tests/test_g3_exports.py:733` | 核发布授权和登记接收端回执，未授权零调用。替身中途失败时记录已完成数、状态未知且不可安全重试。 |
| `artifact.verify` | `tests/test_artifact_verify.py:202` `tests/test_artifact_verify.py:230` | 三种入口核登记包成员、声明依赖和目标标签，摘要不符判无效。原生兼容性未运行。 |

### 续：partial（1）

| 动作 | 源码定位（febcdec7） | 覆盖范围限定 |
|---|---|---|
| `probe.remove` | `tests/test_g33_node_probe_cases.py:433` | 客户端替身模拟移除探针后关联表级联消失，核用户表保留，未证生产删除处理函数。 |

### 续：artifact（0）

| 动作 | 源码定位（febcdec7） | 覆盖范围限定 |
|---|---|---|

### 续：unverified（3）

下表分级与 §3 计数保持初版原样；“状态说明”列保留初审时的联结状态原文，“补充状态”列仅是 §9 联结勘误后的状态指针，不构成新计数、不改动本行分级。

| 动作 | 状态说明（初审时，保留原样） | 补充状态（§9 联结勘误后；不计入本表分级） |
|---|---|---|
| `checkpoint.list` | 初审时未定位调用检查点列表并核对返回内容的通过实例。 | §9：软件层已有正控（绑定 project 后列表与登记元数据精确一致）与缺 project 的准确拒绝；离线复核确认 A 批实含该用例的通过节点、无失败/错误/跳过，属既有索引漏联，漏联原因未核实。 |
| `checkpoint.inspect` | 初审时未定位通过检查点查看入口核对记录及文件摘要的实例。 | §9：软件层正控仅一项——登记文件未改写时按 checkpoint_id 查询得 `SUCCEEDED/hash_verified=True`；按 sha256 的查询发生在改写之后，属篡改检测负控，不构成按 SHA 查询的正向回执；未知条目准确拒绝。A 批实含对应通过节点，属漏联，原因未核实。 |
| `transaction.recover` | 初审时只见失败后保留检查点的断言，未定位事务恢复入口的调用与结果。 | §9：仅两条准确拒绝负控（无可恢复检查点、检查点在恢复前被篡改），均断言引擎零调用且会话账本修订不变（不重放）；不存在成功恢复的正控，成功路径未覆盖。A 批实含这两条参数化负控的通过节点，属漏联，原因未核实。 |

## 5. 断言（427）

### 5.1 直接检查原条件的 47 条（首批，保留分组）

| 原断言 ID | 源码定位（febcdec7） | 可支持的判断 |
|---|---|---|
| `T005.EXECUTION.03-d488a438` `T005.PASS.02-eac5f96f` `T005.PASS.03-ac8775ef` | `tests/test_w04_safety.py:86` `tests/test_w04_safety.py:188` `tests/test_g3_w17.py:1658` `tests/test_g3_w17.py:1798` | 普通求值、max、注入坏表达式和数据集绑定失败后核临时节点清理与用户标签保留。只涵盖这些分支。 |
| `T006.PASS.01-9f24ac74` `T006.PASS.02-144f5c5b` | `tests/test_w04_safety.py:792` `tests/test_g3_w13.py:1159` | 变量名精确为 X、Y，更新后全局字典只含 q_abs、q_heat。 |
| `T007.EXECUTION.01-e50b72ae` `T007.PASS.01-a1b12543` `T007.PASS.02-9e608adc` | `tests/test_w04_safety.py:805` `tests/test_w04_safety.py:819` `tests/test_g3_w15.py:2176` `tests/test_g3_w15.py:2196` `tests/test_g3_w15.py:2239` | 父、子实体分别读回，命名绑定可查，继承项写入准确失败。 |
| `T008.EXECUTION.01-4ef55cc4` `T008.EXECUTION.02-9bb6a7e0` `T008.PASS.01-532890de` `T008.PASS.02-63abe288` | `tests/test_t008_matrix_signature_roundtrip.py:63` `tests/test_t008_matrix_signature_roundtrip.py:103` `tests/test_t12_typed_property_roundtrip.py:76` `tests/test_t12_typed_property_roundtrip.py:88` `tests/test_t12_typed_property_roundtrip.py:130` `tests/test_t12_typed_property_roundtrip.py:161` `tests/test_t12_typed_property_roundtrip.py:169` `tests/test_t12_typed_property_roundtrip.py:180` | 四族矩阵的类型、形状和数据相等。空向量长度 0、单元素保持秩 1，越界、错误签名及形状在 set 前终止。 |
| `T010.EXECUTION.01-20be930c` `T010.PASS.01-c4d71bec` `T010.PASS.03-18392d8d` | `tests/test_operation_store.py:7` `tests/test_project_authority.py:95` `tests/test_t31a_persistent_dispatch.py:428` `tests/test_g3_managed_models.py:1361` | 同键复用，重启后仍只提交一次，关闭不重复删除。换 hash 或正文触发幂等冲突。 |
| `T010.EXECUTION.02-3af2a796` `T010.EXECUTION.03-7b52abc9` `T010.PASS.02-50debeb4` | `tests/test_g3_w14.py:1136` `tests/test_g3_w14.py:1145` | 以已有 Rectangle 再建同标签，分别返回 TAG_CONFLICT 与 TYPE_CONFLICT，异型未增加变更调用。 |
| `T011.EXECUTION.02-f0e7633e` `T011.PASS.01-6a6d9530` | `tests/test_dynamic_project_auth_qwen_20261109.py:477` `tests/test_g2_security_guards.py:239` | 提交旧修订，REVISION_CONFLICT，未新增组件或保存检查点。未制造 Desktop 事件。 |
| `T013.PASS.04-b2995b6f` | `tests/test_g3_w17.py:1433` | 轴对称样本检查 applied_count 等于 1，非轴对称 3D 未加因子。仅计软件返回与计算分支。 |
| `T014.PASS.01-0c978e58` `T014.PASS.02-e8b0bb7e` | `tests/test_g3_w17.py:933` `tests/test_g3_results.py:2713` `tests/test_g3_output_unit_semantics.py:239` | 显式 preserve 的 3+4i 与实、虚、模 5 及相角相互校验。atan2、rad 和原生单位分列，含负实轴。 |
| `T017.PASS.02-6f4177b1` `T017.PASS.03-3d3773a9` | `tests/test_g3_w15.py:1787` `tests/test_g3_w15.py:1825` | 缺导热率的材料定位到 mat1。未覆盖的物理族返回 UNKNOWN。 |
| `T018.PASS.03-fbefb9ea` | `tests/test_g3_w16.py:1205` `tests/test_g3_w16.py:1232` `tests/test_g3_w16.py:1369` | 核构建前后元素数与质量分布。Getter 缺失时即使已派发仍不报成功。 |
| `T020.EXECUTION.01-eda71dc4` | `tests/test_g3_w16.py:1734` | 核嵌套 StudyStep、Stationary 与 Direct、FullyCoupled 子层。 |
| `T021.PASS.02-54d0e7f9` | `tests/test_g3_w17.py:1607` | 首、末、第二点分别为 10、30、20，子集保序，非默取端点。 |
| `T023.PASS.01-6ab244aa` `T023.PASS.03-bca6e51c` `T025.PASS.01-bb092137` | `tests/test_g3_5_w19_control.py:208` | 共享会话模拟中 cancel_accepted 为真且 engine_stopped 为假，报告 UNSUPPORTED_NATIVE_CANCEL，强停明确拒绝。 |
| `T033.PASS.01-e606d00e` | `tests/test_w04_safety.py:830` | pure_read 在建临时节点前拒绝表达式求值。 |
| `T035.PASS.01-279309e5` `T035.PASS.03-1cb4089d` | `tests/test_artifact_registration_import.py:416` `tests/test_artifact_registration_import.py:430` `tests/test_w26_release_negative_controls.py:34` | 越界与符号链接拒绝。失败后核外部哨兵内容摘要、目录项不变且未创建目标。限这些文件路线。 |
| `T036.PASS.01-2253ec09` | `tests/test_w26_release_negative_controls.py:57` | 表达式描述含指令文本，返回值逐字一致，节点仅被读。 |
| `T037.PASS.02-11edc61c` | `tests/test_w26_release_negative_controls.py:82` | Java 描述标明需要受信任代码、显式授权及没有 OS 沙箱保证。 |
| `T038.PASS.03-377095b2` | `tests/test_mcp_gateway.py:122` | 业务部分失败保持 isError 和已应用、未执行信息，结构化数据及文本一致。 |
| `T039.PASS.02-6356377d` | `tests/test_w26_release_negative_controls.py:91` `tests/test_w26_release_negative_controls.py:108` `tests/test_model_catalog_adapters.py:86` | 三种配置声明静态回退，operation_call 有实际分发样本，忽略图像时文本仍保留产物和摘要。 |
| `T042.PASS.03-272643da` | `tests/test_runtime_installation.py:165` `tests/test_g3_c05_license_marshalling.py:176` `tests/test_g3_runtime.py:296` | 发现未占用许可。签出方法被拒且没有请求负载，替身逐产品查询只取许可信息。 |
| `T043.PASS.02-3de8b774` `T043.PASS.03-e87064bd` | `tests/test_g3_r06_docs_query.py:53` `tests/test_mcp_gateway.py:270` | 合成语料按版本隔离，6.4 命中、6.3 未找到、未索引版本不可用。 |
| `T049.PASS.02-320a69bd` | `tests/test_g3_w17.py:1908` `tests/test_mcp_gateway.py:15` | 临时导出内容和 512 字节分块摘要一致，事件和结果分块重组核原文及摘要。 |
| `T055.EXECUTION.02-6aab7233` `T055.PASS.03-33beac99` | `tests/test_universal_project_grant_budget_t19.py:31` | 执行期限传 null，项目上限为 30 秒时核库中生效值 30。限此策略。 |
| `T057.PASS.01-1d868c1b` `T057.PASS.02-c346adc3` `T057.PASS.03-e6982274` | `tests/test_t31a_persistent_dispatch.py:428` `tests/test_t31a_persistent_dispatch.py:472` `tests/test_t31_stage_claim_persistence_faults_parent_20261112.py:114` `tests/test_project_authority.py:95` `tests/test_g3_managed_models.py:1361` | 重复与重开复用 job，队列未再提交。持久化确认丢失后重放原 UNKNOWN，后端零次。同键改正文拒绝。 |

### 5.2 只核证据内容的 7 条（首批）

| 原断言 ID | 源码定位（febcdec7） | 可支持的判断 |
|---|---|---|
| `T007.EVIDENCE.01-c2fdcfe6` | `tests/test_g3_w15.py:2176` `tests/test_g3_w15.py:2196` `tests/test_w04_safety.py:819` | 核父子实体及实际命名读回。 |
| `T008.EVIDENCE.01-e3da08da` `T008.EVIDENCE.02-7bb79ebb` | `tests/test_t008_matrix_signature_roundtrip.py:63` `tests/test_t008_matrix_signature_roundtrip.py:103` `tests/test_t12_typed_property_roundtrip.py:130` `tests/test_t12_typed_property_roundtrip.py:161` `tests/test_t12_typed_property_roundtrip.py:169` `tests/test_t12_typed_property_roundtrip.py:180` | 核 typed 输入、输出及拒绝前调用计数。 |
| `T011.EVIDENCE.02-37538477` | `tests/test_dynamic_project_auth_qwen_20261109.py:477` | 核冲突码与无引擎调用。 |
| `T049.EVIDENCE.01-765b1c4c` `T049.EVIDENCE.03-4d3e7915` | `tests/test_g3_w17.py:1908` `tests/test_mcp_gateway.py:15` | 核整件摘要及拼接结果，XML 未附原文件或实际摘要值。 |
| `T057.EVIDENCE.01-74380058` | `tests/test_t31a_persistent_dispatch.py:472` | 直接核库中 operations、jobs 行数均为 1。 |

### 5.3 有局部对应的 46 条（首批）

| 原断言 ID | 源码定位（febcdec7） | 可支持的判断 |
|---|---|---|
| `T001.EXECUTION.02-16359f79` | `tests/test_runtime_installation.py:165` | 执行 discover 和 inspect，本例的 doctor 只查注册。 |
| `T005.EXECUTION.02-5efc57f4` `T005.PASS.01-e12fd098` | `tests/test_w04_safety.py:86` `tests/test_w04_safety.py:188` `tests/test_g3_w17.py:1433` | 有 max、积分和平均等样本与标签集，未核同一用户节点的全套运算、表达式和表关联前后值。 |
| `T006.EXECUTION.01-d4febb94` `T006.EXECUTION.02-95419fd4` | `tests/test_w04_safety.py:792` `tests/test_g3_w13.py:1159` | 全局组双变量更新和组件单变量、另例同组双写。没证两类组均双写后求值。 |
| `T009.PASS.01-ef3e53e1` | `tests/test_g3_w14.py:1077` `tests/test_g3_w14.py:1676` | 可定位 wp1/r1，缺原 wp3 阵列与左侧保留判据。 |
| `T013.EXECUTION.02-6bff8db3` `T013.PASS.03-1256b6e8` | `tests/test_g3_w17.py:1433` `tests/test_g3_w17.py:2044` | 有三帧积分和加权样本，未逐项重现原四类解析基准。 |
| `T014.EXECUTION.01-e41d5eec` | `tests/test_g3_w17.py:933` `tests/test_g3_w17.py:1908` | 五种复数模式在软件端求值，另一次大数组导出无法证明同一复场五模式导出。默认 preserve 也不能从显式传参推出。 |
| `T015.EXECUTION.02-ab4068f0` `T015.PASS.02-4d64a002` | `tests/test_g3_w13.py:960` `tests/test_g3_w13.py:969` | 参数单位负控可查，缺指定热源和插值坐标组合。 |
| `T017.EXECUTION.01-656bbae3` `T017.EXECUTION.02-49a6970a` `T017.PASS.01-c313a320` | `tests/test_g3_w15.py:1226` `tests/test_g3_w15.py:1440` `tests/test_g3_w15.py:1787` | 密度与张量回读、预置缺项。缺完整温度函数与删除后预检链。 |
| `T018.EXECUTION.01-4591b0f6` `T018.PASS.02-a81b3f22` | `tests/test_g3_w16.py:1079` `tests/test_g3_w16.py:1369` | FreeTet 与质量分布有据，最差位置 NOT_AVAILABLE，未证完整局部设置。 |
| `T020.EXECUTION.02-5012713f` `T020.PASS.03-4a175e52` | `tests/test_g3_w16.py:1620` `tests/test_g3_w16.py:1876` `tests/test_g3_w16.py:1939` | 属性写回和运行分例，既挂序列有拒绝样本，无同一次修改后求解与旧手工序列完整性证据。 |
| `T021.EXECUTION.01-6dd26dfe` `T021.PASS.01-1f8b793d` | `tests/test_g3_w17.py:819` `tests/test_g3_w17.py:888` `tests/test_g3_w17.py:911` `tests/test_g3_w17.py:1607` `tests/test_g3_w17.py:1985` | 替身内外轴和取值检查分开，未复现双参数加瞬态全索引。 |
| `T024.PASS.01-d2fd3eb4` | `tests/test_control_daemon_sessions.py:2601` | 回收自有临时子进程。不能确认真实专用服务器强停、恢复或新代次。 |
| `T026.PASS.01-9361b4a4` `T026.PASS.03-481fdc74` | `tests/test_control_daemon.py:131` `tests/test_control_daemon_sessions.py:5763` | 回调或连接超时保持 UNKNOWN 且无二次执行，缺加载或长求解的 RPC 等待超时时间线。 |
| `T030.PASS.01-a6aed2d4` `T030.PASS.02-4859c746` `T030.PASS.03-ddcb9de5` | `tests/test_g3_managed_models.py:766` `tests/test_g3_managed_models.py:906` `tests/test_universal_domain_file_budget_t19.py:112` `tests/test_t37_scoped_migration.py:359` `tests/test_t37_scoped_migration.py:613` `tests/test_t37_scoped_migration.py:637` `tests/test_t37_scoped_migration.py:397` `tests/test_t37_scoped_migration.py:441` | 保留目标或备份、预算拒绝、并发失败恢复属于不同故障注入。未实际耗尽测试卷空间。 |
| `T031.EXECUTION.02-1141e6b8` `T032.PASS.02-a198d59c` | `tests/test_t18_java_diagnostic_20261124.py:406` `tests/test_t18_java_diagnostic_20261124.py:446` | 替身编译、执行、读回和异常保留，未覆盖实际 Java 运行异常和完整诊断链。 |
| `T033.PASS.02-c43b3927` | `tests/test_w04_safety.py:86` `tests/test_w04_safety.py:98` `tests/test_g3_w17.py:1798` `tests/test_g3_w17.py:1889` | 临时节点清理和失败上报可见，缺同一操作的策略、串行及所有权完整记录。 |
| `T034.PASS.02-6c1e13fb` `T034.PASS.03-70ccd204` | `tests/test_g3_model_delivery.py:685` `tests/test_g3_model_delivery.py:802` | 部分本地依赖摘要已核，模拟缺失导致拒绝，未证目标机迁移重绑定及逐件诊断。 |
| `T035.EXECUTION.01-5e07a2f2` `T036.EXECUTION.01-b09f24a2` | `tests/test_artifact_registration_import.py:416` `tests/test_artifact_registration_import.py:430` `tests/test_w26_release_negative_controls.py:34` `tests/test_w26_release_negative_controls.py:57` | 路径与模型描述两条样本，未据此确认其他输入渠道或全范围访问审计。 |
| `T038.EXECUTION.01-b795f642` `T039.EXECUTION.01-4aee3ca8` | `tests/test_mcp_gateway.py:15` `tests/test_mcp_gateway.py:122` `tests/test_mcp_gateway.py:270` `tests/test_w26_release_negative_controls.py:91` `tests/test_w26_release_negative_controls.py:100` `tests/test_w26_release_negative_controls.py:108` | stdio 工具调用、分页、错误与静态配置回退有据，对应独立监听器用例带跳过标记（该跳过回执当时未联结，仅作背景说明），未证完整宿主矩阵或日志隔离。 |
| `T042.PASS.01-cc1902ae` | `tests/test_g3_runtime.py:318` `tests/test_g3_runtime.py:396` | 替身分别验证产品缺失与探测通道拒绝，后者报 BLOCKED_LICENSE。缺实际缺证产品调用。 |
| `T043.EXECUTION.01-d6523242` `T043.EXECUTION.02-6e35771d` | `tests/test_g3_r06_docs_query.py:53` `tests/test_mcp_gateway.py:270` | 分版本合成语料检索，未核两版官方帮助及实际差异属性。 |
| `T049.EXECUTION.01-8599cf91` | `tests/test_g3_w17.py:1908` `tests/test_mcp_gateway.py:15` `tests/test_t35_event_field_read.py:41` | 大数组、事件及结果有据，未核同范围超预算复场与长日志的全部路径。 |
| `T053.EXECUTION.01-f4382529` `T053.EXECUTION.02-a369cbf0` `T053.PASS.01-94511d5e` `T053.PASS.02-df4fcbc8` | `tests/test_control_daemon_sessions.py:6164` `tests/test_control_daemon_sessions.py:6203` | 两会话同服务器标识时第二调用等待，异服务器替身可重叠，未证真实双模型求解、写入与预算并行。 |
| `T055.PASS.01-07cc2c3c` | `tests/test_universal_project_grant_budget_t19.py:31` `tests/test_t31_stage_queue_timeout_20261112.py:860` | 核对三种期限的生效配置，受控时钟触发队列 EXPIRED。缺三种期限同时作用于真实长任务的记录。 |
| `T057.EXECUTION.01-01c31b24` `T057.EXECUTION.02-d720ee70` | `tests/test_t31_stage_claim_persistence_faults_parent_20261112.py:114` `tests/test_t31a_persistent_dispatch.py:428` `tests/test_t31a_persistent_dispatch.py:472` | 持久层提交确认丢失、同键重发和重启恢复分例，未重现端到端响应丢失后的全部查询过程。 |

### 5.4 差集核心 314 条中的 direct（42）

| 原断言 ID | 源码定位（febcdec7） | 覆盖范围限定 |
|---|---|---|
| `T001.PASS.03-0205151a` | `tests/test_runtime_installation.py:257` `tests/test_runtime_installation.py:279` `tests/test_runtime_installation.py:342` | 静态诊断区分路径缺失、可解析但无有效安装和编译器缺失，核对原因字段。 |
| `T005.EXECUTION.01-96c9ebde` | `tests/test_g33_node_probe_cases.py:364` | 公开客户端替身在运行前同时预置用户数值节点和带数据的表，核对流程后用户表保留。 |
| `T007.PASS.03-755667f5` | `tests/test_w04_safety.py:805` `tests/test_g3_w15.py:2176` | 同名父目标直接更新物理接口选择，替身只会为有效子标签返回特征，另核父子实体分离。 |
| `T011.PASS.03-e079ac10` | `tests/test_control_daemon_sessions.py:1167` `tests/test_desktop_control_wiring.py:258` | 公开模型刷新及桌面绑定查询均核对明确声明无原子比较交换保证。 |
| `T012.PASS.02-b615ef11` | `tests/test_control_queue.py:87` `tests/test_control_queue.py:65` | 阻塞写回调时模型检查和保存均处于排队状态，检查未提前读取快照。 |
| `T012.PASS.03-97b50027` | `tests/test_control_daemon_sessions.py:6164` `tests/test_control_queue.py:65` `tests/test_g3_5_w19_control.py:147` | 同一模拟服务器跨会话串行，首调用阻塞时后续写回调未进入，排队取消后未执行。 |
| `T015.PASS.01-f2c002f7` | `tests/test_m1_product_repairs.py:459` `tests/test_m1_product_repairs.py:524` `tests/test_g3_phase4_wire_replay.py:584` | 物理特征替身接受体热源和表面热流的相容单位，核对写入值与单位检查结果。仅覆盖配置。 |
| `T016.EXECUTION.02-a5f09719` | `tests/test_w22_source.py:20` | 在软件光强函数上取半径相等、方向相反的两点并比较值，限输入侧采样。 |
| `T018.PASS.01-175e305a` | `tests/test_g3_w16.py:1094` `tests/test_g3_phase4_wire_replay.py:651` | 核对局部尺寸特征的显式实体与替身选择读回一致，另核命名选择类型及尺寸更新。 |
| `T019.PASS.01-570c77ac` | `tests/test_g3_model_delivery.py:299` | 从空研究集合创建研究、稳态步和求解器，核对新建关联与运行调用，不依赖预制研究。 |
| `T020.PASS.01-b0751e38` | `tests/test_g3_w16.py:1734` `tests/test_g3_w16.py:1856` `tests/test_g3_w16.py:2061` | 核对求解器替身的嵌套特征顺序和新建子特征父路径，研究步误作求解器路径时被拒绝。 |
| `T026.EXECUTION.02-6ee38890` | `tests/test_control_queue.py:65` `tests/test_control_queue.py:49` | 首个写回调阻塞且短等待返回后，另向同一模型提交保存或第二次参数写。 |
| `T026.PASS.02-976bf39e` | `tests/test_control_queue.py:65` | 核首作业超期时保存仍在排队且保存回调未进入，限队列替身。 |
| `T028.PASS.02-35f3948e` | `tests/test_java_worker.py:8498` `tests/test_execution_contract.py:23` | 条件删除收到旧代集合句柄时拒绝且零提交，另核重新绑定后旧模型引用失效。 |
| `T028.PASS.03-4061e9be` | `tests/test_control_daemon_sessions.py:6298` `tests/test_control_daemon_sessions.py:4894` | 按持久绑定查询原工作进程，同代异实例被拒，重启后核历史未知结果及已存协调记录。 |
| `T029.EXECUTION.01-83d27fa0` | `tests/test_g2_w08_w12.py:365` | 事务执行器替身令第一步成功、第二步失败，核剩余一步未执行，不含真实模型写入。 |
| `T029.PASS.01-7af1cbd7` | `tests/test_g2_w08_w12.py:365` | 模拟第二步失败，断言事务报告部分应用并保留未执行项。 |
| `T033.EXECUTION.01-6336ebf9` | `tests/test_w04_safety.py:830` `tests/test_fix14_6f_handle_lease.py:1096` | 表达式入口分别核严格只读拒绝、默认临时修改策略下替身反复求值及临时节点清理。 |
| `T034.EXECUTION.01-b564b6a3` | `tests/test_windows_parameter_publish_native.py:86` `tests/test_g3_w14.py:1967` | 路径校验接受含中文和空格的项目根及相对名，另用临时几何文件核大小与摘要长度。 |
| `T035.PASS.02-8d4bbc66` | `tests/test_control_listener_error_logging.py:76` `tests/test_control_daemon_sessions.py:5856` | 扫描回环服务错误日志及替身连接的持久记录，核请求内容和认证信息不泄露、事件字段已脱敏。 |
| `T036.PASS.02-933ad3c9` | `tests/test_managed_backend_docs_security.py:63` | 受管文档索引、搜索和取回时拦截常用网络调用，核权限不变、工作进程零调用且无私有内容返回。 |
| `T038.PASS.01-2c7d92f6` | `tests/test_public_registration.py:14` `tests/test_t12_unit_schema_parity.py:73` `tests/test_t12_public_unit_schema.py:193` | 内存会话验证两个公开别名的输入约束，逐项检查所列输入模式并验证代表性实例。 |
| `T040.PASS.02-3c8adc24` | `tests/test_artifact_preview.py:215` | 注册的合成图片生成非空预览，独立解码并逐像素核对，限预览路径。 |
| `T043.PASS.01-50d7f384` | `tests/test_docs_source_consistency.py:22` `tests/test_g3_r06_docs_query.py:20` | 合成语料读回来源版本与原文摘要，按两个版本分别命中并排除交叉结果。 |
| `T044.PASS.01-5c0d9a77` | `tests/test_t044_r10_stationary_count_only.py:79` | 替身按规定线性温度式构造样点，受管点求值后核温度归一化最大误差为零，未证求解。 |
| `T044.PASS.02-125f1802` | `tests/test_t044_r10_stationary_count_only.py:79` | 替身注入规定大小的有向热流，受管读回后核热流相对最大误差为零，未证求解。 |
| `T045.PASS.01-556fe01d` | `tests/test_w22_source.py:20` | 屏蔽部分发射单元后比较相同半径不同方向的辐照度，确认静态角向差异保留。 |
| `T045.PASS.03-c46b89d5` | `tests/test_w22_source.py:10` `tests/test_w22_source.py:35` | 超出吸收功率上界时明确判不可行，界内不宣称已证不可行，零温升不报完美均匀。 |
| `T046.PASS.01-ce2cc37f` | `tests/test_mode_overlap.py:354` `tests/test_w23_native_results.py:219` | 合成场分别核模式效率与孔径通量比、各自分母，替身积分另核捕获通量保留符号。 |
| `T046.PASS.03-2e506e93` | `tests/test_native_w23_saved_mph_diagnostic.py:235` `tests/test_w23_full3d_science.py:381` | 核只读积分诊断预设相对容差，放宽即拒绝，合成重叠积分超出预设相对门槛也被拒。 |
| `T047.PASS.02-1dc2bfbe` | `tests/test_w24_static_shape_metrics.py:178` `tests/test_w24_static_shape_metrics.py:188` `tests/test_w24_native_mesh_volume.py:75` | 合成历史核全程体积漂移及超限失败，另核模拟三角网格分域体积相对误差。 |
| `T047.PASS.04-fcb3d338` | `tests/test_g3_7_w20_validation.py:579` | 报告保留拟合信息，拒绝把调用方自报校准成功提升为独立物理验证。 |
| `T048.PASS.01-4afe5749` | `tests/test_t14_selection_routes.py:219` `tests/test_g3_w13.py:2061` | 替身重建后按对象再次读取命名选区成员，另核命名选区的维数、数量和面积期望。 |
| `T049.PASS.01-2fc5c351` | `tests/test_g3_d17_artifact_service.py:130` `tests/test_g3_d17_artifact_service.py:101` | 大数组导出取得项目内产物引用，分块读取并重算整件摘要。未测自动切换阈值。 |
| `T050.PASS.01-f94162f1` | `tests/test_artifact_registration_import.py:1181` `tests/test_g3_w13.py:1070` | 替身模型按参数组批量导入并回读三项，另核参数移组后原组移除和新组可见。 |
| `T051.EXECUTION.02-8bc87373` | `tests/test_desktop_service.py:928` `tests/test_t45_desktop_public_route_20261108.py:207` | 替身拒绝原地保存，公开入口按显式保存副本策略迁移，核目标会话与就绪记录。 |
| `T051.PASS.02-3a11f77f` | `tests/test_t45_desktop_public_route_20261108.py:207` `tests/test_desktop_service.py:969` | 回执明确采用显式副本迁移且桌面绑定未验证，未切换原窗口。 |
| `T051.PASS.03-b2bb710c` | `tests/test_desktop_service.py:1093` `tests/test_t45_desktop_public_route_20261108.py:207` | 源模型标识在加载后变化时保留未知状态，成功例核目标模型引用与持久记录一致。 |
| `T052.PASS.01-9556dff0` | `tests/test_desktop_service_public.py:13` `tests/test_desktop_service.py:898` | 公开状态区分辅助功能权限、录屏权限和控件配置缺失，截图预检拒绝时未进引擎。 |
| `T058.PASS.01-b698b2be` | `tests/test_g3_7_w20_validation.py:579` | 报告保留来源的估值分类及说明，机器可读数据和正文均有核对，来源未经认证。 |
| `T058.PASS.02-418aa498` | `tests/test_g3_7_w20_validation.py:579` | 输入自称拟合已获独立验证，报告仍将物理验证列为未验证，并明确拟合不构成独立验证。 |
| `T059.EXECUTION.01-9f2f0e0c` | `tests/test_g3_runtime.py:577` `tests/test_g3_runtime.py:587` | 替身核目标接口签名和允许调用标记，未请求刷新时该探测仍为未运行。 |

### 5.5 差集核心 314 条中的 partial（156）

| 原断言 ID | 源码定位（febcdec7） | 覆盖范围限定 |
|---|---|---|
| `T001.EXECUTION.03-b25a0df5` | `tests/test_runtime_installation.py:54` `tests/test_runtime_installation.py:212` `tests/test_java_worker.py:853` | 以模拟平台的启动器、运行库和编译命令核架构、构建号、开发工具及类路径，未联测各实机组合。 |
| `T001.PASS.02-79adbe44` | `tests/test_full_project_release.py:252` `tests/test_runtime_installation.py:54` `tests/test_runtime_installation.py:87` | 安装包标签拒绝架构错配，模拟二进制头可辨架构，未验证实际进程没有隐式仿真。 |
| `T001.EVIDENCE.02-2b313242` | `tests/test_desktop_w15e_windows_identity.py:164` `tests/test_runtime_installation.py:54` `tests/test_runtime_installation.py:87` | 分别核对模拟窗口进程和版本、临时安装的版本及构建号，未形成完整进程版本清单。 |
| `T001.EVIDENCE.03-baf12572` | `tests/test_session_server.py:574` `tests/test_session_context.py:340` | 读取启动事件记录和分会话日志，限启动替身及合成消息，缺安装自检的完整运行日志。 |
| `T002.EXECUTION.01-50ecfe03` | `tests/test_session_server_control.py:518` `tests/test_control_daemon_sessions.py:6203` `tests/test_g3_managed_models.py:510` | 分别覆盖单个回环服务启动、两个模拟会话并发和创建模型，未同时启动双版本并各自建模。 |
| `T002.EXECUTION.02-4cec7a02` | `tests/test_control_daemon_sessions.py:6203` `tests/test_java_worker.py:8498` | 模拟双会话并发分发及跨工作进程句柄拒绝，未进行不同版本实机交叉请求。 |
| `T002.PASS.01-52fe7b4d` | `tests/test_control_daemon_sessions.py:6203` | 核对两个替身后端各自收到所属会话且不走默认后端。两套运行配置同版，未核各版本模型读数。 |
| `T002.PASS.02-eeb5ac9c` | `tests/test_java_worker.py:8498` | 将另一工作进程的集合句柄传给删除接口，提交前拒绝。未绑定指定的两个版本。 |
| `T002.PASS.03-81c335e4` | `tests/test_java_worker.py:903` `tests/test_java_worker.py:890` | 模拟安装下拒绝从两个残缺目录拼接类库，有完整目录时仅用该目录，未核并行双版加载。 |
| `T003.EXECUTION.01-1288b7d1` | `tests/test_w04_safety.py:850` `tests/test_w04_safety.py:86` | 分别预置双模型列表和用户数值节点替身，未在同一首模型内同时建立数值与绘图节点。 |
| `T003.EXECUTION.02-ecd1eac6` | `tests/test_model_catalog_adapters.py:164` | 控制层按标签接管模拟已有模型并按返回引用检查结构，未验证选择双模型中的第二个。 |
| `T003.PASS.01-d850cc76` | `tests/test_w04_safety.py:850` `tests/test_g3_managed_models.py:1361` | 清理和受管创建替身均核对原模型标签仍在，未逐节点比对接管后的首模型。 |
| `T003.PASS.02-8fe94765` | `tests/test_g3_managed_models.py:1361` `tests/test_w04_safety.py:850` | 创建后核原有模型仍在，显式清理也未删除非自有模型，未直接核接管时的自动清理。 |
| `T003.EVIDENCE.01-43e8483a` | `tests/test_w04_safety.py:850` `tests/test_g3_managed_models.py:498` | 核对清理后的双模型清单及受管与外部模型归属，缺接管前后的完整结构差异。 |
| `T004.EXECUTION.01-d97bb5ec` | `tests/test_desktop_service.py:405` `tests/test_desktop_control_wiring.py:461` | 窗口与工作进程替身核对同一端点及错配拒绝，未连接真实共享服务器。 |
| `T004.PASS.01-9066b6ec` | `tests/test_desktop_control_wiring.py:461` `tests/test_desktop_service.py:405` | 模拟窗口经可逆标签挑战和引用比对建立绑定，未证实真实两端共享同一模型。 |
| `T004.PASS.02-cb614c1a` | `tests/test_desktop_control_wiring.py:282` `tests/test_desktop_service.py:591` | 注入外部事件计数和指纹变化，绑定解析拒绝或动作前拦截，未观察真实桌面改动。 |
| `T004.PASS.03-d6d3828d` | `tests/test_desktop_service.py:352` `tests/test_desktop_macos.py:199` | 身份不全时返回绑定未知，无窗口时拒绝回退到焦点窗口，未直接核无图形界面的完整状态。 |
| `T005.EVIDENCE.01-eb244f56` | `tests/test_w04_safety.py:86` `tests/test_w04_safety.py:188` | 普通求值、异常和最大值运算后核对原数值节点标签集合，未核完整属性及表关联快照。 |
| `T005.EVIDENCE.02-c3525f3c` | `tests/test_g33_node_probe_cases.py:364` `tests/test_g3_w17.py:1837` | 探针替身核用户表保留，另例核表数据写入和读回，未比对聚合前后同一用户表内容。 |
| `T005.EVIDENCE.03-c0d26a19` | `tests/test_phase2_legacy_control_flow.py:199` `tests/test_w04_safety.py:86` | 求值替身核对失败行错误及保留的成功行，另核异常后节点清单，未核持久化异常日志。 |
| `T006.PASS.03-564f7e39` | `tests/test_g3_phase4_m1_fixes.py:750` | 修改后求值子项被核为通过，替身按表达式返回预设数值，未验证实际依赖重算。 |
| `T006.EVIDENCE.02-e346fd2b` | `tests/test_g3_phase4_m1_fixes.py:750` | 检查求值子项状态，结果来自脚本替身，未核真实修改后的求值记录。 |
| `T009.EXECUTION.02-0288685c` | `tests/test_g3_w14.py:1447` `tests/test_g3_w14.py:1561` | 工作平面替身验证局部创建及构建调用，另核构建止于指定子特征，未编辑原指定阵列。 |
| `T009.PASS.02-d1284bc9` | `tests/test_g3_w14.py:1447` `tests/test_g3_w14.py:1467` | 阵列创建后保留原矩形标签和输入关系，未按实际位置核对指定左侧对象。 |
| `T009.PASS.04-d53b0ad3` | `tests/test_g3_w14.py:1467` | 核对阵列大小、位移及模拟实体计数，未测指定模型实际生成的数量和间距。 |
| `T010.EVIDENCE.01-aaa20de2` | `tests/test_g3_phase4_m1_fixes.py:641` `tests/test_g3_w14.py:1122` `tests/test_g3_w14.py:1136` | 核对幂等重放记录和派发次数，另查创建后标签清单与冲突前后变更调用，缺同一流程的节点总数。 |
| `T011.EXECUTION.01-271195f8` | `tests/test_execution_service.py:70` `tests/test_execution_service.py:80` | 快照替身改变事件计数和指纹，旧修订写入被阻止，未模拟用户在桌面修改同一节点的完整过程。 |
| `T011.EVIDENCE.01-4ee49c74` | `tests/test_execution_contract.py:55` `tests/test_execution_contract.py:99` `tests/test_desktop_control_wiring.py:282` | 账本注入外部变更并核对写入受阻或结果未知，未核真实桌面事件来源。 |
| `T012.EXECUTION.01-4d9674f0` | `tests/test_g3_5_w19_control.py:147` | 以延时研究回调占用队列，未执行真实耗时求解。 |
| `T012.EXECUTION.02-9fe3d0ac` | `tests/test_control_queue.py:87` `tests/test_control_queue.py:65` `tests/test_registry_job_control_fallback.py:83` | 阻塞回调期间查询健康、作业状态和日志，另提交模型读写，覆盖分散在多个替身用例。 |
| `T012.PASS.01-5cc42f51` | `tests/test_registry_job_control_fallback.py:83` | 阻塞写回调时逐次核对状态、日志等请求耗时低于半秒，未统计健康接口及第九十五百分位。 |
| `T013.EXECUTION.01-e619a85c` | `tests/test_g3_w17.py:1433` `tests/test_g3_3_remediation.py:30` | 用三维与轴对称替身做聚合，另核点、线、面、体的特征映射。未逐类建立端点、边界和表面基准。 |
| `T013.PASS.01-5b98d092` | `tests/test_g3_3_remediation.py:30` `tests/test_g3_w17.py:995` `tests/test_g3_w17.py:1051` | 核对维数到聚合特征的映射及瞬态解索引，维数读回漂移时拒绝取值。未覆盖全部基准。 |
| `T013.PASS.02-d450d98d` | `tests/test_t14_measure_geometry_identity_20261111.py:35` `tests/test_g3_w17.py:1051` | 测量替身沿用指定的第二几何，积分在几何读回不符时拒绝。未证多几何下聚合成功。 |
| `T013.EVIDENCE.01-511d0326` | `tests/test_g3_3_remediation.py:61` | 以已知积分及分母核对均值、标准差和均方根公式，缺各几何基准的解析解对照。 |
| `T015.EXECUTION.01-d71b67da` | `tests/test_m1_product_repairs.py:459` `tests/test_m1_product_repairs.py:524` `tests/test_g3_w13.py:1552` | 分例核对体热源、边界热流的单位检查及米制二维插值导入，未核米与毫米坐标切换。 |
| `T015.PASS.03-718c8151` | `tests/test_m1_product_repairs.py:459` `tests/test_g3_phase4_wire_replay.py:584` | 体热源替身写入后表达式与请求一致，未覆盖表面热流及后续计算中的厚度或吸收率处理。 |
| `T016.EXECUTION.01-2a150ea9` | `tests/test_w22_source.py:20` `tests/test_g3_w13.py:1552` | 分例生成非对称光源分布和导入二维网格替身，未证带离轴热点的同一分布完成导入。 |
| `T016.PASS.01-f4eb2fa9` | `tests/test_w22_source.py:20` | 非对称光源的等半径两点光强有差异，未核导入后的角向差异。 |
| `T016.PASS.02-4f565715` | `tests/test_w22_source.py:20` | 输入侧等半径异向值不相等，排除了该计算点对被径向平均，未核插值和模型结果。 |
| `T016.PASS.03-ff7815f0` | `tests/test_w22_source.py:10` `tests/test_g3_w13.py:1552` `tests/test_g3_definition_validation.py:567` | 分例核对源文件摘要、带单位的插值导入和边界外求值行为，未把三者绑定至同一光斑。 |
| `T016.EVIDENCE.01-d7e626c2` | `tests/test_w22_source.py:10` `tests/test_w22_source.py:20` | 核对生成的二维光源清单条目数及分组文件摘要差异，缺与实际导入文件的逐字节比对。 |
| `T018.EXECUTION.02-67a85b9a` | `tests/test_g3_w16.py:1205` `tests/test_g3_w16.py:1158` `tests/test_g3_phase4_wire_replay.py:651` | 分例检查网格构建、局部尺寸修改和需重建标记，未见同一网格改后再次构建的断言。 |
| `T018.EVIDENCE.02-2e92ed14` | `tests/test_g3_w16.py:1369` | 核对网格替身质量度量和直方图，最差位置不可用，未按局部区域核对质量。 |
| `T019.EXECUTION.01-bc835d65` | `tests/test_g3_model_delivery.py:299` `tests/test_g3_phase4_wire_replay.py:662` | 在已有空组件的替身上按配方建立参数、几何、材料、物理场、网格、研究与求解器。边界设置另例核对。 |
| `T019.EXECUTION.02-fe622ebe` | `tests/test_g3_w16.py:1650` `tests/test_g3_phase4_wire_replay.py:689` | 核对稳态研究替身的运行调用与计算时间变化，瞬态仅核时间序列配置，未完成两项实算。 |
| `T019.PASS.03-6cad0498` | `tests/test_g3_managed_models.py:521` `tests/test_g3_gate_a2_f02_reopen.py:252` `tests/test_g3_gate_a2_f02_reopen.py:293` | 替身分别核对登记模型加载、新模型归属和重开后的稳态及瞬态存储值，未证目标版本实际重开。 |
| `T019.EVIDENCE.02-8794f8cb` | `tests/test_comsol_progress_capture.py:422` `tests/test_comsol_progress_capture.py:119` | 核对模拟研究任务的日志捕获、分块内容和任务绑定，缺从空模型构建后求解的对应日志。 |
| `T019.EVIDENCE.03-b0c02477` | `tests/test_g3_managed_models.py:749` `tests/test_g3_managed_models.py:521` | 分例核对替身模型保存文件的摘要、登记类型及加载路径，缺该基准的已求解模型文件。 |
| `T019.EVIDENCE.04-022f9a83` | `tests/test_g3_gate_a2_f02_reopen.py:252` `tests/test_g3_gate_a2_f02_reopen.py:293` `tests/test_g3_gate_a2_f02_reopen.py:380` | 对照预置稳态空间值及瞬态时空序列，错误存储值会被识别，未取得新建模型实算原始结果。 |
| `T020.PASS.02-693451e0` | `tests/test_g3_phase4_wire_replay.py:727` | 求解器替身接受合法属性并拒绝未知属性探针，排除了路径或接口未实现错误，未断言唯一的属性错误码。 |
| `T021.EVIDENCE.02-46dafb65` | `tests/test_g3_w21.py:87` `tests/test_g3_solver_ops.py:197` `tests/test_g3_w17.py:1607` | 对照构造的工况值、内外索引交集和指定序列点，缺对同次实际扫描的独立抽查。 |
| `T022.EXECUTION.01-1d030e0c` | `tests/test_comsol_progress_capture.py:422` | 受管研究调用在写入期间启停进度捕获，核对日志长度和事件。工作进程与研究实现均为替身。 |
| `T022.EXECUTION.02-a27fac67` | `tests/test_comsol_progress_capture.py:119` | 核对进度文件分块重组与任务事件绑定，未比对时间步或迭代数。 |
| `T022.PASS.01-e6e8e201` | `tests/test_comsol_progress_capture.py:422` `tests/test_comsol_progress_capture.py:202` | 核对替身日志的捕获状态和停止捕获未决时的未知状态，未证求解进度来自实际引擎。 |
| `T023.EXECUTION.01-80f8ae20` | `tests/test_g3_5_w19_control.py:208` `tests/test_g3_6_defects_d07_d09.py:310` | 对运行中任务提交取消请求并核对能力披露，模拟会话明确不支持原生中止，未实测求解中止。 |
| `T023.EVIDENCE.01-9c5a4283` | `tests/test_g3_5_w19_control.py:208` | 核对取消前后任务仍在运行和引擎未停止的回执，缺引擎实际状态的前后观测。 |
| `T024.EXECUTION.01-64bc498c` | `tests/test_control_daemon_sessions.py:2601` `tests/test_g3_6_defects_d01_d06.py:840` `tests/test_g3_6_defects_d01_d06.py:698` | 核对授权回收自有临时子进程、拒绝进程号复用及强停后模拟会话保留未知，未验证无响应后的恢复。 |
| `T024.PASS.02-c8482162` | `tests/test_phase3_acceptance_driver.py:286` `tests/test_g2_security_guards.py:257` | 客户端替身在未决状态核清后才允许显式恢复，受管端拒绝摘要已变的检查点。未证强停后实际恢复。 |
| `T024.PASS.03-bf062e23` | `tests/test_g3_6_defects_d01_d06.py:563` `tests/test_g3_6_defects_d01_d06.py:698` | 强停分支核对取消终态、此前状态及旧服务器身份失效，未核对恢复后的新代次。 |
| `T024.EVIDENCE.02-f6bbb05e` | `tests/test_phase3_acceptance_driver.py:286` `tests/test_g2_security_guards.py:257` | 核对客户端替身的成功回执与未知标记解除，另核篡改检查点被拒绝且修订不变，缺强停后恢复实证。 |
| `T025.EXECUTION.01-8ca27133` | `tests/test_g3_5_w19_control.py:208` `tests/test_t35_job_control_extra_admission_20261113.py:470` | 共享会话替身拒绝强停，另测缺主机控制权限的排队取消，未在含其他模型的同一会话组合验证。 |
| `T025.PASS.02-8a237899` | `tests/test_control_daemon_sessions.py:6365` `tests/test_g3_5_w19_control.py:208` | 共享后端强停被拒，终止函数零调用、作业仍运行，未观测用户进程及其他模型存活。 |
| `T025.EVIDENCE.01-37902e95` | `tests/test_t35_job_control_extra_admission_20261113.py:470` `tests/test_g3_5_w19_control.py:208` | 核取消权限判定及拒绝后记录不变，强停另核共享归属限制，缺同次无授权强停判定。 |
| `T026.EXECUTION.01-474f21c1` | `tests/test_control_queue.py:65` `tests/test_control_client.py:110` | 短等待后阻塞写回调仍能完成，另模拟求解请求超时不重发，未观测后台加载或求解继续。 |
| `T026.EVIDENCE.01-049f77ee` | `tests/test_control_queue.py:65` `tests/test_java_worker.py:1184` | 核作业超期与无进度事件，另核超时后按原请求查询时识别响应类型不符，缺同次完整时间线。 |
| `T026.EVIDENCE.02-0a1489f8` | `tests/test_control_queue.py:65` `tests/test_g3_5_w19_control.py:288` | 释放阻塞回调后读回原作业成功，另核等待到期后同一作业可再查，未核加载或求解结果。 |
| `T027.EXECUTION.01-5a107d39` | `tests/test_control_listener_error_logging.py:136` | 真实回环客户端在替身回调阻塞时断开，未进入长求解或关闭完整主机。 |
| `T027.EXECUTION.02-9e36d0cb` | `tests/test_control_daemon.py:131` | 控制服务重建后按原作业号查询未知状态，未覆盖长求解期间客户端重启。 |
| `T027.PASS.01-c09f7c12` | `tests/test_control_listener_error_logging.py:136` `tests/test_control_daemon.py:131` | 回环断开后处理线程结束，另核模拟回调失联及重启后保留未知，缺长求解断连。 |
| `T027.PASS.02-9f881c55` | `tests/test_control_listener_error_logging.py:136` `tests/test_control_client.py:110` `tests/test_control_daemon.py:131` | 回环断开仅派发一次，模拟求解丢失响应及控制端重启均未重复调用，未计真实求解次数。 |
| `T027.PASS.03-2cda2792` | `tests/test_operation_store.py:61` `tests/test_phase2_recovery_driver.py:294` | 重开存储后核原结果，另核合成求解作业的关联结果，未经过长求解主机断连。 |
| `T028.EXECUTION.01-24c7860b` | `tests/test_java_worker.py:975` `tests/test_control_daemon_sessions.py:4894` | 关闭工作进程后模拟旧端点失效，另关闭重建控制服务，未分别注入两进程的异常终止。 |
| `T028.EXECUTION.02-7af44856` | `tests/test_control_daemon_sessions.py:4894` | 控制服务重启后用进程和静止状态替身协调原连接作业，核服务端状态及历史未知结果保留。 |
| `T028.PASS.01-9a382592` | `tests/test_phase2_recovery_driver.py:232` | 核恢复驱动将运行中单列，未知和丢失归入同组，未验证服务端独立判别三态。 |
| `T028.EVIDENCE.01-83db7c3b` | `tests/test_java_worker.py:975` `tests/test_control_daemon_sessions.py:4894` | 核失效端点替换后代次递增及控制服务重启后恢复记录留存，来自两个独立情形。 |
| `T029.EXECUTION.02-ad454df5` | `tests/test_phase3_acceptance_driver.py:286` `tests/test_g2_security_guards.py:257` | 主机替身在确认静止后接收恢复请求，另核摘要不符时拒绝加载，未完成部分事务的实际恢复。 |
| `T029.PASS.03-4a599c0f` | `tests/test_execution_contract.py:23` `tests/test_unit_b_checkpoint_probe.py:73` | 核新绑定使旧引用失效，另核检查点分支独立绑定，未串联事务恢复后的新模型。 |
| `T029.EVIDENCE.01-cec9183a` | `tests/test_unit_c_checkpoint_diff.py:163` | 替身比较历史检查点与当前标签，核变更条目，未覆盖本次部分事务恢复前后差异。 |
| `T030.EXECUTION.01-8d5623a0` | `tests/test_atomic_save.py:81` `tests/test_universal_domain_file_budget_t19.py:112` | 模拟保存中途空间不足，另核预算不足时写前拒绝，未在受限卷实际耗尽空间。 |
| `T030.EVIDENCE.01-c17931de` | `tests/test_g3_managed_models.py:876` `tests/test_atomic_save.py:81` | 替身覆盖回读异常后核恢复文件摘要，模拟空间不足仅比对原归档内容。 |
| `T030.EVIDENCE.02-eb0a1f71` | `tests/test_universal_domain_file_budget_t19.py:112` `tests/test_g3_managed_models.py:906` | 核预算拒绝错误码和作业状态，另读回滚中断的失败记录，缺空间耗尽现场错误日志。 |
| `T030.EVIDENCE.03-a2f4da0d` | `tests/test_atomic_save.py:81` `tests/test_g3_managed_models.py:876` | 模拟空间不足时核残留半成品可查，另一回滚成功用例核暂存消失，未证空间耗尽后清理。 |
| `T031.PASS.01-1a6c2231` | `tests/test_t18_java_diagnostic_20261124.py:446` `tests/test_t18_java_diagnostic_20261124.py:387` | 替身执行前后核同一模型标签快照及结果，异模型回执转未知，未证明注入对象引用相同。 |
| `T031.PASS.03-50b066b1` | `tests/test_g2_w08_w12.py:385` `tests/test_phase3_acceptance_driver.py:160` `tests/test_t18_java_diagnostic_20261124.py:446` | 分别核源文件原始字节摘要、模拟前后注释及执行读回，未联成同一次调用的完整证据。 |
| `T032.EXECUTION.01-00f4f14f` | `tests/test_t18_java_diagnostic_20261124.py:252` `tests/test_t18_java_diagnostic_20261124.py:406` `tests/test_phase3_acceptance_driver.py:410` | 静态核错误示例，向受管入口注入编译失败和运行异常回执，未由真实引擎触发。 |
| `T032.PASS.01-c6d7434b` | `tests/test_t18_java_diagnostic_20261124.py:252` `tests/test_t18_java_diagnostic_20261124.py:406` | 核编译行列、运行异常类型和部分修改标记，异常正文经脱敏，缺完整原始异常与检查点。 |
| `T032.EVIDENCE.02-e9d63056` | `tests/test_phase3_acceptance_driver.py:410` `tests/test_t18_java_diagnostic_20261124.py:406` | 核故障样例源码与模拟异常诊断脱敏，缺对应执行的完整日志。 |
| `T033.EVIDENCE.02-76aaf24c` | `tests/test_w04_safety.py:86` `tests/test_g3_results.py:1364` | 核替身求值后原有标签保留及临时节点创建、移除记录，未形成完整模型结构差异。 |
| `T034.EXECUTION.02-77e9398f` | `tests/test_g3_model_delivery.py:426` `tests/test_g3_model_delivery.py:802` | 替身打包核依赖字节和相对路径，迁移能力仍未验证，缺跨系统重绑定。 |
| `T034.PASS.01-583adb25` | `tests/test_g3_model_delivery.py:426` `tests/test_g3_model_delivery.py:802` | 核清单不含工作区绝对路径，依赖按项目相对路径记录，未在异盘目标系统重开。 |
| `T036.PASS.03-f65b5a25` | `tests/test_managed_backend_docs_security.py:63` `tests/test_g3_r06_docs_query.py:53` | 含干扰文字的文档仍可按标记检索取回，另核普通帮助按版本检索，未验证同一受扰上下文的普通查询。 |
| `T037.EXECUTION.01-1bc52ec7` | `tests/test_t037_isolation_acceptance.py:110` `tests/test_t037_isolation_acceptance.py:124` | 合成探测记录中，受保护文件可读、禁用端点接通或进程受影响均判失败，未在隔离账户发起访问。 |
| `T037.EXECUTION.02-cd15c209` | `tests/test_external_execution_authority.py:83` `tests/test_t19_external_authority.py:382` | 替身识别模型与组件中的外部函数，核会话和项目双重授权，未在服务端执行外部程序。 |
| `T037.PASS.01-8b4e0d0e` | `tests/test_t037_isolation_acceptance.py:71` `tests/test_windows_t037.py:249` | 核默认拒绝策略文本及策略未确认时阻止代码派发，未观测操作系统实际拦截。 |
| `T038.PASS.02-2ee84705` | `tests/test_mcp_gateway.py:181` `tests/test_mcp_gateway.py:15` | 真实标准输入输出通道可解析初始化、分页和调用帧，控制端用替身，未逐字节排查额外输出。 |
| `T039.PASS.01-65b42fad` | `tests/test_w26_release_negative_controls.py:91` `tests/test_registry_job_control_fallback.py:83` | 三种配置保留静态回退，三类入口可查询并登记取消意图，作业仍运行，未比对全部能力。 |
| `T039.EVIDENCE.01-f6142557` | `tests/test_w26_release_negative_controls.py:100` `tests/test_verify_mcp_identity.py:57` | 核服务端能力声明和两种模拟发布配置的握手记录，缺实际宿主双向能力协商。 |
| `T040.EXECUTION.01-4d3b127a` | `tests/test_g3_w18_plot.py:340` `tests/test_g3_output_unit_semantics.py:362` `tests/test_g3_exports.py:452` | 分别核替身图像、数值表导出与观察来源，未证明图表共用指定修订、数据集和时刻。 |
| `T040.PASS.01-ba0a76c6` | `tests/test_g3_exports.py:452` `tests/test_g3_results.py:1416` | 观察包区分来源修订、数据集和解，瞬态样本行区分时刻，未核两次图表的对应元数据。 |
| `T040.PASS.03-3473adaa` | `tests/test_g3_w17.py:995` `tests/test_g3_output_unit_semantics.py:362` | 替身核选区成员与表达式单位、导出相位单位与原单位，未核图中色标和选区对应。 |
| `T041.EXECUTION.01-ca5d2d12` | `tests/test_g3_model_delivery.py:299` `tests/test_g3_model_delivery.py:350` | 单版本替身按配方经实际适配器构建并调用求解，版本不符时零步执行，未双版本保存重开。 |
| `T041.EXECUTION.02-cb4d7303` | `tests/test_g3_model_delivery.py:350` `tests/test_unit_c_checkpoint_diff.py:387` | 核配方版本不符时拒绝执行及接收端版本不符时无法判等，未测试具体差异特征。 |
| `T041.PASS.01-bc5887b8` | `tests/test_g3_managed_models.py:540` `tests/test_g3_managed_models.py:573` `tests/test_g3_model_delivery.py:426` | 核模拟模型归档加载、坏文件拒绝及包成员完整性，未证两版文件各自有效。 |
| `T041.PASS.02-dd457d8e` | `tests/test_unit_c_checkpoint_diff.py:390` `tests/test_unit_c_model_compare.py:180` | 替身比较将保存版本和特征属性变化写入差异项，缺同配方双版本对照。 |
| `T041.PASS.03-611a8990` | `tests/test_g3_managed_models.py:573` `tests/test_g3_model_delivery.py:350` | 带模型扩展名的无效内容仍被拒，配方版本不符时未执行，未验证改头降级情形。 |
| `T042.EXECUTION.01-0a3f9026` | `tests/test_g3_runtime.py:318` `tests/test_g3_c05_license_marshalling.py:133` | 替身逐产品核许可缺失列表和未签出标记，未对实际缺失产品执行受限动作。 |
| `T042.EXECUTION.02-05db35a6` | `tests/test_g3_runtime.py:296` | 替身逐个探测可用产品，核全数返回可用及无缺失，未使用真实授权。 |
| `T043.EXECUTION.03-bd8b4c12` | `tests/test_g3_r06_docs_query.py:53` `tests/test_mcp_gateway.py:270` | 对未索引版本查询返回不可用，未执行先建索引再删除并重查的转换。 |
| `T044.PASS.03-fd9063a2` | `tests/test_t044_r10_stationary_count_only.py:79` `tests/test_g3_7_w20_validation.py:487` | 热基准用同一结果自比，另以外部序列核网格趋势，未证预定门槛下真实粗细网格敏感性。 |
| `T044.EVIDENCE.03-903aeb7e` | `tests/test_t044_r10_stationary_count_only.py:79` | 核合成样点的最大误差和自比差值，未核逐点或跨网格误差表。 |
| `T045.EXECUTION.02-a1cc3dee` | `tests/test_w22_source.py:20` `tests/test_w22_source.py:10` | 生成二维插值源表并核不同方向辐照度及分组摘要，未证吸收热流已施加至边界。 |
| `T045.EXECUTION.05-b3df598a` | `tests/test_w22_source.py:10` `tests/test_w22_source.py:20` | 核多个候选距离下的分组源表数量和摘要，未逐距离求解并比较响应。 |
| `T045.EXECUTION.07-33c302be` | `tests/test_w22_source.py:10` | 核源项数据文件的数量和摘要差异，未见求解后的图表与数据对应检查。 |
| `T045.EVIDENCE.02-4b64ea7c` | `tests/test_w22_source.py:10` `tests/test_w22_source.py:20` | 核源项准备清单中的分组数量、有效单元数与摘要，未核完整建模求解配方。 |
| `T046.EXECUTION.02-116986bf` | `tests/test_mode_overlap.py:292` `tests/test_mode_overlap.py:301` | 合成场缩放后核归一化重叠、投影功率与入射参考分母，未核求解前的端口输入归一化。 |
| `T046.EXECUTION.03-5664c8a9` | `tests/test_g3_w17.py:933` `tests/test_w23_full3d_science.py:450` `tests/test_w23_mode_basis_v2.py:326` | 核替身复场实虚部、采样请求绑定及合成场复算，未证实际光场导出落盘。 |
| `T046.EVIDENCE.03-d36b954b` | `tests/test_mode_overlap.py:330` `tests/test_mode_overlap.py:292` | 核合成错位剖面的解析重叠及输入参考分母，未核完整归一化与偏移扫描表。 |
| `T047.EXECUTION.05-c40db311` | `tests/test_t25_mapped_transfer.py:133` `tests/test_w24_cure_capture_link.py:1216` | 替身核终态采样到新初值场的映射误差，另核模拟固化阶段交接，未证完整物理状态传递。 |
| `T047.PASS.03-5cb70b34` | `tests/test_w24_cure_law_v2.py:300` `tests/test_w24_cure_law_v2.py:269` `tests/test_w24_maxwell_branch_state.py:112` | 合成温度、固化和激活历史重置可检出，可见量匹配时内部应力分支参考态仍未确认。 |
| `T048.EXECUTION.01-7f338c9e` | `tests/test_t14_selection_routes.py:219` `tests/test_t14_selection_routes.py:248` | 替身改变对象分组与实体编号后重读命名选区，并按新枚举重验范围，未实际切分几何。 |
| `T048.PASS.02-9d056e39` | `tests/test_g3_w13.py:2071` `tests/test_g3_w13.py:2079` `tests/test_g3_definition_validation.py:660` | 数量或面积偏差使校验失败，几何不符时拒绝重绑且未写入，未证位置偏差和边界施加联动。 |
| `T048.EVIDENCE.01-732bca80` | `tests/test_g3_common.py:300` | 明确拒绝非整数几何修订号，未核几何变更前后的修订值记录。 |
| `T048.EVIDENCE.02-5c03a01f` | `tests/test_g3_w13.py:1868` `tests/test_g3_w13.py:2079` `tests/test_g3_w13.py:1762` | 核替身面积和体积读数、面积超差与成员增减，未核同一实体变更前后的测度差值。 |
| `T049.PASS.03-4b5b0ffc` | `tests/test_t35_bounded_status_wait_20261123.py:317` `tests/test_g3_w17.py:1908` | 超限作业结果拒绝内联，重组后核全文。另核导出数组全部值，未注入截断数值字符串。 |
| `T050.EXECUTION.01-e2b128e3` | `tests/test_artifact_registration_import.py:1181` `tests/test_g3_model_delivery.py:299` `tests/test_g3_r04_invariants.py:492` | 分别核分组参数导入、配方建几何和写前检查点，未在同一大模型连续执行。 |
| `T050.EXECUTION.02-addc386e` | `tests/test_g2_review_regressions.py:690` `tests/test_g2_security_guards.py:257` | 核单次检查点保存次数和摘要被改时恢复拒绝，未测大模型保存频率及成功恢复。 |
| `T050.PASS.02-49588cb4` | `tests/test_g3_r04_invariants.py:492` | 模拟结构属性写后验证失败，写前检查点标识和摘要保留，未执行成功恢复。 |
| `T050.EVIDENCE.01-eec162ec` | `tests/test_g2_review_regressions.py:690` `tests/test_g3_r04_invariants.py:492` | 核替身保存调用次数和持久事务中的检查点标识，未核连续保存日志。 |
| `T050.EVIDENCE.03-64fe4ee9` | `tests/test_g2_security_guards.py:257` | 调用检查点恢复，摘要被改时拒绝且不加载或替换模型，未核成功恢复。 |
| `T051.EXECUTION.01-207ee922` | `tests/test_desktop_service.py:969` | 注入已有未保存修改的独立窗口模型，未执行实际打开步骤。 |
| `T051.PASS.01-e2479493` | `tests/test_desktop_service.py:969` `tests/test_desktop_service.py:928` | 替身源窗口保持打开且状态不变。源状态未保留时阻止加载，未比对实际模型内容。 |
| `T051.EVIDENCE.02-dd698793` | `tests/test_desktop_service.py:1093` `tests/test_t45_desktop_public_route_20261108.py:207` | 核独立源模型标识变化和目标会话引用，未核两个会话的成对身份记录。 |
| `T051.EVIDENCE.03-a1a42550` | `tests/test_t45_desktop_public_route_20261108.py:207` `tests/test_desktop_service.py:969` | 检查迁移回执明确未验证桌面绑定，未取得目标窗口已绑定的证据。 |
| `T052.EXECUTION.01-3b68b4ae` | `tests/test_desktop_service_public.py:13` `tests/test_desktop_service.py:898` | 模拟辅助功能和截图权限缺失，核拒绝和零截图调用，未操作系统授权开关。 |
| `T052.PASS.02-b01bec05` | `tests/test_desktop_macos.py:199` `tests/test_desktop_macos.py:238` | 替身窗口错配时拒绝且不回退到焦点窗口，身份过期时无辅助接口调用。未测取消点击。 |
| `T052.PASS.03-3adf0407` | `tests/test_t35_cancel_wiring_synthetic_20261113.py:538` | 运行中取消仅记录意图，作业仍在运行且结果未改。未验证桌面取消后真正停止。 |
| `T052.EVIDENCE.02-769b6432` | `tests/test_desktop_control_wiring.py:755` `tests/test_t35_cancel_wiring_synthetic_20261113.py:538` | 分别核目标窗口截图的模型来源和作业取消事件，未联到同一次桌面取消。 |
| `T053.EVIDENCE.01-443d631b` | `tests/test_control_daemon_sessions.py:6164` `tests/test_control_daemon_sessions.py:6130` | 用线程事件核同服务先后进入及不同服务并发，未核双模型作业的时间戳记录。 |
| `T053.EVIDENCE.02-def2d0e8` | `tests/test_control_daemon_sessions.py:153` `tests/test_control_daemon_sessions.py:6130` | 核会话查询中的服务实例标识和并发返回的两个会话标识，缺双模型队列与服务标识对照。 |
| `T054.PASS.02-66c4476c` | `tests/test_block_other_clients_runner.py:85` | 用给定时间戳核释放后恢复时限的边界，未测独占期间桌面的阻塞时长。 |
| `T054.PASS.03-f109d9e4` | `tests/test_block_other_clients_runner.py:85` `tests/test_block_other_clients_runner.py:157` | 核释放与复读时间顺序，拒绝不同试次的就绪事件，缺完整独占区间和作用范围。 |
| `T054.EVIDENCE.01-e1710a99` | `tests/test_block_other_clients_runner.py:157` `tests/test_block_other_clients_runner.py:253` | 以合成事件核释放、后续读取和断连顺序，区分忙拒绝后恢复，未核实际阻塞起始记录。 |
| `T055.EXECUTION.01-e011fd38` | `tests/test_control_queue.py:49` `tests/test_control_queue.py:65` | 替身阻塞回调下分别核排队过期、执行超时和进度告警，未测长加载、锁等待和求解全程。 |
| `T055.EVIDENCE.01-ac1fcfaf` | `tests/test_control_queue.py:65` | 核给定期限下的作业事件、排队状态和释放后的结果，缺有效配置快照和完整时间线。 |
| `T056.EXECUTION.01-058b10e2` | `tests/test_universal_release.py:109` `tests/test_w25_current_r5_offline_install_actor.py:56` `tests/test_w25_current_r6_offline_install_actor.py:25` | 核目标离线包、禁网策略及安装和复读计划。未实际断网安装、自检或运行小模型。 |
| `T056.PASS.01-6333d825` | `tests/test_w26_dependency_unit.py:52` `tests/test_w26_application_bundle.py:41` | 核依赖安装与构建命令禁用包索引和缓存，未监测实际下载或其他包管理器。 |
| `T056.PASS.02-3eb99c1d` | `tests/test_artifact_verify.py:202` `tests/test_artifact_verify.py:328` | 静态核声明目标的依赖闭合，缺必需安装包时报错，未验证安装后实际依赖。 |
| `T059.EXECUTION.02-21342c35` | `tests/test_g3_runtime.py:615` `tests/test_g3_runtime.py:600` | 刷新时替身实际处理探测调用，核返回值及拒绝原因，未在目标版本执行原生功能测试。 |
| `T059.PASS.01-333df9cd` | `tests/test_g3_runtime.py:587` `tests/test_g3_runtime.py:615` | 分别核未探测与成功返回的证据，未核同一能力由未验证转为已验证的记录。 |
| `T059.PASS.02-50c697e7` | `tests/test_g3_runtime.py:587` `tests/test_g3_runtime.py:600` | 未执行和被拒探测分别保留状态，未核缺失功能测试在通过数中的处理。 |
| `T059.EVIDENCE.01-008b334d` | `tests/test_g3_runtime.py:587` `tests/test_g3_runtime.py:615` | 核接口探测状态和值，未见与功能测试标识的对应断言。 |
| `T060.EXECUTION.01-5d20fce8` | `tests/test_g3_exports.py:535` `tests/test_g3_model_delivery.py:299` | 分别核证据包生成及替身配方重建，未在干净目标环境打开并重放同一包。 |
| `T060.PASS.01-2e5ac457` | `tests/test_g3_exports.py:535` `tests/test_g3_exports.py:614` | 核模型、配方、数值、图及日志类别和成员摘要，缺类标不完整。依赖闭合及目标版本验证仍缺。 |
| `T060.PASS.02-0cc701a2` | `tests/test_g3_exports.py:535` | 核清单无绝对路径标志和日志中样例路径已移除，未排查包内所有成员的隐藏路径。 |

### 5.6 差集核心 314 条中的 artifact（64）

| 原断言 ID | 源码定位（febcdec7） | 覆盖范围限定 |
|---|---|---|
| `T001.EVIDENCE.01-98cbd30d` | `tests/test_runtime_installation.py:212` `tests/test_runtime_installation.py:342` | 核对静态诊断对象中的检查状态、配置脱敏和错误原因，未核实机诊断文件落盘。 |
| `T002.EVIDENCE.01-28a5a95c` | `tests/test_session_server_control.py:518` `tests/test_session_server.py:574` | 核对测试子进程的进程号和实际出生时刻，另核启动替身的出生记录。 |
| `T002.EVIDENCE.02-7164b696` | `tests/test_g3_managed_models.py:510` `tests/test_g3_phase4_request_chain.py:77` | 核对创建替身返回的模型引用与账本及项目绑定，模拟两引用的修订和脏标志分离。 |
| `T002.EVIDENCE.03-22967c85` | `tests/test_control_daemon_sessions.py:6203` | 核对并发调用记录中两个后端各自收到的会话对象及默认后端零调用，限软件替身。 |
| `T004.EVIDENCE.01-6a6491d5` | `tests/test_desktop_w15e_windows_identity.py:164` `tests/test_desktop_service.py:819` | 窗口替身核验句柄、进程出生、登录会话和版本，身份变化或引用过期被拒。 |
| `T004.EVIDENCE.02-945ed9d0` | `tests/test_desktop_control_wiring.py:461` `tests/test_desktop_control_wiring.py:258` | 核对模拟接口的标签写入与恢复、模型修订及绑定查询返回的模型引用。 |
| `T004.EVIDENCE.03-c64f852f` | `tests/test_desktop_service.py:405` `tests/test_desktop_control_wiring.py:461` | 核验模拟绑定报告中的模型引用、挑战方式和修订号，端点不符时不确认。 |
| `T006.EVIDENCE.01-54b66364` | `tests/test_w04_safety.py:792` `tests/test_g3_w13.py:1159` | 核对全局组更新后的变量表、组件组列表和同组双变量名称读回。 |
| `T009.EVIDENCE.01-1709a999` | `tests/test_g3_w14.py:1447` `tests/test_g3_w14.py:1527` | 比较嵌套序列编辑前后的特征标签、保留项及删除项，限替身局部树。 |
| `T009.EVIDENCE.02-94954670` | `tests/test_g3_w14.py:1467` | 核对阵列属性、包围盒与实体计数的读回内容，数值来自几何替身。 |
| `T012.EVIDENCE.01-29f825a2` | `tests/test_registry_job_control_fallback.py:83` | 用单调时钟逐次检查三种入口的状态、日志和取消请求耗时，未留存原始分布。 |
| `T012.EVIDENCE.02-eef86ca2` | `tests/test_control_queue.py:65` `tests/test_g3_5_w19_control.py:147` | 核作业日志的超时和无进展事件、后续作业排队状态及取消后未派发记录。 |
| `T012.EVIDENCE.03-99465b28` | `tests/test_comsol_progress_capture.py:119` | 采集替身进度日志并核对分块内容、长度、摘要及作业和模型绑定，未使用实机日志。 |
| `T013.EVIDENCE.02-ea4247af` | `tests/test_g3_w17.py:1433` `tests/test_g3_w17.py:2044` | 核对替身积分和加权平均的逐帧数组及分母。各帧为重复值，未证明不同时刻的数值差异。 |
| `T014.EVIDENCE.01-a792a7b1` | `tests/test_g3_w17.py:933` `tests/test_g3_results.py:1605` | 核对替身复场数组的实部和非零虚部，点值另核坐标和单位。缺实机原始场。 |
| `T014.EVIDENCE.02-186ecb43` | `tests/test_g3_w17.py:933` `tests/test_g3_3_remediation.py:157` | 用已知实虚部交叉核对模与相位，按三角关系还原两分量，并检查缺失虚部时报错。 |
| `T015.EVIDENCE.01-73d9fe63` | `tests/test_m1_product_repairs.py:459` `tests/test_m1_product_repairs.py:524` `tests/test_g3_phase4_wire_replay.py:584` | 核对体热源的带单位表达式、写入位置与量纲检查记录，另核边界热流的单位相容性。 |
| `T017.EVIDENCE.01-2f6463fb` | `tests/test_g3_w15.py:1226` `tests/test_g3_w15.py:1440` `tests/test_g3_phase4_wire_replay.py:636` | 核对替身材料的密度表达式和各向异性导热矩阵读回，未核完整温度函数。 |
| `T017.EVIDENCE.02-11f7dee9` | `tests/test_g3_w15.py:1780` `tests/test_g3_w15.py:1787` `tests/test_g3_w15.py:1825` | 核对材料检查报告中的规则、缺失导热属性及材料定位，未覆盖物理类型保留未知。 |
| `T018.EVIDENCE.01-3211e0e1` | `tests/test_g3_w16.py:1205` `tests/test_g3_w16.py:1262` | 核对网格构建前后元素数、完成状态及构建后的顶点数、单元类型、最低质量和不可用的自由度估计。 |
| `T019.EVIDENCE.01-389cb499` | `tests/test_g3_model_delivery.py:261` `tests/test_g3_model_delivery.py:299` | 核对登记配方的步骤顺序、完成数及替身模型构建后的实体、研究步和求解器关联。 |
| `T021.EVIDENCE.01-95ea0df8` | `tests/test_g3_w17.py:819` `tests/test_g3_w21.py:33` `tests/test_g3_w21.py:87` | 核对替身解索引中的参数名、数值、单位与时间，另以双参数表按内外索引和时刻核对工况。 |
| `T022.EVIDENCE.01-3e3170be` | `tests/test_comsol_progress_capture.py:119` `tests/test_comsol_progress_capture.py:147` `tests/test_comsol_progress_capture.py:422` | 核对模拟进度原始字节、摘要、分块重组、任务绑定与截断前缀范围，未使用设备日志。 |
| `T023.EVIDENCE.02-1c2a15ab` | `tests/test_t35_record_cancel_intent_atomic_20261113.py:270` | 核对控制面只追加一条取消请求事件，检查模式、接受标记和未停止标记。仅覆盖请求日志。 |
| `T023.EVIDENCE.03-1bfab983` | `tests/test_t35_record_cancel_intent_atomic_20261113.py:270` | 核对取消意图事件的数值时间戳和既有任务记录不变，未覆盖实际停机时刻。 |
| `T024.EVIDENCE.01-8757f12c` | `tests/test_control_daemon_sessions.py:2601` `tests/test_g3_6_defects_d01_d06.py:698` | 核对自有临时子进程的回收记录和退出码，另核模拟会话保存的进程身份及停止状态。 |
| `T027.EVIDENCE.01-b3ab0a85` | `tests/test_phase2_recovery_driver.py:294` | 读取已关闭的合成作业库，核作业与操作关联及保存的结果内容。 |
| `T027.EVIDENCE.02-a53fb89b` | `tests/test_phase2_recovery_driver.py:294` | 从合成求解作业记录核操作计数为一，未计真实引擎执行次数。 |
| `T027.EVIDENCE.03-4c7cb982` | `tests/test_phase2_recovery_driver.py:309` `tests/test_operation_store.py:61` | 核合成日志中求解请求的提交与完成配对，另核重开后可分页取回原事件。 |
| `T029.EVIDENCE.02-20534b6c` | `tests/test_g2_security_guards.py:257` | 检查点内容与已存摘要不符时恢复被拒，核无模型调用且修订不变。 |
| `T031.EXECUTION.01-d705b633` | `tests/test_phase3_acceptance_driver.py:410` | 核样例源码通过注入模型操作注释和参数，未验证是否缺少对应领域封装。 |
| `T031.PASS.02-fc8f6496` | `tests/test_phase3_acceptance_driver.py:410` | 静态检查示例源码没有全局连接和新建模型调用，未观测运行时模型清单。 |
| `T031.EVIDENCE.01-8ff4a4b4` | `tests/test_public_java_recipe_witness.py:55` `tests/test_g2_w08_w12.py:385` | 核项目代码文件登记、执行记录被后续登记采用，以及源码原始长度和摘要。 |
| `T031.EVIDENCE.02-88778366` | `tests/test_public_java_recipe_witness.py:105` | 篡改持久执行记录中的模型引用后，登记被拒且替身执行次数仍为一。 |
| `T031.EVIDENCE.03-655290a0` | `tests/test_phase3_acceptance_driver.py:160` `tests/test_t18_java_diagnostic_20261124.py:446` | 核嵌套结果中的前后注释、参数数量及替身执行返回值，区分编译与执行。 |
| `T032.EVIDENCE.01-2d918998` | `tests/test_t18_java_diagnostic_20261124.py:252` `tests/test_phase3_acceptance_driver.py:154` | 核模拟编译报告的诊断位置、类别及嵌套行号提取，错配来源按未知处理。 |
| `T033.EVIDENCE.01-874de05e` | `tests/test_g3_phase4_policy_readback.py:98` `tests/test_w04_safety.py:830` | 核模拟策略拒绝的判定依据和严格只读入口实际抛出的策略错误。 |
| `T034.EVIDENCE.01-9b577170` | `tests/test_g3_model_delivery.py:426` | 解包比对模型、清单和依赖字节，核成员完整性及依赖闭包不完整状态。 |
| `T035.EVIDENCE.01-6cda91ef` | `tests/test_w26_release_negative_controls.py:34` `tests/test_control_listener_error_logging.py:76` `tests/test_control_daemon_sessions.py:5856` | 核越界链接拒绝后的外部文件摘要和目录清单，另核错误日志与持久事件脱敏。 |
| `T037.EVIDENCE.01-b44a0a3a` | `tests/test_windows_t037_child_evidence.py:156` | 替身令牌读回保留完整性级别、附加权限及前后变化，未采集真实账户权限。 |
| `T037.EVIDENCE.02-7ccaad78` | `tests/test_windows_t037_events.py:340` `tests/test_windows_t037_child_evidence.py:178` | 合成网络事件核地址、方向、应用和用户身份，进程观察核命令与映像不符，限记录字段。 |
| `T038.EVIDENCE.01-d732aad2` | `tests/test_mcp_gateway.py:181` `tests/test_mcp_gateway.py:122` | 核协议分页、错误标识和结构化部分失败结果，并核失败时文本与结构化载荷一致。 |
| `T038.EVIDENCE.02-b5da2bf6` | `tests/test_public_registration.py:14` `tests/test_t12_unit_schema_parity.py:73` | 核公开输入模式对合法与非法字段的校验结果及多条路由的类型约束，未留存完整模式快照。 |
| `T040.EVIDENCE.01-726f9ddc` | `tests/test_g3_w18_plot.py:340` `tests/test_artifact_preview.py:215` | 核替身渲染的图片返回和登记，另核合成预览图片摘要、尺寸和像素。 |
| `T040.EVIDENCE.02-9aa34c55` | `tests/test_g3_output_unit_semantics.py:362` `tests/test_g3_results.py:1416` | 读回替身导出的表格并逐行核表达式、单位、数值，另核瞬态样本的时刻与解号。 |
| `T040.EVIDENCE.03-56fba17f` | `tests/test_g3_exports.py:452` `tests/test_g3_output_unit_semantics.py:362` | 核归档观察的源修订、采样修订、数据集、解和摘要，另核导出字段单位元数据。 |
| `T041.EVIDENCE.02-71f21491` | `tests/test_unit_c_model_compare.py:201` `tests/test_unit_c_model_compare.py:180` | 核替身模型树增加节点与属性改变的差异记录，未绑定双版本实物。 |
| `T041.EVIDENCE.03-861123ec` | `tests/test_g3_metrics.py:627` | 核模拟求值记录的复数指标差值的模及容差结论，未绑定双版本模型。 |
| `T042.EVIDENCE.01-6a5bf977` | `tests/test_g3_c05_license_marshalling.py:229` `tests/test_g3_runtime.py:318` `tests/test_g3_runtime.py:396` | 核替身能力刷新、产品缺失记录及探测通道被拒时的许可阻塞错误，区分不可用与探测失败。 |
| `T043.EVIDENCE.01-7b4a4ad2` | `tests/test_docs_source_consistency.py:22` `tests/test_docs_literal_search.py:117` | 核临时索引的文档引用、分版本检索标题、来源字节摘要及清洗后正文。 |
| `T044.EVIDENCE.02-23edf2ad` | `tests/test_t044_r10_stationary_count_only.py:79` | 核合成温度和热流相对解析基准的两项最大误差及单解证据范围。 |
| `T046.EVIDENCE.01-9a54dbea` | `tests/test_w23_mode_basis_v2.py:326` `tests/test_mode_overlap.py:450` `tests/test_g3_w17.py:933` | 核合成信号、模式与入射场的样本校验、实虚部读回和缺失虚部拒绝。 |
| `T046.EVIDENCE.02-6529dc72` | `tests/test_w23_mode_basis_v2_aggregate.py:83` `tests/test_w23_full3d_science.py:313` | 核端口配置与边界编号的篡改拒绝、网格级别和缩放因子绑定，限模拟记录与构建计划。 |
| `T047.EVIDENCE.01-bc6d6c29` | `tests/test_w24_cure_capture_link.py:1216` `tests/test_w24_cure_capture_link.py:1454` | 核替身三阶段时间序列、终态保存摘要与新工作进程无重算读回，未核真实模型文件。 |
| `T047.EVIDENCE.02-8037628d` | `tests/test_w24_native_mesh_volume.py:75` `tests/test_w24_cure_law_v2.py:160` | 核合成分域体积误差与应力序列单位、幅值、检查时刻，限两组独立样例。 |
| `T047.EVIDENCE.03-df55178f` | `tests/test_g3_7_w20_validation.py:579` | 核报告内接触角假设、估计来源、校准方法和敏感性条目，保留来源未认证状态。 |
| `T049.EVIDENCE.02-e9603061` | `tests/test_g3_w17.py:1908` `tests/test_g3_results.py:3625` | 核导出数组各层嵌套和元素数，另核替身稳态场的轴名、形状及存储样本数。 |
| `T051.EVIDENCE.01-7dfb61ca` | `tests/test_t45_desktop_public_route_20261108.py:207` | 在临时目录复算副本摘要，核普通文件、保存回执和目标就绪记录。 |
| `T052.EVIDENCE.01-24001553` | `tests/test_desktop_service_public.py:13` `tests/test_desktop_service.py:898` | 核权限缺口说明、截图预检错误码和目标调用次数，使用权限替身。 |
| `T057.EVIDENCE.02-a0e18462` | `tests/test_t31_stage_define_pending_idempotency_20261111.py:259` `tests/test_execution_contract.py:35` | 核排队重放沿用持久请求摘要和同一作业且不重复提交。另核请求内容或修订变化会改变摘要。 |
| `T058.EVIDENCE.01-eb04cfd4` | `tests/test_g3_7_w20_validation.py:579` | 核结构化报告完整保留调用方假设条目和敏感性记录。 |
| `T058.EVIDENCE.02-b5496b87` | `tests/test_g3_7_w20_validation.py:579` | 比对输入假设中的来源、分类和参考说明，核回执标明调用方提供且未经认证。 |
| `T058.EVIDENCE.03-4cd92b9a` | `tests/test_g3_7_w20_validation.py:579` | 核报告总体不完整，数值、物理和敏感性状态均未验证，未沿用输入的通过声明。 |
| `T060.EVIDENCE.01-3f12135b` | `tests/test_g3_exports.py:535` `tests/test_g3_exports.py:614` | 打开临时证据包核成员内容、长度和摘要，区分完整和缺类清单。完整仅指必需类别。 |

### 5.7 差集核心 314 条中的 unverified（52）

| 原断言 ID | 状态说明 |
|---|---|
| `T001.EXECUTION.01-8f61dac0` | 仅见临时安装目录替身，未见执行双版本安装的回执。 |
| `T001.PASS.01-e62916ac` | 未见六种组合逐一实际运行的记录。 |
| `T004.EXECUTION.02-f22b5dfe` | 未见桌面端和工作进程交替修改并读回同一参数。 |
| `T007.EVIDENCE.02-c9c4fdd5` | 实体截图为可选项，未见对应截图内容核验。 |
| `T009.EXECUTION.01-19cd42cf` | 未见加载含指定工作平面和矩形阵列的模型。 |
| `T009.PASS.03-dc577530` | 未见局部编辑前后主模型身份保持不变的断言。 |
| `T009.EVIDENCE.03-11c287a3` | 未见该局部编辑对应的模型文件及其内容验证。 |
| `T011.PASS.02-1f169152` | 未见旧修订冲突返回同一节点具体变更差异的断言。 |
| `T014.PASS.03-481a132c` | 仅能定位显式指定保留模式的复数读回，缺省略模式时仍保留非零虚部的断言。 |
| `T015.EVIDENCE.02-bcc6eb63` | 未定位由该热源积分得到总功率并核对数值的断言。 |
| `T016.EVIDENCE.02-169690ca` | 未定位核对光斑采样表坐标和数值内容的断言。 |
| `T016.EVIDENCE.03-0e3170b9` | 未定位核验该光斑真实结果图的断言。 |
| `T018.EVIDENCE.03-4e4efb85` | 未定位对含该局部网格的模型文件进行保存并核验的断言。 |
| `T019.PASS.02-338cf704` | 替身的运行回执和预置结果不能证明真实产生了解。 |
| `T020.EVIDENCE.01-10b6874a` | 未定位修改前后对同一求解器树进行差异比对的断言。 |
| `T020.EVIDENCE.02-77193940` | 未定位对深层求解器属性修改后本次求解日志的核查。 |
| `T022.PASS.02-3e383684` | 未定位在无法计算百分比时断言该字段为空值的测试。 |
| `T022.PASS.03-cef08889` | 未定位检查耗时变化不会被换算成进度百分比的断言。 |
| `T023.PASS.02-f3f3469e` | 未定位可用的优雅中止路线确实停止正在求解的引擎的断言。 |
| `T025.EVIDENCE.02-619ca527` | 未见强停拒绝前后对应的进程标识与模型清单。 |
| `T029.PASS.02-4d96d66b` | 未见部分应用后恢复指定范围并比对目标与非目标内容的断言。 |
| `T034.EVIDENCE.02-6c8140a1` | 未见在目标操作系统迁移验证后生成并核对的报告。 |
| `T036.EVIDENCE.01-e77eba4f` | 未见对文档指令处理所留专门审计记录的核查。 |
| `T036.EVIDENCE.02-2657c38e` | 文档按数据返回，未见针对其中指令的显式拒绝回执断言。 |
| `T037.PASS.03-af5859bb` | 未见针对共享高权限服务风险说明的断言。 |
| `T039.PASS.03-c6bb5f42` | 忽略图像时的文本回退未断言视觉验收状态。 |
| `T040.EXECUTION.02-032a07aa` | 未找到切换指定时刻后再次成对导出图像和表的断言。 |
| `T041.EVIDENCE.01-0259567d` | 缺同配方在两个目标版本生成并核验的模型文件对。 |
| `T042.PASS.02-22e88789` | 许可探测成功不足以证明授权产品功能实际运行正常。 |
| `T044.EXECUTION.01-73e5a3e7` | 未见按指定尺寸、导热系数与端温搭建无源稳态基准的通过实例。 |
| `T044.EVIDENCE.01-f949c6c0` | 缺可核的真实热传导求解回执，合成解析样本不能替代。 |
| `T045.EXECUTION.04-4839a049` | 未定位环阵列热源模型进入求解并返回结果的通过实例。 |
| `T045.EXECUTION.06-ad30411e` | 仅见功率上界与可行性检查，未见对各组功率执行优化搜索的断言。 |
| `T045.EVIDENCE.01-3da2d984` | 未定位该热源模型的保存文件内容核验。 |
| `T045.EVIDENCE.03-28f1504e` | 缺逐工况配对记录输入功率和温度的结果表。 |
| `T045.EVIDENCE.04-5315a32b` | 缺该热源模型求解、扫描与优化的执行日志内容断言。 |
| `T045.EVIDENCE.05-126a32af` | 缺对应完整流程的验收记录，单独可行性检查不能替代。 |
| `T046.PASS.04-b9759c12` | 未定位可证明真实光场求解证据齐全的通过实例。 |
| `T050.PASS.03-5ffbcaa6` | 未定位批量更新时按设置次数对照整模保存次数及耗时的断言。 |
| `T050.EVIDENCE.02-ae068a9f` | 未定位批量保存及恢复期间的磁盘峰值测量。 |
| `T052.EXECUTION.02-d7a6526e` | 未定位恢复权限后通过可访问控件发起取消的实例。 |
| `T054.EXECUTION.01-a32b507d` | 未定位短事务实际进入独占后再注入异常或断连的通过实例。 |
| `T054.PASS.01-accbbfba` | 模拟显式释放不证明异常清理或断连恢复，未找到对应调用断言。 |
| `T054.EVIDENCE.02-f46da969` | 未定位释放后桌面窗口恢复可交互的检查。 |
| `T055.PASS.02-d718176d` | 短时回调测试无法排除指定长时阈值的隐式中止。 |
| `T056.PASS.03-4185ec77` | 未定位离线安装后与获准局域网主机通信的通过实例。 |
| `T056.PASS.04-9804ddf1` | 未定位完全隔离时仅允许任务文件模式的断言。 |
| `T056.EVIDENCE.01-ea458d48` | 未定位实际离线安装日志内容的检查。 |
| `T056.EVIDENCE.02-065db0db` | 未定位实际安装期网络日志的内容检查。 |
| `T056.EVIDENCE.03-6757c735` | 未定位离线安装后自检和小模型运行回执的检查。 |
| `T058.EXECUTION.02-19d265d3` | 仅见调用方提供估值的报告检查，未定位获准使用估值后运行的断言。 |
| `T060.EVIDENCE.02-ec07c884` | 未定位同一交付包在目标机重放的日志核对。 |

### 5.8 专项 CASE_SPECIALIZED（13，另行单列）

| 原断言 ID | 原条件位置（同提交） | 固定版本链接（同提交） | 本批状态 |
|---|---|---|---|
| `T045.EXECUTION.01-be186496` | `docs/comsol_mcp_design_v1/03_ACCEPTANCE.md:451–460` | https://github.com/Everwalker/comsol-mcp/blob/febcdec714af31ed0ffa6a0fd7335c5a33a47746/docs/comsol_mcp_design_v1/03_ACCEPTANCE.md#L451-L460 | 按各自案例独立判定，本批未联结软件回执 |
| `T045.EXECUTION.03-556b9bc0` | `docs/comsol_mcp_design_v1/03_ACCEPTANCE.md:451–460` | https://github.com/Everwalker/comsol-mcp/blob/febcdec714af31ed0ffa6a0fd7335c5a33a47746/docs/comsol_mcp_design_v1/03_ACCEPTANCE.md#L451-L460 | 按各自案例独立判定，本批未联结软件回执 |
| `T045.PASS.02-dd8cdbcf` | `docs/comsol_mcp_design_v1/03_ACCEPTANCE.md:451–460` | https://github.com/Everwalker/comsol-mcp/blob/febcdec714af31ed0ffa6a0fd7335c5a33a47746/docs/comsol_mcp_design_v1/03_ACCEPTANCE.md#L451-L460 | 按各自案例独立判定，本批未联结软件回执 |
| `T046.EXECUTION.01-2b0e7d75` | `docs/comsol_mcp_design_v1/03_ACCEPTANCE.md:461–470` | https://github.com/Everwalker/comsol-mcp/blob/febcdec714af31ed0ffa6a0fd7335c5a33a47746/docs/comsol_mcp_design_v1/03_ACCEPTANCE.md#L461-L470 | 按各自案例独立判定，本批未联结软件回执 |
| `T046.EXECUTION.04-5a1e3a90` | `docs/comsol_mcp_design_v1/03_ACCEPTANCE.md:461–470` | https://github.com/Everwalker/comsol-mcp/blob/febcdec714af31ed0ffa6a0fd7335c5a33a47746/docs/comsol_mcp_design_v1/03_ACCEPTANCE.md#L461-L470 | 按各自案例独立判定，本批未联结软件回执 |
| `T046.PASS.02-2563bc56` | `docs/comsol_mcp_design_v1/03_ACCEPTANCE.md:461–470` | https://github.com/Everwalker/comsol-mcp/blob/febcdec714af31ed0ffa6a0fd7335c5a33a47746/docs/comsol_mcp_design_v1/03_ACCEPTANCE.md#L461-L470 | 按各自案例独立判定，本批未联结软件回执 |
| `T047.EXECUTION.01-d2dd3ccc` | `docs/comsol_mcp_design_v1/03_ACCEPTANCE.md:471–480` | https://github.com/Everwalker/comsol-mcp/blob/febcdec714af31ed0ffa6a0fd7335c5a33a47746/docs/comsol_mcp_design_v1/03_ACCEPTANCE.md#L471-L480 | 按各自案例独立判定，本批未联结软件回执 |
| `T047.EXECUTION.02-1d135485` | `docs/comsol_mcp_design_v1/03_ACCEPTANCE.md:471–480` | https://github.com/Everwalker/comsol-mcp/blob/febcdec714af31ed0ffa6a0fd7335c5a33a47746/docs/comsol_mcp_design_v1/03_ACCEPTANCE.md#L471-L480 | 按各自案例独立判定，本批未联结软件回执 |
| `T047.EXECUTION.03-f151a175` | `docs/comsol_mcp_design_v1/03_ACCEPTANCE.md:471–480` | https://github.com/Everwalker/comsol-mcp/blob/febcdec714af31ed0ffa6a0fd7335c5a33a47746/docs/comsol_mcp_design_v1/03_ACCEPTANCE.md#L471-L480 | 按各自案例独立判定，本批未联结软件回执 |
| `T047.EXECUTION.04-c877f73f` | `docs/comsol_mcp_design_v1/03_ACCEPTANCE.md:471–480` | https://github.com/Everwalker/comsol-mcp/blob/febcdec714af31ed0ffa6a0fd7335c5a33a47746/docs/comsol_mcp_design_v1/03_ACCEPTANCE.md#L471-L480 | 按各自案例独立判定，本批未联结软件回执 |
| `T047.PASS.01-b51f298d` | `docs/comsol_mcp_design_v1/03_ACCEPTANCE.md:471–480` | https://github.com/Everwalker/comsol-mcp/blob/febcdec714af31ed0ffa6a0fd7335c5a33a47746/docs/comsol_mcp_design_v1/03_ACCEPTANCE.md#L471-L480 | 按各自案例独立判定，本批未联结软件回执 |
| `T058.EXECUTION.01-d98df6d8` | `docs/comsol_mcp_design_v1/03_ACCEPTANCE.md:581–590` | https://github.com/Everwalker/comsol-mcp/blob/febcdec714af31ed0ffa6a0fd7335c5a33a47746/docs/comsol_mcp_design_v1/03_ACCEPTANCE.md#L581-L590 | 按各自案例独立判定，本批未联结软件回执 |
| `T058.PASS.03-5a59369f` | `docs/comsol_mcp_design_v1/03_ACCEPTANCE.md:581–590` | https://github.com/Everwalker/comsol-mcp/blob/febcdec714af31ed0ffa6a0fd7335c5a33a47746/docs/comsol_mcp_design_v1/03_ACCEPTANCE.md#L581-L590 | 按各自案例独立判定，本批未联结软件回执 |

## 6. 未决与边界

- 3 个动作与 52 条断言在本索引当时无可定位并联结的通过回执，保持未联结；这不构成代码缺陷或外部阻塞的结论。其中三动作的勘误见 §9：离线核对确认 A 批实含相应五个通过用例节点，属索引漏联。
- 已知四个动作的个别静态关联只命中跳过用例（`model.create`、`node.label_set`、`mesh.convergence_study`、`artifact.verify`）；同动作的其他通过用例不能覆盖这些关联。
- 一个正常批分片的头计数（34）与实际节点数（26，其中 20 个标跳过）不符；计数按实际无跳过节点，未虚构额外通过。
- 参数化用例的多个实例可落在同一源码行；定位行只表示定义位置，实例由私有指针区分。
- 本索引不含任何原始 XML、控制台输出、业务或控制数据、安装路径、机器标识、本机账户标识或凭据；文中的 `Everwalker/comsol-mcp` 为公开仓库所有者名称，不属于本机账户信息。U11 题目未读取。

## 7. 复核方法（公开范围限于源码定位与可重跑的公开测试）

- 公开可核方式：在公开仓库检出固定提交 `febcdec714af31ed0ffa6a0fd7335c5a33a47746`，按正文 `tests/<文件>:<行>` 或链接逐条核对源码与断言定义；任何人可在该提交上、于装有项目声明依赖的 Python 3.12 环境重跑离线测试用例（例如 `python -B -m pytest -p no:cacheprovider -q -m 'not comsol_server' tests/<文件>`）。此类重跑反映当前检出源码的行为，不等同于复算本文所引历史 A 批的执行回执。
- 历史执行回执本身（分片 XML、逐实例身份、逐文件摘要及其联结）只保存在私有工作区，仅可在授权范围内复核；本文不发布其内容，也不提供读取或改写私有索引的命令。
- 索引生成与联结脚本属于会写入私有索引的内部过程，本文不再列出其命令。当时执行的校验口径保留为内部审查声明：每个被引用回执所在分片存在、用例无失败/错误/跳过标记、源码在提交内可取且行号有效；总量为 222 分片、20,279 用例节点、315 个跳过标记。这些是历史内部复核结果，不是可公开复跑的步骤。

## 8. 声明

本索引仅确认所列软件层行为可按该提交定位；未确认任何原生求解、实机安装、桌面交互或产品级验收整体成立。首批与差集各自的限定与 UNKNOWN 均原样保留。

## 9. 独立补充与勘误：三个动作的软件复核（补验绑定 67a08814 / 50773738；勘误针对 febcdec7 A 批联结状态）

- 范围与归属：本节只绑定最新生产候选 `67a08814370fdc635402ea8ece31db0f5b51ecfe` 与本地账本头 `507737383e879cd7a8052d2f5b83c0665ac2e1de`。§1、§3 的初始统计与 §4、§5 的分级保持原样，三动作在 §4 仍按原样记 `unverified`，不因本节改写；§6 首条仅限定为“本索引当时”的状态并加勘误指针。其后新版本状态与并发修复的提交不属于本节归属。
- 复核对象：`checkpoint.list`、`checkpoint.inspect`、`transaction.recover` 三个此前缺证动作的软件行为补齐。
- 测试入口（该文件自提交 `d1a90a2b` 起存在，其内容在 febcdec7、67a08814、50773738 三锚点字节一致，已用本地 git blob 比对，行号在两类锚点下均可定位）：`tests/test_registry_discussion_routes.py:18` 覆盖 list 与 inspect 的正控及负控；`tests/test_registry_discussion_routes.py:50` 覆盖 recover 的两条参数化负控；`tests/test_registry_discussion_routes.py:71` 为 registry 可发现性的辅助映射，不计入动作行为证据。
- 生产路由与守卫（行号在 67a08814 与 50773738 字节一致，也与 febcdec7 一致；链接套用 §1 格式并把提交换为 `67a08814370fdc635402ea8ece31db0f5b51ecfe`）：`comsol_mcp/_managed_backend.py:1746` 控制路由；`comsol_mcp/_managed_backend.py:2709` 列表读取持久元数据；`comsol_mcp/_managed_backend.py:2712` 查看按 checkpoint_id 或 sha256 匹配并重哈希文件；`comsol_mcp/_managed_backend.py:3494` 恢复前要求隔离证明；`comsol_mcp/_managed_backend.py:3505` 查持久事务记录，无可恢复检查点时抛 `CHECKPOINT_RESTORE_REQUIRES_REBIND`；`comsol_mcp/_managed_backend.py:5840` 与 `comsol_mcp/_managed_backend.py:5843` 为恢复路径的文件与哈希守卫。
- 实测结果：全新隔离环境（独立 HOME、TMPDIR、COMSOL_SERVER_MCP_HOME 与 pytest basetemp，禁用插件自动加载，`-p no:cacheprovider`、`-m 'not comsol_server'`，Python 3.12 与 pytest 9.1.1）下该测试文件 5/5 通过，0 失败、0 错误、0 跳过。运行日志、junit 回执与输入哈希保存在私有复核工作区的单独记录中，不随本文发布。
- 正控与负控边界：`checkpoint.list` 的正控是绑定 project 后列表返回与登记元数据精确一致。`checkpoint.inspect` 的正控仅有一项：登记文件未被改写时按 checkpoint_id 查询得 `SUCCEEDED` 且 `hash_verified=True`；按 sha256 的查询发生在登记文件被改写之后，断言的是顶层 `success=True` 且数据 `FAILED/hash_verified=False`，属篡改检测负控，不构成按 SHA 查询的正向回执，不能写成双正控。不存在条目准确报 `NODE_NOT_FOUND` 且 `safe_retry=False`；未绑定 project 的请求在 `comsol_mcp/_g2_registry.py:1976` 准确拒绝。以上均为受控后端加真实 SQLite 元数据的软件行为，引擎为录制替身。
- `transaction.recover` 仅有两条准确拒绝负控：无可恢复检查点时抛 `CHECKPOINT_RESTORE_REQUIRES_REBIND`；检查点文件哈希在恢复前被篡改时抛 `ARTIFACT_MISSING`，出自生产守卫 `comsol_mcp/_managed_backend.py:5840` 与 `comsol_mcp/_managed_backend.py:5843`。两条路径均断言引擎零调用、会话账本修订不变（不重放）。没有成功恢复的正控，成功路径仍未覆盖；拒绝分支只支持该保护行为本身，拒绝不能读作正控。
- 勘误（联结状态）：对既有 A 批回执与固定源码的离线核对确认，`tests/test_registry_discussion_routes.py` 的五个用例节点存在于 A 批回执且均无失败、错误或跳过标记；该测试文件登记于套件文件清单，其五个节点位于正常批的一个分片内，具体分片号与用例序号为私有指针，只保存在私有复核记录，不随本文发布。既有索引未联结这五个通过回执，漏联原因未核实；旧套件并非未执行该文件。本勘误不改动 §1、§3 的初始统计与 §4、§5 的分级历史文字，不新增用例计数，不改变账本 UNVERIFIED/NOT_RUN 状态；§6 首条仅限定为“本索引当时”并指向本节。勘误后的动作覆盖只指三动作的软件行为证据联结状态。A 批中的五个通过节点归 `febcdec7`，本节的独立补跑归 67a08814 / 50773738，两轮各自绑定其代码范围，不相互冒充。
- 未决与 UNKNOWN：真实隔离门禁对 `transaction.recover` 自身抛 `ISOLATION_PROOF_REQUIRED` 尚无专门用例（同门禁对 `transaction.trial`、`transaction.apply`、`checkpoint.restore` 已见于 `tests/test_g2_security_guards.py:155`）；A 批回执中五个节点被既有索引漏联的原因未核实。本节未连接远端，固定提交链接在公开仓库的实际可访问性 UNKNOWN，本地固定版本可定位已核对。本节仅确认三个动作的软件行为下限，`transaction.recover` 仍无已执行的成功路径正控，未确认任何原生、实机、桌面或产品级验收。

