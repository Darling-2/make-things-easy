"""plan_check 中验收命令质量检测的正则与 shell 片段解析 helper。"""

from __future__ import annotations

import re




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


def _echo_tail_reason(segs: list[tuple[str, str]], *,
                      wrapped: bool = False) -> str:
    """最后一段是"退出码恒为 0 的 echo/printf"时返回原因，否则空串。

    只有该段不受前面的 ``&&``/``||`` 条件保护（见
    ``_last_segment_toothless``）时才成立；``wrapped=True`` 表示它位于
    ``shell -c`` 包装体内，错误文案带包装体前缀。
    """
    if not (segs and _last_segment_toothless(segs)):
        return ""
    last = segs[-1][0]
    if not (last.startswith(("echo ", "printf "))
            or last in ("echo", "printf")):
        return ""
    if wrapped:
        return "shell -c 包装体是 echo/printf，永远返回 0"
    return "echo/printf 永远返回 0"


def _shell_body_toothless_reason(body: str) -> str:
    """``shell -c`` 包装体自身的恒真信号（唯一动作/echo 尾段/兜底正则）。"""
    if not body:
        return ""
    if _only_trivial(body):
        return "shell -c 包装体里唯一动作是 true/exit 0"
    echo_reason = _echo_tail_reason(_shell_segments(body), wrapped=True)
    if echo_reason:
        return echo_reason
    if _TOOTHLESS_TAIL.search(body) or _TRIVIAL_TAIL.search(body):
        return "shell -c 包装体用 true 兜住了退出码"
    return ""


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
    echo_reason = _echo_tail_reason(_shell_segments(s))
    if echo_reason:
        return echo_reason
    if _TOOTHLESS_TAIL.search(s):
        return "末尾用 || 兜住了退出码（失败也返回 0）"
    if _TRIVIAL_TAIL.search(s):
        return "末尾用 &&/; + true 兜住了退出码（前面失败也返回 0）"
    body_reason = _shell_body_toothless_reason(_shell_body(s))
    if body_reason:
        return body_reason
    if _PY_INLINE.search(s) and not _PY_CAN_FAIL.search(s):
        return "python -c 片段里没有 sys.exit/raise/assert，print 永远返回 0"
    return ""
