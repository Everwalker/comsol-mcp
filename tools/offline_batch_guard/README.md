# offline_batch_guard - 离线批次看护工具（本地交付件，不是产品依赖）

## 是什么

给一份**已由人读过**的纯软件 pytest 文件清单用的看护包装器：按清单分片，用钉住的
解释器每批起一个 pytest 子进程，父进程按自己的定时（默认 0.2 s）采样该子进程的
**当前常驻内存**，越限、超时、命中禁节点或采样失联时，只停自己创建的那个进程句柄。

## 不是什么（用前必读）

- 不是沙箱。不限制网络、文件、权限；不护进程树：测试自己起的子进程既不采样也不杀。
  清单里每个文件及其 import 链需要人工审阅，本工具不做判断。
- 不是内存硬上限。两次采样之间的增长看不见，峰值只是"已采到的最大值"，是下界。
- 不启动产品，也拦不住会启动产品的用例。marker 固定为 not comsol_server，任何放宽
  或额外 pytest 参数一律拒绝。
- skip 标记只阻止测试体执行，**不**阻止该模块 import 期副作用。

## 适用与兼容

- 实测：macOS Apple Silicon，钉住 CPython 3.12.13 + pytest 9.1.1，采样器
  libproc_taskinfo（libproc proc_pidinfo，公共 API，无外部程序）。
- Linux procfs_statm 分支已实现但本机未实测；ps_binary 备用在本受控环境里被禁，
  仅用桩脚本验证接线。Windows 未实现，不作承诺。
- 工具只用标准库（外加子进程里的 pytest hook），无第三方依赖。

## 文件

    tools/offline_batch_guard/offline_batch_guard.py    父进程看护器
    tools/offline_batch_guard/comsol_offline_witness.py 子进程归因插件（仅 -p 装载）
    tests/test_offline_batch_guard.py                   微小合成自测（不读仓库数据）

## 用法（把尖括号换成你自己的路径）

    <PINNED_PYTHON> -B <DELIVERY_DIR>/tools/offline_batch_guard/offline_batch_guard.py \
      --repo <REPO> --python <PINNED_PYTHON> --interpreter-root <INTERPRETER_ROOT> \
      --file-list <OFFLINE_ONLY.txt> \
      --reviewed-manifest-sha256 <SHA256_OF_RESOLVED_LIST> \
      --shard-size 8 --limit-mib 1200 --sample-interval-s 0.2 \
      --grace-s 5 --timeout-s 600 --basetemp-root <FRESH_TMP> --out <FRESH_OUT>

清单每行一个 tests 直属 .py 相对路径。摘要按解析后的顺序计算：

    python -c "import hashlib,sys;print(hashlib.sha256((chr(10).join(open(sys.argv[1]).read().split())+chr(10)).encode()).hexdigest())" <OFFLINE_ONLY.txt>

--out 与 --basetemp-root 必须是新目录（存在且非空即拒），旧回执不会被当成新结果。

## 退出码

| 情况 | 退出码 |
| --- | --- |
| pass（有可用采样、确有执行） | 0 |
| over_limit | 2 |
| timeout | 3 |
| failed | 4 |
| lost_contact（采样失败但子进程仍在） | 5 |
| 启动前被拒（含无可用采样器、清单摘要不符、旧输出目录） | 6 |
| forbidden_node | 7 |
| no_execution（0 收集 / 0 执行 / 全跳过） | 8 |
| not_guarded（显式 --no-guard） | 9 |
| no_sample（守护开启却没拿到一次可用父采样） | 10 |

后续批不会冲销前面的非零批：receipt 里 first_nonzero_batch 与 counts 一起给出。
no_sample 不掩盖更早的真实失败（有 failed 时仍是 4），只在其余批都正常时把 0 改成 10。

## 没有可用采样就不是通过

采样失败或子进程还在 fork/exec 时读到的极低值都不计入样本。若某批一次可用采样都没有，
pytest 的 0 退出只是"没人看过内存"，两处都会独立标记：

- 批级：batch 的 status 记 no_sample，sample_gate 记 fail（sample_quality 里
  early_or_unusable_samples 给出被剔除的不可用读数个数）。
- 汇总级：receipt 的 sample_integrity 给出 gate、usable_parent_samples_total 与
  batches_without_usable_sample；protection_claim 降级为 NONE_no_usable_parent_sample；
  紧凑 stdout 里同时打印 sample_gate 与 usable_parent_samples。

--no-guard 或采样器为 none 时 gate 记 not_applicable，批状态记 unguarded_finished，
退出码 9，同样不能当成受护通过。

## 回执读法

每个 batch 记录两条不同来源的内存量，不能混算：

- parent_sampled_peak_bytes：父进程采样到的当前常驻内存最大值（可漏掉采样间的增长）。
- child_high_water_bytes：子进程自报的高水位（ru_maxrss，只增不减）。

归因（节点/阶段）来自 witness 最后一行，可能滞后一个节点，启动/import/collection
阶段没有节点可给；峰值刷新那一刻的归因单独锁存在 parent_peak_attribution 里，
witness_session_exit_status 是 pytest 退出状态而不是节点。

## 自测

在交付目录里用钉住解释器跑 tests/test_offline_batch_guard.py（只建合成夹具，
不读仓库、不启产品）。全部用例内存占用不超过几十 MiB。
