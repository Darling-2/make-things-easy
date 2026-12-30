# 新手指南：十分钟跑通第一个任务

人只记八个动词：`setup / submit / cockpit / watch / pause /
resume / steer / result`（加验收 `accept/reject`、修订 `amend`）。

一条路走到底（demo 看它能跑 → 生成配置 → 体检确认 → 提交 →
推进 → 驾驶舱 → 验收）：

```bash
git clone https://github.com/Darling-2/make-things-easy.git
cd make-things-easy
python3 scripts/demo.py                # 30 秒零密钥演示：先看控制面真能跑
python3 scripts/flow.py setup --init   # 按本机已装 agent 生成配置（不覆盖、不碰密钥；探测不到 agent 会明说装什么）
# 等价的完整版：python3 scripts/bootstrap.py（另合并 secrets.env 模板键；--check 只读预演）
python3 scripts/flow.py setup          # 体检确认：能不能开始、先敲哪一条
python3 scripts/flow.py submit "在当前目录生成一份 README 草稿：说明这个项目做什么、怎么运行，写完后列出你实际验证过的命令" --name first-task
python3 scripts/flow.py run --topic first-task   # 推进一轮（submit 只受理不推进；或 run --loop 常驻自动接手）
python3 scripts/flow.py cockpit        # 在干什么/卡在哪/花多少/需要你什么
python3 scripts/flow.py watch first-task
python3 scripts/flow.py result first-task
python3 scripts/flow.py accept first-task        # 满意就验收
# 不满意：python3 scripts/flow.py reject first-task --reason "哪里不满意"
```

> `install.sh` 不是新用户安装入口：它是把定制重新应用到**已有
> Hermes 部署**的运维脚本（硬要求预装 Hermes + 网关密钥）。
> 新用户走上面这条路，不要先跑它。

中途想改主意：`pause first-task --instruction "新要求"` 后
`resume first-task` 按新要求重规划；只补一句用
`steer first-task "优先保证跨平台"`；改目标/加硬约束用
`amend first-task --constraint "必须支持 Windows"`（版本化落账）。
网页版驾驶舱：`python3 scripts/agent-dashboard.py --port 9200`
后打开 `/cockpit`。

## 示例任务（从易到难，照抄改目标即可）

1. 文档：`submit "给这个仓库写一份 CONTRIBUTING 草稿，包含本地验证命令并实际跑通"`
2. 调研：`submit "对比三种本地向量数据库的许可证、维护状态与嵌入式支持，给出选型建议和证据链接"`
3. 工具：`submit "做一个整理下载目录的工具：按类型归类、重名不覆盖、必须跨平台，附测试"`
4. 改造：`submit "把这个项目的配置加载统一成一个模块，保持行为不变，全部测试通过"`

写目标的诀窍：说清交付物、硬约束、怎么算完成。系统会把它落成
任务书（brief）供规划/执行/终审对照；不满意的验收标准用
`amend` 修订，不要靠聊天里反复强调。

---

# 原理：一条消息如何变成最终交付

## 先理解三个入口

1. **普通聊天**：用户在 Telegram、WeCom 等渠道发消息，Hermes Gateway 按普通助手方式直接处理。这类消息未必创建任务，也未必进入多智能体流程。
2. **复杂任务**：Hermes 调用 `stack_submit`，或用户从 CLI 提交任务。系统把任务登记为 Topic，再由后台 Quad 引擎接手。提交时可带 `request_id` / `reply_to`；Topic 终态后系统把交付摘要和产物清单写进 `delivery-outbox`，外部用 `stack_deliveries` 取回、`stack_delivery_ack` 确认。
3. **Agent 间消息**：`agent_tell` / room 消息进入独立的消息队列，由 bridge 唤醒 Hermes profile。这是即时通信路径，不等于创建一个 Quad 任务。

自主管理者和探索者也可以在系统空闲时发现问题并提出任务。提案经过准入后仍走同一个 Intake 和任务运行管线，因而保留自主线，但不会绕开预算、权限和审查规则。

## 复杂任务的完整路径

### 1. Intake：登记、限流、建立工作区

外部 `stack_submit` 先经过 Gateway 的准入、配额与请求检查，再进入 `flow.intake.submit`。CLI 和自主提案使用同一 Intake，只是来源标签不同。Intake 创建 Topic 元数据、工作目录和 Quad 根单元（初始状态 `INIT`），并由 `flow/task_brief.py` 确定性生成**任务书** `brief.json` / `BRIEF.md`：任务类型、交付物与验收标准、约束、默认假设、质量 rubric 与完成定义。之后 C1/C4/F1 都对照同一份合同；用户可用 `agent-stack brief <topic>` 查看系统如何理解目标。

### 2. 唯一执行循环领取任务

`agent-flow.service` 持续运行 `flow.py --loop`。`flow.runner` 选择符合优先级、依赖和容量条件的 Topic，并通过内核 `flock` 获取执行 lease，避免两个主循环同时推进同一任务。`loop.lease` 的 JSON 只保留最后一次写入记录，不证明进程仍持锁；锁是否获取成功以 `claim()` 的结果为准。Engine Router 根据 Topic 的 `engine_version` 把新任务送入 Quad 引擎；legacy 引擎已删除，旧 Topic 只保留账本、不再推进（`intake.retry` 明确拒绝，需要以 Quad 重新提交）。

### 3. 从根向下探索并决定拆分

Quad runner 找出当前可运行单元，检查取消/人工介入状态与依赖，然后按 wave/capacity 限制调度。一个单元依次经过：C1 微观计划、探索 + C2、聚合 + C3、宏观决策 + C4；叶子执行完再过 E1，根节点在提交给用户前过 F1 终审。C1 决定 task 数（≤32，每个 task 是一条独立 explorer/executor 会话）与并行度（默认开启、上限 8）；同阶段无依赖 task 并行跑，全部收口后只调一次 C2 或 E1 闸门（不按 task 分设多个检查者；跨 Unit 的 ready 波也可并行）。C2 只判前期探索，没有探索任务就跳过；E1 只判执行产物；C4 只判“继续拆 / 转执行 / 收尾”，不是终审。C3 是聚合汇总（收产物、写报告/证据并过 assembly 闸门），`build_handoff` 生成的 `unit_handoff_v1` 只是给父级的完成摘要，不是会话交接；会话 handoff 发生在执行壳：同会话压缩次数达到阈值后，用交接包起新会话顶替同一会话槽。探索结论、证据和工作区变化被保存，父任务会把目标、约束和可用上下文传给子单元。

如果 C4 认为目标还可合理拆分，父单元通过 `subdivide` 的 `children` 数组一次创建一个或多个（至少 2 个）子单元并等待它们；子单元也重复“探索—拆分”过程。拆分不再设固定树深，但要求至少 2 个可独立交付的子目标，并检查剩余 Unit 预算、显式深度与经济学上限（由 Topic 的真实 calls/tokens/时长推导）；每 Unit 只做一次宏观细分，之后由执行期动态委派追加。无法继续分解、判定为原子任务或预算不够时，该单元成为叶子并切换到执行。

### 4. 依赖控制并行

同一父级子单元可声明依赖。只有依赖已成功的单元才进入 ready wave；依赖单元等待前置结果。wave 大小受运行配置与容量控制。失败依赖会向上传播为失败，避免父单元永久等待。

项目级单工作区下，**写会话按写集并行**：写集不相交的 task/Unit 可以同时改同一棵树；只有写同一个文件/目录的才排队。规划、审查等 read-only 阶段始终可并行。不同 Topic 有独立工作区和锁目录，文件层互不影响。跨父级的全局依赖仍受 DAG 约束。因此，“有 DAG”不等于“所有工作都已并行”，但独立部分确实会并行。

### 5. 从叶子向上执行与汇总

每个 Unit 都先探索、再执行，不只是最底层子叶执行一次。父 Unit 在子 Unit 完成后也会进入自己的执行阶段：它读取子交付，产出父级自己的集成/交付文件，而不是只做转发。执行按授权的工作范围修改**整个项目共用的隔离工作区**；写集不相交的会话可以并行，相交的按路径锁排队。代码路径通过 E1、write-set/提交检查及沙箱边界验证后，改动进入项目工作区的 git 历史。子单元的报告、证据和交付信息回传父级，父级再经过聚合与 C4 决策。这个过程逐层向上，直到根单元形成整体交付。

上下文既包括继承的目标/约束，也包括探索结果和子交付物。当前子交付报告会以内嵌文本方式带给父级，存在上下文膨胀风险；稳健做法应是短摘要加可校验的工件引用。

### 6. 最终审查、关闭 Topic、呈现结果

根节点完成聚合与 C4 决策后，先跑一次 **F1 交付前终审**（全项目唯一一次独立终审）。F1 之前，控制面的 `flow/delivery_standard.py` 先算确定性交付评分卡：任务书完整、报告含标准四节（结论/交付物/验证/限制）、聚合证据可读、产物 sha256 逐字节一致、存在运行级验收信号、Unit 树无失败成员；必需项未达标会直接带缺陷打回，不烧一次模型终审。F1 通过后，Topic 状态被更新为完成或失败，系统先把交付包集中到 `~/deliverables/<topic>/`（含 `RESULT.md` 结果卡、`BRIEF.md` 任务书、`report.md`、`scorecard.json`、`manifest.json` 与 `files/`），再把摘要、产物哈希和验证结论写进 `delivery-outbox`。用户用 `agent-stack result <topic>` 直接看结果卡；外部入口用 `stack_deliveries(reply_to)` 取回执，因此不需要反复轮询 Topic 或去控制台翻记录。

## 角色与服务各做什么

- **Hermes Gateway / 插件**：接消息、调用工具、承载角色会话和模型访问。
- **Intake / TopicStore**：登记任务、归属来源、建立状态和工作区。
- **Agent Flow / Quad Runner**：单一的任务推进主循环，建树、排依赖、推进状态机。
- **角色适配器**：Manager 负责管理/复核，Explorer 找信息和新思路，Planner 规划，Executor 改动，Checker 审核，Assembler 汇总，Scribe/Handoff 负责记录和交接。Checker 由控制面调用，生产者不能给自己派审查；跨模型家族盲审暂未强制。
- **模型 Router / Allocator**：按任务类型、供应情况和预算选择可用模型。真实路由取决于本机配置。
- **SQLite/文件状态**：保存 Topic、Unit、会话、队列、handoff、事件和运行记录。
- **Sandbox / 项目工作区**：一个 Topic 一个隔离工作区；写集不相交的会话并行，相交的排队；提交闸拒绝超出 write-set 的改动。
- **Supervisor / Dashboard**：监督服务与恢复故障、提供状态查询；Dashboard 展示过程，不替代最终审核。
- **Autonomy Manager / Explorer**：在独立后台服务中产生自主提案，经 Intake 进入同一运行管线。

## 目前能力边界

系统已经具备递归单元树、项目级隔离工作区、叶子执行、结果向上汇总、兄弟级依赖与容量受限调度的核心形态，但它还不能保证任意复杂大型任务都被正确拆分。拆分不再设固定树深，但依赖“至少 2 个可独立交付子目标”的质量判断和真实资源预算；任务质量仍依赖模型、输入质量、约束提取、上下文容量和检查器有效性。项目级单工作区用写集锁换来了隔离与可归因；独立部分可以并行，真正冲突的写才排队。请阅读[审计清单](AUDIT_FINDINGS_ZH.md)与[补全路线](ROADMAP_ZH.md)了解已知边界。

