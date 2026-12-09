# 深度登记 · freight_bid_feats（整车货源报价线上特征版本兼容与冷启兜底）

- 领域：AI/ML - 搜索与推荐
- 规模：精简（compact）
- 核心机制：以 SQLite WAL 持久化维护半开 UTC 区间 Schema 契约版本与 `config_hash` 摘要，传播至跨版本走廊特征桥接、点对点防穿越过滤、Welford 漂移监控、层级冷启 OOD 兜底与批不变特征帧装配，并将版本血缘写入审计台账。
- 使用者与场景：整车货运报价算法工程师在 Schema 升级、冷启新线路上线、未来运单防穿越核验与大偏移传感器异常下验证特征稳定性与缓存一致性。

## 功能模块

| 模块 | 领域子系统 | 核心职责 | 核心源码 | 测试 |
|---|---|---|---|---|
| M1 Schema 生效注册中心 | `haul_schema_registry` | 半开 UTC 区间重叠校验、CAS 乐观锁版本切换、`config_hash` 生成与失效广播 | `src/freight_bid_feats/haul_schema_registry/contracts.py` `src/freight_bid_feats/haul_schema_registry/edition_store.py` `src/freight_bid_feats/haul_schema_registry/service.py` | `tests/test_haul_schema_registry.py` |
| M2 跨版本走廊特征桥接 | `lane_feature_bridge` | 将 `v1` 里程/吨位/路桥费对齐至 `v2` 走廊特征并按 `config_hash` 隔离缓存 | `src/freight_bid_feats/lane_feature_bridge/contracts.py` `src/freight_bid_feats/lane_feature_bridge/corridor_adapter.py` `src/freight_bid_feats/lane_feature_bridge/service.py` | `tests/test_lane_feature_bridge.py` |
| M3 运单防穿越拦截盾 | `trip_leakage_shield` | 按 `event_ts < request_ts_utc` 截断历史运单并屏蔽发车后字段，支持因果 OOF 编码 | `src/freight_bid_feats/trip_leakage_shield/contracts.py` `src/freight_bid_feats/trip_leakage_shield/pit_filter.py` `src/freight_bid_feats/trip_leakage_shield/service.py` | `tests/test_trip_leakage_shield.py` |
| M4 路桥费漂移监控 | `toll_drift_detector` | Welford 单趟方差与大偏移/零方差 z-score 标准化、平滑 PSI 分布漂移判定 | `src/freight_bid_feats/toll_drift_detector/contracts.py` `src/freight_bid_feats/toll_drift_detector/welford_psi.py` `src/freight_bid_feats/toll_drift_detector/service.py` | `tests/test_toll_drift_detector.py` |
| M5 冷启层级兜底器 | `cold_lane_fallback` | `lane -> province_pair -> global` 层级回退、温度校准与 OOD 拒识及哈希缓存失效 | `src/freight_bid_feats/cold_lane_fallback/contracts.py` `src/freight_bid_feats/cold_lane_fallback/hierarchy_prior.py` `src/freight_bid_feats/cold_lane_fallback/service.py` | `tests/test_cold_lane_fallback.py` |
| M6 报价特征帧装配器 | `bid_feature_assembler` | 空批/全缺失三态安全、独立掩码 `batch=1` vs `batch=8` 批不变性与缓存失效 | `src/freight_bid_feats/bid_feature_assembler/contracts.py` `src/freight_bid_feats/bid_feature_assembler/frame_packer.py` `src/freight_bid_feats/bid_feature_assembler/service.py` | `tests/test_bid_feature_assembler.py` |
| M7 特征血缘审计账本 | `haul_feat_journal` | SQLite WAL 持久化装配帧摘要、`config_hash`、回退统计与防穿越拦截审计 | `src/freight_bid_feats/haul_feat_journal/contracts.py` `src/freight_bid_feats/haul_feat_journal/lineage_ledger.py` `src/freight_bid_feats/haul_feat_journal/service.py` | `tests/test_haul_feat_journal.py` |
| M8 旺季混批不变运行时 | `mixed_batch` | 缓存无关逐笔快路径、乱序/补齐批不变对账、确定性万笔数据集、fuzz 与吞吐/内存基准 | `src/freight_bid_feats/mixed_batch/contracts.py` `runner.py` `generator.py` `fuzzing.py` `benchmark.py` `fault_replay.py` | `tests/test_peak_season_runtime.py` |
| M9 报价受理与晚到补正重试 | `quote_intake` | 报价台账、受理钉版、依据合并补正、冷启+最终特征同步更新与版本审计查询 | `src/freight_bid_feats/quote_intake/contracts.py` `intake.py` | `tests/test_peak_season_runtime.py` |
| M10 并发换版裁定协调器 | `version_switch` | 换版门串行化、CAS/窗口失败拒绝、提交后故障自动回滚、在途报价 PIN_AT_ACCEPT 完结、切换事件台账 | `src/freight_bid_feats/version_switch/coordinator.py` | `tests/test_peak_season_runtime.py` |

## 陷阱登记

| TRAP | 触发模块 | 现象 | 朴素实现错误 | 本项目处理 | 处理位置 | 测试 |
|---|---|---|---|---|---|---|
| TRAP-25 | M1 | 新旧 Schema 生效时间重叠或紧邻边界丢失 | 闭区间判定导致边界重叠或随机命中其一 | 半开 UTC 区间 `[valid_from_utc, valid_until_utc)` 校验并拒绝重叠 | `src/freight_bid_feats/haul_schema_registry/edition_store.py:141` | `tests/test_haul_schema_registry.py::TestHaulSchemaRegistry::test_overlapping_window_rejected_and_flagged` |
| TRAP-26 | M1 | 并发发布 Schema 时旧版本号覆盖新版本号 | 无条件 `INSERT OR REPLACE` 静默覆盖 | SQLite `BEGIN IMMEDIATE` 校验 `expected_revision` CAS 锁 | `src/freight_bid_feats/haul_schema_registry/edition_store.py:127` | `tests/test_haul_schema_registry.py::TestHaulSchemaRegistry::test_optimistic_lock_rejects_stale_revision` |
| TRAP-32 | M4 | 特征带 `1e5` 大偏移或常数零方差时 `z-score` 出现 `NaN` | `E[x^2]-E[x]^2` 灾难性抵消或直接除以 `0` | 单趟 Welford 中心化递推并将 `eps` 置于 `sqrt(var + eps)` 内 | `src/freight_bid_feats/toll_drift_detector/welford_psi.py:45` | `tests/test_toll_drift_detector.py::TestTollDriftDetector::test_welford_stable_under_large_offset` |
| TRAP-42 | M3 | 未来运单或发车后结算字段泄密进当前报价特征 | 未做时间戳截断或全量均值聚合导致未来信息穿越 | 严格执行 `event_ts < request_ts_utc` 与因果 OOF 切分并拦截发车后字段 | `src/freight_bid_feats/trip_leakage_shield/pit_filter.py:60` | `tests/test_trip_leakage_shield.py::TestTripLeakageShield::test_rejects_future_and_simultaneous_trip_events` |
| TRAP-43 | M6 | 空请求批次或全缺失样本导致均值/掩码除零崩溃 | 直接求 `sum / len` 引发 `ZeroDivisionError` | 显式区分 `EMPTY_BATCH`、`ALL_MISSING_FEATURES`、`PARTIAL_MISSING_FEATURES` 三态 | `src/freight_bid_feats/bid_feature_assembler/frame_packer.py:117` | `tests/test_bid_feature_assembler.py::TestBidFeatureAssembler::test_empty_batch_returns_explicit_empty_status` |
| TRAP-44 | M5 | 未校准高置信度误放行 OOD 极端线路样本 | 直接把未缩放 Logit 当置信度且无 OOD 拒识 | 温度缩放降低 ECE 并按 `ood_distance > ood_z_threshold` 显式拒识限幅 | `src/freight_bid_feats/cold_lane_fallback/hierarchy_prior.py:138` | `tests/test_cold_lane_fallback.py::TestColdLaneFallback::test_ood_input_triggers_explicit_rejection_and_caps_confidence` |
| TRAP-53 | M6 | `batch=1` 与 `batch=8` 动态补齐输出对同一样本特征漂移 | 跨样本均值/补零混入有效位置改变输出向量 | 逐样本独立计算特征并传递严格有效掩码，屏蔽填充槽位 | `src/freight_bid_feats/bid_feature_assembler/frame_packer.py:143` | `tests/test_bid_feature_assembler.py::TestBidFeatureAssembler::test_batch_one_vs_padded_batch_eight_invariance` |
| TRAP-54 | M2 / M5 / M6 | 上游 Schema 参数变化后下游仍命中陈旧特征缓存 | 缓存仅按 `sample_id` 索引未绑定配置指纹 | 全链路缓存键绑定 `config_hash` 并由注册中心变更自动失效 | `src/freight_bid_feats/lane_feature_bridge/corridor_adapter.py:55` | `tests/test_lane_feature_bridge.py::TestLaneFeatureBridge::test_config_hash_change_invalidates_bridge_cache` |
| TRAP-55 | M8 / M6 | 万笔唯一混批后桥接/行缓存无限膨胀，RSS 越跑越高 | 每样本一个内容哈希键的无界 dict 永久保留 | `BoundedLRUCache` 有界 LRU（默认 4096，可经 `FREIGHT_CACHE_MAX_ENTRIES` 调整），快路径跳过逐笔哈希键与缓存写入 | `src/freight_bid_feats/core/bounded_cache.py` | `tests/test_peak_season_runtime.py::TestMixedBatchInvariance::test_long_running_unique_batches_do_not_grow_caches_unbounded` |
| TRAP-56 | M5 / M10 | 换版窗口内旧版在途报价与新版受理报价并发解析，单一“当前哈希”先验缓存被互相覆盖，拒识/特征与独算不一致 | 单个 `_prior_cache` 配合哈希切换 clear，多哈希并发下返回错误版本先验 | 按 `config_hash` 隔离的线程安全先验缓存 + 播种时整体失效；钉版报价始终用受理时版本的完整规格与哈希解析 | `src/freight_bid_feats/cold_lane_fallback/hierarchy_prior.py:72` | `tests/test_peak_season_runtime.py::TestVersionSwitchConcurrency::test_fallback_prior_caches_are_isolated_per_config_hash_under_threads` |
| TRAP-57 | M10 / M9 | 并发换版提交后失败或回滚，换版临界区中的受理可能钉到随即废止的候选版本，日志出现废止版本 | 受理直接读活动指针且与切换无串行化；提交后异常无自动回滚 | 换版门 `RLock` 串行化受理钉版与整个切换尝试；提交前 CAS/窗口异常事务回滚，提交后注入/监听故障自动 CAS 回滚并写 `edition_switch_events`；在途报价按钉版不可变规格完结 | `src/freight_bid_feats/version_switch/coordinator.py:150` | `tests/test_peak_season_runtime.py::TestVersionSwitchConcurrency::test_failed_and_rolled_back_versions_never_serve_new_quotes` |
| TRAP-58 | M9 | 晚到报价补正后只更新冷启结论或只更新特征，两者不同步 | 重试复用按 sample_id 的旧结果/旧缓存 | 补正合并后在同一调用内重跑桥接→防穿越→冷启/OOD→装配，`bid_quotes.latest_result_json` 与 `quote_attempts` 同一事务原子更新 | `src/freight_bid_feats/quote_intake/intake.py:150` | `tests/test_peak_season_runtime.py::TestLateQuoteCorrectionRetry::test_correction_retry_synchronously_updates_cold_start_and_features` |
| TRAP-59 | M8 | 乱序分批或补齐空槽后同货源向量/拒识漂移，且万笔吞吐/内存不达标 | 跨样本均值、补零混入有效位、逐笔 SHA 缓存键与重复 JSON 物化 | 逐样本独立纯函数 + 严格掩码 + 填充隔离；快路径去逐笔哈希键、帧载荷单次序列化；万笔基准加速 ≥1.2 且峰值 RSS ≤ 基线 | `src/freight_bid_feats/mixed_batch/runner.py` | `tests/test_peak_season_runtime.py::TestMixedBatchBenchmarkGate::test_ten_k_mixed_batch_speedup_and_memory_gate` |

## 对账与不变量

- 持久化一致性：每次 Schema 发布在 SQLite WAL 中生成新 `revision_num` 与 SHA-256 `config_hash`，并原子落盘 JSON 快照。
- 批不变性：`batch=1` 与 `batch=8` 补齐批次的 `frame_digest` 与非填充行向量误差严格 `< 1e-6`。
