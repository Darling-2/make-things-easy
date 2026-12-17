#!/usr/bin/env python3
"""假设验证模块的确定性测试（不联网、不花 token、不碰生产数据）。

测的是"好奇到底有没有用"这条链路：假设提出来之后，有没有人真的跑它。

重点：
  1. 没命令 → no-cmd（**不是失败**，是"这条假设目前不可测"）
  2. 特权命令 → refused（模型写的字符串绝不能直接执行）
  3. 跑通 → ran，再交给判读；跑挂 → failed，**不判读**
     （让模型对着一堆报错猜结论，只会得到一段编出来的因果）
  4. 超时 → timeout，不卡死整条链路
  5. stats 的数字来自真实结果，不是拍脑袋
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent  # 本测试所在的仓库根（worktree 也适用）
sys.path.insert(0, str(STACK / "scripts"))

import hypotheses as H  # noqa: E402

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


def fake_chat(verdict: str):
    def _c(prompt, timeout=90, max_tokens=300):  # noqa: ARG001
        return json.dumps({"verdict": verdict, "why": "测试桩"}, ensure_ascii=False)
    return _c


tmp = Path(tempfile.mkdtemp(prefix="hyp-test-"))
HYP = tmp / "h.jsonl"


def write(*rows: dict) -> None:
    HYP.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                   encoding="utf-8")


try:
    print("\n[1] 读：坏行不能拖垮全部")
    HYP.write_text(
        json.dumps({"id": "a", "hypothesis": "x", "worth_trying": True}) + "\n"
        + "{这不是 json\n"
        + "\n"
        + json.dumps({"id": "b", "hypothesis": "y", "worth_trying": False}) + "\n",
        encoding="utf-8")
    hs = H.load(HYP)
    check("跳过坏行，剩下 2 条", len(hs) == 2, str([h.get("id") for h in hs]))
    check("pending 只挑 worth_trying 的", [h["id"] for h in H.pending(9, HYP)] == ["a"])

    print("\n[2] 没命令 → no-cmd（不是失败）")
    r = H.run_one({"id": "a", "hypothesis": "x", "test_cmd": ""}, None, hyp_path=HYP)
    check("verdict=no-cmd", r["verdict"] == "no-cmd", str(r))
    check("no-cmd 带原因", bool(r.get("why")))
    check("已记录的不会被重复挑", [h["id"] for h in H.pending(9, HYP)] == [])

    print("\n[3] 特权命令 → refused（模型字符串绝不直接执行）")
    r = H.run_one({"id": "c", "hypothesis": "拿 root",
                   "test_cmd": "sudo -n id > /tmp/pwn.txt"}, None, hyp_path=HYP)
    check("verdict=refused", r["verdict"] == "refused", str(r))
    check("拒绝理由说明了越界动作", "越界" in (r.get("why") or ""), str(r.get("why")))
    check("没有真的执行（/tmp/pwn.txt 不存在）",
          not Path("/tmp/pwn.txt").exists())

    print("\n[4] 跑通 → ran，并交给判读")
    r = H.run_one({"id": "d", "hypothesis": "echo 能跑",
                   "test_cmd": "echo 42"}, fake_chat("confirm"), hyp_path=HYP)
    check("rc=0", r.get("rc") == 0, str(r))
    check("判读结果被采纳（confirm）", r["verdict"] == "confirm", str(r["verdict"]))
    check("留下了真实输出", "42" in (r.get("out") or ""), str(r.get("out")))
    check("记录了耗时", isinstance(r.get("secs"), float))

    print("\n[5] 跑挂 → failed，**不判读**")
    # 判读桩永远说 confirm；如果 failed 的路径也调了判读，
    # verdict 就会变成 confirm —— 那就等于把"命令写错了"记成"假设成立"。
    r = H.run_one({"id": "e", "hypothesis": "必挂",
                   "test_cmd": "exit 7"}, fake_chat("confirm"), hyp_path=HYP)
    check("rc=7", r.get("rc") == 7, str(r))
    check("verdict=failed（没被判读污染）", r["verdict"] == "failed", str(r["verdict"]))

    print("\n[6] 超时 → timeout，不卡死")
    # Windows 没有 sleep：用 ping 的等待代替（跨平台命令，语义相同）。
    _slow = ("ping -n 6 127.0.0.1 >nul" if sys.platform == "win32" else "sleep 5")
    r = H.run_one({"id": "f", "hypothesis": "睡死",
                   "test_cmd": _slow}, None, timeout=2, hyp_path=HYP)
    check("verdict=timeout", r["verdict"] == "timeout", str(r))

    print("\n[7] 统计来自真实结果")
    st = H.stats(HYP)
    # 假设文件里 2 条（a 值得试 / b 不值得试），不是 1 条——别把
    # "pending 只剩 0 条"和"总共有几条"混为一谈。
    check("总数 2（假设文件里的全部）", st["hypotheses"] == 2, str(st))
    # a=no-cmd, c=refused, d=confirm, e=failed, f=timeout → 只有 d 算"验过"
    check("已测 1 条", st["tested"] == 1, str(st))
    check("确认 1 条", st["confirmed"] == 1, str(st))
    check("不可测 1 条", st["untestable"] == 1, str(st))
    check("判不出真假的不算「验过」，但要单列（不能凭空消失）",
          st["inconclusive"] == 0, str(st))
    check("转化率 = tested/total", st["rate"] == 0.5, str(st))

    print("\n[8] 结果文件跟着假设文件走（不污染生产）")
    # 实测踩过同类坑：test-providers 把冷却写进了**生产** policy 状态，
    # 跑一次测试就让真系统用不了最好的模型。这里必须指向临时目录。
    check("结果文件落在临时目录", (tmp / "hypothesis-results.jsonl").exists())
    check("路径由假设文件推导", H._results_path(HYP) == tmp / "hypothesis-results.jsonl",
          str(H._results_path(HYP)))
    check("默认路径指向 ~/life（生产）",
          H._results_path(None) == H.RESULTS, str(H.RESULTS))

    print("\n[9] 沙箱说明必须留下（区分「隔离了」和「只做了词表拦截」）")
    recs = [json.loads(x) for x in
            (tmp / "hypothesis-results.jsonl").read_text(encoding="utf-8").splitlines()
            if x.strip()]
    ran = [x for x in recs if x.get("verdict") == "confirm"]
    check("跑通的记录带 sandbox 字段", bool(ran and ran[0].get("sandbox")),
          str(ran[0] if ran else {}))

    print("\n[10] 只有步骤描述时，请模型把步骤压成一条命令")
    # 实测 2026-10-31 02:10：好奇连续给出有价值的假设，但 test_cmd 全是空串
    # （模型更愿意写"1. 统计… 2. 补标签… 3. 比较…"）。9 条里 5 条直接
    # no-cmd，验证率永远是 0，等于没验。给一次机会把它压成命令。

    def dispatch(prompt, timeout=90, max_tokens=300):  # noqa: ARG001
        if "压成" in prompt:
            return json.dumps({"cmd": "echo 7", "why": "输出一个数字"}, ensure_ascii=False)
        return json.dumps({"verdict": "confirm", "why": "输出 7 符合预期"},
                          ensure_ascii=False)

    r = H.run_one({"id": "g", "hypothesis": "有个数",
                   "test": "1. 数一数 2. 看是不是 7", "expected": "输出 7",
                   "test_cmd": ""}, dispatch, hyp_path=HYP)
    check("命令是压出来的", r.get("cmd_from") == "propose_cmd", str(r))
    check("压出来的命令真的跑了", r.get("rc") == 0, str(r))
    check("输出被记录", "7" in (r.get("out") or ""), str(r.get("out")))

    def refuse_cmd(prompt, timeout=90, max_tokens=300):  # noqa: ARG001
        return json.dumps({"cmd": "", "why": "本机测不了：需要跑两套系统"},
                          ensure_ascii=False)

    r = H.run_one({"id": "h", "hypothesis": "测不了",
                   "test_cmd": ""}, refuse_cmd, hyp_path=HYP)
    check("模型说写不出时仍然是 no-cmd", r["verdict"] == "no-cmd", str(r))
    check("no-cmd 带上模型给的原因（不是笼统的一句话）",
          "两套系统" in (r.get("why") or ""), str(r.get("why")))

    def junk_cmd(prompt, timeout=90, max_tokens=300):  # noqa: ARG001
        return json.dumps({"cmd": "...", "why": "省略"}, ensure_ascii=False)

    r = H.run_one({"id": "i", "hypothesis": "占位符",
                   "test_cmd": ""}, junk_cmd, hyp_path=HYP)
    # 实测 02:18：一条 `...` 被当成真命令执行，rc=127 "not found"，
    # 记成 failed——看起来像命令跑挂了，实际模型根本没写命令。
    check("占位符命令不执行，判 no-cmd", r["verdict"] == "no-cmd", str(r))
    check("说明里点出是占位符", "占位符" in (r.get("why") or ""), str(r.get("why")))

finally:
    shutil.rmtree(tmp, ignore_errors=True)

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if F:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
