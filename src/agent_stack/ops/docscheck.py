"""docscheck — 文档与代码不一致的确定性扫描（规范之家）。

家史
----
原是 `life.py` 里的一段自审逻辑，2026-10 抽成 `scripts/docscheck.py`
叶子模块（explorer 的 docs-drift 规则要用，直连 life 会构成导入环）。
2026-11-15 再晋升到 `src/agent_stack/ops/`：**终审材料也要用它的
stale-doc 检查**（ops/hygiene.scan_workspace），而 src 不能反向 import
scripts——扫描核心必须住在 src 层，scripts 侧留兼容薄壳
（`scripts/docscheck.py` 转发全部旧名字，旧导入方一行不用改）。

这个模块只依赖标准库和 `agent_stack.ports`，src 与 scripts 谁都可以依赖。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from agent_stack.ports import exec as PEXEC
from agent_stack.ports import gitcmd as GITCMD

#: 仓库根走 runtime.paths 唯一推导（手写 parents[3] 不认
#: AGENT_STACK_ROOT、安装布局下指向 site-packages 上层）。默认值只在
#: "调用方没传 stack"时用；测试/worktree 场景必须显式传（见
#: docs_mismatches 的 stack 契约）。
from agent_stack.runtime.paths import home as _home
from agent_stack.runtime.paths import stack_root as _stack_root

# 不在 import 时冻结：__getattr__ 调用时求值（显式赋值优先，
# scripts/docscheck 薄壳与 test-hygiene-gate 的 STACK 断言不变）。
def __getattr__(name: str):
    if name == "STACK":
        return _stack_root()
    if name == "HOME":
        return _home()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _collect_subcommands(binf: Path):
    """从 bin/agent-stack 源码正则提取子命令集合；读失败或为空返回 None。"""
    try:
        src = binf.read_text(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001  # noqa: swallow（bin子命令提取读失败返回None，文档校验跳过该交叉核对）
        return None
    subs: set[str] = set()
    for line in src.splitlines():
        m = re.match(r"^\s{2}([a-z][a-z0-9|_-]*)\)", line)
        if m:
            subs.update(x for x in m.group(1).split("|") if x)
    return subs or None


def _collect_real_flags(binf: Path) -> set[str]:
    """从 --help 输出提取真实选项；跑不动时返回空集（跳过选项核对）。"""
    flags: set[str] = set()
    try:
        r = PEXEC.run([str(binf), "--help"], capture_output=True, text=True, timeout=20)
        flags = set(re.findall(r"--[a-z][a-z0-9-]+", (r.stdout or "") + (r.stderr or "")))
    except Exception:  # noqa: BLE001  # noqa: swallow（--help 跑不动就留空 flags：下面 `if flags:` 整段跳过，不误报也不假通过）
        pass
    return flags


def _doc_files(base: Path) -> list[Path]:
    """命令/路径核对的文档面：docs/*.md + 根 README 双语版。"""
    files = sorted((base / "docs").glob("*.md"))
    for name in ("README.md", "README.zh-CN.md"):
        f = base / name
        if f.is_file():
            files.append(f)
    return files


def _collect_flow_subcommands(base: Path) -> set[str]:
    """从 scripts/flow.py 的 add_parser 提取子命令集合。"""
    try:
        src = (base / "scripts" / "flow.py").read_text(
            encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到就空集，调用方跳过 flow 核对）
        return set()
    return set(re.findall(r'add_parser\("([a-z][a-z0-9-]*)"', src))


def _scan_one_doc(f: Path, subs: set[str], flags: set[str],
                  limit: int, out: list[dict],
                  flow_subs: set[str] | None = None) -> bool:
    """核对单个文档的子命令与选项；达到上限返回 True（调用方提前收尾）。"""
    try:
        lines = f.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:  # noqa: BLE001  # noqa: swallow（单个文档读不到就跳过它，其余 md 照样核对）
        return False
    for i, line in enumerate(lines, 1):
        for m in re.finditer(r"(?:\./)?bin/agent-stack\s+([a-z][a-z0-9-]*)", line):
            sub = m.group(1)
            if sub in subs or sub in ("--help",):
                continue
            out.append({
                "id": "docs-mismatch",
                "severity": "low",
                "title": f"文档里的子命令 `{sub}` 不存在（{f.name}:{i}）",
                "evidence": f"{f.name}:{i} 写着 `{line.strip()[:110]}`，"
                            f"但 bin/agent-stack 只支持：{', '.join(sorted(subs))}",
                "measurable": f"grep -n 'bin/agent-stack {sub}' docs/{f.name} 无输出；"
                              "且 ./bin/agent-stack --help 仍正常",
            })
            if len(out) >= limit:
                return True
        # 裸写 `agent-stack <cmd>`（无 bin/ 前缀）同样核对——
        # 此前正则只认 bin/agent-stack，文档写错也放行（批4）。
        # 版本散文 `agent-stack v6.85` 不是命令，v<数字> 豁免。
        for m in re.finditer(
                r"(?<![\w/.-])agent-stack\s+([a-z][a-z0-9-]*)", line):
            sub = m.group(1)
            if sub in subs or re.fullmatch(r"v\d+", sub):
                continue
            out.append({
                "id": "docs-mismatch",
                "severity": "low",
                "title": f"文档里的子命令 `{sub}` 不存在（{f.name}:{i}）",
                "evidence": f"{f.name}:{i} 写着 `{line.strip()[:110]}`，"
                            f"但 bin/agent-stack 只支持："
                            f"{', '.join(sorted(subs))}",
                "measurable": f"grep -n 'agent-stack {sub}' {f.name} "
                              "无输出；且 ./bin/agent-stack --help 仍正常",
            })
            if len(out) >= limit:
                return True
        # flow.py 子命令核对：八动词等文档准确性此前无闸门。
        if flow_subs:
            for m in re.finditer(
                    r"(?:scripts/)?flow\.py\s+([a-z][a-z0-9-]*)", line):
                sub = m.group(1)
                if sub in flow_subs:
                    continue
                out.append({
                    "id": "docs-mismatch",
                    "severity": "low",
                    "title": f"文档里的 flow.py 子命令 `{sub}` "
                             f"不存在（{f.name}:{i}）",
                    "evidence": f"{f.name}:{i} 写着 "
                                f"`{line.strip()[:110]}`，但 "
                                f"scripts/flow.py 只支持："
                                f"{', '.join(sorted(flow_subs))}",
                    "measurable": f"grep -n 'flow.py {sub}' {f.name} "
                                  "无输出",
                })
                if len(out) >= limit:
                    return True
        if flags:
            for m in re.finditer(r"bin/agent-stack[^`\n]*?(--[a-z][a-z0-9-]+)", line):
                flag = m.group(1)
                if flag in flags or flag in ("--help", "--version"):
                    continue
                out.append({
                    "id": "docs-mismatch",
                    "severity": "low",
                    "title": f"文档里的选项 `{flag}` 不存在（{f.name}:{i}）",
                    "evidence": f"{f.name}:{i} 写着 `{line.strip()[:110]}`，"
                                f"但 --help 里没有 {flag}（实际选项：{', '.join(sorted(flags))[:200]}）",
                    "measurable": f"grep -n '{flag}' docs/{f.name} 无输出；"
                                  "且 ./bin/agent-stack --help 仍正常",
                })
                if len(out) >= limit:
                    return True
    return False


def docs_mismatches(limit: int = 6, stack: Path | None = None) -> list[dict]:
    """找出文档里写的、实际不成立的命令/参数。

    为什么需要它：原来的"自审"只给一句宽泛指令（"在 docs 里找一条写着但不成立
    的说明"），模型找不到就**编一条**——实测编出了"文档里写了 --config 参数"，
    而 USER-GUIDE.md 里根本没有这个参数，evidence 字段是空的。

    现在改成确定性扫描：从 bin/agent-stack 取出真实子命令和真实选项，
    再逐行核对 docs/*.md 里出现的 `agent-stack <子命令>` 和 `--flag`。
    找到的每一条都带 文件:行号 和原文，不需要模型判断。

    `stack`：仓库根，默认本仓库。**必须可传**——`life.docs_mismatches()`
    的调用方（含 `tests/test-core.py`）会 monkeypatch `life.STACK` 指到当前
    worktree；如果这里写死自己的 STACK，那个契约就断了（假文档写进 worktree、
    扫描却去主仓库，永远抓不到）。抽出模块时踩过这一次。
    """
    base = stack or globals().get("STACK") or _stack_root()
    out: list[dict] = []
    binf = base / "bin" / "agent-stack"
    if not binf.exists():
        out += stale_doc_paths(limit, stack=base)
        return out
    subs = _collect_subcommands(binf)
    if subs is None:
        out += stale_doc_paths(limit, stack=base)
        return out
    # 真实选项：从 --help 输出里取，避免把注释里的示例当成事实
    flags = _collect_real_flags(binf)

    flow_subs = _collect_flow_subcommands(base)
    for f in _doc_files(base):
        if _scan_one_doc(f, subs, flags, limit, out,
                         flow_subs=flow_subs):
            return out
    out += stale_doc_paths(limit - len(out), stack=base)
    return out


#: 只查这些前缀下的**文件**引用（目录生灭频繁，不查）。
_DOC_PATH_PREFIXES = (
    "src/", "scripts/", "bin/", "lib/", "plugins/", "hooks/",
    "tests/", "config/", "docs/", "dashboard/", "systemd/",
)
_DOC_PATH_SUFFIXES = (".py", ".sh", ".md", ".yaml", ".yml", ".json",
                      ".html", ".toml", ".service")
_DOC_PATH_RE = re.compile(
    r"`((" + "|".join(p[:-1] for p in _DOC_PATH_PREFIXES)
    + r")/?[A-Za-z0-9_./-]+\.(?:"
    + "|".join(s[1:] for s in _DOC_PATH_SUFFIXES) + r"))`")


def _local_generated_config(path: str, base: Path) -> bool:
    """`config/<name>.json` 缺失但存在 `config/<name>.example.json` → 本机生成配置。

    密钥/个人路径类运行配置（如 `config/agents.json`、
    `config/hermes-profiles.json`）只提交 `.example.json` 模板，真实文件
    被 .gitignore 排除。文档写用户复制后的实际路径是正确的；干净 checkout
    上这些文件本就不该存在，不能按"失效引用"误报（2026-12-28 CI macOS
    文档一致性红即此因）。只有确实有对应示例模板才放行，其余
    `config/*.json` 失效引用仍照常点名，不放宽真腐烂检测。
    """
    if not path.startswith("config/") or not path.endswith(".json"):
        return False
    name = path[len("config/"):-len(".json")]
    if not name or "/" in name:
        return False
    return (base / "config" / f"{name}.example.json").is_file()


def stale_doc_paths(limit: int, stack: Path | None = None) -> list[dict]:
    """docs/*.md 反引号里引用的仓库文件，必须真的存在。

    为什么需要它：文档腐烂最常见的形态不是"整篇过期"，而是文件改名/
    搬家之后引用悄悄失效。实测 2026-11-15：SELF-EVOLUTION.md 引用
    `scripts/freeze-benchmark.py`（连字符），实际文件是下划线；
    EXTERNAL-HERMES-GUIDE.md 引用早已不存在的 `scripts/verify_hook.sh`。
    照着幽灵路径操作必然踩空，而这类失效原来只查 CLI 子命令/选项，
    查不到普通文件引用。

    误报控制：只认反引号包裹的、以仓库已知目录开头的路径；存在性检查
    就地完成，不需要模型判断。
    """
    if limit <= 0:
        return []
    base = stack or globals().get("STACK") or _stack_root()
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for f in _doc_files(base):
        try:
            txt = f.read_text(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001  # noqa: swallow（单篇读不到就跳过，其余文档照样核对）
            continue
        for m in _DOC_PATH_RE.finditer(txt):
            path = m.group(1)
            key = (f.name, path)
            if key in seen:
                continue
            seen.add(key)
            if (base / path).exists() or _local_generated_config(path, base):
                continue
            line_no = txt[:m.start()].count("\n") + 1
            out.append({
                "id": "docs-stale-path",
                "severity": "low",
                "title": f"文档引用的文件不存在：`{path}`（{f.name}:{line_no}）",
                "evidence": f"{f.name}:{line_no} 引用 `{path}`，仓库里没有这个文件"
                             "（改名/搬家后引用没跟上——找到现在的位置改过去，"
                             "或删掉这句）",
                "measurable": f"grep -n '{path}' docs/{f.name} 无输出；"
                              "且引用的现存文件数只增不减",
            })
            if len(out) >= limit:
                return out
    return out


#: 代码里引用、但**不是本仓文档**的 docs/*.md：目标工作区的交付物路径、
#: 占位/示例。逐条写明理由；新增豁免必须同格式，
#: 不许用通配把真失效引用一起放行。
_CODE_DOC_REF_ALLOWLIST = {
    "docs/media-evidence.md": "交付物路径（目标工作区产物，非本仓文档）",
    "docs/research/landscape.md": "交付物路径（目标工作区产物，非本仓文档）",
    "docs/X.md": "路径归一化的占位示例",
    "docs/HEALTH.md": "模型写错路径的示例（basename 兜底说明）",
}
_CODE_DOC_REF_RE = re.compile(
    r"docs/(?:[A-Za-z0-9_.\-]+/)*[A-Za-z0-9_.\-\u4e00-\u9fff]+\.md")


def stale_code_doc_refs(limit: int = 200,
                        stack: Path | None = None) -> list[dict]:
    """src/ 与 scripts/ 代码引用的 docs/<name>.md，必须真的存在。

    为什么需要它：stale_doc_paths 只查 docs/*.md 反引号里的仓库路径
    （文档→代码方向），代码→文档方向一直没人查——实测 2026-12-22：
    system_status 状态卡指向已删的 SELF-EVOLUTION.md（连 T2/T3 口径
    都过时）、ARCHITECTURE-V4/MODEL-ROUTING/ROLE-CAPABILITIES/
    RUNBOOK/PRIVILEGE-NOTES 等 8 处失效引用全绿通过 docscheck。
    状态卡是给自主线/外部 agent 读的"现在"，指错文档 = 直接误导。

    误报控制：只认 docs/<name>.md 形状；交付物/占位走上面
    逐条带理由的豁免表。CHANGELOG 等历史记录不在扫描面（只扫 .py）。
    """
    if limit <= 0:
        return []
    base = stack or globals().get("STACK") or _stack_root()
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for sub in ("src", "scripts"):
        for f in sorted((base / sub).rglob("*.py")):
            if "__pycache__" in f.parts:
                continue
            try:
                txt = f.read_text(encoding="utf-8", errors="replace")
            except Exception:  # noqa: BLE001  # noqa: swallow（单文件读不到跳过，其余照查）
                continue
            rel = f.relative_to(base).as_posix()
            for m in _CODE_DOC_REF_RE.finditer(txt):
                path = m.group(0)
                if path in _CODE_DOC_REF_ALLOWLIST:
                    continue
                key = (rel, path)
                if key in seen or (base / path).exists():
                    continue
                seen.add(key)
                line_no = txt[:m.start()].count("\n") + 1
                out.append({
                    "id": "code-stale-doc-ref",
                    "severity": "low",
                    "title": f"代码引用的文档不存在：`{path}`（{rel}:{line_no}）",
                    "evidence": f"{rel}:{line_no} 引用 `{path}`，仓库里没有"
                                "这个文件（文档已删/改名后代码没跟上——"
                                "改指现行文档，或删掉这句）",
                    "measurable": f"grep -rn '{path}' src scripts 无输出；"
                                  "且 python3 scripts/docscheck.py 仍绿",
                })
                if len(out) >= limit:
                    return out
    return out


def _last_ts(base: Path, paths: list[str]) -> int:
    """一批路径的最近修改时间（有 git 用提交时间，没有就退回 mtime）。

    为什么优先 git：工作区 checkout/复制会把 mtime 全部刷新，mtime 会把
    "文档比代码旧"这条事实洗掉。git 提交时间是内容事实，不受复制影响。
    """
    if not paths:
        return 0
    if (base / ".git").exists():
        try:
            r = GITCMD.run(["log", "-1", "--format=%ct", "--", *paths],
                           cwd=str(base), timeout=20)
            if r.rc == 0 and (r.out or "").strip().isdigit():
                return int(r.out.strip())
        except Exception:  # noqa: BLE001  # noqa: swallow（git 读不到就退回 mtime，不影响存在性检查）
            pass
    newest = 0
    for rel in paths:
        try:
            newest = max(newest, int((base / rel).stat().st_mtime))
        except OSError:  # noqa: swallow（单个文件 stat 失败就少一个时间样本）
            continue
    return newest


def referenced_paths(text: str) -> list[str]:
    """文档反引号里引用的仓库文件路径（去重、保序）。"""
    out: list[str] = []
    for m in _DOC_PATH_RE.finditer(text or ""):
        p = m.group(1)
        if p not in out:
            out.append(p)
    return out


def stale_source_docs(limit: int = 8, stack: Path | None = None) -> list[dict]:
    """引用的代码比文档新 → 文档可能已经过期（报告型，不拦门）。

    这是五类长期失控里"文档过期"的**内容层**检查：`stale_doc_paths` 只能
    发现文件改名/删除，发现不了"文件还在、行为已经变了，文档没跟"。判据
    是内容时间：文档覆盖的源文件最近一次提交晚于文档本身，说明代码先动了。
    不自动判错——文档可能仍然正确——所以只进侦察报告与终审材料，由人或
    终审决定是补文档、归档还是明确保留。
    """
    if limit <= 0:
        return []
    base = stack or globals().get("STACK") or _stack_root()
    docs = sorted((base / "docs").glob("*.md"))
    out: list[dict] = []
    for f in docs:
        try:
            txt = f.read_text(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001  # noqa: swallow（单篇读不到就跳过，其余文档照样核对）
            continue
        refs = [p for p in referenced_paths(txt) if (base / p).is_file()]
        if not refs:
            continue
        doc_ts = _last_ts(base, [f"docs/{f.name}"])
        src_ts = _last_ts(base, refs)
        if doc_ts and src_ts > doc_ts:
            out.append({
                "id": "docs-stale-source",
                "severity": "low",
                "title": f"文档可能过期：{f.name} 引用的代码在它之后改过",
                "evidence": f"{f.name} 覆盖 {len(refs)} 个仓库文件"
                            f"（如 {refs[0]}），这些文件的最近提交晚于文档——"
                            "文件还在不代表说明还对",
                "measurable": f"更新 docs/{f.name} 使其与当前实现一致，"
                              "或把它移到归档目录并注明已被哪份文档取代",
            })
            if len(out) >= limit:
                break
    return out


#: 这些名字是入口/索引，不作为"孤儿文档"提名。
_DOC_INDEX_NAMES = {"readme.md", "index.md", "summary.md", "readme"}


def orphan_docs(limit: int = 6, stack: Path | None = None) -> list[dict]:
    """docs 下没有任何其他文档引用的页面 = 归档候选。

    文档只增不减的典型后果：旧方案文档没人删、也没人看，后来的人（和
    下一轮 AI）在检索时把它当成现状。孤儿不等于该删——但至少该有人决定
    "保留/归档/删除"，而不是让它无限堆积。
    """
    if limit <= 0:
        return []
    base = stack or globals().get("STACK") or _stack_root()
    all_docs = sorted((base / "docs").glob("*.md"))
    docs = [p for p in all_docs if p.name.lower() not in _DOC_INDEX_NAMES]
    if not docs:
        return []
    # 语料**必须含索引本体**（docs/README.md 等）：索引是文档的唯一正门，
    # "被索引引用"就是"有入口"——原实现把索引排除出语料，导致自己给出的
    # 修复建议（「在 docs 索引/README 里加链接」）永远无效，凡只被索引
    # 引用的文档全部误判孤儿（2026-11-22 实锤：9 篇全在索引里挂着链接）。
    corpus: dict[str, str] = {}
    for p in [*(base.glob("*.md")), *all_docs]:
        try:
            corpus[p.name] = p.read_text(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001  # noqa: swallow（单篇读不到就少一份引用语料）
            continue
    out: list[dict] = []
    for p in docs:
        referenced = any(p.name in txt
                         for name, txt in corpus.items() if name != p.name)
        if not referenced:
            out.append({
                "id": "docs-orphan",
                "severity": "low",
                "title": f"孤儿文档（没有任何其他文档引用）：{p.name}",
                "evidence": "docs/ 下没有入口指向它——读者/AI 检索时找不到，"
                            "它却继续占着'现状'的位置",
                "measurable": f"在 docs 索引/README 里加链接，或归档/删除 docs/{p.name}",
            })
            if len(out) >= limit:
                break
    return out


def version_drift(stack: Path | None = None) -> list[dict]:
    """版本单一事实源核对：pyproject / __init__ / CHANGELOG 三处必须同值。

    为什么是闸门不是约定：__init__.__version__ 曾长期停在 0.2.0 而
    pyproject 已到 6.24.0——没有检查核对时，这种漂移靠人眼发现不了。
    若树里存在 README（中英徽章与正文）、AGENTS.md、desktop 包清单
    与说明，这些对外可见的版本声明也必须同值（中文 README 与桌面端
    版本曾各自漂在旧值）。
    """
    base = Path(stack) if stack else (globals().get("STACK") or _stack_root())
    pats = (
        ("pyproject.toml", re.compile(r'^version\s*=\s*"([^"]+)"', re.M)),
        ("src/agent_stack/__init__.py",
         re.compile(r'^__version__\s*=\s*"([^"]+)"', re.M)),
        ("CHANGELOG.md", re.compile(r"^## \[([0-9][^\]]*)\]", re.M)),
    )
    out: list[dict] = []
    seen: dict[str, str] = {}
    for rel, pat in pats:
        p = base / rel
        if not p.is_file():
            out.append({"where": rel, "evidence": "文件不存在，无法核对版本"})
            continue
        m = pat.search(p.read_text(encoding="utf-8"))
        if not m:
            out.append({"where": rel, "evidence": "找不到版本声明"})
            continue
        seen[rel] = m.group(1)
    if len(set(seen.values())) > 1:
        detail = "；".join(f"{rel}={v}" for rel, v in seen.items())
        for rel in seen:
            out.append({"where": rel, "evidence": f"三处版本不一致：{detail}"})
    ref = seen.get("pyproject.toml") or next(iter(seen.values()), None)

    def _check(rel: str, label: str, vals: list[str]) -> None:
        vals = [v for v in vals if v]
        if not vals:
            out.append({"where": rel,
                        "evidence": f"找不到版本声明（{label}）"})
            return
        bad = [v for v in vals if ref and v != ref]
        if bad:
            out.append({"where": rel,
                        "evidence": f"版本不一致：{rel}={bad[0]}，"
                                    f"期望 {ref}"})

    readme = base / "README.md"
    if readme.is_file():
        text = readme.read_text(encoding="utf-8")
        _check("README.md", "徽章/正文",
               re.findall(r"badge/version-([0-9][0-9A-Za-z.+-]*)-"
                          r"informational", text)
               + re.findall(r"Version \*\*([0-9][0-9.]*)\*\*", text))
    zh = base / "README.zh-CN.md"
    if zh.is_file():
        text = zh.read_text(encoding="utf-8")
        _check("README.zh-CN.md", "徽章/正文",
               re.findall(r"badge/version-([0-9][0-9A-Za-z.+-]*)-"
                          r"informational", text)
               + re.findall(r"版本 \*\*([0-9][0-9.]*)\*\*", text))
    agents = base / "AGENTS.md"
    if agents.is_file():
        _check("AGENTS.md", "agent-stack vX",
               re.findall(r"agent-stack v([0-9]+\.[0-9]+\.[0-9]+)",
                          agents.read_text(encoding="utf-8")))
    desktop_readme = base / "desktop" / "README.md"
    if desktop_readme.is_file():
        _check("desktop/README.md", "agent-stack vX",
               re.findall(r"agent-stack v([0-9]+\.[0-9]+\.[0-9]+)",
                          desktop_readme.read_text(encoding="utf-8")))
    pkg = base / "desktop" / "package.json"
    if pkg.is_file():
        try:
            data = json.loads(pkg.read_text(encoding="utf-8"))
            _check("desktop/package.json", "package.json version",
                   [str(data.get("version") or "")])
        except (OSError, ValueError) as exc:  # noqa: swallow（坏清单如实报漂移）
            out.append({"where": "desktop/package.json",
                        "evidence": f"读不了版本声明：{exc}"})
    lock = base / "desktop" / "package-lock.json"
    if lock.is_file():
        try:
            data = json.loads(lock.read_text(encoding="utf-8"))
            root_pkg = (data.get("packages") or {}).get("") or {}
            _check("desktop/package-lock.json", "lockfile version",
                   [str(data.get("version") or ""),
                    str(root_pkg.get("version") or "")])
        except (OSError, ValueError) as exc:  # noqa: swallow（坏清单如实报漂移）
            out.append({"where": "desktop/package-lock.json",
                        "evidence": f"读不了版本声明：{exc}"})
    return out


def _parse_skill_frontmatter(text: str):
    """解析 SKILL.md 顶部 YAML 风格 frontmatter；缺失返回 None。

    返回 (字段 dict, frontmatter 之后的正文)。
    """
    m = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n?", text, re.S)
    if not m:
        return None
    fm: dict[str, str] = {}
    for line in m.group(1).splitlines():
        if ":" in line and not line.startswith((" ", "\t", "-")):
            key, _, value = line.partition(":")
            fm[key.strip()] = value.strip().strip("\"'")
    return fm, text[m.end():]


def _skill_stub_problems(skill_md: Path,
                         has_skills_cli: bool) -> list[tuple[str, str]]:
    """单个 SKILL.md 的全部存根一致性问题，返回 (title, evidence) 列表。"""
    directory = skill_md.parent
    rel = f"skills/{directory.name}/SKILL.md"
    try:
        text = skill_md.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:  # noqa: swallow（单个技能文件读不到：报一条不一致，其余照查）
        return [(f"技能存根不可读：{rel}",
                 f"{type(exc).__name__}: {exc}")]
    parsed = _parse_skill_frontmatter(text)
    if parsed is None:
        return [(f"技能缺 frontmatter：{rel}",
                 "frontmatter 缺失，模型技能索引会变哑")]
    fm, body = parsed
    problems: list[tuple[str, str]] = []
    if fm.get("name") != directory.name:
        problems.append((f"技能 name 与目录不一致：{rel}",
                         f"frontmatter name={fm.get('name')!r}，"
                         f"目录名 {directory.name!r}"))
    if not fm.get("description"):
        problems.append((f"技能缺 description：{rel}",
                         "description 为空，触发条件无法被发现"))
    is_stub = (str(fm.get("stub") or "").strip().lower() in ("1", "true", "yes")
               or "agent-stack skills get" in body)
    if not is_stub:
        return problems
    guide = directory / "guide.md"
    if not guide.is_file() or guide.stat().st_size == 0:
        problems.append((f"技能存根缺权威正文：skills/{directory.name}/guide.md",
                         f"skills/{directory.name}/SKILL.md 是存根，"
                         "但同目录没有非空 guide.md"))
    if not has_skills_cli:
        problems.append(("技能存根指向的 CLI 入口缺失：bin/agent-stack skills",
                         "存根要求 `agent-stack skills get <name>`，"
                         "但 bin/agent-stack 没有 skills 分发"))
    return problems


def skill_stub_mismatches(limit: int = 20, stack: Path | None = None) -> list[dict]:
    """混合技能存根闸（R7）：每个 `skills/<dir>/SKILL.md` 都要能指到可执行入口。

    存根只留发现信息（name/description/触发条件），权威正文放同目录
    `guide.md`，由 `agent-stack skills get <name>` 按运行版本取。规则：
      · SKILL.md 必须有 frontmatter，name == 目录名，description 非空；
      · 标了 `stub: true`（或正文引用 `agent-stack skills get`）时：
        - 同目录必须有非空 `guide.md`（否则存根指向不存在的正文）；
        - `bin/agent-stack` 必须有 `skills` 子命令（否则取不到正文）。
    """
    if limit <= 0:
        return []
    base = Path(stack) if stack else (globals().get("STACK") or _stack_root())
    skills = base / "skills"
    if not skills.is_dir():
        return []
    bin_file = base / "bin" / "agent-stack"
    bin_text = (bin_file.read_text(encoding="utf-8", errors="replace")
                if bin_file.is_file() else "")
    has_skills_cli = bool(re.search(r"^\s*skills\)", bin_text, re.M))
    out: list[dict] = []

    def _add(title: str, evidence: str) -> None:
        if len(out) < limit:
            out.append({"id": "skill-stub-mismatch", "severity": "low",
                        "title": title, "evidence": evidence,
                        "measurable": "修复 skills/ 存根或其 guide.md / CLI 入口后重跑 docscheck"})

    for skill_md in sorted(skills.glob("*/SKILL.md")):
        for title, evidence in _skill_stub_problems(skill_md, has_skills_cli):
            _add(title, evidence)
    return out


#: 技能导向文件（guide.md / *.sh）里要核对的仓库目录前缀与文件后缀。
#: 技能是模型照抄的操作手册，路径写错就会照着敲空；只报"仓库目录前缀 +
#: 文件后缀"形状的引用，`.agent-stack/...`、`~/life/...` 这类仓库外路径不碰。
_SKILL_REF_PREFIXES = (
    "src", "scripts", "bin", "config", "docs", "tests", "dashboard", "systemd",
)
_SKILL_REF_SUFFIXES = (
    "py", "sh", "md", "json", "yaml", "yml", "toml", "service", "html",
)
#: 裸写的仓库路径（可出现在 `$ROOT/scripts/x.py` 这类变量前缀之后——前面
#: 允许是 `/`，所以否定断言只排除单词字符与点）。行尾句点不算路径的一部分。
_SKILL_BARE_PATH_RE = re.compile(
    r"(?<![\w.-])((?:"
    + "|".join(_SKILL_REF_PREFIXES)
    + r")/[A-Za-z0-9_./-]+\.(?:"
    + "|".join(_SKILL_REF_SUFFIXES) + r"))(?![\w-])")


def _skill_ref_candidates(line: str) -> list[str]:
    """一行文本里引用的仓库路径：反引号路径 + 裸写路径（去重、保序）。"""
    out: list[str] = []
    for m in _DOC_PATH_RE.finditer(line):
        if m.group(1) not in out:
            out.append(m.group(1))
    for m in _SKILL_BARE_PATH_RE.finditer(line):
        p = m.group(1).rstrip(".")
        if p not in out:
            out.append(p)
    return out


def skill_ref_mismatches(limit: int = 20, stack: Path | None = None) -> list[dict]:
    """`skills/*/guide.md` 与 `skills/*/*.sh` 引用的仓库路径必须真的存在。

    为什么需要它：技能存根闸（skill_stub_mismatches）只看元数据与 guide.md
    非空，不看正文靠不靠谱。实测 skills/ 里有坏件：daily-refresh 指向不存在
    的 `scripts/daily-refresh.sh`，failed-units 教人用 journalctl/systemctl
    管 Quad Unit——两处都能过存根闸，却会把照做的 agent 带进沟里。

    误报控制：只扫描 `skills/*/guide.md` 与 `skills/*/*.sh`；只认以仓库目录
    前缀开头且带文件后缀（.py/.sh/.md/.json/.yaml/.yml/.toml/.service/.html）
    的路径；仓库外路径（`.agent-stack/...`、`~/life/...`）与纯命令文本
    （`python3 scripts/flow.py ...` 里的 `scripts/flow.py` 存在即跳过）不误报。
    反引号路径复用 `_DOC_PATH_RE`（含 lib/ plugins/ hooks/ 前缀），裸写路径用
    `_SKILL_BARE_PATH_RE`——后者会匹配 `$ROOT/scripts/x.py` 的 `scripts/x.py`
    段，这是期望行为（变量前缀不影响存在性核对）。
    """
    if limit <= 0:
        return []
    base = Path(stack) if stack else (globals().get("STACK") or _stack_root())
    skills = base / "skills"
    if not skills.is_dir():
        return []
    files: list[Path] = []
    for pattern in ("*/guide.md", "*/*.sh"):
        files.extend(sorted(skills.glob(pattern)))
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for f in sorted(set(files)):
        rel = f.relative_to(base).as_posix()
        try:
            txt = f.read_text(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001  # noqa: swallow（单个技能文件读不到就跳过，其余照查）
            continue
        for line_no, line in enumerate(txt.splitlines(), 1):
            for path in _skill_ref_candidates(line):
                key = (rel, path)
                if key in seen:
                    continue
                seen.add(key)
                if (base / path).exists() or _local_generated_config(path, base):
                    continue
                out.append({
                    "id": "skill-ref-missing",
                    "severity": "low",
                    "title": f"技能引用的文件不存在：`{path}`（{rel}:{line_no}）",
                    "evidence": f"{rel}:{line_no} 引用 `{path}`，仓库里没有这个文件",
                    "measurable": "修复该引用或删除误导性路径后重跑 docscheck",
                })
                if len(out) >= limit:
                    return out
    return out


#: help 反向完整性核对清单（批4 收窄版）：分发表全量核对会把
#: 内部/别名命令（act/arch/unit 等 13 个不在 help）全判红，
#: 那是刻意的内部面不是漂移；只核人真正会敲的核心命令必须
#: 出现在 bin --help。八动词（cockpit/watch/pause/steer/ask/
#: amend/accept/reject）尚不在 bin 分发（待用户决定是否进
#: 主入口），改核它们出现在 flow.py --help，不假装已收敛。
HELP_CORE_COMMANDS = (
    "demo", "setup", "submit", "brief", "result", "doctor",
    "dash", "needs-human", "halt", "resume", "status",
    "agents", "config", "health",
)
FLOW_HUMAN_VERBS = (
    "setup", "submit", "cockpit", "watch", "pause", "resume",
    "steer", "result", "ask", "amend", "accept", "reject",
)


def _bin_help_text(binf: Path) -> str:
    """bin --help 文本：能跑就跑，跑不动（Windows 无 bash 直执
    bash 脚本只回错误文本）就静态提取 cmd_help 函数体——help
    文案本体就在那里，核对对象不变，不假绿也不误报。"""
    try:
        r = PEXEC.run([str(binf), "--help"], capture_output=True,
                      text=True, timeout=20)
        text = (r.stdout or "") + (r.stderr or "")
        if "demo" in text and "doctor" in text:
            return text
    except Exception:  # noqa: BLE001  # noqa: swallow（--help 执行失败不丢核对，落静态提取 cmd_help 函数体）
        pass
    try:
        src = binf.read_text(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到返回空，上层报跑不动）
        return ""
    m = re.search(r"^cmd_help\(\) \{.*?^\}", src,
                  flags=re.MULTILINE | re.DOTALL)
    return m.group(0) if m else ""


def help_mismatches(stack: Path | None = None) -> list[dict]:
    """核心命令必须出现在 --help（反向完整性，收窄清单见上）。"""
    import sys
    base = Path(stack) if stack else (
        globals().get("STACK") or _stack_root())
    out: list[dict] = []
    checks = (
        ("bin/agent-stack", None, HELP_CORE_COMMANDS),
        ("scripts/flow.py", [sys.executable,
                             str(base / "scripts" / "flow.py"),
                             "--help"], FLOW_HUMAN_VERBS),
    )
    for label, argv, commands in checks:
        if argv is None:
            text = _bin_help_text(base / "bin" / "agent-stack")
        else:
            try:
                r = PEXEC.run(argv, capture_output=True, text=True,
                              timeout=20)
                text = (r.stdout or "") + (r.stderr or "")
            except Exception:  # noqa: BLE001  # noqa: swallow（help 跑不动就报一条，不静默假绿）
                text = ""
        if not text:
            out.append({
                "id": "help-mismatch", "severity": "low",
                "title": f"{label} --help 跑不动，无法核对完整性",
                "evidence": f"{label} --help 无输出",
                "measurable": f"{label} --help 正常输出",
            })
            continue
        for cmd in commands:
            if re.search(r"(?<![\w-])" + re.escape(cmd)
                         + r"(?![\w-])", text):
                continue
            out.append({
                "id": "help-mismatch", "severity": "low",
                "title": f"核心命令 `{cmd}` 不在 {label} --help 里",
                "evidence": f"{cmd} 是人会敲的核心命令，但 "
                            f"{label} --help 全文没有它——"
                            "用户从入口发现不了这个能力",
                "measurable": f"{label} --help | grep -w {cmd} 有输出",
            })
    return out


AGENT_DOC_LIMITS = {
    "AGENTS.md": 16384,
    "docs/README.md": 12288,
    "docs/STATUS_ZH.md": 80000,
}
_ROLE_DOC_LIMIT = 4096
_SKILL_GUIDE_LIMIT = 12288


def agent_doc_budget(stack: Path | None = None) -> list[dict]:
    """agent-facing 文本预算（报告型，不改变退出码）：行/字节与阈值。"""
    base = Path(stack) if stack else (globals().get("STACK") or _stack_root())
    targets: list[tuple[str, Path, int]] = []
    for rel, lim in AGENT_DOC_LIMITS.items():
        targets.append((rel, base / rel, lim))
    for p in sorted((base / "roles").glob("*.md")):
        targets.append((p.relative_to(base).as_posix(), p, _ROLE_DOC_LIMIT))
    for p in sorted((base / "skills").glob("*/guide.md")):
        targets.append((p.relative_to(base).as_posix(), p, _SKILL_GUIDE_LIMIT))
    rows: list[dict] = []
    for rel, path, limit in targets:
        try:
            data = path.read_bytes()
        except OSError:  # noqa: swallow（文件不存在/读不到：预算表跳过该项，不冒充超限）
            continue
        rows.append({"path": rel, "lines": data.count(b"\n") + 1,
                     "bytes": len(data), "limit": limit,
                     "over": len(data) > limit})
    return rows


def doc_budget_warnings(stack: Path | None = None) -> list[dict]:
    out: list[dict] = []
    for row in agent_doc_budget(stack):
        if not row.get("over"):
            continue
        out.append({
            "id": "agent-doc-budget", "severity": "low",
            "title": (f"agent 文档超预算：{row['path']} "
                      f"{row['bytes']} B > {row['limit']} B"),
            "evidence": f"{row['path']} {row['lines']} 行 / {row['bytes']} 字节",
            "measurable": "删复述/指针化或经评审调整 AGENT_DOC_LIMITS",
        })
    return out


def main(argv: list[str]) -> int:
    """命令行入口：让这份检查**有一个能跑的调法**。

    裸跑什么都不做、退出码 0，是最坏的一种"看起来有闸门"：文档里写一句
    `python3 scripts/docscheck.py`，它永远绿，但它什么都没核对。
    所以这里给它自己的输出与退出码。
    """
    limit = 200
    stack = None
    args = list(argv)
    while args:
        a = args.pop(0)
        if a == "--limit":
            limit = int(args.pop(0))
        elif a == "--stack":
            stack = Path(args.pop(0))
        elif a in ("--help", "-h"):
            print("用法: docscheck.py [--limit N] [--stack DIR]\n"
                  "核对 docs/*.md 里写的 bin/agent-stack 子命令与 --选项 是否真的存在；"
                  "核对 pyproject/__init__/CHANGELOG 版本单一事实源。有不一致退出 1。")
            return 0

    found = docs_mismatches(limit, stack)
    found += help_mismatches(stack)
    found += stale_code_doc_refs(limit, stack)
    found += skill_stub_mismatches(limit, stack)
    found += skill_ref_mismatches(limit, stack)
    drift = version_drift(stack)
    if not found:
        print("文档与 CLI 一致（子命令与选项都能在 bin/agent-stack 找到）")
    for m in found:
        print(f"✗ {m['title']}")
        print(f"    {m['evidence'][:220]}")
    if found:
        print(f"\n共 {len(found)} 处文档/代码引用不一致")
    for d in drift:
        print(f"✗ 版本漂移：{d['where']}")
        print(f"    {d['evidence']}")
    for w in doc_budget_warnings(stack):
        print(f"· {w['title']}（报告型，不拦门）")
    return 1 if (found or drift) else 0
