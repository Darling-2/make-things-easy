"""swarm 复用线的隔离面（B7）。

实现只有两处：
  · `swarm.views`  控制台 swarm 面只读投影（原 apps/swarm_views.py）
  · `swarm.doctor` swarm 面自检（原 apps/swarm_doctor.py）

隔离纪律（`scripts/arch-map.py --check` 的「隔离面」闸守门）：
  · 核心层（contracts/ports/runtime/gateways/agents/flow/ops/store）与
    控制台数据层（apps/console.py 等）**不得 import 本包**；
  · 只有入口脚本 `scripts/agent-dashboard.py`、`scripts/swarm-doctor.py`
    与兼容薄壳 `apps/swarm_views.py` / `apps/swarm_doctor.py` 可以引用；
  · 新增 swarm 面能力放本包内，不再往 `apps/` 顶层或核心层里长。
"""
