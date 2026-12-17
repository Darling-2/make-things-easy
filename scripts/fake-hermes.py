#!/usr/bin/env python3
"""fake-hermes.py — 假模型桩：零 token 跑端到端

为什么必须有
-----------
这个项目最严重的两次错误都不是"函数写错"，而是**接线断了**：
  · 调度器写完、自检 9/9 通过，但 pipeline 根本不调用它；
  · topic 队列写完、能入账，但 bridge 根本不读它。

这两类错误，单元测试全绿、模型调用也能"看起来正常"，只有真跑一遍才暴露。
而真跑要花 token（一次 T2 约 1.8 万）。

假模型桩把"接线"和"模型能力"拆开：
  · 接线对不对 → 用桩，零 token，秒级，可进 functest
  · 模型能不能干 → 用真模型，少量、抽样

用法
----
    export HERMES_BIN=$HOME/agent-stack/scripts/fake-hermes.py
    # 之后所有调 hermes 的地方都走桩，按 FAKE_SCENARIO 返回确定性输出

场景（FAKE_SCENARIO）
    ok       默认：规划返回 1 个任务；执行创建 notes.md
    verify_fail  执行"成功"但产物不满足 verify（测验证器拦截）
    bad_json     规划返回非 JSON（测重试/降级）
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def main() -> int:
    args = sys.argv[1:]
    prompt = ""
    for i, a in enumerate(args):
        if a == "-z" and i + 1 < len(args):
            prompt = args[i + 1]
    scen = os.environ.get("FAKE_SCENARIO", "ok").strip() or "ok"
    role = os.environ.get("AGENT_STACK_SELF", "")

    # 规划者：返回任务图
    if "只输出 JSON" in prompt and "tasks" in prompt:
        if scen == "bad_json":
            print("这不是 JSON，只是一段话")
            return 0
        tasks = {"tasks": [{
            "id": "t1", "goal": "新建 notes.md 写入 fake",
            "write_set": ["notes.md"],
            "verify_commands": ["test -f notes.md"],
            "depends_on": [],
        }]}
        print(json.dumps(tasks, ensure_ascii=False))
        return 0

    # 执行者：按场景造产物
    if scen == "verify_fail":
        Path("notes.md").write_text("内容不对\n", encoding="utf-8")
        print("DONE")
        return 0
    if "notes.md" in prompt or "新建" in prompt:
        Path("notes.md").write_text("fake 产物\n", encoding="utf-8")
    print("DONE")
    return 0


if __name__ == "__main__":
    sys.exit(main())
