#!/usr/bin/env python3
"""test-core.py — 核心机制的回归测试

不依赖 pytest，直接 `python3 tests/test-core.py` 就能跑。
只测**纯逻辑**（状态机、风险分级、路径校验、检查点），
需要跑模型或网络的端到端验证在 CHANGELOG 里单独记录。

设计原则：每个测试都必须是**确定性**的——同样的输入永远同样的结果，
不依赖模型判断、不依赖网络、不依赖当前时间（除了明确模拟超时）。
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent  # 本测试所在的仓库根（worktree 也适用）

# ── 一次性状态根 ────────────────────────────────────────────
# 为什么必须换：verify_commands 跑在 bwrap 里（`--ro-bind / /`，只有 worktree
# 挂成可写），而本文件有多个用例要写 ~/life（状态 / 检查点 / 产物）。
# 不换的话 `python3 tests/test-core.py` 在沙箱里恒 rc=1 —— 而它正是任务验收的
# verify 命令，于是"通过"这个前提永远不成立（2026-10-31 实测空转 2 小时）。
#
# 只重定向**写**的根，不动 HOME：agent-bridge 等模块要从 ~/.hermes 读东西，
# HOME 一改它们直接起不来（实测 sys.exit(1)）。
# 读 scripts/life.py 的 AGENT_STACK_LIFE_DIR。
os.environ.setdefault("AGENT_STACK_LIFE_DIR", tempfile.mkdtemp(prefix="test-life-"))

PASS, FAIL = [], []


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def check(label: str, cond: bool, detail: str = "") -> None:
    if cond:
        PASS.append(label)
        print(f"  ✓ {label}")
    else:
        FAIL.append(f"{label} {detail}")
        print(f"  ✗ {label}  {detail}")


# ── 1. 消息状态机 ─────────────────────────────────────────────
def test_gates() -> None:
    print("\n[8] 落地闸门与过程记忆（life）")
    try:
        lf = load("lf", STACK / "scripts" / "life.py")
    except Exception as exc:  # noqa: BLE001
        check("life 可导入", False, f"{type(exc).__name__}: {exc}")
        return
    check("life 可导入", True)

    # 验证命令：空列表放行，能失败且成功的放行，失败的拦住，
    # **恒真的不算验证**（2026-11-02 改：`true` 从此不再"放行"）。
    #
    # 这条断言原来写的是 `run_checks(["true"]) → ok`，等于把"一条永远
    # 通过的命令也算验证"写进了回归基线。而 `toothless_verify()` 的整份
    # 理由就是"验证器是流水线唯一的客观证据，恒真的命令等于把闸拆了"。
    # 两处互相矛盾，改的是这条断言，不是判定——因为判定那边有实测支撑：
    # 自主循环给自己的验收标准就是 `python3 -c "…print(…)"`。
    ok, det = lf.run_checks([])
    check("没声明验证命令时不拦", ok, str(det))
    ok, _ = lf.run_checks(["true"])
    check("恒真命令不再算验证（`true` 被剔掉 → 没有可用判据）", not ok)
    ok, det = lf.run_checks(["test -f config/life.json"])
    check("能失败且通过的验证命令放行", ok, str(det))
    ok, det = lf.run_checks(["true", "false", "true"])
    check("验证命令 rc!=0 拦住", not ok, str(det))

    # 回归门控：只改文档不该跑测试（否则每次改文档都慢一截）
    ok, why = lf.regression_gate(["docs/X.md"])
    check("改文档跳过回归", ok and "跳过" in why, why)
    # 改代码路径要跑回归，但**不能在测试里真的去跑测试**——
    # test-core 测 regression_gate，regression_gate 又跑 test-core，会无限递归。
    # 靠 LIFE_IN_REGRESSION 标记挡住内层（实测过一次，几十个进程把负载顶到 2+）。
    os.environ["LIFE_IN_REGRESSION"] = "1"
    try:
        ok, why = lf.regression_gate(["scripts/life.py"])
        check("改代码要过回归（内层防递归生效）", ok and "防递归" in why, why)
    finally:
        os.environ.pop("LIFE_IN_REGRESSION", None)

    # 需要特权的问题必须在调模型之前就判 manual。
    # 实测一轮"swap 已用 869MB"的提案：模型写了 clear_swap.sh，实现 rc=0，
    # 审计给出 3 条缺陷后 reject——4 万 token 换回"这个问题本来就做不了"。
    check("sudo 类问题直接判人工",
          "sudo" in lf.defer_reason({"needs": "sudo"}), lf.defer_reason({"needs": "sudo"})[:40])
    # 2026-11-01 更正：这里原来断言「docker-resize 也判人工」——**那条断言把 bug
    # 写成了契约**。实测 sudoers / priv-exec / config/actions.json 三层里早就有
    # `docker update --memory`（免密、有界 128MiB..2GiB），只有一张手写的
    # MANUAL_NEEDS 把它判死，于是这个问题两个月一次都没试过。
    #
    # 真正的契约是**耦合**：`docker-resize` 判不判 manual，取决于白名单里
    # 有没有对应动作，而不是取决于一张手写集合。这样加/删白名单条目时
    # 这条断言自动跟着变，不会再一次把 bug 固化下来。
    check("特权类别判 manual 与否由白名单决定（docker-resize ⟺ docker-update-memory）",
          bool(lf.defer_reason({"needs": "kernel"}))
          and (lf.defer_reason({"needs": "docker-resize"}) == "")
          == ("docker-update-memory" in lf.actions_whitelist()),
          "kernel=%r docker-resize=%r 白名单有动作=%r" % (
              lf.defer_reason({"needs": "kernel"})[:20],
              lf.defer_reason({"needs": "docker-resize"})[:20],
              "docker-update-memory" in lf.actions_whitelist()))
    check("普通问题不判人工", lf.defer_reason({"id": "services-down"}) == "")
    check("无 needs 字段不判人工", lf.defer_reason({}) == "")


    # 回归基线容差（纯函数，避免"测试跑测试"递归）
    check("基线为 0 时不比较", lf.baseline_ok(100, 0)[0])
    check("持平通过", lf.baseline_ok(149, 149)[0])
    check("略低在容差内通过", lf.baseline_ok(147, 149)[0])
    ok, why = lf.baseline_ok(140, 149)
    check("低超过容差要报错", not ok and "疑似测试被删" in why, why[:50])

    # 过程记忆：写入后能被相似问题检索到
    tmp = Path(tempfile.mkdtemp())
    old = lf.MEMORY
    try:
        lf.MEMORY = tmp
        lf.remember_success(
            {"problem": "看板缺少令牌鉴权，同网段可读对话",
             "action": "加 DASH_TOKEN，用 hmac.compare_digest 比较",
             "verify_commands": ["curl -s -o /dev/null -w %{http_code} ..."]},
            ["scripts/agent-dashboard.py"], "t1")
        hit = lf.recall_similar("看板 鉴权 令牌")
        check("相似问题能检索到过程记忆", "DASH_TOKEN" in hit, hit[:60])
        miss = lf.recall_similar("完全无关的 量子 色动力学")
        # 不能要求"整段为空"：会话检索会命中**这段测试代码本身**——
        # 它确实躺在语料里（执行者读过 test-core.py），任何子串检索都会命中。
        # 真正要守的是两件事：
        #   1) 不能把无关内容冒充成"以前做成过"（procedural 段必须为空）
        #   2) 会话命中必须带"仅供参考"的免责标注，不能被当成经验
        check("不相关的问题不冒充过程记忆",
              "过去做成的类似改动" not in miss, miss[:60])
        check("会话命中带免责标注",
              (not miss) or "仅供参考" in miss, miss[:60])
    finally:
        lf.MEMORY = old
        shutil.rmtree(tmp, ignore_errors=True)


def test_delegation() -> None:
    print("\n[9] 委派深度（delegation）")
    try:
        dl = load("dl", STACK / "scripts" / "delegation.py")
    except Exception as exc:  # noqa: BLE001
        check("delegation 可导入", False, f"{type(exc).__name__}: {exc}")
        return
    check("delegation 可导入", True)

    # 祖先链必须包含自己和父进程
    chain = dl.ancestors()
    check("祖先链包含自己", chain and chain[0] == os.getpid(), str(chain[:3]))
    check("祖先链包含父进程", os.getppid() in chain, str(chain[:3]))

    # 核心：把父进程登记成 depth=2 的 bridge 会话，
    # 然后把环境变量伪造成 0 —— 深度必须以台账为准，不能被 env 压低。
    tmp = Path(tempfile.mkdtemp())
    old_ledger = dl.LEDGER
    old_env = os.environ.get("AGENT_STACK_DEPTH")
    try:
        dl.LEDGER = tmp
        dl.register_task("t-parent", os.getppid(), 2, "worker", sender="human")
        os.environ["AGENT_STACK_DEPTH"] = "0"
        d, why = dl.current_depth()
        check("伪造 env=0 压不低深度（以台账为准）", d == 2, why)

        # env 调高要生效（只能更保守，不能更宽松）
        os.environ["AGENT_STACK_DEPTH"] = "3"
        d2, why2 = dl.current_depth()
        check("env 调高时取较大值", d2 == 3, why2)

        # 任务结束后台账失效，深度回落
        dl.finish_task("t-parent")
        os.environ["AGENT_STACK_DEPTH"] = "0"
        d3, why3 = dl.current_depth()
        check("任务结束后深度回落", d3 == 0, why3)
    finally:
        dl.LEDGER = old_ledger
        if old_env is None:
            os.environ.pop("AGENT_STACK_DEPTH", None)
        else:
            os.environ["AGENT_STACK_DEPTH"] = old_env
        shutil.rmtree(tmp, ignore_errors=True)

    check("自调用判定", dl.is_self_call("worker", "worker"))
    check("广播不算自调用", not dl.is_self_call("*", "*"))


def test_handoff() -> None:
    print("\n[10] 交接检查点（handoff）")
    try:
        hf = load("hf", STACK / "scripts" / "handoff.py")
    except Exception as exc:  # noqa: BLE001
        check("handoff 可导入", False, f"{type(exc).__name__}: {exc}")
        return
    check("handoff 可导入", True)

    tmp = Path(tempfile.mkdtemp())
    old_root = hf.ROOT
    try:
        hf.ROOT = tmp / "handoffs"
        # 造一个受管文件
        target = tmp / "demo.py"
        target.write_text("v1\n", encoding="utf-8")

        rc, msg = hf.save("t-1", {
            "original_goal": "把 demo.py 改成 v2",
            "current_state": "running",
            "next_action": "改内容并跑测试",
            "handoff_reason": "上下文满",
            "files": [str(target)],
        })
        check("能写检查点", rc == 0, msg)

        rc2, ck, drift = hf.load("t-1")
        missing = [k for k in hf.REQUIRED if k not in ck]
        check("12 个必填字段齐全", not missing, f"缺 {missing}")
        check("文件指纹已记录", ck["changed_files"][0]["sha256"] != "missing")
        check("刚写完没有漂移", rc2 == 0 and not drift, str(drift))

        # 规则 R7：记录后文件被改，load 必须报漂移
        target.write_text("v2\n", encoding="utf-8")
        rc3, _ck, drift2 = hf.load("t-1")
        check("文件被改后能发现漂移", rc3 == 4 and bool(drift2), str(drift2)[:80])

        # 规则 R6：验证证据要能落盘
        rcv, msgv = hf.record_verify("t-1", "pytest -q -> rc=0")
        rc4, ck2, _ = hf.load("t-1")
        check("验证证据已落盘", rcv == 0 and ck2.get("verify_evidence"), msgv)

        # 规则 R8：交接到达上限后必须被拒。**上限本身来自面板**
        # （`pipeline.max_handoffs`；原来是写死在源码里的 3→5）。
        # 断言只锁机制不锁数字：数字是可调的，把 5 写死在测试里，就会在
        # "放开"的那一刻变成假报警——而假报警会让回归门永远拦下真实改进。
        _cap = hf._max_handoffs()
        for _ in range(_cap - 1):
            hf.save("t-1", {"original_goal": "x", "files": []})
        rc5, msg5 = hf.save("t-1", {"original_goal": "x", "files": []})
        check(f"第 {_cap + 1} 次交接被拒（上限 {_cap} 由面板给出）",
              rc5 == 3 and "上限" in msg5, msg5[:60])

        # 记录不存在的文件要标 missing，不能假装成功
        rc6, msg6 = hf.save("t-2", {"original_goal": "y",
                                    "files": [str(tmp / "nope.py")]})
        rc7, ck3, _ = hf.load("t-2")
        check("不存在的文件标 missing",
              ck3["changed_files"][0]["sha256"] == "missing", msg6[:60])
    finally:
        hf.ROOT = old_root
        shutil.rmtree(tmp, ignore_errors=True)


def test_frozen() -> None:
    print("\n[11] 冻结区拦截（life.frozen_hit）")
    try:
        lf = load("lf2", STACK / "scripts" / "life.py")
    except Exception as exc:  # noqa: BLE001
        check("life 可导入", False, f"{type(exc).__name__}: {exc}")
        return

    def hit(dest):
        return bool(lf.frozen_hit([{"dest": dest}]))

    # 支点文件必须拦住
    check("recover.py 被拦（恢复路径 I11）", hit("scripts/recover.py"))
    check("actions.json 被拦（白名单=扩权面）", hit("config/actions.json"))
    check("frozen.json 被拦（清单自身）", hit("config/frozen.json"))
    check("test-core.py 被拦（回归基线本体）", hit("tests/test-core.py"))
    # 通配
    check("tests/invariants-*.py 通配生效", hit("tests/invariants-life.py"))
    check("带 ./ 前缀也拦得住", hit("./scripts/recover.py"))
    # **点开头的路径不能被吃掉**。
    # 2026-11-02 修掉的真实绕过：原来写的是 `.lstrip("./")`，而 lstrip 剥的是
    # 字符集合不是前缀 —— `./.git/hooks/pre-commit` → `git/hooks/pre-commit`，
    # 开头的点没了，冻结清单里的 `.git/hooks/**` 永远匹配不上。
    # 实测后果：规划出的任务就是写 `.git/hooks/pre-commit`，闸门放行，
    # 执行者在 worktree 里根本建不出这个文件，验证永远不过，白烧三轮返工。
    check(".git/hooks/* 被拦（点开头不能丢）", hit(".git/hooks/pre-commit"))
    check("./.git/hooks/* 也被拦", hit("./.git/hooks/pre-commit"))
    sys.path.insert(0, str(STACK / "src"))
    from agent_stack.flow import workspace as _WS
    check("workspace.frozen_hit 同样拦得住（两条线一个口径）",
          bool(_WS.frozen_hit([".git/hooks/pre-commit"])))
    check("workspace 也拦得住带 ./ 的写法",
          bool(_WS.frozen_hit(["./.git/hooks/pre-commit"])))
    # 正常可改路径不能误伤
    check("scripts/life.py 不拦", not hit("scripts/life.py"))
    check("docs/ 不拦", not hit("docs/OPS-CHEATSHEET.md"))
    check("空目标不拦", not lf.frozen_hit([]))
    # 验收要求的场景：构造一个"改 recover.py"的提案
    prop = {"targets": [{"artifact": "recover.py", "dest": "scripts/recover.py"}]}
    check("改 recover.py 的提案被判拦截", bool(lf.frozen_hit(prop["targets"])))


def test_state_machine() -> None:
    print("\n[1] 消息状态机（agent-bridge）")
    try:
        br = load("br", STACK / "scripts" / "agent-bridge.py")
    except Exception as exc:  # noqa: BLE001
        check("模块可导入", False, f"{type(exc).__name__}: {exc}")
        return
    check("模块可导入", True)

    now = time.time()
    check("新消息可执行", br._eligible({"state": "pending", "attempts": 0, "claimed_at": 0}, now)[0])
    check("已成功的不再执行",
          not br._eligible({"state": "succeeded", "attempts": 1, "claimed_at": 0}, now)[0])
    check("终态失败不再执行",
          not br._eligible({"state": "failed_terminal", "attempts": 3, "claimed_at": 0}, now)[0])
    check("正在执行中的不重复执行",
          not br._eligible({"state": "claimed", "attempts": 1,
                            "claimed_at": now - 10}, now)[0])
    # 崩溃恢复（老格式兜底）：没有 worker_pid 的老消息只能按时间判断，
    # 认领超过 CLAIM_TIMEOUT 才重新可执行。
    stale = now - br.CLAIM_TIMEOUT - 1
    ok, why = br._eligible({"state": "claimed", "attempts": 1, "claimed_at": stale}, now)
    check("认领超时且无 pid → 可恢复", ok and "没有 pid" in why, why)
    check("重试次数用尽后不再执行",
          not br._eligible({"state": "failed_retryable",
                            "attempts": br.MAX_ATTEMPTS, "claimed_at": 0}, now)[0])

    # ── 判活靠 pid，不靠时间 ────────────────────────────────
    # 这条是外部审查指出的真实漏洞：bridge 被 kill 时它 spawn 的
    # `hermes -z` 子进程可能变成孤儿继续跑；只按"认领超过 900 秒"判定，
    # 就会重新认领、同一条消息跑第二遍（每次一整轮 LLM）。
    ok, why = br._eligible({"state": "running", "attempts": 1,
                            "claimed_at": now - 99999,
                            "worker_pid": os.getpid()}, now)
    check("执行者进程仍存活时即使超时也不抢", not ok, why)

    # pid 一旦记下，就以进程为准：死了立刻可恢复，不必再等 CLAIM_TIMEOUT。
    ok, why = br._eligible({"state": "claimed", "attempts": 1,
                            "claimed_at": now - 10, "worker_pid": 999999}, now)
    check("进程已死立即恢复（不等超时）", ok and "退出" in why, why)

    ok, why = br._eligible({"state": "claimed", "attempts": 1,
                            "claimed_at": now - br.CLAIM_TIMEOUT - 1,
                            "worker_pid": 999999}, now)
    check("进程已死且超时才恢复", ok and "退出" in why, why)

    # 老格式（升级前写下的消息没有 worker_pid）必须仍然能按时间恢复，
    # 否则升级当天所有卡住的消息都会永久卡死。
    ok, why = br._eligible({"state": "claimed", "attempts": 1,
                            "claimed_at": now - br.CLAIM_TIMEOUT - 1}, now)
    check("无 worker_pid 的老消息仍可恢复", ok, why)

    # 状态写入：pending → claimed → succeeded
    tmp = Path(tempfile.mkdtemp()) / "m.json"
    tmp.write_text(json.dumps({"message_id": "x", "read": False}), encoding="utf-8")
    br._claim(tmp, "worker", 1)
    d = json.loads(tmp.read_text())
    check("认领写入 state/claimed_at/attempts",
          d["state"] == "claimed" and d["claimed_at"] > 0 and d["attempts"] == 1)
    br._finish(tmp, True, 1)
    check("问答成功后 state=answered，不算交付", json.loads(tmp.read_text())["state"] == "answered")

    # 失败分类
    tmp2 = Path(tempfile.mkdtemp()) / "m2.json"
    tmp2.write_text(json.dumps({"message_id": "y"}), encoding="utf-8")
    br._finish(tmp2, False, 1, "boom")
    check("首次失败 → failed_retryable", json.loads(tmp2.read_text())["state"] == "failed_retryable")
    br._finish(tmp2, False, br.MAX_ATTEMPTS, "boom")
    check("达上限 → failed_terminal", json.loads(tmp2.read_text())["state"] == "failed_terminal")

    # 旧格式兼容：read=true 且无 state，不能重跑历史任务
    tmp3 = Path(tempfile.mkdtemp()) / "m3.json"
    tmp3.write_text(json.dumps({"message_id": "z", "read": True}), encoding="utf-8")
    check("旧格式已读消息视为已完成", br._read_state(tmp3)["state"] == "succeeded")
    shutil.rmtree(tmp.parent, ignore_errors=True)


# ── 2. 风险分级 ───────────────────────────────────────────────
def test_risk() -> None:
    print("\n[2] 风险分级（life.classify_risk）")
    life = load("life", STACK / "scripts" / "life.py")

    def cls(*dests):
        return life.classify_risk({"targets": [{"artifact": "a", "dest": d} for d in dests]})

    check("docs/ → auto", cls("docs/x.md") == "auto")
    check("skills/ → auto", cls("skills/x/SKILL.md") == "auto")
    check("scripts/ → guarded", cls("scripts/x.py") == "guarded")
    check("hooks/ → guarded", cls("hooks/x.sh") == "guarded")
    check("systemd/ → guarded", cls("systemd/x.service") == "guarded")
    check("/etc/passwd → defer", cls("/etc/passwd") == "defer")
    check("空 targets → defer", life.classify_risk({"targets": []}) == "defer")
    # 混合：取最严格的
    check("docs+scripts → guarded", cls("docs/a.md", "scripts/b.py") == "guarded")
    check("docs+etc → defer", cls("docs/a.md", "/etc/x") == "defer")


# ── 3. 产物确定性校验 ─────────────────────────────────────────
def test_verify() -> None:
    print("\n[3] 产物校验（life.verify_artifacts）")
    life = load("life2", STACK / "scripts" / "life.py")
    # **必须写临时目录，不能写 life.ATTEMPTS 的真实位置**：verify_commands 跑在
    # bwrap 里（`--ro-bind / /`，只有 worktree 挂成可写），~/life 是只读的。
    # 写真实 attempts 会让本文件在沙箱里恒 rc=1 —— 而它正是每个任务的
    # verify_commands，于是"验证通过"永远不成立，自主任务无限返工。
    # 2026-10-31 实测：selfdev 因此空转 2 小时、烧掉 400 万 input token。
    tmp_root = Path(tempfile.mkdtemp(prefix="test-verify-"))
    life.ATTEMPTS = tmp_root / "attempts"
    aid = "_test_verify"
    art = life.ATTEMPTS / aid / "artifact"
    art.mkdir(parents=True, exist_ok=True)
    (art / "bad.py").write_text("def f(:\n pass\n", encoding="utf-8")
    (art / "ok.py").write_text("print(1)\n", encoding="utf-8")
    (art / "bad.json").write_text("{oops", encoding="utf-8")
    (art / "bin.dat").write_bytes(b"\x00\x01")
    (art / "empty.md").write_text("", encoding="utf-8")

    prop = {"targets": [
        {"artifact": "bad.py", "dest": "scripts/x.py"},
        {"artifact": "ok.py", "dest": "scripts/y.py"},
        {"artifact": "bad.json", "dest": "config/x.json"},
        {"artifact": "bin.dat", "dest": "docs/x.bin"},
        {"artifact": "empty.md", "dest": "docs/x.md"},
        {"artifact": "ok.py", "dest": "../../../etc/evil.py"},
    ]}
    ok, probs = life.verify_artifacts(prop, aid)
    text = " ".join(probs)
    check("整体不通过", not ok)
    check("拦 Python 语法错", "Python 语法错误" in text)
    check("拦 JSON 解析错", "解析失败" in text)
    check("拦二进制", "二进制" in text)
    check("拦空文件", "空文件" in text)
    check("拦路径穿越", "路径穿越" in text)
    shutil.rmtree(tmp_root, ignore_errors=True)


# ── 4. 模型分配与校验 ─────────────────────────────────────────
def test_allocator() -> None:
    print("\n[4] 模型分配（model-allocator）")
    al = load("al", STACK / "scripts" / "model-allocator.py")

    real = {"qwen3.8-27b", "gpt-oss-120b"}
    check("带前缀名可识别", al.model_ok("qwen/qwen3.8-27b", real))
    check("无前缀名可识别", al.model_ok("qwen3.8-27b", real))
    check("不存在的不通过", not al.model_ok("no-such-model", real))
    check("auto 档位直接通过", al.model_ok("auto:executor", real))
    check("拿不到列表时不阻断", al.model_ok("anything", set()))

    # **改模块常量，别动生产目录**：原来的写法会把
    # ~/.hermes/state/model-leases 整个 rmtree 再拷回来——沙箱里那是只读的
    # （测试恒 rc=1），沙箱外则可能删掉别的 agent 正在持有的租约。
    al.LEASES = Path(tempfile.mkdtemp(prefix="test-leases-"))
    # 可用性探测要打网络，测试里必须打桩——否则测试既慢又依赖上游状态，
    # 违背"确定性"原则（同一输入必须永远同一结果）。
    orig_healthy = al.healthy_model
    al.healthy_model = lambda m, **k: True
    try:
        a = al.alloc("code", "t-a", "user")
        b = al.alloc("code", "t-b", "agent")
        c = al.alloc("code", "t-c", "background")
        check("三个并发 agent 拿到不同模型", len({a, b, c}) >= 2, f"{a}/{b}/{c}")
        al.release("t-a"); al.release("t-b"); al.release("t-c")
        check("释放后租约清空", not al.active_leases())

        # 链上模型全部限流时，必须**不指定模型**（返回空），
        # 让 hermes 用 profile 默认模型——实测过一次三个模型全 429，
        # 而 profile 默认模型是好的，结果整条链一起失败、任务白跑。
        al.healthy_model = lambda m, **k: False
        empty = al.alloc("code", "t-d", "user")
        check("全不可用时返回空（降级到默认模型）", empty == "", repr(empty))
        al.release("t-d")
    finally:
        al.healthy_model = orig_healthy
        shutil.rmtree(al.LEASES, ignore_errors=True)


# ── 5. 检查点与恢复 ───────────────────────────────────────────
def test_checkpoint() -> None:
    print("\n[5] 检查点与恢复（checkpoint）")
    ck = load("ck", STACK / "scripts" / "checkpoint.py")
    # 同理：真跑一遍会在生产 ~/life/checkpoints 留下 selftest 目录，
    # 还会往 ~/.hermes/config.yaml 追加一行再 restore 回来。
    # 测试要证明的是"快照/校验/差异/还原"这套逻辑，不是去碰真配置。
    tmp_ck = Path(tempfile.mkdtemp(prefix="test-ck-"))
    fake_home = tmp_ck / ".hermes"
    (fake_home / "units").mkdir(parents=True)
    (fake_home / "config.yaml").write_text("gateway: {}\n", encoding="utf-8")
    (fake_home / "units" / "demo.service").write_text("[Service]\nExecStart=/bin/true\n",
                                                      encoding="utf-8")
    (fake_home / "profiles" / "worker").mkdir(parents=True)
    (fake_home / "profiles" / "worker" / "config.yaml").write_text("model: x\n",
                                                                  encoding="utf-8")
    # HERMES 也要指过去：_collect() 会扫 HERMES/profiles/*/config.yaml，
    # 不指的话 restore 会去写真的 profile 配置（沙箱里只读 → rc=1）。
    ck.HERMES = fake_home
    # STACK 指到本仓库根：_git() 要在可写的 .git 上跑（沙箱只把 worktree 挂可写）。
    ck.STACK = STACK
    ck.ROOT = tmp_ck / "checkpoints"
    ck.TARGETS = [fake_home / "config.yaml", fake_home / "units"]
    before = ck.create("selftest")
    d = ck.ROOT / before
    check("检查点目录已建", d.is_dir())
    check("清单存在", (d / "manifest.json").exists())
    m = json.loads((d / "manifest.json").read_text())
    check("文件数 > 0", len(m["files"]) > 0, str(len(m["files"])))
    check("记录了 git HEAD", bool(m["git"].get("head")))
    check("verify 通过", ck.verify(before))

    # 破坏一个受管文件，确认 diff 能发现、restore 能还原
    target = next((Path(f["path"]) for f in m["files"]
                   if Path(f["path"]).is_file() and ".hermes" in f["path"]), None)
    if target:
        orig = target.read_bytes()
        target.write_bytes(orig + b"\n# selftest-broken\n")
        import io, contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            ck.diff(before)
        check("diff 能发现改动", "受管文件改动 1" in buf.getvalue(), buf.getvalue()[:80])
        ck.restore(before)
        check("restore 还原字节一致", target.read_bytes() == orig)
    latest = ck.ROOT / "latest"
    if latest.is_symlink() and latest.resolve() == d:
        latest.unlink()
    shutil.rmtree(tmp_ck, ignore_errors=True)



# ── 6. 系统动作白名单 ─────────────────────────────────────────
def test_actions() -> None:
    print("\n[6] 系统动作白名单（action-exec）")
    ae = load("ae", STACK / "scripts" / "action-exec.py")
    rules = ae.load_rules()
    check("白名单表非空", len(rules) > 0, str(len(rules)))

    def ok(cmd):
        return ae.validate(cmd, rules)[0]

    check("允许重启本项目服务", ok("systemctl --user restart agent-dashboard"))
    check("拒绝重启任意服务", not ok("systemctl --user restart sshd"))
    check("拒绝未登记的命令", not ok("rm -rf /tmp/x"))
    check("拒绝 shell 元字符（分号）", not ok("systemctl --user restart agent-dashboard; rm -rf ~"))
    check("拒绝 shell 元字符（管道）", not ok("systemctl --user is-active x | sh"))
    check("拒绝命令替换", not ok("systemctl --user restart $(whoami)"))
    check("拒绝重定向", not ok("logrotate /etc/logrotate.conf > /etc/passwd"))
    check("允许 daemon-reload", ok("systemctl --user daemon-reload"))
    check("允许 logrotate 指定配置", ok("logrotate /etc/logrotate.conf"))
    check("拒绝 logrotate 任意配置", not ok("logrotate /tmp/evil.conf"))
    check("允许安装预批准包", ok("apt-get install -y bubblewrap"))
    check("拒绝安装任意包", not ok("apt-get install -y telnet"))
    check("允许重启本项目容器", ok("docker restart freellmapi"))
    check("拒绝重启任意容器", not ok("docker restart some-other-container"))
    check("journal 只接受固定上限", ok("journalctl --vacuum-size=100M")
          and not ok("journalctl --vacuum-size=999G"))

    # 计划级校验：缺验证命令要拒绝
    tmp = Path(tempfile.mkdtemp())
    pf = tmp / "plan.json"
    pf.write_text(json.dumps({"commands": ["systemctl --user daemon-reload"]}), encoding="utf-8")
    r = subprocess.run([sys.executable, str(STACK / "scripts" / "action-exec.py"),
                        str(pf), "--dry-run"], capture_output=True, text=True, timeout=60)
    out = json.loads(r.stdout or "{}")
    check("缺验证命令 → 拒绝", r.returncode != 0 and "验证命令" in out.get("reason", ""),
          out.get("reason", ""))

    # 白名单外的命令出现在计划里 → 整体拒绝
    pf2 = tmp / "plan2.json"
    pf2.write_text(json.dumps({
        "commands": ["systemctl --user daemon-reload"],
        "verify_commands": ["systemctl --user is-active hermes-gateway"],
        "rollback_commands": ["rm -rf /"],
    }), encoding="utf-8")
    r2 = subprocess.run([sys.executable, str(STACK / "scripts" / "action-exec.py"),
                         str(pf2), "--dry-run"], capture_output=True, text=True, timeout=60)
    check("回滚命令也要过白名单", r2.returncode != 0, (r2.stdout or "")[:80])

    # dry-run 不执行
    pf3 = tmp / "plan3.json"
    pf3.write_text(json.dumps({
        "commands": ["systemctl --user daemon-reload"],
        "verify_commands": ["systemctl --user is-active hermes-gateway"],
    }), encoding="utf-8")
    r3 = subprocess.run([sys.executable, str(STACK / "scripts" / "action-exec.py"),
                         str(pf3), "--dry-run"], capture_output=True, text=True, timeout=60)
    out3 = json.loads(r3.stdout or "{}")
    check("dry-run 只校验不执行", out3.get("dry_run") is True and "steps" not in out3)
    shutil.rmtree(tmp, ignore_errors=True)



# ── 7. 诊断归因与额度摊开 ─────────────────────────────────────
def test_diagnosis() -> None:
    print("\n[7] 诊断归因与额度摊开")

    # 7a. metrics 必须区分「实现失败」和「提议失败」
    mx = load("mx", STACK / "scripts" / "metrics.py")
    recs = [
        {"verdict": "error", "stage": "implement"},
        {"verdict": "error", "stage": "implement"},
        {"verdict": "error", "stage": "propose"},
        {"verdict": "reject"},
        {"verdict": "pass", "integrated": True},
    ]
    lm = mx.loop_metrics(recs)
    check("实现失败单独统计", abs(lm["implement_error_rate"] - 0.4) < 1e-6,
          str(lm["implement_error_rate"]))
    check("提议失败单独统计", abs(lm["propose_error_rate"] - 0.2) < 1e-6,
          str(lm["propose_error_rate"]))
    check("总失败率仍是两者之和", abs(lm["model_error_rate"] - 0.6) < 1e-6,
          str(lm["model_error_rate"]))
    # 老记录没有 stage：按实现失败算（历史上 error 全是实现阶段）
    old = mx.loop_metrics([{"verdict": "error"}, {"verdict": "reject"}])
    check("无 stage 的老记录归到实现失败",
          old["implement_error_rate"] == 0.5 and old["propose_error_rate"] == 0.0,
          str(old))

    # 7b. 按 finding id 退避：标题变了也要认出来
    lf = load("lf", STACK / "scripts" / "life.py")
    check("id 为空时不拦截", lf.finding_recently_tried("", 12) is False)
    # 造一条「刚试过」的记录，确认会被拦
    st = lf.load_state()
    backup = json.dumps(st, ensure_ascii=False)
    try:
        st.setdefault("attempts", []).append({
            "date": "x", "at": lf.now(), "attempt": "t", "finding": "implement-unreliable",
            "stage": "implement", "problem": "标题完全不同的写法", "verdict": "error",
        })
        lf.save_state(st)
        check("同 id 刚试过 → 拦截（不看标题）",
              lf.finding_recently_tried("implement-unreliable", 12) is True)
        check("别的 id 不受影响",
              lf.finding_recently_tried("some-other-id", 12) is False)
    finally:
        lf.save_state(json.loads(backup))

    # 7c. 额度摊开：早上不能把全天额度用光
    def allowed_at(cap: int, burst: int, hour: float) -> int:
        return min(cap, max(burst, int(cap * hour / 24)))
    check("09:00 时 12 次额度只放 4 次", allowed_at(12, 3, 9.0) == 4,
          str(allowed_at(12, 3, 9.0)))
    check("14:00 时放到 7 次", allowed_at(12, 3, 14.0) == 7, str(allowed_at(12, 3, 14.0)))
    check("23:00 时接近上限", allowed_at(12, 3, 23.0) == 11, str(allowed_at(12, 3, 23.0)))
    check("起步就有 burst 次（不会等到天亮）", allowed_at(12, 3, 0.5) == 3,
          str(allowed_at(12, 3, 0.5)))

    # 7d. 程序化 profile 的回退链不能有 auto:*（窗口太小，一失败就报 too long）
    ppc = load("ppc", STACK / "scripts" / "programmatic_profile_compression.py")
    cfg = {"fallback_providers": [
        {"provider": "llmhub", "model": "auto:executor", "base_url": "u", "api_key": "k"},
        {"provider": "g4f", "model": "default", "base_url": "g", "api_key": "none"},
    ]}
    changed, note = ppc.fix_fallbacks(cfg)
    models = [f.get("model") for f in cfg["fallback_providers"]]
    check("auto:* 被替换掉", changed and not any(str(m).startswith("auto:") for m in models),
          str(models))
    check("具体模型排在兜底前面", models and models[-1] == "default", str(models))
    ok2, _ = ppc.fix_fallbacks({"fallback_providers": [{"model": "openai/gpt-oss-120b"}]})
    check("已经干净时不重复改动", ok2 is False)

    # 7e. 审计必须知道目标文件是"新建"还是"覆盖"
    #     否则会把"基线里没有这个文件"当缺陷 → 任何新建文件的任务都被 reject
    kinds = lf.target_kinds({"targets": [
        {"dest": "docs/__definitely_not_exists__.md"},
        {"dest": "scripts/life.py"},
    ]})
    check("新文件标记为新建", "**新建文件**" in kinds[0], kinds[0])
    check("已存在文件标记为覆盖", "已存在" in kinds[1], kinds[1])
    src = (STACK / "scripts" / "life.py").read_text(encoding="utf-8")
    check("审计提示词里有「新建文件不算缺陷」的规则",
          "基线里当然没有它" in src and "不构成缺陷" in src)
    check("确定性检查结果会交给审计", "【确定性检查结果】" in src)

    # 7f. 预算重置：修复后不该被历史失败继续占额度
    from datetime import date
    today = date.today().isoformat()
    st2 = {"attempts": [
        {"date": today, "at": f"{today} 08:00:00", "verdict": "error"},
        {"date": today, "at": f"{today} 23:00:00", "verdict": "error"},
    ]}
    orig = lf.cfg
    try:
        lf.cfg = lambda: {"budget_reset_at": f"{today} 20:00:00"}
        check("重置点之前的尝试不计入", lf.attempts_today(st2) == 1,
              str(lf.attempts_today(st2)))
        lf.cfg = lambda: {"budget_reset_at": ""}
        check("没有重置点时全算", lf.attempts_today(st2) == 2,
              str(lf.attempts_today(st2)))
    finally:
        lf.cfg = orig

    # 7f1. 检查点 id 解析：不依赖 latest 符号链接
    # 用临时目录作 ROOT：本测试会由 canary 在真实 HOME 下跑，而“还没有任何
    # 检查点”（~/life/checkpoints 不存在）时 latest 本来就解析不出目录名，
    # 断言会随机器上是否跑过 checkpoint create 红/绿（2026-12-27 实测）。
    cp = load("cp", STACK / "scripts" / "checkpoint.py")
    _cp_old = cp.ROOT
    _cp_tmp = tempfile.TemporaryDirectory(prefix="test-core-cp-")
    cp.ROOT = Path(_cp_tmp.name)
    (cp.ROOT / "20260101-000000").mkdir()
    (cp.ROOT / "20260102-000000").mkdir()
    try:
        check("显式 id 原样返回",
              cp.resolve_id("20260101-000000") == "20260101-000000")
        check("latest 能解析成目录名", cp.resolve_id("latest") != "latest")
        check("空字符串也能解析", cp.resolve_id("") != "")
        cp.ROOT = Path(_cp_tmp.name) / "does-not-exist-yet"
        check("没有检查点目录时 resolve_id 返回空串而不是崩",
              cp.resolve_id("latest") == "")
    finally:
        cp.ROOT = _cp_old
        _cp_tmp.cleanup()

    # 7f1b. 程序化 profile 的 toolset 必须收窄（否则 413 / 无限重派）
    ppc2 = load("ppc2", STACK / "scripts" / "programmatic_profile_compression.py")
    cfg2 = {}
    ch, note = ppc2.fix_toolsets(cfg2)
    got = (cfg2.get("platform_toolsets") or {}).get("cli") or []
    check("空配置会写入精简 toolset", ch and len(got) == len(ppc2.LEAN_TOOLSETS), str(got))
    check("精简集里没有 browser/computer_use",
          "browser" not in got and "computer_use" not in got, str(got))
    ch2, _ = ppc2.fix_toolsets(cfg2)
    check("已经是精简集时不重复改", ch2 is False)

    # 7f2. 提案跑偏检测
    f = {"title": "docs 缺少常用命令速查", "evidence": "docs/ 里没有 OPS-CHEATSHEET.md"}
    check("同一题不算跑偏",
          lf.drifted({"problem": "缺少常用命令速查文档"}, f) is False)
    check("换题目判为跑偏",
          lf.drifted({"problem": "缺少用于同步用户配置的脚本"}, f) is True)
    check("空 problem 不误判", lf.drifted({"problem": ""}, f) is False)

    # 7g00. 目标路径的各种写法都要归一化，否则合法改动会被判越界
    for raw in ("docs/X.md", "agent-stack/docs/X.md",
                "~/agent-stack/docs/X.md", str(lf.STACK / "docs" / "X.md")):
        got = lf.rel_dest(raw)
        check(f"路径归一化 {raw}", got == "docs/X.md", got)
    check("穿越路径被拒", lf.resolve_dest("../etc/x") is None)
    check("仓库外绝对路径被拒", lf.resolve_dest("/etc/passwd") is None)
    check("agent-stack/ 前缀仍判 auto",
          lf.classify_risk({"targets": [{"dest": "agent-stack/docs/X.md"}]}) == "auto")
    check("scripts/ 仍判 guarded",
          lf.classify_risk({"targets": [{"dest": "scripts/x.py"}]}) == "guarded")

    # 7g0. 网关会把长模型 ID 截短，不能因此判"不存在"
    ma = load("ma", STACK / "scripts" / "model-allocator.py")
    fake_real = {"nemotron-3-ultra-550b", "qwen3.8-27b", "gpt-oss-120b"}
    check("截短名能被认出来",
          ma.model_ok("nvidia/nemotron-3-ultra-550b-a55b", fake_real) is True,
          "严格相等会把 nvidia 整个丢掉")
    check("带前缀的常规名也能认",
          ma.model_ok("qwen/qwen3.8-27b", fake_real) is True)
    check("真不存在的仍然拒绝",
          ma.model_ok("nvidia/does-not-exist-1234", fake_real) is False)
    check("短名不做前缀模糊匹配（防误判）",
          ma.model_ok("gpt", {"gpt-oss-120b"}) is False)

    # 7g. 文档不一致检测必须基于真实文件，而不是模型判断
    mm = lf.docs_mismatches()
    check("不一致检测返回列表", isinstance(mm, list), str(type(mm)))
    for f in mm:
        check(f"每条都带证据：{f['title'][:30]}", bool(f.get("evidence")),
              "evidence 为空")
        check("证据里有文件:行号", ":" in (f.get("evidence") or ""), f.get("evidence", "")[:40])
    # 造一个假文档，确认能被抓出来
    fake = STACK / "docs" / "__tmp_mismatch_test.md"
    try:
        fake.write_text("运行 `./bin/agent-stack definitely-not-a-subcommand` 即可。\n",
                        encoding="utf-8")
        # **必须把 life.STACK 指到本仓库根**：它默认是 ~/agent-stack，而在
        # worktree 里跑测试时那是另一棵树——假文档写进 worktree、扫描却去主仓库，
        # 永远抓不到（实测：主仓库 docs 干净 → 返回 0 条，用例必红）。
        _old_stack = lf.STACK
        lf.STACK = STACK
        try:
            found = lf.docs_mismatches()
        finally:
            lf.STACK = _old_stack
        hit = [x for x in found if "definitely-not-a-subcommand" in x["title"]]
        check("假的子命令能被抓出来", bool(hit), str(len(found)))
    finally:
        fake.unlink(missing_ok=True)


def test_docs_index() -> None:
    """文档索引必须与实际文件一致。

    为什么放进回归基线：2026-11-01 收敛前 docs/ 有 38 篇、20 篇无人引用、
    6 篇「架构说明」互相矛盾。没有人会主动发现「多了一篇没人读的文档」，
    所以让测试替人盯着——新增文档不更新索引就红。
    """
    print("\n[12] 文档索引一致性（docs/README.md）")
    import re as _re

    docs = STACK / "docs"
    idx = docs / "README.md"
    if not idx.is_file():
        check("docs/README.md 存在", False, "索引文件缺失")
        return
    check("docs/README.md 存在", True)

    text = idx.read_text(encoding="utf-8", errors="replace")
    files = sorted(p.name for p in docs.glob("*.md") if p.name != "README.md")

    missing = [f for f in files if f not in text]
    check(f"每篇文档都在索引里（共 {len(files)} 篇）", not missing,
          f"未收录：{', '.join(missing[:5])}" if missing else "")

    cited = set(_re.findall(r"\[`([A-Za-z0-9_.\-]+\.md)`\]", text))
    ghost = [c for c in sorted(cited) if not (docs / c).is_file()]
    check("索引里引用的文档都存在", not ghost,
          f"指向不存在：{', '.join(ghost[:5])}" if ghost else f"{len(cited)} 条引用")


def main() -> int:
    print("=" * 60)
    print("agent-stack 核心机制回归测试")
    print("=" * 60)
    test_state_machine()
    test_risk()
    test_verify()
    test_allocator()
    test_checkpoint()
    test_actions()
    test_diagnosis()
    test_gates()
    test_delegation()
    test_handoff()
    test_frozen()
    test_docs_index()
    print("\n" + "=" * 60)
    print(f"通过 {len(PASS)} / 失败 {len(FAIL)}")
    if FAIL:
        for f in FAIL:
            print(f"  ✗ {f}")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
