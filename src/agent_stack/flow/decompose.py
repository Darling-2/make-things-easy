"""分解闸 —— 容器 Topic 拆子单元之前的功能内聚判定。全部是**纯函数**，零 IO、零 token。

为什么单独一个模块
------------------
这组判定和 `flow/plan_check.py` 是同一个病：round2 的编排层（unit_runner，
skeleton_planning→expanding 之间）要在模型会话之外、派工之前判"拆出来的
子单元合不合格"。判定必须**纯确定性**——要能被测试、被复算、被审计，
不能依赖任何模型会话或文件系统状态。所以独立成模块：只依赖标准库与
`flow.plan_check`（同为纯模块），`tests/test-decompose.py` 零模型调用、
毫秒级跑完。

设计依据：《递归三角单元系统·审查修订版》§5.1 功能内聚判据 +
B2 任务书 §3 U2（签名钉死，round2 编排层按此组装）+ B0a 报告 R9 行。

§5.1 功能内聚判据（本模块的实现口径）——一个允许存在的子单元必须同时：
  1. **对外契约**：有 contract_key。"插座不电线"：拆出来的东西必须有
     对外消费者；没有消费者就不许拆——拆了只会多一道交接成本，产出
     仍是无人消费的一根电线。
  2. **独立验收**：acceptance 非空，且验证的是**本单元自身**的产出。
     验收全指他人产物的单元是"半个函数"，它自己无法被判完成。
  3. **不可再分**：irreducible_reason 说得清为什么不能再拆。说不出
     理由的拆分多半是多拆了一刀。
  4. **写集独占**：write_set 非空，且与兄弟单元的 write_set 不相交。
     并行改同一文件，合并必冲突——与调度层同一口径（plan_check.py:44
     的 `write_set_intersect`，plan_check.py:1001 的 `schedule` 波次约束）。
     且写集**不得越界**：绝对路径、含 `..` 的项不是仓库内地址——norm_rel
     不解析 `..`（plan_check.py:26 只剥 `./` 与前导 `/`），"../src/a.py"
     归一后形状一变就能绕过相交比较；plan_check.py:805-813 对同形状记
     「绝对路径」「路径越界」，本闸必须同款口径先拦（write_set.path_escape），
     对自身与兄弟写集都查——敌意计划用一个越界兄弟就能骗过相交判定。

技能检索是**软参考不是门禁**（B0a R9：recall_fts 不存在；技能优先在
planning.py:112-150 只是给规划者的一段参考材料，检索失败/不命中都不
阻塞规划）——`skill_first` 只返回建议（suggest=no_split），绝不拦门。
真正的门只有 `cohesion_check` 的违规码。

路径归一**复用** `plan_check.norm_rel` 而不重写：写集比较规则写两遍
迟早漂（一边剥 `./` 一边不剥，重叠判定就有一半是假的），这是
plan_check.py:26 已经用血泪注释钉死过的坑。
"""

from __future__ import annotations

import re

from agent_stack.flow.plan_check import norm_rel

__all__ = ["cohesion_check", "complexity_scale", "skill_first",
           "wire_examples"]

#: unit 的必备键（B2 任务书 §3 U2 逐字）。缺键按空值判（fail-closed）。
_REQUIRED_KEYS = ("name", "goal", "contract_key", "acceptance",
                  "write_set", "irreducible_reason")

#: acceptance 项的**形状约定**：dict 形状 {"cmd": str, "refs": [unit_id, ...]}
#: 才参与 wire.half_function 判定——refs 列出该条验收引用的单元 id，
#: refs 为空 = 独立验收（不引用任何人）；refs 含自己 = 兼验自身交付（合法）。
#: 纯字符串项（如 "python3 tests/test-x.py 全绿"）**跳过**此判定：程序无法
#: 从一段自由文本里可靠看出它引用了谁的产物。曾考虑 "sibling:"/"其他单元"
#: 字符串前缀约定，但前缀只是文档层提示、不进判定——误标漏标都会让这道
#: 诊断变成随机门。


def _as_int(v) -> int:
    """宽容转整数：None/非数 → 0（facts 缺键按 0 的口径）。"""
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def _write_set(write_set) -> list[str]:
    """写集归一：norm_rel 后保留非空项，保序去重。

    与 plan_check.write_set_intersect 同一口径：两边都过 norm_rel，
    规划者写 "./a.py" 或反斜杠都不会造成"看起来不同实则相同"的漏判。
    """
    out: list[str] = []
    for x in (write_set or []):
        rel = norm_rel(str(x))
        if rel and rel not in out:
            out.append(rel)
    return out


def _escaped_items(write_set) -> list[str]:
    """写集里的越界项（剥空白后的原文，去重 + 稳定排序）；空列表 = 无越界。

    与 plan_check.check_plan 的路径判定**同口径**（plan_check.py:805-813，
    那里对同形状记「绝对路径」「路径越界」；plan_check 没把这段抽成函数，
    无法 import 复用，只能等价实现并把口径钉在这里防漂）：
      - **原文**剥空白后以 "/" 开头 = 绝对路径。必须看原文：norm_rel 会剥
        前导 "/"，"/etc/passwd" 归一后成了 "etc/passwd"，看起来像仓库内
        路径（plan_check.py:804-806 的注释同款教训）；
      - norm_rel 后按 "/" 分段含段 ".." = 越界。norm_rel 故意不解析 ".."
        （plan_check.py:26 只剥 `./` 与前导 /），"../src/a.py" 归一后原样
        保留，形状与 "src/a.py" 不等——相等比较全部绕过，必须单独拦。

    只认这两个触发器；plan_check 的 ".git/ 内部路径" 规则是冻结区语义，
    分解闸不重复（规则写两遍迟早漂）。空项（剥空白为空）不算越界，
    归 write_set.empty 管。
    """
    out: list[str] = []
    for raw in (write_set or []):
        s = str(raw).strip()
        if not s:
            continue
        if s.startswith("/") or ".." in norm_rel(s).split("/"):
            if s not in out:
                out.append(s)
    return sorted(out)


def _sibling_escapes(siblings: list[dict]) -> list[tuple[str, list[str]]]:
    """各兄弟写集的越界项，按兄弟名稳定排序（与 _sibling_overlaps 同款）。

    兄弟的越界写集也要在本闸拦下：gate_skeleton 逐单元调 cohesion_check
    时兄弟在列，漏了它，敌意计划就有一个单元永远查不到（D5 的绕过面）。
    """
    out: list[tuple[str, list[str]]] = []
    for idx, s in enumerate(siblings):
        if not isinstance(s, dict):
            continue
        esc = _escaped_items(s.get("write_set"))
        if esc:
            name = str(s.get("name") or "").strip() or f"兄弟#{idx}"
            out.append((name, esc))
    out.sort(key=lambda pair: pair[0])
    return out


def _acc_items(acceptance) -> list:
    """验收项归一：None→[]；list/tuple 原样；裸非空字符串包成单项；其余→[]。"""
    if acceptance is None:
        return []
    if isinstance(acceptance, (list, tuple)):
        return list(acceptance)
    if isinstance(acceptance, str) and acceptance.strip():
        return [acceptance]
    return []


def _acc_blank(items: list) -> bool:
    """验收是否为空：没有项，或全部是剥完空白为空的字符串项。

    dict 项一律算非空（形状约定见模块头）——它至少声明了一条可判定的
    验收，哪怕内容还没填好由别的闸去管。
    """
    if not items:
        return True
    return all(isinstance(a, str) and not a.strip() for a in items)


def _sibling_overlaps(ws: list[str],
                      siblings: list[dict]) -> list[tuple[str, list[str]]]:
    """与各兄弟的写集交集。返回 [(兄弟名, 交集元素...)]，按兄弟名稳定排序。"""
    mine = set(ws)
    out: list[tuple[str, list[str]]] = []
    for idx, s in enumerate(siblings):
        if not isinstance(s, dict):
            continue
        common = sorted(mine & set(_write_set(s.get("write_set"))))
        if common:
            name = str(s.get("name") or "").strip() or f"兄弟#{idx}"
            out.append((name, common))
    out.sort(key=lambda pair: pair[0])   # 稳定排序：同名保持出现序，输出确定
    return out


def _half_function_refs(unit: dict, acc: list) -> list[str] | None:
    """wire.half_function 的被引单元清单；None = 不触发（含"跳过"的情形）。

    判定（形状约定见模块头）：
      - acceptance 无项，或任一项是纯字符串/非 dict 非字符串 → None
        （字符串项是独立验收命令，无法程序化判定引用关系，按约定跳过）；
      - 任一 dict 项 refs 为空、或 refs 含自己（unit_id 优先、退 name）→ None
        （该条验收至少兼验自身交付，不是半个函数）；
      - 否则返回全部被引单元 id（去重保序）。
    """
    if not acc:
        return None
    if any(not isinstance(a, dict) for a in acc):
        return None
    self_id = str(unit.get("unit_id") or unit.get("name") or "").strip()
    refs_all: list[str] = []
    for a in acc:
        refs = [str(r).strip() for r in (a.get("refs") or []) if str(r).strip()]
        if not refs or self_id in refs:
            return None
        refs_all.extend(refs)
    out: list[str] = []
    for r in refs_all:
        if r not in out:
            out.append(r)
    return out


def cohesion_check(unit: dict, siblings: list[dict]) -> list[str]:
    """判定一个待拆单元是否功能内聚（修订版 §5.1 判据）。纯函数。

    Args:
      unit: 待判单元，必备键 {name, goal, contract_key, acceptance,
        write_set, irreducible_reason}（缺键按空值判，fail-closed）。
      siblings: 兄弟单元列表，元素形状与 unit 相同；非 dict 元素忽略。

    Returns:
      违规串列表（**稳定带码**，供测试与 round2 骨架闸消费），
      空列表 = 相容。同一违规可多条（每个相交兄弟一条）。

    违规码表（B2 任务书 §3 U2 逐字，稳定供测试）：
      missing.contract_key        contract_key 为空/None（插座不电线）
      missing.acceptance          acceptance 空列表/全空串
      missing.irreducible_reason  irreducible_reason 空串/None
      write_set.empty             write_set 归一后为空
      write_set.sibling_overlap   与某兄弟写集相交（交集元素列进串里）
      write_set.path_escape       写集含绝对路径/含 .. 的越界项（自身与
                                  兄弟写集都查，offending 项列进串里；
                                  plan_check.py:805-813 同款口径）
      wire.single_file_no_contract  有效写集≤1 文件 ∧ 无对外 key ∧ 无独立验收
      wire.half_function          acceptance 每条 {cmd, refs} 的 refs 非空
                                  且都不含自己（形状约定见模块头；纯字符串
                                  项跳过此判定）

    电线反例是**复合诊断**：wire.* 与 missing.* 会同时出现（check_plan
    同款风格——把每个问题都列出来，不互相掩盖）。wire.single_file_no_contract
    的前提（无 key ∧ 无验收）本身就意味着两个 missing.*，叠加是信息不是噪音。
    """
    u = unit if isinstance(unit, dict) else {}
    probs: list[str] = []
    contract_key = str(u.get("contract_key") or "").strip()
    acc = _acc_items(u.get("acceptance"))
    ws = _write_set(u.get("write_set"))
    reason = str(u.get("irreducible_reason") or "").strip()

    if not contract_key:
        probs.append("missing.contract_key: 缺对外契约键"
                     "（插座不电线：没有对外消费者就不许拆）")
    if _acc_blank(acc):
        probs.append("missing.acceptance: 缺独立验收"
                     "（验收为空或全为空串，产出无法核对）")
    if not reason:
        probs.append("missing.irreducible_reason: 缺不可再分理由"
                     "（说不出为什么不能再拆，就可能是多拆了一刀）")
    if not ws:
        probs.append("write_set.empty: 写集为空（没有产出物，无法验证）")

    # 路径边界（D5 兜底）：自身写集与兄弟写集都要查。越界项的归一形状
    # 与仓库内路径不等（norm_rel 不解析 ".."、剥 "/"），留着它就等于给
    # 相交判定留一个变形绕过的口子——先按 plan_check.py:805-813 同款
    # 口径拦下，再谈相交。
    esc = _escaped_items(u.get("write_set"))
    if esc:
        probs.append("write_set.path_escape: 写集含越界路径"
                     "（绝对路径/含 ..，plan_check.py:805-813 同款口径）："
                     + "、".join(esc))
    for sname, sesc in _sibling_escapes(siblings or []):
        probs.append("write_set.path_escape: 兄弟单元 " + sname +
                     " 的写集含越界路径（绝对路径/含 ..）："
                     + "、".join(sesc))

    for sname, common in _sibling_overlaps(ws, siblings or []):
        probs.append(
            "write_set.sibling_overlap: 与兄弟单元 " + sname +
            " 的写集相交：" + "、".join(common) +
            "（并行改同一文件，合并必冲突）")

    if len(ws) <= 1 and not contract_key and _acc_blank(acc):
        probs.append("wire.single_file_no_contract: 单根电线"
                     "（单文件、无对外 key、无独立验收——"
                     "只是一段电线，不是有对外插孔的插座）")

    hf = _half_function_refs(u, acc)
    if hf:
        probs.append(
            "wire.half_function: 半个函数（acceptance 共 "
            + str(len(acc)) + " 条、全部引用他人产物：" +
            "、".join(hf) + "，没有一条验证自身交付）")
    return probs


#: complexity_scale 的天花板。**天花板不是目标**——见函数 docstring。
_FANOUT_CAP = 16
_DEPTH_CAP = 4


def complexity_scale(goal: str, facts: dict) -> dict:
    """按事实底座给"该拆多大"的标度建议。纯启发式，零 IO、零 token。

    Args:
      goal: 主目标原文。**预留参数**——B2 任务书 §3 U2 签名逐字要求，
        round2 编排层按此组装；当前启发式只吃 facts，goal 不参与计算
        （诚实标注而不是假装用了它）。
      facts: {requirements: int, artifacts: int, deps_depth: int,
        external_integrations: int}——缺键按 0，非法值按 0。

    Returns:
      {"fanout_hint": 1..16, "depth_hint": 1..4, "reason": str}
        fanout_hint = clamp(1 + artifacts//2 + requirements//3, 1, 16)
        depth_hint  = clamp(1 + deps_depth//3 + external_integrations//4, 1, 4)
        reason      一句话中文说明各因子贡献（确定性，含天花板声明）。

    16/4 是**天花板不是目标**（§5.1）：hint 只说"最多拆到这么大"，
    能单单元完成就不拆——每拆一刀都是一道交接成本。全零 facts →
    {1, 1}：一个需求、零工件的活儿就该一个单元干完。
    """
    f = facts if isinstance(facts, dict) else {}
    req = _as_int(f.get("requirements"))
    art = _as_int(f.get("artifacts"))
    dep = _as_int(f.get("deps_depth"))
    ext = _as_int(f.get("external_integrations"))
    fanout = max(1, min(_FANOUT_CAP, 1 + art // 2 + req // 3))
    depth = max(1, min(_DEPTH_CAP, 1 + dep // 3 + ext // 4))
    reason = (
        f"需求 {req} 条（每 3 条 +1）与工件 {art} 个（每 2 个 +1）"
        f"给出并行度建议 {fanout}；依赖深度 {dep} 层（每 3 层 +1）"
        f"与外部集成 {ext} 项（每 4 项 +1）给出嵌套深度建议 {depth}；"
        f"{_FANOUT_CAP}/{_DEPTH_CAP} 是天花板不是目标——"
        "能单单元完成就不拆，每拆一刀都是一道交接成本")
    return {"fanout_hint": fanout, "depth_hint": depth, "reason": reason}


#: goal 分词：按空格与中英标点切（\W 含全部中英标点，不含中文汉字——
#: 汉字是 \w）。下划线同算分隔符。
_TOKEN_SPLIT = re.compile(r"[\s\W_]+", re.UNICODE)


def skill_first(goal: str, skill_index: list[dict]) -> dict | None:
    """技能优先：目标词与技能关键词的交集覆盖达到阈值 → 建议复用技能。

    **软信号，不拦门**（B0a R9：recall_fts 不存在；技能检索在
    planning.py:112-150 只是给规划者的参考材料）。命中返回
    {"skill": name, "path": path, "suggest": "no_split"}——"no_split" 是
    对分解闸的**建议**：这活儿有现成技能，先试复用再谈拆分。不命中 None。

    判定（确定性）：
      - goal 按空格与中英标点切词；与 keywords 做**全等交集**，大小写
        不敏感，不做子串匹配——因此关键词须是单词（不含空格/标点），
        中文关键词须在原文里以空格/标点成词；
      - 覆盖 ≥2 个关键词，或覆盖 1 个长度 ≥4 字的关键词 → 命中；
      - skill_index 按原顺序扫描，返回**首个**命中条目（同分不抖动）；
      - 非法条目（非 dict）跳过，不抛。
    """
    words = {w.lower() for w in _TOKEN_SPLIT.split(str(goal or "")) if w}
    for entry in (skill_index or []):
        if not isinstance(entry, dict):
            continue
        kws = [str(k).strip() for k in (entry.get("keywords") or [])
               if str(k).strip()]
        hits = [k for k in kws if k.lower() in words]
        covered = {k.lower() for k in hits}
        if len(covered) >= 2 or any(len(k) >= 4 for k in hits):
            return {"skill": str(entry.get("name") or ""),
                    "path": str(entry.get("path") or ""),
                    "suggest": "no_split"}
    return None


#: 电线反例清单。**与判定共用**：tests/test-decompose.py 逐条把反例捏成
#: unit 喂给 cohesion_check，断言对应违规码真的拦下来——清单与判定
#: 漂移时测试先红。每条以（违规码）收尾，测试据此核对码表覆盖。
_WIRE_EXAMPLES = (
    "单根电线：单元只写一个文件、无对外 contract_key、无独立 acceptance"
    "——只是两点之间的一段电线，不是有对外插孔的插座"
    "（wire.single_file_no_contract）",
    "半个函数：acceptance 每一条都是 {cmd, refs:[他人单元]} 形状、refs 非空"
    "且不含自己，全部引用他人产物，没有一条验证自身交付"
    "（wire.half_function）",
    "无独立验收碎片：acceptance 为空或全为空串，产出无法核对，"
    "拆出来也没法判它完成没完成（missing.acceptance）",
    "与他人写集重叠的碎片：write_set 与兄弟单元相交——并行改同一文件，"
    "合并必冲突（write_set.sibling_overlap）",
)


def wire_examples() -> list[str]:
    """电线反例清单（修订版 §5.1"插座不电线"的四种死法）。

    文档化与测试共用：每条描述一种"拆出来的东西根本不是单元"的形状，
    括号里是对应违规码。返回**新列表**——调用方随便改，不影响下次调用
    （纯函数无隐藏状态）。
    """
    return list(_WIRE_EXAMPLES)
