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
from agent_stack.runtime import paths as PATHS  # noqa: E402

_KEYS = ("AGENT_STACK_ROOT", "AGENT_STACK_HOME", "AGENT_STACK_SUPPLY_FILE")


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
