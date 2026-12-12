# 开发版复验 · 2026-12-12

**软件和离线安装限定通过，产品验收未完成。** 本版用于继续开发。两端的 COMSOL 6.4 求解和存储解读回结果见[实机记录](save-staging.md)，仅适用于该记录的安装包。当前任务状态见[任务账本](../../state/CURRENT.json)。

## 版本核对

| 对象 | Git 提交或 SHA-256 |
|---|---|
| 代码与测试 | `ed97f6d0028f61d0ec2777237e4db0287070a3b8` |
| 三份覆盖与修订账本 | `9794d4cd86865fd56e8da2c7a0bf086e979c6527` |
| 构建输入清单摘要 | `201881779c96a29e94ca60a5595aa2add5a375856e7d445a4b6c41863ed71bd1` |
| 0.1.16 应用 wheel | `1403aa363fb4517620487ae063dc97f1fe59cffa4789c8f36ec82ddcb7b7d486` |
| Apple Silicon 离线包 | `c9868f64526284ab35316370f47e23710c0e35d29ec919064a9bb911c9e1d9a4` |
| Windows x64 离线包 | `78f9aace7239158182d4da17a032a7ba1341fab3e747d9c0f06333b9f8e2b2a4` |

两端包内的应用 wheel 相同。校验了 236 个构建输入、两个 ZIP 的 CRC、依赖锁和安装文件。两个环境均使用本地 wheel、强制哈希验证和独立目录。代码标识按各自平台的文件排序计算。

| 环境 | CPython | 依赖数 | 应用文件逐字节相同 | 依赖检查 | stdio 工具发现 |
|---|---|---:|---:|---|---:|
| Apple Silicon | 3.12.13 | 41 | 233/233 | 通过 | 116 |
| Windows x64 | 3.12.10 | 34 | 233/233 | 通过 | 116 |

两端工具名称和协议版本一致。Windows 独立目录内卸载后复查了模块、发行元数据和命令入口，临时目录已回收。工具发现没有调用 COMSOL。本版未重跑升级回退、完整套件或实机求解。

## 修订范围

- **求解序列。** 仅在当前快照确认 `isEmpty` 为布尔真时跳过 `getDefaultSolnum`，明确记录没有存储解及未派发。非空或无法确认时保留原检查。派发状态不能证明已取得解。测试覆盖空序列首轮求解和非空回读，以及无法确认默认编号时停止后续调用。
- **进度捕获。** 失败事件和错误详情区分停用、读取、分块写入、清理和摘要写入，并在可用时保留数字错误码。新增字段不复制包含本地路径的异常正文。失败仍保留 `UNKNOWN` 和禁止自动重试的语义。Windows 6.3 的共享冲突仍待实机解决。
- **物理规则。** 通过 `validate.solution` 的 `criteria.physical_rules` 或 `validate.report` 的 `data.profile.physical_rules` 提供非空规则名列表。例如，未实现的 `custom.flux_balance` 在 `physical_rule_coverage` 中单列为 `NOT_COVERED`。已知规则仅提供名称时为 `UNVERIFIED`。边界检查分列已执行与未知规则。调用者声明的通过状态不能证明模型或物理验证通过，数值结果可单独读取。
- **证据包。** `export.evidence_bundle` 在打包前核对登记来源及摘要，筛查路径、角色和媒体类型，并覆盖自动纳入的观测。受限输入拒绝整包。内嵌报告的登记文件和观测清单按包成员过滤，范围缩小时标明清单不完整。检查依赖元数据，无法保证任意正文、容器、模型内嵌内容及作业记录均可公开。跨修订观测和同解身份仍须逐项核对。

## 固定提交回归

首轮组合回归在创建代码提交前启动，457 项通过。独立复核指出该日志未直接绑定提交。随后在账本提交 `9794d4cd` 上重新运行同一组测试，运行前后均核对生产代码、测试、项目配置及依赖锁与 `ed97f6d0` 一致。复跑 457 项通过，失败、错误和跳过均为 0。相同用例只计一次。另有 21,298 项覆盖和修订账本一致性检查通过，工作树哈希失配为 0。

下列命令使用具备测试依赖的 CPython 3.12、独立的用户目录和短临时目录，排除实机测试。第二条命令将三份账本与受测代码提交核对。

```sh
python -B -m pytest -p no:cacheprovider -q -m "not comsol_server" \
  tests/test_g3_exports.py tests/test_g3_managed_models.py \
  tests/test_comsol_progress_capture.py tests/test_t35_progress*.py \
  tests/test_t35_solver_progress_after_compaction_20261113.py \
  tests/test_g3_w16.py tests/test_t30*.py tests/test_g3_7_w20_validation.py \
  tests/test_java_worker.py::TestWorkerAllowlist::test_every_dispatched_engine_method_is_allowlisted \
  tests/test_java_worker.py::test_dispatched_engine_method_scanner_proves_original_prepared_flow_package_wide \
  tests/test_java_worker.py::test_full_package_scan_fails_closed_on_nested_scope_helper_shadowing \
  tests/test_java_worker.py::test_full_package_scan_fails_closed_on_module_level_helper_rebind
python -B tools/verify_coverage_and_gate_ledgers.py --json . ed97f6d0028f61d0ec2777237e4db0287070a3b8
```

## 独立复核与后续条件

独立复核审查了 `36341e61..ed97f6d0` 的四个生产文件及五个测试文件，结论允许开发分支同步。T30 和 T38 父项维持开放。任务实施检查、软件回归和安装验证各有适用范围，均未签发 U01–U12 产品结论。

Windows 6.3 有一项原 Worker 请求尚未证实终态。保留三个未决现场、原始记录及相关进程，禁止重放未知调用。先通过原身份核对 Worker 终态，再判断资源隔离与同候选复验条件。普通交互会话未证明 Windows 服务资格。Desktop 仍缺可信的活动端点和受管模型绑定。T47 的实施前置项仍开放，两族四组合未运行。
