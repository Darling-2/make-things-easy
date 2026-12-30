"""交接 —— 把"干到一半的活"完整交给下一个 agent。

用户要求：会话过长时自动总结全部内容、生成交接文件、创建并发送给新的
交接 agent，由它继续。

这条链路最容易做错的地方是**让模型自由发挥**。所以这里分三层：

1. **事实层**（代码算，不靠模型）：改了哪些文件、指纹是多少、
   验证命令上次返回几、在哪个工作目录。这一层永远存在，
   即使模型挂了，新 agent 也拿到这些。
2. **摘要层**（模型写）：目标、已完成、未完成、决策与理由、失败的尝试、
   下一步。这一层用 `complete_json` 强制 schema，模型不按格式就重试一次，
   再不行就留空——**留空比编造好**。
3. **校验层**（代码判）：`HandoffPackage.validate()`。缺关键段就退化成
   只有事实层的包，并记下 `reason` 说明降级原因。

三层分开的理由：v2 只有摘要层（模型写一段 markdown），实测的坏结果是
下一个 agent 把"我觉得可以顺便改一下 X"当成任务的一部分——因为摘要里
没写"禁止事项"，而模型很乐意补全它认为合理的部分。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

from agent_stack.contracts import HandoffPackage
from agent_stack.contracts.handoff import REQUIRED_FIELDS
from agent_stack.core import token_budget as _TB
# 落盘下沉到 store 层：外部 API 只想读一个已存的交接包，不该被迫 import
# agents（那是向上依赖）。这里 re-export，老调用方（base.py 的 HF.save /
# HF.next_seq）写法不变。
from agent_stack.store.handoff import load, next_seq, root, save

# ── 摘要提示词 ──────────────────────────────────────────────
SUMMARY_SYS = """你是交接书记员。你的唯一任务是把一段进行中的工作，压缩成
下一个 agent 能**直接接着干**的交接包。

硬要求：
1. 只写对话与工具调用里**实际发生过**的事。没有证据的推测写成"未确认"。
2. `next_step` 必须是一个具体动作（"把第 42 行的 except 改成 except OSError"），
   不是"继续改进"。
3. `failed_attempts` 写清"试了什么、为什么不行"，让下一个 agent 不要重试。
4. `forbidden` 写清不许碰的东西（写集之外的文件、冻结区、别的 topic）。
5. `pending` 写没做完的；确实全做完就写空数组，并在 `done` 里写明完成。

只输出 JSON，不要解释。"""

#: 交给**旧会话本人**的自总结指令（handoff 是程序不是 agent，2026-11-07
#: 用户口径：程序创建新 agent、给旧 agent 发消息让它总结、把信息与产物
#: 交给新 agent、新 agent 顶替旧 agent 且角色不变）。旧会话经历过全程，
#: 比事后读会话库的转述少一层失真；失败自动退回"读库+内联压缩"。
SELF_SUMMARY_TIMEOUT_S = int(os.environ.get("HANDOFF_SELF_SUMMARY_TIMEOUT_S", "300"))


def self_summary_prompt(role: str, task_id: str, topic: str, workstream: str,
                        goal: str, constraints: list[str], write_set: list[str],
                        reason: str) -> str:
    """发给旧会话的总结指令。它就是上一条工作消息，不是新会话的开场。"""
    return (
        f"{SUMMARY_SYS}\n\n"
        f"补充：你是刚干完活的那个会话**本人**，上面的要求基于你自己的记忆执行，"
        f"不要去翻猜。只输出 JSON。\n\n"
        f"# 交接背景\n"
        f"角色：{role}　任务：{task_id}　topic：{topic}　工作流：{workstream}\n"
        f"原目标：{goal}\n"
        f"硬约束：{json.dumps(list(constraints or []), ensure_ascii=False)}\n"
        f"允许修改的文件：{json.dumps(list(write_set or []), ensure_ascii=False)}\n"
        f"交接原因：{reason}\n\n"
        f"# 输出\n按这个 schema 输出 JSON：\n{SUMMARY_SCHEMA}"
    )

SUMMARY_SCHEMA = """{
  "goal": "这次要做成什么（一句话）",
  "constraints": ["硬约束"],
  "done": ["已完成的具体动作"],
  "pending": ["未完成"],
  "decisions": [{"choice": "选了什么", "reason": "为什么"}],
  "failed_attempts": [{"what": "试了什么", "why": "为什么不行"}],
  "external_deps": ["外部依赖与当前状态"],
  "next_step": "下一轮第一个动作",
  "forbidden": ["明确不许做的"],
  "evidence": ["可核对的事实"]
}"""


def _sha256(p: Path) -> str:
    try:
        h = hashlib.sha256()
        with open(p, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()[:16]
    except OSError:
        return ""


def facts(cwd: Path | str, write_set: list[str],
          verify_results: dict[str, int] | None = None,
          verify_commands: list[str] | None = None) -> dict:
    """事实层。**不调模型**，纯代码算。

    只统计 `write_set` 里的文件：写集之外的东西即便存在也不该被下一个
    agent 当成"我该接着改的"。这同时是一条隐性的越界检查。

    `verify_commands`：任务定义里的验收命令清单。即便这次交接手里没有它们
    的返回码（`verify_results` 为空），也要把命令**列进包里**——否则新 agent
    不知道"干到什么程度算过"；而 `verify_commands` 是必填段，空着会让整个包
    被 `validate()` 判成降级。有返回码的标"上次实际返回"，没有的标"未记录，
    下一轮由流程重跑"，两种都不编造。
    """
    cwd = Path(cwd)
    files: list[dict] = []
    for rel in write_set or []:
        p = cwd / rel
        if p.is_file():
            try:
                size = p.stat().st_size
            except OSError:
                size = 0
            files.append({"path": rel, "sha256": _sha256(p), "bytes": size})
        else:
            files.append({"path": rel, "sha256": "", "bytes": 0})
    vr = verify_results or {}
    # 命令清单：显式传入的（任务定义）优先，其次才是"有返回码的那些"。
    cmds_src = list(verify_commands or []) or list(vr)
    cmds: list[dict] = []
    for c in cmds_src:
        if c in vr:
            cmds.append({"cmd": c, "rc": int(vr[c]), "note": "上次实际返回"})
        else:
            cmds.append({"cmd": c, "rc": -1,
                         "note": "本次交接未记录返回（下一轮由流程重跑）"})
    return {"key_files": files, "verify_commands": cmds}


# ── 校验层（代码判）──────────────────────────────────────────
# 角色提示词要求会话的最后一行写 `DONE` / `BLOCKED: 原因` / `QUESTION: 问题`。
# 上一任正好在收尾时被上下文超限切断，转述者就把这一行**原样抄进 next_step**。
# 而 `rotate()` 的提示词结尾是"现在开始执行 `next_step`"——于是接手的人收到的
# 命令是"去执行 DONE"，也就是什么都别做。实测 2026-11-04 08:08 生产包
# `wp7e-entrypoints-docs-p2-02.json` / `-p3-02.json` 的 next_step 就是 "DONE"。
# 所以这类字符串按"没给"处理，由事实层兜底，别让一个收尾协议冒充动作。
_TERMINAL_PAT = re.compile(
    r"^\s*(done|finished|complete(?:d)?|nothing|n/?a|none|ok|"
    r"完成|已完成|做完了|结束|无|没有|不需要)\s*[!.。！。、]*\s*$", re.I)
_STATUS_PAT = re.compile(r"^\s*(blocked|question)\s*[:：]", re.I)


def _is_action(s: str) -> bool:
    """`next_step` 到底是不是一句"下一步做什么"。"""
    s = str(s or "").strip()
    if not s:
        return False
    return not (_TERMINAL_PAT.match(s) or _STATUS_PAT.match(s))


# "这条已完成是在说**产出**了某个文件"。只认产出类动词：探索者常写
# "读取并分析了 X"，那种句子提到写集里的文件不代表文件已经存在，
# 把它判成虚假完成会把正确的交接包改坏。
_WRITE_PAT = re.compile(
    r"创建|新建|建了|写入|写了|写好|落成|生成|产出|输出|撰写|整理出|"
    r"修改|补充|编辑|更新|完成")


def _ghost_claims(done: list[str], key_files: list[dict]
                  ) -> tuple[list[str], list[str]]:
    """摘要说"做完了 X"，事实层却说 X 不在磁盘上/是空的。

    返回 `(虚假的完成条目, 对应的文件)`。判"不存在"用 `sha256 == ""`
    （`facts()` 只在文件真的读不到时才留空），判"空文件"用 `bytes == 0`。

    这里**不删信息**：虚假条目由调用方挪进 `evidence`（可核对的历史），
    真正要做的事补进 `pending` 与 `next_step`（下一个 agent 的行动依据）。
    """
    absent = {str(k.get("path") or "") for k in (key_files or [])
              if not k.get("sha256") or int(k.get("bytes") or 0) == 0}
    absent.discard("")
    if not absent:
        return [], []
    ghosts: list[str] = []
    files: list[str] = []
    for d in done or []:
        s = str(d or "")
        hit = sorted(p for p in absent
                     if (p in s or p.rsplit("/", 1)[-1] in s)
                     and _WRITE_PAT.search(s))
        if hit:
            ghosts.append(s)
            files += [p for p in hit if p not in files]
    return ghosts, files


def _fact_next_step(f: dict, goal: str) -> str:
    """摘要给不出可执行动作时，由**事实层**兜底的一句下一步。"""
    paths = ", ".join(x["path"] for x in f["key_files"][:5]) or "工作目录"
    miss = [x["path"] for x in f["key_files"]
            if not x["sha256"] or int(x["bytes"] or 0) == 0]
    if miss:
        return (f"先产出 {'、'.join(miss[:5])}（交接包生成时它不在工作目录里或为空），"
                f"再按 verify_commands 自检；目标：{goal[:120]}")
    return f"先读 {paths} 确认现状，再继续目标：{goal[:120]}"


def _self_summary(resume, session_id: str, *, role: str, task_id: str,
                  topic: str, workstream: str, goal: str,
                  constraints: list[str], write_set: list[str],
                  reason: str, log):
    if resume is None or not session_id:
        return {}, False
    try:
        from agent_stack.core.jsonx import extract_json
        raw = resume(session_id, self_summary_prompt(
            role, task_id, topic, workstream, goal,
            constraints, write_set, reason),
            SELF_SUMMARY_TIMEOUT_S)
        body = extract_json(raw or "")
        if (isinstance(body, dict)
                and _is_action(str(body.get("next_step") or ""))):
            log("  · 交接摘要：旧会话自总结，程序只递话与搬运")
            return body, True
        log("  · 旧会话自总结不可用（不是可执行的交接包），退回读库压缩")
    except Exception as exc:  # noqa: swallow（自总结失败只多走一条退路：读库+内联压缩与事实层兜底仍在，交接绝不因此失败）
        log(f"  ! 旧会话自总结失败（退回读库压缩）：{type(exc).__name__}: {exc}")
    return {}, False


def _read_transcript(session_id: str, topic: str, log) -> str:
    try:
        from agent_stack.agents import context as CTX
        return CTX.transcript(session_id, topic=topic)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（读不到对话不该让交接失败）
        log(f"  ! 读对话失败：{type(exc).__name__}: {exc}")
        return ""


def _llm_summary(llm, *, role: str, task_id: str, topic: str,
                 workstream: str, goal: str, constraints: list[str],
                 write_set: list[str], reason: str, text: str, log) -> dict:
    prompt = (
        f"# 交接背景\n"
        f"角色：{role}　任务：{task_id}　topic：{topic}　工作流：{workstream}\n"
        f"原目标：{goal}\n"
        f"硬约束：{json.dumps(constraints, ensure_ascii=False)}\n"
        f"允许修改的文件：{json.dumps(write_set, ensure_ascii=False)}\n"
        f"交接原因：{reason}\n\n"
        f"# 会话记录（按时间正序）\n{text}\n\n"
        f"# 输出\n按这个 schema 输出 JSON：\n{SUMMARY_SCHEMA}"
    )
    obj: dict = {}
    for attempt in (1, 2):
        try:
            obj = llm.complete_json(
                f"{SUMMARY_SYS}\n\n{prompt}", kind="review",
                agent="handoff", max_tokens=_TB.HANDOFF_TOKENS) or {}
            # 重试的判据是"拿到了能执行的 next_step"，不是"next_step 非空"：
            # 抄来的 `DONE` 非空，但它不是动作（见 `_TERMINAL_PAT`）。
            if (isinstance(obj, dict)
                    and _is_action(str(obj.get("next_step") or ""))):
                break
        except Exception as exc:  # noqa: BLE001
            log(f"  ! 交接摘要失败（第 {attempt} 次）："
                f"{type(exc).__name__}: {exc}")
            obj = {}
    return obj


def _summary_items(obj: dict, key: str) -> list:
    v = obj.get(key)
    if isinstance(v, list):
        return [x for x in v if x not in (None, "", {})]
    if isinstance(v, str) and v.strip():
        return [v.strip()]
    return []


def _merge_constraints(constraints: list[str] | None, obj: dict) -> list[str]:
    # 摘要层的 prompt 里就带着硬约束，模型于是常常原样复述一遍。两层直接相加
    # 会让同一条约束在交接包里出现两次——2026-11-04 07:22 生产包实测：
    # ["只能改：fragments/intake.md", "只能改：fragments/intake.md"]。
    # 新 agent 读到重复会以为自己有漏读的条件，所以保留原序、只去重。
    fact_c = [str(x).strip() for x in (constraints or []) if str(x).strip()]
    seen = set(fact_c)
    sum_c = [str(x).strip() for x in _summary_items(obj, "constraints")]
    return fact_c + [x for x in sum_c if x and x not in seen]


def _reconcile_ghost_claims(done_list: list[str], pending_list: list[str],
                            evidence_list: list[str], key_files: list[dict],
                            log) -> tuple[list[str], list[str], list[str]]:
    # 事实层与摘要层必须**对得上**。实测 2026-11-04 08:08 的两份生产包：摘要
    # 的 `done` 写着"创建了 fragments/engine.md"，同一份包的 `key_files` 写着
    # `sha256=""`、`bytes=0`，`pending` 是空数组——接手的人读到的是"活已干完"，
    # 而磁盘上一个字节都没有。以事实层为准，但不删信息：虚假的完成挪进
    # evidence（可核对的历史），要做的事补进 pending（下一步的依据）。
    ghosts, ghost_files = _ghost_claims(done_list, key_files)
    if not ghosts:
        return done_list, pending_list, evidence_list
    log(f"  ! 摘要里有 {len(ghosts)} 条完成项在磁盘上不存在：{ghost_files[:3]}")
    done_list = [d for d in done_list if d not in ghosts]
    for path in ghost_files:
        if not any(path in x for x in pending_list):
            pending_list.append(f"{path} 在工作目录里不存在或为空，必须真正产出它")
    evidence_list.append(
        "代码核对：摘要把这些算作已完成，但交接包生成时对应文件不在工作目录里"
        f"（{'、'.join(ghost_files)}）：{'；'.join(g[:60] for g in ghosts[:3])}")
    return done_list, pending_list, evidence_list


def _build_handoff_package(base: dict, obj: dict, *,
                           constraints: list[str] | None, f: dict,
                           goal: str, log) -> HandoffPackage:
    merged_constraints = _merge_constraints(constraints, obj)
    done_list = [str(x) for x in _summary_items(obj, "done")]
    pending_list = [str(x) for x in _summary_items(obj, "pending")]
    evidence_list = [str(x) for x in _summary_items(obj, "evidence")]
    done_list, pending_list, evidence_list = _reconcile_ghost_claims(
        done_list, pending_list, evidence_list, f["key_files"], log)
    # `next_step` 必须是**动作**。抄来的收尾协议 `DONE` 非空，但不是动作，
    # 而 `rotate()` 的提示词结尾是"现在开始执行 next_step"——于是接手的人
    # 收到的命令变成"去执行 DONE"，即什么都别做。
    next_step = str(obj.get("next_step") or "")
    if not _is_action(next_step):
        log(f"  ! 摘要给的 next_step 不是动作（{next_step[:40]}），改用事实层兜底")
        next_step = _fact_next_step(f, goal)

    # `base` 里已经有 `goal` 与 `constraints`（事实层），摘要层要么覆盖它们
    # 要么原样留着。**不能**再当关键字显式传一次：`HandoffPackage(**base,
    # goal=…)` 是"同一个参数给了两遍"，Python 直接 TypeError。
    # 2026-11-04 07:15 实测：常驻循环撞上这条时**每 20 秒重演一次**，
    # 而每次重演都已经花掉一次真模型调用（摘要写在前面，炸在构造上）。
    # 以前只有"没有对话可总结"的降级分支被跑到，所以没人发现。
    pkg = HandoffPackage(**{
        **base,
        "goal": str(obj.get("goal") or goal or ""),
        "constraints": merged_constraints,
        "done": done_list,
        "pending": pending_list,
        "decisions": [x for x in _summary_items(obj, "decisions")
                      if isinstance(x, dict)],
        "failed_attempts": [x for x in _summary_items(obj, "failed_attempts")
                            if isinstance(x, dict)],
        "external_deps": [str(x) for x in _summary_items(obj, "external_deps")],
        "next_step": next_step,
        "forbidden": [str(x) for x in _summary_items(obj, "forbidden")],
        "evidence": evidence_list,
    })
    missing = pkg.validate()
    if missing:
        log(f"  ! 交接包缺 {missing}，退化为事实包")
        # 补上"能补的"：next_step 与 pending 由事实层兜底
        pkg = HandoffPackage(
            **{**pkg.to_dict(),
               "pending": pkg.pending or ["（摘要缺失，见 key_files 与 evidence）"],
               "next_step": pkg.next_step,
               "evidence": pkg.evidence + [f"摘要缺段：{missing}"]},
        )
    return pkg


def summarize(*, role: str, task_id: str, topic: str = "",
              workstream: str = "", session_id: str = "",
              goal: str = "", constraints: list[str] | None = None,
              write_set: list[str] | None = None,
              verify_results: dict[str, int] | None = None,
              verify_commands: list[str] | None = None,
              cwd: Path | str = ".", seq: int = 0,
              reason: str = "context", tokens_used: int = 0,
              window: int = 0, llm=None, resume=None,
              log=None) -> HandoffPackage:
    """生成交接包。模型不可用时退化为纯事实包，**不抛异常**。

    退化不是失败：新 agent 拿到"改了哪三个文件、验证命令上次返回 0"
    仍然能干活；抛异常则会让整个工作流中断，那才是真失败。
    """
    log = log or (lambda m: None)
    cwd = Path(cwd)
    f = facts(cwd, list(write_set or []), verify_results, verify_commands)
    base = dict(
        task_id=task_id, seq=seq, role=role, topic=topic,
        workstream=workstream, created_at=_now(), reason=reason,
        goal=goal, constraints=list(constraints or []),
        key_files=f["key_files"], verify_commands=f["verify_commands"],
        tokens_used=int(tokens_used), window=int(window),
    )
    # ① 用户口径（2026-11-07）：handoff 是**程序**不是 agent——程序给旧
    # agent 发消息让它**自己**总结（它有全程记忆，比事后读会话库的转述少
    # 一层失真），程序负责创建新 agent、搬运信息与产物、让新会话顶替旧
    # 会话（角色不变）。跑不成（会话死了/输出不可解析）落回第②条：
    # 读会话库 + 内联压缩。三层保证不变：事实层永远在。
    obj, via_self = _self_summary(
        resume, session_id, role=role, task_id=task_id, topic=topic,
        workstream=workstream, goal=goal, constraints=list(constraints or []),
        write_set=list(write_set or []), reason=reason, log=log)
    text = "" if via_self else _read_transcript(session_id, topic, log)
    if not via_self and not text:
        # 没有对话可总结（会话已被清理 / 刚起就超限）。
        # 这时**不要**让模型凭空写，直接给事实包 + 明确的降级说明。
        return HandoffPackage(
            **base,
            pending=["（无对话记录，无法总结进度，请从工作目录现状判断）"],
            next_step=_fact_next_step(f, goal),
            evidence=[f"降级交接：{reason}，且没有可总结的对话记录"],
        )
    if not via_self and llm is None:
        try:
            from agent_stack.gateways import model as llm  # type: ignore[no-redef]
        except Exception:  # noqa: swallow（模型网关导入失败就走无总结的降级交接，事实包仍在）
            llm = None
    if not via_self and llm is not None:
        obj = _llm_summary(
            llm, role=role, task_id=task_id, topic=topic,
            workstream=workstream, goal=goal,
            constraints=list(constraints or []), write_set=list(write_set or []),
            reason=reason, text=text, log=log)
    if not isinstance(obj, dict):
        obj = {}
    return _build_handoff_package(
        base, obj, constraints=constraints, f=f, goal=goal, log=log)


def _now() -> str:
    from datetime import datetime
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ── 落盘 ────────────────────────────────────────────────────
# root/save/load/next_seq 已下沉到 `store/handoff.py`（见文件顶部 re-export）。
# 这里只留"造包"的逻辑：facts（算指纹）、summarize（调模型总结）。


# ── 交接 agent ──────────────────────────────────────────────
def handoff_count(store, topic: str, key: str) -> int:
    """这个会话槽已经发生过几次**上下文交接**。

    判据是会话账本里 note=="handoff" 的记录——`session.run` 只在真交接
    （`HF.rotate` → fresh 起新会话且没带 fresh_note）时写这个 note；
    worktree 重建（fresh_reason）、续会话失败换新（resume 失败）也会记新
    会话，但它们的 note 不是 "handoff"，不该算进交接次数。调用方
    （`base.act`）拿它对 `flow.max_handoffs` 闸：一个槽位反复交接说明任务
    本身在膨胀，到顶就该转人工而不是无限滚。
    """
    from agent_stack.ports import session as PSESSION
    st = PSESSION.as_session_store(store)
    try:
        hist = st.history(topic, key)
    except Exception:  # noqa: BLE001  # noqa: swallow（账本读不到按 0 算：闸不住好过闸死一切）
        return 0
    return sum(1 for h in hist if isinstance(h, dict)
               and h.get("note") == "handoff")


def rotate(*, role: str, cwd: Path | str, pkg: HandoffPackage,
           store=None, log=None, difficulty: str = "normal",
           timeout: int = 0, session: tuple[str, str] | None = None,
           toolsets: str | None = None, model: str = "",
           sandbox: bool = False) -> object:
    """用交接包起一个**新会话**，代替旧会话继续。

    关键点：新会话**不 resume 旧会话**（`fresh=True`）。旧会话已经接近窗口
    上限，再往上加只会更糟。交接包就是新 agent 的全部记忆。

    `session=(topic,key)` 时，新会话 id 会被记到**同一个槽**（顶掉旧 id 的
    位置），于是调用方后续轮次 `get` 到的是新会话——不会再次读到那条超限的
    旧会话、再次触发交接（那正是"交接死循环"的成因）。返回 `SessionResult`，
    其 `session_id` 就是新会话的 id。

    `toolsets` 必须**跟着传**。换人不是换权限：只读复核会话（终审读几十个
    文件，最容易超限交接）如果在这里回落成 `role_toolsets(role)`，接手的
    新会话就拿到了 terminal 与 delegation——边界恰好在"最不需要它、最可能
    发生"的那一步漏掉。
    `None` = 角色默认。空串**直接抛**：hermes 表达不了"零工具"，静默把空串
    当"没给"比报错危险得多（见 `agents/session.py:run` 的实测说明）。

    `model` 同理必须**跟着传**：终审的裁判是 `choose_auditor` 按"排除生产者
    家族"挑出来的，交接时回落成默认链就等于换一个我们没验证过的人来判同一件事，
    而裁决上仍写着跨家族。换人不换裁判。
    """
    from agent_stack.agents import session as S
    from agent_stack.ports import session as PSESSION

    log = log or (lambda m: None)
    store = PSESSION.as_session_store(store)
    prompt = (
        "你接手的是一段**已经开始的工作**。下面是上一任留下的交接包，"
        "它记录了目标、已完成、未完成、失败的尝试与禁止事项。\n\n"
        "接手规则：\n"
        "1. 先读交接包里的关键文件，确认现状与交接包一致；不一致以实际文件为准。\n"
        "2. **不要重试 `failed_attempts` 里记过的做法**，它们已经证明不行。\n"
        "3. 严格遵守 `forbidden` 与硬约束，不要顺手改写集之外的东西。\n"
        "4. 从 `next_step` 开始，不要重新规划整个任务。\n\n"
        f"{pkg.render()}\n\n"
        "现在开始执行 `next_step`。最后一行写 DONE 或 BLOCKED: <原因>。"
    )
    log(f"  ↻ 交接给新会话（{pkg.reason}，第 {pkg.seq} 次）")
    return S.run(role, prompt, cwd, timeout=timeout, difficulty=difficulty,
                 session=session, store=store, log_fn=log, fresh=True,
                 toolsets=toolsets, model=model, sandbox=sandbox)


__all__ = ["SUMMARY_SYS", "SUMMARY_SCHEMA", "facts", "summarize", "save",
           "load", "next_seq", "rotate", "handoff_count", "root",
           "REQUIRED_FIELDS"]
