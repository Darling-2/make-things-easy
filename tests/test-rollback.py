#!/usr/bin/env python3
"""落地失败之后的三件事：回滚要干净、证据要留、退避要真的生效。

为什么单独一个文件：这三件事都属于"失败路径"，而失败路径最容易被漏测——
它平时不执行，只有真出事时才走。2026-10-31 01:56 那一轮把三个问题
一次性暴露出来：

  1. 回滚"成功"了，但新建的文件留在仓库里 → 下一次集成把它当"内容没变"，
     于是既不落地也不报错，**静默失败**；
  2. 验证失败只有一句"未通过"，没有哪条命令、报了什么错 → 只能翻提案倒推；
  3. `archive()` 不写 finding id → `finding_recently_tried()` 永远匹配不到，
     按 id 退避是一整段死代码。
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent  # 本测试所在的仓库根（worktree 也适用）
sys.path.insert(0, str(STACK / "scripts"))

import life as L  # noqa: E402

P = F = 0
FAILED: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global P, F
    if cond:
        P += 1
        print(f"  ✓ {name}")
    else:
        F += 1
        FAILED.append(name)
        print(f"  ✗ {name}" + (f"\n      {detail}" if detail else ""))


tmp = Path(tempfile.mkdtemp(prefix="rb-test-"))
real = (L.STACK, L.LIFE, L.ARCHIVE)


def git(*a: str) -> None:
    subprocess.run(["git", "-C", str(tmp), *a], capture_output=True,
                   env={"HOME": str(tmp), "GIT_AUTHOR_NAME": "t",
                        "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@t", "PATH": "/usr/bin:/bin"})


try:
    L.STACK, L.LIFE, L.ARCHIVE = tmp, tmp / "life", tmp / "archive"
    L.LIFE.mkdir(parents=True, exist_ok=True)

    print("\n[1] 回滚要删掉这次新建的文件")
    git("init", "-q")
    (tmp / "keep.txt").write_text("原样\n", encoding="utf-8")
    (tmp / "scripts").mkdir()
    git("add", "-A")
    git("commit", "-q", "-m", "base")

    (tmp / "scripts" / "new.py").write_text("新加的\n", encoding="utf-8")
    (tmp / "keep.txt").write_text("被改过\n", encoding="utf-8")
    gone = L._drop_new_files(["scripts/new.py", "keep.txt", "nope.py", "~/x.py"])
    check("新建的未跟踪文件被删掉", gone == ["scripts/new.py"], str(gone))
    check("文件确实不在了", not (tmp / "scripts" / "new.py").exists())
    check("已跟踪的文件绝不碰", (tmp / "keep.txt").exists()
          and (tmp / "keep.txt").read_text(encoding="utf-8") == "被改过\n")
    check("仓库外/不存在/绝对路径一律跳过", "nope.py" not in gone and "~/x.py" not in gone)

    print("\n[2] 失败证据要留，而且要能喂回提案")
    check("没有失败记录时返回空串", L.last_failure_note() == "")
    L._write_last_failure({"why": "验证命令未通过（已从检查点 X 回滚）",
                           "checks": ["✓ python3 -c ... → rc=0",
                                      "✗ --dry-run → rc=1 KeyError: slice(-20, None, None)"]})
    note = L.last_failure_note()
    check("有记录时给出段落", "上一轮落地失败的证据" in note, note[:80])
    check("带上真实 traceback（这是最值钱的部分）", "KeyError" in note, note[:200])
    check("带上失败原因", "验证命令未通过" in note, note[:200])
    check("明确说了可能无关、可忽略", "忽略" in note)

    print("\n[3] 陈旧证据不带（免得给提示词加噪音）")
    (L.LIFE / "last-failure.json").write_text(json.dumps({
        "at": (datetime.now() - timedelta(hours=7)).isoformat(timespec="seconds"),
        "why": "旧事", "checks": []}, ensure_ascii=False), encoding="utf-8")
    check("超过 6 小时就不再带", L.last_failure_note() == "")
    (L.LIFE / "last-failure.json").write_text("{不是 json", encoding="utf-8")
    check("坏 json 不炸，当没有", L.last_failure_note() == "")

    print("\n[4] archive 必须记 finding id")
    L.archive("a1", {"problem": "p", "kind": "capability"},
              {"verdict": "pass"}, {"applied": False, "why": "x"}, "cap-123")
    recs = []
    for f in L.ARCHIVE.glob("*.jsonl"):
        recs += [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines() if x.strip()]
    check("写入 1 条", len(recs) == 1, str(len(recs)))
    check("finding 字段 = 传入的 id", recs and recs[0].get("finding") == "cap-123",
          str(recs[0] if recs else {}))
    # 这条断言是重点：没有 finding 字段，按 id 退避永远返回 False
    check("按 id 退避现在能匹配到（不再是死代码）",
          L.finding_recently_tried("cap-123", 12) is True)
    check("别的 id 不受影响", L.finding_recently_tried("cap-999", 12) is False)

finally:
    L.STACK, L.LIFE, L.ARCHIVE = real
    shutil.rmtree(tmp, ignore_errors=True)

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if F:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
