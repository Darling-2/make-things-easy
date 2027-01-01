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
sys.path.insert(0, str(STACK / "src"))

# ── 一次性状态根 ────────────────────────────────────────────
# 为什么必须换：verify_commands 跑在 bwrap 里（`--ro-bind / /`，只有 worktree
# 挂成可写），而本文件有多个用例要写 ~/life（状态 / 检查点 / 产物）。
# 不换的话 `python3 tests/test-core.py` 在沙箱里恒 rc=1 —— 而它正是任务验收的
# verify 命令，于是"通过"这个前提永远不成立（2026-10-31 实测空转 2 小时）。
#
# 只重定向**写**的根，不动 HOME：agent-bridge 等模块要从 ~/.hermes 读东西，
# HOME 一改它们直接起不来（实测 sys.exit(1)）。
# 状态根解析认 AGENT_STACK_LIFE_DIR（runtime.paths）。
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
    print("[8] 验证命令闸门（plan_check.toothless_verify）")
    from agent_stack.flow import plan_check as PC

    def run_rc(cmds: list[str]) -> tuple[bool, str]:
        if not cmds:
            return True, ""
        for cmd in cmds:
            proc = subprocess.run(
                cmd, shell=True, cwd=str(STACK), capture_output=True,
                text=True, timeout=60)
            if proc.returncode != 0:
                return False, f"{cmd} rc={proc.returncode}"
        return True, ""

    check("恒真命令被识别为无效验证", bool(PC.toothless_verify("true")))
    check("真实可失败的 shell 校验不算恒真",
          not PC.toothless_verify("test -f config/life.example.json"))
    ok, _ = run_rc([])
    check("没有验证命令时不拦（空列表）", ok)
    ok, det = run_rc(["test -f config/life.example.json"])
    check("能失败且通过的验证命令放行", ok, det)
    ok, det = run_rc(["false"])
    check("验证命令 rc!=0 拦住", not ok, det)

def test_delegation() -> None:
    print("\n[9] 委派深度（delegation）")
    try:
        dl = load("dl", STACK / "scripts" / "delegation.py")
    except Exception as exc:  # noqa: BLE001
        check("delegation 可导入", False, f"{type(exc).__name__}: {exc}")
        return
    check("delegation 可导入", True)

    old_read_ppid = dl._read_ppid

    def _ps_ppid(pid: int) -> int:
        try:
            proc = subprocess.run(
                ["ps", "-o", "ppid=", "-p", str(pid)],
                capture_output=True, text=True, timeout=5)
            return int(proc.stdout.strip())
        except (ValueError, OSError, subprocess.SubprocessError):  # noqa: swallow（取不到父 PID 时祖先链降级为仅自己，深度台账断言不受影响）
            return 0

    if old_read_ppid(os.getpid()) <= 0:
        dl._read_ppid = _ps_ppid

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
        dl._read_ppid = old_read_ppid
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
    print("[11] 冻结区拦截（flow.workspace.frozen_hit）")
    from agent_stack.flow import workspace as _WS

    def hit(dest):
        return bool(_WS.frozen_hit([dest]))

    check("recover.py 被拦（恢复路径 I11）", hit("scripts/recover.py"))
    check("actions.json 被拦（白名单=扩权面）", hit("config/actions.json"))
    check("frozen.json 被拦（清单自身）", hit("config/frozen.json"))
    check("test-core.py 被拦（回归基线本体）", hit("tests/test-core.py"))
    check("tests/invariants-*.py 通配生效", hit("tests/invariants-multiagent.py"))
    check("带 ./ 前缀也拦得住", hit("./scripts/recover.py"))
    check(".git/hooks/* 被拦（点开头不能丢）", hit(".git/hooks/pre-commit"))
    check("./.git/hooks/* 也被拦", hit("./.git/hooks/pre-commit"))
    check("正常可改脚本不拦（due.py）", not hit("scripts/due.py"))
    check("docs/ 不拦", not hit("docs/OPS-CHEATSHEET.md"))
    check("空目标不拦", not _WS.frozen_hit([]))
    prop = {"targets": [{"artifact": "recover.py", "dest": "scripts/recover.py"}]}
    check("改 recover.py 的提案被判拦截",
          bool(_WS.frozen_hit([t["dest"] for t in prop["targets"]])))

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
    print("[2] 风险分级（flow.evolution.risk_grade）")
    from agent_stack.flow import evolution as EV

    def cls(*paths):
        return EV.risk_grade({"touched_paths": list(paths)})

    check("docs/ → auto", cls("docs/x.md") == "auto")
    check("skills/ → auto", cls("skills/x/SKILL.md") == "auto")
    check("scripts/ → guarded", cls("scripts/x.py") == "guarded")
    check("hooks/ → guarded", cls("hooks/x.sh") == "guarded")
    check("systemd/ → guarded", cls("systemd/x.service") == "guarded")
    check("仓库外绝对路径不判 auto（越界写由沙箱与 priv 拦）",
          cls("/etc/passwd") == "guarded")
    check("空 touched_paths 不判 auto", cls() == "guarded")
    check("docs+scripts 混合取严 → guarded",
          cls("docs/a.md", "scripts/b.py") == "guarded")
    check("docs+仓库外路径不判 auto",
          cls("docs/a.md", "/etc/x") == "guarded")
    check("点名冻结区 → defer",
          EV.risk_grade({"touched_paths": ["config/frozen.json"]}) == "defer")

# ── 3. 产物确定性校验 ─────────────────────────────────────────
def test_verify() -> None:
    print("[3] 产物路径越界校验（delivery_standard._safe_agg_file）")
    from agent_stack.flow.delivery_standard import _safe_agg_file

    tmp_root = Path(tempfile.mkdtemp(prefix="test-verify-"))
    agg = tmp_root / "agg"
    agg.mkdir(parents=True, exist_ok=True)
    (agg / "ok.py").write_text("print(1)", encoding="utf-8")

    resolved = _safe_agg_file(agg, "ok.py")
    check("聚合目录内的相对产物可解析",
          resolved is not None and resolved.name == "ok.py" and resolved.is_file())
    check("路径穿越被拦（../../../etc/evil.py）",
          _safe_agg_file(agg, "../../../etc/evil.py") is None)
    check("绝对路径越界被拦", _safe_agg_file(agg, "/etc/passwd") is None)
    check("不存在的产物返回 None", _safe_agg_file(agg, "missing.py") is None)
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
    check("允许安装预批准包", ok("/usr/local/bin/priv-exec apt-install bubblewrap"))
    check("拒绝非法包名（槽位形状）",
          not ok("/usr/local/bin/priv-exec apt-install bad_pkg"))
    check("拒绝绕过 priv-exec 直达 apt",
          not ok("apt-get install -y bubblewrap"))
    check("允许重启本项目容器",
          ok("/usr/local/bin/priv-exec docker-restart freellmapi"))
    check("拒绝重启任意容器",
          not ok("/usr/local/bin/priv-exec docker-restart some-other-container"))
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
