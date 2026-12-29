"""计划校验与调度 —— 全部是**纯函数**，零 token、零副作用。

为什么单独一个模块
------------------
这组逻辑原来散在 `scripts/pipeline.py` 里（约 300 行），与"起会话、跑模型、
合并 git"混在一起。后果：想单独测"计划检查"就得 import 整个 pipeline，
而 import 它会拉起模型中间件、读家目录、注册信号处理——测试要么很慢，
要么干脆测不了。

搬出来之后：`flow/plan_check.py` 只依赖 `contracts` 与标准库，
`tests/unit/test_plan_check.py` 可以在 50 毫秒内跑完 40 条断言。

搬的时候**逻辑一行没改**，只把 `log()` 改成可注入的参数。
"重构顺手改行为"是这类搬迁最常见的翻车方式。
"""

from __future__ import annotations

import fnmatch
import re
import shlex

from agent_stack.contracts import AgentRole, TaskState
from agent_stack.contracts.ag_contract import compat
from agent_stack.core import workspace_paths as WP

# ── 路径归一（**安全相关**，别改成 lstrip）───────────────────
def norm_rel(p: str) -> str:
    """把仓库内相对路径归一成可比较的形状。

    **必须只剥 `./` 前缀，不能写 `.lstrip("./")`。**
    `str.lstrip` 剥的是**字符集合**，不是前缀：
    `"./.git/hooks/pre-commit".lstrip("./")` → `"git/hooks/pre-commit"`，
    开头的点被吃掉了。后果是冻结区清单里的 `.git/hooks/**` 永远匹配不上，
    于是"自主循环不许改 git 钩子"这条闸门**形同虚设**——
    实测 2026-11-01 23:58 规划出的任务就是写 `.git/hooks/pre-commit`，
    闸门放行，执行者在 worktree 里根本建不出这个文件（worktree 的 .git 是
    一个文件不是目录），验证永远不过，白烧三轮返工。
    """
    try:
        return WP.normalize_write_path(p)
    except ValueError:
        # 兼容旧诊断调用：绝对路径与 .. 的逃逸判断要看原始变体，不能在这里
        # 直接抛错或把 .. 解析掉。新写集校验应使用 WP.normalize_write_path。
        s = str(p or "").strip().replace("\\", "/")
        while s.startswith("./"):
            s = s[2:]
        return s.lstrip("/")


def write_set_intersect(a: list[str], b: list[str]) -> bool:
    """写集是否有路径包含冲突；非法路径保持旧比较形状，由路径闸单独拒绝。

    不能让这个纯比较函数把 ``../src/a.py`` 与 ``src/a.py`` 判成相交：
    既有负向守护要求该输入只触发 ``path_escape``，而不是额外的 overlap 码。
    合法路径统一走 core 的分段包含判断。
    """
    sa = {norm_rel(x) for x in (a or [])}
    sb = {norm_rel(x) for x in (b or [])}
    if sa & sb:
        return True
    # 即使另一条路径非法，也不能让它掩盖同组合法路径的包含冲突。
    valid_a, valid_b = [], []
    for items, valid in (((a or []), valid_a), ((b or []), valid_b)):
        for item in items:
            try:
                valid.append(WP.normalize_write_path(item))
            except ValueError:  # noqa: swallow（非法项由独立路径闸拒绝，这里仅收集合法项）
                pass
    return bool(valid_a and valid_b and WP.write_sets_overlap(valid_a, valid_b))


def frozen_match(paths: list[str], patterns: list[str]) -> list[str]:
    """命中冻结区清单的路径（空 = 都不在冻结区）。纯函数，不读文件。

    这份匹配是**唯一**的冻结区判定：`workspace.frozen_hit`（落地前拦）、
    `check_plan`（派活前拦）都调它。规则写两遍迟早漂——一遍支持 `**`
    一遍不支持，等于闸门有一半是假的。

    `fnmatch` 的 `*` **跨 `/`**（它不是 shell glob），所以清单里的
    `src/agent_stack/contracts/**` 能覆盖整棵子树。改成 `fnmatch.filter`
    加路径分段处理会静默缩小冻结范围，别那么写。

    两侧都先 `norm_rel`：清单里是 `config/frozen.json`，规划者可能写成
    `./config/frozen.json` 或反斜杠，不归一就匹配不上——于是"不许改冻结清单
    本身"这条恰好被绕过。
    """
    pats = [norm_rel(p).casefold() for p in (patterns or [])
            if str(p or "").strip()]
    hits: list[str] = []
    for x in (paths or []):
        rel = norm_rel(x)
        if not rel:
            continue
        folded = rel.casefold()
        if any(fnmatch.fnmatch(folded, p) or folded == p for p in pats):
            hits.append(rel)
    return hits


# ── 恒真验证检测 ────────────────────────────────────────────
# 一条"永远返回 0"的验证命令长什么样。
# 末尾用 `||` 兜住 = 失败也走兜底分支 = 退出码恒 0 = 它证明不了任何事。
_TOOTHLESS_TAIL = re.compile(r"\|\|\s*(true|:|exit\s+0|echo\b.*)\s*$", re.S)
# `&& true` / `; true` 同样是恒真：前半段失败时，后半段根本不会跑，
# 但**整条命令的退出码仍然由 true 决定**（这里只看"整体能不能失败"）。
_TRIVIAL_TAIL = re.compile(r"(?:\|\||&&|;)\s*(true|:|exit\s+0)\s*$", re.S)

# `bash -c '…'` / `sh -c '…'` 的包装。
#
# 原来只拦裸的 `true` / `exit 0`，于是
#     bash -c 'exit 0'
#     sh -c 'test -f x && true'
# 这两类一路通过——它们的"唯一动作"就是返回 0，和裸 true 没有区别。
# **不能误杀 `bash -c 'pytest tests/'`**：包装体里只要有一个真动作，
# 退出码就由那个动作决定，必须放行。
_SHELL_WRAP = re.compile(
    r"^(?:\S*/)?(?:bash|dash|zsh|sh)\s+-[A-Za-z]*c\s+(.+)$", re.S)
_TRIVIAL_ACTIONS = {"true", ":", "exit", "exit 0", "exit 0;",
                    "/bin/true", "/usr/bin/true"}

# `python3 -c "…print(…)"` 这种：python 进程退出码只取决于有没有抛异常，
# `print` 永远是 0。所以它**无论查什么结论都是"通过"**。
_PY_INLINE = re.compile(r"""python3?\s+-c\s+("|')""", re.S)
# unittest 的 assertEqual/assertRaises 等断言方法同样会抛 AssertionError，
# 也能让退出码非零；不能因为它们不是 bare `assert` 就判成永远返回 0。
_PY_CAN_FAIL = re.compile(
    r"\b(sys\.exit|raise\b|assert\b|exit\(|SystemExit)"
    r"|\.assert[A-Z]\w*\s*\(|\bself\.fail\s*\(")

# ── 占位符检测 ──────────────────────────────────────────────
# `toothless_verify` 只回答"这条命令能不能失败"。一条能失败但指向
# `github.com/example/repo` 的命令，仍然证明不了真实世界交付：
# 它只会稳定地失败（把任务卡死），或者被换成 `grep` 本地占位文件后通过。
# 这两种都不是交付。这里把"明显是占位/示例"的命令单独拦出来。
_BRACE_PLACEHOLDER = re.compile(r"\{[A-Za-z_][A-Za-z0-9_]*\}")
_TODO_PLACEHOLDER = re.compile(r"\b(?:TODO|FIXME|PLACEHOLDER)\b(?!\.\w)", re.I)
_PLACEHOLDER_PATTERNS = (
    (_BRACE_PLACEHOLDER, "含未替换的占位变量（{owner}/{repo}/…）"),
    (re.compile(r"\bexample\.(com|org|net)\b", re.I), "指向 example.com 示例站点"),
    (re.compile(r"github\.com/(user|example|your[-_]?name)/", re.I),
     "指向 github.com/user|example|your-name 示例仓库"),
    (_TODO_PLACEHOLDER, "含 TODO/FIXME/PLACEHOLDER"),
)
# 整条命令就是一段 Python 代码（`python -c '…'` / `python - <<EOF`）：花括号
# 是语言语法（dict 字面量、f-string 插值 `f"{name}"`），不是"未替换的占位符"。
# 真机实测（2026-12-27 e2e-smoke4）：planner 写 `python3 -c 'assert f"{name}" ...'`
# 被 `{name}` 规则误杀，白烧一轮 C1 重规划。
_PYTHON_CMD_RX = re.compile(r"^\s*(?:env\s+)?(?:\S*/)?python[\d.]*\b")
_BARE_CHAT_HOME = re.compile(
    r"https?://(?:www\.)?(?:discord\.com|slack\.com)/?(?:[\"'\s]|$)", re.I)
#: 明显是"对外发送"的动作。只认发送类动词，避免把"收集联系记录/整理媒体名单"
#: 这类纯调研误判成外部联系。
_OUTREACH_HINT = re.compile(
    r"发送邮件|发邮件|发私信|私信联系|邮件联系|联系媒体|联系博主|"
    r"投稿|投递|约采访|采访邀请|发出邀请|发送消息", re.I)

#: 对外联系任务的证据文件。提示词、确定性闸、测试都从这里取路径，
#: 避免提示词写 outreach/evidence.jsonl、校验却认另一个文件名。
OUTREACH_EVIDENCE_REL = "outreach/evidence.jsonl"

#: external_contact 必需字段。kind 只用于生成提示词；校验保持历史兼容
#: （非空字符串/列表、整数容忍 bool 等），不借单一事实源悄悄收紧行为。
OUTREACH_REQUIRED_FIELDS = (
    ("recipients", "list", "收件人名单"),
    ("channel", "text", "渠道"),
    ("body", "text", "发送内容"),
    ("min_records", "int", "至少几条可核记录"),
)


def outreach_prompt_clause() -> str:
    """生成 micro planner 提示词中的 external_contact 硬字段说明。"""
    fields = "、".join(f"{key}（{label}）"
                       for key, _kind, label in OUTREACH_REQUIRED_FIELDS)
    return (
        "对外联系类任务（发邮件/提 issue/联系外部团队）"
        "必须给 approval=external_contact，并在 outreach 里写 "
        f"{fields}，且 write_set 必须含 {OUTREACH_EVIDENCE_REL}；"
        "缺任一项会被确定性闸直接打回。"
    )


def placeholder_verify(cmd: str) -> str:
    """这条验收命令是不是指向占位/示例地址？是就返回原因，否则空串。

    为什么和 `toothless_verify` 分开：一条命令可以既"能失败"又"永远证明不了
    目标"——`curl -f https://discord.com` 能失败，但它验证的是厂商首页；
    `jq -e '.download_url'` 能失败，但占位 URL 也能被读出来。真实世界交付
    必须把这两类都拦住。
    """
    s = str(cmd or "")
    python_code = bool(_PYTHON_CMD_RX.match(s) or _PY_INLINE.search(s))
    for rx, why in _PLACEHOLDER_PATTERNS:
        if python_code and rx in (_BRACE_PLACEHOLDER, _TODO_PLACEHOLDER):
            # Python 代码里的 {name}/{'a': 1} 是语法；TODO 也可能是被测业务数据
            # （例如任务本身就是实现 TODO 解析器），不是未填写的占位符。
            continue
        if rx.search(s):
            return why
    if _BARE_CHAT_HOME.search(s):
        return "指向 discord.com/slack.com 通用首页，不是项目专属入口"
    return ""


#: 整条"命令"就是一个大写状态词（BLOCKED/TBD/N/A…）——不是可执行命令。
_JUNK_VERIFY_RX = re.compile(r"^[A-Z][A-Z_]{1,}$")
#: 验收命令里像文件路径的 token（带扩展名；/tmp 等绝对路径没人 write，
#: 不会被跨切片闸误伤）。
_VERIFY_PATH_RX = re.compile(r"(?:^|[\s\"'=(])([.\w][\w./-]*\.[A-Za-z0-9]{1,8})\b")


def _cross_slice_refs(task: dict, owners: dict[str, str]) -> list[tuple[str, str]]:
    """验收命令引用的、属于**别的任务** write_set 的路径 → [(path, owner_id)]。

    引用他片产物本身合法（集成验收就该这样），但必须声明 depends_on——
    否则跑到的时机那文件可能还不存在（p9 的 verify 是字面 BLOCKED、
    p7 不等 p4 就 grep 它的产物，都是 2026-11-11 m2 实测）。
    """
    tid = str(task.get("id") or "")
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for c in (task.get("verify_commands") or []):
        for m in _VERIFY_PATH_RX.finditer(str(c)):
            pth = norm_rel(m.group(1))
            owner = owners.get(pth)
            if owner and owner != tid and pth not in seen:
                seen.add(pth)
                out.append((pth, owner))
    return out


def _chain_depth_problems(tasks: list[dict], *, limit: int = 6) -> list[tuple[str, str]]:
    """依赖链最长路径 ≥ limit 的任务 → [(task_id, 原因)]。

    「按部分并行分解」是 v3 的核心要求；规划者经常把能并行的部分串成
    一条长链（实测 2026-11-11 m2：p1→p2→p5→p6→p7→p8→p9，7 层串行把
    波内并行退化成单线程）。只提示不改写——真实的数据依赖仍该串行。
    """
    ids = {str(t.get("id") or "") for t in tasks}
    deps = {str(t.get("id") or ""): [str(d) for d in (t.get("depends_on") or [])
                                     if str(d) in ids] for t in tasks}
    memo: dict[str, int] = {}

    def depth(tid: str, seen: frozenset) -> int:
        if tid in memo:
            return memo[tid]
        if tid in seen:  # 环不在本闸内（依赖存在性已另判），防递归即可
            return 0
        best = max((depth(d, seen | {tid}) for d in deps.get(tid) or []),
                   default=0)
        memo[tid] = best + 1
        return memo[tid]

    out: list[tuple[str, str]] = []
    for t in tasks:
        tid = str(t.get("id") or "")
        d = depth(tid, frozenset())
        if d >= limit:
            out.append((tid, f"依赖链深 {d} ≥ {limit}：逐条检查每条边是否"
                        "真有数据依赖，能并行的部分并行"))
    return out


def _shell_body(cmd: str) -> str:
    """取出 `bash -c '…'` 的包装体（剥掉外层引号）。不是包装命令返回空串。"""
    m = _SHELL_WRAP.match(str(cmd or "").strip())
    if not m:
        return ""
    body = m.group(1).strip()
    if len(body) >= 2 and body[0] in ("'", '"') and body[-1] == body[0]:
        body = body[1:-1].strip()
    return body


def _only_trivial(body: str) -> bool:
    """包装体是不是"由 true/exit 0 串起来、没有任何真动作"。"""
    acts = [p.strip() for p in re.split(r"\|\||&&|;|\n", body) if p.strip()]
    return bool(acts) and all(a in _TRIVIAL_ACTIONS for a in acts)


def _shell_segments(cmd: str) -> list[tuple[str, str]]:
    """按**未加引号**的 shell 控制符切成 [(简单命令, 前导控制符)]。

    只看"最后一段 + 它的前导控制符"是为了判断整条命令的退出码由谁决定，
    而不是看到开头是 echo/printf 就判死。真机实测（2026-12-27 e2e-smoke2）：
        printf 'hello\\n' | cmp -s - hello.txt
    被"echo/printf 永远返回 0"误杀——管道退出码由最后的 `cmp` 决定，它**能
    失败**。同理 `test -f x && echo ok` 在 test 失败时返回非零（能失败）；
    而 `test -f x; echo ok`、`test -f x | echo ok` 的退出码恒由 echo 决定（恒真）。
    引号里的控制符不算分隔（`echo "a; b"` 仍是一段）。
    """
    s = str(cmd or "")
    segs: list[tuple[str, str]] = []
    cur: list[str] = []
    op = ""
    quote = ""
    i = 0

    def _flush(next_op: str) -> None:
        nonlocal cur, op
        text = "".join(cur).strip()
        if text:
            segs.append((text, op))
        cur = []
        op = next_op

    while i < len(s):
        ch = s[i]
        if quote:
            cur.append(ch)
            if ch == "\\" and quote == '"' and i + 1 < len(s):
                cur.append(s[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            cur.append(ch)
            i += 1
            continue
        if ch == "\\" and i + 1 < len(s):
            cur.append(ch)
            cur.append(s[i + 1])
            i += 2
            continue
        if ch == "&" and i + 1 < len(s) and s[i + 1] == "&":
            _flush("&&")
            i += 2
            continue
        if ch == "|" and i + 1 < len(s) and s[i + 1] == "|":
            _flush("||")
            i += 2
            continue
        if ch in (";", "\n", "&", "|"):
            _flush(ch)
            i += 1
            continue
        cur.append(ch)
        i += 1
    _flush("")
    return segs


def _echo_or_trivial_segment(seg: str) -> bool:
    """这一段简单命令是否恒返回 0（echo/printf/true/:/exit 0）。"""
    s = seg.strip()
    if s in _TRIVIAL_ACTIONS or s in ("echo", "printf"):
        return True
    return s.startswith("echo ") or s.startswith("printf ")


def _last_segment_toothless(segs: list[tuple[str, str]]) -> bool:
    """最后一段是不是"恒真的 echo/printf/true/:"且不受前面 && 的条件保护。

    `A && echo ok`：A 失败时整体非零 → 能失败，不算恒真；
    `A; echo ok` / `A | echo ok` / 裸 `echo ok`：退出码永远归 echo → 恒真。
    `A || echo ok` 由 `_TOOTHLESS_TAIL` 单独报（兜住了失败）。
    """
    if not segs:
        return False
    last, op = segs[-1]
    if op in ("&&", "||"):
        return False
    return _echo_or_trivial_segment(last)


def toothless_verify(cmd: str) -> str:
    """这条验证命令能不能**失败**？不能失败就返回原因（空串 = 能失败，合格）。

    为什么必须判：实测 2026-11-02 00:24，规划者给执行者的验证命令是
        test -f .git/hooks/pre-commit && test -x .git/hooks/pre-commit || echo HOOK_INVALID
    文件根本不存在，`test -f` 失败，但 `|| echo` 把退出码兜成 0——于是
    "验证通过"了，产物其实没做成。验证器是整条流水线**唯一的客观证据**，
    一条恒真的验证命令等于把这道闸拆了，而且不会有任何测试变红。

    echo/printf 只在退出码归它时才算恒真（见 `_last_segment_toothless`）。
    """
    s = str(cmd or "").strip()
    if not s:
        return "空命令"
    # 尾分号不改变语义（`exit 0;` 与 `exit 0` 等价）。
    if s.rstrip(";").strip() in ("true", ":", "exit 0", "/bin/true",
                                 "/usr/bin/true"):
        return "恒真命令"
    segs = _shell_segments(s)
    if segs and _last_segment_toothless(segs):
        last = segs[-1][0]
        if last.startswith(("echo ", "printf ")) or last in ("echo", "printf"):
            return "echo/printf 永远返回 0"
    if _TOOTHLESS_TAIL.search(s):
        return "末尾用 || 兜住了退出码（失败也返回 0）"
    if _TRIVIAL_TAIL.search(s):
        return "末尾用 &&/; + true 兜住了退出码（前面失败也返回 0）"
    body = _shell_body(s)
    if body:
        bsegs = _shell_segments(body)
        if _only_trivial(body):
            return "shell -c 包装体里唯一动作是 true/exit 0"
        if bsegs and _last_segment_toothless(bsegs):
            blast = bsegs[-1][0]
            if blast.startswith(("echo ", "printf ")) or blast in ("echo", "printf"):
                return "shell -c 包装体是 echo/printf，永远返回 0"
        if _TOOTHLESS_TAIL.search(body) or _TRIVIAL_TAIL.search(body):
            return "shell -c 包装体用 true 兜住了退出码"
    if _PY_INLINE.search(s) and not _PY_CAN_FAIL.search(s):
        return "python -c 片段里没有 sys.exit/raise/assert，print 永远返回 0"
    return ""


def _verify_write_files(task: dict) -> list[str]:
    return [str(x).strip() for x in (task.get("write_set") or [])
            if str(x).strip()]


def _verify_filter_commands(task: dict, log) -> tuple[list[str], list[str]]:
    given = [str(c).strip() for c in (task.get("verify_commands") or [])
             if str(c).strip()]
    good, bad = [], []
    for c in given:
        why = toothless_verify(c) or placeholder_verify(c)
        (bad if why else good).append((c, why) if why else c)
    for c, why in bad:
        log(f"  ! 剔掉一条无效的验证命令（{why}）：{c[:90]}")
    return given, good


def _verify_enhance(task: dict, given: list[str], good: list[str],
                    protected: set[str] | None, log) -> list[str]:
    prot = {str(x).strip() for x in (protected or set()) if str(x).strip()}
    weak = [c for c in good if _existence_only(c)]
    keep_weak = [c for c in weak if c in prot]
    drop_weak = [c for c in weak if c not in prot]
    if weak:
        files = _verify_write_files(task)
        strong = [_strong_verify_for(f) for f in files[:4]]
        if strong:
            log(f"  ↑ 增强存在性判据（{len(weak)} 条 → 结构/语法/内容检查）："
                f"{', '.join(files[:2])}")
            good = [c for c in good if c not in drop_weak] + strong + keep_weak
    if good:
        return good
    files = _verify_write_files(task)
    if files and given:
        log(f"  ! 规划给的验证命令都不能失败，改用产物存在性兜底：{files[:2]}")
    # 报告型角色（explorer/planner/assembler…）的 md 产物走结构检查；
    # 实现型角色的 py/json/html/sh 产物走语法/结构检查。按后缀分派，
    # 不再按角色分两套——两套口径迟早漂。
    return [_strong_verify_for(f) for f in files]


def ensure_verify(task: dict, log=None,
                  protected: set[str] | None = None) -> list[str]:
    """保证这个任务至少有一条**能失败**的验证命令。

    兜底比放开闸安全：`test -s <file>` 至少能证明"产物真的被创建了"。
    但"能失败"不等于"有判定力"（2026-11-15 审计：plan.review 只有 23%
    通过，缺陷高度集中在 `test -s`/`test -f` 这类存在性判据）。所以这里
    对**只查存在**的命令做确定性增强：按产物类型补结构/语法/内容检查。
    增强发生在模型计划审查**之前**，否则检查者会先因为弱判据打回，
    再让规划者改一轮——那是把确定性工作交给模型重试。

    `protected`：Epic 需求要求**原样纳入**的验收命令。它们即使看起来弱也
    不能删（删了 `requirement_uncovered` 会永远找不到原文）；这里保留原文
    并额外追加内容检查，两个目的都满足。

    write_set 也为空 → 返回空 → 登记失败 → 该任务不执行（"计划没有产出物"）。
    """
    log = log or (lambda m: None)
    given, good = _verify_filter_commands(task, log)
    return _verify_enhance(task, given, good, protected, log)


def _existence_only(cmd: str) -> bool:
    """这条命令是不是**只查存在/非空**（test -s / -f / -e / -d）。"""
    return bool(re.match(
        r"^\s*(?:test\s+-[sefd]\s+\S+|\[\s+-[sefd]\s+\S+\s+\])\s*$",
        str(cmd or "").strip()))


def _strong_verify_for(path: str) -> str:
    """按产物类型给一条**内容层**判据：文件坏了/空了/语法错时必须失败。"""
    q = shlex.quote(str(path))
    low = str(path).lower()
    if low.endswith(".md"):
        return (f"test -s {q} && grep -Eq '^#{{1,3}} ' {q} "
                f"&& [ \"$(wc -l < {q})\" -ge 4 ]")
    if low.endswith(".py"):
        return f"python3 -m py_compile {q}"
    if low.endswith(".json"):
        return f"python3 -c \"import json;json.load(open({q}))\""
    if low.endswith((".html", ".htm")):
        return (f"test -s {q} && grep -Eqi '<(body|html|title)' {q} "
                f"&& [ \"$(wc -c < {q})\" -ge 200 ]")
    if low.endswith((".sh", ".bash")):
        return f"bash -n {q}"
    return f"test -s {q} && [ \"$(wc -c < {q})\" -ge 80 ]"


def role_of(task: dict) -> str:
    """这个任务由哪个角色做。v3 的字段叫 `agent`，v2 的叫 `role`。

    写成一处而不是两处各读一遍，因为**分开读会读成一个死闸**：
    `Workstream.to_dict()` 发的是 `agent`，而 `check_plan` 与 `ensure_verify`
    读的是 `role` → 永远取到 None → 落到默认 "executor" → "未知角色"这条
    检查在 v3 里一次都没触发过，报告型角色"必须给内容检查"那条兜底也从来没
    生效过。实测 2026-11-04：规划者给 p4 派了 `scribe`（流程跑不起来），
    这道本该拦住它的闸静默放行。
    """
    return str(task.get("agent") or task.get("role") or "executor").strip().lower()


# ── 目标覆盖 ────────────────────────────────────────────────
# 目标里点名的"像文件名"的东西。用来判"计划有没有漏掉用户明确要的产物"。
_NAMED_RE = re.compile(
    r"[A-Za-z0-9_][A-Za-z0-9_./-]*\.(?:md|py|sh|json|ya?ml|txt|toml|cfg|ini|html|js|ts)")


def goal_uncovered(goal: str, tasks: list[dict]) -> list[str]:
    """目标里点名、但没有任何任务的 write_set 覆盖的产物。

    为什么要有：规划者会**悄悄缩小目标**。实测 2026-11-02 01:28，目标是
    "创建 alpha.md、beta.md、gamma.md 三个文件"，交上来的计划只有 alpha.md，
    流水线照样报"全部完成"——用户要的三个东西只做了一个，而且没人发现。
    这不是并发问题，是**计划覆盖率**问题，必须单独查。
    """
    named = {m.split("/")[-1] for m in _NAMED_RE.findall(goal or "")}
    # 先归一化再取 basename：规划者可能写 `docs\alpha.md`，直接 split("/")
    # 会把整段当文件名，于是"目标覆盖"永远判缺。
    covered = {norm_rel(p).split("/")[-1] for t in tasks
               for p in (t.get("write_set") or []) if norm_rel(p)}
    return sorted(n for n in named if n not in covered)


# ── 文档/测试的依赖推断 ─────────────────────────────────────
# 用户口径：checker 检查完没问题，才该把成果交给接下来的 agent。
# 实现上"接下来"由 depends_on 表达；但规划者经常把 README/测试写成
# 独立部分，和实现同波并行——于是 scribe 在实现还没被 checker 通过时
# 就开始写"它已经能做什么"。这是 2026-11-11 m4 实测到的流程错误。
_DOC_HINT = re.compile(r"readme|文档|说明|使用指南|usage|contributing", re.I)
_TEST_HINT = re.compile(r"\btest\b|测试|pytest|unittest|verify|验收|验证脚本", re.I)


def _is_doc_task(t: dict) -> bool:
    agent = role_of(t)
    ws = [norm_rel(x) for x in (t.get("write_set") or [])]
    goal = f"{t.get('goal') or ''} {t.get('part') or ''}"
    md = [x for x in ws if x.lower().endswith((".md", ".txt"))
          or "readme" in x.lower()]
    # 只把"描述实现的文档"算进来；一篇独立的市场/竞品报告不应该被强制
    # 依赖代码实现（那会误伤调研型 scribe）。
    about_impl = bool(_DOC_HINT.search(goal)) or any(
        "readme" in x.lower() for x in ws)
    return bool(md and about_impl and (agent in ("scribe", "planner", "assembler")
                                       or "readme" in " ".join(ws).lower()))


def _is_test_task(t: dict) -> bool:
    agent = role_of(t)
    ws = [norm_rel(x) for x in (t.get("write_set") or [])]
    tests = [x for x in ws if x.startswith("tests/") or "test_" in x
             or "verify" in x.lower() or x.endswith(".sh")]
    return bool(tests or (agent in ("executor", "assembler")
                          and _TEST_HINT.search(
                              f"{t.get('goal') or ''} {t.get('part') or ''}")))


def _is_impl_task(t: dict) -> bool:
    if role_of(t) != "executor" or _is_test_task(t):
        return False
    ws = [norm_rel(x) for x in (t.get("write_set") or [])]
    return bool([x for x in ws if x.startswith(("src/", "app/", "lib/"))
                 or x.endswith(".py")])


def _dep_closure(tid: str, by_id: dict[str, dict]) -> set[str]:
    seen: set[str] = set()
    stack = [tid]
    while stack:
        cur = stack.pop()
        for d in (by_id.get(cur, {}).get("depends_on") or []):
            d = str(d)
            if d not in seen:
                seen.add(d)
                stack.append(d)
    return seen


def _missing_impl_deps(tasks: list[dict]) -> dict[str, list[str]]:
    """文档/测试/验收部分必须（直接或间接）依赖实现部分。"""
    by_id = {str(t.get("id") or ""): t for t in tasks}
    impl = [str(t.get("id") or "") for t in tasks if _is_impl_task(t)]
    bad: dict[str, list[str]] = {}
    # WBS 树校验（2026-11-14）：parent 存在/无环/父节点带集成验收
    bad.update(_wbs_tree_problems(tasks))
    if not impl:
        return bad
    for t in tasks:
        tid = str(t.get("id") or "")
        if not (_is_doc_task(t) or _is_test_task(t)):
            continue
        deps = _dep_closure(tid, by_id)
        miss = [x for x in impl if x not in deps and x != tid]
        if miss:
            bad[tid] = ["文档/测试/验收部分必须依赖实现部分（checker 通过后才接手）："
                        + "、".join(miss)]
    return bad


# ── 发现切片的研究扇出 ──────────────────────────────────────
# ── 计划校验 ────────────────────────────────────────────────
def _malformed_verify(cmd: str) -> str:
    """验收命令**本身语法就坏** → 返回原因；空串 = 形状可用。

    纯解析、零执行副作用：`bash -n -c` 只解析不跑；`compile()` 只编译
    python 内联体。实测 2026-11-12：规划者给出
    `python3 -c "import pathlib, sys; sys.exit(0 if pathlib.Path("`——
    括号不闭合的验收命令**永远不可能通过**，派出去就是白烧 3 轮返工
    才 stalled。这类"必死命令"在计划闸就拦下，让规划者当场重给。
    """
    import os as _os
    import subprocess as _sp
    s = str(cmd or "").strip()
    if not s:
        return ""
    if _os.name == "nt":
        # Windows 上 `bash` 多半是 WSL，输出编码/语义都与 POSIX 不同：
        # 拿它判"POSIX 验收命令语法"会误杀好命令（实测：test -s a.md 被
        # UTF-16 输出解成"语法不过"）。解析器不可靠时放行，交给执行期。
        return ""
    try:
        r = _sp.run(["bash", "-n", "-c", s], capture_output=True,
                    text=True, encoding="utf-8", errors="replace", timeout=10)
    except (OSError, _sp.TimeoutExpired):  # noqa: swallow（解析器 absent 时放行，别让闸卡死计划）
        return ""
    if r.returncode != 0:
        why = ((r.stderr or "").strip().splitlines() or ["?"])[-1]
        return f"shell 语法解析不过：{why[:100]}"
    m = re.search(r"python3?\b[^;&|]*?-c\s+([\"'])(.*?)\1", s)
    if m:
        body = m.group(2)
        # shell 层的转义变体都试一遍（" → " 等），全编译不过才算坏——
        # 宁可放行一条怪命令，也不误杀一条能跑的。
        cands = [body, body.replace('\\"', '"'), body.replace("\\'", "'")]

        def _compiles(code: str) -> bool:
            try:
                compile(code, "<verify>", "exec")
                return True
            except SyntaxError:
                return False
        if not any(_compiles(c) for c in cands):
            try:
                compile(body, "<verify>", "exec")
            except SyntaxError as exc:
                return f"python -c 代码编译不过（{exc.msg}，行 {exc.lineno}）"
            return "python -c 代码编译不过"
    return ""


def _wbs_tree_problems(parts: list[dict]) -> dict[str, list[str]]:
    """WBS 树校验（2026-11-14 用户口径：规划者用 WBS 拆解）：
    parent 必须存在、不得成环、父节点必须自带集成验收命令
    （父节点是聚合验收点，depends_on 全部子节点；叶子才直接交付）。"""
    ids = {str(x.get("id") or "") for x in parts}
    bad: dict[str, list[str]] = {}
    parent_of = {}
    for x in parts:
        par = str(x.get("parent") or "").strip()
        if not par:
            continue
        pid = str(x.get("id") or "")
        if par not in ids:
            bad.setdefault(pid, []).append(f"{pid} 的 parent={par} 不存在")
        elif par == pid:
            bad.setdefault(pid, []).append(f"{pid} 的 parent 指向自身")
        else:
            parent_of[pid] = par
    for pid in parent_of:
        seen, cur = set(), pid
        while cur in parent_of:
            if cur in seen:
                bad.setdefault(pid, []).append(f"WBS 层级成环：{cur}")
                break
            seen.add(cur)
            cur = parent_of[cur]
    kids = set(parent_of.values())
    for x in parts:
        pid = str(x.get("id") or "")
        if pid in kids and not (x.get("verify_commands") or []):
            bad.setdefault(pid, []).append(
                f"父节点 {pid} 是聚合验收点，必须带集成验收命令"
                "（depends_on 全部子节点 + 自己的 verify）")
    return bad


# ── 选型与许可证闸（v6.23，阶段 1）──────────────────────────
# 外部经验：动手前先评估开源方案；许可证决定能不能商用。这套判定必须
# 是程序闸——模型"声明"自己查过许可证，和事实是两件事。
STACK_KINDS = {"oss", "internal", "build"}

#: 宽松协议：保留版权声明即可商用/闭源。
PERMISSIVE_LICENSES = {
    "mit", "apache-2.0", "apache 2.0", "bsd-2-clause", "bsd-3-clause",
    "bsd-2", "bsd-3", "isc", "unlicense", "0bsd", "cc0-1.0", "zlib",
    "bsl-1.0", "wtfpl",
}
#: 弱传染：改库本身要开源，链接/使用通常不传染主程序；仍要写清义务。
WEAK_COPYLEFT_LICENSES = {
    "mpl-2.0", "epl-2.0", "cddl-1.0", "lgpl-2.1", "lgpl-2.1-only",
    "lgpl-2.1-or-later", "lgpl-3.0", "lgpl-3.0-only", "lgpl-3.0-or-later",
}
#: 强传染：基于它的二次开发通常必须同样开源，闭源商业项目高风险。
STRONG_COPYLEFT_LICENSES = {
    "gpl-2.0", "gpl-2.0-only", "gpl-2.0-or-later", "gpl-3.0",
    "gpl-3.0-only", "gpl-3.0-or-later", "agpl-3.0", "agpl-3.0-only",
    "agpl-3.0-or-later", "sspl-1.0", "osl-3.0", "eupl-1.2",
    "cc-by-sa-3.0", "cc-by-sa-4.0",
}
#: 仓内既有实现/自研，不是外部许可证问题。
INTERNAL_LICENSES = {"internal", "proprietary", "own", "project", "n/a", "none"}

#: 改这些文件 = 计划在动依赖。必须要么给出 stack，要么写 stack_note
#: 说明"没有新增依赖"。pyproject 常被用来改版本号，不在此列——只有
#: 明确的依赖清单才触发，避免把版本号改动当成选型。
DEP_MANIFESTS = (
    "package.json", "package-lock.json", "pnpm-lock.yaml", "yarn.lock",
    "requirements.txt", "requirements-dev.txt", "cargo.toml", "go.mod",
    "gemfile", "composer.json", "pom.xml", "build.gradle", "build.gradle.kts",
)

#: 前端文件后缀：涉及它们时计划必须写 UI/交互改动思路。
FRONTEND_SUFFIXES = (".html", ".htm", ".css", ".scss", ".sass", ".less",
                     ".jsx", ".tsx", ".vue", ".svelte")


def _norm_license(v: object) -> str:
    return " ".join(str(v or "").strip().lower().split())


def _truthy(v: object) -> bool:
    if isinstance(v, bool):
        return v
    return str(v or "").strip().lower() in ("1", "true", "yes", "y", "是")


def _stack_license_problems(label: str, lic: str, note: str,
                            approved: bool) -> list[str]:
    """oss 条目的许可证合规检查。"""
    if not lic:
        return [f"{label}: 缺 license——许可证未知的方案不能直接采用"]
    if lic in PERMISSIVE_LICENSES:
        return []
    if lic in WEAK_COPYLEFT_LICENSES:
        if not note:
            return [f"{label}: {lic} 是弱传染协议，license_note 要写清"
                    "修改库本身/分发时的开源义务"]
        return []
    if lic in STRONG_COPYLEFT_LICENSES:
        if not (approved and note):
            return [f"{label}: {lic} 是强传染协议，必须 human_approved=true "
                    "且 license_note 写清商用/开源义务——等人工决定"]
        return []
    if lic in INTERNAL_LICENSES:
        if not (approved and note):
            return [f"{label}: license={lic} 不是可核的开源协议，"
                    "必须人工批准并说明授权来源"]
        return []
    return [f"{label}: 许可证 {lic!r} 未知——先调研清楚，"
            "不能把未知许可证当宽松协议用"]


def _stack_entry_problems(e: dict, i: int, names: set[str]) -> list[str]:
    name = str(e.get("name") or "").strip()
    label = f"stack[{i}]" + (f" {name}" if name else "")
    kind = str(e.get("kind") or "").strip().lower()
    source = str(e.get("source") or "").strip()
    lic = _norm_license(e.get("license"))
    note = str(e.get("license_note") or "").strip()
    approved = _truthy(e.get("human_approved"))
    why_not = str(e.get("why_not_existing") or "").strip()
    probs: list[str] = []
    if not name:
        probs.append(f"{label}: 缺 name")
    elif name in names:
        probs.append(f"{label}: 重名——同一方案只写一条")
    names.add(name)
    if kind not in STACK_KINDS:
        probs.append(f"{label}: kind={kind or '（空）'} 不是 oss|internal|build")
        return probs
    if kind in ("oss", "internal") and not source:
        probs.append(f"{label}: 缺 source（仓库/URL/内部路径）")
    if kind == "internal":
        # 仓内实现不需要外部许可证，但写 internal 更清楚。
        return probs
    if kind == "build":
        if not why_not:
            probs.append(f"{label}: 自研必须写 why_not_existing"
                         "（查过哪些现成实现、为什么不用）")
        return probs
    # kind == oss：许可证是硬信息。
    probs.extend(_stack_license_problems(label, lic, note, approved))
    return probs


def stack_problems(stack: list[dict] | None, stack_note: str,
                   tasks: list[dict]) -> list[str]:
    """选型声明是否合格。返回空 = 通过；否则是计划级问题（不可剔任务蒙混）。

    规则来自外部经验（2026-11-15）：
      · 优先复用成熟开源/仓内实现，自研必须说明为什么现成方案不行；
      · 许可证必须可知：GPL/AGPL/SSPL 等强传染协议要人工批准并写清义务；
      · 改了依赖清单却没有任何选型声明 = 计划在偷偷引入依赖。
    """
    entries = [x for x in (stack or []) if isinstance(x, dict)]
    probs: list[str] = []
    names: set[str] = set()
    for i, e in enumerate(entries, 1):
        probs.extend(_stack_entry_problems(e, i, names))

    manifests = sorted({
        norm_rel(x) for t in tasks for x in (t.get("write_set") or [])
        if norm_rel(x).rsplit("/", 1)[-1].lower() in DEP_MANIFESTS
    })
    if manifests and not entries and not str(stack_note or "").strip():
        probs.append("计划会改依赖清单（" + "、".join(manifests[:4]) + "），"
                     "但没有 stack 选型声明；没有新增依赖就写 stack_note 说明")
    return probs


def _is_executor_task(task: dict) -> bool:
    return str(task.get("kind") or task.get("agent") or "") == "executor"


def _executor_advisories(t: dict) -> list[str]:
    """单个 executor 任务的五要素缺口与前端 ui_impact 提醒。"""
    out: list[str] = []
    tid = str(t.get("id") or "?")
    if not [x for x in (t.get("edge_cases") or []) if str(x).strip()]:
        out.append(f"{tid}: 没写 edge_cases（边界/异常场景与处理策略）")
    if not [x for x in (t.get("human_decisions") or []) if str(x).strip()]:
        out.append(f"{tid}: 没写 human_decisions（需人工决策的节点；"
                   "没有就写「无」）")
    if not str(t.get("docs_impact") or "").strip():
        out.append(f"{tid}: 没写 docs_impact（要更新哪份文档，或「无（理由）」）")
    if not str(t.get("cleanup") or "").strip():
        out.append(f"{tid}: 没写 cleanup（替换旧方案要删什么，或「无（理由）」）")
    frontend = [norm_rel(x) for x in (t.get("write_set") or [])
                if norm_rel(x).lower().endswith(FRONTEND_SUFFIXES)]
    if frontend and not str(t.get("ui_impact") or "").strip():
        out.append(f"{tid}: 涉及前端文件（{'、'.join(frontend[:3])}）"
                   "但没写 ui_impact（UI/交互改动思路）")
    return out


def _shared_contract_advisory(execs: list[dict]) -> list[str]:
    if len(execs) >= 2 and not any(
            str(t.get("shared_context") or "").strip() for t in execs):
        return ["有多个实现部分，但计划没写 shared_contract——并行 agent "
                "会各自做隐式决定（接口/命名/数据形状/样式令牌）"]
    return []


def plan_advisories(tasks: list[dict]) -> list[str]:
    """方案五要素的缺口清单——**不剔任务**，交给计划审查者裁决。

    为什么不进 `check_plan` 的硬失败：缺一句"边界场景"不等于计划不能做，
    直接剔掉一个合规部分代价过大；但也不能静默——计划审查者必须看见
    缺口并决定打回。这是"程序给事实，模型下判断"的分工。

    兼容两套计划词表：经典链写 `agent`，Quad C1 写 `kind`。
    """
    out: list[str] = []
    for t in tasks:
        if not _is_executor_task(t):
            continue
        out.extend(_executor_advisories(t))
    execs = [t for t in tasks if _is_executor_task(t)]
    out.extend(_shared_contract_advisory(execs))
    return out[:12]


def _plan_role_problems(t: dict, roles: set[str], can) -> list[str]:
    probs: list[str] = []
    role = role_of(t)
    if role not in roles:
        probs.append(f"未知角色：{role}")
    elif can is not None and role not in can:
        probs.append(f"角色 {role} 在注册表里但流程跑不起来（没有 Agent 实现），"
                     f"能派：{'、'.join(sorted(can))}")
    return probs


def _plan_shape_problems(t: dict, require_part: bool) -> list[str]:
    # 工作流形状声明校验（2026-11-14）：flow 枚举 / stage 非负整数
    probs: list[str] = []
    fv = str(t.get("flow") or "").strip().lower()
    if fv and fv not in ("direct", "review"):
        probs.append(f"flow={fv!r} 不是 direct|review")
    try:
        if int(t.get("stage") or 0) < 0:
            probs.append("stage 不能为负")
    except (TypeError, ValueError):
        probs.append("stage 必须是整数")
    if require_part and not str(t.get("part") or "").strip():
        probs.append("part 为空（无法判断属于哪个部分）")
    return probs


def _plan_write_problems(ws: list[str], frozen: list[str] | None) -> list[str]:
    probs: list[str] = []
    if not ws:
        probs.append("write_set 为空（没有产出物，无法验证）")
    for raw in ws:
        try:
            rel = WP.normalize_write_path(raw)
        except ValueError:
            normalized_raw = str(raw).strip().replace("\\", "/")
            if normalized_raw.startswith("/") or re.match(
                    r"^[A-Za-z]:", normalized_raw):
                probs.append(f"绝对路径：{raw}")
            elif not normalized_raw:
                probs.append(f"路径为空：{raw!r}")
            else:
                probs.append(f"路径越界或不是安全相对路径：{raw}")
            continue
        if rel.startswith(".git/"):
            probs.append(f"目标是 .git 内部路径：{raw}")
    hits = frozen_match(ws, frozen or [])
    if hits:
        probs.append(f"目标是冻结区文件，不许自主改动：{'、'.join(hits[:3])}")
    return probs


def _plan_dep_problems(t: dict, ids: set[str]) -> list[str]:
    probs: list[str] = []
    for dep in (t.get("depends_on") or []):
        if str(dep) not in ids:
            probs.append(f"依赖的任务不存在：{dep}")
    return probs


def _verify_command_quality(given: list[str]) -> list[str]:
    """恒真/占位/状态词类低质量验证命令提示。"""
    probs: list[str] = []
    if given and all(toothless_verify(c) for c in given):
        probs.append("验证命令全部恒真（失败也返回 0）")
    ph = [f"{c[:60]}（{placeholder_verify(c)}）" for c in given
          if placeholder_verify(c)]
    if ph:
        probs.append("验收命令含占位/示例地址：" + "；".join(ph[:2]))
    junk = [c for c in given if _JUNK_VERIFY_RX.match(str(c).strip())]
    if junk:
        probs.append("验收命令不是可执行命令（像状态词）："
                     + "；".join(c[:40] for c in junk[:2]))
    return probs


def _cross_slice_verify_problems(t: dict, own: set[str], read: set[str],
                                deps: set[str], owners: dict[str, str]
                                ) -> list[str]:
    """引用了其它分片产物却没依赖/没读集声明的验收命令。"""
    probs: list[str] = []
    for pth, owner in _cross_slice_refs(t, owners):
        if pth not in own and pth not in read and owner not in deps:
            probs.append(f"验收命令引用 {owner} 的产物 {pth} 却没有依赖它"
                         "（跑到的时机它可能还不存在）：加 depends_on，"
                         "或把它写进本任务 write_set")
    return probs


def _malformed_verify_problems(given: list[str]) -> list[str]:
    """第一条语法坏掉的验收命令（命中即止，避免刷屏）。"""
    for c in given:
        why = _malformed_verify(c)
        if why:
            return [f"验收命令本身是坏的（{c[:60]}）：{why}——"
                    "换一条语法完整、能失败、验得到产物的命令"]
    return []


def _plan_verify_problems(t: dict, ws: list[str],
                          owners: dict[str, str]) -> list[str]:
    given = [str(c) for c in (t.get("verify_commands") or []) if str(c).strip()]
    probs = _verify_command_quality(given)
    own = {norm_rel(x) for x in ws}
    read = {norm_rel(x) for x in (t.get("read_set") or [])}
    deps = {str(d) for d in (t.get("depends_on") or [])}
    probs.extend(_cross_slice_verify_problems(t, own, read, deps, owners))
    probs.extend(_malformed_verify_problems(given))
    return probs


def _plan_outreach_problems(t: dict, ws: list[str]) -> list[str]:
    probs: list[str] = []
    approval = str(t.get("approval") or "").strip().lower()
    if approval and approval != "external_contact":
        probs.append(f"未知审批类型：{approval}")
    if (not approval and _OUTREACH_HINT.search(
            f"{t.get('part') or ''} {t.get('goal') or ''}")):
        probs.append("疑似对外发送动作，必须标 approval=external_contact "
                     "并给出收件人/正文/证据路径；不得自行联系")
    if approval == "external_contact":
        outreach = t.get("outreach") if isinstance(t.get("outreach"), dict) else {}
        for key, kind, _label in OUTREACH_REQUIRED_FIELDS:
            value = outreach.get(key)
            if kind == "int":
                try:
                    parsed = int(value or 0)
                except (TypeError, ValueError):
                    parsed = 0
                missing = parsed < 1
            else:
                missing = not value if kind == "list" else not str(value or "").strip()
            if missing:
                probs.append(f"external_contact 缺 {key}（{_label}）")
        evidence_rel = norm_rel(OUTREACH_EVIDENCE_REL)
        if evidence_rel not in [norm_rel(x) for x in ws]:
            probs.append(
                f"external_contact 的 write_set 必须包含 {OUTREACH_EVIDENCE_REL}")
    return probs


def check_plan(tasks: list[dict], *, require_part: bool = False,
               frozen: list[str] | None = None,
               runnable: list[str] | tuple[str, ...] | None = None,
               stack: list[dict] | None = None,
               stack_note: str = ""
               ) -> dict[str, list[str]]:
    """**规划检查者**：在派活之前判计划本身合不合规。纯确定性，零 token。

    判六件事（v3 比 v2 多两条）：
      1. `write_set` 非空（没有产出物的任务无法验证）
      2. 路径合法：相对路径、无 `..`、不指向仓库外
      3. 依赖指向本批里存在的任务（写错 id 会让任务永远等不到）
      4. 验证命令至少有一条**能失败**
      5. **角色在注册表里、且流程真的跑得起来**，且（可选）`part` 非空——
         "按部分分解"是 v3 的核心要求，`part` 为空的计划无法判断"这几个任务
         是不是在做同一件事"。
      6. `write_set` 不碰冻结区（`frozen` 传清单）。规划者把
         `config/frozen.json` 写进某个任务的写集是完全合法的相对路径，
         第 2 条拦不住它；不拦就要等到落地前才被拦，白烧一轮实现 + 一轮盲审。

    `frozen` **默认 None 表示这道闸没接**。这不是可选装饰：调用方漏传，
    闸门就静默消失，而测试依然全绿。`tests/unit/test_frozen_gate.py` 会
    扫 `src/` 里每一个 `check_plan(` 调用点，钉住它们都传了清单。

    `runnable` 同理，而且它有前科：`contracts.AgentRole` 是**语言里的角色名**，
    `flow.workstream._RUNNABLE` 是**能实例化出来干活的类**，两者会分道扬镳
    （scribe 在枚举、提示词表、并发表、可派清单里都有，只在映射表里没有），
    只查枚举的那道闸就等价于没有闸。传 `runnable_roles()`，别传枚举。

    返回 {task_id: [问题…]}，空字典表示全部合格。
    """
    ids = {str(t.get("id") or "") for t in tasks}
    roles = {x.value for x in AgentRole}
    can = {str(r).strip().lower() for r in runnable} if runnable is not None else None
    bad: dict[str, list[str]] = {}
    # 跨切片验收引用闸的数据：谁写哪个文件。setdefault = 同路径多任务声明
    # 时归第一个（写集相交另有闸管）。
    owners: dict[str, str] = {}
    for t in tasks:
        _tid = str(t.get("id") or "")
        for x in (t.get("write_set") or []):
            _rel = norm_rel(str(x))
            if _rel:
                owners.setdefault(_rel, _tid)
    for t in tasks:
        tid = str(t.get("id") or "")
        ws = [str(x).strip() for x in (t.get("write_set") or []) if str(x).strip()]
        probs = (
            _plan_role_problems(t, roles, can)
            + _plan_shape_problems(t, require_part)
            + _plan_write_problems(ws, frozen)
            + _plan_dep_problems(t, ids)
            + _plan_verify_problems(t, ws, owners)
            + _plan_outreach_problems(t, ws)
        )
        if probs:
            bad[tid] = probs
    for tid, why in _chain_depth_problems(tasks):
        bad.setdefault(tid, []).append(why)
    for tid, probs in _missing_impl_deps(tasks).items():
        bad.setdefault(tid, []).extend(probs)
    # 选型闸是**计划级**的：不能靠"剔掉某个任务"绕过许可证问题。
    # `stack=None` = 调用方没接这道闸（与 frozen 的契约一致，接线条目
    # 由 test-frozen-gate 的 AST 扫描钉住 planning.py 的真实调用点）。
    if stack is not None:
        sp = stack_problems(stack, stack_note, tasks)
        if sp:
            bad.setdefault("__stack__", []).extend(sp)
    return bad


#: build 类 purpose：必须有可失败 verify_commands，rubric 只补充。
_BUILD_PURPOSES = frozenset({"environment", "build", "verify", "integrate"})


def _det_write_problems(t: dict, owners: dict[str, str],
                        frozen: list[str]) -> list[str]:
    ws = [str(x).strip() for x in (t.get("write_set") or [])
          if str(x).strip()]
    hits = frozen_match(ws, frozen)
    problems: list[str] = []
    if hits:
        problems.append(
            f"目标是冻结区文件，不许自主改动：{'、'.join(hits[:3])}")
    own = {norm_rel(x) for x in ws}
    read = {norm_rel(x) for x in (t.get("read_set") or [])}
    deps = {str(d) for d in (t.get("depends_on") or [])}
    for pth, owner in _cross_slice_refs(t, owners):
        if pth not in own and pth not in read and owner not in deps:
            problems.append(f"验收命令引用 {owner} 的产物 {pth} 却没有依赖它"
                            "（跑到的时机它可能还不存在）：加 depends_on，"
                            "或把它写进 read_set/write_set")
    return problems


def _det_build_problems(t: dict) -> list[str]:
    purpose = str(t.get("purpose") or "").strip().lower()
    kind = str(t.get("kind") or t.get("agent") or "executor").lower()
    given = [str(c) for c in (t.get("verify_commands") or [])
             if str(c).strip()]
    if kind == "executor" and purpose in _BUILD_PURPOSES and not given:
        return [f"purpose={purpose} 是工程类任务，必须给可失败的 "
                "verify_commands；rubric 只能补充核验，不能替代客观验证"
                "（调研/设计/文档类 purpose 才走 rubric 轨道）"]
    return []


def _det_task_problems(t: dict, owners: dict[str, str],
                       frozen: list[str]) -> list[str]:
    ws = [str(x).strip() for x in (t.get("write_set") or [])
          if str(x).strip()]
    return [*_det_write_problems(t, owners, frozen),
            *_det_build_problems(t),
            *_plan_outreach_problems(t, ws)]


def deterministic_plan_problems(
        tasks: list[dict], *, frozen: list[str] | None = None,
        stack: list[dict] | None = None, stack_note: str = ""
        ) -> dict[str, list[str]]:
    """Quad C1 确定性子集闸：零 token、程序落权，不等模型 checker。

    只判四类硬事实（其余语义覆盖交 C1 checker）：
      1. write_set 碰冻结区（frozen 清单，调用方必须传）；
      2. 跨切片验收引用未声明 depends_on/read_set；
      3. stack 选型/许可证（stack_problems，含依赖清单触发）；
      4. approval：未知类型、疑似对外发送未标 external_contact、
         external_contact 缺收件人/渠道/正文/证据；
      5. build 类 executor 无 verify_commands（rubric 不能逃逸
         客观验证；调研/设计/文档类 purpose 走 rubric 合法）。
    返回 {task_id: [问题]}，计划级问题挂 ``__stack__``。
    """
    bad: dict[str, list[str]] = {}
    owners: dict[str, str] = {}
    for t in tasks:
        tid = str(t.get("id") or "")
        for x in (t.get("write_set") or []):
            rel = norm_rel(str(x))
            if rel:
                owners.setdefault(rel, tid)
    for t in tasks:
        probs = _det_task_problems(t, owners, frozen or [])
        if probs:
            bad[str(t.get("id") or "?")] = probs
    if stack is not None:
        sp = stack_problems(stack, stack_note, tasks)
        if sp:
            bad.setdefault("__stack__", []).extend(sp)
    return bad

def _outreach_hit(bound: list[dict], original_cmd: str, need: int) -> bool:
    """绑定审批工作流是否原样纳入验收命令且 min_records 达标。"""
    if not (original_cmd and need >= 1):
        return False
    for t in bound:
        outreach = t.get("outreach") if isinstance(t.get("outreach"), dict) else {}
        try:
            count = int(outreach.get("min_records") or 0)
        except (TypeError, ValueError, OverflowError):
            count = 0
        if count >= need and original_cmd in [
                str(c).strip() for c in (t.get("verify_commands") or [])]:
            return True
    return False


def _req_external_contact_missing(rid: str, r: dict, tasks: list[dict],
                                  cmd: str) -> list[str]:
    missing: list[str] = []
    bound = [t for t in tasks
             if str(t.get("approval") or "") == "external_contact"
             and rid in [str(x) for x in (t.get("requirement_ids") or [])]]
    if not bound:
        missing.append(f"{rid}: external_contact 没有对应的审批工作流")
    original_cmd = str(r.get("cmd") or "").strip()
    if not original_cmd:
        missing.append(f"{rid}: external_contact 需求缺原始验收命令")
    try:
        need = int(r.get("min_evidence") or 0)
    except (TypeError, ValueError, OverflowError):
        need = 0
    if need < 1:
        missing.append(f"{rid}: external_contact 需求缺有效 min_evidence")
    if bound and original_cmd and need >= 1 \
            and not _outreach_hit(bound, original_cmd, need):
        missing.append(f"{rid}: 绑定的审批工作流必须原样纳入验收命令 "
                       f"`{original_cmd[:80]}` 且 min_records >= min_evidence ({need})")
    return missing


def _req_cmd_missing(rid: str, cls: str, cmd: str,
                     cmds: list[str]) -> list[str]:
    if cmd:
        if cmd in cmds:
            return []
        return [f"{rid}: 计划没有原样纳入验收命令 `{cmd[:80]}`"]
    if cls == "machine":
        return [f"{rid}: machine 需求缺验收命令"]
    return []

def requirement_uncovered(requirements: list[dict] | None,
                          tasks: list[dict]) -> list[str]:
    """Epic 的每条需求是否被计划真的覆盖。

    这是把「Epic 的验收命令」和「计划」接上的唯一确定性闸门。没有它，
    规划者可以把一条 `[p0/machine] GitHub Release 必须…` 改写成
    `jq -e '.checksums'`，而系统仍然认为目标被覆盖了。
    """
    missing: list[str] = []
    cmds = [str(c).strip() for t in tasks
            for c in (t.get("verify_commands") or []) if str(c).strip()]
    for r in (requirements or []):
        rid = str(r.get("id") or "").strip() or "?"
        cls = str(r.get("req_class") or "").strip()
        cmd = str(r.get("cmd") or "").strip()
        if cls == "external_contact":
            missing.extend(_req_external_contact_missing(rid, r, tasks, cmd))
        else:
            missing.extend(_req_cmd_missing(rid, cls, cmd, cmds))
    return missing


# ── 拓扑与波次 ──────────────────────────────────────────────
def _priority(t) -> int:
    """planner 给的执行优先级，收进 0..9。缺失/非法一律 5。

    bool 是 int 的子类，`True` 会被悄悄当成 1；`"8"` 该接受，`"high"`
    该回默认；`inf/nan` 会让排序变成不确定行为。
    """
    import math
    if t is None or isinstance(t, bool):
        return 5
    try:
        f = float(t)
    except (TypeError, ValueError):
        return 5
    if not math.isfinite(f):
        return 5
    return max(0, min(9, int(round(f))))


def topo_order(tasks: list[dict]) -> list[dict]:
    """按依赖做**稳定拓扑排序**；就绪任务按 planner 的 priority 降序。

    **为什么必须先排拓扑序**：`schedule()` 的依赖约束原来是
    `deps_in_batch = [d for d in deps if d in wave_of]` —— 只看"已经放置过"的
    依赖。于是只要规划者把依赖方写在被依赖方**前面**，前向引用就查不到，
    两个任务会被排进同一波。实测 6 种输入排列里 5 种违反依赖约束。

    有环时**不抛异常**：环上的任务按原序输出，交给 `wave_gate()` 判 blocked，
    这样"排不出来"是可见的，而不是崩掉。
    """
    ids = {str(t.get("id") or "") for t in tasks}
    pos = {id(t): i for i, t in enumerate(tasks)}
    indeg: dict[int, int] = {id(t): 0 for t in tasks}
    kids: dict[int, list[dict]] = {id(t): [] for t in tasks}
    by_id = {str(t.get("id") or ""): t for t in tasks}
    for t in tasks:
        for d in (t.get("depends_on") or []):
            d = str(d)
            if d in ids and d != str(t.get("id") or ""):
                indeg[id(t)] += 1
                kids[id(by_id[d])].append(t)

    ready = [t for t in tasks if indeg[id(t)] == 0]
    out: list[dict] = []
    while ready:
        ready.sort(key=lambda x: (-_priority(x.get("priority")), pos[id(x)]))
        t = ready.pop(0)
        out.append(t)
        for k in kids[id(t)]:
            indeg[id(k)] -= 1
            if indeg[id(k)] == 0:
                ready.append(k)
    if len(out) < len(tasks):
        out += [t for t in tasks if id(t) not in {id(x) for x in out}]
    return out


# 兼容 v2 的名字：`pipeline._topo_order` 有测试直接引用它。
_top_order = topo_order


def schedule(tasks: list[dict]) -> list[list[dict]]:
    """把任务排成若干"波次"。同波内的任务可以并行，跨波必须等。

    两条约束同时成立才允许进同一波：
      1. **write_set 两两不相交** —— 并行改同一个文件，合并必冲突。
      2. **依赖都在更早的波次里** —— 漏掉的后果不是"慢"，而是**静默丢任务**。

    依赖 id 不在本批任务里时**不阻塞**：那说明它属于上一批或账本里的历史
    任务，是否满足由执行前按账本判定，调度层不该猜。
    """
    waves: list[list[dict]] = []
    wave_of: dict[str, int] = {}
    for t in topo_order(tasks):
        tid = str(t.get("id") or "")
        deps = [str(d) for d in (t.get("depends_on") or [])]
        deps_in_batch = [d for d in deps if d in wave_of]
        placed = False
        for wi, w in enumerate(waves):
            if any(wave_of[d] >= wi for d in deps_in_batch):
                continue
            if all(not write_set_intersect(t.get("write_set") or [],
                                           o.get("write_set") or []) for o in w):
                w.append(t)
                if tid:
                    wave_of[tid] = wi
                placed = True
                break
        if not placed:
            waves.append([t])
            if tid:
                wave_of[tid] = len(waves) - 1
    return waves


# 波次闸门的三种结论。抽成常量是为了测试能按名字断言，不靠字符串比对。
GATE_RUN = "run"
GATE_SKIP_REG = "skip_reg"
GATE_SKIP_DEP = "skip_dep"


def wave_gate(task: dict, done: dict[str, bool],
              reg_failed: set[str] | frozenset[str] = frozenset(),
              satisfied: set[str] | None = None) -> tuple[str, str]:
    """这个任务现在能不能跑。返回 (结论, 说明)。纯函数，不碰账本。

    **为什么抽成函数**：原来这两段判断内联在 `run()` 的双层循环里，
    `skip_dep` 分支只 `continue` —— 不写 `results`、不写账本、不留痕迹，
    而收尾只看 `results`，于是"跳过了一个任务"和"全部成功"长得一模一样。
    """
    tid = str(task.get("id") or "")
    if tid in reg_failed:
        return GATE_SKIP_REG, "账本登记失败（不可信的账本不该推进）"
    ok_ids = set(done) if satisfied is None else set(satisfied)
    miss = [str(d) for d in (task.get("depends_on") or []) if d not in ok_ids]
    if miss:
        return GATE_SKIP_DEP, f"依赖未完成：{', '.join(miss[:3])}"
    return GATE_RUN, ""


def all_succeeded(results: dict[str, dict], tasks: list[dict]) -> bool:
    """本批**每个**任务都有成功记录才算全绿。

    不能用 `all(results.values())`：那个集合里根本没有"被跳过的任务"，
    空集合的 `all()` 还是 True。
    """
    for t in tasks:
        r = results.get(str(t.get("id") or ""))
        if not r or r.get("state") != TaskState.SUCCEEDED.value:
            return False
    return True


def refines_check(old_g, new_g, old_a, new_a) -> list[str]:
    """组合契约细化方向闸（规格 §5.10，参数序写死，B4-r3）。空 = 通过。

    提升叶子为子容器（或任何组合/细化改写）时，原对外契约必须被新组合
    诚实兑现——方向错了会把「收窄承诺」当成「细化」放行：

    - guarantee 强化 = compat(原g, 新g)：以**原保证**为消费者期望、新保证
      为 provider 承诺——旧消费者按旧契约发的每一笔，新组合都要接得住，
      且返回不宽于旧契约（新 g ⊇ 老 g 的语义）。
    - assume 弱化 = compat(新a, 原a)：新期望只能发旧期望发过的（新 a ⊆ 老 a）。

    某一侧为 None（该方向本无契约）→ 跳过该方向。违规串带方向前缀作
    reason code；纯函数零 IO；test_promotion 钉死参数序（反向构造必被抓）。
    """
    out: list[str] = []
    if old_g is not None and new_g is not None:
        out += ["refines.guarantee_strengthen." + x for x in compat(old_g, new_g)]
    if new_a is not None and old_a is not None:
        out += ["refines.assume_weaken." + x for x in compat(new_a, old_a)]
    return out
