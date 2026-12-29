#!/usr/bin/env python3
"""聚合测试启动器。**不是生产组件。**

为什么需要：目标环境是 Linux（树莓派），测试直接 `python3 tests/xxx.py`
就能跑。本地开发机上 `fcntl` 不存在、`/proc` 不存在、`bwrap` 不存在，
所以需要统一的引导：设好 `sys.path`，逐个跑测试文件，最后汇总。

用法：
    python tests/run-local.py                 # Windows/mac：跳过跑不了的（默认串行）
    python3 tests/run-local.py                # Linux：全部真跑，一个不跳
    python3 tests/run-local.py --jobs 4       # 并行 4 路（每测试独立 HOME/TOPICS/XDG/TMP）

判定"能不能本地跑"：文件里出现 `/proc`、`fcntl.flock`、`bwrap`、`systemctl`
这些只在 Linux 上成立的东西，且**当前不是 Linux**，才跳过——**跳过要打印原因**，
静默跳过会让"全绿"变成一个谎言。反过来，在 Linux 上还跳过就等于把
`test-architecture.py`（分层锁）、`test-core.py`（回归基线）这类最该跑的
闸门藏起来：2026-11-04 实测在树莓派上它跳掉了 13 个文件。
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parent.parent
LINUX_ONLY = re.compile(
    r"/proc/|fcntl\.flock|bwrap|systemctl|os\.getloadavg|signal\.SIGKILL"
    r"|/sys/class/thermal|docker|pgrep|/var/run"
    r"|/bin/(?:sh|bash|echo|sleep|cat)\b"
)
#: 运行期才发现缺 POSIX 标准库（测试本身没写 `/proc`，但它 import 的脚本
#: 用了 `fcntl`）。这种失败是**平台缺失**，不是被测行为坏了：按跳过记账，
#: 并且必须打印缺的是哪个模块——不打印就等于把真失败洗成绿色。
POSIX_MODULE_MISSING = re.compile(
    r"No module named '(fcntl|pwd|grp|termios|resource|tty|posix|syslog)'")

#: 依赖**仓库外**运行时文件的测试：文件不存在时按"跳过"记账并打印缺什么。
#: 这不是产品失败——这些测试测的是与外部 Hermes 运行时的接线，开发机上
#: 没有那份运行时就无法验证，伪装成红只会掩盖真正的回归。
EXTERNAL_DEPS = {
    "test-delivery-wiring.py": ("~/.hermes/autonomous/agent_communication.py",
                                "外部 Hermes 运行时的消息库"),
    "test-bus.py": ("~/.hermes/autonomous/agent_communication.py",
                    "外部 Hermes 运行时的消息库"),
    "test-core.py": ("~/.hermes/autonomous/agent_communication.py",
                     "外部 Hermes 运行时的消息库"),
    "test-limits-knobs-real.py": (
        "~/.hermes/autonomous/agent_communication.py",
        "外部 Hermes 运行时的消息库（agent-bridge 装载）"),
    "invariants-multiagent.py": (
        "~/.hermes/autonomous/agent_communication.py",
        "外部 Hermes 运行时的消息库（agent-bridge 装载）"),
}

#: 夹具本身就是 POSIX 命令（test/grep/sleep）或 Linux 专有进程观测/沙箱的测试：
#: 非 Linux 上无法用同一套验收命令复现。跳过并写明原因；Linux/Pi 全量回归里照常跑。
PLATFORM_SKIP = {
    "test_react_baseline.py": "基准验收命令用 POSIX test/grep",
    "test_eval_paper.py": "基准任务/验收命令按 Linux 运行时设计",
    "test-supervise.py": "依赖 Linux pidfd 与 /proc 进程观测、POSIX sleep 命令",
    "invariants-multiagent.py": ("依赖 Linux 沙箱隔离（tmpfs/bind）与 POSIX 命令"
                                 "（grep/cat/bash）"),
}


#: 源码里出现 Linux 字样但实际无平台依赖的跨平台测试：显式豁免 LINUX_ONLY，
#: 避免它们因夹具字符串（如 `/proc/meminfo` 解析样例、假 ExecPort 的
#: `systemctl` 字样）在 Windows/macOS 上被误跳过。
PORTABLE_TESTS = {
    "test_platform_resources.py": "夹具覆盖三平台解析；Windows 真调 kernel32",
    "test_external_intake.py": "systemctl 只出现在假 ExecPort 文案里",
    # 纯静态/AST 闸门：只在规则文本里提到 /bin/sh、systemctl、fcntl.flock，
    # 本身不调用 Linux 专有接口。2026-12-26 在 macOS 实测逐一通过。
    "test-architecture.py": "AST 分层锁；Linux 专有字样只是被检查的文案",
    "test-layering.py": "分层规则检查；/bin/echo 只是断言文本",
    "test-progress-gates.py": "进度闸检查；fcntl.flock 只是断言文本",
    "test-gen-match_rule.py": "规则匹配检查；systemctl 只是断言文本",
    # 非 Linux 走 fail-closed 分支；假 HTTP/驱动契约可移植（2026-12-26 macOS 实测通过）。
    "test_agent_shell.py": "无 bwrap 平台走拒绝执行分支，假 HTTP/驱动测试可移植",
    "test_agent_drivers.py": "bwrap 只出现在断言文案，假驱动/配置测试可移植",
    "test_orca_bridge.py": "bwrap 只在注释/文案里；假 Orca CLI 契约测试可移植",
    # 2026-12-28 macOS 实测可移植：Linux 字样只出现在夹具/断言文案，
    # 或测试显式走非 Linux 分支；加入后真实运行不再按关键词误跳过。
    "test_checker_readonly.py": "bwrap 只出现在只读边界断言文案里，纯 mock 会话",
    "test_v683_portability.py": "假 CLI /bin/sh 只在夹具；测试显式覆盖无 bwrap 分支",
    "test_console_agents.py": "假 CLI /bin/sh 只在夹具，临时目录+空 PATH 不碰主机",
    "test_mcp_client.py": "bwrap 只在沙箱拒绝分支断言里；假 MCP 服务可移植",
    "test_swarm_ast_fallback.py": "bwrap 缺失分支用 mock 替换 BWRAP，不调 OS 沙箱",
    "test_swarm_doctor_hermes.py": "假 CLI 包装说明里的 /bin/sh 注释；全程临时目录",
    "test_swarm_doctor_perf.py": "假 CLI 包装说明里的 /bin/sh 注释；全程临时目录",
    "test_swarm_tool_approval_cli.py": "bwrap 可用性打桩，只测 env 白名单",
    "test_write_set_paths.py": "假 hook /bin/sh 只在夹具；写集规范化与合并逻辑可移植",
}


#: 辅助模块，不是测试。
HELPER = {"run-local.py", "_fixtures.py"}

#: 关键单元测试显式登记。tests/unit/*.py 仍由目录扫描自动发现；这里的
#: 列表用于审计/缺失预检，避免新增评测收口测试后只靠 glob 隐式生效。
EXPLICIT_UNIT_TEST_FILES = (
    "tests/unit/test_prompt_eval.py",
    "tests/unit/test_pilot_package.py",
    "tests/unit/test_benchmark_contracts.py",
    "tests/unit/test_trajectory_annotation.py",
)


def missing_explicit_unit_tests(root: Path = ROOT) -> list[str]:
    return [rel for rel in EXPLICIT_UNIT_TEST_FILES
            if not (root / rel).is_file()]
#: **会打真模型/花真额度**的文件：默认不跑。不跑是一个决定，所以要写下
#: 理由，理由要在汇总里打印出来——"悄悄不在范围内"和"忘了跑"长得一模一样。
PAID = {
    "e2e-agent-loop.py": "真实 agent→agent 回环，会花真额度",
    "smoke-agents.py": "逐个角色实测，会调真模型（上游抖动会误红）",
    "smoke-checker.py": "检查者链路冒烟，会调真模型 2 次",
}


#: 运行期间不允许被测试改写的仓库配置。真实面板在 `config/limits.json`，
#: 任何测试要改它都必须先把 `limits.LIMITS_FILE` 指到临时文件；漏了这一步
#: 的测试会把"本机限额"改成测试夹具，下一次提交就会莫名其妙被配置闸拒绝。
GUARDED_CONFIG = (
    ROOT / "config" / "limits.json",
    ROOT / "config" / "runtime.json",
    ROOT / "config" / "agents.json",
    ROOT / "config" / "life.json",
    ROOT / "config" / "stack.env",
    ROOT / "config" / "private" / "secrets.env",
)


def _snapshot_config() -> dict[Path, bytes]:
    out: dict[Path, bytes] = {}
    for path in GUARDED_CONFIG:
        try:
            out[path] = path.read_bytes()
        except OSError:  # noqa: swallow（文件不存在就不用守：没有可被污染的内容）
            continue
    return out


def _parse_args(argv: list[str]) -> tuple[str, int]:
    ap = argparse.ArgumentParser(description="agent-stack 本地/CI 全量回归聚合器")
    ap.add_argument("pattern", nargs="?", default="",
                    help="只跑文件名包含该子串的测试（向后兼容旧用法）")
    ap.add_argument("-j", "--jobs", type=int, default=None,
                    help="并行 worker 数（默认读 AGENT_STACK_TEST_JOBS，未设则 1 串行）")
    ns = ap.parse_args(argv[1:])
    jobs = ns.jobs
    if jobs is None:
        raw = os.environ.get("AGENT_STACK_TEST_JOBS", "").strip()
        try:
            jobs = int(raw) if raw else 1
        except ValueError:
            ap.error(f"AGENT_STACK_TEST_JOBS 不是整数：{raw!r}")
    if jobs < 1:
        ap.error("--jobs 必须 ≥ 1")
    return ns.pattern, jobs


def _preflight_skip(f: Path, on_linux: bool) -> str | None:
    if not on_linux and f.name in PLATFORM_SKIP:
        return PLATFORM_SKIP[f.name]
    dep = EXTERNAL_DEPS.get(f.name)
    if dep:
        rel, why = dep
        if not Path(rel).expanduser().is_file():
            return f"缺外部依赖 {rel}（{why}）"
    src = f.read_text(encoding="utf-8", errors="replace")
    # **跳过只看平台，不看文件名。** 在 Linux 上还跳过就等于把
    # test-architecture / test-core 这类最该跑的闸门藏起来。
    if (LINUX_ONLY.search(src) and not on_linux
            and f.name not in PORTABLE_TESTS):
        return "本机非 Linux，依赖 Linux 专有接口"
    return None


def _failure_detail(out: str) -> str:
    # 报**为什么红**，而不是"红了的末尾"：✗ 行和失败项往往在前面。
    trace_at = out.rfind("Traceback (most recent call last):")
    tb_count = out.count("Traceback (most recent call last):")
    if tb_count > 1:
        _lines = out.splitlines()
        _pick: list[str] = []
        for _i, _l in enumerate(_lines):
            if _l.startswith(("FAIL:", "ERROR:")):
                _pick.append(_l)
                for _n in _lines[_i + 1:_i + 45]:
                    if ("AssertionError" in _n or _n.startswith("AssertionError")
                            or _n.startswith("Ran ")):
                        _pick.append(_n.strip())
        return ("[multi-failure]\n" + "\n".join(_pick[:60])
                if _pick else out[trace_at:])
    if trace_at >= 0:
        return out[trace_at:]
    keep = [l for l in out.splitlines()
            if "✗" in l or "失败项" in l or "FAILED" in l
            or l.startswith("FAIL ")]
    # 探针式脚本（如 test-modules.py）在 ✗ 行后紧跟「输入 / 输出」两行才给出
    # 真实原因；只留 ✗ 行会让 CI 日志只剩失败标签。
    lines = out.splitlines()
    for idx, l in enumerate(lines):
        if "✗" in l:
            for nxt in lines[idx + 1:idx + 3]:
                if nxt.startswith("      ") and (
                        "输入:" in nxt or "输出:" in nxt):
                    keep.append(nxt)
    return "\n".join(keep[:50]) or out[-900:]


def _run_one(f: Path, env: dict, on_linux: bool) -> tuple[str, object, float]:
    """在独立的 HOME/TOPICS/XDG/TMP/gitconfig 下跑单个测试文件（cwd 保持仓库根）。

    返回 `(status, detail, elapsed_s)`：status ∈ pass/skip/fail。
    """
    t0 = time.monotonic()
    # 每个测试一份全新的环境目录：串行不串状态，并行不撞路径。
    # 之前共用 .localtest 的 XDG_CONFIG_HOME/gitconfig，并行时会互相覆盖配置。
    # 子进程 cwd 保持 ROOT：有测试按仓库根解析相对路径（如 privacy_scan/investigation）。
    slug = f.stem
    lroot = ROOT / ".localtest"
    home = lroot / "home" / slug
    topics_dir = lroot / "topics" / slug
    tmp_dir = lroot / "tmp" / slug
    shutil.rmtree(home, ignore_errors=True)
    shutil.rmtree(topics_dir, ignore_errors=True)
    home.mkdir(parents=True, exist_ok=True)
    topics_dir.mkdir(parents=True, exist_ok=True)
    env_t = {**env, "AGENT_STACK_HOME": str(home),
             "AGENT_STACK_TOPICS": str(topics_dir),
             "HOME": str(home), "USERPROFILE": str(home)}
    timeout_s = int(os.environ.get("AGENT_STACK_TEST_TIMEOUT_S", "300"))
    try:
        r = subprocess.run(
            [sys.executable, str(f)], cwd=str(ROOT), env=env_t,
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=timeout_s)
    except subprocess.TimeoutExpired as exc:
        return "fail", ("timeout", f"单文件超时：{exc.timeout}s"), time.monotonic() - t0
    except OSError as exc:
        return "fail", (127, f"启动测试子进程失败：{exc}"), time.monotonic() - t0
    dt = time.monotonic() - t0
    out = (r.stdout or "") + (r.stderr or "")
    if r.returncode == 0:
        return "pass", None, dt
    if not on_linux and POSIX_MODULE_MISSING.search(out):
        mod = POSIX_MODULE_MISSING.search(out).group(1)
        return "skip", f"本机非 Linux：依赖 POSIX 模块 {mod}", dt
    return "fail", (r.returncode, _failure_detail(out)), dt


def main(argv: list[str]) -> int:
    pattern, jobs = _parse_args(argv)
    missing = missing_explicit_unit_tests()
    if missing:
        print("缺少显式登记的单元测试：" + ", ".join(missing))
        return 1
    config_before = _snapshot_config()
    # **默认全跑，例外要登记。** 扫 tests/ 与 tests/unit/ 下全部 .py，减掉
    # 辅助模块与登记过的付费冒烟：新增测试不需要改这里就会被跑。
    files, unpaid = [], []
    for f in sorted(list(ROOT.glob("tests/*.py"))
                    + list(ROOT.glob("tests/unit/*.py"))):
        if f.name in HELPER:
            continue
        if f.name in PAID:
            unpaid.append((str(f.relative_to(ROOT)), PAID[f.name]))
            continue
        files.append(f)
    if pattern:
        files = [f for f in files if pattern in f.name]
    if not files:
        print(f"没有匹配 {pattern!r} 的测试")
        return 1

    _allow = ("PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT",
              "LANG", "LC_ALL", "TERM", "TZ")
    env = {
        **{k: os.environ[k] for k in _allow if k in os.environ},
        "XDG_CONFIG_HOME": str(ROOT / ".localtest" / "xdg-config"),
        "XDG_CACHE_HOME": str(ROOT / ".localtest" / "xdg-cache"),
        "GIT_CONFIG_GLOBAL": str(ROOT / ".localtest" / "gitconfig"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "agent-stack-test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "agent-stack-test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
        "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
        "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
        "PYTHONHASHSEED": "0",
        # 教训提炼与战略提案会发真模型调用：全量回归一律离线。
        "AGENT_STACK_LESSONS": "0",
        "AGENT_STACK_STRATEGY": "0",
        # 冷却 jitter 关：测试断言确定性排序，随机宽度会让临界断言间歇翻转
        "AGENT_STACK_SUPPLY_JITTER": "0",
        "PYTHONPATH": os.pathsep.join([
            str(ROOT / "src"), str(ROOT / "scripts")]),
        "AGENT_STACK_ROOT": str(ROOT),
        "AGENT_STACK_TEST": "1",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",
    }
    on_linux = sys.platform.startswith("linux")
    total = len(files)
    # status: ("pass", None) / ("skip", why) / ("fail", (rc, detail))
    outcomes: dict[str, tuple[str, object]] = {}
    for f in files:
        why = _preflight_skip(f, on_linux)
        if why is not None:
            outcomes[f.name] = ("skip", why)
    runnable = [f for f in files if f.name not in outcomes]
    done = 0
    print(f"运行 {len(runnable)} 个测试文件（跳过 {len(outcomes)} 个，jobs={jobs}）",
          flush=True)
    if jobs <= 1:
        for f in runnable:
            done += 1
            print(f"[{done}/{len(runnable)}] {f.name}", flush=True)
            st, det, dt = _run_one(f, env, on_linux)
            outcomes[f.name] = (st, det)
            mark = {"pass": "✓", "fail": "✗", "skip": "–"}[st]
            print(f"  {mark} {f.name}（{dt:.1f}s）", flush=True)
    else:
        with ThreadPoolExecutor(max_workers=jobs) as pool:
            futures = {pool.submit(_run_one, f, env, on_linux): f
                       for f in runnable}
            for fut in as_completed(futures):
                f = futures[fut]
                done += 1
                try:
                    st, det, dt = fut.result()
                except Exception as exc:  # noqa: BLE001（runner 自身异常也要报红该文件而非吞掉）
                    st, det, dt = "fail", (1, f"runner 执行异常：{exc}"), 0.0
                outcomes[f.name] = (st, det)
                mark = {"pass": "✓", "fail": "✗", "skip": "–"}.get(st, "?")
                print(f"[{done}/{len(runnable)}] {mark} {f.name}（{dt:.1f}s）",
                      flush=True)

    # 汇总顺序固定按文件原名序：并行完成顺序不影响输出，日志可 diff。
    passed = [f.name for f in files if outcomes[f.name][0] == "pass"]
    skipped = [(f.name, str(outcomes[f.name][1])) for f in files
               if outcomes[f.name][0] == "skip"]
    failed = [(f.name, outcomes[f.name][1][0], outcomes[f.name][1][1])
              for f in files if outcomes[f.name][0] == "fail"]

    # 守护仓库配置：测试只能改临时副本，不能把本机限额/引擎配置当草稿纸。
    polluted: list[str] = []
    for path, data in config_before.items():
        try:
            now = path.read_bytes()
        except OSError:  # noqa: swallow（文件被删也算污染：下面按 None 比对并恢复）
            now = None
        if now != data:
            path.write_bytes(data)
            polluted.append(str(path.relative_to(ROOT)))
    for path in GUARDED_CONFIG:
        if path in config_before or not path.exists():
            continue
        path.unlink(missing_ok=True)
        polluted.append(str(path.relative_to(ROOT)) + "（新建）")
    if polluted:
        print("  ! 测试改写了仓库配置，已恢复：")
        for name in polluted:
            print(f"      {name}")

    print("=" * 60)
    for name in passed:
        print(f"  ✓ {name}")
    for name, why in skipped:
        print(f"  – {name}（跳过：{why}）")
    for name, rc, out in failed:
        print(f"  ✗ {name}（rc={rc}）")
        print("    " + str(out).replace("\n", "\n    ")[:3000])
    print("=" * 60)
    print(f"通过 {len(passed)} / 失败 {len(failed)} / 跳过 {len(skipped)}")
    if unpaid:
        print(f"不在默认回归内（{len(unpaid)} 个，会花真额度；改到相关链路后手工跑一次）：")
        for rel, why in unpaid:
            print(f"  · {rel} —— {why}")
    return 0 if not failed and not polluted else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
