# agent-stack 第一性原理与设计巧思分析

> 分析对象：`<repo-root>`（agent-stack v6.85.0）
> 分析日期：2026-12-26
> 方法：先定义根本问题与不可再分的基本事实，再从基本事实推导必然设计，最后用代码逐项验证并诚实列出代价
> 结论先行：这套系统不是"多智能体角色扮演"，而是**在不可靠模型与不可靠运行环境之间，用确定性程序把"工作产出"收敛成"可审计交付"的转换器**。它几乎所有关键设计都能从三条基本事实推导出来：交付可信度只能来自可验证事实；模型能干活但不能掌权；运行环境会掉电、并发、崩溃且持续演化。

## 1. 根本问题与基本事实

### 根本问题

> 一个**不可靠、可替换、上下文受限**的模型群体，要在**掉电、并发、崩溃、多平台、长期演化**的运行环境里，可靠、可审计地交付复杂任务成果。

### 三条基本事实

#### 事实①（本体论）：可信度只能来自可验证事实

交付是否成立，不由"模型说完成了"决定，而由**产物真实存在（sha256/bytes 与磁盘一致）、验收命令退出码、状态转移合法、证据可追溯**决定。自然语言报告只是待核对的声明。

- **它推翻了什么表面答案**："把汇总报告写漂亮 / 让模型自查一遍 / 相信角色分工"——这些都无法区分"真的做了"和"说做了"。
- **代码证据**：`flow/delivery_standard.py` 模块 docstring 三条件；`flow/quad_runner.py` 客观 verify 失败不买模型检查者；`store/quad.py` rev CAS；`store/delivery_outbox.py` 幂等键。

#### 事实②（认知论）：模型能干活，但不能掌权

LLM 擅长局部推理、生成、评审，但不具备可靠的一致性保证、权限边界意识与长期记忆；让生产者兼任审查者、让模型自己改关键路径，必然出现"自证正确"与"越权改写"。

- **它推翻了什么表面答案**："给模型更多角色/更详细的 prompt 就能可靠"——prompt 是建议不是约束；"让执行者自己检查"——生产与判断不分离等于没有检查。
- **代码证据**：`flow/quad_runner.py::_dispatch_checker` 由控制面调用、跨家族盲审、`family_degraded` 显式降级；`config/frozen.json` + `flow/workspace.py::frozen_hit`；`flow/quad_delegation.py` 默认 solo、拆分需证明收益。

#### 事实③（工程论）：运行环境与代码库会持续演化，约束必须机器可验证

掉电、并发写、进程崩溃、多平台差异、模型/后端更换、十天里五万行的合并——任何"只靠文档/自觉"的约束都会腐烂。因此：写入必须原子、状态必须可恢复、依赖方向必须 AST 锁死、文档与 CLI 必须一致性检查、关键路径必须冻结。

- **它推翻了什么表面答案**："写清楚规范大家就会遵守"——规范会漂移；"测试全绿就安全"——本地跳过 Linux-only 会制造假绿；"兼容旧引擎更稳"——多一条执行路径就多一套要维护的闸门。
- **代码证据**：`ports/state.py` 原子写 + `fsync_dir`；`scripts/arch-map.py --check` + `tests/test-architecture.py`（40/40）；`ops/docscheck.py`；`scripts/lint.py`；`tests/run-local.py` 跳过必须打印原因。

### 事实④（信息论/上下文）：模型注意力有限，上下文必须按预算分层

全量塞入文件与历史会挤爆窗口并稀释注意力；正确的做法是**确定性证据包 + 三层递进 + 只读可寻址 + 审计逃生舱**。

- **它推翻了什么表面答案**："上下文越长越好 / 把整个仓库贴给规划者"——噪声淹没信号，且不可复现。
- **代码证据**：`flow/planner_evidence.py::evidence_pack`（只给索引/测试/兄弟决策/失败史，不给文件正文）；`flow/context_budget.py`（`WINDOW_RATIO=0.15`、`TIER1_MAX_CHARS=2048`、Tier3 只读可寻址）。

## 2. 从基本事实推导必然设计

| 基本事实 | 推导 | 必然设计 | 代码证据 |
| --- | --- | --- | --- |
| ① 可信度来自可验证事实 | 自述不可信 → 必须插入确定性裁决层 | 交付评分卡（产物 sha256/四节报告/验收信号；判不了写 `not_evaluated`） | `flow/delivery_standard.py::evaluate`(383) |
| ① | 模型审查可能被绕过/同谋 → 必须有独立审查与家族隔离 | 控制面派检查者 + 跨家族盲审 + `family_degraded` 抬阈值 | `flow/quad_runner.py:1105/1223-1252` |
| ① | 同一交付可能重复/并发投递 → 必须有幂等与租约 | 回执箱幂等键 + 租约 token（`hmac.compare_digest` + `until_ts`） | `store/delivery_outbox.py:263/496/541` |
| ② 模型不能掌权 | 模型不能改安全关键路径 → 必须有不可越过的清单 | `config/frozen.json`（46 条）+ 提交/合并前 `frozen_hit` | `config/frozen.json`、`flow/workspace.py:1242` |
| ② | 生产者不能自审 → 审查必须由控制面发起、状态转移必须程序执行 | `_check`/`_dispatch_checker` 控制面调用；`ALLOWED_TRANSITIONS` + `transition` 程序落权 | `flow/quad_runner.py:1201`、`contracts/unit.py:39`、`store/quad.py:287` |
| ② | 模型会不可用/配置会写坏 → 失败必须显式、不能静默换人 | 壳 `schema_version` 高于当前直接拒绝；无 fallback 点名报错；降级记 `meta.degraded`/`tried` | `agents/shell.py:34/146` |
| ③ 环境不可靠 | 掉电/并发/崩溃会写坏账 → 写入必须原子、可回滚 | `mkstemp→fsync→replace→fsync_dir`；批量 CAS 预构造 + 逆序补偿；锁内读改写 | `ports/state.py:108/146/179`、`store/quad.py:632`、`store/jsonio.py` |
| ③ | 约束会腐烂 → 约束必须变成可执行闸门 | AST 分层锁、lint、docscheck、hygiene、privacy-scan、entrypoint-check、CI 矩阵 | `scripts/arch-map.py`、`tests/test-architecture.py`、`ops/*` |
| ③ | 多路径维护成本指数增长 → 必须收敛执行路径 | 删除 legacy unit 引擎/pipeline/shim，Quad 唯一引擎，legacy 明确拒绝 | `6c4954f`、`docs/DELETION_PLAN_ZH.md` |
| ④ 上下文受限 | 规划不能塞全文 → 证据包必须确定、有界、可复现 | `evidence_pack(workspace, siblings, failures)` + 只读调查 ≤2 轮 | `flow/planner_evidence.py:266`、`flow/planner_investigation.py` |
| ④ | 父级上下文有硬上限 → 分层递进 + 按窗口动态预算 | Tier1 常驻摘要 2048 字符 / Tier2 相关推荐 / Tier3 只读可寻址；`min(window*0.15, soft_cap)` | `flow/context_budget.py:1-45` |

## 3. 代码巧思全景（按层）

### 3.1 存储 / 持久化层

@@card 巧思 1：原子写 + 目录刷盘 + 路径越界拒绝 | ports/state.py | green
```python
def _resolve(self, name: str) -> Path:
    p = (self.root / name).resolve()
    if not p.is_relative_to(self.root.resolve()):
        raise ValueError(f"状态路径越出根目录：{name!r}")
    return p

# write(): 先序列化再 mkstemp → fsync → os.replace → fsync_dir
payload = json.dumps(data, ensure_ascii=False, indent=1)
fd, tmp_name = tempfile.mkstemp(dir=str(p.parent), prefix=p.name + ".", suffix=".tmp")
with os.fdopen(fd, "w", encoding="utf-8") as f:
    f.write(payload); f.flush(); os.fsync(f.fileno())
os.replace(tmp, p); tmp = None; fsync_dir(p.parent)
```
做什么：状态写入要么完整成功要么保持旧版本；坏数据不产生孤儿 tmp；路径不能逃出状态根；rename 之后连父目录项一起刷盘。
@@why 服务于事实③：掉电/并发/路径注入是运行环境的固有属性。没有 fsync_dir，`os.replace` 后断电可能"文件内容新、目录项旧"；没有 `_resolve` 校验，损坏的 name 可读写任意路径。它把"写坏了"从概率事件变成不可能事件。
@@end

@@card 巧思 2：批量 CAS 预构造 + 逆序补偿回滚 | store/quad.py::_cas_many | green
```python
# 所有构造/序列化在任何写入之前完成：坏数据零副作用。
prepared = []
for uid, rec in recs.items():
    ...
    stamped = SERDE.stamp_record(UNIT_RECORD, fresh.to_dict(), where=str(path))
    new = (json.dumps(stamped, ensure_ascii=False, sort_keys=True, indent=2)
           + "\n").encode("utf-8")
    prepared.append((path, old, new, fresh))
committed = []
try:
    for path, old, new, _fresh in prepared:
        self._atomic_raw(path, new); committed.append((path, old))
except Exception:
    for path, old in reversed(committed):
        ...  # 回滚已写文件；回滚失败抛 RuntimeError 明示可能不一致
    raise
```
做什么：一个 Unit 闭包（父子/兄弟）要么全体 rev 前进，要么全体不变；任一写入失败按逆序恢复旧字节，并区分"回滚成功"与"回滚失败需人工检查"。
@@why 服务于事实①+③：多步推进同一闭包时，"部分 rev 前进"会让后续调度基于矛盾状态做决策。预构造让坏数据零副作用，补偿回滚让 IO 失败不半提交，回滚失败不静默吞掉——错误本身也要可解释。
@@end

@@card 巧思 3：锁内读改写事务（update_lines） | ports/state.py::JsonState.update_lines | green
```python
lock = p.with_suffix(p.suffix + ".lock")
with lock.open("a+") as lf:
    FILELOCK.lock(lf)
    try:
        rows = self.read_lines(name, limit=limit)
        new = fn(rows)
        if new is None:
            return True
        return self.write_lines(name, new)
    finally:
        FILELOCK.unlock(lf)
```
做什么：给"读出来改完再写回去"的清单类文件（如 `needs-human.jsonl`）提供跨进程互斥；临时文件写入仍走 `write_lines` 的原子替换。
@@why 服务于事实③：`write_lines` 只保证"写"原子，保证不了读改写三步之间没有别的进程插进来；流程闭环与巡检同时整表重写会静默丢待办。锁是唯一能把这个竞态关进临界区的办法。
@@end

### 3.2 事务 / 工作区层

@@card 巧思 4：冻结区守卫 + 验绿合并 | config/frozen.json · flow/workspace.py | amber
```python
hit = frozen_hit(changed)
if hit:
    return {"status": "error",
            "detail": f"分支含冻结区改动，拒绝合并：{hit[:3]}",
            "changed": changed, "conflicts": []}
r = _git(["-c", "user.name=pipe", "-c", "user.email=pipe@local",
               "merge", "--no-ff", "-m", message, branch], ...)
if r.returncode == 0:
    return {"status": "merged", ...}
# 冲突默认 abort 保持主线干净；leave_conflicts=True 才留给解决会话
```
做什么：隔离分支（并行 task/子 Unit）必须验证通过才能合并；合并前先检查是否动了冻结区（`contracts/**`、`ports/**`、`runtime/**`、`store/**`、`flow/quad_*.py`、`flow/workspace.py`、`checker` 等 46 条）。
@@why 服务于事实②：模型可以写业务代码，但不能改"约束模型自己"的那层（合约/端口/检查者/存储/合并器）。把权限写成清单并在合并前 fail-closed，比在 prompt 里请求"不要改这些文件"可靠得多。
@@end

@@card 巧思 5：隔离分支乐观并发 + 失败不污染兄弟 | flow/workspace.py::merge_isolated_branch | amber
```python
# 验绿才合入共享主线；verify-failed 分支直接丢弃
# 冲突默认 merge --abort，主线保持干净
# 合并后由 merged_verify 复验，失败重置到 pre-merge HEAD
```
做什么：同阶段无依赖 task 各自在轻量 worktree/分支上并行；每个 task 验绿后才 merge；真冲突由单元内汇总 Agent 解决（`leave_conflicts=True` → `finish_conflict_resolution`）。
@@why 服务于事实③：并行必然带来合并冲突与失败污染；把"失败"限制在隔离分支内，健康兄弟继续、父级拿 `partial_delivery` 决定重试/替代/降级，而不是整棵树一起失败。
@@end

### 3.3 DSL / 契约层

@@card 巧思 6：九态转移表 + rev 乐观锁 + extra 前向兼容 | contracts/unit.py · store/quad.py | green
```python
ALLOWED_TRANSITIONS = {
    QuadPhase.INIT.value: {QuadPhase.MICRO_PLANNING.value, QuadPhase.FAILED.value},
    ...
    QuadPhase.COMPLETED.value: set(),
    QuadPhase.FAILED.value: set(),
}

# store/quad.py::transition
if rec.rev != expected_rev: raise RuntimeError(f"Unit CAS 冲突：{uid} ...")
if to_phase not in ALLOWED_TRANSITIONS.get(rec.phase, set()): ...
```
做什么：状态只能沿显式转移表走；终态不可再转移；每次转移 rev+1 并用 CAS 防并发覆盖；`QuadUnit.extra` 保留未知字段，旧版读改写不丢新版字段。
@@why 服务于事实①+③：状态机是"程序落权"的最小载体——合法转移由数据表定义、由程序校验，不依赖模型或调用方自觉；`extra` 让数据形状可以增量演化而不需要全量迁移。
@@end

@@card 巧思 7：执行壳 schema_version fail-closed + 显式降级链 | agents/shell.py | blue
```python
if version > AGENTS_SCHEMA_VERSION:
    raise DRIVERS.DriverConfigError(
        f"config/agents.json schema_version={version} 高于本版"
        f"支持的 {AGENTS_SCHEMA_VERSION}：拒绝按旧语义猜新格式，"
        "请升级 agent-stack 后再跑")
# resolve(): Unit 指定 > 角色 > fallbacks > 默认；无 fallback 时点名报错
# 有 fallback 时 extra={"degraded": True, "tried": [...]} 写进转录
```
做什么：壳只回答"这一轮谁执行"；未知/未来格式/不可用驱动都显式失败或显式降级并留痕，绝不静默换人。
@@why 服务于事实②+③：后端会换、配置会写坏、版本会升级；"猜新格式"和"静默换人"都会制造不可解释的行为。fail-closed + 降级留痕让每次执行都可回溯到"实际用了谁、为什么"。
@@end

### 3.4 领域业务层

@@card 巧思 8：确定性交付评分卡（判不了 ≠ 正常） | flow/delivery_standard.py | green
```python
"""三件事同时成立：
1. 交付物真实存在且可校验：evidence.json 的 manifest 每一项都有 sha256/bytes，
   且与磁盘上的聚合快照逐字节一致。
2. 报告结构标准化：结论 / 交付物 / 验证 / 限制 四节；限制不能为空。
3. 可复现的验收信号：有运行级验收输出，不以自述代替。
判不了 ≠ 正常：没有真实聚合证据时状态是 not_evaluated，不冒充 ready。"""
SCORECARD_JSON = "delivery_scorecard.json"
SCORECARD_SCHEMA = "delivery_scorecard_v1"
```
做什么：根 F1 前由控制面计算评分卡，写入 F1 材料与证据；用户在 `agent-stack result` 与 `RESULT.md` 看到同一份结论。
@@why 服务于事实①：把"交付成立"拆成可机器判定的三项（存在性/结构/验收信号），并给"证据不足"单独状态。没有它，交付结论会退化成模型自述或文档措辞。
@@end

@@card 巧思 9：默认 solo 的委派经济学 + 预算份额 ≤0.85 | flow/quad_delegation.py · budget_envelope.py | amber
```python
MAX_DYNAMIC_CHILDREN = 6
MAX_DELEGATION_WAVES = 3
# 默认 solo：拆分必须证明收益大于协调成本
# validate_children(): 子契约含 deliverable/acceptance/interface/independence
# allocate_budget_shares(children, total=0.85)：父级保留 ≥15%
```
做什么：拆分不是仪式——只有并行/上下文隔离/风险隔离收益超过协调、交接、聚合、审查、token 与延迟成本才拆；执行中可发 `DELEGATION_JSON` 追加子 Unit（单子、每波 ≤6、每 Unit ≤3 波）。
@@why 服务于事实②+④：模型倾向于"多拆几个看起来更努力"，但每个子 Unit 都消耗上下文与预算并增加协调失败面。用确定性经济学 + 预算份额上限把"要不要拆"从风格问题变成可计算约束。
@@end

@@card 巧思 10：跨家族盲审 + family_degraded 抬阈值 | flow/quad_runner.py · ops/checker.py | blue
```python
single_family = len(families) == 1
family_degraded = bool(want_independent and single_family)
independent = want_independent and not family_degraded
confidence_threshold = 0.75 if family_degraded else 0.5
evidence_threshold = (0.75 if family_degraded else ...)
if family_degraded:
    ... "event": "unit.checker.family_degraded", "gate": label ...
```
做什么：standard/full 默认要求跨模型家族盲审；只有单一家族时明确降级、记录事件并提高置信/证据门槛（单家族不成为绕过分级的后门）。
@@why 服务于事实①+②：同家族模型容易共享盲区与"礼貌性同意"；但现实中可能只有单一家族可用——降级必须可见且更严格，而不是假装独立。
@@end

### 3.5 外部集成 / 存储协议层

@@card 巧思 11：幂等回执箱 + 租约 fencing | store/delivery_outbox.py | green
```python
rid = delivery_id(topic, idempotency_key or request_id, outcome)
# claim(): 发租约 token + until_ts；重复 claim 读 lease 判断是否过期
def _lease_ok(row, token):
    lease = row.get("delivery_lease") or {}
    return (bool(token) and isinstance(lease, dict)
            and hmac.compare_digest(str(lease.get("token") or ""), str(token))
            and (_num(lease.get("until_ts")) or 0.0) >= time.time())
```
做什么：同一 `(topic, request_id, outcome)` 只产生一条回执；多 worker 抢同一行时用租约 token 防双发；发送失败 `release_claim` 退回并退避重试。
@@why 服务于事实①+③：外部投递是"至少一次"语义，没有幂等键会重复交付，没有租约多进程会双发；`compare_digest` 防 token 时序侧信道。它把"恰好一次"的工程难题收敛到回执箱一处。
@@end

@@card 巧思 12：转录脱敏 + 敏感路径拒绝 + 0600 副本 | store/transcripts.py | red
```python
def redact(text: str) -> str: ...          # 写入前按密钥形状脱敏
def _sensitive_path(src: Path) -> bool: ...  # 敏感路径拒绝捕获
# 捕获副本：dest 写 0600，只许属主读；记录 sha256
```
做什么：每轮（含失败）把提示词/输出/模型/用量/rc/错误/产物复制到 `<topic>/captures/` 并记 sha256；敏感路径不捕获，密钥形状先脱敏，副本权限 0600。
@@why 服务于事实①+③：可审计性要求保留原始对话与产物，但审计记录本身不能成为泄密面。脱敏 + 权限 + 路径拒绝让"可追溯"与"不泄露"同时成立。
@@end

### 3.6 Agent / 协议 / 工具层

@@card 巧思 13：规划证据包 + 只读调查循环 | flow/planner_evidence.py · planner_investigation.py | blue
```python
def evidence_pack(workspace, siblings, failures) -> dict:
    # 确定性：有界工作区索引 / 测试 / 兄弟 spec / 失败史
    # 不给文件正文，不截断 JSON
def evidence_text(pack, limit=6000) -> str: ...
# 调查循环：planner 可先答 {"investigate": [...]}
# → 控制面返回有界只读摘录/搜索命中（敏感路径与越界拒绝，最多 2 轮）
```
做什么：规划者先看确定性证据包，需要更多信息时显式请求只读调查，控制面给有界摘录后再让其提交计划。
@@why 服务于事实④+②：把"模型自由探索仓库"改成"受控信息获取"——有界、可复现、拒绝越界/敏感路径，避免规划被大段无关文本带偏，也避免读取密钥。
@@end

@@card 巧思 14：动态上下文预算 + 三层递进 + 审计逃生舱 | flow/context_budget.py | blue
```python
WINDOW_RATIO = 0.15
DEFAULT_SOFT_CAP = 12000
TIER1_MAX_CHARS = 2048
# 预算 = min(model_window_chars * 0.15, soft_cap)，不再硬编码 2400
# Tier1 常驻摘要/契约；Tier2 强相关文件推荐；Tier3 全树只读可寻址 + FTS
```
做什么：按当前模型窗口动态算预算；默认只把干净策展摘要（`forward_out/summary.md`、`reverse_out/manifest.md`）喂给父级；深层明细留在只读路径，由审计逃生舱（`inspect_artifact`/`retrieve`）按需查阅并记审计。
@@why 服务于事实④：不同模型窗口差异大，固定 2400 字符要么浪费要么爆窗；三层递进让"常驻信息少而准、细节可寻址、每次越权查阅有审计"。
@@end

@@card 巧思 15：统一准入单一函数 + 探活例外 | runtime/capacity.py | amber
```python
def system_slots(requested, *, cpu=None, avail_mb=None, active=None, cap=None):
    # 槽总量 = min(设计上限, 硬件额度)；已满→0；MemAvailable≤300MB→0；
    # API 饱和→0；CPU≥90% 且已有活跃→0；否则 min(请求, 剩余)
    # 只有当前一个活跃会话都没有时，才允许起 1 个探活，避免永久停摆
```
做什么：多 Topic / 同 Topic 多 Unit / 同 Unit 多 task 三层都只问这一个函数；租约目录 + 续租 + 优先级等待队列保证释放顺序（同 Unit task > 同 Topic Unit > 其他 Topic）。
@@why 服务于事实③：并发上限若散落各处会各自为政，要么 OOM 要么永久停摆；单一函数 + "无活跃时允许 1 个探活"把安全与活性同时钉住。
@@end

@@card 巧思 16：零依赖 lint 用 symtable/ast 抓未定义名与逐字重复 | scripts/lint.py | green
```python
# 语法 → py_compile
# 未定义名字 → symtable（global/free 标记）+ ast
# 吞异常 → ast 找 except 体只有 pass/continue/return 且无 log/print
# 重复函数 → 归一化 body 指纹（保留名字/字面量，去空白/注释）跨文件比对
```
做什么：树莓派上没有 pyflakes/ruff 且不想联网装依赖，于是用标准库实现四类高发错误检查；吞异常必须带 `# noqa: swallow（原因）`。
@@why 服务于事实③：零运行期依赖是硬约束，但"没依赖"不能变成"没检查"；用标准库把最常犯的错误机器化，且"逐字重复函数"直接对应"感知不到已有实现又写一遍"的复用失败模式。
@@end

## 4. 巧思 → 基本事实映射表

| # | 巧思 | 层 | 主要事实 | 防住什么不可靠性 / 支撑什么可演化性 |
| --- | --- | --- | --- | --- |
| 1 | 原子写 + fsync_dir + 路径越界拒绝 | 存储 | ③ | 掉电半截文件、目录项未刷、路径注入 |
| 2 | 批量 CAS 预构造 + 补偿回滚 | 存储/事务 | ①③ | 多 Unit 半提交、坏数据副作用、回滚失败被吞 |
| 3 | 锁内读改写事务 | 事务 | ③ | 多进程整表重写互相覆盖丢待办 |
| 4 | 冻结区守卫 + 验绿合并 | 工作区 | ② | 代理改写约束自身的关键路径 |
| 5 | 隔离分支乐观并发 | 工作区 | ③ | 并行失败污染兄弟/主线 |
| 6 | 九态转移表 + rev + extra | 契约 | ①③ | 非法状态跳转、并发覆盖、版本演化丢字段 |
| 7 | 壳 schema_version fail-closed | Agent/协议 | ②③ | 猜未来格式、静默换后端 |
| 8 | 确定性交付评分卡 | 领域 | ① | 自述当交付、无证据冒充 ready |
| 9 | 委派经济学 + 预算份额 ≤0.85 | 领域 | ②④ | 过度拆分、预算透支、父级无资源整合 |
| 10 | 跨家族盲审 + family_degraded | Agent/协议 | ①② | 同家族共享盲区、假独立审查 |
| 11 | 幂等回执箱 + 租约 fencing | 集成/存储 | ①③ | 重复投递、并发双发、token 伪造 |
| 12 | 转录脱敏 + 敏感路径 + 0600 | 存储/集成 | ①③ | 审计记录泄密、密钥进转录 |
| 13 | 规划证据包 + 只读调查 | Agent/协议 | ②④ | 规划被无关文本带偏、越界读敏感文件 |
| 14 | 动态上下文预算 + 三层递进 | 上下文 | ④ | 爆窗、注意力稀释、细节不可寻址 |
| 15 | 统一准入 + 探活例外 | 运行时 | ③ | OOM、并发各自为政、永久停摆 |
| 16 | 零依赖 lint | 工具/协议 | ③ | 未定义名、吞异常、重复造轮子 |

## 5. 代价与边界（诚实清单）

1. **约束强度是"错了会被拦住"，不是"不可能错"**。冻结区、闸门、评分卡都依赖控制面本身被正确执行；如果有人绕过 `flow/workspace.py` 直接改文件、或直接改 `config/frozen.json`，防线就失效。系统用 `config/frozen.json` 自保护 + 人工评审缓解，但没有形式化证明。
2. **巨型文件与认知成本**。`apps/swarm_doctor.py` 7023 行、`flow/quad_runner.py` 5598 行、`dashboard/console.js` 7263 行、`scripts/life.py` 4646 行——巧思集中在这些文件里，改动回归面大；`ARCHITECTURE-MAP.md` §8 的 `flow/` 拆域计划尚未执行。
3. **零依赖的代价**。自写 lint/jsonio/文件锁/HTTP/FTS 封装，每个都要自己维护边界与测试；`scripts/lint.py` 只覆盖四类错误，不等于完整静态类型检查。
4. **单家族降级不是独立审查**。`family_degraded` 只是"可见的降级 + 更高阈值"，并没有真正消除同家族盲区；`STATUS_ZH.md` §8 也承认跨模型盲审的真实效果待实机数据验证。
5. **真实收益未闭环**。`eval/` 只有 fake 模式 pilot 任务；README/STATUS 明确"fake 模式只验 harness 形状，不是能力分数"；真实 agent 同预算 pilot 与 magpie/LiteLLM 实机联调尚未完成。
6. **文档/冻结区同步成本**。46 条冻结 glob + 33 篇文档 + 5 ADR + CHANGELOG：行为变更要同步多处，`hygiene` 当前仍报 10 篇"可能过期"；约束越完整，维护摩擦越大。
7. **平台差异导致本地绿≠全平台覆盖**。macOS/Windows 跳过 bwrap/`ps`/外部 Hermes 相关测试，必须依赖 CI 三平台矩阵；`STATUS_ZH.md` 明确不代宣称 CI 绿。
8. **上下文预算仍是启发式**。`WINDOW_RATIO=0.15`、`TIER1_MAX_CHARS=2048`、`DEFAULT_SOFT_CAP=12000` 是工程经验值，不是从模型注意力曲线推导出的最优解；tiktoken 口径仅在显式启用时生效。

## 6. 综合结论

一句话还原这套系统的第一性原理：

> **既然模型不可靠、环境不可靠、注意力有限、代码会持续演化，那么"可靠交付"就不能靠更强的模型或更长的 prompt，而必须靠程序把每一个不可靠点变成可验证的闸门**：写入有原子与回滚、状态有转移表与 CAS、审查有跨家族独立、交付有确定性评分卡、权限有冻结区、上下文有预算分层、约束有 AST/文档/卫生闸门。

这些巧思不是炫技，而是把"不可靠模型群体要可靠交付复杂任务"这个根本问题，从**表示（契约/端口）、写入（原子/CAS/幂等）、审计（评分卡/转录/证据包）、解释（降级留痕/可解释错误）、演化（分层锁/extra/删除旧链）**五个维度同时解到工程上可执行的程度。它最值得迁移到其他项目的，不是某个具体模块，而是这条纪律：**每个"我们约定"都要问一句——它能不能变成机器会拦的检查？**
