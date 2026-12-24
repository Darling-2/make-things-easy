"""自主循环的裁决纯函数：裁判丢输入判定 / manual 真伪 / 多道盲审合并。

**为什么单独成模块**：这三件原来住在 `scripts/life.py`（4763 行巨石）里，
但它们是纯函数——只依赖 `re`，不碰文件、网络、配置与全局路径。判定逻辑
留在巨石里，意味着想测它就得 import 整个自主循环（连带 sandbox / manager /
fitness 等一串副作用模块）。搬到 ops 层（判定/审计/治理，不反向依赖 flow）
后，`life` 只在顶部 import 转发，`life.judge_lost_input` 等名字与签名不变，
老调用点一个都不用改；新代码应直接 import 本模块。

行为与搬迁前逐字一致（含正则口径与返回形状），这是拆分的第一步，不是改判据。
`is_critical` 仍留在 life：它依赖 `rel_dest` 的路径归一，等路径簇一起搬时再走。
"""
from __future__ import annotations

import re

__all__ = ["judge_lost_input", "manual_verdict", "merge_audit_rounds"]


_INPUT_MISSING_RE = re.compile(r"输入[^。]{0,24}(缺|不全|仅含)")


def judge_lost_input(verdict: dict, parts: list[str]) -> bool:
    """裁判是不是"没看到产物"，而不是"产物不行"？

    实测 2026-11-02 05:34：产物 6398 字节就在 `artifact/test_daily_review.py`，
    而裁判（Qwen3.5-397B，账本里 27% 成功率）的驳回理由是
    「本次输入仅含 1、2，缺 3」。它没看到产物正文——这不是对内容的判断。

    判定要**看证据，不能只看措辞**：`parts` 里有没有「（缺失）」是我们自己
    算得出来的事实。所以分三种：
      · 产物真的缺 → 裁判说得对，`False`（照 reject）
      · 产物在、裁判说不在 → 裁判没干活，`True`（归 infra，不算驳回）
      · 其他驳回理由 → `False`

    只认很窄的一种说法：「输入…缺/不全/仅含」。宽泛的"产物未提供…"不在此列
    ——那多半是裁判对范围的理解错了，属于另一类问题，不该被这条吞掉。
    """
    if str((verdict or {}).get("verdict") or "") != "reject":
        return False
    if any("（缺失）" in p for p in parts or []):
        return False
    rs = " ".join([str(x) for x in ((verdict or {}).get("reasons") or [])]
                  + [str(x) for x in ((verdict or {}).get("defects") or [])])
    return bool(_INPUT_MISSING_RE.search(rs))


# 提案模型"把活推给人"时用的借口。**这些都不是"系统缺权限"**：
#   · "无法在当前会话执行命令" —— **2026-11-02 起提案会话已有 terminal/file**，
#     这句话连"设计如此"都算不上了；证据里的行号/出现次数是机器核过的。
#   · "缺少实测数据 / 需要先确认 / 无法验证" —— 同上，换个说法而已。
#   · "已有 skill xxx 能完成" —— 得那个 skill 真的在清单里，否则是编的。
#
# 实测 2026-11-02：`needs-human.jsonl` 8 条里 6 条是这类借口。
# 它们看起来像"系统在等用户拍板"，实际是模型没干活——而用户每看到一次
# 就得判断一次，这比它自己失败一次贵得多。
_EXCUSE_RE = re.compile(
    # 「无法在当前会话中执行…」「无法直接运行…」——动词前面常插一截话，
    # 所以不能要求紧邻：`无法[^，。]{0,14}(执行|运行|…)`。
    r"无法[^，。；]{0,14}(执行|运行|访问|读取|确认|验证|检查)"
    r"|缺少[^，。；]{0,10}(输出|数据|证据|信息)"
    r"|需要[^，。；]{0,6}(先)?(执行|运行|确认|验证|检查)"
    r"|没有[^，。；]{0,10}(命令)?(输出|数据)"
    r"|无法保证|无法安全")

# 「有个 skill 能管这事」→ 把活推给人。skill 存在的意义是让系统自己做，
# 所以这类理由**一律**算推诿，不管那个 skill 是真是假。
_SKILL_PUNT_RE = re.compile(
    r"已有[^，。；]{0,24}skill"
    r"|skill[^，。；]{0,16}(已覆盖|覆盖了|可直接|能完成|即可|直接使用)"
    r"|直接使用(该|这个|上述)?skill")

# 这些理由才算"真的需要人"
_REAL_HUMAN_RE = re.compile(
    r"需要(人|你|用户)(来)?(决定|拍板|确认|授权|批准)"
    r"|冻结区|白名单外|权限不足|需要(管理员|root|sudo)"
    r"|问题不存在|已经解决|重复(问题|提案)")


def manual_verdict(prop: dict, skills_text: str = "") -> tuple[str, str]:
    """提案模型判 manual 时，这个 manual 是真的吗？返回 (类别, 说明)。

    类别：
      · `"ok"`         —— 真需要人（需要决策 / 权限 / 冻结区 / 问题不存在）
      · `"excuse"`     —— 拿"我没有工具"当理由。**2026-11-02 起提案会话
                         有工具**，这个理由不仅无效，而且是在说假话。
      · `"skill-punt"` —— 拿"有个 skill 能管这事"把活推给人。skill 存在的
                         意义就是让系统自己做，所以这条**不论真假**都算推诿。
      · `"no-reason"`  —— 压根没写理由。

    为什么必须由机器判：这是**唯一**能挡住"把活推给人"的地方。让模型自己判
    自己有没有偷懒，它永远觉得自己有道理；而这三类借口是可以用正则认出来的。
    """
    if str((prop or {}).get("kind") or "") != "manual":
        return "ok", ""
    reason = str((prop or {}).get("reason") or "").strip()
    if not reason:
        return "no-reason", ""

    # 先看是不是"真需要人"——这类理由里也可能出现"无法"字样
    if _REAL_HUMAN_RE.search(reason):
        return "ok", ""

    # 「有 skill 能管这事」→ 推诿。**不管那个 skill 是真是假都算**：
    # 真的存在就该按它的方法做（那是它存在的意义），不存在就是编的。
    if _SKILL_PUNT_RE.search(reason):
        return "skill-punt", reason[:120]

    if _EXCUSE_RE.search(reason):
        return "excuse", reason[:120]
    return "ok", ""


def merge_audit_rounds(rounds: list[dict], last: dict, fallback_auditor: str) -> dict:
    """把多道盲审的结论合成一个。**任何一道不是 pass，就按最坏的那道定。**

    为什么不"多数通过"：三道里有 2 pass 1 reject，说明有一个裁判明确说了
    "这东西不行"，而且它看的是同一份材料。门控宁严勿松——这里判错的代价是
    一个坏改动进了主循环，而重来一次的代价只是几分钟。

    为什么 `error` 优先于 `reject`：`error` 是"裁判没做出判断"（上游挂、
    返回不可解析）。把它当 reject 会让这个问题进退避、记一次失败、
    还长出一颗假教训种子——全都建立在"没判"上。

    抽成纯函数是为了能测：真跑三道盲审要三分钟和三次模型调用，
    而这段合并逻辑才是最容易写错的地方。
    """
    bad = [r for r in (rounds or []) if r.get("verdict") != "pass"]
    if not bad:
        return dict(last or {})
    keep = last or {}
    return {
        "verdict": "error" if any(r.get("verdict") == "error" for r in bad) else "reject",
        "infra": any(r.get("verdict") == "error" for r in bad),
        "reasons": [f"{r.get('tag')}（{r.get('model')}）判 {r.get('verdict')}"
                    for r in bad]
                   + [str(x) for x in (keep.get("reasons") or [])][:3],
        "defects": [str(x) for x in (keep.get("defects") or [])][:5],
        "auditor_model": keep.get("auditor_model") or fallback_auditor,
        "auditor_family": keep.get("auditor_family") or "",
    }
