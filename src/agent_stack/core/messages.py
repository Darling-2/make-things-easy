"""消息类型口径——只放常量，不导入任何东西。

为什么值得单独一个文件
----------------------
"哪种消息会触发执行"这个判断散落在三处，而且三份**互相不一致**：

| 位置 | 集合 | 后果 |
|---|---|---|
| `agent-bridge.py` | `{request, task_assignment}` | 正确（真实任务就是 `task_assignment`） |
| `health.py` | `{request, broadcast, task}` | 数不到真实任务 → 积压恒为 0，看起来队列永远健康 |
| `scheduler.py` | 没有集合，**所有**队列文件都算 P0 | 一条 `response` 回执就让调度器认为"P0 在排队"，永久不开工 |

第三种最隐蔽：功能看起来正常，只是什么都不做了，而打印的理由是
"1 条 P0 排队：user-demo/resp-179"，人会以为是有人真在等。

放这里而不是放 topic.py：scheduler/health 都不导入 topic，为避免
循环导入，用一个零依赖的常量模块最省事。一致性由
`tests/invariants-privilege.py` 的 P7 断言兜住。
"""

from __future__ import annotations

# 只有这两种消息会让 bridge 真正拉起一个模型会话。
# 其它类型（response / broadcast 回执 / 通知）都是"给人看的"，不执行。
TRIGGERING = frozenset({"request", "task_assignment"})
