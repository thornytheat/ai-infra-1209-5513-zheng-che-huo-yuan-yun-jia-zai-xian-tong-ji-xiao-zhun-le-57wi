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
