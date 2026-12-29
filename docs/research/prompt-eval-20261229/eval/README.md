# prompt-eval —— 角色提示词与 Checker 输出质量的评测装置

> 位置：`docs/research/prompt-eval-20261229/eval/`（本次调研交付目录；落地产品测试区时建议迁到
> `eval/prompt_eval/`）。**离线优先**：默认不调模型、不花钱、不碰运行态。
> 以下命令均在仓库根目录执行（本机用 `conda run -n make-things-easy python`）。

## 为什么有这个装置

这套系统的质量保证靠三道东西：提示词（`roles/*.md` + 各处内联口径）、
checker（`ops/checker.py` 的提示词与归一规则）、控制面闸门（C1/C2/E1/C3/C4/F1）。
三者的口径一旦漂移，**没有任何测试会变红**——失败表现为"看起来在审，其实没审"。

2026-12-29 的调研实测到的漂移（四份 checker 输出 schema 副本、三处 route_to
角色表、C1 提示词漏讲 outreach 字段）就是这类"静默漂移"：不会报错，只会让
闸门变成橡皮章。这个装置的职责就是**把"静默"变成"有数字"**。

## 文件

| 文件 | 作用 |
|---|---|
| `cases.json` | golden 案例集：20 条（planner/explorer/assembler/checker × 正负例） |
| `scorer.py` | 评分器：用当前仓库的解析/归一/降级逻辑重放案例，给出指标 |
| `replay.py` | 回放器：离线重放 / live 真调模型 / 对 live 结果重算 |
| `schema_sync.py` | 四份 checker 输出 schema 副本的一致性闸（含负向自测） |

## 怎么跑

```bash
# 1) 离线重放（默认）：不调模型，几秒出结果
conda run -n make-things-easy python docs/research/prompt-eval-20261229/eval/replay.py

# 2) 只看汇总并落 JSON
conda run -n make-things-easy python docs/research/prompt-eval-20261229/eval/scorer.py --json /tmp/prompt-eval.json

# 3) 单家族降级口径（阈值 0.75 而不是 0.5）
conda run -n make-things-easy python docs/research/prompt-eval-20261229/eval/scorer.py --degraded

# 4) 四份 schema 副本一致性闸（负向自测用合成基线，不依赖当前仓库是否漂移；
#    随后仍照常检查当前仓库：未打补丁现状会列出 5 项漂移并以 1 退出，打补丁后为 0）
conda run -n make-things-easy python docs/research/prompt-eval-20261229/eval/schema_sync.py --self-test

# 5) live 回放（要凭据、烧钱；不改路由、不改 frozen；实测 system 只发一次 GATE_SYS）
conda run -n make-things-easy python docs/research/prompt-eval-20261229/eval/replay.py \
    --live --model <模型> --out live.jsonl
conda run -n make-things-easy python docs/research/prompt-eval-20261229/eval/replay.py \
    --input live.jsonl     # 事后重算，不用再花钱
```

## 指标口径

| 指标 | 口径 | 建议阈值 |
|---|---|---|
| `json_valid_rate` | 输出能被 `core.jsonx.find_json_object` 抠出并解析成 dict | ≥0.98 |
| `verdict_agreement` | 模型原话归一后与期望方向一致 | ≥0.85 |
| `gate_decision_agreement` | **经生产降级规则后**闸门真的按期望放行/拦下 | ≥0.90 |
| `defect_recall` | 必须发现的缺陷被命中 | ≥0.80 |
| `false_positive_rate` | 不该报的缺陷被报了 | ≤0.10 |
| `field_coverage` | 期望字段（confidence/evidence_coverage/complete/route_to）出现比例 | ≥0.90 |
| `path_anchor_rate` | 缺陷引用的文件路径能在材料里定位 | ≥0.90 |
| `line_unverifiable_rate` | 引用了 `path:line` 但材料里看不到该行号的占比 | **只作可疑信号** |
| `route_to_valid_rate` | route_to 落在合法角色集合内 | 1.00 |
| `evidence_coverage_mean` | 返回里自报 evidence_coverage 的均值（观察项） | 观察项 |

逐行还输出 `unanchored_defects`（补丁后调用 `ops/checker.defect_anchors`）、
`unresolved_ok`（看归一后的 unresolved）、`anchors_ok`、`minor_not_blocking_ok`、
`scores_below_threshold_ok`、`evidence_coverage_within_cap`；`case_flags()` 统一生成诊断标记。

两个口径要点：

- `gate_decision_agreement` 量的是**闸门真实行为**（含 `quad_verdict_rules`
  的自相矛盾降级与分数阈值），不是模型原话。模型说 accept 但列了 blocker，
  程序会拦下——这类"模型自相矛盾"靠这一项量化。
- `line_unverifiable_rate` **不是伪造率**。离线拿不到快照正文，行号是否属实
  判断不了；能判的是路径级（`path_anchor_rate`）。把不可判的写成指标，
  就是在造一个会被误信的数。
- `live` 落盘的 `response` 是 `LLM.complete_json` 解析后的 dict 再序列化文本
  （不是模型逐字原文，坏 JSON 会被网关按生产逻辑重试），live 记录同时保存
  `material/expected/role/system`，保证 `--input` 重算时标注不丢失。

## 案例集怎么扩

`cases.json` 每条案例三个部分：

```json
{"id": "E1-neg-xxx", "role": "checker", "gate": "E1", "kind": "negative",
 "defect_modes": ["wrong_pass"],
 "material": "裁判看到的那段材料",
 "response": "模型返回的原文（JSON 字符串）",
 "expected": {"verdict_accept": false,
              "must_find": [{"label": "wrong_pass", "where_hint": "src/x.py:31",
                             "category": "correctness"}],
              "must_not_find": [], "anchors_must_not_resolve": ["src/x.py:31"]}}
```

`material` 要短，但必须保留判定所需的关键事实（缺了 verify 输出、缺了 Task
Specs，案例就测不出东西）。`response` 取真实闸门形态的产物，别手写成理想形状。

## 局限（写清楚，别过度解读）

1. **不覆盖真实分布**：案例是手写的，分布与真实闸门材料不同；指标用于
   **版本间对比**（改了提示词再跑一次），不适合当作绝对质量分。
2. **行号级不可判**：见上。
3. **单家族降级未做真机验证**：`--degraded` 只切换阈值口径，
   "同一模型在独立上下文里审自己的产物"到底有多接近异家族，
   需要在真机上跑同一批材料对比，本次未做。
4. **不改生产路由**：本装置不参与 `ops/checker.choose_auditor`，
   也不写 `config/`；live 回放只是"拿同一份提示词去测一个模型"。
