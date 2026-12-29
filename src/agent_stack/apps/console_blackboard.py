"""控制台黑板观测快照（自 apps/console.py 拆出）。

只读观测，绝不实例化 flow.blackboard.Blackboard；缺什么报什么、损坏如实报，
不写 0 冒充成功。保持 console.blackboard_state 的公开导出不变。
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

from agent_stack.store.jsonio import read_json
from agent_stack.store.topic import TopicStore


def _bb_key_label(canon: str) -> str:
    label = canon
    try:
        parsed = json.loads(canon)
        if isinstance(parsed, dict):
            label = ":".join(str(parsed.get(k) or "?")
                             for k in ("provider_id", "consumer_id",
                                       "interface_name"))
    except ValueError:  # noqa: swallow（不是 JSON 就原样展示 canon）
        pass
    return label


def _bb_key_versions(kd_dir: Path) -> list[int]:
    return sorted(
        (int(m.group(1)) for f in kd_dir.glob("v*.json")
         for m in [re.match(r"v(\d+)\.json$", f.name)] if m),
        reverse=True)


def _bb_contract_keys(contract_dir: Path, idx_keys: dict, rj) -> list[dict]:
    # key 目录 = sha256(canon)[:12]，目录内 key.txt 存 canonical JSON。
    # 直接枚举目录读明文，再回索引查 current/rev_count——不自己算哈希，
    # 目录名规则若在 B1 内部演化，这里只是少显示几条，不会说错。
    keys: list[dict] = []
    if contract_dir.is_dir():
        for kd_dir in sorted(contract_dir.iterdir()):
            if not kd_dir.is_dir() or kd_dir.name in ("intents",):
                continue
            canon = ""
            try:
                canon = (kd_dir / "key.txt").read_text(encoding="utf-8").strip()
            except OSError:  # noqa: swallow（key.txt 缺失只影响这一条的展示）
                pass
            label = _bb_key_label(canon)
            e = idx_keys.get(canon) if canon else {}
            e = e if isinstance(e, dict) else {}
            versions = _bb_key_versions(kd_dir)
            keys.append({"label": label[:120], "kd": kd_dir.name,
                         "current": e.get("current"),
                         "rev_count": e.get("rev_count"),
                         "versions": versions[:6]})
        if not keys and idx_keys:
            # 有索引没目录：把索引原样列出来（B1 中间态也该看得见）
            keys = [{"label": str(c)[:120], "kd": "", "current":
                     (v.get("current") if isinstance(v, dict) else None),
                     "rev_count": (v.get("rev_count") if isinstance(v, dict) else None),
                     "versions": []} for c, v in sorted(idx_keys.items())]
    return keys


def _bb_intents(contract_dir: Path, rj) -> dict:
    # intents：prepared / committed 计数（WAL 观测，不判定有效性）
    intents = {"prepared": 0, "committed": 0, "other": 0, "files": 0}
    intents_dir = contract_dir / "intents"
    paths = sorted(intents_dir.glob("*.json")) if intents_dir.is_dir() else []
    for p in paths:
        intents["files"] += 1
        it = rj(p)
        st = str((it or {}).get("status") or "")
        if st in ("prepared", "committed"):
            intents[st] += 1
        elif st:
            intents["other"] += 1
    return intents


def _bb_count_dir(p: Path, pat: str = "*") -> int:
    try:
        return sum(1 for _ in p.glob(pat))
    except OSError:  # noqa: swallow（目录读不到按 0 计：观测层不猜测原因）
        return 0


def _bb_assets(root: Path, rj) -> tuple[dict, str]:
    """周边资产计数：proposals / digest / research / progress / manifest。"""
    assets = {
        "proposals": _bb_count_dir(root / "proposals", "*.json"),
        "digests": _bb_count_dir(root / "digest", "*.md"),
        "research_units": _bb_count_dir(root / "research"),
        "progress": _bb_count_dir(root / "progress", "*.json"),
        # B2 起容器路径接真活（D2 扳闸）：派工信封与交付包是单元 I/O 的
        # 账面——观测存在与数量，不判定内容（fail-closed 是 blackboard
        # 读侧自己的语义）。
        "dispatches": _bb_count_dir(root / "dispatches", "*.json"),
        "deliveries": _bb_count_dir(root / "deliveries", "*.json"),
    }
    man_p = root / "manifest.json"
    man = rj(man_p)
    err = ""
    if man_p.exists() and man is None:
        err = "manifest.json 读不到或损坏"
    if isinstance(man, dict):
        arts = man.get("artifacts") or man.get("items") or []
        assets["manifest_artifacts"] = len(arts) if isinstance(arts, list) else 0
    return assets, err


def blackboard_state(store: TopicStore, name: str) -> dict:
    """topic 黑板/契约库的**只读观测**快照（B1 落地后才有内容）。

    绝不实例化 flow.blackboard.Blackboard——它的构造器会建目录、持锁，
    看一眼不能留下副作用。这里只用自己的文件读取：缺什么就报什么未
    启用；某个文件结构看不懂就跳过那一项（观测层不裁决数据对错，
    fail-closed 是黑板读侧自己的语义，不该由控制台复制一份）。
    """
    root = store.dir(name) / "blackboard"
    # 形状恒定：enabled=false 时其余键也给出（None/0），前端不用试探键。
    out: dict = {"topic": name, "enabled": root.is_dir(),
                 "contract": None, "intents": {"prepared": 0, "committed": 0,
                                               "other": 0, "files": 0},
                 "assets": {}, "at": time.strftime("%Y-%m-%d %H:%M:%S")}
    if not out["enabled"]:
        return out

    def rj(p: Path):
        try:
            return read_json(p)
        except Exception:  # noqa: swallow（单个文件坏了只少一项观测，快照其余部分照常）
            return None

    contract_dir = root / "contract"
    idx_p = contract_dir / "index.json"
    idx = rj(idx_p)
    # 损坏≠没有：index.json 存在但读不出来，必须如实报"读不到/损坏"，
    # 而不是让它伪装成"还没有契约 key"——那会把问题藏进一个好看的零。
    if idx_p.exists() and idx is None:
        out["contract_error"] = "contract/index.json 读不到或损坏"
    idx_keys = (idx.get("keys") or {}) if isinstance(idx, dict) else {}
    keys = _bb_contract_keys(contract_dir, idx_keys, rj)
    out["contract"] = {"epoch": idx.get("epoch") if isinstance(idx, dict) else None,
                       "key_count": len(idx_keys) or len(keys), "keys": keys[:60]}
    out["intents"] = _bb_intents(contract_dir, rj)
    assets, assets_err = _bb_assets(root, rj)
    if assets_err:
        out["assets_error"] = assets_err
    out["assets"] = assets
    return out
