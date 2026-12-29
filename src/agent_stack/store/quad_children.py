"""Quad store 的子 Unit 事务创建子域 mixin（由 `store/quad.py` 组合）。"""
from __future__ import annotations

from agent_stack.contracts.unit import ControlState, QuadPhase, QuadUnit
from agent_stack.ports.state import fsync_dir
from agent_stack.store.topic import now


def _lca_existing(existing_by_id: dict[str, QuadUnit], parent_id: str,
                  left_id: str, right_id: str) -> str:
    def _chain(start: str) -> list[str]:
        out: list[str] = []
        seen_chain: set[str] = set()
        cur = start
        while cur and cur not in seen_chain:
            seen_chain.add(cur)
            out.append(cur)
            node = existing_by_id.get(cur)
            cur = node.parent_id if node is not None else None
        return out

    left_chain, right_chain = _chain(left_id), _chain(right_id)
    common = set(left_chain) & set(right_chain)
    if not common:
        return parent_id
    return max(common, key=lambda uid: (
        len(left_chain) - left_chain.index(uid)
        if uid in left_chain else 0,
        -len(existing_by_id.get(uid).children_ids or [])
        if existing_by_id.get(uid) else 0))


def _validate_wait_graph(graph: dict[str, list[str]]) -> None:
    visiting, visited = set(), set()

    def visit(uid: str) -> None:
        if uid in visiting:
            raise ValueError(f"子 Unit 等待环：{uid}")
        if uid in visited:
            return
        visiting.add(uid)
        for dep in graph.get(uid, []):
            visit(dep)
        visiting.remove(uid)
        visited.add(uid)

    for uid in graph:
        visit(uid)


#: 只属于本层 Unit 的 inherit_context 键：创建子 Unit 时不继承，
#: 本层值由 finalize_contracts / constraints 显式注入。
_LAYER_LOCAL_CONTEXT_KEYS = frozenset({
    "sibling_contracts", "contracts_ref", "contract_version",
    "export_promises", "export_deps", "ready_exports",
    "child_deliverables", "child_deliverables_ref",
    "child_deliverables_count", "partial_delivery",
    "partial_delivery_resolved", "delegation", "last_delegation",
    "delegation_waves", "lca_contracts", "lca_contracts_ref",
    "parent_brief", "child_contract", "decision_answers",
    "vague_refunds",
})


class QuadChildrenMixin:
    def _prepare_child_specs(self, specs: list):
        prepared = []
        seen = set()
        names = set()
        name_to_id = {}
        for raw in specs:
            if not isinstance(raw, dict) or not str(raw.get("goal") or "").strip():
                raise ValueError(f"子 Unit 规格缺 goal：{raw!r}")
            uid = str(raw.get("unit_id") or "").strip()
            if not uid:
                from uuid import uuid4
                uid = uuid4().hex
            self._safe_id(uid)
            if uid in seen:
                raise ValueError(f"子 Unit id 重复：{uid}")
            seen.add(uid)
            name = str(raw.get("name") or uid).strip()
            if not name or name in names:
                raise ValueError(f"子 Unit 名称为空或重复：{name!r}")
            names.add(name)
            name_to_id[name] = uid
            prepared.append((uid, name, raw))
        return prepared, seen, names, name_to_id

    def _child_ancestors(self, parent: QuadUnit) -> set[str]:
        # 祖先集合：子 Unit 依赖祖先会形成"父等子、子等父"的等待环。
        ancestors: set[str] = set()
        cursor = parent
        while cursor.parent_id:
            ancestors.add(cursor.parent_id)
            cursor = self.load(cursor.parent_id)
        return ancestors

    def _existing_dependency_graph(self, existing_units: list[QuadUnit],
                                   existing: set[str]) -> dict[str, list[str]]:
        # 全局依赖图：既有 Unit + 本批新子节点。跨父级依赖只允许指向
        # 已存在的 Unit；未知 ID 仍然 fail-closed（不能依赖未来节点）。
        graph = {row.unit_id: list(row.depends_on or [])
                 for row in existing_units}
        missing_existing = {row.unit_id: [d for d in (row.depends_on or [])
                                          if d not in existing]
                            for row in existing_units}
        broken = {k: v for k, v in missing_existing.items() if v}
        if broken:
            raise ValueError(f"既有 Unit 依赖缺失：{broken}")
        missing_children = {
            row.unit_id: [c for c in (row.children_ids or [])
                          if c not in existing]
            for row in existing_units}
        broken_children = {k: v for k, v in missing_children.items() if v}
        if broken_children:
            raise ValueError(f"既有 Unit 子节点缺失：{broken_children}")
        return graph

    def _validate_child_dependencies(self, uid: str, deps: list[str], *,
                                     parent: QuadUnit, ancestors: set[str],
                                     seen: set[str], existing: set[str]) -> None:
        unknown = [d for d in deps if d not in seen and d not in existing]
        if unknown:
            raise ValueError(f"子 Unit 依赖不存在：{unknown}")
        if uid in deps or len(deps) != len(set(deps)):
            raise ValueError(f"子 Unit 自依赖或重复依赖：{uid}")
        for dep in deps:
            if dep == parent.unit_id or dep in ancestors:
                raise ValueError(
                    f"子 Unit 不能依赖祖先（会形成等待环）：{dep}")
            if dep in existing:
                row = self.load(dep)
                if row.control_state == ControlState.RETIRED.value:
                    raise ValueError(f"子 Unit 不能依赖已退役 Unit：{dep}")
                if row.phase == QuadPhase.FAILED.value:
                    raise ValueError(f"子 Unit 不能依赖失败 Unit：{dep}")

    def _child_context(self, parent: QuadUnit, raw: dict, uid: str,
                       deps: list[str], existing: set[str],
                       existing_by_id: dict[str, QuadUnit],
                       lca_contracts: dict[str, list[dict]]) -> dict:
        # LCA 依赖上浮：跨分支 depends_on 统一在最近公共祖先 contracts/ 注册契约。
        from agent_stack.contracts import ag_contract as AGC
        # 层级状态不下沉：父级自己的 sibling/export/child_deliverables/
        # partial/delegation 等是上一层的状态，整包复制会让子 Unit
        # 带着父与叔辈的契约、甚至把父级 export_promises 当成自己的
        # 承诺误发布。本层字段由 finalize_contracts / constraints
        # 显式注入；parent_brief/child_contract 同理只认本子声明。
        inherited = {k: v for k, v in dict(
            parent.inherit_context or {}).items()
            if k not in _LAYER_LOCAL_CONTEXT_KEYS}
        context = {
            **inherited,
            **dict(raw.get("constraints") or {}),
            "root_goal": str((parent.inherit_context or {}).get("root_goal")
                             or parent.goal),
            "parent_goal": parent.goal,
        }
        cross_contracts = []
        for dep in deps:
            if dep not in existing:
                continue
            lca = _lca_existing(existing_by_id, parent.unit_id,
                                parent.unit_id, dep)
            if lca == parent.unit_id:
                continue
            iface = f"lca:{dep}->{uid}"
            contract = {
                "provider_id": dep, "consumer_id": uid,
                "interface_name": iface, "version": "1",
                "kind": "lca_dependency",
                "key": AGC.contract_key(dep, uid, iface),
            }
            cross_contracts.append(contract)
            lca_contracts.setdefault(lca, []).append(contract)
        if cross_contracts:
            context["lca_contracts"] = cross_contracts
            context["lca_contracts_ref"] = (
                f"node:{_lca_existing(existing_by_id, parent.unit_id, parent.unit_id, cross_contracts[0]['provider_id'])}"
                "/contracts/current.json")
        return context

    def _build_child_units(self, parent: QuadUnit, prepared: list,
                           name_to_id: dict[str, str], seen: set[str],
                           existing: set[str], existing_units: list[QuadUnit],
                           graph: dict[str, list[str]], *,
                           base_seq: int, ancestors: set[str]):
        from agent_stack.contracts.unit_spec import normalize_spec
        existing_by_id = {row.unit_id: row for row in existing_units}
        existing_by_id[parent.unit_id] = parent
        lca_contracts: dict[str, list[dict]] = {}
        made: list[QuadUnit] = []
        # Validate the entire sibling DAG before writing any child row.
        for seq, (uid, name, raw) in enumerate(prepared, 1):
            raw_deps = raw.get("depends_on") or []
            if not isinstance(raw_deps, list):
                raise ValueError(f"子 Unit 依赖必须是列表：{name}")
            deps = [name_to_id.get(str(d), str(d)) for d in raw_deps]
            self._validate_child_dependencies(
                uid, deps, parent=parent, ancestors=ancestors,
                seen=seen, existing=existing)
            graph[uid] = deps
            context = self._child_context(
                parent, raw, uid, deps, existing, existing_by_id,
                lca_contracts)
            # 子 Unit 自己的字段优先于继承 context：反过来会让
            # 父级 inherit_context 里的 child_contract/kind 等
            # 盖掉本子的声明，spec 记成父级的职责。
            spec_source = {**context, **raw}
            rec = QuadUnit(
                unit_id=uid, topic_id=self.topic, parent_id=parent.unit_id,
                goal=str(raw["goal"]), phase=QuadPhase.INIT.value,
                inherit_context=context, depends_on=deps,
                session_affinity=str(raw.get("session_affinity") or ""),
                created_seq=base_seq + seq,
                spec=normalize_spec(spec_source, goal=str(raw["goal"])),
            )
            made.append(rec)
        return made, lca_contracts

    def _persist_children_locked(self, parent_id: str, made: list[QuadUnit],
                                 append: bool, *,
                                 lca_contracts: dict | None = None) -> None:
        marker = self.root / ".children-transaction.json"
        self._atomic(marker, {"parent_id": parent_id,
                              "child_ids": [u.unit_id for u in made],
                              "lca_contracts": lca_contracts or {}})
        try:
            for rec in made:
                if self._path(rec.unit_id).exists():
                    raise ValueError(f"子 Unit id 已存在：{rec.unit_id}")
                self._write(rec)
            latest = self.load(parent_id)
            if latest.children_ids and not append:
                raise RuntimeError("父 Unit 已被另一事务创建子节点")
            d = latest.to_dict()
            d["children_ids"] = [
                *(latest.children_ids or []),
                *[u.unit_id for u in made],
            ]
            d["rev"] = latest.rev + 1
            self._write(QuadUnit.from_dict(d))
        except Exception:
            self._recover_children_transaction_locked()
            raise
        # 契约合并与子节点创建同属一个事务：失败时 marker 保留，下一次
        # 恢复（list/load/下一次 create）按 marker 幂等重放合并。
        self._merge_lca_contracts(lca_contracts or {})
        marker.unlink(missing_ok=True)
        fsync_dir(self.root)

    def _merge_lca_contracts(self,
                             lca_contracts: dict[str, list[dict]]) -> None:
        # 写入 LCA contracts/（与子节点创建同一事务成功后落地，原子覆盖）。
        for lca_id, contracts in lca_contracts.items():
            base = self.contracts_dir(lca_id)
            bundle = self._read(base / "current.json")
            if not isinstance(bundle, dict) or not isinstance(
                    bundle.get("contracts"), list):
                bundle = {"version": 1, "parent_id": lca_id,
                          "contracts": [], "exports": [], "updated_at": now()}
            rows = [dict(x) for x in bundle["contracts"]]
            existing_triples = {
                (str(c.get("provider_id") or ""), str(c.get("consumer_id") or ""),
                 str(c.get("interface_name") or ""))
                for c in rows if isinstance(c, dict)}
            added = 0
            for contract in contracts:
                triple = (contract["provider_id"], contract["consumer_id"],
                          contract["interface_name"])
                if triple not in existing_triples:
                    rows.append(contract)
                    existing_triples.add(triple)
                    added += 1
            if added:
                version = int(bundle.get("version") or 1)
                bundle.update({"contracts": rows, "updated_at": now()})
                self._atomic(base / "versions" / f"interface-v{version}.json",
                             bundle)
                self._atomic(base / "current.json", bundle)

    def create_children(self, parent_id: str, specs: list[dict],
                        *, max_units: int = 0,
                        append: bool = False) -> list[QuadUnit]:
        """创建子 Unit。

        默认保持历史幂等语义：父级已有子节点时返回既有子树，供崩溃恢复。
        ``append=True`` 是执行期动态委派的新波次：保留旧子节点并追加新
        子节点，仍在同一事务/等待环校验内完成。
        """
        parent_id = self._safe_id(parent_id)
        if not isinstance(specs, list) or not specs:
            raise ValueError("子 Unit 列表必须是非空数组")
        prepared, seen, names, name_to_id = self._prepare_child_specs(specs)
        with self._locked():
            self._recover_children_transaction_locked()
            parent = self.load(parent_id)
            if parent.control_state != ControlState.RUNNING.value:
                raise RuntimeError(f"父 Unit 已被干预封锁，不能创建子节点：{parent_id}")
            if parent.children_ids and not append:
                return [self.load(x) for x in parent.children_ids]
            existing_units = self._list_unlocked()
            existing = {row.unit_id for row in existing_units}
            name_collisions = sorted(names & existing)
            if name_collisions:
                raise ValueError(f"子 Unit 名称与已有 Unit ID 冲突：{name_collisions[:6]}")
            collisions = sorted(seen & existing)
            if collisions:
                raise ValueError(f"子 Unit id 已存在：{collisions[:6]}")
            if max_units and len(existing_units) + len(prepared) > int(max_units):
                raise ValueError("Quad Unit 总数超过 max_total_units")
            base_seq = len(existing_units)
            ancestors = self._child_ancestors(parent)
            graph = self._existing_dependency_graph(existing_units, existing)
            made, lca_contracts = self._build_child_units(
                parent, prepared, name_to_id, seen, existing, existing_units,
                graph, base_seq=base_seq, ancestors=ancestors)
            # 父等子也是等待边：把既有 children_ids 与新父边并入同一张图，
            # 才能抓到「父等子、子等叔、叔等父」这类隐式死锁。
            for row in existing_units:
                for child in row.children_ids:
                    if child in existing:
                        graph.setdefault(row.unit_id, []).append(child)
            graph.setdefault(parent.unit_id, []).extend(u.unit_id for u in made)
            _validate_wait_graph(graph)
            self._persist_children_locked(parent_id, made, append,
                                          lca_contracts=lca_contracts)
            fsync_dir(self.root)
        return made
