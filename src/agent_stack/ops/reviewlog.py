"""reviewlog —— 按会话隔离的审查记忆：同一个对象连续，不同对象互不可见。

为什么需要"会话"这个概念
------------------------
审查者要能**连续地**跟同一个对象讨论：

    "上一回合我让你补一条能跑的命令，你补了吗？"
    "上次你说这个方向和 X 重复，这轮为什么又提了同一个？"

但记忆绝不能串门：

  · 探索者 #1 的方向讨论，不该出现在探索者 #2 的判定材料里；
  · 执行者 t1 的缺陷清单，不该出现在执行者 t2 的判定里；
  · **最终裁判不该看到中间闸门的意见**——那是"预判"，不是盲审。

所以记忆的键是 `topic/role#instance`，**一个键一个文件**，读写都只认这个键。

三条硬保证（都有测试）
----------------------
1. **隔离**：`history(k)` 只读 `k` 的文件，并丢弃 `session` 字段对不上的行
   （防的是文件被复用/改名之后串味）。
2. **盲审**：`allow` 之外的键一律读不到——返回空，不抛异常。最终裁判用
   `blind(["final"])` 建一个只读得到自己的视图。
3. **只留同一目标**：键里带 topic，换目标就是换文件，新 topic 不会继承旧结论。

存储走 StatePort（`ports/state`），不自己 `open()`：追加是单行单写，
两个进程同时写也不会交错坏行。
"""

from __future__ import annotations

import re
from datetime import datetime

from agent_stack.ports import state as PSTATE

# 角色的规范名。写死在这里，避免各处拼错（"executor" / "exec" 混用会让
# 记忆悄悄分裂成两份，而两边都"看起来正常"）。
ROLES = ("explorer", "planner", "executor", "checker", "final", "life")

_SAFE = re.compile(r"[^A-Za-z0-9_.-]+")


def _clean(s: str) -> str:
    return _SAFE.sub("-", str(s or "").strip()).strip("-.")[:60]


def key(topic: str, role: str, instance: str = "") -> str:
    """会话键：`topic/role` 或 `topic/role#instance`。

    `instance` 是**同一个角色下的第几个对象**（执行者 t1 / t2、探索者 #1 / #2）。
    不给 instance 就是"这个角色在这个 topic 上的总账"。
    """
    t = _clean(topic) or "no-topic"
    r = _clean(role) or "unknown"
    i = _clean(instance)
    return f"{t}/{r}#{i}" if i else f"{t}/{r}"


class ReviewLog:
    """一个审查者的记忆。`allow` 是它**允许读**的键集合（盲审用）。"""

    def __init__(self, root, *, allow: set[str] | None = None) -> None:
        self.root = root
        self.store = PSTATE.JsonState(root)
        # allow=None 表示"不限制"（同一个审查者对自己负责的所有会话）。
        # allow={"a/b"} 表示只读得到这一个——最终裁判就该这么建。
        self.allow = None if allow is None else {str(x) for x in allow}
        self.denied = 0          # 被拦掉的次数，给测试和排障看

    # ── 内部 ──────────────────────────────────────────────
    def _file(self, k: str) -> str:
        return f"{k}.jsonl"

    def _permitted(self, k: str) -> bool:
        if self.allow is None:
            return True
        if k in self.allow:
            return True
        self.denied += 1
        return False

    # ── 写 ────────────────────────────────────────────────
    def append(self, k: str, rec: dict) -> bool:
        """记一条。**强制写入 session 字段**，读的时候要校验它。"""
        if not self._permitted(k):
            return False
        row = {"at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
               "session": k, **(rec or {})}
        row["session"] = k            # 调用方不能覆盖
        return self.store.append(self._file(k), row)

    # ── 读 ────────────────────────────────────────────────
    def history(self, k: str, limit: int = 8) -> list[dict]:
        """这个会话自己的历史。**别的会话的行一律丢掉。**"""
        if not self._permitted(k):
            return []
        rows = self.store.read_lines(self._file(k), limit=None) or []
        mine = [r for r in rows if str(r.get("session") or "") == k]
        return mine[-limit:] if limit else mine

    def brief(self, k: str, limit: int = 5) -> list[str]:
        """给提示词用的短句。**只来自这一个会话。**

        写进提示词的必须是人话，不是 JSON——裁判读 JSON 会开始数括号，
        而不是接着上次的思路往下判。
        """
        out: list[str] = []
        for r in self.history(k, limit=limit):
            at = str(r.get("at") or "")[5:16]
            verdict = r.get("verdict") or "?"
            fb = str(r.get("feedback") or "").replace("\n", " ")[:110]
            line = f"{at} 第{r.get('round', 0)}回合 {verdict}"
            if fb:
                line += f"：{fb}"
            out.append(line)
            ans = str(r.get("answer") or "").replace("\n", " ")[:110]
            if ans:
                out.append(f"    它当时回答：{ans}")
        return out

    def rounds(self, k: str) -> int:
        """这个会话已经讨论过几轮（续上时用，不要从 0 重新数）。"""
        return len([r for r in self.history(k, limit=0)
                    if r.get("kind") == "round"])

    def last(self, k: str) -> dict:
        h = self.history(k, limit=1)
        return h[0] if h else {}

    # ── 视图 ──────────────────────────────────────────────
    def blind(self, allow) -> "ReviewLog":
        """同一个存储，但**只读得到 allow 里的键**。

        最终裁判用它：它能看到自己上次对同一个 topic 说过什么，
        但看不到探索者/执行者那些会话——否则就是"预判"，不是盲审。
        """
        return ReviewLog(self.root, allow={str(x) for x in allow})


__all__ = ["ROLES", "ReviewLog", "key"]
