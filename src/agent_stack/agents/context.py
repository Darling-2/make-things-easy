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

import json
import os
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from agent_stack.runtime.paths import home as _home

METER_FILE = "session_meter.json"
_METER_MAX_SESSIONS = 500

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

    def budget(self, session_id: str, *, topic: str = "",
               meter_root: Path | None = None) -> Budget:
        if not session_id:
            return Budget(window=self.window)
        row = self._row(session_id)
        if row is None:
            # 非 Hermes 会话不在 `~/.hermes/state.db` 里——此前这里直接返回
            # 空 Budget，导致 claude/codebuddy/mcode/API 会话的 handoff 永远不触发。
            # 只有调用方显式给了 topic/meter_root（热路径由 _run_session 传入
            # 当前 topic 根）才查系统自己的计量账本；纯 dbs 注入的单测不碰文件系统。
            if topic or meter_root is not None:
                mrow = read_turn_meter(
                    session_id, topic=topic, meter_root=meter_root)
                if mrow is not None:
                    ctx_tok, ncompress, comp_known, tout = mrow
                    reasons: list[str] = []
                    if ncompress >= self.compress_limit:
                        reasons.append(
                            f"同会话压缩 {ncompress} 次 ≥ {self.compress_limit}")
                    if ctx_tok >= self.window and not comp_known:
                        reasons.append(
                            f"上下文已超窗口（{ctx_tok}/{self.window}，"
                            "压缩遥测不可用）")
                    return Budget(session_id=session_id, input_tokens=ctx_tok,
                                  output_tokens=tout, window=self.window,
                                  compress_count=ncompress,
                                  reasons=tuple(reasons))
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
               limit: int = 240, max_chars: int = 60000,
               topic: str = "", root: Path | str | None = None) -> str:
    """从会话库读原始对话。**交接总结的输入必须是事实，不是模型的回忆。**

    Hermes `state.db` 查不到时（非 Hermes CLI / HTTP / API 驱动），若给了
    `topic` 则回退读系统自己的转录账本 `<topics>/<topic>/transcripts/*.jsonl`
    中该 `session_id` 的轮次，不再让交接摘要拿不到非 Hermes 的对话事实。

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
    if not rows and topic:
        rows = _own_transcript_rows(session_id, topic=topic, root=root,
                                    limit=limit)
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


# ── 非 Hermes 会话计量账本（上下文占用 + 压缩次数） ─────────────────
def _meter_path(topic: str, meter_root: Path | str | None = None) -> Path | None:
    if not topic:
        return None
    base: Path | None
    if meter_root is not None:
        base = Path(meter_root)
    else:
        from agent_stack.ports.session import topics_root
        base = topics_root()
    # 与 _transcribe 同一纪律：相对根只出现在测试假存储里，落盘会污染 cwd。
    if not Path(base).is_absolute():
        return None
    from agent_stack.store import transcripts as TR
    return TR.transcript_dir(base, topic).parent / METER_FILE


def _meter_load(p: Path) -> dict:
    """读取计量文件；缺失/损坏/非对象都按空账本处理。"""
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}
        return data
    except (OSError, ValueError):
        return {}


def _meter_apply_telemetry(entry: dict, *, context_tokens,
                           compressions_delta: int, compressions_abs,
                           comp_known, output_tokens) -> None:
    """把本轮遥测合并进单会话 entry（压缩数取绝对值/增量的较大口径）。"""
    ncomp = int(entry.get("compressions") or 0)
    if compressions_abs is not None:
        ncomp = max(ncomp, max(0, int(compressions_abs)))
    if compressions_delta:
        ncomp += max(0, int(compressions_delta))
    entry["compressions"] = ncomp
    if context_tokens is not None:
        entry["context_tokens"] = max(0, int(context_tokens))
    else:
        entry.setdefault("context_tokens", 0)
    if comp_known is not None:
        entry["comp_known"] = bool(comp_known)
    else:
        entry.setdefault("comp_known", False)
    if output_tokens is not None:
        entry["output_tokens"] = max(0, int(output_tokens))
    from datetime import datetime
    entry["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _meter_evict(data: dict) -> None:
    """超过会话数上限时，按 updated_at 最旧的条目淘汰。"""
    if len(data) <= _METER_MAX_SESSIONS:
        return
    oldest = sorted(
        data.items(),
        key=lambda kv: str((kv[1] or {}).get("updated_at") or "")
        if isinstance(kv[1], dict) else "")[:len(data) - _METER_MAX_SESSIONS]
    for k, _ in oldest:
        data.pop(k, None)


def _meter_atomic_write(p: Path, data: dict) -> None:
    """临时文件 + fsync + os.replace 原子落盘；失败清理临时文件后抛出。"""
    import tempfile
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
    except Exception:
        Path(tmp).unlink(missing_ok=True)
        raise


def record_turn_meter(*, session_id: str, topic: str,
                      meter_root: Path | str | None = None,
                      context_tokens: int | None = None,
                      compressions_delta: int = 0,
                      compressions_abs: int | None = None,
                      comp_known: bool | None = None,
                      output_tokens: int | None = None) -> None:
    """把本轮观测到的上下文占用/压缩遥测记到 `<topic>/session_meter.json`。

    旁路观测账本：任何读写失败都只丢一次观测，绝不抛进会话主链路。
    """
    if not session_id or not topic:
        return
    p = _meter_path(topic, meter_root)
    if p is None:
        return
    from agent_stack.ports import filelock as FILELOCK

    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        lock = p.with_suffix(p.suffix + ".lock")
        with open(lock, "a+") as fh:
            FILELOCK.lock(fh)
            try:
                data = _meter_load(p)
                prev = data.get(session_id)
                entry = dict(prev) if isinstance(prev, dict) else {}
                _meter_apply_telemetry(
                    entry, context_tokens=context_tokens,
                    compressions_delta=compressions_delta,
                    compressions_abs=compressions_abs,
                    comp_known=comp_known, output_tokens=output_tokens)
                data[session_id] = entry
                _meter_evict(data)
                _meter_atomic_write(p, data)
            finally:
                FILELOCK.unlock(fh)
    except Exception:  # noqa: swallow（计量旁路写不进去不影响会话结果，预算按未知处理）
        pass


def read_turn_meter(session_id: str, *, topic: str,
                    meter_root: Path | str | None = None
                    ) -> tuple[int, int, bool, int] | None:
    """读某会话的非 Hermes 计量：`(context_tokens, compressions, comp_known, output_tokens)`。"""
    p = _meter_path(topic, meter_root)
    if p is None or not session_id:
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    entry = data.get(session_id)
    if not isinstance(entry, dict):
        return None
    return (int(entry.get("context_tokens") or 0),
            int(entry.get("compressions") or 0),
            bool(entry.get("comp_known")),
            int(entry.get("output_tokens") or 0))


def api_meter_observation(meta: dict | None,
                          conversation: list | None
                          ) -> tuple[int | None, int, bool | None]:
    """从 API 驱动结果里提取本轮上下文占用估计与压缩增量。

    `api_agent` 的 `input_tokens` 是本轮工具循环所有请求的 prompt_tokens
    **累加值**（10 步工具循环会累加 10 次上下文），拿它跟窗口比会误判超窗。
    真正的当前上下文占用看 `conversation` 估算 token；压缩增量取
    `SessionCompressor` 上报的 `compressions`（摘要压缩次数，不含免费修剪）。
    """
    ctx_tok: int | None = None
    if conversation:
        try:
            from agent_stack.agents import session_compress as SC
            ctx_tok = int(SC.estimate_messages(conversation))
        except Exception:  # noqa: swallow（估算失败退回 None，保留上一轮读数）
            ctx_tok = None
    sc = (meta or {}).get("session_compress")
    if isinstance(sc, dict):
        delta = max(0, int(sc.get("compressions") or 0))
        known = True if sc.get("enabled") else False
        return ctx_tok, delta, known
    return ctx_tok, 0, None


def _context_tokens_from_file(f) -> list[int] | None:
    """读单个 CodeBuddy JSONL 的 contextTokens 序列；文件不可读返回 None。"""
    vals: list[int] = []
    try:
        with open(f, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"context-usage"' not in line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:  # noqa: swallow（半截/坏 JSON 行跳过，其余行仍可用）
                    continue
                if isinstance(obj, dict) and obj.get("type") == "context-usage":
                    v = obj.get("contextTokens")
                    if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
                        vals.append(int(v))
    except OSError:  # noqa: swallow（单文件读取失败换下一个候选文件）
        return None
    return vals


def _compression_drops(vals: list[int]) -> int:
    return sum(
        1 for a, b in zip(vals, vals[1:])
        if a >= 30000 and b <= a // 2 and a - b >= 20000)


def codebuddy_context_meter(session_id: str) -> tuple[int, int, bool]:
    """读 CodeBuddy 自己的会话 JSONL 里的 `context-usage` 遥测。

    返回 `(context_tokens, compressions, comp_known)`：
    - `contextTokens` 是运行时记录的真实上下文 token 占用（非模型自报）；
    - 非交互 `--resume` 会话里上下文只会因压缩而大幅收缩：相邻两次
      context-usage 记录满足「前次 ≥30000 且本次 ≤前次一半且差 ≥20000」
      记为一次上下文压缩。该阈值很严，日常工具输入波动不会触发；
    - 找不到该会话的 context-usage 记录时 `comp_known=False`（遥测不可用）。
    """
    if not session_id or "/" in session_id or "\\" in session_id \
            or ".." in session_id:
        return 0, 0, False
    # 跟随 AGENT_STACK_HOME：隔离环境不得读宿主真 ~/.codebuddy 里的
    # 会话转录（那是用户真实私人会话，跨实例串读既污染又泄密）。
    proj_root = _home() / ".codebuddy" / "projects"
    try:
        files = sorted(proj_root.glob(f"*/{session_id}.jsonl"),
                       key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:  # noqa: swallow（目录读不了当无 CodeBuddy 遥测，由调用方按未知处理）
        return 0, 0, False
    for f in files:
        vals = _context_tokens_from_file(f)
        if vals is None:
            continue
        if vals:
            drops = _compression_drops(vals)
            return vals[-1], drops, True
    return 0, 0, False


def _own_transcript_rows(session_id: str, *, topic: str,
                         root: Path | str | None = None,
                         limit: int = 240) -> list[tuple[str, str, str]]:
    """从系统转录账本里捞某个 `session_id` 的轮次（按时间正序返回末尾 limit 条）。"""
    from agent_stack.store import transcripts as TR
    if root is None:
        from agent_stack.ports.session import topics_root
        base = topics_root()
    else:
        base = Path(root)
    tdir = TR.transcript_dir(base, topic)
    try:
        files = sorted(tdir.glob("*.jsonl"),
                       key=lambda p: p.stat().st_mtime, reverse=True)[:80]
    except OSError:  # noqa: swallow（目录不存在/不可读返回空，由 summarize 走事实层兜底）
        return []
    items: list[tuple[str, str, str]] = []
    for f in files:
        try:
            with open(f, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if session_id not in line:
                        continue
                    try:
                        row = json.loads(line)
                    except ValueError:  # noqa: swallow（坏 JSON 行跳过，不混进交接摘要）
                        continue
                    if not isinstance(row, dict) or row.get("session_id") != session_id:
                        continue
                    at = str(row.get("at") or "")
                    p_txt = str(row.get("prompt") or "")
                    o_txt = str(row.get("output") or "")
                    if p_txt:
                        items.append((at, "user", p_txt))
                    if o_txt:
                        items.append((at, "assistant", o_txt))
        except OSError:  # noqa: swallow（单文件读取异常跳过，保留已读到的轮次）
            continue
    items.sort(key=lambda t: t[0])
    tail = items[-max(1, int(limit)):] if items else []
    return [(role, "", content) for _at, role, content in tail]
