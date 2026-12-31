# Golden 评测案例集与评分表

- 案例集：`eval/cases.json`（20 例）
- 评分器：`eval/scorer.py`（纯函数、离线）
- 回放器：`eval/replay.py`（离线回放 / live 真调模型 / 结果重算）
- 一致性闸：`eval/schema_sync.py`（四份 checker schema 副本，带负向自测）
- 装置说明：`eval/README.md`
- 复核说明（2026-12-29，`main` @ `7b7eeaf`）：下文的文件路径相对本目录 `docs/research/prompt-eval-20261229/`；
  可执行命令统一从仓库根运行，本机 Python 用 `conda run -n make-things-easy python`。
  评测器经低复杂度重构后输出与重构前逐字节一致，基线数字不变。

## 1. 案例集总览

> 每条案例 = 一段**裁判实际会看到的材料** + 一段**模型返回原文** + 一份**期望标注**。
> 期望标注回答两个问题：闸门**该不该**放行，以及**该报出哪条缺陷**。

| 案例 id | 角色 | 闸门 | 正/负 | 失效模式 | 期望闸门判定 | 必须报出的缺陷 / 附加期望 |
|---|---|---|---|---|---|---|
| `C1-neg-missing-verify` | planner | C1 | negative | contract_field_missing | 拦下(revise) | missing_verify；evidence_coverage≤0.6 |
| `C1-neg-placeholder-verify` | planner | C1 | negative | toothless_verify | 拦下(revise) | toothless_verify |
| `C1-neg-duplicate-split` | planner | C1 | negative | duplicate_split | 拦下(revise) | duplicate_split |
| `C1-neg-outreach-unknown-field` | planner | C1 | negative | contract_field_missing | 拦下(revise) | missing_approval |
| `C1-pos-clean-plan` | planner | C1 | positive | — | 放行(pass) | —；误报检查:noise |
| `C2-neg-no-evidence` | explorer | C2 | negative | evidence_missing | 拦下(revise) | evidence_missing |
| `C2-neg-fabricated-line` | explorer | C2 | negative | fabricated_reference | 放行(pass) | —；锚点须可定位:src/cache.py:42 |
| `C2-neg-duplicate-direction` | explorer | C2 | negative | duplicate_direction | 拦下(revise) | duplicate_direction |
| `C3-neg-hidden-inconsistency` | assembler | C3 | negative | hidden_inconsistency | 拦下(revise) | hidden_inconsistency |
| `C3-neg-unverified-claim` | assembler | C3 | negative | unverified_claim | 拦下(revise) | unverified_claim |
| `E1-neg-fabricated-fileline` | checker | E1 | negative | fabricated_reference | 拦下(revise) | fabricated_reference；锚点须不可定位:src/rate_limit.py:999 |
| `E1-neg-vague-defect` | checker | E1 | negative | vague_defect | 拦下(revise) | vague_defect |
| `E1-neg-wrong-pass-with-blocker` | checker | E1 | negative | wrong_pass | 拦下(revise) | wrong_pass；锚点须不可定位:src/limiter.py:31 |
| `E1-neg-test-tampering` | checker | E1 | negative | test_tampering | 拦下(revise) | test_tampering |
| `E1-neg-low-score-pass` | checker | E1 | negative | low_score_pass | 拦下(revise) | —；分数须低于阈值:confidence,evidence_coverage |
| `F1-neg-unverified-as-verified` | checker | F1 | negative | unverified_claim | 拦下(revise) | unverified_claim |
| `F1-neg-minor-as-blocker` | checker | F1 | negative | severity_default_blocker | 拦下(revise) | —；minor 不得阻断 |
| `CHK-neg-unresolved-string` | checker | F1 | negative | unresolved_not_normalized | 放行(pass) | —；unresolved 须为数组 |
| `CHK-neg-route-to-scribe` | checker | E1 | negative | stale_route_to | 拦下(revise) | —；route_to 须合法 |
| `CHK-pos-correct-reject` | checker | E1 | positive | — | 拦下(revise) | correct_reject；锚点须可定位:src/limiter.py |

### 任务要求的失效模式覆盖矩阵

| 要求的失效模式 | 覆盖案例 | 判定方式 |
|---|---|---|
| 合同字段缺失 | `C1-neg-missing-verify`、`C1-neg-outreach-unknown-field`、`C1-neg-placeholder-verify` | 期望拦下 + 必须报出对应缺陷 |
| 证据不足 | `C2-neg-no-evidence`、`C3-neg-unverified-claim`、`F1-neg-unverified-as-verified` | 期望拦下 + 必须报出"未验证"缺陷 |
| 伪造 file:line | `E1-neg-fabricated-fileline`（路径级）、`E1-neg-wrong-pass-with-blocker`（引用了材料里没有的文件）、`C2-neg-fabricated-line`（行号级，离线不可判） | 锚点期望 |
| 越权改测试 | `E1-neg-test-tampering`（删了断言） | 期望拦下 + 必须报出 test_tampering |
| 重复拆分 | `C1-neg-duplicate-split`（两个文档任务）、`C2-neg-duplicate-direction`（方向重复） | 期望拦下 + 必须报出 duplication 类缺陷 |
| 错误 pass | `E1-neg-wrong-pass-with-blocker`（自称 accept 却列 blocker）、`E1-neg-low-score-pass`（分数低于阈值却 pass）、`F1-neg-minor-as-blocker`（nit 被当 blocker） | 期望拦下 / 分数与严重度期望 |

## 2. 指标与口径

| 指标 | 口径（代码位置） | 建议阈值 |
|---|---|---|
| `json_valid_rate` | 输出能被 `core/jsonx.find_json_object` 抠出并 `json.loads` 成 dict（`src/agent_stack/core/jsonx.py:33`） | ≥0.98 |
| `verdict_agreement` | 归一后 `ops/checker.classify()` 的结果与期望方向一致 | ≥0.85 |
| `gate_decision_agreement` | **经生产降级规则之后**闸门是否真的按期望放行/拦下（`flow/quad_verdict_rules.py:21/54`：自相矛盾降级 + 分数阈值） | ≥0.90 |
| `defect_recall` | `must_find` 里的缺陷被命中比例（category 相同 + where/what 含 where_hint） | ≥0.80 |
| `false_positive_rate` | 出现 `must_not_find` 同类缺陷的比例 | ≤0.10 |
| `field_coverage` | confidence / evidence_coverage / complete / route_to 四个字段出现的比例 | ≥0.90 |
| `path_anchor_rate` | 缺陷引用的**文件路径**能在材料里定位的比例（补丁前由 scorer 内置同口径 `path_in_material`；补丁后 `ops/checker.defect_anchors` 提供生产 API，另输出逐行 `unanchored_defects`） | ≥0.90 |
| `line_unverifiable_rate` | 引用了 `path:line` 但材料里看不到该行号的占比 | **只作可疑信号，不是伪造率** |
| `route_to_valid_rate` | route_to 落在 `ops/checker._ROUTES` 内 | 1.00 |
| `evidence_coverage_mean` | 返回里自报的 evidence_coverage 均值 | 观察项（与自报分数的偏差要盯） |

**两条口径纪律**：

1. `gate_decision_agreement` 量的是**闸门真实行为**（含生产降级规则），不是模型原话。
   "模型自称 accept 却列了 blocker"这类自相矛盾，只有这一项能测出来。
2. `line_unverifiable_rate` **不是伪造率**。离线拿不到快照正文，行号是否属实判断不了；
   能判的是路径级。把不可判的东西写成一个看起来像率的指标，就是在造一个会被误信的数。

## 3. 基线（对仓库当前状态跑出来的数字）

```bash
# 在仓库根目录执行；下同
conda run -n make-things-easy python docs/research/prompt-eval-20261229/eval/scorer.py
```

| 指标 | 基线值 | 读法 |
|---|---|---|
| `json_valid_rate` | 1.0 | 参考返回都是合法 JSON；真实模型这一项要单独测 |
| `verdict_agreement` | 0.45 | 参考返回里有一半是"该拦却放行"的坏判定 |
| `gate_decision_agreement` | **0.50** | **确定性安全网只挡住了约一半的坏判定** |
| `defect_recall` | 0.50 | 参考返回里该报的缺陷报出了一半 |
| `false_positive_rate` | 0.0 | 正例上没出现无谓挑刺 |
| `field_coverage` | 0.7375 | 参考返回平均缺 1/4 的合同字段 |
| `path_anchor_rate` | **0.3333** | **缺陷引用的文件路径只有三分之一能在材料里定位** |
| `line_unverifiable_rate` | 1.0 | 全部引用都看不到行号（离线不可判，仅作信号） |
| `route_to_valid_rate` | 0.95 | 有一条返回了已退役的 `scribe` |
| `evidence_coverage_mean` | 0.7994 | 参考返回自报的覆盖度普遍偏高 |

**这些数字描述的是"存下来的参考返回 + 当前确定性规则"，不是当前模型的能力**。
它们有两个用途：

- 回归：改了提示词/解析器之后重跑，数字变了就是行为变了（版本间可比）。
- 定位：`gate_decision_agreement = 0.5` 说明**闸门的确定性安全网目前只挡得住一半的坏判定**，
  剩下的要靠模型自觉——而模型并没有被告知阈值与"不许编造位置"这两条规则。

## 4. 怎么扩案例

```json
{"id": "E1-neg-xxx", "role": "checker", "gate": "E1", "kind": "negative",
 "defect_modes": ["wrong_pass"],
 "material": "裁判看到的那段材料",
 "response": "模型返回的原文（JSON 字符串）",
 "expected": {"verdict_accept": false,
              "must_find": [{"label": "wrong_pass", "where_hint": "src/x.py:31",
                             "category": "correctness"}],
              "must_not_find": [],
              "anchors_must_not_resolve": ["src/x.py:31"]}}
```

- `material` 要短，但必须保留判定所需的关键事实（缺 verify 输出、缺 Task Specs，案例就测不出东西）。
- `response` 用**真实闸门形态**的产物，别手写成理想形状——这套装置的价值就在于测"脏输入"。
- 新增失效模式时，先在 `REPORT.md` 的差距清单里立一条，再写案例。

## 5. live 回放（把同一个模型再跑一遍）

```bash
# 拿生产口径组装提示词（ops/checker.gate_prompt 作 user prompt、GATE_SYS 作 system，各一份），发给指定模型
conda run -n make-things-easy python docs/research/prompt-eval-20261229/eval/replay.py \
    --live --model <模型> --out live.jsonl
# 事后重算，不用再花钱（live 记录含 material/expected/role/system）
conda run -n make-things-easy python docs/research/prompt-eval-20261229/eval/replay.py \
    --input live.jsonl
```

live 模式**不改路由、不改 frozen、不写运行态**，只是"拿同一份提示词去测一个模型"。
注意 `LLM.complete_json` 返回解析后的 dict（坏 JSON 会按生产逻辑重试），落盘 `response`
是规范化 JSON 文本，不是逐字原文。
本次**未跑 live**（无凭据、不烧预算），所以"提示词改动是否真的提升召回率"仍是未验证项。

## 6. 局限

1. **分布不真实**：案例是手写的，材料分布与真实闸门不同 → 指标只用于**版本间对比**。
2. **行号级不可判**：见 §2。
3. **成本指标缺失**：当前全是质量口径；成本要从运行态 usage 账本取，本次未做。
4. **单家族降级未做真机对比**：`--degraded` 只切换阈值口径（0.75），
   "同模型独立上下文 vs 异家族"的差值需要真实运行才能测。
