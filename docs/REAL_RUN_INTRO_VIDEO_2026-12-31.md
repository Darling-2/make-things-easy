# 真实任务试跑记录：mte 60 秒中文介绍视频（2026-12-31）

> 目的：让系统自己跑一次真实任务（真实 doubao CLI 模型调用、真实递归拆分、真实验收与交付），
> 全程监控其状态，在真卡住时出手干预，并把发现的问题收敛成通用修复与本文档。
> 主题：`mte-intro-video`（`~/topics/mte-intro-video`，根 Unit `f63d676321e24c0c9402aa8e9e07ee4c`）。

## 1. 结果与产物

- 结局：`closed` / `succeeded`（F1 终审通过，根 Unit `COMPLETED`）。
- 交付标准：`ready`，评分卡 **100**；F1 干净快照复验 **14/14 条 verify 全过**；48 次模型调用 · 416,000 tokens（上游未回报真实 token，均为估算/预留）· 活跃 140.4 分钟（含约 40 分钟被会话超时浪费的渲染，详见问题 6）。
- 交付包：`~/deliverables/mte-intro-video/`（`BRIEF.md`、`RESULT.md`、`scorecard.json`、`manifest.json`、`files/units/...`）。
  - 主成片：`files/units/28446ff6.../mte-intro-60s.mp4` — 64.91 s · 1920×1080 · h264 30fps + aac 48k 2ch · 7.28 MB（50–70 s 内）。
  - 竖屏版：`files/units/28446ff6.../mte-intro-60s-vertical.mp4` — 1080×1920 · 64.91 s · 6.64 MB。
  - 封面：`files/units/28446ff6.../cover.png` — 1920×1080。
  - 制作资料：`storyboard.md`（13 场/64.9 s 分镜）、`research.md`（29 条调研来源与许可分析）、`README.md`、`promo.md`（B站/抖音/小红书/GitHub 文案）、`evidence.json`、`build/verify/`。
  - 抽帧人工核验：深色蓝调视觉统一，开场 hook "AI 说：做完了？"、机制树状图、证据/诚实边界、CTA（`python3 scripts/demo.py` 30 秒免密钥）均清晰无裁切；竖屏安全区正常。

## 2. 它实际是怎么拆任务、怎么推进的

1. **Intake → Brief**：`build_tool` 类型，d1–d4 通用交付模板；任务书 `BRIEF.md` 保留完整目标原文。
2. **holdout 隐藏判据**（独立 verify 角色）：生成 5 条左右验收命令，因其中一条超长被判 `command_too_long`，**整批降级 count=0**（耗时 263 s）。
3. **C1 微观计划**（167 s）：6 个串行 task — t1 explorer（目标反思/对标调研/工具链实测）→ t2 内容策略与分镜 → t3 旁白/字幕/时间轴 → t4 渲染 → t5 验收证据 → t6 README/promo；`execution_mode=full`、串行（`max_parallel=1`）；verify 多为运行级（ffprobe/解码/时长/字幕一致性/check_assets）。C1 独立 checker 62 s 通过。
4. **t1 探索**（修复环境后 720 s）：真的做了目标反思与对标调研（开源项目/工具/素材许可/平台适配），并实测本机工具链；关键发现：
   - macOS 控制面 verify 的 Seatbelt 只放行 `/usr` 等，**看不到 `/opt/homebrew`**（裸 `ffprobe` rc=127），需把静态 evermeet x86_64 `ffmpeg/ffprobe` 放进工作区用相对路径；
   - 本机 `say` 可用中文音色仅 Tingting/Meijia/Sinji，且标注了 Apple TTS 公共分发许可风险（建议 Kokoro Apache-2.0 备选）；
   - Homebrew ffmpeg 无 `subtitles` 滤镜；采用 Pillow 渲染 + 烧字幕；
   - 产出 `research.md`（306 行）与 `build/probe/*` + `pipeline_test.mp4` 原型。
5. **C2 审查通过**后进入 MACRO_PLANNING：C4 决定**递归拆出 3 个子 Unit**（发布契约 v1、预算份额 0.25/0.35/0.20，合计 ≤0.85、串行依赖）：
   - `script-audio`（分镜 + 旁白 WAV + SRT + timeline）
   - `render`（渲染脚本 + 主成片 + 竖屏 + 封面）
   - `verify-docs`（README/promo/evidence/验收脚本）
6. **子 Unit 各自走完整 C1→direct 执行→verify→C4**：
   - `script-audio`：Execute 9 分钟 → 控制面 5 条 verify 全 ✓ → **C4 拒收**（evidence_coverage 0.25 < 0.75，理由"看不到控制面 verify 输出/ffprobe 时长/check_assets 运行结果"）→ 定向反馈返工 2.5 分钟补齐硬证据 → C4 复审通过。该拒收部分由问题 8 的"大 manifest 截断 verify 证据"引起。
   - `render`：首次会话产出了两条 mp4+封面，但 **40 分钟会话超时**被丢弃重做；重启调大超时后 20 分钟成功，3 条 verify ✓（`--rebuild` 全片重建仅 ~54 s）。
   - `verify-docs`：3.5 分钟写出 README/promo/evidence + 7 条 verify 证据。
7. **父级收尾**：3 子全部 `COMPLETED` 后，父级本应只做整合；但引擎让父级重跑原 C1 的 t2–t6（与子交付重复，见问题 10）。操作员把根计划改为 `t1 + reverse-integrate`，反向整合任务通过 E1、C3、C4 与 F1，`final_verify` 14 条命令全过，交付收口完成。

**对任务分解的评价（正确/彻底的部分）**：覆盖了用户的全部显式要求与 4 类硬交付物；先反思/调研再策略再制作，分镜含 13 场节奏与钩子，调研明确记录了"采用/借鉴/未采用+许可"；递归拆分不是平均切而是按交付面拆，契约带预算/依赖/验收；子单元验证由控制面真实执行、独立 checker 拒收与返工真的发生；F1 独立终审 + 干净快照复验 + 评分卡链路都跑通了。
**分解没考虑到/不够彻底的（通用层，而非视频专属）**：
- 探索结论对环境假设的**修订没有确定性闭环**：t1 已证明主机 `ffprobe` 在 verify 沙箱不可见、需静态二进制相对路径，但 C1 预写好的 t3/t4 verify 仍按裸 `ffprobe`/`conda` 假设；若不是 C4 恰好拆了子单元，执行期会因 verify 环境不匹配返工。建议：探索验收通过后增加"verify 前置能力核对→必要时确定性修订后续 task 的 verify_commands/command 路径"步骤。
- **父级预规划 executor 任务与子单元重复**（问题 10）。
- **验收强度**：t1 explore 与 t2/t6 为 rubric-only（无命令），父级整体 acceptance=none；虽已按本轮修复披露给 checker/F1，但 rubric-only 任务仍主要靠模型判断。
- **共享 midway 资产/许可合规**没转成可执行检查（仅写在 research.md 的 rubric 里）；对"分发到平台"的合规（字体/TTS 许可）应有确定性检查或显式风险确认产物。

## 3. 发现的问题（时间线 + 根因 + 通用修复）

> 状态：✅=本轮已修（代码+测试）；⬜=已记录，建议后续做；🔧=本次操作员环境处置。

| # | 问题 | 证据/现象 | 根因 | 处置/通用修复 |
|---|---|---|---|---|
| 1 | **setup 体检不检查严格沙箱可构造性**，首跑会话立死 | `flow.py setup` 报"可以开始了"后，explorer 在 02:32:20 瞬间 3 连失败 `SandboxUnavailable: Hermes 状态库不存在 ~/.hermes/profiles/worker/state.db` → 250 ms 内 `unit.infra.suspended` 暂停主题 | `quick_check` 只看后端配置/目录可写，不验证 `wrap_quad` 的 execution profile 准入；本机未安装 Hermes、profile 被清 | ✅ `runtime/sandbox.py::probe_quad_profile` 只读预检（后端 + profile state.db 非链接）；`apps/onboarding.py` `quick_check` 增"严格沙箱"warn 项（不阻塞 ready 但显示修法，`render` 支持 warn）、`init_minimal` 补建最小 profile state.db（0600 sqlite）；`tests/unit/test_cockpit.py` 新增用例；本轮真实补救：手工建 `~/.hermes/profiles/worker/state.db` |
| 2 | **holdout 生成因单条命令超长整批降级**，4m23s 白费、隐藏判据丢失 | 事件 `unit.holdout.degraded {reason: command_too_long, count: 0}` | `_MAX_HOLDOUT_CMD=2000`，但出题 prompt 没告知上限；模型写超长内联脚本；承诺原子性导致任一条坏=整批丢 | ✅ `quad_runner_micro._build_holdout_prompt` 增加"每条 ≤1800 字符、长校验拆多条短断言"提示（通用，对每道题生效）。未重跑验证降级率，建议后续观察 |
| 3 | **macOS 严格 Seatbelt 与第三方 Node CLI（doubao）不兼容** | ① 缺 profile state.db；② `dyld: libnode.147.dylib blocked`；③ `libllhttp.9.5.dylib blocked`（libnode 29 个 `/opt/homebrew/opt/*` 依赖）；④ CLI 运行期本体 `~/Library/Application Support/doubao_cli/app/current/doubao` 与 MCP/npx 缓存在最小可见沙箱中不可达 | 工具链闭包不解析 `#!/usr/bin/env node` 的 PATH 解释器；Node lib 探测只看 `<prefix>/lib/node_modules`，漏 Homebrew `<prefix>/lib/libnode*.dylib`；更深层是 CLI 运行期足迹（应用数据/子进程缓存）未声明；此前 strict 真实 CLI 会话未在 macOS 真机验证过 | ✅ 已修闭包两处：`runtime/sandbox_toolchain._closure_dirs` 递归解析 env shebang 解释器 + `_node_lib_dirs` 支持 `libnode*.dylib/.so`；`tests/unit/test_sandbox_claim.py` 新增用例。⬜ 完整兼容需"每 CLI 驱动声明沙箱运行期读写足迹"（含 dylib 依赖解析与 app-data 目录）——属新能力。🔧 本次为跑通真实任务，操作员显式 `config/runtime.json sandbox=off`（会话转录留痕），结束后已恢复 `auto`；这是当前发布面最大的可用性/安全折衷 |
| 4 | **人工 resume 不清熔断计数，修好环境后第一次普通失败就再次立刻暂停** | 首次补 profile 后 resume，下一个 dyld 失败直接把 `infra_streak` 从 4 推到 5 暂停；后续 error_pause 也因 `step_error` 残留 4→3 立即再停 | `cockpit.resume_task` 自暂停分支只清 `schedule_state/blocked_by`；`quad_intervention._build_resume_affected` 对 Unit 暂停也只清控制态；均不清 `infra_streak/last_infra_at/rounds.step_error` | ✅ 两处都在人工显式 resume 时清零（语义：根因已处理，给一次干净重试）；`tests/unit/test_cockpit.py`、`tests/unit/test_quad_intervention.py` 增断言 |
| 5 | **会话超时 900 s 对真实 CLI 研究任务太短；超时错误还叠了护栏误报** | explorer 首跑 900 s rc=124 无产物；transcript error 为 `output 护栏 tripwire: secret-leak: [REDACTED]` | `unit.session_timeout_s` 默认 900；doubao CLI 每次工具调用启动 MCP 开销大、模型思考慢，研究+实测会话实际需 12 分钟；`secret-leak` 护栏同样基于 `redact()!=text` 的宽口径（家目录路径、`Basic attributes` 也会误伤） | 🔧 本次临时把 `unit.session_timeout_s` 900→2400→5400（结束已恢复 900）；⬜ 建议：在 `config/limits.json` 文档化按 driver 的启动开销/超时建议，或让 `setup` 提示；护栏误报与问题 12 同源，已修交付闸但 transcript/输出护栏仍用 `redact` 宽口径（谨慎：日志脱敏需要 PII，建议把"凭据触发"与"PII 打码"分开统计） |
| 6 | **会话超时后任务工作树被重建丢弃、从头重试** | 首次 render 会话 04:06 已产出 5.95MB 主片/6.26MB 竖屏/cover/render 脚本，04:12:51 达 2400 s 被 kill → 04:12 重试时 `.quad-tasks/<uid>-t1` 工作树被重建清空，40 分钟产物全丢；超时被记 `unit.task.infra` 且立即重试从头 | 超时分类为 infra 并重建任务工作树；无 attempt 产物快照/续做；timeout 也无"先让 agent 收尾/落盘"信号 | ⬜ 建议：任务重试保留上一 attempt 工作树改动（或快照可恢复）与 session 断点续做；超时/中断前给有界收尾窗口；把会话 wall-timeout 与基础设施故障分开计数；至少把被丢弃 attempt 的产物留在 `.quad-tasks-dead/` 可审计 |
| 7 | **聚合步骤因声明目录里的 symlink 抛异常 → 三连错误暂停主题**（安全语义经复核保持 fail-closed，未放宽） | render 任务 verify 全过并 commit 后，聚合 `ValueError: export_symlink:scripts/render/fonts/HiraginoSansGB.ttc`，20 ms 内 3 次 → `error_pause` | agent 在 `scripts/render/fonts/` 留了 4 个指向系统字体的 symlink；`_declared_files`/聚合对声明里的符号链接/越界按安全契约抛 `ValueError`（`test_quad_unit`/`test_write_set_paths` 明确钉住此 fail-closed 行为，且保证不复制目标内容）。先尝试过"嵌套 symlink 静默跳过"，与既有安全测试契约冲突，已回退保持 fail-closed | 🔧 操作员清理 agent 残留 `.tmp_build_*` 与 symlinks 后恢复运行（渲染脚本本身走绝对字体路径，不依赖该目录）。⬜ 建议在不放松安全语义的前提下：把 `export_*` 这类确定性工作区卫生违规与瞬时 infra 分开（给出可操作反馈：哪个文件是 symlink/越界、要求 agent 清除；不再 20 ms 内 3 连重试），并在 diagnostics 中直接展示 cause。新增 `test_declared_dir_symlink_remains_fail_closed` 固化安全语义 |
| 8 | **C4 材料被大 manifest 吃满预算，task_runs 的 verify 输出被截掉 → checker 误判"无硬证据"→ 无谓返工** | `script-audio` 控制面 5 条 verify 全过，C4 仍以 `evidence_coverage=0.25` 拒收并说"没有控制面 verify 输出/ffprobe 时长/check_assets 结果"；复现 `compact_evidence_text(limit=3400)`：33 个 wav 的 manifest 每行含 64 hex sha，占满预算，`sort_keys` 靠后的 task_runs 被 `cap_text` 整段切掉 | `_compact_shrink` 只压 phase2 与 task_runs，不压 manifest；大 manifest（音视频/帧/依赖目录）场景普遍 | ✅ `flow/prompt_pack._compact_shrink` 先压 manifest：去 sha→{path,bytes}、记 `manifest_total`、必要时限 6 条 + `manifest_omitted`，再压 phase2/task_runs；`tests/unit/test_prompt_pack.py` 新增用例；用真实 evidence 复算 len 3078 可解析且 verify 可见 |
| 9 | **父级计划偏大 + macro children JSON schema 提示不足** | C1 警告 plan JSON 15822 > 9000，C1 checker 材料被截断（"后续被截断"）；macro 第 1 次因 `script-audio/render/verify-docs 的 constraints 必须是对象` 被确定性拒绝，多花一轮 39 s；planner purpose 用了词表外 `design`/缺失 → warnings | planner 对每个 task 重复塞长 shared_context；macro prompt 只说"constraints 里写 source/license/why_not_existing"，未说明必须是 JSON 对象 | ✅ macro prompt 增加 constraints 对象示例；⬜ 建议：planner prompt 约束 shared_context 去重/总长；purpose 词表校验或归一化 |
| 10 | **C4 拆分后父级重跑原 C1 executor 任务，与子单元交付完全重复** | 3 子 `COMPLETED` 后父级唤醒 `children.integrated reverse_plan_generated=false`，随即 `unit.task_prompt.delivered t2`——重做已被 `script-audio` 交付的 storyboard，后面还有 narration/render/verify/docs 全部重复，且可能覆盖已验绿产物 | `_ensure_reverse_plan` 只在"计划无 executor 任务"时补反向整合；C1 预先规划了 executor 任务、C4 再 subdivide 后，引擎没有作废/去重重叠 task 的步骤 | 🔧 本次操作员改写根 `phase1_plan.json`（备份 `.bak_pre_operator`）：只留 `t1` + 新增 `reverse-integrate`（写 `reverse/<root>/integration.md`，只读核对三子 manifest/交付，不重做）；去掉 running 的 t2、清 `active_attempt_id`；重启后反向整合 278 s 完成、E1/C3/C4/F1 通过。⬜ 建议通用修：subdivide 时把与子交付重叠的父级 executor task 标记 superseded（或子完成后强制生成反向整合计划而非续跑原计划） |
| 11 | **F1 final_verify 快照被 symlink 打断 → 判"工作区不存在"env_failure → 3 连暂停** | 05:00:57 / 05:01:27 两次 `unit.delivery.final_verify {env_failure: true, degraded: true}`，`final_verify.json.snapshot="工作区叠加失败：Error；复制快照失败：Error"`，`detail` 被笼统写成"工作区不存在" | ① `copytree(..., symlinks=False)` 跟随 symlink 复制 `/System` 字体触发 macOS SIP `EPERM`；② 改成 `symlinks=True` 后仍失败——目标 worktree 已有同名 symlink，`copytree(dirs_exist_ok=True)` 对已存在链接 `os.symlink` 抛 `FileExistsError`（`shutil.Error`）；③ 失败 detail 覆盖了真实 snapshot 原因；④ 3 次瞬时重试无退避 | ✅ per-file 修复：`_copy_snapshot` `symlinks=True`；新增 `final_verify._overlay_tree` 在 worktree 快照上原位替换已存在文件/symlink（保留 symlink 形态、跳过 `.git/__pycache__/*.pyc`），`_make_snapshot` 改用之；`tests/unit/test_delivery_completeness.py` 增两个快照/叠加用例；实测 `_make_snapshot` 现返回 `degraded=False`（git worktree detach 07e1d03 + 工作区形态）。⬜ 建议：env_failure detail 保留 `snapshot` 原因；瞬时重试对确定性环境错误加退避/快速识别 |
| 12 | **交付密钥闸大规模误报，80/614 正常文件被拒收** | `manifest.completeness.counts.secret_refused=80`：`research.md`、`build/selfcheck.log`、`build/check_assets.py`、全部 `scripts/render/*.py`、vendor PIL/Pillow 文件等全被"含密钥形状或敏感文件名"拒收；`files` 仅 537 | `_secret_refused` 用 `obslog.redact(text) != text` 当密钥闸，而 redact 还包括家目录用户名 PII（家目录用户名路径）与低置信代码模式：`key = (...)`/`key=lambda`/`brand_key = "mte"`/`Basic attributes`/`key=value...` 都会改文本 | ✅ `ports/obslog.py` 新增 `secret_material_hit(text)`：跳过家目录 PII 模式；裸 Bearer/Basic 需 token 含数字/大写/特殊；KV 形态需值 ≥8 且非代码表达式（强键名或有数字）；`deliverables._secret_refused` 改用它；`tests/unit/test_trust_boundary.py` 增正反回归。重打包后 `secret_refused` 80→0、`files` 617（仅剩 `too_large: 2` 与 `missing: 6`） |
| 13 | **交付 completeness 仍为 incomplete（6 missing + 2 too_large）** | missing：`scripts/render/.tmp_build_41917/*`（2）与 `scripts/render/fonts/*.ttc`（4）——被 changed_files/C1 声明过，但操作员清理/聚合跳过后无产物；too_large：evermeet `ffmpeg`/`ffprobe` 静态二进制 >10MB 不复制 | 声明口径来自 `changed_files`（包含临时构建目录与 symlink），与跳过/清理规则不一致，导致"已声明但无产物"计 missing；大二进制不复制是设计上限 | ⬜ 建议：`changed_files`/交付声明过滤隐藏临时目录（`.tmp_*` 等）与 symlink 并记 `skipped` 而非 missing；交付 `RESULT`/README 解释 too_large 工具可选（视频已交付，不是核心产物） |
| 14 | **跨模型家族盲审全程降级** | C1/C2/E1/C3/C4/F1 事件均 `unit.checker.family_degraded {families: ['doubao'], threshold 0.75}`；F1 `panel passed=false infra reason=changed_files>=20 没有满足高 rank 与跨家族约束的终审候选` → 单 F1 checker 以 0.75 阈通过 | 本机 `config/agents.json` 仅配置 doubao（单家族）；代码保留跨家族能力 | ⬜ 需配置/授权恢复跨家族 checker（如 doubao 生产 + minimax/他家审查）；这也导致 F1 panel 高变更量（68+ 文件）无法走多审候选 |
| 15 | **成本/时延被环境放大**（观察项） | 49 次调用、活跃 140.4 分钟；单次 doubao CLI 调用 1–4 分钟（每次启 5+ MCP 服务器）；holdout 263 s 白费；t1 12 分钟；render 首跑 40 分钟被丢；父级重复任务被拦截节省约 30–50 分钟 | 本地 CLI 启动开销 + 会话超时 + 返工 + 重复计划 | ⬜ 建议：精简 doubao 的 MCP 服务器配置；把 holdout 生成设为可超时跳过/较短超时；超时/恢复策略见问题 6；父级去重见问题 10 |
| 16 | **次要观察** | ① macro 第 2 轮 `unit.candidates.scored` 显示 `net_value=-0.0145`（负值）仍接受 pipeline 拆分；② C2 `defect_anchor_unverified`、E1 `defect_anchor_unverified` 降级（理由引用了材料里找不到的 anchor）；③ transcript 输出 65536 截断；④ `session_live` 在长工具调用期间显示 `stalled`（但进程在跑 ffmpeg，看门狗默认未启用，未误杀） | 语义/阈值待核对；anchor 校验只是降级不拒绝 | ⬜ 记录待核：net_value 是否为硬闸；`stalled` 状态与看门狗阈值在长构建任务下的交互；建议材料 anchor 校验失败时要求 checker 改写定位而非仅降级 |

## 4. 本轮已落地的通用修复清单

- `runtime/sandbox_toolchain.py`：`#!/usr/bin/env node` 递归解析 PATH 解释器；Node lib 目录识别 `libnode*.dylib/.so`（Homebrew）；新增 `tests/unit/test_sandbox_claim.py` 用例。
- `runtime/sandbox.py`：`probe_quad_profile(profile)` 只读预检（后端 + execution profile state.db）。
- `apps/onboarding.py`：`quick_check` 增"严格沙箱"warn 项（不阻塞 ready，给修法）；`render` 支持 warn；`init_minimal` 补建最小 execution profile state.db。
- `apps/cockpit.py` / `flow/quad_intervention.py`：人工显式 resume 清 `infra_streak/last_infra_at/rounds.step_error`（自暂停与 Unit 暂停两条路径）；测试。
- `flow/prompt_pack.py`：`_compact_shrink` 先压 manifest（去 sha→path/bytes、manifest_total、6 条+omitted），避免大 manifest 把 task_runs verify 证据挤出预算；测试。
- `tests/unit/test_delivery_completeness.py`：`test_declared_dir_symlink_remains_fail_closed` 固化了"声明目录含 symlink 仍 fail-closed"的安全契约（评估后不放宽）。
- `flow/final_verify.py`：快照复制 `symlinks=True`；新增 `_overlay_tree` 原位替换已有 symlink/文件，干净快照不再降级；测试。
- `flow/quad_runner_micro.py` / `flow/quad_runner_macro.py`：holdout prompt 明示单条 1800 字符上限；macro prompt 明示 children.constraints 必须是 JSON 对象。
- `ports/obslog.py` / `flow/deliverables.py`：新增 `secret_material_hit`（凭据形状判定，排除 PII 路径与代码散文误报），交付密钥闸改用它；测试。重打包交付后 `secret_refused` 80→0。
- 本轮临时操作员覆盖（已恢复原值并留档）：`config/runtime.json` `sandbox=off`（备份 `/tmp/mte-runtime.json.bak`，已恢复 `auto`）；`config/limits.json` `unit.session_timeout_s=5400`（备份 `/tmp/mte-limits.json.bak`，已恢复 900）；根 `phase1_plan.json`/`task_runs.json` 备份 `.bak_pre_operator`（保留在节点目录供审计）。
- 测试与闸门：`tests/run-local.py` 全量回归、lint、docscheck、arch-map、entrypoint、test-architecture、test-layering、privacy-scan、hygiene 全部通过（结果见 CHANGELOG 对应条目）。

## 5. 后续优先级建议

1. **跨家族 checker 配置与门禁**（不变量 #1 目前是降级态）。
2. **strict Seatbelt 下的 CLI 运行期足迹**：为 CLI 驱动声明可读写运行期路径（或提供"沙箱预检+自动白名单生成/审批"），让 `sandbox: auto` 在 doubao 等真实 CLI 上可用，避免只能 `off`。
3. **超时/中断的产物保留与续做**（问题 6）与**父级计划去重**（问题 10），直接决定真实任务的成功率与成本。
4. **交付声明口径清理**（临时目录/symlink → skipped）与 **F1 快照/环境错误 detail 可读性**（问题 11/13）。
5. 把 `setup` 的严格沙箱 warn 升级为按需阻塞（当用户选择 strict 时），并在 README/故障排查写入 profile 补建与 CLI 足迹说明。

## 6. 第二轮：交付反馈驱动的根因剖析与通用优化（2026-12-31）

> 触发：收到对首轮交付的六点反馈——① 程序报告"不完整且乱、文件多"；② 单 agent prompt 过长/读不全导致结果不准；③ 成片效果一般、声音效果差；④ Unit 树只递归 1 层；⑤ C1/C2 等闸门是否该合并省 token；⑥ 介绍偏题、AI 味与防御性过重。以下均按「通用机制」修复，不对视频/本任务做特判。
> **方向纠正（见 §7）**：其中「把项目事实/过程质量要求抽成 facts/user_expectations 注入提示词、按关键词追加 experience rubric、在闸门提示里写对齐话术」这批做法已被第三轮撤回，改为结构性递归 + 本地调研分支 Unit + 能力审计事件；交付材料压缩、交付报告去噪、收尾去重等通用修复保留。

### 6.1 逐条根因与通用修复

| 反馈 | 真实证据（取自本轮运行产物） | 根因 | 通用修复（代码/测试） |
|---|---|---|---|
| 报告"不完整"且乱、文件多 | 交付包 617 文件 = 413 个 `scripts/render/vendor/py{39,312,314}` 依赖 + 其它；`completeness=incomplete`（missing 6 = 已清理的 `.tmp_build_*` 与字体 symlink；too_large 2 = evermeet ffmpeg/ffprobe 静态二进制）；`README.md` 137 KB 逐行列出 617 个文件；`RESULT.md` 前 60 行按收集顺序（内部探针文件在前，成片不显眼）；根报告逐行列出 68 个文件 | ① `_collect_aggregation_manifest` 把软写集 `changed_files` 也写进 `declared` 缺件清单，后来被清理的临时/链接文件被追认为缺件；② 交付 `_skipped` 不认 vendor/依赖/缓存/`.tmp*`，导致 413 个依赖文件进包；③ `too_large` 被计入 `missing` 使总体判 incomplete；④ README 全量表格、RESULT 不按主产物排序、canonical report 也没截断清单 | `quad_aggregation_flow.py`：`changed_files` 只进 files 快照、不写 declared；`deliverables.py`：`_skipped` 增加 vendor/node_modules/.venv/.cache/`.pytest_cache` 等依赖缓存与 `.tmp*`、`.DS_Store`/`Thumbs.db`；`too_large` 与「聚合已确认无缺件时的历史声明残留」改记 `skipped`（披露但不判缺件），completeness 增 `skipped_count`；README 改为 `产物总览`（分组计数）+ 主产物前 40（浅层路径优先）+ 跳过摘要；`delivery_standard.py` RESULT/主要交付物同样按路径层级/大小排序；`_manifest_file_lines` 主产物 40 条 + 其余汇总；assembler prompt 要求按类别汇总、不逐行复述文件清单。**用新逻辑重打包本 Topic 实测**：`status=complete`、missing 0、files 617→204、README 137 KB→14.8 KB、manifest 244 KB→86 KB；跳过 6（too_large 2 + 历史声明残留 4）。 |
| prompt 过长/读不全、结果不准 | 8 个 `checks/*.json` 明确写"材料被截断"：C1 指出 Plan JSON 在 7013 字处被切、t4–t6 与 verify 尾段消失；C1/C4 指出 Task Specs 的 verify_commands 只见到前两条片段；C4 指出 manifest 462 项只列 6 项、未看到三件成片；C4/C3/F1 指出报告/证据/限制节被截断、无法逐条核对 | ① `_micro_check_material` 把 tasks 在 Contract 与 Plan 各放一份，Plan 用 `json.dumps(plan)[:7000]` 硬切；② `_checker_contract_text` 用 `json.dumps(rows)[:3600]` 硬切；③ `_macro_material` 用 `json.dumps(decision)[:4200]` + `report[:1800]` 硬切；④ `_compact_manifest` 取前 40 项（深目录内部文件把顶层成片挤出）；⑤ evidence 中 `child_deliverables` 整包内联、`_compact_shrink` 先切 task_runs verify 后压 manifest；⑥ brief 提示词把 objective 截到 30%，长目标里的用户事实/期望丢失；⑦ `RECALLED.md` 的原始 JSON 与摘要重复 | `prompt_pack.py`：新增 `compact_json`（结构化优先收缩，合法 JSON 不腰斩）、`compact_plan_json`（按档位收缩但保留全部 task 的 id/goal/deliverable/verify_commands/rubric，次要字段省略列名）、`compact_document`（标题目录 + 优先章节公平分配，保证「限制/风险」不被长「结论」吃光）、`compact_manifest_summary`（浅层交付物优先 + total/omitted）；`_compact_manifest` 按路径深度排序；`_compact_child_deliverables` 摘要化；`_compact_shrink` 改为「先 manifest→phase2→task_runs.output→verify 最后保」且最终兜底仍是合法 JSON；`recalled_markdown` 原始 JSON >1400 字时紧凑收缩。`quad_checker_material.py`：`_checker_contract_text` 改 `compact_json`（Task Specs 5200），新增 `_compact_macro_decision`（逐级短摘要，children name/契约/aspects 不被丢）、`include_tasks` 让 C1 合同不再重复 tasks。`quad_runner_micro.py`：C1 材料 = 合同（不含 Task Specs）+ `compact_plan_json(9800)` + brief(2600)；`quad_plan_views.py`：C4 材料用 `_compact_macro_decision(5200)` + `compact_document(report,2200)` + 浅层优先 evidence(3800)；`quad_runner_final.py`：F1 同样换 `compact_document` + 更新 evidence 限额；`ops/checker.py` `MATERIAL_BUDGET` 12K→14K（去掉重复后 C1 实际 12.7K，仍比旧版多装 t4–t6 但无章节截断）。**用真实运行产物重算**：C1 材料 12,707 字含全部 t1–t6、每条 verify、用户事实与期望且 `本节截断=False`；C4 材料 13,261 字含完整决策/限制节；F1 材料 9,072 字含用户事实与限制。 |
| C1/C2 等闸门重复烧 token；Unit 树只 1 层 | ① 根 C4 调用 5 次：拆分前 1 次 + 子完成后再次 + F1 `final_verify` env_failure 三次重试每次重跑 C4；② 每个 direct 子 Unit 仍走「C1 planner+checker → 执行 → Macro-Planner → C4 checker」（单 task 付 5 次模型调用；`script-audio` 的 C4 拒收还触发 10 分钟返工）；③ 3 个子 Unit 都选 `direct` 单 task，树深=1 | **闸门分工**：C1 在执行前审计划、C2 只在探索后审证据、E1/C3 审执行与汇总，时间点不同且生产/判断分离，**不能合并**（合并会把计划反馈推迟到探索之后或让生产自判）；真正浪费来自执行完之后仍调 Macro-Planner + C4 对「只能收尾」做模型判断，以及 direct 快车道名义上跳过审查却仍付宏观两次调用；树深=1 来自 C1 prompt 与 C1 checker 都把「最小=单 task/direct」当默认优点，外加 `direct` 不进入 C4 细分路径 | `quad_runner_macro.py`：新增 `_post_execution_finish`——已进入执行/反向阶段且子节点全终态时，收尾是确定性决定，跳过 Macro-Planner 与 C4 模型（写决策、`unit.check.skipped` 事件留痕）；**安全边界**：若上一轮 C4 是 reject/revise 或已有失败轮次，仍走原复审路径（`test_c1_to_c4_rejections_are_bounded` 保持通过）；direct 且无历史 C4 结论直接跳过；根节点最终仍由唯一 F1 独立终审。`quad_runner_micro.py` / `checker_gate_prompts.py`：C1 prompt 明确「递归按需不按层级：多独立交付面应给多 task 并选 standard/full；单 task 不是优点」，C1 checker 反向检查「是否把大目标糊成单 task」；macro prompt 说明子目标可继续按需细分。**不强制增加树深**（硬拆违反 solo 经济学并增加成本）。测试：`test_quad_unit.py` 更新 direct/常规路径 gate 期望并新增断言 direct 不调 Macro-Planner。 |
| 介绍偏题、AI 味重、防御性过重 | brief 的 4 个交付物是通用模板「可运行产物/使用说明/验证证据/限制与风险」，用户显式【硬性交付物】4 条（主成片/竖屏/制作资料/验证证据）没进 brief；诚实边界/限制被当成成片主体（S10 占 6.3/64.9 s）+ 片尾/README/promo 反复免责；F1 由于 brief objective 被截断看不到完整项目事实（checker 自述「CTA 无法核验」）；`build_tool` rubric 只有通用五维，没有受众/风格/体验质量要求 | 任务书确定性构建把类型模板直接当交付清单，忽略用户已给出的结构化分区；`honesty`/d4 没区分「交付报告披露」与「主交付物内容」；质量 rubric 缺受众/体验维度；checker 提示未强调对齐用户目标与受众效果 | `contracts/brief.py`：确定性抽取【…】分区——交付物分区→显式 `deliverables`（替换模板）、事实分区→`facts`、过程/质量/期望分区+目标正文中的受众/风格句→`user_expectations`；有显式内容时 prompt 不再堆通用 assumptions/clarifications/DoD；新增 `experience` 维度（当目标含受众/质量/观感/风格信号）要求写明受众/核心信息/对标标准 + 按产物类型的可复核质量自检；`honesty` 与 d4/DoD 改为「限制/风险写在交付报告/说明，不塞进面向受众的主交付物正文」；`brief_prompt_text` 优先保事实/期望/交付物（高权重贪心分配），长 objective 截断不再丢关键约束。`checker_gate_prompts.py`：C1/E1/F1 增加「逐条对齐用户目标/事实/期望/质量 rubric；偏题或只有格式存在按 major 指出」；`_MICRO_PLAN_SPEC` / assembler prompt 同步要求质量自检与按类别汇总。 |
| 成片效果一般、声音效果差 | 首轮验收只有可解码/分辨率/时长/非静音/峰值等**格式与技术指标**；旁白用本机 `say -v Tingting` 机械音、无 BGM，规划与检查均无「听感/观感质量」判据，C1/E1 照样判过 | 任务书 rubric 缺体验/质量维度 → planner 只安排格式闸、checker 只核对规格 → "能解码"被当成"效果好"；同时质量要求未被写成可复核自检 | 同上：`experience` rubric 与 C1/E1/F1 门禁要求按产物类型给质量证据；在写作/配音/渲染路线选择上，`_MICRO_PLAN_SPEC` 要求计划对齐用户期望与质量 rubric、不能只做最低规格。**诚实边界**：这是通用闸门与要求，不保证审美/音色自动变好，也不对视频特判；既有成片未重做（本轮只改系统），后续新任务会在 brief/计划/验收里强制质量自检。 |

### 6.2 本轮变更文件

- `src/agent_stack/contracts/brief.py`、`src/agent_stack/flow/prompt_pack.py`、`src/agent_stack/flow/quad_checker_material.py`、`src/agent_stack/flow/quad_plan_views.py`、`src/agent_stack/flow/quad_runner_micro.py`、`src/agent_stack/flow/quad_runner_macro.py`、`src/agent_stack/flow/quad_runner_final.py`、`src/agent_stack/flow/quad_runner_planning.py`、`src/agent_stack/flow/quad_runner_aggregation.py`、`src/agent_stack/flow/quad_aggregation_flow.py`、`src/agent_stack/flow/deliverables.py`、`src/agent_stack/flow/delivery_standard.py`、`src/agent_stack/ops/checker.py`、`src/agent_stack/ops/checker_gate_prompts.py`、`scripts/arch-map.py`（未用 import 棘轮随清理调低）。
- 测试（复用既有文件，不新增跟踪文件）：`tests/unit/test_task_brief_delivery.py`（结构化 brief 抽取/facts/expectations/experience rubric/长 objective 保留事实）、`tests/unit/test_prompt_pack.py`（plan 全 task 保真、文档限制节保真、浅层 manifest/verify 保真、compact_json 合法）、`tests/unit/test_delivery_completeness.py`（too_large 不计缺件、vendor/tmp 不进包、历史声明残留 skipped、README 摘要体积、声明目录 symlink 仍 fail-closed）、`tests/unit/test_quad_unit.py`（direct/常规路径跳过执行后 C4 + 断言不调 Macro-Planner；C4 reject 仍受控失败）。
- 运行时交付包已用新收集逻辑重打包（备份在 `/tmp/mte-intro-video-deliverables-bak`）：`complete`、204 文件、0 缺件、6 跳过（2 too_large + 4 历史声明残留）。

### 6.3 验证与诚实边界

- 全量回归与静态闸门结果见 `CHANGELOG.md` 对应条目（`tests/run-local.py`、`lint`、`docscheck`、`arch-map --check`、`entrypoint-check`、`test-architecture`、`test-layering`、`privacy-scan`）。
- 诚实边界：① 本轮没有重新生成视频/旁白，成片内容与声效保持首轮结果；"偏题/AI 味/音质"通过 brief 抽取、质量 rubric、闸门提示与验收纪律做系统性改善，是否产出更好作品需下一次真实任务验证；② 树深不强制增加（按需递归是既有设计不变量），本轮消除 direct/收尾的重复模型调用并纠正 C1 对单 task 的偏好；③ C1/C2 不合并（时间点与职责不同），避免把判断合并成自审或延迟计划反馈；④ 现有 Topic 的 `brief.json` 按不可变合同保持不变（新抽取只对新 Topic 生效），报告"重打包变完整"来自交付收集/声明口径修复；⑤ 严格沙箱对第三方 CLI 运行期足迹、超时丢工作树、单家族 checker 降级等 §3 未解项仍在，不在本轮宣告解决。

## 7. 第三轮：结构性递归与本地调研（纠正提示词注入方向，2026-12-31）

### 7.1 反馈与方向纠正

反馈要点（原意）：①「项目事实、过程与质量要求」不该写进提示词或 agent 间会话，应由系统自己探索；② 这种大任务应自动拆成多层 Unit——先按交付领域（视频/音频/文稿…）分，再在各领域下拆出「调研优秀案例 → 总结规律/成熟工具 → 设计方案 → 规划使用 → 动手开发」等分支；③「反思/思考」不是靠提示词提醒，而是引擎能分出调研分支 Unit；④ 看不到 Unit 是否有外部搜索能力；⑤ 要抽象、泛用的核心，不要逐条打补丁。

据此**撤回** §6 中「把目标里的【项目事实】【过程与质量要求】抽成 `facts`/`user_expectations` 注入提示词」「按关键词自动追加 `experience` rubric」「在 C1/E1/F1/assembler 提示里加入事实/质量 rubric 对齐话术」等做法（`contracts/brief.py` 恢复为：仅识别显式 `【交付物】` 分区覆盖类型模板，保留 objective/约束/通用 rubric，不再抽取或注入事实/流程/质量条目；`ops/checker_gate_prompts.py` 恢复原提示词；`quad_runner_micro.py`/`quad_runner_macro.py` 删掉上一轮追加的提示句）。事实与质量基准改由**分支 Unit 现场调研产出**，不再预烘焙进所有提示词。

### 7.2 通用机制（与领域词无关）

1. **领域分支（生产型大分支）判定**（`flow/quad_decomposition.py`）：深度=1（根的直接子 Unit）且 `kind ∈ {build, integrate}`，并且交付面大——`write_set`/交付物条目 ≥2，或 C4 规模预估 `tokens≥200000 / calls≥20`。真实首轮产物验证：`render`/`script-audio` 命中（surface 5），`verify-docs`(deliver) 不命中；测试里的小假子单元（无 write_set、无大预估）不触发，避免破坏单产物小任务。
2. **生产型大分支不能走 direct 快车道**（`flow/quad_runner_micro.py`）：C1 选 `direct` 且未规划 explorer 时强制改 `standard` 并记 `unit.mode.grounded_required` 事件；这样它必须进入阶段汇总→C4 宏观规划，接受本地调研依据闸门（不会一步单会话把视频/音频/脚本压扁）。
3. **C4 本地调研依据闸门**（`flow/quad_runner_macro.py` + `quad_decomposition.grounding_split_problem`）：领域分支进入制作前必须满足以下之一——
   - 本 Unit 自己完成过 `explorer` 调研任务（控制面 task_runs 为准）；或
   - 通过 C4 拆出至少一个 `discover/reference/design` 调研设计子 Unit + 至少一个 `build/integrate` 交付子 Unit，且**每个交付子 Unit 沿 `depends_on` 传递依赖调研子 Unit**（先调研后制作，防止调研白做/制作凭空猜）。
   不满足时 `_grounding_reject` 写反馈退回重规划，**不消耗产品失败轮**（最多 3 次，之后转常规 C4 reject/失败保护），不调 C4 模型先省一次费；反馈只陈述「缺本地调研/设计依据」这一结构约束，不指定具体调研内容或步骤。
4. **调研/设计叶子确定性收口**（`quad_runner_macro._inquiry_leaf_ready` + `_macro_finish_unit`）：`discover/reference/design` 子 Unit 只有 explorer 任务且调研已完成时，跳过 Macro-Planner/C4 模型并直接完成；`quad_aggregation_flow._commit_staged_if_pending` 对「仅探索任务」的计划也跳过 assembler/C3 叙述复审，用确定性事实报告进入宏观规划（省掉调研分支的冗余会话与检查费）。
5. **拆分真正接管父级执行任务**（`quad_runner_planning._supersede_pending_executors`）：C4 拆分成立时，父级预排 executor 中**写集与任一子 Unit 重叠**的任务（或领域分支被调研+交付子 Unit 替代时的全部父 executor）从计划/task_runs 移除，父级只保留自己的整合任务或由 `_ensure_reverse_plan` 生成反向整合。修掉首轮「根 t2–t6 与 3 个子 Unit 重复劳动」的根因；写集不重叠的父级独有 executor（如基于子交付做系统集成）保留（5 个既有四层/父子协作测试回归验证）。
6. **外部搜索能力可见、可审计**（`core/capabilities.session_capabilities` + `quad_runner_session._record_session_capabilities`）：每 Unit 每角色首跑写 `unit.session.capabilities` 事件（`toolsets` / `web_search` / `terminal` / `external_driver` / `agent`）；角色工具集来自统一能力表（`explorer/executor/assembler` 默认含 `web,search`），调研分支的发现/交付任务因此能明确在审计里看到外部检索可用；配合调研子 Unit 的产出（来源、规律、工具、方案）形成可检查证据链。

### 7.3 测试与验证

- 新增 `test_quad_unit.py::test_domain_branch_grounds_locally_with_research_child_units`：真实跑通一条 mock 全链路——root C4 按领域拆出 2 个多产物 build 子 Unit → 子 Unit direct 被强制 standard → 首次 C4 `subdivide:false` 被本地调研闸门退回（不烧产品轮）→ 第二次拆出 `discover` 调研子 Unit + 依赖它的 `build` 交付子 Unit → 调研子 Unit 走 explorer/能力事件/确定性收口 → 交付子 Unit 完成 → 领域父级反向整合 → 根终审完成；断言树深≥2、每个领域都有调研子 Unit、父 executor 被接管、以及 `unit.session.capabilities` 中 explorer `web_search=true`。
- `test_task_brief_delivery.py` 改为验证「结构化目标只抽显式交付物，不再产生 `facts`/`user_expectations`/`experience` 提示词注入」；`test_prompt_pack.py`、`test_quad_unit.py` 其余 107 项在改动后全绿。
- 静态闸门与全量回归结果见本轮 `CHANGELOG.md` 条目。
- 诚实边界：本轮仍未重跑真实 doubao 任务，新机制经 mock 全链路 + 真实首轮 Unit spec 判定 + 静态/单测验证；调研分支的深度/数量由模型在结构约束下自主决定，不强制每个小产物都再拆；现有已运行 Topic 的状态/历史不被改写；严格沙箱对第三方 CLI 足迹、超时丢工作树、单家族 checker 降级等 §3 未解项仍在。
