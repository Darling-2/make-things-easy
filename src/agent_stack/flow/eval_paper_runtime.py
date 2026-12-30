"""paper-2027 P1 评测器：臂 overlay、配置 staging、fake 执行器与计量收割（自 scripts/eval_paper.py 拆出）。

行为与原脚本一致；公开/私有名字仍由 scripts/eval_paper.py 显式 re-export，
外部调用与测试不感知拆分。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import random
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from agent_stack.flow.eval_paper_metrics import (
    ARMS,
    R0NotImplemented,
    RANK_FILE,
    RetiredArmError,
    SUBMITTER,
    TERMINAL_PHASES,
)


def _sha256_file(path: Path) -> str:
    from paper_common import sha256_file
    return sha256_file(path)

def arm_intake_cutover(arm: str) -> bool:
    """Q1/R1=true（R1 新执行在 _submit 处退役报错）；S0/C0 经典执行已
    退役；R0 仍需 B3 契约旁路。"""
    if arm in ("R1", "Q1", "S1"):
        return True
    if arm in ("S0", "C0"):
        raise RetiredArmError(_RETIRED_MSG.format(arm=arm))
    if arm == "R0":
        raise R0NotImplemented(_R0_MSG)
    raise ValueError(f"未知臂 {arm!r}（可选：{'/'.join(ARMS)}）")


_RETIRED_MSG = (
    "{arm} 依赖的单工作流/epic 经典管道已于 2026-11-19 退役；"
    "不得把 R1 容器运行改标成经典基线。该臂仅保留历史 runs.jsonl 的"
    "collect/report 支持，新执行请使用现役 Quad 臂 Q1。")


_R0_MSG = (
    "R0（递归−契约消融）在 HEAD 78802db 不可行：unit.contracts 在 flow 层无"
    "消费者，unit_runner 容器路径硬编码契约事务且 execution_dispatching "
    "ready() 硬性要求契约 committed——config-only 关不掉，协议 R2 的"
    "「警告模式」近似也要改 unit_runner 代码。待 B3 落地契约旁路后再启用该臂。")


def apply_arm_overlay(limits_doc: dict, arm: str,
                      budget_tokens: int | None) -> dict:
    """在 limits.json 副本上落该臂 overlay（返回新 dict，不改入参）。

    预算帽（R6）：budget_tokens 给定且 >0 → unit.topic_max_tokens 覆盖；
    帽写进 config 是为了账面一致（容器链的首戳预算账从这里读），真正的
    执法在评测器 watchdog（系统侧消费者属 B3）。
    """
    if arm == "R0":
        raise R0NotImplemented(_R0_MSG)
    doc = json.loads(json.dumps(limits_doc, ensure_ascii=False))
    unit = doc.get("unit") if isinstance(doc.get("unit"), dict) else {}
    unit["intake_cutover"] = arm_intake_cutover(arm)
    if budget_tokens is not None and int(budget_tokens) > 0:
        unit["topic_max_tokens"] = int(budget_tokens)
    doc["unit"] = unit
    return doc

def stage_config(repo_root: Path, cfg_dir: Path, arm: str,
                 budget_tokens: int | None, *, offline: bool) -> tuple[str, str]:
    """把仓库 config/ 整目录复制进 run 的 staged config 并落臂 overlay。

    模型池/供给配置（models.json / model-rank.json / model-supply.json /
    providers.json / stack.env / life.json …）**原样共享** = 控制变量；
    只允许 limits.json 承载臂差异。返回 (config_sha, config_sha_post) 的
    前半——供给表（model-rank.json）sha 在 overlay 后计算。

    offline=True（fake 执行器）：providers 的 key_file 重定向到临时副本、
    stack.env 写离线假密钥（密钥永不被用，complete_json 已被剧本接管）、
    model-rank.json 顶部插固定裁判/生产者条目——与 eval_scripted.offline_config
    同思路（那边还有 golden 双轨专用条目，这里是评测专用，两份各自显式）。
    """
    src = repo_root / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    for p in sorted(src.glob("*.json")):
        shutil.copyfile(p, cfg_dir / p.name)
    env_src = src / "stack.env"
    if offline:
        reg = json.loads((cfg_dir / "providers.json").read_text(encoding="utf-8"))
        keys = []
        for name, spec in (reg.get("providers") or {}).items():
            ke = str(spec.get("key_env") or "")
            if ke:
                keys.append(f"{ke}=offline-eval-key")
            kf = spec.get("key_file")
            if isinstance(kf, dict) and kf.get("path"):
                path = cfg_dir / f"{name}-auth.json"
                fld = str(kf.get("field") or "access_token")
                path.write_text(json.dumps({fld: "offline-eval-key"}),
                                encoding="utf-8")
                kf["path"] = str(path)
        (cfg_dir / "providers.json").write_text(
            json.dumps(reg, ensure_ascii=False), encoding="utf-8")
        (cfg_dir / "stack.env").write_text("\n".join(keys) + "\n",
                                           encoding="utf-8")
        rank = cfg_dir / RANK_FILE
        d = json.loads(rank.read_text(encoding="utf-8"))
        entries = list(d.get("entries") or [])
        entries.insert(0, {
            "model": "paper-eval-auditor", "provider": "gateway",
            "group": "paperevalauditor", "score": 99.0,
            "score_src": "paper-eval", "family": "paper-eval-aud",
            "tier": "strong", "free": True, "alive": True, "state": "ok",
            "source": "paper-eval",
            "note": "eval_paper fake 固定裁判（score 99，仅存在于 staged 副本）"})
        entries.insert(1, {
            "model": "paper-eval-producer", "provider": "gateway",
            "group": "paperevalproducer", "score": 20.0,
            "score_src": "paper-eval", "family": "paper-eval-prod",
            "tier": "light", "free": True, "alive": True, "state": "ok",
            "source": "paper-eval",
            "note": "eval_paper fake 固定生产者（score 20，仅供家族解析）"})
        d["entries"] = entries
        rank.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    elif env_src.is_file():
        # live：密钥原样进 staged 副本（网关/上游要用真供给）。
        shutil.copyfile(env_src, cfg_dir / "stack.env")
    priv_src = src / "private" / "secrets.env"
    if not offline and priv_src.is_file():
        (cfg_dir / "private").mkdir(exist_ok=True)
        shutil.copyfile(priv_src, cfg_dir / "private" / "secrets.env")
    limits_doc = json.loads((cfg_dir / "limits.json").read_text(encoding="utf-8"))
    overlay = apply_arm_overlay(limits_doc, arm, budget_tokens)
    # 论文 R1 是历史“递归+契约”对照，固定旧契约引擎；Q1 是现役 Quad 臂。
    overlay.setdefault("unit", {})["engine"] = (
        "quad" if arm in ("Q1", "S1") else "legacy")
    (cfg_dir / "limits.json").write_text(
        json.dumps(overlay, ensure_ascii=False, indent=1), encoding="utf-8")
    sha = _sha256_file(cfg_dir / RANK_FILE)
    return sha, sha


# ── 计量收割（R4 成本口径 + cwd 前缀归因）─────────────────────

def state_dbs_under(home: Path) -> list[Path]:
    """与 config.state_dbs() 同布局（config.py:69），但锚定给定 HOME。

    为什么不用 config.state_dbs()：那个读 config.HERMES 模块全局（import 时
    定死），评测器的每 run fresh HOME 需要显式传——主库 + profiles/* 的库
    全要扫（漏 profile 库 = token 恒 0，config.py 的实测教训）。
    """
    hermes = home / ".hermes"
    out = [hermes / "state.db"]
    prof = hermes / "profiles"
    if prof.is_dir():
        out += sorted(p / "state.db" for p in prof.iterdir()
                      if (p / "state.db").exists())
    return [p for p in out if p.exists()]


def usage_since_mark(home: Path, mark_rowid: int,
                     cwd_prefixes: list[str]) -> dict:
    """水位之后新增会话的用量；cwd_prefixes 非空时按前缀归因。

    与 usage.tokens_since_mark（usage.py:52）同一 SQL 口径，多了
    cache_read 拆列（R4 的成本口径）。注意：cwd 前缀归因只覆盖**在题
    工作区/worktree 里跑的会话**——指挥进程内直发的 planner/checker 模型
    调用在真系统里 cwd 不带题前缀，会被前缀滤掉；预算帽因此用
    usage_since_mark_global（全量口径）执法，收割行用前缀口径（协议
    点名的 worktrees/<topic> 归因法）。空前缀 = 全量（fresh HOME 里
    该 run 是唯一租户，全量就是它的全部消耗）。
    """
    agg = {"in_tok": 0, "out_tok": 0, "cache_read": 0, "calls": 0, "n": 0}
    if cwd_prefixes:
        cond = " or ".join(["cwd like ?"] * len(cwd_prefixes))
        sql = ("select coalesce(sum(input_tokens),0),"
               " coalesce(sum(output_tokens),0),"
               " coalesce(sum(cache_read_tokens),0),"
               " coalesce(sum(api_call_count),0),"
               f" count(*) from sessions where rowid > ? and ({cond})")
        params: tuple = (mark_rowid, *(f"{p}%" for p in cwd_prefixes))
    else:
        sql = ("select coalesce(sum(input_tokens),0),"
               " coalesce(sum(output_tokens),0),"
               " coalesce(sum(cache_read_tokens),0),"
               " coalesce(sum(api_call_count),0),"
               " count(*) from sessions where rowid > ?")
        params = (mark_rowid,)
    for db in state_dbs_under(home):
        try:
            c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            r = c.execute(sql, params).fetchone()
            c.close()
            agg["in_tok"] += int(r[0])
            agg["out_tok"] += int(r[1])
            agg["cache_read"] += int(r[2])
            agg["calls"] += int(r[3])
            agg["n"] += int(r[4])
        except Exception as exc:  # noqa: BLE001（单库读不动 = 该库按 0 计并出声，usage.tokens_since_mark 同宽容）
            print(f"  (usage) {db} 读不动：{type(exc).__name__}",
                  file=sys.stderr)
            continue
    return agg


def usage_since_mark_global(home: Path, mark_rowid: int) -> dict:
    """全量口径（不滤 cwd）——R6 预算帽的执法读数。"""
    return usage_since_mark(home, mark_rowid, [])


def calls_window(home: Path, t0: float, t1: float) -> dict:
    """calls.jsonl 在 [t0,t1] 窗口内的调用数与失败率（辅助口径，B0a U7）。
    local=1（rateplan 闸拦下、没发上游）与探活行不计——usage.today 同口径。
    """
    from agent_stack.ports import state as PSTATE
    try:
        rows = PSTATE.JsonState(home / ".hermes" / "state" / "llm") \
            .read_lines("calls.jsonl")
    except Exception as exc:  # noqa: BLE001（账读不到 = 空窗口，不拦收割）
        print(f"  (calls) 账读不到：{type(exc).__name__}", file=sys.stderr)
        rows = []
    live = [r for r in rows
            if t0 <= float(r.get("ts") or 0) <= t1
            and not r.get("probe") and not r.get("local")]
    n = len(live)
    fail = sum(1 for r in live if not r.get("ok"))
    return {"calls": n, "fail": fail,
            "fail_rate": round(fail / n, 4) if n else None}


def fake_usage_row(home: Path, cwd: str, model: str, i: int) -> None:
    """fake 执行器的计量注入：一次 scripted 调用 = 一行会话账 + 一行调用账。

    写进 run 自己的 fresh HOME（.hermes/state.db 与 calls.jsonl），列名与
    真库一致——收割侧的 SQL/前缀归因代码走的是**真路径**。token 数按
    调用序号确定性生成（测试断言可复算），量级贴近真实小会话。
    """
    hermes = home / ".hermes"
    hermes.mkdir(parents=True, exist_ok=True)
    db = hermes / "state.db"
    c = sqlite3.connect(str(db))
    c.execute(
        "create table if not exists sessions ("
        " id text primary key, started_at real, ended_at real,"
        " model text, input_tokens integer default 0, output_tokens integer default 0,"
        " cache_read_tokens integer default 0, cache_write_tokens integer default 0,"
        " api_call_count integer default 0, cwd text)")
    in_tok = 1200 + 13 * i
    out_tok = 380 + 7 * i
    cache = 900 + 11 * i
    c.execute(
        "insert or replace into sessions (id, started_at, ended_at, model,"
        " input_tokens, output_tokens, cache_read_tokens, api_call_count, cwd)"
        " values (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (f"fake-{i}", time.time(), time.time(), model,
         in_tok, out_tok, cache, 1, cwd))
    c.commit()
    c.close()
    from agent_stack.ports import state as PSTATE
    PSTATE.JsonState(hermes / "state" / "llm").append("calls.jsonl", {
        "ts": time.time(), "attempt_id": f"fake-{i}", "model": model,
        "prov": "paper-eval", "agent": "fake", "kind": "chat", "ok": 1,
        "ms": 10, "err": "", "probe": 0, "in_tok": in_tok, "out_tok": out_tok,
        "local": 0, "token_usage_known": 1,
        "operation_id": "", "operation_attempt": 0})


# ── fake 剧本注入面（eval_scripted 同族）──────────────────────

def _artifact_nonempty_verify(path: str) -> str:
    escaped = str(path).replace("\\", "\\\\").replace('"', '\\"')
    code = (
        'import os,sys; sys.exit(0 if os.path.isfile("%s") '
        'and os.path.getsize("%s") > 0 else 1)' % (escaped, escaped)
    )
    if os.name == "nt":
        return subprocess.list2cmdline([sys.executable, "-c", code])
    import shlex
    return f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}"



def fake_scripts_for(task: dict) -> dict:
    """生成 R1 单原子容器剧本：executor 真写 artifacts，验收命令真跑。"""
    arts = list(task.get("artifacts") or
                [{"path": "report.md",
                  "content": f"# {task.get('id', 'task')} 交付\n\n正文。\n"
                             f"\n## 验证结论\n验收命令按剧本通过。\n"}])
    paths = [str(a.get("path") or f"artifact-{i}.txt")
             for i, a in enumerate(arts)]
    verifies = [str(v) for v in
                ((task.get("acceptance") or {}).get("verify_commands") or [])]
    if not verifies:
        # 无验收命令的题：兜底必须是**能失败**的产物存在检查——恒真
        # "true" 会被 C1 判无效命令打回，fake 全链假失败（minimal 题实测）。
        # 命令必须三平台可执行：Windows 没有 POSIX test(1)，用当前解释器。
        verifies = [_artifact_nonempty_verify(p) for p in paths]
    plan = {
        "skeleton": {"artifacts": [
            {"id": "a1", "producer": "u1", "kind": "doc",
             "depends_on": [], "write_set": paths, "satisfies": ["req-1"],
             "scope": "internal"},
        ]},
        "units": [
            {"unit_kind": "workstream", "name": "u1",
             "goal": str(task.get("goal") or ""),
             "contract_key": "iface-main", "acceptance": verifies,
             "write_set": paths,
             "irreducible_reason": "单个原子交付，验收可独立运行",
             "depends_on": []},
        ],
        "requirements": ["req-1"],
    }
    verdict = json.dumps({"verdict": "pass", "confidence": 1.0,
                          "reasons": ["paper-eval 剧本：终审复核通过"]},
                         ensure_ascii=False)
    return {
        "plan": plan,
        "review": {"verdict": "pass", "confidence": 1.0,
                   "reasons": ["paper-eval 剧本：闸门复核通过"]},
        "macro": {"subdivide": False, "reason": "单原子任务无需细分", "children": []},
        "sessions": {
            "executor": {
                "out": "paper-eval 剧本：产物已写出\nDONE",
                "writes": {a["path"]: str(a.get("content") or "")
                           for a in arts},
            },
            "assembler": {
                "out": "paper-eval 剧本：汇总完成\nDONE",
                "writes": {"ASSEMBLY-REPORT.md":
                           "# 汇总报告\n\n## 验证\n"
                           "集成验证通过：产物已合并，验收命令通过。\n"},
            },
            "checker": {"out": verdict},
        },
    }


class PaperScriptedGateway:
    """接管 gateways.model.complete_json（planner/闸/容器 head planner 共用缝）。

    分派次序：(kind, agent) 命中剧本 → kind 命中；其余直接抛——
    回放/评测宁可红也不许静默漂移（eval_scripted 同纪律）。
    每次调用写一行 fake 计量（sessions + calls.jsonl）。
    """

    def __init__(self, scripts: dict, home: Path, counters: dict):
        self.scripts = scripts
        self.home = home
        self.counters = counters

    def complete_json(self, prompt, **kw):
        kind = str(kw.get("kind") or "")
        agent = str(kw.get("agent") or "")
        self.counters["model_calls"] = self.counters.get("model_calls", 0) + 1
        i = int(self.counters["model_calls"])
        cwd = str(self.counters.get("cwd_attribution") or self.home)
        fake_usage_row(self.home, cwd, agent, i)
        spec = (self.scripts.get("by_agent") or {}).get(agent)
        if spec is not None:
            return json.loads(json.dumps(spec))
        if kind in self.scripts:
            return json.loads(json.dumps(self.scripts[kind]))
        raise RuntimeError(
            f"paper-eval 剧本没有 kind={kind!r}（agent={agent!r}）的应答")


class PaperScriptedRunner:
    """接管 agents.session 执行器：按 AGENT_STACK_SELF 角色分派剧本并写产物；
    会话级的 fake 计量以会话 cwd 落账（cwd 前缀归因的真路径）。"""

    def __init__(self, scripts: dict, home: Path, counters: dict):
        self.scripts = scripts
        self.home = home
        self.counters = counters

    def __call__(self, cmd, cwd, env, timeout=0, since=None, session_id=""):
        role = str((env or {}).get("AGENT_STACK_SELF") or "")
        spec = (self.scripts.get("sessions") or {}).get(role)
        if spec is None:
            raise RuntimeError(f"paper-eval 剧本没有角色 {role!r} 的会话脚本")
        self.counters["sessions"] = self.counters.get("sessions", 0) + 1
        i = int(self.counters["sessions"])
        fake_usage_row(self.home, str(cwd), "paper-eval-producer", i)
        for rel, content in (spec.get("writes") or {}).items():
            f = Path(cwd) / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(str(content), encoding="utf-8")
        return 0, str(spec.get("out") or "")


class PaperFakeLeaseLLM:
    """session.set_llm 注入的最小租约策略（eval_scripted.FakeLeaseLLM 同形状）：
    acquire 恒返固定生产者名——终审要求已知生产者家族，名字经 staged
    model-rank.json 里的 paper-eval-producer 条目解析。"""

    def acquire(self, hold_key, **kw):
        return {"model": "paper-eval-producer"}

    def renew(self, hold_key):
        return True

    def report_failure(self, model, provider, reason):
        print(f"  (paper-eval) report_failure {model}: {str(reason)[:80]}",
              file=sys.stderr)

_ENV_KEYS = ("HOME", "AGENT_STACK_HOME", "AGENT_STACK_ROOT",
             "AGENT_STACK_TOPICS", "AGENT_STACK_LIFE_DIR",
             "AGENT_STACK_QUEUE", "AGENT_STACK_HANDOFF_DIR",
             "AGENT_STACK_PROFILE", "AGENT_STACK_TEST", "AGENT_STACK_LESSONS",
             "AGENT_STACK_STRATEGY", "AGENT_STACK_SUPPLY_JITTER",
             "AGENT_STACK_VERIFY_FALSIFY", "AGENT_STACK_WORKTREES",
             "AGENT_STACK_COMPLEXITY_GATE", "AGENT_STACK_ALLOW_LEGACY_INTAKE")



# ── 执行器 ────────────────────────────────────────────────────

def _budget_cap(budget_tokens: int | None, home: Path) -> int | None:
    """run 的 token 帽（R6）：CLI >0 优先，否则 staged limits 的
    topic_max_tokens（0=未配=不限）。返回 None 表示不限。"""
    if budget_tokens is not None and int(budget_tokens) > 0:
        return int(budget_tokens)
    try:
        doc = json.loads((home / "config" / "limits.json")
                         .read_text(encoding="utf-8"))
        v = int(((doc.get("unit") or {}).get("topic_max_tokens")) or 0)
        return v if v > 0 else None
    except Exception as exc:  # noqa: BLE001（limits 读不到 = 不设帽并出声，不静默）
        print(f"  (budget) limits 读不到：{type(exc).__name__}", file=sys.stderr)
        return None


def _mark_rowid(home: Path) -> int:
    """运行前 token 水位（usage.token_mark 同口径，但按显式 HOME）。"""
    mark = 0
    for db in state_dbs_under(home):
        try:
            c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            r = c.execute("select coalesce(max(rowid),0) from sessions") \
                .fetchone()
            c.close()
            mark = max(mark, int(r[0]))
        except Exception as exc:  # noqa: BLE001（库还没有 = 水位 0）
            print(f"  (usage) {db} 无表：{type(exc).__name__}", file=sys.stderr)
    return mark


def _cwd_prefixes(topics_root: Path, worktrees_root: Path,
                  topic: str) -> list[str]:
    """cwd 归因前缀：经典链的题工作区 + 容器链的 worktree 树
    （B0a 报告的 worktrees/<topic> 前缀法）。"""
    return [str(topics_root / topic), str(worktrees_root / topic)]


def _terminal(topic_name: str, store) -> bool:
    try:
        return store.load(topic_name).phase in TERMINAL_PHASES
    except Exception as exc:  # noqa: BLE001（meta 读不动 = 视为停住，收割现有账）
        print(f"  (drive) {topic_name} load 失败：{type(exc).__name__}",
              file=sys.stderr)
        return True


def _is_container(store, topic_name: str) -> bool:
    """D2 路由同判据：unit_id 戳（不是 unit_kind，contracts/topic.py 默认值陷阱）。"""
    return bool(str(store.load(topic_name).unit_id or "").strip())


def _drive(store, topic_name: str, ctx, home: Path, prefixes: list[str],
           cap: int | None, mark: int, *, max_steps: int, log) -> dict:
    """逐相位推进到终态/帽/步尽。每步边界过预算帽（R6 watchdog）。

    经典 topic 走 runner.step（eval_scripted 同款单题驱动，绕开 run_once 的
    容量门——评测要的是这个 run 自己跑完，不是跟生产队列抢调度）；容器
    topic 走 unit_runner.step（D2 路由钩子的单题版）。
    """
    from agent_stack.flow import runner as R
    from agent_stack.flow import engine_router as ENGINE
    steps = 0
    censored = False
    why = ""
    while steps < max_steps:
        if _terminal(topic_name, store):
            break
        try:
            if _is_container(store, topic_name):
                act, why = ENGINE.step(topic_name, store=store)
            else:
                act, why = R.step(topic_name, ctx)
        except Exception as exc:  # noqa: BLE001（单步异常 = 该 run 停在这里如实收割，不重跑——R6）
            log(f"  ! step 异常：{type(exc).__name__}: {exc}")
            break
        steps += 1
        if cap is not None:
            u = usage_since_mark_global(home, mark)
            if u["in_tok"] + u["out_tok"] >= cap:
                censored = True
                why = f"预算帽触发（in+out={u['in_tok'] + u['out_tok']} ≥ {cap}）"
                log(f"  ⛔ {why}")
                break
    return {"steps": steps, "censored": censored, "why": why}


def _submit(store, task: dict, arm: str, topic_name: str, log):
    """R1 走历史 unit_runner 对照臂；S0/C0 在调用前就必须已被拒绝。

    生产入口自 2026-11-19 起只允许 Quad-Step；R1 作为论文历史对照臂，
    直接构造 legacy container Topic（与旧 intake 相同的首戳形状），
    由 engine_router 按 unit_id 路由到 unit_runner。生产路径不经过这里。
    """
    from agent_stack.flow import intake
    arm_intake_cutover(arm)
    goal = str(task.get("goal") or "")
    if arm == "R1":
        raise RuntimeError(
            "R1 历史 unit_runner 对照臂已随 legacy 引擎删除而退役："
            "不再能运行，只保留历史结果")
    return intake.submit(
        goal, origin="human", submitted_by=SUBMITTER,
        note=f"paper-eval:{arm}:{task.get('id', '')}",
        name=topic_name, store=store,
        skip_complexity_gate=False,
        delivery=(task.get("delivery") or None),
        log=log)


def _install_fake(scripts: dict, home: Path, counters: dict):
    """fake 执行器注入：complete_json + 会话执行器 + 租约 LLM 三个缝全接管。"""
    from agent_stack.gateways import model as GWM
    from agent_stack.agents import session as SESS
    gw = PaperScriptedGateway(scripts, home, counters)
    runner = PaperScriptedRunner(scripts, home, counters)
    saved_gw = GWM.complete_json
    GWM.complete_json = gw.complete_json
    SESS.set_runner(runner)
    SESS.set_llm(PaperFakeLeaseLLM(), None)
    return (GWM, saved_gw, SESS)


# ── 收割 ──────────────────────────────────────────────────────

def _harvest_defects(events: list[dict], rounds: dict,
                     ws_rows: list[dict]) -> list[dict]:
    def _round(key: str) -> int:
        try:
            return int(rounds.get(key) or 0)
        except (TypeError, ValueError):
            return 0
    defects: list[dict] = []
    for e in events:
        if str(e.get("event") or "") == "merge.verify" and not e.get("ok"):
            defects.append({"source": "merge.verify", "ts": e.get("ts", "")})
    # runner.py:1356 每次终审裁决（过/打回）都 bump：一次通过恒为 1。
    # ≥2 = 至少一次打回 = 终审真发现过缺陷 → 入缺陷引用与逃逸判定。
    if _round("final_review") >= 2:
        defects.append({"source": "final_review",
                        "rounds": _round("final_review")})
    if _round("gate_bounces") > 0:
        defects.append({"source": "delivery_gate",
                        "bounces": _round("gate_bounces")})
    for r in ws_rows:
        for d in (r.get("last_defects") or [])[:6]:
            defects.append({"source": "ws.last_defects",
                            "ws": str(r.get("id") or ""), "text": str(d)[:200]})
    return defects


def harvest(store, topic_name: str, home: Path, prefixes: list[str],
            mark: int, t0: float, *, censored: bool, executor: str,
            arm: str, task_id: str, k: int, config_sha: str,
            config_sha_post: str, budget_tokens: int | None) -> dict:
    """run 终态后读账：meta/events/workstreams + usage + calls → 一行 JSON。

    first_pass 口径对齐 scripts/eval_baseline.py:106：events.jsonl 里没有
    topic.retried 事件（retrial 没接手过）。
    缺陷引用 defects[]：合并后复验（merge.verify 事件 ok=false）、终审轮数
    （closed 但 final_review rounds>0）、交付闸 bounce、工作流 last_defects
    ——前两个进逃逸判定，全部供 MAST 标注引用。
    """
    from agent_stack.ports import state as PSTATE
    tdir = store.dir(topic_name)
    t = store.load(topic_name)
    meta: dict = {}
    try:
        meta = json.loads((tdir / "meta.json").read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001（meta 缺 = 事件账兜底）
        print(f"  (harvest) meta 读不到：{type(exc).__name__}", file=sys.stderr)
    try:
        events = PSTATE.JsonState(tdir).read_lines("events.jsonl")
    except Exception as exc:  # noqa: BLE001（事件账缺 = 空表）
        print(f"  (harvest) events 读不到：{type(exc).__name__}", file=sys.stderr)
        events = []
    kinds = [str(e.get("event") or "") for e in events]
    rounds = meta.get("rounds") if isinstance(meta.get("rounds"), dict) else {}
    ws_rows = []
    try:
        doc = json.loads((tdir / "workstreams.json").read_text(
            encoding="utf-8"))
        ws_rows = [r for r in (doc.get("workstreams") or [])
                   if isinstance(r, dict)]
    except Exception as exc:  # noqa: BLE001（工作流账缺 = 缺陷引用少一源）
        print(f"  (harvest) workstreams 读不到：{type(exc).__name__}",
              file=sys.stderr)
    defects = _harvest_defects(events, rounds, ws_rows)

    u = usage_since_mark(home, mark, prefixes)
    cw = calls_window(home, t0, time.time())
    infra = sum(1 for k in kinds if k.endswith(".infra"))
    row = {
        "run_id": f"{task_id}-{arm}-{int(k):02d}-"
                  f"{datetime.now().strftime('%Y%m%dT%H%M%S')}",
        "task": task_id, "arm": arm, "k": int(k),
        "run_ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "config_sha": config_sha, "config_sha_post": config_sha_post,
        "executor": executor, "topic": topic_name,
        "phase": str(t.phase or ""),
        "outcome": str(getattr(t, "terminal_outcome", "") or "") or
                   str(meta.get("closed_reason") or "")[:80],
        "first_pass": "topic.retried" not in kinds,
        "in_tok": u["in_tok"], "out_tok": u["out_tok"],
        "cache_read": u["cache_read"],
        "calls": u["calls"], "call_fail_rate": cw["fail_rate"],
        "duration_s": round(time.time() - t0, 1),
        "censored": bool(censored),
        "infra_events": infra,
        "budget_tokens": budget_tokens,
        "defects": defects,
    }
    return row
