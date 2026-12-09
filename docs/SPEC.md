# 规格契约 · freight_bid_feats

## 1. 输入输出数据结构契约

- **`LegacyHaulSnapshot`** (`src/freight_bid_feats/lane_feature_bridge/contracts.py`)
  - 输入字段：`sample_id` (`str`), `lane_code` (`str`), `province_pair` (`str`), `request_ts_utc` (`ISO-8601 UTC`), `schema_version` (`"v1" | "v2"`), `distance_km` (`float | None`), `cargo_tons` (`float | None`), `axle_count` (`int | None`), `estimated_toll_yuan` (`float | None`), `historical_events` (`tuple[dict]`), `metadata` (`dict`)。
  - 空值哨兵：`None`、`""`、`"N/A"` 统一归一化为 `None`，不参与均值/方差求和。
- **`AssembledBidFrame`** (`src/freight_bid_feats/bid_feature_assembler/contracts.py`)
  - 特征向量维度：`6` 维 `tuple[float, ...]`，依次对应 `(norm_distance_km, ton_km_density, axle_load_ratio, toll_per_km, corridor_bin_idx, lane_prior_rate)`。
  - 掩码约定：`validity_mask` 为等长 `6` 维整数元组（`1` 表示观测有效，`0` 表示缺失或填充槽位）；填充槽位 `is_padding=True` 恒置全 `0.0` 与全 `0` 掩码。
  - 批状态三态：`VALID_FRAME`、`EMPTY_BATCH`、`ALL_MISSING_FEATURES`、`PARTIAL_MISSING_FEATURES`。

## 2. 核心数学公式与数值容限

1. **跨版本走廊归一化 (`lane_feature_bridge`)**：
   - `norm_distance_km = distance_km / corridor_bins[-1]`
   - `ton_km_density = log1p((cargo_tons / tonnage_scale) * distance_km) / log1p(corridor_bins[-1])`
   - `axle_load_ratio = (cargo_tons / axle_count) / (tonnage_scale / 4.0)`
   - `toll_per_km = (estimated_toll_yuan * toll_multiplier) / distance_km`
2. **Welford 单趟方差与偏移免疫 (`toll_drift_detector`)**：
   - 递推更新：`delta = x - mean_prev`, `mean = mean_prev + delta / k`, `m2 += delta * (x - mean)`；方差 `var = max(0.0, m2 / n)`。
   - 标准化分母：`stddev = sqrt(var + eps)`，默认 `eps = 1e-8`，在 `1e5` 大偏移或零方差常数序列下不产生 `NaN/Inf`。
3. **温度缩放置信度与 OOD 距离 (`cold_lane_fallback`)**：
   - 标准化距离 `d_ood = sqrt(mean(z_i^2))`，当 `d_ood > ood_z_threshold` 时置 `ood_rejected=True` 并将 `calibrated_confidence` 限制在 `<= 0.25`。
4. **批不变性容限**：`batch=1` 与 `batch=8` 动态补齐对同一样本特征向量误差 `< 1e-6`，且 `frame_digest` 完全一致。

## 3. 退化样本原因码

| 状态/原因码 | 触发条件 | 下游处理 |
|---|---|---|
| `EMPTY_BATCH` | 请求列表为空或全部为填充槽位 | 返回 0 样本安全帧并落盘审计 |
| `ALL_MISSING_FEATURES` | 全部观测字段缺失或非有限数值 | 保持 `validity_mask` 观测位全 0 并触发冷启基线 |
| `SCHEMA_WINDOW_OVERLAP` | 新版 UTC `[valid_from, valid_until)` 与现存版本相交 | 拒绝发布并返回冲突版本列表 |
| `STALE_REVISION_CONFLICT` | `expected_revision` 与当前数据库游标不匹配 | SQLite `BEGIN IMMEDIATE` 事务回滚，返回 HTTP 409 |
| `OOD_REJECTED_*` | `ood_distance > ood_z_threshold` | 标记拒识并下调校准置信度 |

## 4. 旺季混批运行时契约 (`mixed_batch` / `quote_intake` / `version_switch`)

- **逐笔独算等价**：`MixedBatchRunner.run_mixed_batch` 对每个快照依次执行与独算相同的 `bridge_direct → TripLeakageShield.guard_sample → ColdLaneFallbackService.resolve_fallback → BidFramePacker.assemble_frame_fast`；同一 `sample_id` 在原序、随机乱序、`pad_to_batch` 补齐下的 `feature_vector`（容差 `< 1e-9`）、`validity_mask`、`config_hash`、`ood_rejected`、`fallback_reason`、`calibrated_confidence` 必须与 `FreightFeatureEngine.assemble_bid_requests([snapshot])` 完全一致；填充行恒为全 `0.0` 向量与全 `0` 掩码且不计入摘要行。
- **`QuoteOutcome`** 字段：`quote_id/sample_id/edition_id/config_hash/feature_vector(6)/validity_mask(6)/status_code/all_missing/is_padding/ood_rejected/ood_distance/raw_confidence/calibrated_confidence/resolved_scope/resolved_key/fallback_reason/prior_rate_per_km/prior_toll_per_km/leakage_blocked/historical_mean_rate/rejected_future_events`。
- **报价受理与钉版**：`QuoteIntakeService.accept` 在 `EditionSwitchCoordinator.gate` 内读取已提交游标，生成 `QuoteTicket(pinned_edition_id, pinned_config_hash, pinned_revision, policy="PIN_EDITION_AT_ACCEPT")` 并写入 `bid_quotes`；处理与补正重试一律通过 `registry.get_edition(pinned_edition_id)` 重建不可变版本规格，不随换版漂移。
- **补正重试**：`correct_and_retry(quote_id, correction)` 支持扁平补丁或 `{"basis"|"corrected_basis"|"basis_patch"|"correction": {...}}`；校验通过后 `attempt += 1`，重算结果在单个 SQLite 写事务内更新 `bid_quotes.latest_result_json/status/attempt` 并追加 `quote_attempts`；审计账本保留同 `request_id=quote_id` 的每次帧记录。
- **换版裁定**：换版门（`threading.RLock`）串行化“受理钉版读指针”与整个 `switch_edition`；CAS/窗口/参数错误在注册中心 `BEGIN IMMEDIATE` 事务内回滚且不通知监听者；`fault="post_commit"` 注入的提交后故障触发 `rollback_to_edition(previous, expected_revision=candidate_rev)` 自动回滚并写入 `edition_switch_events(state=FAILED_ROLLED_BACK)`；`audit_forbidden_versions` 扫描 `bid_quotes` 与 `haul_audit_log`，废止候选的 `edition_id/config_hash` 出现次数必须为 0（受理侧不可能钉到临界候选）。
- **性能与内存门**：`cli bench --n 10000` 以同一确定性 cohort 对比 `engine_mixed`（快照基线）与 `runner_mixed`（快路径），每种模式在独立子进程中各跑 `--repeats`（默认 3）次冷启动并取最小耗时；判定 `speedup = baseline_best_seconds / optimized_best_seconds >= 1.2` 且选中运行的 `optimized.ru_maxrss_kb <= baseline.ru_maxrss_kb`（默认容差 0）。缓存容量由 `FREIGHT_CACHE_MAX_ENTRIES` 控制（默认 4096，`0` 无界）。

## 5. 对账与不变量（补充）

- 批不变性：同一 cohort 在原序、`random.shuffle` 后、`pad_to_batch ∈ {k,8,16,24,32}` 下，按 `sample_id` 对齐的逐笔向量/掩码/拒识完全一致；runner 补齐帧的 `frame_digest` 与 `assemble_bid_requests(..., pad_to_batch=...)` 规范路径相同。
- 版本血缘：每条报价结果的 `config_hash` 等于其受理票钉住的哈希；每次换版在 `edition_switch_events` 留痕（`COMMITTED / REJECTED / FAILED_ROLLED_BACK / ROLLED_BACK`）；失败/回滚候选版本不出现于换版完成后新受理的报价与日志。
- 内存有界：桥接/行装配/先验缓存均按 `config_hash` 隔离且 LRU 容量有界（先验按哈希分库、容量随版本数而非报价数增长）；连续多批万笔唯一货源后缓存条目数不超过上限。
- 性能：万笔混批快路径相对快照基线吞吐提升 ≥ 20%（实测约 1.4×），独立进程峰值 RSS 不超过基线（实测约 0.86×）。
- CLI 对抗入口：`fuzz` 与 `fault-replay` 任一不变量被破坏时以退出码 2 输出结构化错误；`bench --require-targets` 在性能/内存门未达标时退出码 2。
