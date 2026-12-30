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
