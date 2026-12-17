"""合并后复验 —— 代码评审文章里的"merge queue"在本机的等价物。

为什么需要
----------
每个工作流在自己的 worktree 里通过验收，只能证明"单独成立"。两个部分
分别通过、合并到同一工作区后互相踩坏（文件被覆盖、导入路径变了、集成
命令缺件）是评审里最难靠读 diff 发现的一类问题。Anthropic 的做法是
merge queue：把变更应用到最新 main 后**重跑全部检查**；本模块做同一件事，
只是对象是 topic 工作区。

只复验 succeeded 的工作流：blocked/cancelled 的产物本来就不该被当作交付。
失败不是"模型判不过"，而是确定性证据——返回失败项，让 runner 按归属
回打工作流并重新走汇总；不在这里直接判 topic 死刑。
"""

from __future__ import annotations

from pathlib import Path

from agent_stack.contracts import WorkstreamState
from agent_stack.flow import workspace as WS


def run(store, topic: str, workspace: Path, *, log=None,
        timeout: int | None = None) -> tuple[bool, list[dict]]:
    """在合并后的工作区重跑每个成功工作流的验收命令。

    返回 `(是否全过, 失败项)`。失败项形状：
    `{"id": ..., "detail": "..."}`
    """
    log = log or (lambda m: None)
    ws_dir = Path(workspace)
    rows = [w for w in store.load_workstreams(topic)
            if w.state == WorkstreamState.SUCCEEDED.value]
    if not rows:
        return True, []
    tmo = int(timeout or WS.topic_verify_timeout(store, topic))
    failures: list[dict] = []
    for w in rows:
        ok, detail = WS.verify(w.to_dict(), ws_dir, timeout=tmo)
        if ok:
            log(f"  ✓ 合并后复验通过：{w.id}")
        else:
            failures.append({"id": w.id, "detail": str(detail or "")[:400]})
            log(f"  ✗ 合并后复验失败：{w.id}：{str(detail)[:160]}")
    return not failures, failures


__all__ = ["run"]
