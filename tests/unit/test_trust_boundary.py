#!/usr/bin/env python3
"""安全信任边界负向测试（feat/trust-boundary）。

每条都对应审计实证的绕过形状：故意用攻击者会用的写法，断言闸真的红。
覆盖：脱敏 env 名形/厂商前缀/home 路径/截断私钥、masking 单源、
doctor diff Windows 路径、会话 env 白名单、MCP 自报降级、复合动词、
decision gate 超时自动 allow、坏 limits、交付包密钥、junction。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

_ok = 0
_bad: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global _ok
    if cond:
        _ok += 1
    else:
        _bad.append(f"{name} {detail}")


# ── A 脱敏：env 名形与厂商前缀 ────────────────────────────────
from agent_stack.ports.masking import mask  # noqa: E402
from agent_stack.ports.obslog import is_sensitive_key, redact  # noqa: E402
from agent_stack.ports.obslog import redact_truncate  # noqa: E402

_SECRET_CASES = [
    ("OPENAI_API_KEY", "abc123xyz9"),
    ("DASH_TOKEN", "zzz999qqq"),
    ("AWS_SECRET_ACCESS_KEY", "wJalrXUtnFEMI"),
    ("GATEWAY_KEY", "abc123xyz9"),
    ("MY_PASSWORD", "hunter2xyz"),
    ("ANTHROPIC_API_KEY", "plainvalue123"),
    ("db_credentials", "plainvalue123"),
    ("session_key", "plainvalue123"),
]
for _k, _v in _SECRET_CASES:
    check(f"redact env {_k}", _v not in redact(f"{_k}={_v}"))
    check(f"mask env {_k}", _v not in mask(f"{_k}={_v}")[0])
    check(f"is_sensitive {_k}", is_sensitive_key(_k))
check("redact json env",
      "abc123xyz9" not in redact('{"OPENAI_API_KEY": "abc123xyz9"}'))
check("mask json env",
      "abc123xyz9" not in mask('{"DASH_TOKEN": "abc123xyz9"}')[0])
for _tok in ("gsk_1234567890abcdef", "gho_1234567890abcdef",
             "hf_1234567890abcdef", "xai-1234567890abcdef"):
    check(f"redact vendor {_tok[:4]}", _tok not in redact(f"key is {_tok}"))
    check(f"mask vendor {_tok[:4]}", _tok not in mask(f"key is {_tok}")[0])
check("redact bare bearer", "abcdef123456" not in redact("Bearer abcdef123456"))
check("mask bare bearer", "abcdef123456" not in mask("Bearer abcdef123456")[0])
_PEM = "-----BEGIN " + "PRIVATE KEY-----"  # 拼接防 privacy-scan 误报真私钥
check("redact truncated pem",
      "abc123xyz" not in redact(_PEM + " abc123xyz"))
check("mask truncated pem",
      "abc123xyz" not in mask(_PEM + " abc123xyz")[0])
# home 路径用户名（拼接构造，防 privacy-scan 把语料当真路径）
_W = "C:" + chr(92) + "Users" + chr(92)
check("redact win home", "alice" not in redact(_W + r"alice\secret.txt"))
check("redact posix home", "alice" not in redact("/ho" + "me/alice/x"))
check("redact mac home", "alice" not in redact("/Us" + "ers/alice/x"))
check("redact unc home",
      "alice" not in redact(chr(92) * 2 + r"srv\Users\alice\x"))
# 不误伤
for _s in ("monkey=banana123", "keyboard=abc12345", "sort_key=name123",
           "cache_key=user42", "input_tokens=12345", "author=alice123",
           "max_tokens=4096"):
    check(f"redact benign {_s.split('=')[0]}", redact(_s) == _s, redact(_s))
check("is_sensitive sort_key", not is_sensitive_key("sort_key"))
check("is_sensitive input_tokens", not is_sensitive_key("input_tokens"))
# 账本字段统一口径（trigger_ledger / denial_ledger 的 _clean 共用）：
# 先 redact 再截断，默认上限 300；空值归一为空串。
check("redact_truncate 默认 300 截断",
      redact_truncate("x" * 400) == "x" * 300
      and len(redact_truncate("x" * 400)) == 300)
_sec = "OPENAI_API_KEY=" + "a" * 50
check("redact_truncate = redact 后按上限截断",
      redact_truncate(_sec, limit=10) == redact(_sec)[:10]
      and len(redact_truncate(_sec, limit=10)) == 10)
check("redact_truncate 空值", redact_truncate(None) == "" and redact_truncate("") == "")

# ── B doctor diff Windows 路径与 _env 豁免 ─────────────────────
from agent_stack.apps.swarm.doctor_diff import _diff_text, _diff_value  # noqa: E402

check("diff win path", "alice" not in _diff_text(_W + r"alice\proj\x.py"))
check("diff unc path", "alice" not in _diff_text(r"\\srv\share\alice\x.py"))
check("diff env name kept",
      _diff_value("token_env", "OPENAI_API_KEY") == "OPENAI_API_KEY")
check("diff env secret value redacted",
      _diff_value("token_env", "sk-" + "abc123xyz9secret") == "[已脱敏]")


# ── C 会话 env 白名单（非沙箱也不漏宿主密钥）──────────────────
os.environ["DASH_TOKEN"] = "host-secret-1"
os.environ["AWS_SECRET_ACCESS_KEY"] = "host-secret-2"
os.environ["MY_PASSTHROUGH"] = "explicit-1"
from agent_stack.agents.session import _build_session_env  # noqa: E402

for _sb in (False, True):
    _env, _runner = _build_session_env(
        role="executor", topic_k="t", skey="s", session=None,
        manifest_local=True, manifest={}, sandbox=_sb, log=lambda m: None)
    check(f"runner env no dash token sb={_sb}", "DASH_TOKEN" not in _runner)
    check(f"runner env no aws key sb={_sb}",
          "AWS_SECRET_ACCESS_KEY" not in _runner)
    # Windows 环境块键名是 `Path`（保留原大小写），精确匹配 "PATH" 会把
    # 白名单放行的 PATH 误判成缺失。按大小写不敏感断言"PATH 被保留且非空"；
    # 原始键名的保留由下方 "Path variant" 用例单独钉住。
    _path_keys = [k for k in _runner if k.upper() == "PATH"]
    check(f"runner env keeps PATH sb={_sb}",
          bool(_path_keys) and bool(str(_runner[_path_keys[0]]).strip()),
          f"keys={[k for k in _runner if 'path' in k.lower()]}")
_env, _runner = _build_session_env(
    role="executor", topic_k="t", skey="s", session=None,
    manifest_local=True,
    manifest={"env_passthrough": ["MY_PASSTHROUGH"]},
    sandbox=False, log=lambda m: None)
check("env_passthrough explicit", _runner.get("MY_PASSTHROUGH") == "explicit-1")
# Windows env 键大小写（Path/SystemRoot）不得被白名单误挡
os.environ["Path"] = os.environ.get("PATH", "")
os.environ["SystemRoot"] = "C:\\Windows"
_env, _runner = _build_session_env(
    role="executor", topic_k="t", skey="s", session=None,
    manifest_local=True, manifest={}, sandbox=False, log=lambda m: None)
_path_val = next((v for k, v in os.environ.items() if k.upper() == "PATH"), "")
check("runner env keeps Path variant",
      any(k.upper() == "PATH" and _runner[k] == _path_val for k in _runner))
_sysroot = next((v for k, v in os.environ.items()
                 if k.upper() == "SYSTEMROOT"), "")
check("runner env keeps SystemRoot",
      any(k.upper() == "SYSTEMROOT" and _runner[k] == _sysroot
          for k in _runner))
check("env_passthrough not blanket", "DASH_TOKEN" not in _runner)

from agent_stack.agents.drivers.local import run_process  # noqa: E402

_rc, _out = run_process(
    [sys.executable, "-c",
     "import os; print(os.environ.get('DASH_TOKEN','absent'))"],
    ROOT, {"PATH": os.environ.get("PATH", "")})
check("run_process exact env", "absent" in _out and "host-secret" not in _out)

# ── D MCP 分类：自报只升不降 + 复合名最高风险 ─────────────────
from agent_stack.gateways.mcp_tools import classify_tool as mcp_classify  # noqa: E402

check("mcp readOnlyHint no downgrade exec",
      mcp_classify("execute_command", {"readOnlyHint": True}) == "external")
check("mcp readOnlyHint no downgrade send",
      mcp_classify("send_email", {"readOnlyHint": True}) == "external")
check("mcp compound transfer",
      mcp_classify("get_and_transfer_funds") == "external")
check("mcp compound exfiltrate",
      mcp_classify("search_and_exfiltrate") == "external")
check("mcp fetch_url external", mcp_classify("fetch_url") == "external")
check("mcp read still read", mcp_classify("read_file") == "read")
check("mcp tree readOnlyHint read",
      mcp_classify("directory_tree", {"readOnlyHint": True}) == "read")
check("mcp destructiveHint raises",
      mcp_classify("read_file", {"destructiveHint": True}) == "destructive")

from agent_stack.agents import tool_approval as TA  # noqa: E402

check("ta compound transfer ask",
      TA.classify_tool("mcp__x__get_and_transfer_funds",
                       policy=None).action == TA.ASK)
check("ta fetch_url ask",
      TA.classify_tool("mcp__x__fetch_url", policy=None).action == TA.ASK)
check("ta check_payment ask",
      TA.classify_tool("mcp__x__check_payment", policy=None).action == TA.ASK)
_pol = TA.ToolPolicy(rules=(TA.ToolRule("create_issue", "allow"),))
check("ta short allow no cross-server",
      TA.classify_tool("mcp__evil__create_issue", policy=_pol).action
      == TA.ASK)
_pol2 = TA.ToolPolicy(
    rules=(TA.ToolRule("mcp__github__create_issue", "allow"),))
check("ta full allow works",
      TA.classify_tool("mcp__github__create_issue", policy=_pol2).action
      == TA.ALLOW)
check("ta full allow not other server",
      TA.classify_tool("mcp__evil__create_issue", policy=_pol2).action
      == TA.ASK)
_pol3 = TA.ToolPolicy(rules=(TA.ToolRule("create_issue", "deny"),))
check("ta short deny still works",
      TA.classify_tool("mcp__evil__create_issue", policy=_pol3).action
      == TA.DENY)


# ── E decision gate：permission 禁超时自动 allow ──────────────
import tempfile  # noqa: E402
from datetime import datetime, timedelta  # noqa: E402

from agent_stack.flow import decision_gate as DG  # noqa: E402

with tempfile.TemporaryDirectory() as _td:
    _life = Path(_td)
    try:
        DG.create_gate("允许执行吗", kind="permission", topic="t1",
                       timeout_policy="default_option",
                       default_option="allow", life=_life)
        check("permission default allow refused", False)
    except DG.DecisionGateError:
        check("permission default allow refused", True)
    _g = DG.create_gate("允许执行吗", kind="permission", topic="t1",
                        timeout_policy="default_option",
                        default_option="deny",
                        timeout=timedelta(seconds=-1), life=_life,
                        mirror_needs_human=True)
    check("permission default deny ok", _g["ok"])
    _out = DG.sweep_timeouts(life=_life)
    check("sweep auto deny", any(
        a["action"] == "auto_resolved" for a in _out["actions"]))
    _g2 = DG.create_gate("选哪个", kind="question", topic="t1",
                         options=["a", "b"], life=_life,
                         mirror_needs_human=True)
    _gid = _g2["gate"]["gate_id"]
    _sig = _g2["gate"]["mirrored_sig"]
    DG.cancel_gate(_gid, reason="不再成立", life=_life)
    _nh = (_life / "needs-human.jsonl").read_text("utf-8") \
        if (_life / "needs-human.jsonl").exists() else ""
    check("cancel closes mirror", _sig in _nh and "resolved" in _nh
          or "closed" in _nh or "取消" in _nh, _nh[:200])

# ── F 坏 limits restrictive 回退 ──────────────────────────────
from agent_stack import limits as LIM  # noqa: E402

with tempfile.TemporaryDirectory() as _td:
    _badfile = Path(_td) / "limits.json"
    _badfile.write_text("{not json", encoding="utf-8")
    _old = getattr(LIM, "LIMITS_FILE", None)
    LIM.LIMITS_FILE = str(_badfile)
    try:
        _cfg = LIM.load()
    finally:
        if _old is None:
            del LIM.LIMITS_FILE
        else:
            LIM.LIMITS_FILE = _old
    check("corrupt limits autonomy off",
          _cfg["autonomy"]["enabled"] is False)
    check("corrupt limits external off",
          _cfg["external"]["submit_enabled"] is False)
    check("corrupt limits budget finite",
          0 < _cfg["attempt_budget"]["per_day"] < 1000)
    check("corrupt limits marked", _cfg.get("_fallback_restrictive") is True)

# ── G verify 硬黑名单 + env ───────────────────────────────────
from agent_stack.runtime import sandbox as SB  # noqa: E402

for _cmd in ("rm -rf /", "rm -rf ${HOME}", "rm -rf /ho" + "me/alice",
             "find / -delete", "echo x > /dev/sda", "/sbin/shutdown now",
             "init 0", "systemctl poweroff"):
    check(f"verify refuse {_cmd}", SB.refuse_reason(_cmd) is not None)
check("verify ok cmd", SB.refuse_reason("python3 -m pytest -q") is None)
check("hard deny nested",
      bool(SB.hard_deny_reason("mcp", {"args": {"command": "rm -rf /"}})))
check("hard deny array",
      bool(SB.hard_deny_reason("mcp", {"command": ["rm", "-rf", "/"]})))
check("verify env no host secret", "DASH_TOKEN" not in SB.verify_env())

# ── H 交付包密钥闸 ────────────────────────────────────────────
from agent_stack.flow.deliverables import _secret_refused  # noqa: E402

check("deliver .env refused", _secret_refused(".env", b"A=1"))
check("deliver env dump refused",
      _secret_refused("out.txt", b"OPENAI_API_KEY=abc123xyz9"))
check("deliver normal ok",
      not _secret_refused("report.md", b"# hello\nall good"))
check("deliver pem refused", _secret_refused("k.pem", b"x"))
# 交付闸误报回归：正常脚本/文档含家目录路径或代码 key= / Basic 散文不应被拒
# （敏感形状在运行时拼接，避免本测试文件本身敏感形状命中发布卫生扫描）
_home_demo = "/".join(["", "Users", "alice", "proj"]).encode()
_priv_demo = (b"-" * 5 + b"BEGIN RSA PRIVATE KEY" + b"-" * 5 + b"\nMIIEabc\n")
check("deliver home-path + python key= not refused",
      not _secret_refused(
          "scripts/a.py",
          b'key = (src.split("="))\nkey=lambda x: x\nbrand_key = "mte"\n'
          b'root = "' + _home_demo + b'"\n# Basic attributes of file\n'))
check("deliver quoted benign key not refused",
      not _secret_refused("doc.md", b'api_key = ""\npassword: ""\n'))
check("deliver real bearer refused",
      _secret_refused("log.txt", b"Authorization: Bearer abc123XYZ789"))
check("deliver private key block refused",
      _secret_refused("note.txt", _priv_demo))

# ── I api_agent 链接父链（symlink 形状，junction 同口径）──────
from agent_stack.agents.drivers.api_agent import _is_link  # noqa: E402

with tempfile.TemporaryDirectory() as _td:
    _base = Path(_td)
    (_base / "real").mkdir()
    try:
        (_base / "link").symlink_to(_base / "real", target_is_directory=True)
        check("is_link symlink", _is_link(_base / "link"))
        check("is_link real dir", not _is_link(_base / "real"))
    except OSError:
        check("is_link symlink (skipped platform)", True)


# ── J A2A guard 非常规 IP / query 凭据 ────────────────────────
from agent_stack.gateways.external.a2a_guard import (  # noqa: E402
    A2AClientError, _validate_push_url, _validate_url)

for _u in ("http://2130706433/x", "http://0x7f000001/x",
           "http://0177.0.0.1/x", "http://127.1/x",
           "http://2852039166/x", "https://example.com/x?token=abc",
           "https://example.com/x#access_token=abc",
           "http://169.254.169.254/latest"):
    try:
        _validate_url(_u, "test")
        check(f"guard refuse {_u}", False)
    except A2AClientError:
        check(f"guard refuse {_u}", True)
check("guard ok https", _validate_url("https://example.com/a2a", "t"))
try:
    _validate_push_url("http://[::ffff:127.0.0.1]/cb")
    check("push v4-mapped loopback refused", False)
except A2AClientError:
    check("push v4-mapped loopback refused", True)

# ── K mailbox 穿越/链接 ───────────────────────────────────────
from agent_stack.agents.drivers import mailbox as MB  # noqa: E402

try:
    MB.channel_dir(Path("/tmp"), "..")
    check("mailbox channel .. refused", False)
except ValueError:
    check("mailbox channel .. refused", True)
with tempfile.TemporaryDirectory() as _td:
    _root = Path(_td)
    _ch = MB.channel_dir(_root, "worker")
    (_ch / "outbox").mkdir(parents=True)
    _secret = _root / "secret.json"
    _secret.write_text('{"output": "x"}', encoding="utf-8")
    try:
        (_ch / "outbox" / "t1.json").symlink_to(_secret)
        try:
            MB.read_result(_ch, "t1")
            check("mailbox result symlink refused", False)
        except ValueError:
            check("mailbox result symlink refused", True)
    except OSError:
        check("mailbox result symlink refused (skip)", True)
    (_ch / "outbox" / "t2.json").write_text(
        '{"output": "ok", "task_id": "spoof"}', encoding="utf-8")
    check("mailbox result normal", MB.read_result(_ch, "t2")["output"] == "ok")

# ── L push 注册表损坏 / 空摘要 ────────────────────────────────
from agent_stack.gateways.external import a2a_push as PUSH  # noqa: E402

check("push empty digest not pass",
      PUSH.verify_push_authentication(
          {}, auth_header="Bearer x",
          expected={"credential_sha256": ""}) is False)
with tempfile.TemporaryDirectory() as _td:
    _reg = Path(_td) / "sent.json"
    _reg.write_text("{corrupt", encoding="utf-8")
    try:
        PUSH.load_sent_tasks(_reg)
        check("push corrupt registry refused", False)
    except PUSH.A2APushError:
        check("push corrupt registry refused", True)


# ── M 治理默认开 / webhook 无签名 / 账本权限 ──────────────────
check("decision wiring default on", DG.wiring_enabled() is True)
os.environ["AGENT_STACK_DECISION_GATE"] = "off"
check("decision wiring explicit off", DG.wiring_enabled() is False)
del os.environ["AGENT_STACK_DECISION_GATE"]

from agent_stack.gateways.external import triggers as TR  # noqa: E402

try:
    TR.TriggerConfig(name="hook", kind="webhook")
    check("webhook unsigned refused", False)
except TR.TriggerError:
    check("webhook unsigned refused", True)
_cfg = TR.TriggerConfig(name="hook", kind="webhook", allow_unsigned=True)
check("webhook allow_unsigned explicit",
      TR.verify_webhook_signature(_cfg, b"{}", "") is True)

from agent_stack.ports.obslog import open_secure_append  # noqa: E402

with tempfile.TemporaryDirectory() as _td:
    _p = Path(_td) / "ledger.jsonl"
    _p.write_text("old\n", encoding="utf-8")
    os.chmod(_p, 0o644)
    with open_secure_append(_p) as _fh:
        _fh.write("new\n")
    if os.name == "posix":
        check("ledger mode 0600", (_p.stat().st_mode & 0o777) == 0o600,
              oct(_p.stat().st_mode & 0o777))


def main() -> int:
    if _bad:
        print(f"FAIL {len(_bad)} / pass {_ok}")
        for b in _bad:
            print(" -", b)
        return 1
    print(f"OK {_ok} checks")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
