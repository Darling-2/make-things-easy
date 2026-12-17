#!/usr/bin/env python3
"""privacy 单元测试：发布卫生扫描（密钥 / 个人信息 / 敏感文件）。

正向：真实仓库当前是干净的（正控，仓库一旦被写进真密钥就变红）。
负向：每一类规则都必须能抓到植入的样本，且证据必须脱敏
（报告会进 CI 公开日志，不能把敏感值原样打印出来）。
刻意用字符串拼接构造样本，避免测试源码自己被扫描器命中。
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.ops import privacy as PRIV  # noqa: E402


def _kinds(findings: list[dict]) -> set[str]:
    return {f["kind"] for f in findings}


def test_clean_text() -> None:
    src = "def add(a, b):\n    return a + b  # 127.0.0.1 / /home/user/x 都是占位\n"
    assert PRIV.scan_text("src/a.py", src) == []


def test_real_repo_clean() -> None:
    rels = PRIV.tracked_files(ROOT)
    assert rels, "读不到 git 跟踪列表，正控失效"
    findings = PRIV.scan(ROOT, rels)
    assert findings == [], f"真实仓库存在发布卫生命中：{findings[:5]}"


def test_token_detected_and_masked() -> None:
    tok = "sk-" + "A" * 24
    out = PRIV.scan_text("a.py", f'KEY = "{tok}"\n')
    assert "token" in _kinds(out), out
    ev = out[0]["evidence"]
    assert tok not in ev and "…" in ev, f"证据未脱敏：{ev}"
    assert tok not in str(out), "命中对象里回显了完整 token"


def test_private_key_detected() -> None:
    block = "-----BEGIN" + " RSA PRIVATE KEY-----"
    assert "private-key" in _kinds(PRIV.scan_text("k.txt", block + "\nzzz\n"))


def test_bearer_detected() -> None:
    line = "Authorization: Bearer " + "x" * 30
    out = PRIV.scan_text("h.http", line)
    assert "bearer-token" in _kinds(out), out
    assert "x" * 30 not in out[0]["evidence"]


def test_home_path() -> None:
    posix = "/ho" + "me/alice/project"
    win = "C:" + chr(92) + "Users" + chr(92) + "bob" + chr(92) + "proj"
    for sample in (posix, win):
        out = PRIV.scan_text("a.txt", sample)
        assert "home-path" in _kinds(out), f"未抓到个人路径：{sample}"
        assert "alice" not in out[0]["evidence"] and "bob" not in out[0]["evidence"], \
            f"用户名未脱敏：{out[0]['evidence']}"
    assert PRIV.scan_text("a.txt", "/ho" + "me/user/project") == [], "占位用户名不应误报"


def test_private_ip() -> None:
    assert "private-ip" in _kinds(PRIV.scan_text("a.txt", "192.168." + "1.20"))
    assert "private-ip" in _kinds(PRIV.scan_text("a.txt", "10." + "0.0.5"))
    assert PRIV.scan_text("a.txt", "127.0.0.1:9200") == [], "回环地址不应误报"
    ev = PRIV.scan_text("a.txt", "192.168." + "1.20")[0]["evidence"]
    assert "1.20" not in ev, f"私网 IP 未脱敏：{ev}"


def test_email() -> None:
    real = "alice" + "@" + "corp.com"
    out = PRIV.scan_text("a.md", f"联系 {real}")
    assert "email" in _kinds(out), out
    ev = out[0]["evidence"]
    assert "alice@" not in ev and "***@corp.com" in ev, f"邮箱未脱敏：{ev}"
    assert PRIV.scan_text("a.md", "ci@example.invalid") == []
    assert PRIV.scan_text("a.md", "noreply" + "@" + "github.com") == []


def test_sensitive_paths() -> None:
    for rel in ("config/private/secrets.env", ".env", "config/stack.env",
                "topics/t1/meta.json", "life/autonomy.jsonl",
                "deliverables/x/a.md", "ops/id_rsa", "cert/server.pem",
                "ledger/state.db"):
        assert PRIV.sensitive_path(rel), f"敏感路径未命中：{rel}"
    for rel in (".env.example", "config/stack.env.example", "src/a.py",
                "docs/x.md"):
        assert PRIV.sensitive_path(rel) is None, f"占位/普通文件误报：{rel}"
    out = PRIV.scan_text("config/private/secrets.env", "hello")
    assert _kinds(out) == {"sensitive-file"}, out


def test_scan_tree_fallback() -> None:
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        (tmp / "clean.py").write_text("print(1)\n", encoding="utf-8")
        (tmp / "leak.txt").write_text("sk-" + "B" * 24 + "\n", encoding="utf-8")
        (tmp / "blob.png").write_text("sk-" + "C" * 24, encoding="utf-8")
        out = PRIV.scan(tmp)
        files = {f["file"] for f in out}
        assert files == {"leak.txt"}, f"应只命中文本文件 leak.txt：{files}"
        assert PRIV.scan(tmp, ["clean.py"]) == []


def main() -> int:
    try:
        test_clean_text()
        test_real_repo_clean()
        test_token_detected_and_masked()
        test_private_key_detected()
        test_bearer_detected()
        test_home_path()
        test_private_ip()
        test_email()
        test_sensitive_paths()
        test_scan_tree_fallback()
    except AssertionError as e:
        print(f"\n✗ 断言失败: {e}")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())