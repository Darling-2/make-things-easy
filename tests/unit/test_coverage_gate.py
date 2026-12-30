#!/usr/bin/env python3
"""覆盖率棘轮闸门测试（scripts/coverage-gate.py）。

钉住四层：
  A. coverage JSON 解析：只汇总 src/agent_stack、兼容 Windows/绝对路径、
     不信任 totals，空/坏数据 fail-closed；
  B. 棘轮判定与基线：低于基线必红（含临界边界）、基线 null 只报告、
     --update-baseline 向下取整写入且默认拒绝下调（--allow-decrease 才允许）、
     缺失/坏基线退出 2；
  C. 采样引导与 CLI：coveragerc/sitecustomize 生成、coverage 缺失时报错退出 2、
     --from-json 走完整 CLI 与退出码/JSON 输出契约；
  D. 端到端接线（迷你仓库 + 最小 coverage 协议替身）：证明 run-local 只在
     采样器显式注入时把 COVERAGE_PROCESS_START/引导目录透传给测试子进程、
     sitecustomize 真的被子进程导入、combine/json 失败 fail-closed、棘轮与
     --update-baseline 在真实子进程链上生效。替身只替代第三方 coverage CLI，
     被测对象是仓库里真实的 coverage-gate.py + tests/run-local.py。

本机 conda 没有 coverage 包（运行期零依赖，不装包）；真实百分比由 CI
coverage-ratchet job 采集。本测试零第三方依赖、不联网。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.apps import coverage_gate as CG  # noqa: E402

SCRIPT = ROOT / "scripts" / "coverage-gate.py"

_ok = 0
_bad: list[str] = []


def check(name: str, cond, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}　{detail}")
    return bool(cond)


def _write(path: Path, obj) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(obj, str):
        path.write_text(obj, encoding="utf-8")
    else:
        path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    return path


def _cov_json(files: dict) -> dict:
    return {"meta": {}, "files": files, "totals": {"percent_covered": 99.9}}


def _run_cli(args: list[str], cwd: Path | None = None,
             env_extra: dict | None = None, env_drop: tuple[str, ...] = (),
             python_flags: tuple[str, ...] = (), timeout: int = 120):
    env = dict(os.environ)
    for k in env_drop:
        env.pop(k, None)
    env.update(env_extra or {})
    return subprocess.run(
        [sys.executable, *python_flags, str(SCRIPT), *args],
        cwd=str(cwd or ROOT), env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout)


# ---------------------------------------------------------------- A 解析
def parse_checks(tmp: Path) -> None:
    print("[A] coverage JSON 解析")
    data = _cov_json({
        "src/agent_stack/a.py": {
            "executed_lines": [1, 2, 3, 4, 5, 6, 7, 8],
            "missing_lines": [9, 10],
            "summary": {"covered_lines": 8, "num_statements": 10,
                        "percent_covered": 80.0},
        },
        "src/agent_stack/sub/b.py": {
            "executed_lines": [1, 2],
            "missing_lines": [3, 4],
        },
        "tests/unit/test_x.py": {
            "summary": {"covered_lines": 100, "num_statements": 100},
        },
        "scripts/tool.py": {
            "executed_lines": [1],
            "missing_lines": [],
        },
    })
    m = CG.parse_coverage_json(data)
    check("只汇总 src/agent_stack 文件（忽略 tests/scripts/totals）",
          m["files"] == 2 and m["covered_lines"] == 10
          and m["num_statements"] == 14, str(m))
    check("百分比按 file 行数加权计算（不取 totals 的 99.9）",
          m["percent"] == 71.43 and abs(m["percent_exact"] - 1000 / 14) < 1e-6,
          f"{m['percent']} / {m['percent_exact']}")
    check("summary 缺失时回退 executed+missing",
          m["per_file"]["src/agent_stack/sub/b.py"]["covered_lines"] == 2
          and m["per_file"]["src/agent_stack/sub/b.py"]["num_statements"] == 4)

    win = _cov_json({
        "C:\\work\\repo\\src\\agent_stack\\w.py": {
            "summary": {"covered_lines": 3, "num_statements": 6}},
        "./src/agent_stack/rel.py": {
            "summary": {"covered_lines": 1, "num_statements": 4}},
        "/abs/checkout/src/agent_stack/deep/x.py": {
            "summary": {"covered_lines": 1, "num_statements": 1}},
    })
    mw = CG.parse_coverage_json(win)
    check("Windows 反斜杠/绝对路径前缀/./ 均归一为仓库相对键",
          set(mw["per_file"]) == {
              "src/agent_stack/w.py", "src/agent_stack/rel.py",
              "src/agent_stack/deep/x.py"}, str(sorted(mw["per_file"])))
    check("归一后汇总数值正确（5/11）",
          mw["covered_lines"] == 5 and mw["num_statements"] == 11)

    bad_cases = [
        ("顶层不是对象", []),
        ("缺 files", {"totals": {}}),
        ("空 files", {"files": {}}),
        ("无 scope 内文件", _cov_json({"tests/a.py": {
            "summary": {"covered_lines": 1, "num_statements": 1}}})),
        ("covered > statements", _cov_json({"src/agent_stack/a.py": {
            "summary": {"covered_lines": 5, "num_statements": 2}}})),
        ("数值为负", _cov_json({"src/agent_stack/a.py": {
            "summary": {"covered_lines": -1, "num_statements": 2}}})),
        ("条目缺统计字段", _cov_json({"src/agent_stack/a.py": {"foo": 1}})),
        ("文件条目不是对象", _cov_json({"src/agent_stack/a.py": [1, 2]})),
        ("statements 为 0", _cov_json({"src/agent_stack/a.py": {
            "summary": {"covered_lines": 0, "num_statements": 0}}})),
    ]
    for label, payload in bad_cases:
        try:
            CG.parse_coverage_json(payload)
            ok = False
        except CG.GateError:
            ok = True
        check(f"坏输入 fail-closed：{label}", ok)


# ------------------------------------------------------------ B 棘轮与基线
def ratchet_checks(tmp: Path) -> None:
    print("[B] 棘轮判定与基线")
    d = CG.decide_ratchet(42.5, 40.0)
    check("高于基线 → ok 且 delta 为正",
          d["status"] == "ok" and d["enforced"] and d["delta"] == 2.5, str(d))
    d = CG.decide_ratchet(40.0, 40.0)
    check("等于基线 → ok（不倒退就过）", d["status"] == "ok" and d["delta"] == 0.0)
    d = CG.decide_ratchet(39.99, 40.0)
    check("低于基线 → regressed",
          d["status"] == "regressed" and d["enforced"] and d["delta"] == -0.01)
    d = CG.decide_ratchet(39.9999, 40.0)
    check("临界边界（看似四舍五入到 40.00 仍低于基线）→ regressed",
          d["status"] == "regressed", str(d))
    d = CG.decide_ratchet(10.0, None)
    check("基线 null → provisional 且不启用阈值",
          d["status"] == "provisional" and not d["enforced"] and d["delta"] is None)

    check("floor_percent 向下取两位（不虚高）",
          CG.floor_percent(41.239) == 41.23
          and CG.floor_percent(41.2) == 41.2
          and CG.floor_percent(100.0) == 100.0)

    good = _write(tmp / "base-ok.json", {
        "schema": 1, "scope": "src/agent_stack", "metric": "line_percent",
        "percent": 41.25})
    check("合法基线可读", CG.load_baseline(good)["percent"] == 41.25)
    null_base = _write(tmp / "base-null.json", {
        "schema": 1, "scope": "src/agent_stack", "percent": None})
    check("percent=null 的 provisional 基线可读",
          CG.load_baseline(null_base)["percent"] is None)

    bad_bases = {
        "缺失文件": None,
        "坏 JSON": "{not json",
        "顶层数组": "[]",
        "schema 错": json.dumps({"schema": 2, "scope": "src/agent_stack",
                               "percent": 1.0}),
        "scope 错": json.dumps({"schema": 1, "scope": "src",
                              "percent": 1.0}),
        "metric 错": json.dumps({"schema": 1, "scope": "src/agent_stack",
                               "metric": "branch", "percent": 1.0}),
        "percent 越界": json.dumps({"schema": 1, "scope": "src/agent_stack",
                                 "percent": 100.5}),
        "percent 负数": json.dumps({"schema": 1, "scope": "src/agent_stack",
                                 "percent": -0.1}),
        "percent 字符串": json.dumps({"schema": 1, "scope": "src/agent_stack",
                                   "percent": "40"}),
        "percent 布尔": json.dumps({"schema": 1, "scope": "src/agent_stack",
                                 "percent": True}),
    }
    for label, content in bad_bases.items():
        path = tmp / "bad-base.json"
        if content is None:
            path.unlink(missing_ok=True)
        else:
            _write(path, content)
        try:
            CG.load_baseline(path)
            ok = False
        except CG.GateError:
            ok = True
        check(f"坏基线 fail-closed：{label}", ok)

    # --update-baseline 行为（函数层，固定日期避免跨午夜抖动）
    measure = {"scope": "src/agent_stack", "files": 3, "covered_lines": 412,
               "num_statements": 1000, "percent": 41.2,
               "percent_exact": 41.2399}
    bpath = tmp / "new-baseline.json"
    ok_u, msg = CG.update_baseline(bpath, measure, today="2026-12-30")
    payload = json.loads(bpath.read_text(encoding="utf-8"))
    check("首次写入基线：向下取整 41.23 且带口径字段",
          ok_u and payload["percent"] == 41.23
          and payload["schema"] == 1 and payload["scope"] == "src/agent_stack"
          and payload["metric"] == "line_percent"
          and payload["covered_lines"] == 412
          and payload["num_statements"] == 1000
          and payload["updated"] == "2026-12-30", str(payload))

    lower = {**measure, "covered_lines": 300, "percent_exact": 30.0}
    ok_l, msg_l = CG.update_baseline(bpath, lower)
    check("默认拒绝下调基线且文件不变",
          not ok_l and "拒绝下调" in msg_l
          and json.loads(bpath.read_text(encoding="utf-8"))["percent"] == 41.23)
    ok_a, _ = CG.update_baseline(bpath, lower, allow_decrease=True)
    check("--allow-decrease 显式允许下调",
          ok_a and json.loads(bpath.read_text(encoding="utf-8"))["percent"] == 30.0)

    higher = {**measure, "covered_lines": 500, "percent_exact": 50.0}
    ok_h, _ = CG.update_baseline(bpath, higher)
    check("上调基线直接通过",
          ok_h and json.loads(bpath.read_text(encoding="utf-8"))["percent"] == 50.0)


# ----------------------------------------------------- C 引导与 CLI（from-json）
def instrumentation_checks(tmp: Path) -> None:
    print("[C] 采样引导与 CLI（--from-json）")
    work = tmp / "work"
    work.mkdir()
    inst = CG.build_instrumentation(work, root=ROOT)
    rc_text = inst["rcfile"].read_text(encoding="utf-8")
    boot_text = (inst["boot_dir"] / "sitecustomize.py").read_text(encoding="utf-8")

    def _rc_value(key: str) -> str:
        for _line in rc_text.splitlines():
            _s = _line.strip()
            if _s.startswith(key + " ="):
                return _s.split("=", 1)[1].strip()
        return ""

    # 实现统一写 POSIX 风格绝对路径（coverage 配置在 Windows 也认正斜杠），
    # 因此这里按 Path 语义比较，而不是拿 Windows 反斜杠的 str(work) 做子串：
    # 否则 Windows CI 上 data_file = C:/... 与 str(work)=C:\... 永不相等。
    _source_val = _rc_value("source")
    _data_val = _rc_value("data_file")
    check("coveragerc：行覆盖 + 并行 + 绝对 source/data_file",
          "branch = False" in rc_text and "parallel = True" in rc_text
          and "source = " in rc_text and "src/agent_stack" in rc_text
          and "data_file = " in rc_text
          and Path(_source_val).resolve()
          == (ROOT / "src" / "agent_stack").resolve()
          and Path(_data_val).resolve()
          == (work / ".coverage").resolve()
          and Path(_data_val).is_absolute(),
          rc_text)
    check("sitecustomize 仅在 coverage 可导入时 process_startup",
          "import coverage" in boot_text
          and "coverage.process_startup()" in boot_text
          and "except ImportError" in boot_text)
    envs = inst["env"]
    check("注入环境变量齐全且绝对路径",
          envs["COVERAGE_PROCESS_START"] == str(inst["rcfile"])
          and envs["COVERAGE_FILE"] == str(inst["data_file"])
          and envs["AGENT_STACK_COVERAGE_BOOT_DIR"] == str(inst["boot_dir"])
          and Path(envs["COVERAGE_PROCESS_START"]).is_absolute())

    check("coverage_available：探针缺失 → False",
          CG.coverage_available(lambda name: None) is False)
    check("coverage_available：探针命中 → True",
          CG.coverage_available(lambda name: object()) is True)

    fake_spec = SimpleNamespace(submodule_search_locations=["/tmp/covlib/coverage"])
    check("coverage_lib_dir：解释器前缀外的临时解包目录需注入",
          CG.coverage_lib_dir(lambda name: fake_spec)
          == str(Path("/tmp/covlib").resolve()))
    under_prefix = os.path.join(sys.prefix, "lib", "site-packages", "coverage")
    sys_spec = SimpleNamespace(submodule_search_locations=[under_prefix])
    check("coverage_lib_dir：site-packages 内无需注入",
          CG.coverage_lib_dir(lambda name: sys_spec) is None)
    check("coverage_lib_dir：无 coverage → None",
          CG.coverage_lib_dir(lambda name: None) is None)

    # coverage 缺失路径：-E -S 屏蔽 site-packages 与 PYTHONPATH，必然缺包
    proc = _run_cli(
        ["--tests-pattern", "test-eol", "--baseline",
         str(tmp / "never-written.json")],
        python_flags=("-E", "-S"), timeout=60)
    check("缺 coverage 时明确报错并退出 2（不跑测试、不写基线）",
          proc.returncode == 2 and "没有 coverage 包" in proc.stderr
          and not (tmp / "never-written.json").exists(),
          f"rc={proc.returncode} err={proc.stderr[-200:]}")
    ns = SimpleNamespace(tests_pattern="test-eol", json=False, keep_temp=False)
    rc_cm, meas_cm, _ = CG.collect_measure(ns, probe=lambda name: None)
    check("collect_measure 探针缺失 → (2, None, None)",
          rc_cm == 2 and meas_cm is None)

    # --from-json 完整 CLI
    report = _write(tmp / "cov.json", _cov_json({
        "src/agent_stack/a.py": {
            "summary": {"covered_lines": 40, "num_statements": 100}},
        "src/agent_stack/b.py": {
            "summary": {"covered_lines": 1, "num_statements": 100}},
    }))  # 41/200 = 20.5%
    base20 = _write(tmp / "b20.json", {
        "schema": 1, "scope": "src/agent_stack", "percent": 20.5})
    base21 = _write(tmp / "b21.json", {
        "schema": 1, "scope": "src/agent_stack", "percent": 21.0})
    nullb = _write(tmp / "bnull.json", {
        "schema": 1, "scope": "src/agent_stack", "percent": None})

    p = _run_cli(["--from-json", str(report), "--baseline", str(base20)])
    check("CLI：测量 == 基线 → rc0 且打印百分比",
          p.returncode == 0 and "20.50%" in p.stdout
          and "通过" in p.stdout, f"rc={p.returncode} out={p.stdout}")
    p = _run_cli(["--from-json", str(report), "--baseline", str(base21)])
    check("CLI：测量 < 基线 → rc1 且报回退",
          p.returncode == 1 and "回退" in p.stdout
          and "21.00%" in p.stdout, f"rc={p.returncode} out={p.stdout}")
    p = _run_cli(["--from-json", str(report), "--baseline", str(nullb)])
    check("CLI：基线 null → rc0 仅报告（provisional）",
          p.returncode == 0 and "未建立" in p.stdout
          and "20.50%" in p.stdout, f"rc={p.returncode} out={p.stdout}")
    p = _run_cli(["--from-json", str(report), "--baseline",
                  str(tmp / "missing.json")])
    check("CLI：基线缺失 → rc2 fail-closed",
          p.returncode == 2 and "基线文件不存在" in p.stderr,
          f"rc={p.returncode} err={p.stderr}")
    p = _run_cli(["--from-json", str(tmp / "nope.json"), "--baseline", str(base20)])
    check("CLI：--from-json 文件不存在 → rc2",
          p.returncode == 2 and "读取/解析" in p.stderr, f"rc={p.returncode}")
    bad_json = _write(tmp / "bad.json", "{broken")
    p = _run_cli(["--from-json", str(bad_json), "--baseline", str(base20)])
    check("CLI：坏 coverage JSON → rc2", p.returncode == 2)

    # --json 输出：stdout 必须是纯净 JSON
    summary_path = tmp / "summary.json"
    p = _run_cli(["--from-json", str(report), "--baseline", str(base21),
                  "--json", "--summary-json", str(summary_path)])
    try:
        parsed = json.loads(p.stdout)
        json_ok = isinstance(parsed, dict)
    except json.JSONDecodeError:
        parsed = {}
        json_ok = False
    check("CLI：--json stdout 为纯 JSON 且含裁决字段",
          p.returncode == 1 and json_ok
          and parsed.get("status") == "regressed"
          and parsed.get("percent") == 20.5
          and parsed.get("baseline_percent") == 21.0
          and parsed.get("scope") == "src/agent_stack",
          f"rc={p.returncode} out={p.stdout[:200]}")
    check("CLI：--summary-json 与 stdout 同源",
          summary_path.is_file()
          and json.loads(summary_path.read_text(encoding="utf-8"))["status"]
          == "regressed")

    # --update-baseline 经 CLI：null→建立；下调默认拒绝；--allow-decrease 允许
    upd = tmp / "cli-baseline.json"
    shutil.copyfile(nullb, upd)
    p = _run_cli(["--from-json", str(report), "--baseline", str(upd),
                  "--update-baseline"])
    check("CLI：--update-baseline 从 null 建立基线 20.5",
          p.returncode == 0
          and json.loads(upd.read_text(encoding="utf-8"))["percent"] == 20.5,
          f"rc={p.returncode} out={p.stdout} err={p.stderr}")
    low_report = _write(tmp / "cov-low.json", _cov_json({
        "src/agent_stack/a.py": {
            "summary": {"covered_lines": 10, "num_statements": 100}},
    }))  # 10.0%
    p = _run_cli(["--from-json", str(low_report), "--baseline", str(upd),
                  "--update-baseline"])
    check("CLI：--update-baseline 默认拒绝下调（rc1 且基线不变）",
          p.returncode == 1 and "拒绝下调" in p.stderr
          and json.loads(upd.read_text(encoding="utf-8"))["percent"] == 20.5,
          f"rc={p.returncode} err={p.stderr}")
    p = _run_cli(["--from-json", str(low_report), "--baseline", str(upd),
                  "--update-baseline", "--allow-decrease"])
    check("CLI：--allow-decrease 下调成功",
          p.returncode == 0
          and json.loads(upd.read_text(encoding="utf-8"))["percent"] == 10.0,
          f"rc={p.returncode} err={p.stderr}")


# ------------------------------------------------- D 端到端接线（迷你仓库+替身）
FAKE_COVERAGE_INIT = '''"""测试替身：只实现 coverage-gate 用到的最小协议。"""
import glob
import json
import os
import shutil
import sys


def process_startup():
    data_file = os.environ.get("COVERAGE_FILE", "")
    boot = os.environ.get("AGENT_STACK_COVERAGE_BOOT_DIR", "")
    rc = os.environ.get("COVERAGE_PROCESS_START", "")
    if not data_file:
        return
    with open(data_file + ".part.%d" % os.getpid(), "w", encoding="utf-8") as fh:
        json.dump({"pid": os.getpid(), "argv0": sys.argv[0],
                   "rc": rc, "boot": boot}, fh)
    if boot:
        with open(os.path.join(boot, "started.log"), "a", encoding="utf-8") as fh:
            fh.write("argv0=%s rc=%s\\n" % (sys.argv[0], rc))


def main():
    args = sys.argv[1:]
    data_file = os.environ.get("COVERAGE_FILE", "")
    if args[:1] == ["combine"]:
        parts = sorted(glob.glob(data_file + ".part.*"))
        if not parts:
            print("No data to combine", file=sys.stderr)
            return 1
        report = {
            "meta": {"parts": len(parts)},
            "totals": {"percent_covered": 99.0},
            "files": {
                "src/agent_stack/probe.py": {
                    "executed_lines": [1, 2, 3, 4],
                    "missing_lines": [5, 6],
                    "summary": {"covered_lines": 4, "num_statements": 6},
                },
                "tests/test_probe.py": {
                    "summary": {"covered_lines": 9, "num_statements": 9},
                },
            },
        }
        with open(data_file + ".combined.json", "w", encoding="utf-8") as fh:
            json.dump(report, fh)
        for p in parts:
            os.remove(p)
        return 0
    if args[:1] == ["json"]:
        if "-o" not in args:
            print("missing -o", file=sys.stderr)
            return 2
        blob = data_file + ".combined.json"
        if not os.path.isfile(blob):
            print("no combined data", file=sys.stderr)
            return 1
        shutil.copyfile(blob, args[args.index("-o") + 1])
        return 0
    print("unsupported args: %r" % (args,), file=sys.stderr)
    return 2
'''

FAKE_COVERAGE_MAIN = '''from . import main

raise SystemExit(main())
'''


def _make_mini_repo(tmp: Path) -> tuple[Path, Path]:
    mini = tmp / "mini"
    (mini / "scripts").mkdir(parents=True)
    (mini / "tests").mkdir()
    # 迷你仓库带真实 src 副本（薄壳脚本经 agent_stack.apps/ports 执行）。
    shutil.copytree(ROOT / "src", mini / "src",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    shutil.copyfile(SCRIPT, mini / "scripts" / "coverage-gate.py")
    shutil.copyfile(ROOT / "tests" / "run-local.py",
                    mini / "tests" / "run-local.py")
    _write(mini / "tests" / "test_probe.py", "print('probe ok')\n")
    # run-local 启动前会预检 EXPLICIT_UNIT_TEST_FILES 存在；迷你仓库补齐占位。
    (mini / "tests" / "unit").mkdir()
    for name in ("test_prompt_eval.py", "test_pilot_package.py",
                 "test_benchmark_contracts.py",
                 "test_trajectory_annotation.py"):
        _write(mini / "tests" / "unit" / name, "print('unit stub ok')\n")
    fakecov = tmp / "fakecov"
    _write(fakecov / "coverage" / "__init__.py", FAKE_COVERAGE_INIT)
    _write(fakecov / "coverage" / "__main__.py", FAKE_COVERAGE_MAIN)
    return mini, fakecov


def _clean_env(fakecov: Path) -> dict:
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("COVERAGE_", "AGENT_STACK_COVERAGE_",
                                "AGENT_STACK_TEST_", "AGENT_STACK_HOME",
                                "AGENT_STACK_TOPICS"))}
    env["PYTHONPATH"] = str(fakecov)
    return env


def e2e_checks(tmp: Path) -> None:
    print("[D] 端到端接线（迷你仓库 + coverage 协议替身）")
    mini, fakecov = _make_mini_repo(tmp)
    script = mini / "scripts" / "coverage-gate.py"
    env = _clean_env(fakecov)

    def run(args: list[str]):
        return subprocess.run(
            [sys.executable, str(script), *args], cwd=str(mini), env=env,
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=180)

    base_ok = _write(tmp / "mini-base-ok.json", {
        "schema": 1, "scope": "src/agent_stack", "percent": 66.66})
    summary_path = tmp / "mini-summary.json"
    p = run(["--tests-pattern", "test_probe", "--baseline", str(base_ok),
             "--json", "--summary-json", str(summary_path), "--keep-temp"])
    try:
        summary = json.loads(p.stdout)
    except json.JSONDecodeError:
        summary = {}
    check("端到端：采集→combine→json→棘轮 通过（66.67% = 4/6 仅 scope 内）",
          p.returncode == 0 and summary.get("status") == "ok"
          and summary.get("percent") == 66.67
          and summary.get("covered_lines") == 4
          and summary.get("num_statements") == 6
          and summary.get("tests_rc") == 0,
          f"rc={p.returncode} out={p.stdout[:300]} err={p.stderr[-400:]}")
    check("端到端：--json 时进度信息走 stderr（stdout 只有 JSON）",
          "覆盖率采集" in p.stderr and "覆盖率采集" not in p.stdout)
    m_dir = None
    for line in p.stderr.splitlines():
        mark = "保留临时采样目录："
        if mark in line:
            m_dir = Path(line.split(mark, 1)[1].strip().rstrip("）"))
    log_path = (m_dir / "covboot" / "started.log") if m_dir else None
    started = log_path.read_text(encoding="utf-8") if (
        log_path and log_path.is_file()) else ""
    check("端到端：测试子进程真的导入了 sitecustomize（run-local 透传生效）",
          "test_probe.py" in started and "coveragerc" in started
          and m_dir is not None and (m_dir / "coveragerc").is_file(),
          f"started={started[:200]!r} dir={m_dir}")
    if m_dir and m_dir.exists():
        shutil.rmtree(m_dir, ignore_errors=True)

    base_fail = _write(tmp / "mini-base-fail.json", {
        "schema": 1, "scope": "src/agent_stack", "percent": 70.0})
    p = run(["--tests-pattern", "test_probe", "--baseline", str(base_fail),
             "--json"])
    try:
        s_fail = json.loads(p.stdout)
    except json.JSONDecodeError:
        s_fail = {}
    check("端到端：低于基线 → rc1 regressed",
          p.returncode == 1 and s_fail.get("status") == "regressed"
          and abs(s_fail.get("delta", 0) + 3.3333) < 0.01,
          f"rc={p.returncode} out={p.stdout[:200]} err={p.stderr[-300:]}")

    upd_base = tmp / "mini-base-new.json"
    p = run(["--tests-pattern", "test_probe", "--baseline", str(upd_base),
             "--update-baseline"])
    check("端到端：--update-baseline 测量后写基线（向下取整 66.66）",
          p.returncode == 0 and upd_base.is_file()
          and json.loads(upd_base.read_text(encoding="utf-8"))["percent"] == 66.66,
          f"rc={p.returncode} err={p.stderr[-300:]}")

    p = run(["--tests-pattern", "zzz-no-such-test", "--baseline", str(base_ok)])
    check("端到端：无任何采样数据时 combine 失败 → rc2 fail-closed",
          p.returncode == 2 and "combine" in p.stderr,
          f"rc={p.returncode} out={p.stdout[-200:]} err={p.stderr[-300:]}")


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="covgate-test-") as raw:
        tmp = Path(raw)
        parse_checks(tmp)
        ratchet_checks(tmp)
        instrumentation_checks(tmp)
        e2e_checks(tmp)
    print(f"\n{_ok} 通过 / {len(_bad)} 失败")
    if _bad:
        print("失败：", "、".join(_bad))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
