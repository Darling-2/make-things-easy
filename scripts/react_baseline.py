#!/usr/bin/env python3
"""react_baseline —— 单 agent ReAct 外部基线（paper-2027 的 S0R 臂）。

定位（论文如实表述）
------------------
S0（本项目单工作流）仍是"我们生态"内的单 agent 对照；本脚本是**文献标准的
minimal single-agent 外部基线**：朴素 ReAct 循环（Yao et al., 2023,
"ReAct: Synergizing Reasoning and Acting in Language Models", arXiv:2210.03629）
——单会话单 LLM，Thought/Action/Observation 迭代，有界轮数（默认 15）。

外部框架（AutoGen/LangGraph/CrewAI 等）**不做定量对照**：框架版本、内部
提示词与编排细节不可控，等成本对齐没有意义——论文里对它们只做定性对比与
引用（协议 Part II S3 的对照 A 同口径）。ReAct 是可以等控制的，因为它没有
隐藏编排：同模型池、同验收、同预算帽、同 fresh HOME 隔离，四个控制变量
全部抓得到。

三个"同"（PREREGISTRATION.md R2 控制变量纪律）
----------------------------------------------
· 同模型池：经 `agent_stack.llm` 现役入口发调用，署名 agent="react_baseline"
  （tests/unit/test_llm_shim.py 的署名闸：每个门面调用点必须带 agent=），
  候选排序/冷却与其它臂同一套；
· 同验收：task 的 acceptance.verify_commands **原样**逐条执行
  （词表拦截 + bwrap 沙箱，src/agent_stack/runtime/sandbox.py 同款纪律，
  与 flow/workspace.py 的验证路径一致），全部 rc=0 才算过；
· 同预算帽：--budget-tokens 超帽即终止该 run，censored=true 如实入账
  （R6：censored 不删除）；轮数尽/供给错误也不重跑（R6 失败不重跑）。

计量口径（与 eval_paper 收割行的对齐与差异——诚实声明）
------------------------------------------------------
eval_paper 的主账是 sessions 总表（in/out/cache_read 分列）；但 S0R 不是
hermes 会话——直发门面的调用只落在**调用账本 calls.jsonl**（逐次
in_tok/out_tok，gateway.py 每次调用后 usage.record），sessions 表对 S0R
恒空。因此本臂的 in/out/calls 从 calls.jsonl 窗口收割（agent=
"react_baseline" 行），**cache_read 列恒 0**——调用账本不拆 cache，不是
"没有缓存"而是"这个口径看不见缓存"；论文报告 S0R 成本时须带此口径脚注。

工具面（受限）
--------------
ReAct agent 每轮可执行**一条单行 shell 命令**：工作目录 = run 的 scratch
工作区；先过 sandbox.refuse_reason 词表拦截（拒绝时不执行、理由进轨迹），
再经 sandbox.wrap（bwrap 可用则隔离）由 ports.exec 执行——安全纪律与
flow/workspace.py 的验证路径同款，不另立门。写文件/自验都走这一条命令面。

输出：runs.jsonl 兼容行（arm="S0R"），字段与 scripts/eval_paper.py 的
harvest() 同形（run_id/task/arm/k/run_ts/config_sha/config_sha_post/
executor/topic/phase/outcome/first_pass/in_tok/out_tok/cache_read/calls/
call_fail_rate/duration_s/censored/infra_events/budget_tokens/defects），
另有 S0R 侧字段 rounds_used/max_rounds/stop_reason/verify/trajectory_file
（collect 只读时与其它臂同构；defects 机械源恒空——S0R 没有 flow 层的
merge.verify/final_review 账，缺陷逃逸判定由 MAST 标注层供给）。

CLI
---
    python3 scripts/react_baseline.py run --task tasks.json [--k 1]
        [--budget-tokens N] [--max-rounds 15] [--out runs.jsonl]
        [--executor live|fake]

--executor 默认 **fake**（与 eval_paper 同纪律：烧真额度必须显式 --executor
live，pilot 才用）。fake 只影响环境 staging（离线假密钥 + AGENT_STACK_TEST），
模型应答由调用方/测试注入（接管 gateways.model.complete）——本脚本自身
不伪造任何模型输出。

轨迹：每轮 Thought/Action/Observation 写进 run HOME 的
react-trajectory.jsonl（行 = {run_id, round, thought, action, observation}），
是 scripts/mast_annotate.py 组装标注材料的原料之一。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

_SELF = Path(__file__).resolve()
# 与 eval_scripted.py/lint.py 同款 sys.path 手术（先移除再置顶）：site-packages
# 的 .pth 会把主仓 src 追加在 sys.path 末尾，worktree 的 editable 安装指向
# 的路径按字母序更靠前——"已在就跳过"会让本仓 src 被劫持（2026-11-16 实锤）。
_SRC = _SELF.parents[1] / "src"
if str(_SRC) in sys.path:
    sys.path.remove(str(_SRC))
sys.path.insert(0, str(_SRC))

REPO = _SELF.parents[1]
ARM = "S0R"                      # S0-ext：文献标准单 agent 对照（区别于本项目 S0）
AGENT = "react_baseline"         # 门面署名（llm_shim 署名闸）
RANK_FILE = "model-rank.json"    # R8.3 供给表快照对象（与 eval_paper 同一文件）
DEFAULT_MAX_ROUNDS = 15          # ReAct 原文常见 6-8 步；交付型任务放宽到 15
OBS_TAIL = 400                   # Observation 截尾（ExecResult.tail 同口径）
CMD_TIMEOUT_S = 120.0            # 单条 Action/verify 命令超时


def default_out() -> str:
    """默认 runs.jsonl：<life>/eval/paper/runs.jsonl（调用时求值，认 AGENT_STACK_HOME）。"""
    from agent_stack.runtime.paths import life_dir
    return str(life_dir() / "eval" / "paper" / "runs.jsonl")

ENV_KEYS = ("HOME", "AGENT_STACK_HOME", "AGENT_STACK_ROOT",
            "AGENT_STACK_TOPICS", "AGENT_STACK_LIFE_DIR",
            "AGENT_STACK_QUEUE", "AGENT_STACK_HANDOFF_DIR",
            "AGENT_STACK_PROFILE", "AGENT_STACK_TEST", "AGENT_STACK_LESSONS",
            "AGENT_STACK_STRATEGY", "AGENT_STACK_SUPPLY_JITTER",
            "AGENT_STACK_VERIFY_FALSIFY", "AGENT_STACK_WORKTREES",
            "AGENT_STACK_COMPLEXITY_GATE")

SYSTEM_PROMPT = (
    "你是一个单 agent ReAct 执行者（Thought/Action/Observation 循环）。"
    "每轮输出严格遵守以下两种格式之一：\n"
    "Thought: <一句话推理>\n"
    "Action: <要在工作目录执行的一条单行 shell 命令>\n"
    "或\n"
    "Thought: <一句话推理>\n"
    "Final: <交付说明（确认任务完成后才输出）>\n"
    "约束：命令在工作目录内执行（可读写该目录）；一次一条单行命令"
    "（需要多步用 && 连接）；除 Thought/Action/Final 行外不要输出任何内容。")


# ── 小助手 ────────────────────────────────────────────────────

from paper_common import sha256_file as _sha256_file  # 共享助手（paper_common，lint dup 闸）

def load_tasks(path: str) -> list[dict]:
    """tasks.json → task 列表（R3 适配器交付物：id/goal/acceptance）。"""
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    tasks = doc.get("tasks") if isinstance(doc, dict) else doc
    if not isinstance(tasks, list) or not tasks:
        raise ValueError(f"{path} 里没有 tasks[]")
    for t in tasks:
        if not str(t.get("id") or ""):
            raise ValueError("task 缺 id")
        if not str(t.get("goal") or "").strip():
            raise ValueError(f"task {t['id']} 缺 goal")
    return tasks


def append_row(out: str, row: dict) -> None:
    """runs.jsonl 只追加（R6：运行数据只追加，分析侧只读）。"""
    p = Path(out).expanduser()
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")


# ── 环境隔离（eval_paper.run_env 同族，S0R 简化版）───────────

def stage_config(repo_root: Path, cfg_dir: Path, *, offline: bool) -> None:
    """仓库 config/*.json → run 专属 staged 副本（供给池共享 = 控制变量）。

    offline：providers.json 的 key_env/key_file 全部写成离线假值
    （eval_paper.stage_config 同思路——密钥永不被用，门面调用在注入面
    被接管）；live：stack.env 原样复制（真供给，pilot 才用）。
    """
    src = Path(repo_root) / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    for p in sorted(src.glob("*.json")):
        shutil.copyfile(p, cfg_dir / p.name)
    if not offline:
        env_src = src / "stack.env"
        if env_src.is_file():
            shutil.copyfile(env_src, cfg_dir / "stack.env")
        priv_src = src / "private" / "secrets.env"
        if priv_src.is_file():
            (cfg_dir / "private").mkdir(exist_ok=True)
            shutil.copyfile(priv_src, cfg_dir / "private" / "secrets.env")
        return
    reg_path = cfg_dir / "providers.json"
    try:
        reg = json.loads(reg_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001（providers 缺 = 离线场景照跑，出声不装死）
        print(f"  (react) providers.json 读不动，按无注册表离线跑："
              f"{type(exc).__name__}", file=sys.stderr)
        return
    keys = []
    for spec in (reg.get("providers") or {}).values():
        ke = str(spec.get("key_env") or "")
        if ke:
            keys.append(f"{ke}=offline-react-key")
        kf = spec.get("key_file")
        if isinstance(kf, dict) and kf.get("path"):
            path = cfg_dir / "offline-auth.json"
            path.write_text(json.dumps({"access_token": "offline-react-key"}),
                            encoding="utf-8")
            kf["path"] = str(path)
    reg_path.write_text(json.dumps(reg, ensure_ascii=False), encoding="utf-8")
    (cfg_dir / "stack.env").write_text("\n".join(keys) + "\n", encoding="utf-8")


@contextmanager
def run_env(tmp: Path, *, executor: str, repo_root: Path):
    """fresh HOME + 供给 staging + 模块锚重绑，退出还原。

    与 scripts/eval_paper.py 的 run_env 同目的：进程级 env 与 config/
    limits/usage 的模块全局在 run 内全部指向临时 HOME（fresh HOME 隔离），
    退出还原。差异：① 不 staging 臂 overlay（S0R 无变体开关，预算帽由
    本脚本自己执法）；② 不建 topics/handoffs 目录树（S0R 不进 flow 层）；
    ③ offline 时密钥写离线假值；④ wiring.install 的 profile 随 executor。
    """
    offline = executor == "fake"
    saved = {k: os.environ.get(k) for k in ENV_KEYS}
    tmp.mkdir(parents=True, exist_ok=True)
    os.environ["HOME"] = str(tmp)
    os.environ["AGENT_STACK_HOME"] = str(tmp)
    os.environ["AGENT_STACK_ROOT"] = str(repo_root)
    os.environ["AGENT_STACK_TOPICS"] = str(tmp / "topics")
    os.environ["AGENT_STACK_LIFE_DIR"] = str(tmp / "life")
    os.environ["AGENT_STACK_QUEUE"] = str(
        tmp / ".hermes" / "autonomous" / "message_queue")
    os.environ["AGENT_STACK_HANDOFF_DIR"] = str(tmp / "life" / "handoffs")
    os.environ["AGENT_STACK_WORKTREES"] = str(tmp / "builder" / "worktrees")
    os.environ["AGENT_STACK_PROFILE"] = "test" if offline else "prod"
    for k, v in (("AGENT_STACK_TEST", "1" if offline else None),
                 ("AGENT_STACK_LESSONS", "0"),
                 ("AGENT_STACK_STRATEGY", "0"),
                 ("AGENT_STACK_SUPPLY_JITTER", "0"),
                 ("AGENT_STACK_VERIFY_FALSIFY", "0"),
                 ("AGENT_STACK_COMPLEXITY_GATE", None)):
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    from agent_stack import config as CFG
    from agent_stack import limits as LIM
    from agent_stack import wiring
    saved_cfg = {k: getattr(CFG, k) for k in
                 ("HOME", "STACK", "TOPICS", "LIFE", "HERMES", "CONFIG")}
    saved_limits = LIM.LIMITS_FILE
    saved_store = None
    try:
        from agent_stack.gateways.model import usage as USG
        saved_store = USG.STORE
    except Exception as exc:  # noqa: BLE001（usage 不可用 = 计量侧降级并出声）
        print(f"  (react) usage import 失败：{type(exc).__name__}",
              file=sys.stderr)
    stage_config(repo_root, tmp / "config", offline=offline)
    CFG.CONFIG = tmp / "config"
    CFG.HOME = tmp
    CFG.STACK = tmp / "agent-stack"
    CFG.TOPICS = tmp / "topics"
    CFG.LIFE = tmp / "life"
    CFG.HERMES = tmp / ".hermes"
    LIM.LIMITS_FILE = CFG.CONFIG / "limits.json"
    LIM._MERGED.clear()
    if saved_store is not None:
        from agent_stack.ports import state as PSTATE
        USG.STORE = PSTATE.JsonState(tmp / ".hermes" / "state" / "llm")
    wiring.install("test" if offline else "prod", home=tmp)
    try:
        yield tmp
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        for k, v in saved_cfg.items():
            setattr(CFG, k, v)
        LIM.LIMITS_FILE = saved_limits
        LIM._MERGED.clear()
        if saved_store is not None:
            try:
                from agent_stack.gateways.model import usage as USG2
                USG2.STORE = saved_store
            except Exception as exc:  # noqa: BLE001（还原失败要出声，不静默吞）
                print(f"  (react) usage STORE 还原失败：{type(exc).__name__}",
                      file=sys.stderr)
        wiring.install("prod")


# ── 计量（调用账本窗口；预算帽与收割同一读数）────────────────

def usage_since(home: Path, t0: float) -> dict:
    """[t0,∞) 窗口、agent=react_baseline 的调用账聚合。

    读 calls.1.jsonl（轮转代）+ calls.jsonl（当前代）——usage._all_rows
    同口径。cache_read 恒 0：调用账本不拆 cache（见模块 docstring 的
    口径脚注）。预算帽执法与收割行用的是**同一个读数**，不存在两本账。
    """
    from agent_stack.ports import state as PSTATE
    store = PSTATE.JsonState(Path(home) / ".hermes" / "state" / "llm")
    agg = {"in_tok": 0, "out_tok": 0, "calls": 0, "fails": 0}
    for name in ("calls.1.jsonl", "calls.jsonl"):
        try:
            rows = store.read_lines(name)
        except Exception as exc:  # noqa: BLE001（账缺 = 该代按 0 计并出声）
            print(f"  (react) {name} 读不到：{type(exc).__name__}",
                  file=sys.stderr)
            rows = []
        for r in rows:
            if str(r.get("agent") or "") != AGENT:
                continue
            if float(r.get("ts") or 0) < t0:
                continue
            agg["calls"] += 1
            agg["in_tok"] += int(r.get("in_tok") or 0)
            agg["out_tok"] += int(r.get("out_tok") or 0)
            if not r.get("ok"):
                agg["fails"] += 1
    return agg


# ── ReAct 循环本体 ────────────────────────────────────────────

def _llm(prompt: str) -> str:
    """现役门面入口（署名 agent="react_baseline"——llm_shim 署名闸）。

    单会话语义靠显式历史：ReAct 的全部上下文在 prompt 里携带
    （build_prompt），不依赖会话库——这是"朴素 ReAct"与本项目会话机制
    的关键差异，也是它作为外部基线的忠实性所在。
    """
    import agent_stack.llm as LLM
    from agent_stack.core import token_budget as _TB
    return LLM.complete(prompt, kind="chat", agent=AGENT, max_tokens=_TB.TEXT_TOKENS)


def _err_prefix() -> str:
    import agent_stack.llm as LLM
    from agent_stack.core import token_budget as _TB
    return str(LLM.ERR)


def build_prompt(task: dict, wd: Path, history: list[dict],
                 round_no: int, max_rounds: int) -> str:
    """组装单轮 prompt：任务书 + 验收命令（原样列出）+ 全部历史轮。"""
    verifies = [str(v) for v in
                ((task.get("acceptance") or {}).get("verify_commands") or [])]
    parts = [SYSTEM_PROMPT, "",
             f"## 任务（id={task.get('id', '')}）",
             str(task.get("goal") or ""), ""]
    if verifies:
        parts.append("## 验收（最终将原样执行；全部 rc=0 才算交付）")
        parts += [f"- {v}" for v in verifies]
        parts.append("")
    parts.append(f"## 工作目录\n{wd}\n")
    if history:
        parts.append("## 已有轮次")
        for e in history:
            parts.append(f"[第 {e.get('round')} 轮]")
            if e.get("thought"):
                parts.append(f"Thought: {e['thought']}")
            if e.get("action"):
                parts.append(f"Action: {e['action']}")
            parts.append(f"Observation: {e.get('observation') or ''}")
        parts.append("")
    parts.append(f"请继续（第 {round_no}/{max_rounds} 轮）。")
    return "\n".join(parts)


def parse_reply(text: str) -> tuple[str, str, str]:
    """解析模型输出（协议见 SYSTEM_PROMPT）。

    返回 (kind, payload, thought)：kind ∈ action|final|none。Action: 与
    Final: 都出现时取**靠后**的那个（模型的最后一句话算数）；多行命令
    不支持——Action 只取该行剩余文本，需要多步用 && 连成一行。
    """
    action_line = final_line = thought_line = ""
    for ln in (text or "").splitlines():
        s = ln.strip()
        if s.startswith("Action:"):
            action_line = s
        elif s.startswith("Final:"):
            final_line = s
        elif s.startswith("Thought:"):
            thought_line = s
    thought = thought_line[len("Thought:"):].strip()
    if final_line:
        return "final", final_line[len("Final:"):].strip(), thought
    if action_line:
        return "action", action_line[len("Action:"):].strip(), thought
    return "none", "（模型输出没有 Action:/Final: 行——严格按格式重答）", thought


def run_command(cmd: str, wd: Path) -> tuple[str, dict]:
    """跑一条 Action/验收命令。词表拦截 + 沙箱包裹（sandbox 同款纪律）。

    拒绝时不执行（observation 带拒绝理由——拒≠过，诚实记账）；执行走
    ports.exec（超时杀进程组的纪律在那边统一管），observation 截尾
    OBS_TAIL 字符。返回 (observation, meta)；meta 带 rc 或 refused。
    """
    from agent_stack.runtime import sandbox as SANDBOX
    from agent_stack.ports import exec as PEXEC
    why = SANDBOX.refuse_reason(cmd)
    if why:
        return f"✗ 命令被沙箱拒绝，未执行：{why}", {"refused": why}
    argv, note = SANDBOX.wrap(cmd, wd)
    r = PEXEC.run(argv, cwd=str(wd), timeout=CMD_TIMEOUT_S)
    obs = f"rc={r.returncode}（{note}）\n{r.tail(OBS_TAIL)}"
    return obs, {"rc": int(r.returncode), "sandbox": note}


def run_verify(task: dict, wd: Path) -> tuple[bool, list[dict]]:
    """同验收：task 的 acceptance.verify_commands 原样逐条执行。

    「原样」= 验收命令文本不改写（解释器名归一由 sandbox.wrap 的 shim 层
    完成，与 flow/workspace.py 的验证路径同一纪律）；全部 rc=0 才算过；
    被拒命令 rc 记 -1 并带 refused。验收集为空 = 无机械判据，按通过记
    （verify=[] 如实留痕，MAST 标注侧可见"没有验证"这一事实）。
    """
    details: list[dict] = []
    ok_all = True
    cmds = ((task.get("acceptance") or {}).get("verify_commands") or [])
    for c in cmds:
        _obs, meta = run_command(str(c), wd)
        rc = int(meta.get("rc", -1))
        details.append({"cmd": str(c), "rc": rc,
                        "refused": str(meta.get("refused") or "")})
        if rc != 0:
            ok_all = False
    return ok_all, details


def write_trajectory(home: Path, run_id: str, history: list[dict]) -> Path:
    """逐轮轨迹 → run HOME 的 react-trajectory.jsonl（MAST 材料原料）。"""
    p = Path(home) / "react-trajectory.jsonl"
    with open(p, "w", encoding="utf-8") as f:
        for e in history:
            f.write(json.dumps({"run_id": run_id, **e},
                               ensure_ascii=False) + "\n")
    return p


def _react_step(task: dict, wd: Path, history: list[dict], round_no: int,
                max_rounds: int, cap: int | None, t0: float, home: Path,
                log) -> str | None:
    """跑一个 ReAct 轮次并追加 trajectory 条目。

    返回终止原因（``llm_error`` / ``final`` / ``budget``）；None 表示继续。
    """
    prompt = build_prompt(task, wd, history, round_no, max_rounds)
    text = _llm(prompt)
    entry = {"round": round_no, "thought": "", "action": "",
             "observation": "", "refused": "", "error": ""}
    if text.startswith(_err_prefix()):
        entry["observation"] = text[:OBS_TAIL]
        entry["error"] = "llm"
        history.append(entry)
        log(f"  ! LLM 供给错误（第 {round_no} 轮）：{text[:120]}")
        return "llm_error"
    kind, payload, thought = parse_reply(text)
    entry["thought"] = thought
    if kind == "final":
        entry["observation"] = "（agent 宣布完成，进入验收）"
        history.append(entry)
        return "final"
    if kind == "none":
        entry["observation"] = payload
        history.append(entry)
    else:
        entry["action"] = payload
        entry["observation"], meta = run_command(payload, wd)
        entry["refused"] = str(meta.get("refused") or "")
        history.append(entry)
    if cap is not None:
        u = usage_since(home, t0)
        if u["in_tok"] + u["out_tok"] >= cap:
            log(f"  ⛔ 预算帽触发（in+out={u['in_tok'] + u['out_tok']}"
                f" ≥ {cap}）")
            return "budget"
    return None


def _react_verify(task: dict, wd: Path, stop: str, log
                  ) -> tuple[bool, list[dict]]:
    """终态为 final/轮数尽时跑验收；预算帽不验收，其余失败态也不跑。"""
    if stop in ("final", "rounds_exhausted"):
        return run_verify(task, wd)
    if stop == "budget":
        log("  （预算帽已到：不再执行验收）")
    return False, []


def _react_outcome(stop: str, verify_ok: bool) -> str:
    """停止原因 + 验收结果 → 收割行 outcome 枚举（顺序与原内联判定一致）。"""
    if stop == "budget":
        return "budget_censored"
    if stop == "llm_error":
        return "llm_error"
    if verify_ok:
        return "verify_passed"
    if stop == "rounds_exhausted":
        return "rounds_exhausted"
    return "verify_failed"


def run_react(task: dict, *, k: int = 1, budget_tokens: int | None = None,
              max_rounds: int = DEFAULT_MAX_ROUNDS, executor: str = "fake",
              repo_root: Path | None = None,
              log=None) -> dict:
    """跑一个 S0R run 并返回收割行（runs.jsonl 兼容，eval_paper 同形）。

    终止三态：verify 过（phase=closed）/轮数尽（rounds_exhausted）/
    预算帽（budget_censored，R6 如实入账不删除）。供给错误（门面 ERR
    前缀）→ llm_error，不重试（R6 失败不重跑）。轮数尽仍跑验收——
    产物可能已在，验收结果如实入账。
    """
    task = dict(task)
    task_id = str(task.get("id") or f"task-{int(time.time())}")
    repo = Path(repo_root or REPO)
    log = log or (lambda m: print(m, file=sys.stderr))
    tmp = Path(tempfile.mkdtemp(prefix=f"react-{task_id}-k{k}-"))
    t0 = time.time()
    with run_env(tmp, executor=executor, repo_root=repo) as home:
        cfg_dir = home / "config"
        sha = _sha256_file(cfg_dir / RANK_FILE)
        wd = tmp / "workspace"
        wd.mkdir(parents=True, exist_ok=True)
        cap = int(budget_tokens) if budget_tokens and int(budget_tokens) > 0 \
            else None
        history: list[dict] = []
        stop = ""
        censored = False
        for round_no in range(1, max(1, int(max_rounds)) + 1):
            stop = _react_step(
                task, wd, history, round_no, int(max_rounds), cap, t0, home,
                log)
            if stop is not None:
                if stop == "budget":
                    censored = True
                break
        else:
            stop = "rounds_exhausted"
        traj = write_trajectory(home, f"{task_id}-{ARM}-{int(k):02d}", history)
        verify_ok, verify_detail = _react_verify(task, wd, stop, log)
        outcome = _react_outcome(stop, verify_ok)
        u = usage_since(home, t0)
        row = {
            # run_id 时间戳带微秒：eval_paper 每 run 一个子进程天然错开，
            # S0R 进程内连跑没有这个间隔——同秒内两个 run 不许撞 id。
            "run_id": f"{task_id}-{ARM}-{int(k):02d}-"
                      f"{datetime.now().strftime('%Y%m%dT%H%M%S%f')}",
            "task": task_id,
            "arm": ARM,
            "k": int(k),
            "run_ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "config_sha": sha,
            "config_sha_post": _sha256_file(cfg_dir / RANK_FILE),
            "executor": executor,
            "topic": f"react-{task_id}-k{int(k)}".lower(),
            "phase": "closed" if verify_ok else "failed",
            "outcome": outcome,
            "first_pass": bool(verify_ok),
            "in_tok": u["in_tok"],
            "out_tok": u["out_tok"],
            "cache_read": 0,
            "calls": u["calls"],
            "call_fail_rate": (round(u["fails"] / u["calls"], 4)
                               if u["calls"] else None),
            "duration_s": round(time.time() - t0, 1),
            "censored": bool(censored),
            "infra_events": u["fails"],
            "budget_tokens": cap,
            "defects": [],
            "rounds_used": len(history),
            "max_rounds": int(max_rounds),
            "stop_reason": stop,
            "verify": verify_detail,
            "trajectory_file": str(traj),
        }
    return row


# ── CLI ───────────────────────────────────────────────────────

def cmd_run(a) -> int:
    tasks = load_tasks(a.task)
    out = str(Path(a.out).expanduser())
    print(f"react-baseline run：executor={a.executor} k={a.k} "
          f"max_rounds={a.max_rounds} budget={a.budget_tokens} out={out}",
          file=sys.stderr)
    for task in tasks:
        for i in range(1, max(1, int(a.k)) + 1):
            row = run_react(task, k=i, budget_tokens=a.budget_tokens,
                            max_rounds=a.max_rounds, executor=a.executor,
                            repo_root=REPO)
            append_row(out, row)
            print(f"  ✓ {row['run_id']} outcome={row['outcome']} "
                  f"first_pass={row['first_pass']} "
                  f"rounds={row['rounds_used']} "
                  f"tok={row['in_tok']}+{row['out_tok']} "
                  f"censored={row['censored']}", file=sys.stderr)
    return 0


def _parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="react_baseline",
        description="paper-2027 S0R 臂：单 agent ReAct 外部基线"
                    "（同模型池/同验收/同预算帽/fresh HOME）")
    sub = p.add_subparsers(dest="cmd")
    pr = sub.add_parser("run", help="逐 run 执行并收割（追加 runs.jsonl）")
    pr.add_argument("--task", required=True, help="tasks.json 路径")
    pr.add_argument("--k", type=int, default=1, help="每题重复次数")
    pr.add_argument("--budget-tokens", type=int, default=None,
                    help="每 run token 帽（R6；缺省不限）")
    pr.add_argument("--max-rounds", type=int, default=DEFAULT_MAX_ROUNDS,
                    help=f"ReAct 轮数上限（默认 {DEFAULT_MAX_ROUNDS}）")
    pr.add_argument("--out", default=default_out(),
                    help="runs.jsonl（只追加）")
    pr.add_argument("--executor", default="fake", choices=["fake", "live"],
                    help="fake=离线 staging（默认，测试/CI）；live=真供给"
                         "（**pilot 才启用**，会烧真额度）")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    a = _parse_args(list(sys.argv[1:]) if argv is None else list(argv))
    if a.cmd == "run":
        return cmd_run(a)
    _parse_args(["--help"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
