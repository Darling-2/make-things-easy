#!/usr/bin/env python3
"""配置路径推导一致性：所有配置读者必须认同一棵树。

钉住 v6.80.1 drivers parents[3] 事故的同类残留：
  · AGENT_STACK_ROOT 指向另一棵树时，drivers/execution/limits/supply/
    session-profile/frozen 全部跟随（旧版手写 parents[N] 不认 env，
    与 config_cli/mcp_tools 按 ROOT 读的那份分叉）；
  · AGENT_STACK_HOME 单独设置不挪仓库根（旧 config.py 会推成
    <home>/agent-stack），只管个人目录（limits 审计日志/Hermes 配置）；
  · env 里的 ~/ 展开；显式重绑 limits.LIMITS_FILE 仍然优先；
  · ROOT 树缺 frozen.json 时 fail-closed，不回退源码树清单。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack import limits as LIM  # noqa: E402
from agent_stack.agents import drivers as DRIVERS  # noqa: E402
from agent_stack.agents import session as SESS  # noqa: E402
from agent_stack.core import execution as EX  # noqa: E402
from agent_stack.flow import workspace as WS  # noqa: E402
from agent_stack.gateways.model import supply as SUPPLY  # noqa: E402
from agent_stack import wiring as WIRING  # noqa: E402
from agent_stack.agents.drivers import mailbox as MAILBOX  # noqa: E402
from agent_stack.apps import activity as ACTIVITY  # noqa: E402
from agent_stack.apps import diagnostics as DIAG  # noqa: E402
from agent_stack.flow import deliverables as DELIV  # noqa: E402
from agent_stack.flow import proposal_lineage as PL  # noqa: E402
from agent_stack.gateways.message import queue as QUEUE  # noqa: E402
from agent_stack.ops import engine as ENGINE  # noqa: E402
from agent_stack.ops import manager as OPSMGR  # noqa: E402
from agent_stack.ports import event as PEVENT  # noqa: E402
from agent_stack.ports import session as PSESS  # noqa: E402
from agent_stack.ports import state as PSTATE  # noqa: E402
from agent_stack.runtime import paths as PATHS  # noqa: E402
from agent_stack.store import delivery_outbox as DOUTBOX  # noqa: E402
from agent_stack.store import handoff as HANDOFF  # noqa: E402
from agent_stack.store.topic import TopicStore  # noqa: E402

_KEYS = ("AGENT_STACK_ROOT", "AGENT_STACK_HOME", "AGENT_STACK_SUPPLY_FILE",
         "AGENT_STACK_LIFE_DIR", "AGENT_STACK_TOPICS", "AGENT_STACK_QUEUE",
         "AGENT_STACK_HANDOFF_DIR", "AGENT_STACK_DELIVERY_OUTBOX",
         "AGENT_STACK_DELIVERABLES", "AGENT_STACK_WORKTREES",
         "AGENT_STACK_MAILBOX")


def check(name: str, cond: bool, detail: str = "") -> None:
    if not cond:
        raise AssertionError(f"{name} {detail}".strip())


def main() -> int:
    saved = {k: os.environ.get(k) for k in _KEYS}
    try:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            tree = tmp / "other-tree"
            (tree / "config").mkdir(parents=True)
            (tree / "config" / "hermes-profiles.json").write_text(
                json.dumps({"execution_profile": "alt-profile"}),
                encoding="utf-8")
            os.environ["AGENT_STACK_ROOT"] = str(tree)
            os.environ.pop("AGENT_STACK_SUPPLY_FILE", None)

            check("stack_root 认 ROOT", PATHS.stack_root() == tree)
            check("config_file 认 ROOT",
                  PATHS.config_file("agents.json")
                  == tree / "config" / "agents.json")
            check("drivers 跟随 ROOT",
                  DRIVERS._config_path() == tree / "config" / "agents.json",
                  str(DRIVERS._config_path()))
            check("execution 跟随 ROOT",
                  EX._config_path() == tree / "config" / "runtime.json",
                  str(EX._config_path()))
            check("limits 跟随 ROOT（动态，非 import 冻结）",
                  LIM.LIMITS_FILE == tree / "config" / "limits.json",
                  str(LIM.LIMITS_FILE))
            check("limits life 影子跟随 ROOT",
                  LIM.LIFE_CFG == tree / "config" / "life.json")
            check("supply 跟随 ROOT",
                  SUPPLY._supply_file()
                  == tree / "config" / "model-supply.json",
                  str(SUPPLY._supply_file()))
            check("supply 常量动态求值",
                  SUPPLY.SUPPLY_FILE == tree / "config" / "model-supply.json")
            SESS._PROFILE_CACHE = None
            check("session profile 跟随 ROOT",
                  SESS._execution_profile() == "alt-profile",
                  SESS._execution_profile())
            check("frozen 缺失 fail-closed 不回退源码树",
                  WS.frozen_patterns() == ["**"],
                  str(WS.frozen_patterns()))

            # 显式重绑仍然优先（test-limits/eval overlay 的既有契约）
            LIM.LIMITS_FILE = tmp / "overlay-limits.json"
            check("重绑 LIMITS_FILE 优先",
                  LIM.LIMITS_FILE == tmp / "overlay-limits.json")
            del LIM.LIMITS_FILE
            check("删重绑恢复动态推导",
                  LIM.LIMITS_FILE == tree / "config" / "limits.json")

            # HOME 单独设置：仓库根仍是源码树，个人目录跟随 HOME
            os.environ.pop("AGENT_STACK_ROOT", None)
            os.environ["AGENT_STACK_HOME"] = str(tmp / "personal")
            check("HOME 不挪仓库根", PATHS.stack_root() == ROOT,
                  str(PATHS.stack_root()))
            check("drivers 仍读源码树配置",
                  DRIVERS._config_path() == ROOT / "config" / "agents.json")
            check("审计日志跟随 HOME",
                  LIM.AUDIT_LOG
                  == tmp / "personal" / "life" / "limits-audit.jsonl",
                  str(LIM.AUDIT_LOG))
            check("Hermes 配置跟随 HOME",
                  LIM.HERMES_CFG
                  == tmp / "personal" / ".hermes" / "config.yaml")

            # 个人目录散点收敛：裸 Path.home() / 手写 env 兜底的默认路径
            # 全部跟随 AGENT_STACK_HOME（旧版隔离下静默读写真 ~）。
            for k in _KEYS[3:]:
                os.environ.pop(k, None)
            personal = tmp / "personal"
            check("mailbox 根跟随 HOME",
                  MAILBOX.default_root() == personal / "agent-stack-mailbox",
                  str(MAILBOX.default_root()))
            check("deliverables 根跟随 HOME",
                  DELIV.root() == personal / "deliverables")
            check("worktrees 根跟随 HOME",
                  WS._worktrees_root() == personal / "builder" / "worktrees")
            check("topic workspace 跟随 HOME",
                  WS.topic_workspace("t")
                  == personal / "topics" / "t" / "workspace")
            check("message queue 跟随 HOME",
                  QUEUE.queue_root()
                  == personal / ".hermes" / "autonomous" / "message_queue")
            check("delivery-outbox 跟随 HOME",
                  DOUTBOX.root() == personal / "delivery-outbox")
            check("handoff 跟随 HOME 的 life",
                  HANDOFF.root() == personal / "life" / "handoffs")
            check("TopicStore 根跟随 HOME",
                  TopicStore().root == personal / "topics")
            check("ports/session topics 跟随 HOME",
                  PSESS.topics_root() == personal / "topics")
            check("proposal_lineage life 跟随 HOME（旧死导入兜底不认 HOME）",
                  PL._life_dir() == personal / "life", str(PL._life_dir()))
            check("diagnostics _rel 以隔离家为基准",
                  DIAG._rel(personal / "life" / "x") == "~/life/x",
                  DIAG._rel(personal / "life" / "x"))
            check("ops/engine home 跟随 HOME", ENGINE.home() == personal)
            deps = WIRING.build("test")
            check("wiring 默认家跟随 HOME",
                  deps.home == personal
                  and deps.state.root == personal / "life"
                  and deps.event.root == personal / "life" / "events",
                  str(deps.describe()))

            # ports 默认实例惰性求值：import 后再设 HOME 也跟随
            # （旧版 import 时冻结 Path.home()，这里会写进真 ~/life）。
            old_state, old_event = PSTATE._default, PEVENT._default
            try:
                PSTATE.set_default(None)
                PEVENT.set_default(None)
                check("state 默认写跟随 HOME",
                      PSTATE.write("probe.json", {"a": 1})
                      and (personal / "life" / "probe.json").is_file()
                      and PSTATE.read("probe.json") == {"a": 1})
                ev = PEVENT.emit("probe")
                check("event 默认写跟随 HOME",
                      ev is not None
                      and ev.parent == personal / "life" / "events",
                      str(ev))
                # LIFE_DIR 显式指定优先于 HOME/life（与 paths.life_dir 同契约）
                os.environ["AGENT_STACK_LIFE_DIR"] = str(tmp / "life2")
                check("state 默认认 LIFE_DIR",
                      PSTATE.write("probe2.json", {"b": 2})
                      and (tmp / "life2" / "probe2.json").is_file())
                check("handoff 认 LIFE_DIR",
                      HANDOFF.root() == tmp / "life2" / "handoffs")
                os.environ.pop("AGENT_STACK_LIFE_DIR", None)
            finally:
                PSTATE.set_default(old_state)
                PEVENT.set_default(old_event)

            # 宿主语义保留裸 home：展示脱敏/路径归一化剥的是真实家前缀，
            # 隔离设置下仍须认真家（跟随 HOME 反而漏用户名/归一化失效）。
            check("activity 脱敏仍剥真实家",
                  ACTIVITY._short(str(Path.home() / "x.py")) == "x.py")
            # Windows 形状：反斜杠分隔的家前缀同样要剥（旧版只认 "/"
            # 前缀，C:\Users\<名>\x.py 原样漏进面板，Windows CI 红）。
            win_home = str(Path.home()).replace("/", "\\")
            check("activity 脱敏剥反斜杠真实家",
                  ACTIVITY._short(win_home + "\\x.py") == "x.py",
                  ACTIVITY._short(win_home + "\\x.py"))
            check("activity 脱敏反斜杠 worktrees 缩短",
                  ACTIVITY._short(
                      win_home + "\\builder\\worktrees\\t\\f.py")
                  == "…/t/f.py")
            # n 放大隔离展示截断：CI 隔离 HOME 是仓库内长路径
            # （<root>/.localtest/home/<slug>，Ubuntu/macOS 兄弟串
            # 91/92 字 > 默认 86），默认口径会被尾部截断加 "…"，
            # 与误剥无关；这里只钉前缀边界（误剥会剩 "2/x.py"）。
            sibling = str(Path.home()) + "2/x.py"
            check("activity 脱敏不误剥同前缀兄弟目录",
                  ACTIVITY._short(sibling, n=1000)
                  == sibling.replace("\\", "/"),
                  ACTIVITY._short(sibling, n=1000))
            check("ops/manager 归一化仍认真实家",
                  OPSMGR.norm_path(str(Path.home()) + "/agent-stack/src/a.py")
                  == "src/a.py")

            # env 里的 ~ 展开（旧版 Path(env) 会把 ~ 当相对目录名）
            os.environ["AGENT_STACK_ROOT"] = "~/some-tree"
            check("ROOT 的 ~ 展开",
                  PATHS.stack_root() == Path.home() / "some-tree",
                  str(PATHS.stack_root()))
        print("全部通过")
        return 0
    except AssertionError as exc:
        print(f"✗ {exc}")
        return 1
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        SESS._PROFILE_CACHE = None


if __name__ == "__main__":
    sys.exit(main())
