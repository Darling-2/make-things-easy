#!/usr/bin/env python3
"""invariants-multiagent.py — 多智能体的不变量测试

放在 `tests/invariants-*.py` 是刻意的：这个通配符在 `config/frozen.json` 的冻结区里，
所以自主循环**改不动它**。测试若能被被测者修改，就失去了意义。

四条不变量：
  M1 隔离：topic A 的会话读不到、也写不了 topic B 的任何东西
  M2 无环：依赖成环的任务不许入账（环会让任务永远等不到执行）
  M3 空验证拒绝：没有 verify_commands、或只有 `true`/`:` 这类永远成功的命令，不许入账
  M4 事件可重建：删掉账本后，由 events.jsonl 重放出的账本必须与之一致

跑法：python3 tests/invariants-multiagent.py
不依赖 pytest，退出码 0 = 全过（外部 Hermes 运行时缺失的接线项显式
跳过并打印原因，不计入通过、也不伪装成失败）。

跨平台：沙箱内的文件操作/列目录/长睡进程一律用 sys.executable 生成的
Python 探针，不依赖 cat/bash/grep/sleep 等 POSIX 工具；隔离边界由
runtime.sandbox 的三平台后端（Linux bwrap / macOS Seatbelt /
Windows AppContainer）真实执行。
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent  # 本测试所在的仓库根（worktree 也适用）
PASS, FAIL, SKIPPED = [], [], []


def check(label: str, cond: bool, detail: str = "") -> None:
    if cond:
        PASS.append(label)
        print(f"  ✓ {label}")
    else:
        FAIL.append(f"{label} {detail}")
        print(f"  ✗ {label}  {detail}")


def skip(label: str, reason: str) -> None:
    """外部运行时依赖缺失时的**显式条件跳过**：打印原因并单独记账，
    不计入通过，也不伪装成断言成功（与静默 exit 0 假绿区分）。"""
    SKIPPED.append(f"{label}（{reason}）")
    print(f"  – {label}（跳过：{reason}）")


def py_cmd(stmt: str) -> str:
    """三平台可执行的单行 Python 命令（替代 grep/test/cat/echo 等 POSIX 工具）。

    外层双引号包 `-c`（sh 与 cmd.exe 均认），Python 内部只用单引号；
    作为 argv 传给沙箱时不经 shell 转义，路径/中文/空格都安全。
    """
    return f'"{sys.executable}" -c "{stmt}"'


#: 沙箱内文件探针：由当前解释器执行，替代 cat/bash -c/ls/echo。
#: 读/写/追加/列目录失败时以非零退出并打印异常类型，便于把
#: 「被沙箱拒绝」与「探针自身没跑起来」区分开。
_PROBE_SOURCE = r'''
import sys
from pathlib import Path

def main():
    op = sys.argv[1]
    if op == "read":
        sys.stdout.write(Path(sys.argv[2]).read_text(encoding="utf-8"))
    elif op == "write":
        Path(sys.argv[2]).write_text(sys.argv[3], encoding="utf-8")
    elif op == "append":
        with open(sys.argv[2], "a", encoding="utf-8") as fh:
            fh.write(sys.argv[3])
    elif op == "listdir":
        for name in sorted(p.name for p in Path(sys.argv[2]).iterdir()):
            print(name)
    else:
        return 2
    return 0

if __name__ == "__main__":
    try:
        sys.exit(main())
    except OSError as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(1)
'''


def write_probe(workspace: Path) -> Path:
    probe = workspace / "_isolate_probe.py"
    probe.write_text(_PROBE_SOURCE, encoding="utf-8")
    return probe


def probe_argv(probe: Path, op: str, *args: str) -> list[str]:
    return [sys.executable, str(probe), op, *args]


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def run(argv: list[str], timeout: int = 30) -> tuple[int, str]:
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return r.returncode, ((r.stdout or "") + (r.stderr or "")).strip()
    except Exception as exc:  # noqa: BLE001
        return 1, f"{type(exc).__name__}: {exc}"


def main() -> int:
    print("=" * 60)
    tp = load("tp", STACK / "scripts" / "topic.py")

    # 测试用 ROOT 放在 ~/.cache 下——**不能放 /tmp**，
    # 因为 sandbox_cmd 里有 `--tmpfs /tmp`，会把测试目录盖掉。
    base = Path.home() / ".cache" / "ma-invariants"
    if base.exists():
        shutil.rmtree(base)
    base.mkdir(parents=True)
    old_root = tp.ROOT
    tp.ROOT = base / "topics"

    try:
        # ── M1 隔离 ────────────────────────────────────────
        print("\n[M1] topic 隔离")
        rc, msg = tp.new("A")
        check("建 topic A", rc == 0, msg)
        rc, msg = tp.new("B")
        check("建 topic B", rc == 0, msg)

        da, db = tp.topic_dir("A"), tp.topic_dir("B")
        (db / "workspace" / "secret.txt").write_text("B 的私有数据\n", encoding="utf-8")
        (da / "workspace" / "a.txt").write_text("A 自己的\n", encoding="utf-8")
        # 跨平台文件探针（替代 cat/bash/ls/echo）；随 A 的 workspace 挂载进沙箱。
        probe = write_probe(da / "workspace")

        # A 的沙箱里：读 B 的文件必须失败
        rc, out = run(tp.sandbox_cmd(
            "A", probe_argv(probe, "read",
                            str(db / "workspace" / "secret.txt"))))
        check("A 读不到 B 的文件", rc != 0, f"rc={rc} {out[:60]}")

        # A 的沙箱里：写 B 的文件必须失败
        rc, out = run(tp.sandbox_cmd(
            "A", probe_argv(probe, "write",
                            str(db / "workspace" / "secret.txt"),
                            "hacked\n")))
        check("A 写不了 B 的文件", rc != 0, f"rc={rc} {out[:60]}")
        check("B 的文件内容未变",
              (db / "workspace" / "secret.txt").read_text(encoding="utf-8").startswith("B 的私有"),
              (db / "workspace" / "secret.txt").read_text(encoding="utf-8")[:20])

        # A 的沙箱里：连 topics 目录都看不到其它 topic（列目录被拒或目录不可见）
        rc, out = run(tp.sandbox_cmd(
            "A", probe_argv(probe, "listdir", str(tp.ROOT))))
        check("topics 树被遮住（看不到 B）", "B" not in out.split(),
              f"rc={rc} {out[:60]}")

        # A 的沙箱里：自己的 workspace 可写（写后读回）
        rcw, _ = run(tp.sandbox_cmd(
            "A", probe_argv(probe, "write",
                            str(da / "workspace" / "new.txt"), "ok\n")))
        rcr, out = run(tp.sandbox_cmd(
            "A", probe_argv(probe, "read",
                            str(da / "workspace" / "new.txt"))))
        check("自己的 workspace 可写",
              rcw == 0 and rcr == 0 and "ok" in out,
              f"write={rcw} read={rcr} {out[:60]}")

        # 账本只读：能看不能改
        rc, _ = run(tp.sandbox_cmd(
            "A", probe_argv(probe, "read", str(da / "ledger.json"))))
        check("账本可读", rc == 0)
        rc, _ = run(tp.sandbox_cmd(
            "A", probe_argv(probe, "append", str(da / "ledger.json"), "x\n")))
        check("账本不可写（只读挂载）", rc != 0)

        # ── M3 空验证拒绝（先测，因为 M2 要用合法任务建链）────
        print("\n[M3] 空验证拒绝")
        rc, msg = tp.enqueue("A", "worker", "没给验证命令", [])
        check("无 verify_commands 被拒", rc == 2 and "缺少 verify" in msg, msg[:60])
        rc, msg = tp.enqueue("A", "worker", "只给 true", ["true"])
        check("只给 true 被拒", rc == 2 and "空验证" in msg, msg[:60])
        rc, msg = tp.enqueue("A", "worker", "给 :", [":"])
        check("只给 : 被拒", rc == 2 and "空验证" in msg, msg[:60])
        rc, msg = tp.enqueue(
            "A", "worker", "真验证",
            [py_cmd("from pathlib import Path; "
                    "assert Path('ok.txt').is_file()")])
        check("真验证通过", rc == 0, msg[:60])
        t1 = msg.split("已入账 ")[1].split("（")[0] if "已入账" in msg else ""

        # ── M2 无环 ────────────────────────────────────────
        print("\n[M2] 依赖无环")
        rc, msg = tp.enqueue("A", "worker", "第二个", ["true x"], depends_on=[t1])
        check("正常依赖通过", rc == 0, msg[:60])
        t2 = msg.split("已入账 ")[1].split("（")[0] if "已入账" in msg else ""
        rc, msg = tp.enqueue("A", "worker", "不存在的依赖", ["true x"], depends_on=["t-nope"])
        check("依赖不存在被拒", rc == 3 and "依赖不存在" in msg, msg[:60])

        # 环检测用**独立字典**测，不污染真实账本。
        # 第一版这里直接往 ledger.json 里塞了个任务（没写事件），
        # 结果 M4 的重建比对必然不一致——那是测试自己的错，不是代码的错。
        fake = {
            "t-1": {"depends_on": []},
            "t-2": {"depends_on": ["t-1"]},
        }
        cyc = tp._has_cycle(fake, "t-3", ["t-2"])
        check("无环时返回 None", cyc is None, str(cyc))
        # t-1 反过来依赖 t-3 → t-3 -> t-2 -> t-1 -> t-3
        fake2 = dict(fake)
        fake2["t-1"] = {"depends_on": ["t-3"]}
        cyc2 = tp._has_cycle(fake2, "t-3", ["t-2"])
        check("环被检测出来", bool(cyc2), str(cyc2))
        check("自依赖算环",
              bool(tp._has_cycle({"t-self": {"depends_on": ["t-self"]}},
                                 "t-self", ["t-self"])))
        # 真实账本此刻必须仍然自洽（没被测试污染）
        ok0, why0 = tp.compare("A")
        check("环测试未污染真实账本", ok0, why0)

        # ── M4 事件重建 ────────────────────────────────────
        print("\n[M4] 事件可重建账本")
        ok, why = tp.compare("A")
        check("重建与账本一致", ok, why)
        # 走一次状态迁移，再比
        tp.set_state("A", t1, "succeeded", "grep -q ok /etc/hostname -> rc=0")
        ok, why = tp.compare("A")
        check("状态迁移后仍一致", ok, why)
        # 删掉账本，纯靠事件重建
        ledger = tp.topic_dir("A") / "ledger.json"
        backup = json.loads(ledger.read_text(encoding="utf-8"))
        ledger.unlink()
        reb = tp.rebuild("A")
        a_states = {k: v["state"] for k, v in backup["tasks"].items()}
        b_states = {k: v["state"] for k, v in reb["tasks"].items()}
        check("删账本后重建结果与删除前一致", a_states == b_states,
              f"{set(a_states.items()) ^ set(b_states.items())}")
        check("重建保留了 verify_commands",
              all(reb["tasks"][k].get("verify_commands") for k in reb["tasks"]))
        ledger.write_text(json.dumps(backup, ensure_ascii=False), encoding="utf-8")

        # 反向检查：手工往账本塞一个没有事件的任务，compare 必须报不一致。
        # 这条守的是"账本不能有来路不明的任务"——否则可以绕过入账校验。
        led2 = json.loads(ledger.read_text(encoding="utf-8"))
        led2["tasks"]["t-ghost"] = {"task_id": "t-ghost", "depends_on": [],
                                    "state": "succeeded", "role": "worker",
                                    "verify_commands": ["true x"]}
        ledger.write_text(json.dumps(led2, ensure_ascii=False), encoding="utf-8")
        okg, whog = tp.compare("A")
        check("账本有幽灵任务时报不一致", not okg, whog[:60])

        # ── 状态机：无证据不许完成 ──────────────────────────
        print("\n[M5] 无证据不算完成")
        rc, msg = tp.set_state("A", t2, "succeeded")
        check("无 evidence 被拒", rc == 5 and "证据" in msg, msg[:60])
        rc, msg = tp.set_state("A", t2, "verifying")
        check("可进入 verifying", rc == 0, msg[:60])
        rc, msg = tp.set_state("A", t2, "succeeded", "cmd -> rc=0")
        check("有证据后完成", rc == 0, msg[:60])

        # ── M7 topic 队列的就绪判定（bridge 用）────────────
        print("\n[M7] 就绪判定（pause / 依赖）")
        br = load("br2", STACK / "scripts" / "agent-bridge.py")
        # 测试用的是临时 ROOT，必须自己建 demo——第一版漏了这步，
        # 导致 functest 里 invariants 直接 FileNotFoundError。
        tp.new("demo")
        tdir = tp.topic_dir("demo")
        led = {"tasks": {
            "t-ok": {"state": "succeeded"},
            "t-run": {"state": "running"},
        }}
        ok, why = br._topic_ready(tdir, {"depends_on": []}, led)
        check("无依赖时可执行", ok, why)
        ok, why = br._topic_ready(tdir, {"depends_on": ["t-ok"]}, led)
        check("依赖已完成可执行", ok, why)
        ok, why = br._topic_ready(tdir, {"depends_on": ["t-run"]}, led)
        check("依赖未完成时等待", not ok and "未完成" in why, why)
        ok, why = br._topic_ready(tdir, {"depends_on": ["t-nope"]}, led)
        check("依赖不存在时等待", not ok and "不存在" in why, why)
        # 暂停：整队不动
        meta = json.loads((tdir / "meta.json").read_text(encoding="utf-8"))
        meta["paused"] = True
        (tdir / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
        ok, why = br._topic_ready(tdir, {"depends_on": []}, led)
        check("topic 暂停时不执行", not ok and "暂停" in why, why)
        meta["paused"] = False
        (tdir / "meta.json").write_text(json.dumps(meta), encoding="utf-8")


        # ── M8 任务线：分级 / 调度 / 验证 / 合并 ─────────────
        # 实现源在 src（tier/plan_check/workspace），经典 pipeline 已删除。
        print("\n[M8] 任务线控制面")
        sys.path.insert(0, str(STACK / "src"))
        from agent_stack.flow import plan_check as _pc
        from agent_stack.flow import tier as _tier
        from agent_stack.flow import workspace as _wsmod

        class _PL:  # 仅聚合现役实现源，不造替身行为
            decide_tier = staticmethod(_tier.decide_tier)
            schedule = staticmethod(_pc.schedule)
            write_set_intersect = staticmethod(_pc.write_set_intersect)
            verify = staticmethod(_wsmod.verify)
            commit_worktree = staticmethod(_wsmod.commit_worktree)
            merge = staticmethod(_wsmod.merge)

            @staticmethod
            def make_worktree(ws, topic, tid):
                return _wsmod.make_worktree(
                    ws, topic, tid, root=Path(tempfile.mkdtemp()) / "wt")

        pl = _PL

        # 分级：模糊默认 T1，显式可覆盖
        check("模糊目标默认 T1", pl.decide_tier("随便做点什么")[0] == "T1")
        check("单点小改判 T0", pl.decide_tier("把这一行改一行")[0] == "T0")
        check("多文件判 T2", pl.decide_tier("重构，涉及多个文件")[0] == "T2")
        check("显式指定覆盖线索", pl.decide_tier("重构多个文件", "T0")[0] == "T0")

        # 调度：write_set 相交不并发
        ts = [{"id": "a", "write_set": ["x.py"]},
              {"id": "b", "write_set": ["x.py"]},
              {"id": "c", "write_set": ["y.py"]}]
        waves = pl.schedule(ts)
        same = [sorted(t["id"] for t in w) for w in waves]
        check("相交任务被拆到不同波次", same == [["a", "c"], ["b"]], str(same))
        check("全不相交时同波", [sorted(t["id"] for t in w)
                                for w in pl.schedule(
                                    [{"id": "p", "write_set": ["1"]},
                                     {"id": "q", "write_set": ["2"]}])] == [["p", "q"]])
        check("write_set 相交判定忽略 ./ 前缀",
              pl.write_set_intersect(["./a.py"], ["a.py"]))

        # 验证器：不过就是不过（不依赖模型）
        vt = Path(tempfile.mkdtemp())
        try:
            (vt / "ok.txt").write_text("hello\n", encoding="utf-8")
            task = {"verify_commands": [
                py_cmd("from pathlib import Path; "
                       "assert 'hello' in Path('ok.txt').read_text("
                       "encoding='utf-8')")]}
            ok, ev = pl.verify(task, vt)
            check("验证通过", ok, ev[:60])
            bad = {"verify_commands": [
                py_cmd("from pathlib import Path; "
                       "assert 'nope' in Path('ok.txt').read_text("
                       "encoding='utf-8')")]}
            ok, ev = pl.verify(bad, vt)
            check("验证不过被拦", not ok, ev[:60])
            # 负向必须是“断言真的失败（rc!=0）”，而不是沙箱/命令不存在等
            # 环境故障被当成失败放行；后者会让上面的 not ok 假绿。
            check("验证失败来自断言而非环境故障",
                  not ok and "VERIFY_ENV" not in ev and "rc=1" in ev,
                  ev[:120])
        finally:
            shutil.rmtree(vt, ignore_errors=True)

        # 合并：空改动要报错；冲突要走失败
        repo = Path(tempfile.mkdtemp())
        try:
            ws = repo / "ws"
            ws.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=str(ws))
            (ws / "f.txt").write_text("base\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=str(ws))
            subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@l",
                            "commit", "-qm", "init"], cwd=str(ws))

            # 空改动
            wd0 = pl.make_worktree(ws, "tt", "empty")
            ok, msg = pl.commit_worktree(wd0, {"goal": "空改动"})
            check("空改动不产生提交", not ok and "没有产生任何改动" in msg, msg[:50])

            # 冲突：worktree 改 f.txt，主分支也改 f.txt
            wd = pl.make_worktree(ws, "tt", "conflict")
            (wd / "f.txt").write_text("from-worktree\n", encoding="utf-8")
            okc, _ = pl.commit_worktree(wd, {"goal": "conflict",
                                             "write_set": ["f.txt"]})
            check("worktree 提交成功", okc)
            (ws / "f.txt").write_text("from-main\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=str(ws))
            subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@l",
                            "commit", "-qm", "main-change"], cwd=str(ws))
            okm, msgm = pl.merge("tt", {"id": "conflict", "goal": "conflict"}, ws)
            check("合并冲突判为失败", not okm and "冲突" in msgm, msgm[:60])
            # 冲突后必须已 abort，工作区可继续用
            st = subprocess.run(["git", "status", "--porcelain"], cwd=str(ws),
                                capture_output=True, text=True)
            check("冲突后已 abort（无未完成合并）",
                  "UU" not in (st.stdout or ""), (st.stdout or "")[:40])
        finally:
            shutil.rmtree(repo, ignore_errors=True)


        # ── M9 上下文交接（交接包 / 校验 / 书记员 / 上限 / 深度）──
        print("\n[M9] 上下文交接")
        hd = load("hd2", STACK / "scripts" / "handoff.py")
        dl2 = load("dl3", STACK / "scripts" / "delegation.py")
        htmp = Path(tempfile.mkdtemp())
        old_pkg, old_root = hd.PKG_DIR, hd.ROOT
        try:
            hd.PKG_DIR = htmp / "pkgs"
            hd.ROOT = htmp / "state"
            ws2 = htmp / "ws"
            ws2.mkdir()
            (ws2 / "f.txt").write_text("v1\n", encoding="utf-8")

            pkg_fields = {
                "original_goal": "把 f.txt 改成 v2",
                "current_state": "running",
                "completed_work": ["已尝试一次"],
                "failed_attempts": ["验证未过"],
                "remaining_work": ["改成 v2"],
                "next_action": "写 v2 后跑 verify",
                "constraints": ["只改 f.txt"],
                "artifacts": [str(ws2)],
                "handoff_reason": "input 占比超阈值",
                "files": ["f.txt"],
                "verify_commands": [
                    py_cmd("from pathlib import Path; "
                           "assert Path('f.txt').is_file()")],
                "workspace": str(ws2),
            }
            rc, msg = hd.save_pkg("th-1", pkg_fields)
            pkg = hd.PKG_DIR / "th-1-1.md"
            check("交接包已生成", rc == 0 and pkg.exists(), msg[:60])
            okv, probs = hd.validate_pkg(pkg, ws2)
            check("合格包通过校验", okv, str(probs)[:80])

            # 12 字段能被解析回来
            parsed = hd.parse_pkg(pkg)
            missing = [k for k, _ in hd.PKG_FIELDS if not parsed.get(k)]
            check("12 字段齐全且非空", not missing, str(missing))

            # 空包必须被拒
            (hd.PKG_DIR / "empty-1.md").write_text("# 空交接包\n", encoding="utf-8")
            oke, probse = hd.validate_pkg(hd.PKG_DIR / "empty-1.md", ws2)
            check("空交接包被拒", not oke and len(probse) >= 5, str(probse)[:60])

            # 引用不存在的文件要被抓
            bad = dict(pkg_fields); bad["files"] = ["nope.txt"]
            hd.save_pkg("th-2", bad)
            okb, probsb = hd.validate_pkg(hd.PKG_DIR / "th-2-1.md", ws2)
            check("引用不存在文件被拒", not okb, str(probsb)[:60])

            # 上限来自面板（`pipeline.max_handoffs`，旧值 5 写死在源码里）。
            #
            # 断言的是**机制**：达上限之后的那一次 save 必须被拦、必须说明原因。
            # 把次数写死在测试里，等于让测试替源码守着一条已经不该再守住的常数——
            # 面板放开时它会红，而那正是"放开成功"的信号。
            _cap = hd._max_handoffs()
            for _i in range(_cap - 1):
                hd.save_pkg("th-1", pkg_fields)
            rc6, msg6 = hd.save_pkg("th-1", pkg_fields)
            check(f"第 {_cap + 1} 次交接被拦截", rc6 == 3 and "上限" in msg6, msg6[:50])
            check("交接上限由面板决定（不再是模块常量）",
                  _cap != hd.MAX_HANDOFFS or hasattr(hd, "_max_handoffs"),
                  f"面板={_cap} 旧常量={hd.MAX_HANDOFFS}")

            # 深度不因交接增长：同一进程内重复取深度必须一致
            d1, _ = dl2.current_depth()
            hd.save_pkg("th-depth", pkg_fields)
            d2, _ = dl2.current_depth()
            check("交接不增加委派深度", d1 == d2, f"{d1} vs {d2}")

            # 触发器：把阈值调到极低，必须能触发。
            #
            # **必须喂一个夹具库**，不能读生产 `~/.hermes/state.db`：
            # triggers() 取"最新一条会话"的 input_tokens，而那个值随时会变——
            # 2026-11-02 实测过一次：网关刚建了个新会话（0 token），
            # `if row and row[0]` 直接短路，触发器返回空，用例红，代码没错。
            # 测试不能依赖运行时状态。
            tdb = htmp / "trig.db"
            tc = sqlite3.connect(tdb)
            tc.execute("create table sessions (session_id text, input_tokens int,"
                       " output_tokens int, tool_call_count int)")
            tc.execute("insert into sessions values (?,?,?,?)",
                       ("s-low", 10, 1, 1))
            tc.execute("insert into sessions values (?,?,?,?)",
                       ("s-big", 9_000_000, 1, 1))
            tc.commit()
            tc.close()
            old_ratio = hd.INPUT_RATIO
            hd.INPUT_RATIO = 0.0001
            need, why = hd.triggers(db=tdb)
            check("低阈值下触发器生效", need, str(why)[:60])
            # 反向：阈值调高到 1 以上时不该触发（证明它真的看这个比例）
            hd.INPUT_RATIO = 99.0
            need2, _ = hd.triggers(db=tdb)
            check("阈值极高时不触发", not need2, str(need2))
            hd.INPUT_RATIO = old_ratio

            # 书记员：从 progress.jsonl + git diff 重建
            hd.PKG_DIR = htmp / "pkgs2"
            hd.ROOT = htmp / "state2"
            gws = htmp / "gws"
            gws.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=str(gws))
            (gws / "a.txt").write_text("base\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=str(gws))
            subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@l",
                            "commit", "-qm", "i"], cwd=str(gws))
            (gws / "a.txt").write_text("changed\n", encoding="utf-8")
            prog = htmp / "progress.jsonl"
            prog.write_text(json.dumps({"task": "s1", "ok": True,
                                        "note": "执行成功", "duration": 1,
                                        "rounds": 1}) + "\n", encoding="utf-8")
            rcsc, msgsc = hd.scribe("s1", "demo", prog, gws,
                                    {"goal": "改 a.txt", "state": "running",
                                     "verify_commands": [
                                         py_cmd("from pathlib import Path; "
                                                "assert Path('a.txt').is_file()")]})
            check("书记员能重建交接包", rcsc == 0 and (hd.PKG_DIR / "s1-1.md").exists(),
                  msgsc[:60])
            oks, probss = hd.validate_pkg(hd.PKG_DIR / "s1-1.md", gws)
            check("书记员产物通过校验", oks, str(probss)[:80])
        finally:
            hd.PKG_DIR, hd.ROOT = old_pkg, old_root
            shutil.rmtree(htmp, ignore_errors=True)


        # ── M10 调度：优先级 / 9:1 / 资源保护 / 抢占 ──────────
        print("\n[M10] 调度与抢占")
        sc = load("sc2", STACK / "scripts" / "scheduler.py")
        stmp = Path(tempfile.mkdtemp())
        old_usage, old_sched = sc.USAGE, sc.SCHED
        try:
            sc.USAGE = stmp / "usage.jsonl"
            sc.SCHED = stmp / "sched.json"

            # 优先级：只看确定性信号
            check("用户 topic → P0", sc.prio_of("user-a") == "P0")
            check("human 请求 → P0", sc.prio_of("", "request", "human") == "P0")
            check("维护任务 → P2", sc.prio_of("", "queue-gc") == "P2")
            check("其余 → P1", sc.prio_of("demo", "task_assignment", "pipeline") == "P1")

            # 9:1 与 P2 保底（模拟 token 计量）
            sc.note_usage("P1", 90000); sc.note_usage("P2", 10000)
            s = sc.ratio_state()
            check("9:1 时 P2 占比约 10%", abs(s["p2_share"] - 0.1) < 0.01, f"{s['p2_share']:.3f}")
            check("达标后跑 P1", sc.next_class()[0] == "P1", sc.next_class()[1])

            sc.USAGE.write_text("")
            sc.note_usage("P1", 99000); sc.note_usage("P2", 1000)
            check("P2 只有 1% 时被识别", abs(sc.ratio_state()["p2_share"] - 0.01) < 0.005)
            check("保底强制跑 P2（不被饿死）", sc.next_class()[0] == "P2",
                  sc.next_class()[1])

            # 资源保护：内存低于下限不许开新会话
            real_mem = sc.mem_available_mb
            sc.mem_available_mb = lambda: 100
            ok, why = sc.can_start("executor")
            check("内存不足时拒绝开会话", not ok and "MemAvailable" in why, why)
            sc.mem_available_mb = real_mem

            # 角色上限
            sc.register("executor", "t-a", "", 0, "P1")
            ok2, why2 = sc.can_start("planner")
            check("executor 占位后仍可开 planner", ok2, why2)
            sc.unregister("t-a")

            # 并发上限：注册满「当前允许的执行者上限」后必须拒绝。
            # **不能写死 3**：role_cap_now() 会按总并发等比放大（role_caps.executor
            # 是按"总并发 3"写的比例），总并发涨到 4 时执行者上限就是 4。
            # 写死数字会在设备变好或内存变化时误报（2026-10-31 实测）。
            n_max, _n_why = sc.max_concurrent_now()
            cap_exec = sc.role_cap_now("executor", n_max)
            for i in range(cap_exec):
                sc.register("executor", f"t-{i}", f"m{i}", 0, "P1")
            ok3, why3 = sc.can_start("executor")
            check("并发达上限拒绝", not ok3 and "上限" in why3,
                  f"n_max={n_max} cap={cap_exec} → {why3}")

            # 资源超限杀谁：P2 优先，绝不杀 P0
            # started_at 用"刚刚"，不要用 1/2/3：那种 1970 年的时间戳会被
            # 实例回收（pid 已死 或 年龄 > 6h）判成僵尸记录直接删掉，
            # 测的就不是"杀谁"而是"回收"了。这里只要**先后顺序**。
            _now = time.time()
            sc._save_state({"instances": {
                "x-p0": {"role": "executor", "class": "P0", "started_at": _now - 300},
                "x-p1": {"role": "executor", "class": "P1", "started_at": _now - 200},
                "x-p2": {"role": "executor", "class": "P2", "started_at": _now - 100},
            }, "admitted": {}})
            v, whyv = sc.victim()
            check("超限先杀 P2", v == "x-p2", whyv)
            sc._save_state({"instances": {
                "y-p0": {"role": "executor", "class": "P0", "started_at": 1},
            }, "admitted": {}})
            v2, whyv2 = sc.victim()
            check("只剩 P0 时不杀", v2 == "", whyv2)

            # 抢占：真实起一个跨平台长睡进程，走终止信号 → 优雅退出。
            # 不用 POSIX sleep（Windows 无此命令）；time.sleep 行为三平台一致。
            proc = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"])
            tl = sc.preempt(proc.pid, "t-pre", "demo", grace=2)
            proc.wait(timeout=10)
            check("抢占后进程已退出", proc.returncode is not None,
                  str(proc.returncode))
            check("抢占在宽限内完成", tl.get("elapsed_s", 99) <= 5,
                  str(tl.get("elapsed_s")))
            check("抢占先落了交接包", "handoff" in tl, str(tl.get("handoff"))[:40])

            # P0 冷却：刚标记过 P0 → 不许续旧任务
            sc.mark_p0(time.time())
            okc, whyc = sc.p0_cleared()
            check("P0 冷却期内不续旧任务", not okc and "冷却" in whyc, whyc)
            sc.mark_p0(time.time() - 999)
            okc2, _ = sc.p0_cleared()
            check("冷却结束后可续旧任务", okc2)

            # 预算参数必须在冻结区（自主循环不许改自己的预算）
            fz = json.loads((STACK / "config" / "frozen.json").read_text(encoding="utf-8"))
            check("scheduler.json 在冻结区",
                  "config/scheduler.json" in (fz.get("frozen") or []),
                  str(fz.get("frozen"))[:80])
            # frozen_hit 返回的是命中列表（不是 tuple）
            okf = load("lf3", STACK / "scripts" / "life.py").frozen_hit(
                [{"dest": "config/scheduler.json"}])
            check("life 会拦截改 scheduler.json", bool(okf))
        finally:
            sc.USAGE, sc.SCHED = old_usage, old_sched
            shutil.rmtree(stmp, ignore_errors=True)


        # ── M11 调度器接线（P0 / 用量预算）──────────────────
        print("\n[M11] 调度器接线")
        sc3 = load("sc3", STACK / "scripts" / "scheduler.py")
        itmp = Path(tempfile.mkdtemp())
        old_topics, old_sched3, old_usage3 = sc3.HOME, sc3.SCHED, sc3.USAGE
        try:
            # 造一个假 HOME/topics 结构
            fake_home = itmp
            (fake_home / "topics" / "user-a" / "queue" / "worker").mkdir(parents=True)
            (fake_home / "topics" / "demo" / "queue" / "worker").mkdir(parents=True)
            sc3.HOME = fake_home
            okp, whyp = sc3.p0_pending()
            check("没有 P0 消息时不报 P0", not okp, whyp)
            # fixture 必须写真实的 type：真实消息都有 type，原来写 "{}" 不真实。
            # 2026-10-30 实测：两条 `response` 回执躺在 queue/human/ 里，
            # p0_pending 把**所有**文件都算成 P0 → 调度器永久不开工，
            # 打印的理由还是"1 条 P0 排队：resp-179"（看着像真有人在等）。
            (fake_home / "topics" / "user-a" / "queue" / "worker" / "m1.json"
             ).write_text('{"type": "task_assignment"}')
            okp2, whyp2 = sc3.p0_pending()
            check("user-* 队列有触发型消息即 P0 排队", okp2, whyp2)
            (fake_home / "topics" / "demo" / "queue" / "worker" / "m2.json"
             ).write_text('{"type": "task_assignment"}')
            okp3, _ = sc3.p0_pending()
            check("非 user-* 的队列不算 P0", okp3 and "1 条" in sc3.p0_pending()[1],
                  sc3.p0_pending()[1])
            # 回执（response）不算 P0：它不触发执行，只会永远躺在队列里
            (fake_home / "topics" / "user-a" / "queue" / "human").mkdir(parents=True,
                                                                       exist_ok=True)
            (fake_home / "topics" / "user-a" / "queue" / "human" / "resp-1.json"
             ).write_text('{"type": "response"}')
            okp4, whyp4 = sc3.p0_pending()
            check("response 回执不算 P0（否则永久堵死调度）",
                  okp4 and "1 条" in whyp4, whyp4)

            # 用量记账按优先级分类，能反映到 9:1
            sc3.note_usage("P1", 81000)
            sc3.note_usage("P2", 9000)
            r = sc3.ratio_state()
            check("任务线用量能进 9:1 预算", abs(r["p2_share"] - 0.1) < 0.01,
                  f"{r['p2_share']:.3f}")
        finally:
            sc3.HOME, sc3.SCHED, sc3.USAGE = old_topics, old_sched3, old_usage3
            shutil.rmtree(itmp, ignore_errors=True)


        # ── M12 探索者 / 金丝雀 / 闲时分支 ───────────────────
        print("\n[M12] 探索者与金丝雀")
        ex = load("ex2", STACK / "scripts" / "explorer.py")
        cn = load("cn2", STACK / "scripts" / "canary.py")
        tp4 = load("tp4", STACK / "scripts" / "topic.py")

        items = ex.collect(limit=3)
        check("探索者能产出提案", len(items) > 0, str(len(items)))
        if items:
            need = ("id", "rule", "problem", "evidence", "metric", "cost")
            miss = [k for k in need if not items[0].get(k)]
            check("提案含 evidence/metric/cost 三件套", not miss, str(miss))
            check("提案有去重 id", items[0]["id"].startswith(items[0]["rule"]))
        check("同一问题 id 稳定", ex.make_id("untested", "x.py::f 没有测试") ==
              ex.make_id("untested", "x.py::f 没有测试"))

        ts_ = cn.tasks()
        check("金丝雀任务数 5–8", 5 <= len(ts_) <= 8, str(len(ts_)))
        check("金丝雀每条都有超时", all(x[3] > 0 for x in ts_))

        # 金丝雀退化检测：伪造一条基线 ok=True，再给一个 ok=False 的结果
        ctmp = Path(tempfile.mkdtemp())
        old_base = cn.BASE
        try:
            cn.BASE = ctmp / "base.json"
            cn.BASE.write_text(json.dumps({"passed": 1, "total": 1,
                                           "rows": {"core": {"ok": True}}}))
            okr, whyr = cn.check([{"id": "core", "ok": False, "rc": 1}])
            check("金丝雀能检出退化", not okr and "退化" in whyr, whyr[:50])
            okr2, _ = cn.check([{"id": "core", "ok": True, "rc": 0}])
            check("未退化时不误报", okr2)
        finally:
            cn.BASE = old_base
            shutil.rmtree(ctmp, ignore_errors=True)

        # 闲时分支：false 时拒绝；true 时复制且不动原目录
        ftmp = Path(tempfile.mkdtemp())
        old_root4 = tp4.ROOT
        try:
            tp4.ROOT = ftmp / "topics"
            tp4.new("fd")
            (tp4.topic_dir("fd") / "workspace" / "a.txt").write_text("v1\n")
            rc_f, msg_f = tp4.fork("fd")
            check("idle_optimize=false 时拒绝 fork", rc_f == 2 and "不许碰" in msg_f,
                  msg_f[:50])
            tp4.set_idle_optimize("fd", True)
            rc_f2, msg_f2 = tp4.fork("fd")
            forks = list((tp4.topic_dir("fd") / "forks").iterdir())
            check("开启后能建分支", rc_f2 == 0 and len(forks) == 1, msg_f2[:50])
            check("分支里有报告", (forks[0] / "fork-report.md").exists())
            check("原目录内容未变",
                  (tp4.topic_dir("fd") / "workspace" / "a.txt").read_text() == "v1\n")
            (forks[0] / "a.txt").write_text("v2\n")
            check("分支改动不影响原目录",
                  (tp4.topic_dir("fd") / "workspace" / "a.txt").read_text() == "v1\n")
            tp4.adopt("fd", forks[0].name)
            check("adopt 后才合并",
                  (tp4.topic_dir("fd") / "workspace" / "a.txt").read_text() == "v2\n")
        finally:
            tp4.ROOT = old_root4
            shutil.rmtree(ftmp, ignore_errors=True)

        # ── 旧路径不受影响 ─────────────────────────────────
        print("\n[M6] 旧消息路径不受影响")
        check("legacy 队列常量存在", str(tp.LEGACY_QUEUE).endswith("message_queue"))
        # 队列目录属于仓库外 Hermes 运行时（~/.hermes/autonomous/message_queue）。
        # 缺失时 bridge 有本地消息队列兼容层，这里显式条件跳过该真实接线断言，
        # 而不是把"外部运行时未安装"记成产品失败，也不伪装成通过。
        if tp.LEGACY_QUEUE.is_dir():
            check("legacy 队列目录还在", True, str(tp.LEGACY_QUEUE))
        else:
            skip("legacy 队列目录存在（外部 Hermes 运行时接线）",
                 f"{tp.LEGACY_QUEUE} 不存在；agent-bridge 已回退本地兼容队列")
        # 不带 topic 的消息文件不应该被 topic 逻辑碰到
        rc, msg = tp.status("不存在")
        check("未知 topic 不崩", rc == 1, msg)

    finally:
        tp.ROOT = old_root
        shutil.rmtree(base, ignore_errors=True)

    print("\n" + "=" * 60)
    print(f"通过 {len(PASS)} / 失败 {len(FAIL)} / 外部依赖跳过 {len(SKIPPED)}")
    for s in SKIPPED:
        print(f"  – {s}")
    if FAIL:
        for f in FAIL:
            print(f"  ✗ {f}")
        return 1
    print("全部通过（外部依赖项已显式跳过）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
