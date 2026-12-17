#!/usr/bin/env python3
"""paper_datasets 单测 —— paper-2027 R3 数据集适配器（零网络，本地 fixture）。

钉住的行为（模块 docstring + PREREGISTRATION.md R3）：
  [A] 统一 schema 逐字段合法：mbpp/humaneval/swebench_lite 适配产物全部过
      validate_task；dataset 形如 name@r3-<commit8>；goal 带 MARBLE 场景
      包装；artifacts 形状正确、sha 与内容吻合
  [B] manifest 幂等：同内容二次下载 = 零网络（fetch 计数不增）、manifest 字节
      不变；磁盘文件被改坏 → 只重拉损坏文件并复原，registered_at 不漂；
      SWE-bench rows 拼装对 num_rows_total 漂移拒绝入库
  [C] seed 确定性：同 (dataset, seed) 同题序（与 n 无关 → n=3 嵌套于 n=6 同
      stratum 前缀）；不同 seed 选题不同；n=3 → easy/medium/hard 恰各 1；
      n<=0 / 池小于 n 显式 ValueError（报错带池量）
  [D] SWE-bench FAIL_TO_PASS/PASS_TO_PASS 字符串二次解析：list / JSON 串 /
      逗号串 / None / 空串五种形状全收敛为 list[str]
  [E] 预算帽默认值：BUDGET_TOKENS_DEFAULT == 5000000 == docstring 示例值
  [F] 数据不可用显式报错：未下载/被改动/形状异常 → DatasetNotAvailable
      （绝不静默）
  [G] 验收命令生成：MBPP 测试文件落位名与 verify 引用一致、sha 防改卷校验
      与 artifact 内容吻合；生成的测试文件用合法 solution 真跑通过、坏
      solution 真跑红（子进程）；HumanEval check() 风格命令语义真跑通过
  [H] ARM 过滤：纯 Python repo（django/requests/sympy）arm_try=True，
      C 扩展 repo（matplotlib）与未知 repo False；build_tasks 默认剔除
      不可试实例；workspace_setup 记录 clone/checkout 口径与偏差
  [I] validate_task 负向：坏 goal/坏 verify_commands/坏 difficulty/坏
      budget_tokens/路径分隔符 id/坏 artifacts 逐项拒收
  [J] select 输出字节级可复现（meta 无时间戳）；CLI 对 tau2_bench 拒绝
      select（rc=2，loader-only 集成缓行）
  [K] tau2 loader：fixture 数据 → tasks/policy 读取正确、version 钉死；
      坏 domain 名显式报错
  [L] 模块自证：docstring 含统一 schema 键、SWE-bench 偏差声明段、MARBLE
      结构发现；源 tag 一律 r3-<commit8>

全部离线：fetch 一律注入假字节；子进程用 sys.executable；不碰真实
~/life/eval/paper/datasets（root 全部走 tempfile）。
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "scripts"))

os.environ.setdefault("AGENT_STACK_TEST", "1")

from _fixtures import Harness  # noqa: E402

import paper_datasets as PD  # noqa: E402

h = Harness("paper_datasets（paper-2027 R3 权威数据集适配器）")


def expect_raises(label: str, needle: str, fn, exc_type) -> None:
    """负向用例：必须抛指定异常且消息含 needle；不抛=记红（不许静默）。"""
    try:
        fn()
    except exc_type as exc:
        h.check(label, needle in str(exc), f"消息缺 {needle!r}：{str(exc)[:120]}")
        return
    h.check(label, False, "未抛错")


# ── fixture 构造（形状与真实下载文件一致，内容缩小）────────────────────────────
def _mbpp_records() -> list[dict]:
    """9 题：3/3/3 分层（score=100×断言数+题面长度，三档互不重叠）。"""
    out = []
    for i in range(1, 10):
        if i <= 3:
            n_tests, pad = 3, 20
        elif i <= 6:
            n_tests, pad = 4, 40
        else:
            n_tests, pad = 5, 60
        prompt = f"Write a function to solve problem {i}. " + "x" * max(pad - 38, 0)
        out.append({
            "source_file": f" Synthetic_Math_Data_{i}.json",
            "task_id": 600 + i,
            "prompt": prompt,
            "code": f"def {'_' if i == 2 else ''}sol_{i}(a, b):\n    return a + b\n",
            "test_imports": ["import math"] if i == 2 else [],
            "test_list": [f"assert {'_' if i == 2 else ''}sol_{i}({a},{b}) == {a + b}"
                          for a, b in ((1, 2), (3, 4), (5, 6), (7, 8), (9, 10))[:n_tests]],
        })
    return out


def _humaneval_records() -> list[dict]:
    """3 题；rec1 复刻官方 HumanEval/32 形态——test 引用 prompt 里的辅助函数。"""
    recs = []
    specs = [
        ("add_two", "def add_two(n):\n", 1, 2, ""),
        ("is_even", "def _half(n):\n    return n // 2\n\n\ndef is_even(n):\n", 2, 4,
         "    assert candidate(_half(4)) is True\n"),
        ("fib_small", "def fib_small(n):\n", 3, 10, ""),
    ]
    for i, (entry, sig, n_asserts, doc_lines, extra_test) in enumerate(specs):
        prompt = (sig
                  + f'    """Check problem {i}.\n\n'
                  + "\n".join(f"    note line {k}" for k in range(doc_lines))
                  + '\n    """\n')
        test = ("def check(candidate):\n"
                + extra_test
                + "\n".join(f"    assert candidate({k}) is not None"
                            for k in range(n_asserts)) + "\n")
        recs.append({"task_id": f"HumanEval/{i}", "prompt": prompt, "test": test,
                     "entry_point": entry, "canonical_solution": "    pass\n",
                     "declaration": ""})
    return recs


def _swebench_rows() -> list[dict]:
    """5 实例：4 个 ARM 可试（django/psf-requests/sympy + pad 用量）+ 2 不可试。

    repo 名与实测分布一致（requests 挂在 psf/requests）。
    """
    def row(iid, repo, f2p, p2p, pad):
        return {"instance_id": iid, "repo": repo,
                "base_commit": "0" * 39 + "1",
                "problem_statement": f"Fix the bug #{iid}. " + "detail " * (pad - 7),
                "test_patch": "diff --git a/tests/x.py b/tests/x.py", "patch": "diff",
                "environment_setup_commit": "2" * 39 + "3",
                "version": "4.2",
                "FAIL_TO_PASS": f2p, "PASS_TO_PASS": p2p}
    return [
        row("django__django-123", "django/django",
            ["tests/orm.py::test_lookup"], ["tests/orm.py::test_base"], 100),
        row("matplotlib__mpl-456", "matplotlib/matplotlib",
            json.dumps(["lib/tests.py::test_c"]),
            "lib/a.py::t1, lib/a.py::t2", 120),
        row("requests__requests-789", "psf/requests",
            ["tests/test_basic.py::test_auth"], ["tests/test_basic.py::test_get"], 300),
        row("sympy__sympy-1011", "sympy/sympy",
            json.dumps(["sympy/solvers/tests/test_solver.py::test_a"]),
            None, 500),
        row("unknown__repo-1313", "unknown/repox",
            [], [], 80),
    ]


def _fake_fetch(routes: dict[str, bytes], calls: list[str]):
    def fetch(url: str, timeout: int = 300) -> bytes:
        calls.append(url)
        if url not in routes:
            raise RuntimeError(f"fake fetch：未登记的 URL {url}")
        return routes[url]
    return fetch


def _sha(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


# ── [A] 统一 schema 逐字段合法 ────────────────────────────────────────────────
print("\n[A] 统一 schema 逐字段合法")
MBPP_TASKS = PD.adapt_mbpp(_mbpp_records(), PD.SOURCES["mbpp"]["tag"])
HE_TASKS = PD.adapt_humaneval(_humaneval_records(), PD.SOURCES["humaneval"]["tag"])
SWE_TASKS = PD.adapt_swebench(_swebench_rows(), PD.SOURCES["swebench_lite"]["tag"])
h.check("mbpp 9 题全部通过 validate_task",
        len(MBPP_TASKS) == 9 and all(not PD.validate_task(t) for t in MBPP_TASKS))
h.check("humaneval 3 题全部通过 validate_task",
        len(HE_TASKS) == 3 and all(not PD.validate_task(t) for t in HE_TASKS))
h.check("swebench 5 题全部通过 validate_task",
        len(SWE_TASKS) == 5 and all(not PD.validate_task(t) for t in SWE_TASKS))
t0 = MBPP_TASKS[0]
h.check("dataset 字段形如 name@r3-<commit8>",
        t0["dataset"] == f"mbpp@{PD.SOURCES['mbpp']['tag']}"
        and len(PD.SOURCES["mbpp"]["tag"]) == 11)
h.check("goal 带 MARBLE 场景包装（Software Development Task + scene# + 协作关系）",
        "Software Development Task" in t0["goal"] and "scene#" in t0["goal"]
        and "collaborates with" in t0["goal"])
h.check("artifacts 形状 {path, content, sha256} 且 sha 与内容吻合",
        all(a["sha256"] == _sha(a["content"])
            for t in MBPP_TASKS + HE_TASKS for a in t["artifacts"]))
h.check("id 带数据集前缀且不含路径分隔符",
        all("/" not in t["id"] and t["id"].startswith("mbpp-") for t in MBPP_TASKS)
        and all(t["id"].startswith("humaneval-HumanEval_") for t in HE_TASKS)
        and all(t["id"].startswith("swebench-lite-") for t in SWE_TASKS))
h.check("difficulty 三档齐全（mbpp 9 题分层 3/3/3）",
        [sum(1 for t in MBPP_TASKS if t["difficulty"] == s) for s in PD.STRATA]
        == [3, 3, 3])

# ── [E] 预算帽默认值 ──────────────────────────────────────────────────────────
print("\n[E] 预算帽默认值")
h.check("BUDGET_TOKENS_DEFAULT == 5000000（docstring 示例值）",
        PD.BUDGET_TOKENS_DEFAULT == 5_000_000 == PD.SCHEMA_BUDGET_EXAMPLE)
h.check("每题 budget_tokens == 默认值且为正整数",
        all(t["budget_tokens"] == PD.BUDGET_TOKENS_DEFAULT
            for t in SWE_TASKS + HE_TASKS + MBPP_TASKS))

# ── [D] PASS_TO_PASS 字符串二次解析 ───────────────────────────────────────────
print("\n[D] SWE-bench FAIL_TO_PASS/PASS_TO_PASS 字符串二次解析")
h.check("list 原样收敛", PD._maybe_json_list(["a::t1", "b::t2"]) == ["a::t1", "b::t2"])
h.check("JSON 编码字符串 → list",
        PD._maybe_json_list('["tests/x.py::test_a", "tests/y.py::test_b"]')
        == ["tests/x.py::test_a", "tests/y.py::test_b"])
h.check("逗号串 → split", PD._maybe_json_list("a.py::t1, a.py::t2")
        == ["a.py::t1", "a.py::t2"])
h.check("None / 空串 → []", PD._maybe_json_list(None) == [] and PD._maybe_json_list("") == [])
h.check("JSON 编码单个元素", PD._maybe_json_list('["a::b"]') == ["a::b"])
swe_by_id = {t["id"]: t for t in SWE_TASKS}
h.check("适配层实测：JSON 串 f2p 解析为 list",
        swe_by_id["swebench-lite-matplotlib__mpl-456"]["acceptance"]["fail_to_pass"]
        == ["lib/tests.py::test_c"])
h.check("适配层实测：逗号串 p2p 解析为 list",
        swe_by_id["swebench-lite-matplotlib__mpl-456"]["acceptance"]["pass_to_pass"]
        == ["lib/a.py::t1", "lib/a.py::t2"])
h.check("适配层实测：None p2p → 空表不炸",
        swe_by_id["swebench-lite-sympy__sympy-1011"]["acceptance"]["pass_to_pass"] == [])

# ── [G] 验收命令生成与真跑 ────────────────────────────────────────────────────
print("\n[G] 验收命令生成与真跑（子进程，零网络）")
mb = MBPP_TASKS[0]
test_art = mb["artifacts"][0]
h.check("MBPP verify 引用的测试文件名 == artifact path",
        test_art["path"] in mb["acceptance"]["verify_commands"][1]
        and test_art["path"] == f"test_mbpp_{mb['id'].split('-')[1]}.py")
h.check("MBPP sha 防改卷命令与 artifact sha 吻合",
        _sha(test_art["content"]) in mb["acceptance"]["verify_commands"][0])
he = HE_TASKS[0]
h.check("HumanEval verify 三条：check.py 防改卷 + run_check.py 防改卷 + python3 run_check.py",
        he["acceptance"]["verify_commands"][0].startswith("[ ")
        and "check.py" in he["acceptance"]["verify_commands"][0]
        and he["acceptance"]["verify_commands"][1].startswith("[ ")
        and "run_check.py" in he["acceptance"]["verify_commands"][1]
        and he["acceptance"]["verify_commands"][2] == "python3 run_check.py")
h.check("HumanEval check.py artifact == 官方 test 字段原文（加头注释）",
        he["artifacts"][0]["content"].endswith(_humaneval_records()[0]["test"] + "\n"))
h.check("HumanEval run_check.py 复刻 concat 语义（entry 入口在 runner 里）",
        f"check({he['meta']['entry_point']})" in he["artifacts"][1]["content"]
        and "exec(compile" in he["artifacts"][1]["content"]
        and "solution.py" in he["artifacts"][1]["content"]
        and "check.py" in he["artifacts"][1]["content"])
h.check("HumanEval solution.py artifact == 官方 prompt 原文（不泄参考答案）",
        he["artifacts"][2]["content"] == _humaneval_records()[0]["prompt"]
        and "canonical_solution" not in json.dumps(he))

with tempfile.TemporaryDirectory() as td:
    wd = Path(td) / "worktree"
    wd.mkdir()
    for a in mb["artifacts"]:
        (wd / a["path"]).write_text(a["content"], encoding="utf-8")
    (wd / "solution.py").write_text("def sol_1(a, b):\n    return a + b\n",
                                    encoding="utf-8")
    r = subprocess.run([sys.executable, "-B", test_art["path"]], cwd=wd,
                       capture_output=True, text=True)
    h.check("合法 solution → MBPP 测试文件真跑 rc=0",
            r.returncode == 0 and "checks passed" in r.stdout,
            f"rc={r.returncode} err={r.stderr[:120]}")
    (wd / "solution.py").write_text("def sol_1(a, b):\n    return a - b\n",
                                    encoding="utf-8")
    r2 = subprocess.run([sys.executable, "-B", test_art["path"]], cwd=wd,
                        capture_output=True, text=True)
    h.check("坏 solution → MBPP 测试文件真跑 rc!=0（验收真红；-B 防 pycache 盖改卷）",
            r2.returncode != 0, f"rc={r2.returncode} err={r2.stderr[:120]}")
    mb2 = MBPP_TASKS[1]                     # fixture i=2：函数名 _sol_2（下划线名）
    wd3 = Path(td) / "worktree-us"
    wd3.mkdir()
    for a in mb2["artifacts"]:
        (wd3 / a["path"]).write_text(a["content"], encoding="utf-8")
    (wd3 / "solution.py").write_text("def _sol_2(a, b):\n    return a + b\n",
                                     encoding="utf-8")
    r4 = subprocess.run([sys.executable, "-B", mb2["artifacts"][0]["path"]], cwd=wd3,
                        capture_output=True, text=True)
    h.check("下划线函数名（MBPP _sum 形态）经 globals().update 可判 rc=0",
            r4.returncode == 0, f"rc={r4.returncode} err={r4.stderr[:160]}")
    wd2 = Path(td) / "worktree-he"
    wd2.mkdir()
    for a in he["artifacts"]:
        (wd2 / a["path"]).write_text(a["content"], encoding="utf-8")
    (wd2 / "solution.py").write_text(
        _humaneval_records()[0]["prompt"] + "    return n + 1\n", encoding="utf-8")
    r3 = subprocess.run([sys.executable, "-B", "run_check.py"], cwd=wd2,
                        capture_output=True, text=True)
    h.check("HumanEval run_check.py 语义真跑 rc=0",
            r3.returncode == 0, f"rc={r3.returncode} err={r3.stderr[:120]}")
    # 官方 HumanEval/32 形态：test 引用 prompt 里的辅助函数 _half → concat 语义必须可见
    he2 = HE_TASKS[1]
    wd4 = Path(td) / "worktree-he-helper"
    wd4.mkdir()
    for a in he2["artifacts"]:
        (wd4 / a["path"]).write_text(a["content"], encoding="utf-8")
    (wd4 / "solution.py").write_text(
        _humaneval_records()[1]["prompt"] + "    return n % 2 == 0\n", encoding="utf-8")
    r5 = subprocess.run([sys.executable, "-B", "run_check.py"], cwd=wd4,
                        capture_output=True, text=True)
    h.check("辅助函数形态（HumanEval/32 同款）经 run_check.py 真跑 rc=0",
            r5.returncode == 0, f"rc={r5.returncode} err={r5.stderr[:160]}")

# ── [B] manifest 幂等 ────────────────────────────────────────────────────────
print("\n[B] manifest 幂等（假 fetch 注入，零网络）")
with tempfile.TemporaryDirectory() as td:
    root = Path(td) / "ds"
    calls: list[str] = []
    f0, f1 = PD.SOURCES["mbpp"]["files"]
    routes = {f0["url"]: json.dumps(_mbpp_records()).encode("utf-8"),
              f1["url"]: b'{"task_id": 1}\n{"task_id": 2}\n'}
    fetch = _fake_fetch(routes, calls)
    m1 = PD.download_dataset("mbpp", root, fetch=fetch)
    n1 = len(calls)
    h.check("首次下载逐文件落盘且 sha 记入 manifest",
            n1 == 2 and all((root / "mbpp" / m1["version"] / f["path"]).is_file()
                            for f in m1["files"]))
    blob1 = (root / "mbpp" / m1["version"] / "manifest.json").read_bytes()
    m2 = PD.download_dataset("mbpp", root, fetch=fetch)
    blob2 = (root / "mbpp" / m1["version"] / "manifest.json").read_bytes()
    h.check("二次下载零网络（fetch 计数不增）且 manifest 字节不变",
            len(calls) == n1 and blob1 == blob2 and m2 == m1)
    h.check("manifest 记 registered_at/counts/source URL",
            m1["counts"]["sanitized_tasks"] == 9
            and "raw.githubusercontent.com" in m1["files"][0]["url"]
            and "T" in m1["registered_at"])
    victim = root / "mbpp" / m1["version"] / "sanitized-mbpp.json"
    victim.write_bytes(b"corrupted")
    m3 = PD.download_dataset("mbpp", root, fetch=fetch)
    h.check("损坏文件只重拉该文件并复原（fetch +1，registered_at 不漂）",
            len(calls) == n1 + 1 and victim.read_bytes() == routes[f0["url"]]
            and m3["registered_at"] == m1["registered_at"])
    # SWE-bench rows 拼装：num_rows_total 漂移拒绝入库
    base_rows = _swebench_rows()
    rows300 = [dict(r) for r in base_rows * 60]
    page = {"num_rows_total": 300,
            "rows": [{"row_idx": i, "row": r} for i, r in enumerate(rows300)]}
    spec = PD.SOURCES["swebench_lite"]["files"][0]
    paged = {u: json.dumps(dict(page, rows=page["rows"][i * 100:(i + 1) * 100])).encode("utf-8")
             for i, u in enumerate(spec["page_urls"])}
    good = PD._assemble_swebench_rows(spec, _fake_fetch(paged, []))
    h.check("rows 拼装：3 页 × 100 行拼合为 300 行 JSONL（sort_keys 稳定）",
            len(good.decode("utf-8").splitlines()) == 300
            and good.decode("utf-8").splitlines()[0]
            == json.dumps(rows300[0], ensure_ascii=False, sort_keys=True))
    expect_raises("num_rows_total 漂移拒绝入库", "上游漂移",
                  lambda: PD._assemble_swebench_rows(
                      spec, lambda u, timeout=300: json.dumps(
                          dict(page, num_rows_total=299)).encode("utf-8")),
                  RuntimeError)

# ── [F] 数据不可用显式报错（不静默）───────────────────────────────────────────
print("\n[F] 数据不可用 → DatasetNotAvailable 显式报错")
with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    for label, fn in [("mbpp", lambda: PD.load_mbpp(root)),
                      ("humaneval", lambda: PD.load_humaneval(root)),
                      ("swebench_lite", lambda: PD.load_swebench_rows(root)),
                      ("marble_scenes", lambda: PD.load_marble_scenes(root)),
                      ("tau2", lambda: PD.load_tau2_domain(root, "retail"))]:
        expect_raises(f"{label} 未下载 → 显式报错", "download", fn, PD.DatasetNotAvailable)
    # 已下载但文件被改动 → 报"被改动"而非静默
    ds_root = Path(td) / "ds2"
    mb_spec = PD.SOURCES["mbpp"]
    ddir = ds_root / "mbpp" / mb_spec["tag"]
    ddir.mkdir(parents=True)
    raw = json.dumps(_mbpp_records()).encode("utf-8")
    (ddir / "sanitized-mbpp.json").write_bytes(raw)
    (ddir / "mbpp.jsonl").write_bytes(b"{}\n")
    manifest = {"name": "mbpp", "version": mb_spec["tag"], "registered_at": "T0",
                "counts": {}, "notes": [], "files": [
                    {"path": "sanitized-mbpp.json", "sha256": _sha(raw.decode("utf-8"))},
                    {"path": "mbpp.jsonl", "sha256": "deadbeef"}]}
    (ddir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    expect_raises("文件 sha 与 manifest 不符 → 显式报错", "被改动",
                  lambda: PD.load_mbpp(ds_root), PD.DatasetNotAvailable)
    # tau2 tasks.json 形状异常（dict 而非 list）→ 显式报错
    ds3 = Path(td) / "ds3"
    tdir = ds3 / "tau2_bench" / PD.SOURCES["tau2_bench"]["tag"]
    (tdir / "retail").mkdir(parents=True)
    (tdir / "retail" / "tasks.json").write_text('{"tasks": []}', encoding="utf-8")
    (tdir / "retail" / "policy.md").write_text("policy", encoding="utf-8")
    (tdir / "retail" / "db.json").write_text("{}", encoding="utf-8")
    tm = {"name": "tau2_bench", "version": PD.SOURCES["tau2_bench"]["tag"],
          "registered_at": "T0", "counts": {}, "notes": [], "files": [
              {"path": "retail/tasks.json", "sha256": _sha('{"tasks": []}')}]}
    (tdir / "manifest.json").write_text(json.dumps(tm), encoding="utf-8")
    expect_raises("tau2 tasks.json 形状异常 → 显式报错", "形状异常",
                  lambda: PD.load_tau2_domain(ds3, "retail"), PD.DatasetNotAvailable)

# ── [H] ARM 过滤 ─────────────────────────────────────────────────────────────
print("\n[H] SWE-bench ARM（aarch64）过滤")
arm = {t["id"]: t["meta"] for t in SWE_TASKS}
h.check("纯 Python repo arm_try=True",
        arm["swebench-lite-django__django-123"]["arm_try"] is True
        and arm["swebench-lite-requests__requests-789"]["arm_try"] is True
        and arm["swebench-lite-sympy__sympy-1011"]["arm_try"] is True)
h.check("C 扩展 repo 与未知 repo arm_try=False（保守缺省）",
        arm["swebench-lite-matplotlib__mpl-456"]["arm_try"] is False
        and arm["swebench-lite-unknown__repo-1313"]["arm_try"] is False)
h.check("workspace_setup 记录 clone+checkout 口径与 x86 偏差",
        "git clone" in arm["swebench-lite-django__django-123"]["arm_note"]
        or ("git clone" in swe_by_id["swebench-lite-django__django-123"]["workspace_setup"]
            and "checkout" in swe_by_id["swebench-lite-django__django-123"]["workspace_setup"]
            and "x86" in swe_by_id["swebench-lite-django__django-123"]["workspace_setup"]))
h.check("SWE-bench goal 为 problem_statement 原文（带 repo/base 指纹头）",
        _swebench_rows()[0]["problem_statement"]
        in swe_by_id["swebench-lite-django__django-123"]["goal"])
h.check("FAIL_TO_PASS 为空 → verify 为显式缺锚点标记",
        swe_by_id["swebench-lite-unknown__repo-1313"]["acceptance"]["verify_commands"]
        == ["echo 'no FAIL_TO_PASS recorded——该实例缺验收锚点，禁用'"])

with tempfile.TemporaryDirectory() as td:
    root = Path(td) / "ds"
    rows300 = [dict(r) for r in _swebench_rows() * 60]
    page = {"num_rows_total": 300,
            "rows": [{"row_idx": i, "row": r} for i, r in enumerate(rows300)]}
    spec = PD.SOURCES["swebench_lite"]["files"][0]
    calls: list[str] = []
    fetch = _fake_fetch({u: json.dumps(dict(page, rows=page["rows"][i:i + 100])).encode("utf-8")
                         for i, u in enumerate(spec["page_urls"])}, calls)
    PD.download_dataset("swebench_lite", root, fetch=fetch)
    tasks = PD.build_tasks("swebench_lite", root)
    h.check("build_tasks 默认过滤 → 只剩 arm_try 实例（180/300）",
            all(t["meta"]["arm_try"] for t in tasks) and len(tasks) == 180)
    chosen = PD.select_tasks(tasks, n=3, seed=20271117, dataset="swebench_lite")
    h.check("swebench n=3 → easy/medium/hard 各 1",
            [sum(1 for t in chosen if t["difficulty"] == s) for s in PD.STRATA]
            == [1, 1, 1])
    tasks_all = PD.build_tasks("swebench_lite", root, include_noarm=True)
    h.check("--include-noarm 恢复不可试实例（300 全池）",
            len(tasks_all) == 300
            and sum(1 for t in tasks_all if not t["meta"]["arm_try"]) == 120)

# ── [C] seed 确定性 ──────────────────────────────────────────────────────────
print("\n[C] seed 确定性与分层配额")
a3 = PD.select_tasks(MBPP_TASKS, n=3, seed=20271117, dataset="mbpp")
a3b = PD.select_tasks(MBPP_TASKS, n=3, seed=20271117, dataset="mbpp")
h.check("同 (dataset, seed, n) 同题（两轮一致）",
        [t["id"] for t in a3] == [t["id"] for t in a3b])
a6 = PD.select_tasks(MBPP_TASKS, n=6, seed=20271117, dataset="mbpp")
h.check("嵌套：n=3 的题 ⊂ n=6（pilot 是主实验同 stratum 前缀，无污染）",
        set(t["id"] for t in a3) < set(t["id"] for t in a6))
diff = PD.select_tasks(MBPP_TASKS, n=3, seed=20271118, dataset="mbpp")
h.check("不同 seed 选题不同", [t["id"] for t in diff] != [t["id"] for t in a3])
h.check("n=3 → 简单/中/难各 1",
        [sum(1 for t in a3 if t["difficulty"] == s) for s in PD.STRATA] == [1, 1, 1])
h.check("n=6 → 每档 2（base//3+轮转余量）",
        [sum(1 for t in a6 if t["difficulty"] == s) for s in PD.STRATA] == [2, 2, 2])
expect_raises("n=0 拒绝", "n 必须 >0",
              lambda: PD.select_tasks(MBPP_TASKS, n=0, seed=1, dataset="mbpp"),
              ValueError)
expect_raises("n=-1 拒绝", "n 必须 >0",
              lambda: PD.select_tasks(MBPP_TASKS, n=-1, seed=1, dataset="mbpp"),
              ValueError)
expect_raises("池 < n 拒绝且报错带池量", "题池 9",
              lambda: PD.select_tasks(MBPP_TASKS, n=10, seed=1, dataset="mbpp"),
              ValueError)

# ── [I] validate_task 负向 ───────────────────────────────────────────────────
print("\n[I] validate_task 负向用例")
base = dict(MBPP_TASKS[0])
cases = [
    ("空 goal", {**base, "goal": ""}, "goal"),
    ("verify_commands 非列表", {**base, "acceptance": {"verify_commands": "python3 x"}},
     "verify_commands"),
    ("verify_commands 空表", {**base, "acceptance": {"verify_commands": []}},
     "verify_commands"),
    ("difficulty 越界", {**base, "difficulty": "impossible"}, "difficulty"),
    ("budget_tokens 为 0", {**base, "budget_tokens": 0}, "budget_tokens"),
    ("budget_tokens 为布尔", {**base, "budget_tokens": True}, "budget_tokens"),
    ("id 含路径分隔符", {**base, "id": "mbpp/../evil"}, "路径"),
    ("dataset 缺 version", {**base, "dataset": "mbpp"}, "dataset"),
    ("workspace_setup 缺失", {k: v for k, v in base.items() if k != "workspace_setup"},
     "workspace_setup"),
    ("artifacts 形状坏", {**base, "artifacts": [{"path": 1}]}, "artifacts"),
    ("p2p 非字符串列表", {**base, "acceptance": {"verify_commands": ["x"],
                                                 "pass_to_pass": [1]}}, "pass_to_pass"),
]
for label, doc, needle in cases:
    bad = PD.validate_task(doc)
    h.check(f"拒收：{label}", bool(bad) and any(needle in b for b in bad), f"得到 {bad}")

# ── [J] select 输出字节级可复现 + CLI ────────────────────────────────────────
print("\n[J] select 输出可复现与 CLI 边界")
with tempfile.TemporaryDirectory() as td:
    root = Path(td) / "ds"
    he_file = PD.SOURCES["humaneval"]["files"][0]
    gz = "\n".join(json.dumps(r, ensure_ascii=False)
                   for r in _humaneval_records()).encode("utf-8")
    routes = {he_file["url"]: gzip.compress(gz)}
    fetch = _fake_fetch(routes, [])
    PD.download_dataset("humaneval", root, fetch=fetch)
    out1, out2 = Path(td) / "o1.json", Path(td) / "o2.json"
    rc1 = PD.main(["select", "--dataset", "humaneval", "--n", "3",
                   "--seed", "20271117", "--out", str(out1), "--root", str(root)])
    rc2 = PD.main(["select", "--dataset", "humaneval", "--n", "3",
                   "--seed", "20271117", "--out", str(out2), "--root", str(root)])
    h.check("CLI select rc=0 且两次输出逐字节一致",
            rc1 == 0 == rc2 and out1.read_bytes() == out2.read_bytes())
    doc = json.loads(out1.read_text(encoding="utf-8"))
    ids = [t["id"] for t in doc["tasks"]]
    h.check("输出为 eval_paper tasks.json 形状（tasks+meta，meta 无时间戳）",
            ids == [t["id"] for t in HE_TASKS]
            and doc["meta"]["seed"] == 20271117
            and "registered_at" not in json.dumps(doc["meta"]))
    h.check("tasks 元素满足 eval_paper 必需键（id/goal/acceptance/budget_tokens）",
            all(("id" in t and "goal" in t and "acceptance" in t
                 and "budget_tokens" in t) for t in doc["tasks"]))
    xout = Path(td) / "x.json"
    expect_raises("CLI 对 tau2_bench 拒绝 select（rc=2）", "",
                  lambda: PD.main(["select", "--dataset", "tau2_bench", "--n", "1",
                                   "--out", str(xout), "--root", str(root)]),
                  SystemExit)
    expect_raises("build_tasks(tau2) 报 loader-only（集成缓行）", "用户模拟器",
                  lambda: PD.build_tasks("tau2_bench", root), ValueError)

# ── [K] tau2 loader ──────────────────────────────────────────────────────────
print("\n[K] tau2-bench loader（只读数据面）")
with tempfile.TemporaryDirectory() as td:
    root = Path(td) / "ds"
    tag = PD.SOURCES["tau2_bench"]["tag"]
    ddir = root / "tau2_bench" / tag
    files = {
        "retail/tasks.json": json.dumps([
            {"id": "0", "description": {"purpose": None},
             "user_scenario": {"persona": "shopper"}, "initial_state": None,
             "evaluation_criteria": {"actions": []}},
            {"id": "1", "description": {}, "user_scenario": {},
             "initial_state": None, "evaluation_criteria": {}}]).encode("utf-8"),
        "retail/policy.md": "# Retail policy\n\nExchange within 30 days.".encode("utf-8"),
        "retail/db.json": json.dumps({"users": []}).encode("utf-8"),
    }
    for path, data in files.items():
        (ddir / path).parent.mkdir(parents=True, exist_ok=True)
        (ddir / path).write_bytes(data)
    manifest = {"name": "tau2_bench", "version": tag, "registered_at": "T0",
                "counts": {"retail": 2}, "notes": [], "files": [
                    {"path": p, "sha256": hashlib.sha256(d).hexdigest()}
                    for p, d in files.items()]}
    (ddir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    loaded = PD.load_tau2_domain(root, "retail")
    h.check("tasks 读取且形状正确（2 条，含 id/user_scenario）",
            len(loaded["tasks"]) == 2 and loaded["tasks"][0]["id"] == "0"
            and loaded["tasks"][0]["user_scenario"]["persona"] == "shopper")
    h.check("policy 原文读取且 db 路径就位",
            "Exchange within 30 days" in loaded["policy_text"]
            and loaded["policy_path"].endswith("policy.md")
            and loaded["db_path"].endswith("db.json"))
    h.check("version 来自 manifest（钉死）", loaded["version"] == tag)
    expect_raises("坏 domain 名显式报错", "retail/telecom",
                  lambda: PD.load_tau2_domain(root, "airline"), ValueError)

# ── [L] 模块自证 ─────────────────────────────────────────────────────────────
print("\n[L] 模块自证（docstring 声明不漂移）")
h.check("docstring 含统一 schema 关键字段",
        all(k in PD.__doc__ for k in ("budget_tokens", "verify_commands",
                                      "workspace_setup", "difficulty", "artifacts")))
h.check("docstring 含 SWE-bench 偏差声明段",
        "偏差声明" in PD.__doc__ and "x86" in PD.__doc__
        and "FAIL_TO_PASS" in PD.__doc__ and "PASS_TO_PASS" in PD.__doc__)
h.check("docstring 声明 tau2 loader-only 与 MARBLE 结构发现",
        "loader" in PD.__doc__ and "用户模拟器" in PD.__doc__
        and "coding_main.jsonl" in PD.__doc__)
h.check("源 tag 一律 r3-<commit8>（版本钉死）",
        all(len(v["tag"]) == 11 and v["tag"].startswith("r3-")
            for v in PD.SOURCES.values()))

sys.exit(h.summary())
