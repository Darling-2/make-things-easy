# 入口清单（manifest）

新增/删除入口必须同步本表；`python3 scripts/entrypoint-check.py` 校验。

| 入口 | 用途 |
|---|---|
| `bin/agent-stack` | CLI 主入口 |
| `scripts/flow.py` | Topic 推进/结果 |
| `scripts/autonomy.py` | 自主探索 |
| `scripts/manager.py` | Topic Manager 巡检 |
| `scripts/agent-dashboard.py` | 控制台 HTTP（:9200） |
| `scripts/agent-gateway.py` | 外部提交 HTTP（:9300） |
| `scripts/agent-bridge.py` | 消息投递桥 |
| `scripts/agent-inbox.py` | 外部信箱 |
| `scripts/supervisor.py` | 监督/恢复 |
| `scripts/quad-bench.py` | Quad/single 同预算基准 |
| `scripts/legacy-drain.py` | legacy 排空观测 |
| `scripts/model-provenance.py` | 模型生成数据 provenance |
| `scripts/entrypoint-check.py` | 本清单校验 |
| `dashboard/console.html` | 控制台页面 |
