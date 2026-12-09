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
- **旺季混批运行时 (`mixed_batch`)**：缓存无关的逐笔纯函数快路径，乱序/补齐空槽下每笔特征向量、掩码与 OOD 拒识和独算严格一致；LRU 有界缓存（`FREIGHT_CACHE_MAX_ENTRIES`，默认 4096，`0` 表示不限）杜绝万笔唯一货源后内存无限增长。
- **晚到报价补正重试 (`quote_intake`)**：报价受理即钉住当时已提交的 Schema 版本（`PIN_EDITION_AT_ACCEPT`）；依据补正后重试在同一调用内同步重算冷启层级/OOD 拒识与最终 6 维特征，`bid_quotes` 最新结果与 `quote_attempts` 谱系原子更新。
- **并发换版裁定 (`version_switch`)**：换版门串行化“受理读指针”与“切换全过程”，提交前 CAS/窗口失败原样回滚事务，提交后故障自动 CAS 回滚并登记 `edition_switch_events`；在途报价按受理钉版完结，失败/废止版本不会出现在新受理报价与 `haul_audit_log` 中。
- **SQLite WAL 血缘审计 (`haul_feat_journal`)**：记录每次装配帧摘要、`config_hash`、回退计数与穿越拦截次数。

## 旺季混批验证 CLI

```bash
# 随机乱序 + 补齐空槽 + 缺失/OOD/穿越对抗，逐笔与独算对账（有不一致则退出码 2）
PYTHONPATH=src python3 -m freight_bid_feats.cli fuzz --cases 24 --seed 2611

# 并发接单 + 提交/回滚/提交后故障自动回滚/CAS 陈旧/窗口重叠全序列重放
PYTHONPATH=src python3 -m freight_bid_feats.cli fault-replay --quotes 160 --workers 8

# 万笔混批吞吐与峰值内存基准：对照快照基线，要求 speedup>=1.2 且峰值 RSS 不超基线
PYTHONPATH=src python3 -m freight_bid_feats.cli bench --n 10000
#   默认每种模式在独立子进程各跑 3 次取最佳冷启动耗时，用 ru_maxrss 比对峰值；
#   --repeats 1 为单次测量；--in-process 为进程内诊断；--require-targets 未达标时退出码 2。

# 单文件混批装配 / 单笔报价受理与补正重试
PYTHONPATH=src python3 -m freight_bid_feats.cli mixed-batch --input-json sample_data/normal_bid_requests.json --pad-to 8
PYTHONPATH=src python3 -m freight_bid_feats.cli quote-submit --input-json quote.json
PYTHONPATH=src python3 -m freight_bid_feats.cli quote-retry --quote-id Q-1 --correction-json correction.json

# 启动 HTTP 服务（等价于 python -m freight_bid_feats.server）
PYTHONPATH=src python3 -m freight_bid_feats.cli run --port 18513
```

新增 HTTP 端点：`POST /v1/batch/mixed`、`POST /v1/quotes/accept|submit|process|correct-retry`、`GET /v1/quotes`、`POST /v1/schemas/switch`、`POST /v1/schemas/rollback`、`GET /v1/switch/state`。

当前环境实测（Python 3.11，容器内）：万笔混批快路径约 0.19s（~5.3 万笔/s）对基线约 0.26s（~3.8 万笔/s），加速约 **1.4×**；独立进程峰值 RSS 约 66MB 对基线约 76MB（**0.86×**）。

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
