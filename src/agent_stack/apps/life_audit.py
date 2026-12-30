"""确定性 ground truth、评审文本、关键目标判定与盲审流程（自 scripts/life.py 拆出）。"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, date
from pathlib import Path

from agent_stack.apps.life_runtime import host as _H


def ground_truth() -> str:
    """审计需要事实基线，否则只能核对关键词。

    实测教训：一份把 life.py 三个子命令全说错、编造了不存在的环境变量、
    还把盲审机制描述成"调备用模型重新生成再比评分"的文档，
    因为"包含 run/status/observe 关键词"被判 pass（置信度 1.0）。
    把真实的 CLI 输出和配置摆在审计员面前，这类错误才抓得住。
    """
    help_out = _H().sh(["python3", str(_H().STACK / "scripts" / "life.py"), "--help"], timeout=15)

    def _read(rel: str, cap: int) -> str:
        try:
            return (_H().STACK / rel).read_text(encoding="utf-8")[:cap]
        except Exception:  # noqa: BLE001  # noqa: swallow（审计材料文件读不到给空串，审计提示词少一份材料）
            return ""

    cfg_txt = _read("config/life.json", 900)
    # models.json 必须给全：它是"任务类型→模型链 / background_reserve"的唯一事实来源。
    # 实测审计因为只拿到文件清单，放过了一份把 background_reserve 解释成
    # "每个模型的后台并发槽位数"的文档——完全说错，却没有任何依据能反驳它。
    models_txt = _read("config/models.json", 2600)
    # 动作白名单只给名字、风险级别和用途——不把完整命令塞进提示词（省 token）。
    # 用 actions_whitelist() 而不是在这里再 json.loads 一遍：能力边界只能有一份解析，
    # 否则"模型看到的能力"和"defer_reason 判定的能力"会是两份会漂移的副本。
    acts = "\n".join(f"- {k}（risk={v.get('risk')}）：{str(v.get('why') or '')[:60]}"
                     for k, v in _H().actions_whitelist().items())

    # **文件清单必须是完整的，不能截断。**
    #
    # 原来这里是 `git ls-files ... | files[:700]`，而 700 字符连 `bin/` 和
    # 几个 `config/` 条目都放不下——`scripts/` 一条都进不去。于是审计员
    # 面对任何"给 scripts/xxx.py 补测试"的产物，只能得出同一个结论：
    # 「产物依赖一个事实基线中不存在的 scripts/arch-scan.py」。
    # 实测 2026-11-02 06:29：`rc=0`、自测有、名字对、裁判 conf=0.88 驳回，
    # 理由就是"基线里没有这个文件"——它确实没看到，因为我们没给它。
    #
    # 完整清单 244 行 / 约 6KB，比一份被截断的清单有用得多：截断的清单会让
    # 审计员**系统性地**把真文件判成编造。这里也补上 tests/ 和 src/，
    # 否则"改了 tests/x.py"同样无从核对。
    files = _H()._git_out(["ls-files",
                "scripts/", "docs/", "config/", "hooks/", "skills/", "bin/",
                "tests/", "src/"], timeout=10)
    return (
        f"--- life.py --help 的真实输出 ---\n{help_out[:1000]}\n\n"
        f"--- config/models.json 的真实内容（模型链与 background_reserve 的唯一依据）---\n"
        f"{models_txt}\n\n"
        f"--- config/life.json 的真实内容 ---\n{cfg_txt}\n\n"
        f"--- 系统动作白名单（名字 / 风险级别 / 用途）---\n{acts[:900]}\n\n"
        f"--- 仓库里真实存在的文件（**完整清单**）---\n"
        f"判定口径：产物里引用的路径如果**不在**这份清单里，才算编造；"
        f"在清单里的就是真文件，不能判成「不存在」。\n{files}"
    )


def review_text(payload: str, model: str, timeout: int = 180,
                max_tokens: int = _H()._TB.JUDGE_TOKENS) -> dict:
    """通用的盲审调用：把一段**已经组装好的**材料交给另一个模型判。

    抽出来的原因：控制面其他路径也要盲审，但它的产物不在 attempts/ 目录里，
    不能直接调 audit(aid)。复制一份审计逻辑会有两份会漂移的提示词——
    所以只抽"调用 + 解析 + 重试一次"这层，材料由调用方组装。

    调用方负责：材料里必须包含验收标准与客观证据（见 audit() 的 ground_truth）。
    """
    raw = _H().chat(model, payload, timeout, "只输出 JSON 对象，不要任何其他内容。",
               max_tokens=max_tokens, agent=f"life:{model}")
    if raw.startswith("__ERROR__"):
        return {"verdict": "error", "reasons": [raw]}
    v = _H().extract_json(raw)
    if v:
        v["auditor_model"] = model
        v["audited_at"] = _H().now()
        return v
    # 解析失败重试一次（只重试"格式"，不重试"判断"）
    retry = ("上一次的输出不是合法 JSON。现在只输出一个 JSON 对象，"
             "第一个字符必须是 {，最后一个必须是 }。\n\n" + payload[-2500:])
    raw2 = _H().chat(model, retry, timeout, "只输出 JSON 对象，不要任何其他内容。",
                max_tokens=max_tokens, agent=f"life:{model}")
    if not raw2.startswith("__ERROR__"):
        v2 = _H().extract_json(raw2)
        if v2:
            v2["auditor_model"] = model
            v2["audited_at"] = _H().now()
            return v2
    return {"verdict": "error", "reasons": ["审计模型两次都没有返回可解析的 JSON"],
            "raw": raw[:400]}


def is_critical(proposal: dict) -> bool:
    """这次改动是不是动到了门控本体。"""
    for t in proposal.get("targets") or []:
        if _H().rel_dest(t.get("dest") or "") in _H().CRITICAL_TARGETS:
            return True
    return False


def _audit_parts(d: Path, proposal: dict) -> list[str]:
    parts = []
    for t in proposal.get("targets") or []:
        name = t.get("artifact") or ""
        p = d / "artifact" / name
        if p.exists() and p.is_file():
            body = p.read_text(encoding="utf-8", errors="replace")
            parts.append(f"### 产物 {name}\n```\n{body[:8000]}\n```")
        else:
            parts.append(f"### 产物 {name}\n（缺失）")
    return parts


def _audit_lost_input(v: dict, parts: list[str], auditor: str) -> dict:
    _rs = " ".join([str(x) for x in (v.get("reasons") or [])]
                   + [str(x) for x in (v.get("defects") or [])])
    print(f"            ! 裁判声称输入不完整，但产物 {len(parts)} 份都在——"
          f"判 infra，不算驳回")
    try:
        _H().LLM.report_failure(auditor, "", "裁判声称输入不完整（产物其实在）")
    except Exception:  # noqa: BLE001  # noqa: swallow（记不上冷却不影响判定）
        pass
    return {"verdict": "error", "infra": True,
            "reasons": [f"裁判没有看到产物正文（它自己说的）：{_rs[:120]}"],
            "auditor_model": auditor,
            "auditor_family": v.get("auditor_family") or ""}


def _audit_fam_exclude(fams: list[str]) -> str:
    return ",".join(f for f in fams if f)


def _audit_critical_rounds(proposal: dict, once, v: dict, auditor: str,
                           pick: dict) -> tuple[dict, list[dict]]:
    rounds = [{"tag": "第一盲审", "model": auditor, "family": pick.get("family") or "",
               "verdict": str(v.get("verdict") or "")}]
    if _H().is_critical(proposal):
        print("            ! 改的是门控本体（scripts/life.py）→ 双盲 + 高 rank 终审")
        fams = [str(pick.get("family") or "")]
        if v.get("verdict") == "pass":
            v2, aud2, pick2 = once("life", _H()._audit_fam_exclude(fams), "第二裁判 ")
            rounds.append({"tag": "第二盲审", "model": aud2,
                           "family": pick2.get("family") or "",
                           "verdict": str(v2.get("verdict") or "")})
            fams.append(str(pick2.get("family") or ""))
            if v2.get("verdict") == "pass":
                v3, aud3, pick3 = once("final", _H()._audit_fam_exclude(fams), "终审 ")
                rounds.append({"tag": "高rank终审", "model": aud3,
                               "family": pick3.get("family") or "",
                               "verdict": str(v3.get("verdict") or "")})
                v = v3
            else:
                v = v2
        v = _H().merge_audit_rounds(rounds, v, auditor)
    return v, rounds


def audit(aid: str) -> dict:
    """只把「产物 + 自测 + 验收标准 + 客观证据」交给另一个模型。

    2026-11-01 起两件事交给 `agent_stack.ops.checker`：

    · **选谁判**：按 rank 档位 + 跨家族 + 跨厂商挑，不再"按模型名排除"。
      原来排除的只是**字符串**，而 `gpt-oss-120b` 与 `openai/gpt-oss-120b`
      是同一个底座模型的两个别名（默认 proposer 就是后者、review 链首是前者），
      实测被当成两个人 → 盲审成了自审，self-preference bias 原样回来。
    · **失败怎么归类**：上游故障 / 无候选 / 两次都不是 JSON，一律 `infra`。
      原来只有"解析失败"打标记，"上游 __ERROR__"不打，于是归档里 14 次审计
      故障全部写成 `审计未通过：error`，进三振、进 12 小时冷却、还长出一颗
      假教训种子——而它们其实一次判断都没做出来。
    """
    c = _H().cfg()
    d = _H().ATTEMPTS / aid
    proposal = json.loads((d / "proposal.json").read_text(encoding="utf-8"))

    # 延迟导入，不放模块级：worktree 里跑测试时 `agent_stack` 可能解析到主仓库
    # （editable 安装），那里还没有 ops/checker.py——模块级 import 会让整个
    # life.py 加载失败，连带 test-core 全红。功能只在这里用，就没必要绑在加载期。
    from agent_stack.ops import checker as CHECKER

    # 审计模型必须和实现者不同家族——同模型给自己打分系统性偏高
    impl_model = ""
    try:
        impl_model = (d / "model.txt").read_text(encoding="utf-8").strip()
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到就留空串：后面按"不知道实现者是谁"选审计家族，不会给自己打分）
        pass
    # 选谁判放到 `_once()` 里：关键改动要跑三次，每次换一个家族。

    parts = _H()._audit_parts(d, proposal)

    st = d / "selftest.txt"
    selftest = st.read_text(encoding="utf-8", errors="replace")[:4000] if st.exists() else "（实现者没有留下自测输出）"

    # 目标文件的性质：新建还是覆盖。这决定了"基线里没有它"是否算缺陷。
    kind_lines = _H().target_kinds(proposal)

    # 确定性检查（语法/格式/二进制/路径）由程序做，不让模型猜。
    try:
        vok, vprobs = _H().verify_artifacts(proposal, aid)
        det = "全部通过" if vok else "；".join(vprobs[:5])
    except Exception as exc:  # noqa: BLE001
        det = f"（检查本身失败：{type(exc).__name__}）"

    # 证据强度必须说出来：实测 27 份提案里 11 份（41%）根本没声明验证命令，
    # 而 run_checks([]) 直接返回 True —— 不告诉裁判，等于默许它当没看见。
    _vcmds = proposal.get("verify_commands") or []
    ev = CHECKER.describe_evidence(_vcmds)
    ev_lv = CHECKER.evidence_strength(_vcmds)

    prompt = _H()._audit_prompt(proposal, parts, kind_lines, det, ev, selftest)
    # 只用**已经挑好的**裁判（跨家族、档位内），失败就在候补里换人——
    # 不走 `chat()` 的兜底：它换的是 code 链，很可能正好是同家族，
    # 而且换完不回报实际用了谁，`auditor_model` 就成了谎话。
    def _once(gate: str, exclude_extra: str, tag: str) -> tuple[dict, str, dict]:
        """跑一次盲审。返回 (裁决, 裁判名, pick)。

        `exclude_extra` 是**额外要排除的家族**（逗号分隔）：双重盲审时，
        第二个裁判既不能是实现者的家族，也不能是第一个裁判的家族。
        否则"双重盲审"就是同一双眼睛看两遍。

        **收工时一道盲审都不作结论。** 拦在选裁判之前，因为后面两件事都要花钱：
        会话被通路层拦下会退回 `LLM.complete_json`（最坏等满 `audit_timeout`），
        两次 infra 之后还会给候选记冷却。返回 `infra=True` + `stopped=True`
        而不是 `reject`——"没判出来"按驳回处理会让问题进 12 小时退避、
        长出一颗假教训种子（见下面 `judge_lost_input` 那段实测）。
        `pick` 返回空 dict：没选过人，就不能伪造一个家族名进审计轮次记录。
        """
        if _H().SHUTDOWN.requested():
            return ({"verdict": "error", "infra": True, "stopped": True,
                     "reasons": [f"停止中：不作盲审（{_H().SHUTDOWN.reason()}）"]},
                    "", {})
        _pick = CHECKER.choose_auditor(impl_model, gate=gate,
                                       exclude_family_extra=exclude_extra)
        _aud = _pick["model"] or c["auditor_model"]
        if _pick["degraded"]:
            print(f"            ! {tag}裁判降级：{_pick['why']}")
        print(f"            {tag}auditor={_aud}（家族={_pick['family'] or '?'} "
              f"rank={_pick['score']:.0f} 实现者={impl_model or '未知'}）")
        _why = ""
        for cand in (_pick["candidates"] or [{"model": _aud, "provider": ""}])[:2]:
            _m = str(cand.get("model") or _aud)
            # **裁判也能用工具**，但只读、且 `attempts/` 不挂进沙箱。
            #
            # 盲审要挡的是"看见提案者/实现者的推理过程"，不是"看见仓库"。
            # 反过来，能读文件它才能核对"这个函数到底存不存在"——
            # 实测 06:29 那次驳回理由是"事实基线中不存在的 scripts/arch-scan.py"，
            # 而那个文件就在仓库里；给它 `ls` 一下就不会判错。
            # 盲审会话同样不设秒表；`audit_timeout` 只用于下面无工具的
            # 单次 HTTP 兜底（那是单次请求，不是"多久算卡死"）。
            got = _H().role_json("audit", prompt, model=_m) or {}
            if not got:
                got = _H().LLM.complete_json(prompt, kind="review", agent="audit",
                                        model=_m,
                                        system=_H().AUDIT_SYS, max_tokens=_H()._TB.JUDGE_TOKENS,
                                        timeout=c["audit_timeout"]) or {}
            if CHECKER.classify(got) != "infra":
                return (got,
                        str(got.get("auditor_model") or cand.get("model") or _aud),
                        _pick)
            _why = str((got.get("reasons") or [""])[0])
            # 按**真实 provider** 记冷却：`complete_json(model=...)` 钉死模型时用的
            # provider 是空串，冷却会写到 `(model,"gateway")`，而 available() 查的是
            # `(model,"ovh"/"custom"/…)`——两把钥匙不一样，写了也没人读，
            # 于是同一个死模型会被反复选中（实测 22:05 白等 180 秒）。
            try:
                _H().LLM.report_failure(str(cand.get("model") or ""),
                                   str(cand.get("provider") or ""), _why)
            except Exception:  # noqa: BLE001  # noqa: swallow（记不上冷却不影响判定）
                pass
        return ({"verdict": "error", "infra": True,
                 "reasons": [_why or "审计模型没有返回可用结果"]}, _aud, _pick)

    v, auditor, pick = _once("life", "", "")

    # ── 关键改动：双重盲审 + 高 rank 终审 ──────────────────────
    #
    # 用户 2026-11-02：「允许他修改 life.py，但要跟 topic 的最终检查一样，
    # 双重盲审，最后用高 rank 模型审查」。
    #
    # 为什么要加：`scripts/life.py` 是这条链路的**审计器 + 落地器**。它改自己，
    # 等于"被审计者改审计标准"（I5 的洞）。原来靠冻结挡住，代价是它也修不了
    # 自己的主循环——而修主循环恰恰是它最该做的事。所以不拆闸，换重闸：
    #
    #   ① 第一盲审：跨家族（gate=life）
    #   ② 第二盲审：跨家族 + **不是第一个裁判的家族**（同一双眼睛看两遍不算两遍）
    #   ③ 终审：gate=final（高 rank 档），且排除前两位的家族
    #
    # 三道**全过**才 pass。任一道 reject 就 reject；任一道 infra 就 infra
    # ——"没判出来"不能当成"通过了"。
    v, _rounds = _H()._audit_critical_rounds(proposal, _once, v, auditor, pick)
    v["audit_rounds"] = _rounds

    # **裁判说"我看不到产物" ≠ "产物不行"。**
    #
    # 实测 2026-11-02 05:34：产物 6398 字节就在 `artifact/test_daily_review.py`，
    # 而裁判（Qwen3.5-397B，账本里 27% 成功率）的驳回理由是
    # 「本次输入仅含 1、2，缺 3」——它没看到产物正文。
    #
    # 这不是对内容的判断，是**裁判没做出判断**。按 reject 处理会连锁三件事：
    # 这个问题进 2 小时退避、conductor 记一次失败、还长出一颗假教训种子
    # ——全都建立在一句幻觉上。
    #
    # 判定要**看证据，不能只看措辞**：`parts` 里有没有「（缺失）」是我们自己
    # 算得出来的事实。产物真的缺 → 裁判说得对，照 reject；产物在、裁判说不在
    # → 裁判没干活，归 infra，并给它记一次失败（下次换人）。
    #
    # 只认很窄的一种说法：「输入…缺/不全/仅含」。宽泛的"产物未提供…"不在此列
    # ——那多半是裁判对范围的理解错了，属于另一类问题，不该被这条吞掉。
    if _H().judge_lost_input(v, parts):
        v = _H()._audit_lost_input(v, parts, auditor)

    if not v:
        # `infra=True` 是给下游看的**类型标记**：这次不是"审查认为不行"，
        # 而是"审查根本没跑成"。两者混成一个 error，会造成三件连锁坏事：
        #   1. 这个问题被 recently_attempted 判 12h 冷却（一次上游抽风换 12 小时）
        #   2. _failure_seeds 从它长出一颗"审计未通过"的假教训种子
        #   3. conductor 把它记成一次失败，三次就把推进器停掉
        # 实测代价：归档 14 条 error 全部写成了"审计未通过"，三件事全中。
        # `_once()` 保证返回非空 dict，这里是兜底（万一将来有人改了它）。
        v = {"verdict": "error", "infra": True,
             "reasons": ["审计模型没有返回可用结果"]}

    v = CHECKER.normalize(v, producer_model=impl_model, auditor=auditor,
                          evidence=ev, evidence_level=ev_lv,
                          gate="life", now=_H().now())
    # **失败也要落盘**：原来 error 分支直接 return，26 次尝试只有 15 份裁决
    # 留在磁盘上，剩下 11 次事后完全查不出原因。
    _H().write_json(d / "verdict.json", v)
    return v
