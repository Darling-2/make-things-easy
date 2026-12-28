#!/usr/bin/env python3
"""系统自有转录账本：跨 agent 运行时的对话/产物留存。

钉住四件事：
  · 每轮一行、只追加，坏行只丢自己；
  · 文本超限截断但保留"发生过"（*_truncated 标记）；
  · 声明的产物复制进 topic 并带 sha256，不存在的如实记 skipped；
  · 会话槽名里的冒号/斜杠不会跑出 topic 目录。
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.store import transcripts as TR  # noqa: E402


def check(name: str, cond: bool, detail: str = "") -> None:
    if not cond:
        raise AssertionError(f"{name} {detail}".strip() or name)


def main() -> int:
    try:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw) / "topics"
            topic = "demo"
            key = "executor:p1"
            artifact = Path(raw) / "report.md"
            content = "交付报告\n"
            artifact.write_bytes(content.encode("utf-8"))

            first = TR.record(
                root, topic, key, role="executor", driver="mailbox",
                prompt="做报告", output="DONE", rc=0, model="m1",
                session_id="ext-1", input_tokens=10, output_tokens=20,
                elapsed=1.5, files=[str(artifact), str(Path(raw) / "missing.txt")],
                cwd=raw, meta={"channel": "worker"})
            check("产物被复制", len(first["files"]) == 1, str(first["files"]))
            copied = Path(first["files"][0]["path"])
            check("副本存在", copied.is_file(), str(copied))
            check("哈希正确",
                  first["files"][0]["sha256"]
                  == hashlib.sha256(artifact.read_bytes()).hexdigest())
            check("缺失文件如实记录", first["skipped_files"],
                  str(first.get("skipped_files")))

            big = "字" * (TR.MAX_TEXT + 10)
            TR.record(root, topic, key, role="executor", driver="http",
                      prompt=big, output="OK", rc=0)
            rows = TR.entries(root, topic, key)
            check("两轮都在", len(rows) == 2, str(len(rows)))
            check("超长截断", len(rows[-1]["prompt"]) == TR.MAX_TEXT)
            check("截断标记", rows[-1]["prompt_truncated"] is True)
            check("计数一致", TR.count(root, topic, key) == 2)
            check("offset 从末尾数", len(TR.entries(root, topic, key, offset=1)) == 1)

            TR.record(root, topic, key, role="executor", driver="http",
                      prompt="外部任务", output="DONE", rc=0,
                      conversation=[{"role": "system", "content": "你是执行者"},
                                    {"role": "assistant", "content": "ANSWER"}])
            messages = TR.messages(root, topic, key)
            check("展开成对话", len(messages) == 6, str(len(messages)))
            check("先提示词", messages[0]["role"] == "user")
            check("后输出", messages[1]["role"] == "assistant")
            check("外部对话优先", messages[4]["role"] == "system")
            check("外部对话内容", messages[5]["content"] == "ANSWER")
            only_first = TR.messages(root, topic, key, session_id="ext-1")
            check("按 session_id 过滤只返回该会话轮次（同槽换人不混在一起）",
                  len(only_first) == 2
                  and only_first[0]["content"].endswith("做报告")
                  and only_first[1]["content"] == "DONE",
                  str(only_first))

            path = TR.transcript_path(root, topic, key)
            with path.open("a", encoding="utf-8") as fh:
                fh.write("{oops\n")
            check("坏行不拖垮整份", TR.count(root, topic, key) == 3)

            bad_name = TR.transcript_path(root, topic, "a:b/c")
            check("槽位名不越界", bad_name.parent.name == "transcripts",
                  str(bad_name))
            check("路径安全", "a__b-c" in bad_name.name, bad_name.name)

            keys = TR.keys(root, topic)
            check("槽位清单", keys and keys[0]["entries"] == 3, str(keys))

            # ── 脱敏形状：JSON/header/URL/DSN/JWT ──
            jwt = ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0."
                   "signaturepart123")
            dirty = (
                '{"api_key": "jsonsecret1", "ok": 1}\n'
                "Authorization: Basic dXNlcjpwYXNz\n"
                "Cookie: session=cookiesecret; theme=dark\n"
                "x-api-key: headersecret\n"
                "https://x.test/cb?key=urlsecret&ok=1\n"
                "postgres://user:dsnsecret@db:5432/app\n"
                f"jwt={jwt}")
            clean = TR.redact(dirty)
            for leaked in ("jsonsecret1", "dXNlcjpwYXNz", "cookiesecret",
                           "headersecret", "urlsecret", "dsnsecret", jwt):
                check(f"脱敏不漏 {leaked[:8]}", leaked not in clean, clean)
            check("脱敏保留结构", '"api_key"' in clean and "ok=1" in clean)

            # ── meta 递归脱敏 + 计数字段不误伤 ──
            entry = TR.record(
                root, topic, key, role="executor", driver="http",
                prompt="p", output="o",
                meta={"api_key": "metasecret",
                      "nested": {"password": "nestedsecret",
                                 "note": "token=innermeta"},
                      "input_tokens": 42, "channel": "worker"})
            meta = entry["meta"]
            check("meta 敏感键打码", meta["api_key"] == "[REDACTED]")
            check("meta 嵌套打码",
                  meta["nested"]["password"] == "[REDACTED]"
                  and "innermeta" not in meta["nested"]["note"])
            check("meta 计数保留", meta["input_tokens"] == 42)
            on_disk = TR.transcript_path(root, topic, key).read_text(
                encoding="utf-8")
            check("meta 密钥不落盘", "metasecret" not in on_disk
                  and "nestedsecret" not in on_disk)
            if os.name != "nt":
                mode = TR.transcript_path(root, topic, key).stat().st_mode
                check("转录文件 0600", mode & 0o777 == 0o600, oct(mode))

            # ── capture 包含性 + 内容扫描 ──
            ws = Path(raw) / "workspace"
            ws.mkdir()
            (ws / "good.txt").write_text("hello", encoding="utf-8")
            (ws / "leaky.txt").write_text(
                '{"api_key": "capturesecret"}', encoding="utf-8")
            outside = Path(raw) / "outside.txt"
            outside.write_text("hello", encoding="utf-8")
            captured, skipped = TR.capture_files(
                root, topic, key,
                [str(ws / "good.txt"), str(ws / "leaky.txt"),
                 str(outside)], cwd=ws)
            check("工作区内干净文件可捕获",
                  [c["name"] for c in captured] == ["good.txt"],
                  str(captured))
            whys = " ".join(x["why"] for x in skipped)
            check("含密钥内容拒绝", "密钥" in whys, whys)
            check("越界路径拒绝", "允许根" in whys, whys)
            if os.name != "nt":
                cmode = Path(captured[0]["path"]).stat().st_mode
                check("捕获副本 0600", cmode & 0o777 == 0o600, oct(cmode))
        print("全部通过")
        return 0
    except AssertionError as exc:
        print(f"✗ {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
