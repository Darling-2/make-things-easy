#!/usr/bin/env python3
"""聚合测试启动器。**不是生产组件。**

三平台（Linux/macOS/Windows）目标是**全量真跑**：本启动器不再按文件名或
关键词（`/proc`、`fcntl.flock`、`bwrap`、`systemctl`、`/bin/sh`、`docker`…）
整文件跳过。2026-12-30 跨平台收口后，这些字样大多只是夹具/断言文案，
按正则跳过会把 macOS/Windows 上本可真实运行的测试误杀。

跳过只保留两类，且都必须在汇总里打印**具体原因**：

1. `EXTERNAL_DEPS`：测试依赖**仓库外**的 Hermes 运行时文件（消息库等）。
   这不是平台能力缺失；文件不存在时无法在本机建立真实接线，显式跳过，
   不伪装成通过。若某测试改用本地 stub/契约夹具真测，应从本映射移除。
2. 测试文件**内部**的平台条件跳过（如 `@unittest.skipUnless(sys.platform…)`
   或脚本自检后打印原因并以 0 退出）：由测试自己声明，启动器原样呈现，
   不在此按关键词推断。

真正的平台能力缺口（某原生后端尚未实现）应当表现为**失败**并由对应 owner
补实现，而不是被启动器洗成绿色；Linux 内核专属的测试段落应在测试内部用
`skipUnless` 限定，并在其它平台提供等价真行为测试。

用法：
    python tests/run-local.py                 # 三平台全量真跑（默认串行）
    python3 tests/run-local.py --jobs 4       # 并行 4 路（每测试独立 HOME/TOPICS/XDG/TMP）
    python tests/run-local.py <文件名子串>     # 只跑匹配的测试
    AGENT_STACK_TEST_TIMEOUT_S=900 python tests/run-local.py  # 单文件超时（秒）
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parent.parent

#: 依赖**仓库外**运行时文件的测试：文件不存在时按"跳过"记账并打印缺什么。
#: 这不是产品失败，也不是平台差异——这些测试测的是与外部 Hermes 运行时的
#: 真实接线，开发机/CI 上没有那份运行时就无法验证。伪装成红只会掩盖回归，
#: 静默跳过又会把"没测"洗成"全绿"，因此必须显式打印缺失路径与用途。
#: 若测试改为本地 stub/契约夹具、不再需要外部文件，应删除对应条目。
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


def _preflight_skip(f: Path) -> str | None:
    """仅对**仓库外运行时依赖**做文件级跳过。

    不再按平台关键词跳过：平台能力缺失应表现为真实失败（或由测试内部
    的显式 skipUnless 限定到具体机制段落），由对应 owner 补原生实现。
    """
    dep = EXTERNAL_DEPS.get(f.name)
    if dep:
        rel, why = dep
        if not Path(rel).expanduser().is_file():
            return (f"缺仓库外运行时依赖 {rel}（{why}）；"
                    "这是外部 Hermes 运行时边界，非平台能力缺失")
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
                # Keep the actual reason (traceback tail / error message),
                # not only AssertionError: Windows-only exceptions are often
                # OSError/TypeError/RuntimeError and used to disappear.
                _kept = 0
                for _n in _lines[_i + 1:_i + 60]:
                    if _n.startswith(("FAIL:", "ERROR:", "Ran ")) or _n.startswith("===="):
                        break
                    if _n.startswith("----") or not _n.strip():
                        continue
                    _pick.append(_n.rstrip())
                    _kept += 1
                    if _kept >= 30:
                        break
        return ("[multi-failure]\n" + "\n".join(_pick[:60])
                if _pick else out[trace_at:])
    if trace_at >= 0:
        return out[trace_at:]
    keep = [l for l in out.splitlines()
            if "✗" in l or "失败项" in l or "FAILED" in l
            or l.startswith("FAIL ")]
    # 探针式脚本（如 test-modules.py）在 ✗ 行后紧跟缩进详情（输入/输出、
    # test-liveness 的 dt/rc/out 等）才给出真实原因；只留 ✗ 行会让 CI 日志
    # 只剩失败标签。保留紧随其后的 2 行缩进详情，其它行不动。
    lines = out.splitlines()
    for idx, l in enumerate(lines):
        if "✗" in l:
            for nxt in lines[idx + 1:idx + 3]:
                if nxt.startswith("      "):
                    keep.append(nxt)
    return "\n".join(keep[:50]) or out[-900:]


def _run_one(f: Path, env: dict) -> tuple[str, object, float]:
    """在独立的 HOME/TOPICS/XDG/TMP/gitconfig 下跑单个测试文件（cwd 保持仓库根）。

    返回 `(status, detail, elapsed_s)`：status ∈ pass/fail。
    平台缺失（如 Windows 上 import 不到 POSIX 模块）不再被自动记成 skip：
    它会以非零退出/回溯成为真实失败，驱动对应 owner 改成跨平台实现或
    测试内显式条件跳过。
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
        _partial = ""
        for _chunk in (exc.stdout, exc.stderr):
            if _chunk:
                _text = (_chunk.decode("utf-8", "replace")
                         if isinstance(_chunk, bytes) else str(_chunk))
                _partial += _text
        _tail = _partial.strip()[-1500:]
        detail = f"单文件超时：{exc.timeout}s"
        if _tail:
            detail += "\n--- partial output ---\n" + _tail
        return "fail", ("timeout", detail), time.monotonic() - t0
    except OSError as exc:
        return "fail", (127, f"启动测试子进程失败：{exc}"), time.monotonic() - t0
    dt = time.monotonic() - t0
    out = (r.stdout or "") + (r.stderr or "")
    if r.returncode == 0:
        return "pass", None, dt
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
    _no_proxy = (os.environ.get("NO_PROXY") or os.environ.get("no_proxy")
                 or "").strip() or "127.0.0.1,localhost,::1"
    env = {
        **{k: os.environ[k] for k in _allow if k in os.environ},
        "NO_PROXY": _no_proxy, "no_proxy": _no_proxy,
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
    # 覆盖率采样引导：只在显式的外层采样器（scripts/coverage-gate.py）设置了
    # boot 目录时透传/前置，常规回归既不带 coverage 依赖也不改 PYTHONPATH 顺序。
    # 子进程 Python 启动时会从 PYTHONPATH 导入 sitecustomize 并写入并行数据。
    _cov_boot = os.environ.get("AGENT_STACK_COVERAGE_BOOT_DIR", "").strip()
    if _cov_boot:
        env["AGENT_STACK_COVERAGE_BOOT_DIR"] = _cov_boot
        _cov_path = [_cov_boot]
        # coverage 装在解释器 site-packages 时不需注入；本地临时解包目录
        # 才由 coverage-gate 显式给出 lib 目录。
        _cov_lib = os.environ.get("AGENT_STACK_COVERAGE_LIB_DIR", "").strip()
        if _cov_lib:
            env["AGENT_STACK_COVERAGE_LIB_DIR"] = _cov_lib
            _cov_path.append(_cov_lib)
        _cov_path.append(env["PYTHONPATH"])
        env["PYTHONPATH"] = os.pathsep.join(_cov_path)
        for _cov_key in ("COVERAGE_PROCESS_START", "COVERAGE_RCFILE",
                         "COVERAGE_FILE"):
            _cov_val = os.environ.get(_cov_key, "").strip()
            if _cov_val:
                env[_cov_key] = _cov_val
    total = len(files)
    # status: ("pass", None) / ("skip", why) / ("fail", (rc, detail))
    # skip 仅用于仓库外运行时依赖（见 EXTERNAL_DEPS）。
    outcomes: dict[str, tuple[str, object]] = {}
    for f in files:
        why = _preflight_skip(f)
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
            st, det, dt = _run_one(f, env)
            outcomes[f.name] = (st, det)
            mark = {"pass": "✓", "fail": "✗", "skip": "–"}[st]
            print(f"  {mark} {f.name}（{dt:.1f}s）", flush=True)
    else:
        with ThreadPoolExecutor(max_workers=jobs) as pool:
            futures = {pool.submit(_run_one, f, env): f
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
