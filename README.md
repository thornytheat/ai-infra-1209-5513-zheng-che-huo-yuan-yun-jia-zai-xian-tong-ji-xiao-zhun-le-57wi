> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# freight_bid_feats — 整车货源报价线上特征版本兼容与冷启兜底

纯 Python 3.11 标准库实现的整车货源报价特征工程与冷启兜底服务（CLI + ThreadingHTTPServer + SQLite WAL 持久化台账）。

## 核心能力

- **Schema 生效窗口与乐观锁 (`haul_schema_registry`)**：半开 UTC 区间 `[valid_from_utc, valid_until_utc)` 重叠检验、`expected_revision` CAS 乐观锁与确定性 `config_hash` 计算。
- **跨版本特征桥接 (`lane_feature_bridge`)**：将 `v1` 里程/吨位/过路费快照对齐至 `v2` 走廊归一化向量，并按 `config_hash` 自动失效本地缓存。
- **时序防穿越拦截 (`trip_leakage_shield`)**：严格按 `event_ts < request_ts_utc` 截断历史运单并拦截 `actual_unload_ts` 等发车后字段，支持因果 Out-Of-Fold 均值计算。
- **数值稳定漂移监控 (`toll_drift_detector`)**：基于 Welford 单趟方差与偏移免疫算法（`1e5` 偏移及常数特征零除保护）与平滑 PSI 监控路桥费分布漂移。
- **多级冷启与 OOD 兜底 (`cold_lane_fallback`)**：按 `lane -> province_pair -> global` 层级回退，结合温度缩放置信度校准与 OOD 拒识门限。
- **批不变特征帧装配 (`bid_feature_assembler`)**：处理空批/全缺失/部分缺失三态安全，保证 `batch=1` 与 `batch=8` 动态补齐输出严格一致。
- **SQLite WAL 血缘审计 (`haul_feat_journal`)**：记录每次装配帧摘要、`config_hash`、回退计数与穿越拦截次数。

## 快速运行

```bash
# 单元测试
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# CLI 演示与退化测试
PYTHONPATH=src python3 -m freight_bid_feats.cli demo
PYTHONPATH=src python3 -m freight_bid_feats.cli degraded

# 启动 HTTP 服务（默认端口 8000，Compose 映射 18513）
PYTHONPATH=src PORT=18513 python3 -m freight_bid_feats.server
```
