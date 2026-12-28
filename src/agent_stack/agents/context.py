"""上下文预算 —— 判"这个会话该不该换人接手"。

用户要求：单 agent 会话过长时，自动总结全部内容、生成交接文件、
创建并发送给新的交接 agent，由它继续。

判据的选择
----------
用户口径（2026-11-07）：**交接发生在"窗口满→压缩"反复多次之后**，
不是窗口还没满就提前交。所以触发以压缩次数为准：

1. 同会话压缩次数 >= limit（默认 2）——窗口满了压缩一次还能忍；
   压缩两次说明摘要已经摘要过了，信息损耗开始大于收益
2. **仅在压缩遥测不可用时**才退回"上下文真的超限（`input_tokens >= window`）"
   兜底：读不到压缩记录的旧库/别的引擎不能假装安全，但能读到压缩次数时
   不再让单次超窗抢先换人（那违背"多次压缩后才交接"的口径）。

历史教训（为什么一度用占比早触发，为什么现在敢退掉它）：v2 曾同时
用"占比 ≥0.65"和"压缩次数 ≥2"，而当时压缩计数把跨会话历史算进来，
每个任务一上来就误报"近期压缩 3 次"、第一轮就交接——占比阈值是在
那个坑之后成为主判据的。现在 `_compress_count` 按 session_id 精确
过滤，跨会话误报已根除，压缩计数重新可信，早触发按用户口径退役。

数据源是**会话库**，不是模型自述。模型不会主动说"我该交接了"。
"""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_WINDOW = int(os.environ.get("HANDOFF_CONTEXT_WINDOW", "131072"))
DEFAULT_COMPRESS_LIMIT = int(os.environ.get("HANDOFF_COMPRESS_LIMIT", "2"))


def tracker(dbs: list[Path] | None = None) -> "ContextTracker":
    """从统一控制面板读交接阈值的工厂（`flow.handoff_*`）。

    为什么必须**调用时**读：这两个数以前只在 import 时读环境变量——面板
    看不见、也就调不动，而"什么算会话过长"是成本与质量的核心取舍。挂在
    面板上之后，网页改完下一轮 act() 生效（与 runner.panel_limits 同一条
    纪律）。面板读不到就退回环境变量/出厂值，绝不抛——预算判定是热路径。
    """
    window, compress = DEFAULT_WINDOW, DEFAULT_COMPRESS_LIMIT
    try:
        from agent_stack import limits as L
        f = L.overlay_flow()
        window = int(f.get("handoff_window") or window)
        compress = int(f.get("handoff_compress_limit") or compress)
    except Exception:  # noqa: swallow（面板模块坏了/limits.json 半截：丢的是自定义阈值，出厂值与环境变量兜底仍然成立；panel_limits 同一条纪律）
        pass
    return ContextTracker(dbs=dbs, window=window, compress_limit=compress)


@dataclass(frozen=True)
class Budget:
    """一次预算判定。`reasons` 为空 = 不需要交接。"""

    session_id: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    window: int = DEFAULT_WINDOW
    compress_count: int = 0
    reasons: tuple[str, ...] = field(default_factory=tuple)

    @property
    def used_ratio(self) -> float:
        return self.input_tokens / max(1, self.window)

    @property
    def should_handoff(self) -> bool:
        return bool(self.reasons)

    def explain(self) -> str:
        if not self.reasons:
            return (f"预算充足（{self.input_tokens}/{self.window}，"
                    f"{self.used_ratio:.0%}）")
        return "；".join(self.reasons)


class ContextTracker:
    """读会话库判预算。

    `dbs` 可注入：测试传一个临时 sqlite，不碰真实家目录。
    生产默认读主库 + 全部 profile 库——会话记在**所属 profile** 的库里，
    只读主库会让 token 恒为 0，于是预算永远不触发（静默失效）。
    """

    def __init__(self, dbs: list[Path] | None = None, *,
                 window: int = DEFAULT_WINDOW,
                 compress_limit: int = DEFAULT_COMPRESS_LIMIT):
        self._dbs = dbs
        self.window = window
        self.compress_limit = compress_limit

    @property
    def dbs(self) -> list[Path]:
        if self._dbs is not None:
            return self._dbs
        from agent_stack.ports.session import default_dbs
        return default_dbs()

    def budget(self, session_id: str) -> Budget:
        if not session_id:
            return Budget(window=self.window)
        row = self._row(session_id)
        if row is None:
            # 会话还没落库（刚起，hermes 写库有延迟）或已被清理。
            # **不当成"超预算"**：判定不了就是判定不了，给 reasons 会让
            # should_handoff=True——每个新会话一上来就触发一次无意义的交接，
            # 交接出的新会话同样不在库里，下一轮再交接一次……一次库延迟
            # 就能滚成交接风暴。真正的超预算必然伴随"库里读得到大数字"，
            # 那条路在下面；这里只能诚实地返回"无法判定"。
            return Budget(session_id=session_id, window=self.window)
        tin, tout, ncompress, comp_known = row
        reasons: list[str] = []
        if ncompress >= self.compress_limit:
            reasons.append(f"同会话压缩 {ncompress} 次 ≥ {self.compress_limit}")
        if tin >= self.window and not comp_known:
            # 有压缩遥测时只认压缩次数；读不到压缩遥测才用"超窗口"兜底，
            # 避免旧库/别的引擎让交接能力静默失效。
            reasons.append(f"上下文已超窗口（{tin}/{self.window}，压缩遥测不可用）")
        return Budget(session_id=session_id, input_tokens=tin,
                      output_tokens=tout, window=self.window,
                      compress_count=ncompress,
                      reasons=tuple(reasons))

    def _row(self, session_id: str) -> tuple[int, int, int, bool] | None:
        for db in self.dbs:
            try:
                con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            except sqlite3.Error:  # noqa: swallow（这个库打不开就试下一个（多库轮询））
                continue
            try:
                r = con.execute(
                    "select input_tokens, output_tokens from sessions where id = ?",
                    (session_id,)).fetchone()
                if not r:
                    continue
                n, known = self._compress_count(con, session_id)
                return int(r[0] or 0), int(r[1] or 0), n, known
            except sqlite3.Error:  # noqa: swallow（这个库查不动就试下一个（多库轮询））
                continue
            finally:
                con.close()
        return None

    @staticmethod
    def _compress_count(con: sqlite3.Connection, session_id: str) -> tuple[int, bool]:
        """同会话的压缩次数；`known=False` 表示压缩遥测读不到（旧库/缺表）。

        schema 自适应是必须的：`session_model_usage` 的列在 Hermes 不同版本里
        变过。硬写列名会 OperationalError，而那个异常会被上层当成"读库失败"
        吞掉——于是这个信号静默失效，看起来一切正常。返回 known 让调用方
        区分"确实 0 次压缩"与"读不到压缩遥测"：只有后者才允许用超窗口兜底。
        """
        try:
            cols = {r[1] for r in con.execute("pragma table_info(session_model_usage)")}
            if "session_id" not in cols or "task" not in cols:
                return 0, False
            n = int(con.execute(
                "select count(*) from session_model_usage "
                "where task='compression' and session_id=?", (session_id,)
            ).fetchone()[0] or 0)
            return n, True
        except sqlite3.Error:
            return 0, False


def transcript(session_id: str, dbs: list[Path] | None = None, *,
               limit: int = 240, max_chars: int = 60000) -> str:
    """从会话库读原始对话。**交接总结的输入必须是事实，不是模型的回忆。**

    截断策略：取**最后** `limit` 条而不是最前。交接要的是"干到哪了"，
    最早的寒暄与角色提示词对下一个 agent 没有价值。
    超 `max_chars` 时从头部丢整条，不切半条——切一半的 JSON 比没有更糟。
    """
    if not session_id:
        return ""
    dbs = dbs if dbs is not None else _all_dbs()
    rows: list[tuple[str, str, str]] = []
    for db in dbs:
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        except sqlite3.Error:  # noqa: swallow（这个会话库打不开（被锁或损坏）就换下一个：拼不出上下文时返回空串，绝不编一段历史）
            continue
        try:
            rows = con.execute(
                "select role, coalesce(tool_name,''), coalesce(content,'') "
                "from messages where session_id = ? order by timestamp desc limit ?",
                (session_id, limit)).fetchall()
        except sqlite3.Error:
            rows = []
        finally:
            con.close()
        if rows:
            break
    if not rows:
        return ""
    # rows 是 timestamp desc（最新在前）。从最新整条往回选，超预算
    # 丢的是最旧整条，绝不像旧实现那样 reverse 后从头累加、把最新
    # 进展截掉。最新一条本身超限时保留其尾部（结论通常在尾部）并
    # 留截断标记，不返空串让交接误以为没有历史。
    if max_chars <= 0:
        return ""
    picked: list[str] = []
    total = 0
    for role, tool, content in rows:
        tag = f"{role}:{tool}" if tool else role
        line = f"### {tag}\n{content}\n"
        if total + len(line) <= max_chars:
            picked.append(line)
            total += len(line)
            continue
        if not picked:
            marker = f"### {tag}\n…[单条超限，已保留尾部]\n"
            if max_chars <= len(marker):
                return line[-max_chars:]
            keep = max(0, max_chars - len(marker) - 1)
            picked.append(marker + str(content)[-keep:] + "\n"
                          if keep else marker)
        break
    picked.reverse()
    return "".join(picked)


def _all_dbs() -> list[Path]:
    from agent_stack.ports.session import default_dbs
    return default_dbs()
