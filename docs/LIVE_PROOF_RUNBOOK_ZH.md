# 真实证明判读标准（一键脚本 runbook）

> 状态（2026-12-30，真实证明线批次3-C）：一键入口
> `scripts/live-proof.py` 已落地，四件的缺条件 fail-closed 行为
> 有单测钉住；**四件本身在本机均未证明**（无 API key、无 Orca、
> 无 magpie 账号、bwrap 0.9.0 <0.10），等用户真机/真账号按本文
> 一条命令各跑一次。跑出通过前，STATUS 的未证明口径不变。

## 0. 通用口径

- 一条命令一件，证据落 `--evidence-dir`（缺省
  `~/life/live-proof/<子命令>-<时间>/`）的 `result.json` +
  子命令日志；密钥值永不进证据，只报环境变量名与有无。
- 退出码：`0` 证明通过；`2` 条件不足（逐项报缺什么，没跑，
  不算失败也不算通过）；`3` 证明失败（跑了、判据不满足）；
  `4` 证据不足/未触发（跑了但要证明的现象没发生，非通过）；
  `64` 用法错误。
- 烧真额度的三件（pilot/orca/magpie）必须显式 `--yes-live`，
  不给一律退出 2 不跑。脚本不接 fake、不测替身。

## 1. equal-budget pilot k=1 smoke

**证明什么**：live 管道真通——Q1/S1 双臂在同预算帽下真跑、
usage 真回报、model 标签形状真、判读报告真生成。**不证明**
Quad 优于单 agent（题数不足，`capability_claim` 按既有口径
恒 withheld，这是预期结果不是失败）。

- 前置条件：真供给已配（模型 key/本地网关，preflight 逐项点名）、
  任务集 `eval/equal-budget-pilot.json` 在位、预算帽可接受
  （缺省逐题难度分层帽 easy/medium/hard=200k/300k/500k token，
  可用 `--budget-tokens/--budget-wall-s/--budget-tool-calls`
  压上限）。
- 一条命令：
  `python3 scripts/live-proof.py pilot --yes-live --tasks 2`
  （内部：取前 2 题写 smoke 子集 → `eval_paper.py pilot-preflight`
  → `eval_paper.py pilot --executor live --yes-live --k 1` →
  机械判读。smoke 账本只落证据目录，不进正式 pilot 账本。）
- 通过判据（退出 0）：preflight 过；pilot rc=0；格数=题数×2
  且双臂齐（Q1,S1）；全部行 `mode=live` 非 fake；
  `usage_unknown` 行数=0；model 标签缺失行数=0；判读报告
  md/json 生成。隐藏验收通过格数只报数、不作 smoke 门槛。
- claim 判据（正式结论，smoke 不适用）：`capability_claim`
  仅当全部行 live + 同预算（已知正数且一致）+ 隐藏验收逐行
  齐全 + 用量控制面来源 + 模型/供给一致 + 配对题数 ≥10 时
  成立，verdict 再按预注册 go 标准（配对差 ≥+10pp、CI 下界
  >−5pp、每成功成本 ≤1.5×）判 go/no-go/inconclusive。
  正式跑：`python3 scripts/eval_paper.py pilot --executor live
  --yes-live --k 3`（全集 20 题）。
- 证据落盘：证据目录 `pilot.jsonl`（账本行）、
  `pilot.report.md/.json`（判读）、`pilot-preflight.log`、
  `pilot.log`、`result.json`（checks 汇总）。
- 失败形态对照：

  | 形态 | 退出码 | 含义/处置 |
  |---|---|---|
  | 没给 `--yes-live` / 任务集缺 / 帽非正 | 2 | 条件不足，补齐重跑，未烧额度 |
  | pilot-preflight 未过 | 2 | 供给/预算/隐藏验收缺项，看 preflight 日志逐条修 |
  | 缺格或单臂 | 3 | 矩阵没跑完，看 pilot.log 哪格崩；断点续跑只补没跑过的格 |
  | `usage_unknown` >0 | 3 | usage 接缝没回报（S1/Q1 计量形状问题），先修接缝再谈 claim |
  | model 标签缺失 | 3 | 供给标签形状问题，claim 审计会 withheld |
  | 全格跑完但通过率低 | 0（smoke） | 管道通了；能力结论等全集 k=3，不许拿 smoke 说优劣 |

## 2. Orca 真派 agent 无害任务

**证明什么**：真 Orca 桌面端/headless serve 上 `worker-start`
真派真实 agent 并回收 `worker_done`（此前只联调到建单/查询，
真派未做）。

- 前置条件：Orca 已装且在运行、实验性编排已启用；有 agent id
  （如 `codex`/`claude`）或已有终端 handle；coordinator 终端
  身份（`ORCA_TERMINAL_HANDLE` 或 `--terminal-handle`，用
  `orca terminal create` 获取）；`--cwd` 指向 Orca 已登记的
  项目/worktree 目录。Linux 命令应为 `orca-ide`。
- 一条命令：
  `python3 scripts/live-proof.py orca --yes-live --agent codex --cwd <项目目录>`
- 通过判据（退出 0）：`worker_done` 的 `outcome=succeeded` 且
  回话含无害任务标记 `LIVE_PROOF_OK`（任务明示不改文件、
  不跑有副作用命令）。版本 pin 状态进 checks（drift/unpinned
  只警告不拦，口径同驱动）。
- 证据落盘：`orca-result.json`（out 全文、outcome、run/task/
  dispatch id、版本状态、notices）、`result.json`。
- 失败形态对照：

  | 形态 | 退出码 | 含义/处置 |
  |---|---|---|
  | 二进制缺 / agent 与 terminal 都没给 / 无 coordinator 身份 / cwd 不对 | 2 | 逐项补齐；缺二进制明确报缺，不回退别的 agent |
  | Orca 未运行/编排未启用（未派发） | 2 | 起桌面端或 headless serve 并启用编排后重跑 |
  | outcome=failed/未知、超时、无标记 | 3 | worker 真失败或没按无害任务回话；notices 里的 escalation/question 需人处理，脚本绝不自动批准 |
  | 版本 drift | 不拦 | checks 明示；真不兼容会在命令面如实失败 |

## 3. magpie 真账号 429 消化

**证明什么**：真 magpie + 真账号池下，单账号撞 429 被 magpie
内部休息/切换消化、调用方拿到 200，且我方 `failure_verdict`
判读与 route/rests 真证据一致（此前只有隔离 serve+fake 上游
的 opt-in 联调）。

- 前置条件：magpie 在跑（缺省 `http://127.0.0.1:3425/v1`，
  `--base-url` 可改）、账号池已配、`MAGPIE_KEY`（网关开鉴权
  时）在环境/secrets.env、给明确模型 id（拒绝 `auto:*`）。
  rests 证据需 admin 面（`magpie serve --web` +
  `MAGPIE_WEB_KEY`，见 magpie 模块头），没配时 rests 如实报
  不可用、不冒充读到，route 证据仍可判。
- 一条命令：
  `python3 scripts/live-proof.py magpie --yes-live --model <模型id>`
  （内部：`external_gateway.probe` 探活 → 一条极小真请求
  （max_tokens=8，独立 `X-Magpie-Session`）→ `route(session)`
  + `rests()` 取证 → 必要时 `failure_verdict` 判读。）
- 通过判据（退出 0，严格）：HTTP 200 且内容非空，**且** route
  tries 含 429 尝试——即 429 真发生且被内部消化。没撞 429 的
  成功只算管道通（退出 4），不许宣称消化已证明。
- 证据落盘：`magpie-evidence.json`（探活、tries、rests、
  failure_verdict）、`result.json`；key 值不落盘。
- 失败形态对照：

  | 形态 | 退出码 | 含义/处置 |
  |---|---|---|
  | 没给模型/`auto:*` 伪模型 | 2 | 给 `/models` 清单内的明确 id |
  | 探活不过（未运行/鉴权缺/模型不在清单） | 2 | 起 magpie、配账号与 `MAGPIE_KEY` 后重跑 |
  | 200 但 tries 无 429 | 4 | 消化未触发；在账号接近限流时重跑 |
  | 429 冒泡 + verdict=busy + rests 有据 | 4 | 全员休息时冒泡是正确行为，判读面成立、消化面未证明；等休息结束/加账号重跑 |
  | 失败且 verdict=gone/unknown | 3 | 账号/模型真下线或判读对不上证据，按 checks 的 tries/rests 排查 |

## 4. overlay bwrap ≥0.10 三断言

**证明什么**：`wrap_overlay_session` 的 overlay 树在真
bwrap ≥0.10 上真生效（此前证据为 argv 断言+等价手工 bwrap，
overlay 真实执行未复跑）。

- 前置条件：Linux + bubblewrap ≥0.10（`--overlay-src` 可用）。
  本机 bwrap 0.9.0 必须退出 2 明确报版本不足——旧版 overlay
  树只降级只读绑定，跑了也证明不了「树内可写」，不许假绿。
- 一条命令：`python3 scripts/live-proof.py overlay`
- 通过判据（退出 0，三断言全真）：① 树内可写且读回；
  ② 退出后宿主树内无探针文件（写入只进临时层，不落盘）；
  ③ hide 子树在沙箱内读不到 sentinel，且宿主原件完好。
  wrap note 含降级/未隔离直接判失败（退出 3）。
- 证据落盘：`overlay-evidence.json`（版本、note、三断言）、
  证据目录内 `overlay-tree/`（宿主侧对照）、`result.json`。
- 失败形态对照：

  | 形态 | 退出码 | 含义/处置 |
  |---|---|---|
  | 非 Linux / 无 bwrap / 版本 <0.10 / 版本解析不出 | 2 | 升级 bubblewrap 后重跑；本机 0.9.0 即此形态 |
  | wrap 降级（闭包/hide 等警告） | 3 | 看 note 明示的降级项，不冒充生效 |
  | 树内不可写 / 宿主落盘 / secret 可读 | 3 | overlay 语义真坏，checks 逐项定位 |
