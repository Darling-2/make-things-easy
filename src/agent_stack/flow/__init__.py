"""flow —— 编排。**只认数据，不认角色名。**

这个包是 v3 与 v2 最大的差别所在。

v2 的编排是 `pipeline.run()` 里的一个 while 循环（约 400 行），
里面同时处理：分级、评估、规划、闸门、管理者、登记、分波、执行、
返工、终审、交付。加一个环节就要动那个循环，而那个循环里每个分支
都依赖前一个分支设置的局部变量。

v3 拆成六个阶段 + 一个通用循环：

  `review_loop.py`  生产 → 审查 → 返工。**全系统只有这一个循环实现**
  `intake.py`       打标签、定优先级、抢占
  `discovery.py`    探索 → 检查 → 立项
    `workstream.py`   单个并行工作流（内部用自己的 review_loop）
  `assembly.py`     汇总拼装 → 检查
  `final_review.py` 高 rank 终审
  `runner.py`       `{phase: handler}` 表驱动

关键约束：**`flow/` 里不出现 `if role == "executor"` 这种分支。**
角色是数据字段（`Workstream.agent`），不是代码路径。
出现角色分支就说明"角色"这个概念还没被抽象干净。
"""

from __future__ import annotations

__all__ = ["plan_check", "review_loop", "intake", "discovery", 
           "workstream", "assembly", "final_review", "runner"]
