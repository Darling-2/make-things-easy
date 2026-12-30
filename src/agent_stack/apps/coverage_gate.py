#!/usr/bin/env python3
"""覆盖率测量与只增不减棘轮（coverage-gate 核心实现，纯 stdlib）。

CLI 薄壳在 `scripts/coverage-gate.py`；核心放 apps 层是为了让执行统一走
`agent_stack.ports.exec`（分层护栏 L1 要求脚本不直接 subprocess.run）。

为什么需要它
------------
`tests/` 有 300+ 离线测试脚本，但项目长期没有覆盖率数字：回归全绿
回答不了「核心链路到底覆盖多少」。本脚本把 `coverage` 只当作 **CI 测试
工具**（运行期仍然零第三方依赖，`pyproject.toml dependencies = []` 不变），
在单条 ubuntu CI 腿里采集 `tests/run-local.py` 全部子进程对
`src/agent_stack` 的行覆盖，并与基线文件比较：

  · 测量值 ≥ 基线 → 通过（棘轮只增不减）；
  · 测量值 <  基线 → 退出码 1（回退即红）；
  · 基线 `percent` 为 null（尚未建立）→ 仅报告、不设阈值；
  · 基线文件缺失/损坏/越界 → fail-closed，退出码 2。

本地如何复现
------------
    python3 scripts/coverage-gate.py                       # 采集 + 棘轮（需当前解释器可 import coverage）
    python3 scripts/coverage-gate.py --from-json cov.json  # 离线评估已采集的 coverage JSON（零依赖）
    python3 scripts/coverage-gate.py --update-baseline --from-json cov.json  # 显式抬升基线
    python3 scripts/coverage-gate.py --update-baseline     # 采集后更新基线（默认拒绝下调）

采集接线（不改产品代码、不把采样器带进运行期）
----------------------------------------------
1. 在临时目录写 `coveragerc`（`parallel = True` + 绝对 `data_file` + `source`）与
   `sitecustomize.py`（仅 `import coverage; coverage.process_startup()`）；
2. 以 `COVERAGE_PROCESS_START` / `COVERAGE_FILE` / `AGENT_STACK_COVERAGE_BOOT_DIR`
   启动 `tests/run-local.py`；run-local 只在这组变量显式存在时把它们透传给
   测试子进程并把 boot 目录前置到 `PYTHONPATH`（常规回归零开销、零依赖）；
3. 每个子进程启动时由 Python 自动导入 `sitecustomize`，写入并行 `.coverage.*` 数据；
4. `coverage combine` 合并 → `coverage json` 出报告 → 本脚本解析、汇总、棘轮判定；
5. 报告落 `.localtest/coverage/coverage.json` 与 `coverage-summary.json`
   （gitignore 已忽略 `.localtest/`，CI 作为 artifact 上传）。

边界（诚实口径）
----------------
· 只测行覆盖（`branch = False`），不宣称分支覆盖；
· 只统计 `src/agent_stack/` 下的文件，tests/scripts 不计入；
· 采样依赖子进程继承上述环境变量：显式清空 env 的测试不会被采到；
· 项目/conda 环境不装 `coverage`；本地真跑可把 wheel 解包到临时目录后
  经 `PYTHONPATH` 注入（不装包），CI 百分比以 `coverage-ratchet` job 的
  artifact 为准。
"""
from __future__ import annotations

import argparse
import datetime
import importlib.util
import json
import math
import os
import shutil
import sys
import tempfile
from pathlib import Path

from agent_stack.ports import exec as PEXEC

#: 仓库根：apps/ -> agent_stack/ -> src/ -> 仓库根
ROOT = Path(__file__).resolve().parents[3]
SCOPE = "src/agent_stack"
BASELINE_SCHEMA = 1
BASELINE_DEFAULT = ROOT / "tests" / "coverage-baseline.json"
REPORT_DIR_DEFAULT = ROOT / ".localtest" / "coverage"
EXIT_OK = 0
EXIT_FAIL = 1
EXIT_USAGE = 2

SITECUSTOMIZE_TEMPLATE = '''"""coverage-gate 生成的临时子进程引导（只活在临时目录，不进仓库/运行期）。"""
try:
    import coverage
except ImportError:
    coverage = None
if coverage is not None:
    coverage.process_startup()
'''

COVERAGERC_TEMPLATE = """[run]
branch = False
parallel = True
source = {source}
data_file = {data_file}

[report]
precision = 2
"""


class GateError(ValueError):
    """输入/配置非法：调用方应以 EXIT_USAGE 退出，不猜数。"""


def normalize_key(raw: str) -> str:
    """把 coverage JSON 的文件键归一成仓库相对 posix 路径。

    兼容：`./src/...`、Windows 反斜杠、绝对路径前缀（worktree/CI 路径
    任意），以及已经是 `src/agent_stack/...` 的相对键。
    """
    key = str(raw).replace("\\", "/")
    while key.startswith("./"):
        key = key[2:]
    marker = "/" + SCOPE + "/"
    idx = key.rfind(marker)
    if idx != -1:
        return key[idx + 1:]
    return key


def parse_coverage_json(data: object, scope: str = SCOPE) -> dict:
    """从 `coverage json` 输出计算 scope 下的行覆盖率（不信任 totals）。

    逐文件汇总 `covered_lines / num_statements`，自行求和——`totals` 是
    整个报告的（含 tests/scripts），拿它当口径会悄悄漂移。空 scope /
    缺字段 / 非法数值一律 GateError（fail-closed），不算成 0%。
    """
    if not isinstance(data, dict):
        raise GateError("coverage JSON 顶层必须是对象")
    files = data.get("files")
    if not isinstance(files, dict) or not files:
        raise GateError("coverage JSON 缺 files（非 coverage json 输出？）")
    scoped: dict[str, dict] = {}
    covered = statements = 0
    prefix = scope + "/"
    for raw, info in files.items():
        norm = normalize_key(raw)
        if not norm.startswith(prefix):
            continue
        if not isinstance(info, dict):
            raise GateError(f"coverage JSON 文件条目不是对象：{raw}")
        summary = info.get("summary")
        c = n = None
        if isinstance(summary, dict):
            sc, sn = summary.get("covered_lines"), summary.get("num_statements")
            if (isinstance(sc, int) and not isinstance(sc, bool)
                    and isinstance(sn, int) and not isinstance(sn, bool)):
                c, n = sc, sn
        if c is None or n is None:
            executed, missing = info.get("executed_lines"), info.get("missing_lines")
            if isinstance(executed, list) and isinstance(missing, list):
                c, n = len(executed), len(executed) + len(missing)
            else:
                raise GateError(f"coverage JSON 文件条目不完整（summary/executed+missing）：{raw}")
        if c < 0 or n < 0 or c > n:
            raise GateError(f"coverage JSON 数值非法：{raw} covered={c} statements={n}")
        scoped[norm] = {
            "covered_lines": c,
            "num_statements": n,
            "percent": round(100.0 * c / n, 2) if n else 0.0,
        }
        covered += c
        statements += n
    if not scoped or statements <= 0:
        raise GateError(f"coverage JSON 中没有 {scope} 的有效语句统计（files={len(files)}）")
    exact = 100.0 * covered / statements
    return {
        "scope": scope,
        "files": len(scoped),
        "covered_lines": covered,
        "num_statements": statements,
        "percent": round(exact, 2),
        "percent_exact": exact,
        "per_file": scoped,
    }


def load_baseline(path: Path) -> dict:
    """读并校验基线文件；缺失/坏 schema/越界都是 GateError（不默认 0）。"""
    if not path.is_file():
        raise GateError(f"基线文件不存在：{path}（首次建立用 --update-baseline）")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise GateError(f"基线文件无法解析：{path}：{exc}") from exc
    if not isinstance(data, dict):
        raise GateError("基线文件顶层必须是 JSON 对象")
    if data.get("schema") != BASELINE_SCHEMA:
        raise GateError(f"基线 schema 必须为 {BASELINE_SCHEMA}，实际 {data.get('schema')!r}")
    if data.get("scope") != SCOPE:
        raise GateError(f"基线 scope 必须为 {SCOPE}，实际 {data.get('scope')!r}")
    metric = data.get("metric")
    if metric not in (None, "line_percent"):
        raise GateError(f"基线 metric 必须为 line_percent，实际 {metric!r}")
    pct = data.get("percent")
    if pct is not None:
        if (isinstance(pct, bool) or not isinstance(pct, (int, float))
                or not math.isfinite(float(pct)) or not (0.0 <= float(pct) <= 100.0)):
            raise GateError(f"基线 percent 必须是 null 或 0..100 的数字，实际 {pct!r}")
    return data


def floor_percent(value: float) -> float:
    """向下取两位小数：基线只取更保守的整数分位，避免四舍五入虚高。"""
    return math.floor(float(value) * 100.0 + 1e-9) / 100.0


def decide_ratchet(current_percent: float, baseline_percent: float | None,
                   eps: float = 1e-9) -> dict:
    """只增不减棘轮：低于基线判 regressed；基线为 null 只报告（provisional）。"""
    if baseline_percent is None:
        return {"status": "provisional", "delta": None, "enforced": False}
    delta = round(float(current_percent) - float(baseline_percent), 4)
    if float(current_percent) + eps < float(baseline_percent):
        return {"status": "regressed", "delta": delta, "enforced": True}
    return {"status": "ok", "delta": delta, "enforced": True}


def baseline_payload(measure: dict, today: str | None = None) -> dict:
    pct = floor_percent(measure["percent_exact"])
    return {
        "schema": BASELINE_SCHEMA,
        "scope": SCOPE,
        "metric": "line_percent",
        "percent": pct,
        "covered_lines": int(measure["covered_lines"]),
        "num_statements": int(measure["num_statements"]),
        "files": int(measure["files"]),
        "updated": today or datetime.date.today().isoformat(),
    }


def update_baseline(path: Path, measure: dict, allow_decrease: bool = False,
                    today: str | None = None) -> tuple[bool, str]:
    """显式写基线；默认拒绝下调（确需下调必须 --allow-decrease）。"""
    old: float | None = None
    if path.is_file():
        old = load_baseline(path).get("percent")
        if old is not None:
            old = float(old)
    payload = baseline_payload(measure, today=today)
    new = float(payload["percent"])
    if old is not None and new < old and not allow_decrease:
        return False, (f"拒绝下调基线：新测量 {new:.2f}% 低于现有基线 {old:.2f}%"
                       "（确需下调用 --allow-decrease，并在提交说明里写明原因）")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")
    if old is None:
        msg = f"基线已建立：{new:.2f}% → {path}"
    else:
        msg = f"基线已更新：{old:.2f}% → {new:.2f}% → {path}"
    return True, msg


def build_instrumentation(work_dir: Path, root: Path = ROOT) -> dict:
    """在临时目录生成 coveragerc + sitecustomize 引导，返回要注入的环境变量。"""
    boot = work_dir / "covboot"
    boot.mkdir(parents=True, exist_ok=True)
    (boot / "sitecustomize.py").write_text(SITECUSTOMIZE_TEMPLATE, encoding="utf-8")
    rcfile = work_dir / "coveragerc"
    data_file = work_dir / ".coverage"
    source = (Path(root) / "src" / "agent_stack").resolve().as_posix()
    rcfile.write_text(COVERAGERC_TEMPLATE.format(
        source=source, data_file=data_file.as_posix()), encoding="utf-8")
    return {
        "boot_dir": boot,
        "rcfile": rcfile,
        "data_file": data_file,
        "env": {
            "COVERAGE_PROCESS_START": str(rcfile),
            "COVERAGE_RCFILE": str(rcfile),
            "COVERAGE_FILE": str(data_file),
            "AGENT_STACK_COVERAGE_BOOT_DIR": str(boot),
        },
    }


def coverage_available(probe=None) -> bool:
    """当前解释器能否 `import coverage`（测试可注入 probe，不依赖真实包）。"""
    finder = probe or importlib.util.find_spec
    return finder("coverage") is not None


def _coverage_package_dir(probe=None) -> Path | None:
    finder = probe or importlib.util.find_spec
    try:
        spec = finder("coverage")
    except (ImportError, ValueError):  # noqa: swallow（find_spec 对坏父包/非法模块名可抛错：按未安装处理）
        return None
    if spec is None:
        return None
    locs = getattr(spec, "submodule_search_locations", None)
    if locs:
        return Path(list(locs)[0]).resolve()
    origin = getattr(spec, "origin", None)
    if origin and origin not in ("built-in", "frozen"):
        return Path(origin).resolve().parent
    return None


def coverage_lib_dir(probe=None) -> str | None:
    """coverage 不在解释器自带 site-packages 里时，返回需注入子进程 PYTHONPATH 的目录。

    CI 里 coverage 由 pip 装进当前解释器，子进程天然可 import，无需注入；
    本地把 wheel 解包到临时目录（如 /tmp/covlib）试跑时，run-local 的 env
    白名单不会带上外部 PYTHONPATH，因此必须显式告知引导目录。
    """
    pkg = _coverage_package_dir(probe)
    if pkg is None:
        return None
    prefixes = []
    for pref in (sys.prefix, sys.base_prefix):
        try:
            prefixes.append(Path(pref).resolve())
        except OSError:  # noqa: swallow（该前缀解析失败则少比对一个前缀，回退按外部路径注入 PYTHONPATH）
            continue
    resolved_pkg = pkg.resolve()
    for pref in prefixes:
        if pref == resolved_pkg or pref in resolved_pkg.parents:
            return None
    return str(pkg.parent)


def _tests_timeout() -> float:
    raw = os.environ.get("COVERAGE_GATE_TIMEOUT_S", "").strip()
    try:
        value = float(raw) if raw else 3600.0
    except ValueError:  # noqa: swallow（非法值回退默认总超时）
        value = 3600.0
    return value if value > 0 else 3600.0


def _run_cov(cmd: list[str], env: dict, cwd: Path):
    return PEXEC.run(cmd, cwd=str(cwd), env=env, timeout=600)


def _print_proc_failure(label: str, proc) -> None:
    print(f"✗ {label}失败（rc={proc.returncode}）", file=sys.stderr)
    tail = ((proc.stdout or "") + (proc.stderr or "")).strip()[-1500:]
    if tail:
        print(tail, file=sys.stderr)


def _info(args: argparse.Namespace, msg: str) -> None:
    """进度信息：--json 时走 stderr，保证 stdout 只有一份机器可读 JSON。"""
    print(msg, file=sys.stderr if getattr(args, "json", False) else sys.stdout,
          flush=True)


def collect_measure(args: argparse.Namespace, root: Path = ROOT,
                    probe=None) -> tuple[int, dict | None, int | None]:
    """真实采集：run-local（带采样）→ combine → json → 解析。返回 (rc, measure, tests_rc)。"""
    if not coverage_available(probe):
        print("✗ 当前 Python 没有 coverage 包：它只是 CI 测试工具（运行期零依赖）。"
              "请在 CI ubuntu 腿采集，或本地用 --from-json 评估既有 coverage JSON；"
              "不要把 coverage 装进项目/conda 环境。", file=sys.stderr)
        return EXIT_USAGE, None, None
    work = Path(tempfile.mkdtemp(prefix="mte-coverage-"))
    try:
        inst = build_instrumentation(work, root=root)
        env = {**os.environ, **inst["env"]}
        lib_dir = coverage_lib_dir()
        if lib_dir:
            env["AGENT_STACK_COVERAGE_LIB_DIR"] = lib_dir
        cmd = [sys.executable, str(root / "tests" / "run-local.py")]
        if args.tests_pattern:
            cmd.append(args.tests_pattern)
        _info(args, f"▶ 覆盖率采集：{' '.join(cmd)}")
        _info(args, f"  COVERAGE_PROCESS_START={inst['rcfile']}")
        run_res = PEXEC.run(cmd, cwd=str(root), env=env,
                            timeout=_tests_timeout())
        tests_rc = run_res.rc
        # ExecPort 统一捕获输出（L1 护栏）：完成后原样回放，--json 时走 stderr。
        out_stream = sys.stderr if getattr(args, "json", False) else sys.stdout
        if run_res.out:
            print(run_res.out, end="" if run_res.out.endswith("\n") else "\n",
                  file=out_stream)
        if run_res.err:
            print(run_res.err, end="" if run_res.err.endswith("\n") else "\n",
                  file=sys.stderr)
        if run_res.timed_out:
            print(f"✗ tests/run-local.py 采集超时（{_tests_timeout():.0f}s）",
                  file=sys.stderr)

        combine = _run_cov([sys.executable, "-m", "coverage", "combine"],
                           env=env, cwd=root)
        if combine.returncode != 0:
            _print_proc_failure("coverage combine ", combine)
            return EXIT_USAGE, None, tests_rc
        report_json = work / "coverage.json"
        report = _run_cov(
            [sys.executable, "-m", "coverage", "json", "-o", str(report_json)],
            env=env, cwd=root)
        if report.returncode != 0 or not report_json.is_file():
            _print_proc_failure("coverage json ", report)
            return EXIT_USAGE, None, tests_rc

        out_dir = root / ".localtest" / "coverage"
        out_dir.mkdir(parents=True, exist_ok=True)
        persisted = out_dir / "coverage.json"
        shutil.copyfile(report_json, persisted)
        try:
            data = json.loads(persisted.read_text(encoding="utf-8"))
            measure = parse_coverage_json(data)
        except (OSError, json.JSONDecodeError, GateError) as exc:
            print(f"✗ 解析 coverage 报告失败：{exc}", file=sys.stderr)
            return EXIT_USAGE, None, tests_rc
        return EXIT_OK, measure, tests_rc
    finally:
        if args.keep_temp:
            _info(args, f"  （保留临时采样目录：{work}）")
        else:
            shutil.rmtree(work, ignore_errors=True)


def render_summary(measure: dict, decision: dict, baseline_percent: float | None,
                   baseline_file: Path, tests_rc: int | None = None) -> dict:
    return {
        "scope": measure["scope"],
        "percent": measure["percent"],
        "covered_lines": measure["covered_lines"],
        "num_statements": measure["num_statements"],
        "files": measure["files"],
        "baseline_percent": baseline_percent,
        "status": decision["status"],
        "delta": decision["delta"],
        "enforced": decision["enforced"],
        "baseline_file": str(baseline_file),
        "tests_rc": tests_rc,
    }


def print_human(summary: dict) -> None:
    print(f"覆盖率（{summary['scope']} 行覆盖）：{summary['percent']:.2f}%"
          f"（{summary['covered_lines']}/{summary['num_statements']} 行，"
          f"{summary['files']} 文件）")
    status = summary["status"]
    base = summary["baseline_percent"]
    if status == "provisional":
        print("  基线：未建立（percent=null，仅报告不设阈值）→ 首次真实测量后执行 "
              "`python3 scripts/coverage-gate.py --update-baseline --from-json <coverage.json>`")
    elif status == "ok":
        print(f"  基线：{float(base):.2f}% → 通过（{summary['delta']:+.2f} 个百分点）")
    elif status == "regressed":
        print(f"  ✗ 覆盖率回退：当前 {summary['percent']:.2f}% < 基线 {float(base):.2f}%"
              f"（{summary['delta']:+.2f} 个百分点）——棘轮只增不减")
    elif status == "updated":
        print(f"  {summary.get('message', '基线已更新')}")
    if summary.get("tests_rc") not in (None, 0):
        print(f"  ✗ tests/run-local.py 自身未全绿（rc={summary['tests_rc']}）")


def evaluate(measure: dict, baseline_file: Path, update: bool, allow_decrease: bool,
             summary_path: Path | None, as_json: bool, tests_rc: int | None = None) -> int:
    """统一裁决：--update-baseline 写基线；否则读基线做棘轮。"""
    if update:
        try:
            ok, msg = update_baseline(baseline_file, measure,
                                      allow_decrease=allow_decrease)
        except GateError as exc:
            print(f"✗ {exc}", file=sys.stderr)
            return EXIT_USAGE
        if not ok:
            print(f"✗ {msg}", file=sys.stderr)
            return EXIT_FAIL
        try:
            new_pct = load_baseline(baseline_file).get("percent")
        except GateError as exc:
            print(f"✗ {exc}", file=sys.stderr)
            return EXIT_USAGE
        summary = render_summary(measure, {
            "status": "updated", "delta": None, "enforced": True},
            new_pct, baseline_file, tests_rc=tests_rc)
        summary["message"] = msg
        rc = EXIT_OK
    else:
        try:
            baseline = load_baseline(baseline_file)
        except GateError as exc:
            print(f"✗ {exc}", file=sys.stderr)
            return EXIT_USAGE
        base_pct = baseline.get("percent")
        decision = decide_ratchet(measure["percent_exact"],
                                  None if base_pct is None else float(base_pct))
        summary = render_summary(measure, decision,
                                 None if base_pct is None else float(base_pct),
                                 baseline_file, tests_rc=tests_rc)
        rc = EXIT_FAIL if decision["status"] == "regressed" else EXIT_OK
    if tests_rc not in (None, 0):
        rc = EXIT_FAIL
    if as_json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print_human(summary)
    if summary_path is not None:
        summary_path.parent.mkdir(parents=True, exist_ok=True)
        summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
                                encoding="utf-8")
    return rc


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="tests/run-local.py 子进程链的 src/agent_stack 覆盖率采集与只增不减棘轮")
    ap.add_argument("--from-json", metavar="PATH", default=None,
                    help="不运行测试，直接评估已有 coverage JSON 报告（零依赖，可在任意机器跑）")
    ap.add_argument("--update-baseline", action="store_true",
                    help="显式写入/更新基线文件（默认拒绝下调）")
    ap.add_argument("--allow-decrease", action="store_true",
                    help="允许 --update-baseline 下调基线（必须写明原因）")
    ap.add_argument("--baseline", metavar="PATH", default=str(BASELINE_DEFAULT),
                    help=f"基线文件路径（默认 {BASELINE_DEFAULT}）")
    ap.add_argument("--summary-json", metavar="PATH", default=None,
                    help="把机器可读摘要写到该路径")
    ap.add_argument("--json", action="store_true",
                    help="stdout 只输出机器可读摘要 JSON")
    ap.add_argument("--tests-pattern", metavar="SUBSTR", default=None,
                    help="只跑文件名含该子串的测试（转发给 tests/run-local.py）")
    ap.add_argument("--keep-temp", action="store_true",
                    help="保留临时采样目录（排障用）")
    return ap


def main(argv: list[str] | None = None, root: Path = ROOT) -> int:
    args = _build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    baseline_file = Path(args.baseline)
    summary_path = Path(args.summary_json) if args.summary_json else None

    if args.from_json:
        try:
            data = json.loads(Path(args.from_json).read_text(encoding="utf-8"))
            measure = parse_coverage_json(data)
        except (OSError, json.JSONDecodeError, GateError) as exc:
            print(f"✗ 读取/解析 coverage JSON 失败：{exc}", file=sys.stderr)
            return EXIT_USAGE
        return evaluate(measure, baseline_file, args.update_baseline,
                        args.allow_decrease, summary_path, args.json)

    rc, measure, tests_rc = collect_measure(args, root=root)
    if rc != EXIT_OK or measure is None:
        return rc
    if summary_path is None and not args.json:
        summary_path = root / ".localtest" / "coverage" / "coverage-summary.json"
    return evaluate(measure, baseline_file, args.update_baseline,
                    args.allow_decrease, summary_path, args.json, tests_rc=tests_rc)
