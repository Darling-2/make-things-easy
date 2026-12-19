# 删除清单：过时/废弃/与设计冲突——删，不修

原则：与核心设计（Unit 树控制面 + 任意 agent + 外部供应聚合 + 不锁死）
冲突或偏离的部分直接删除，不投入修复。删除分三档，按数据安全排序。

## 已删除（本批）

| 对象 | 理由 |
|---|---|
| scripts/omniroute-shim.py | 自研模型代理与 magpie/LiteLLM 聚合设计冲突；且无鉴权开放代理是安全洞。供应聚合外包后无存在理由 |
| bin/agent-stack 个人机器残留（bot-desktop/bot-novnc/VNC 桌面） | 作者个人设备残留，与多 agent 系统无关，裸命令副作用来源 |
| bin 帮助中不存在的工具/文档引用（setup-tiers/add-omniroute/probe-*/ARCHITECTURE-V4） | 指向已删文件，帮助不可信 |
| flow/unit_runner.py（legacy Unit 引擎，2812 行）+ 18 个 legacy 专属测试 + scripts/eval_depth3.py | 用户确认无在跑任务（2026-12-19）；Quad 成为唯一引擎，legacy Topic 推进/重试/介入明确报错或拒绝留痕，不静默。home_ctx 夹具抽到 tests/unit/_home_ctx.py 保留 |
| scripts/eval_paper.py R1 历史对照臂 | 依赖已删 legacy 引擎，明确退役报错，只保留历史结果 |
| scripts/pipeline.py（经典管道，2967 行） | 自治落地改走 Quad intake：life.run_project 经 intake.submit(origin=autonomous) 立项 + quad_runner.run_once 推进，topic phase/terminal_outcome/paused_by 映射回旧 rc 语义（closed=0、部分/未收口=2、上游/后端不可用=4、failed=1）；decide_tier 迁移到 flow/tier.py，_toothless 直用 flow/plan_check；随之删除无消费者的面板旋钮 pipeline.stall_rounds/plan_cap_t0-t2/max_questions。Quad 成为唯一交付引擎 |

## 待删（条件成熟即删，不再修）

| 对象 | 规模 | 删除条件 |
|---|---|---|
| scripts/life.py 与 autonomy 的 Hermes 耦合段 | 4666 行 | 自治线改走执行壳/driver 后，Hermes 专属段删除；自治本身保留（探索者/管理者是设计核心） |
| quad_step_v1 字符串分支（32 处） | — | legacy 引擎删除后统一为单一引擎标识 |
| config/model-rank.json 等生成数据入库（584K） | — | 供应外包 magpie/LiteLLM 后，本地模型排序数据移出仓库 |
| dashboard 三页面并存（console/obs/flow） | 7970 行单文件 | 收敛为一张后删其余 |
| bin/agent-stack（bash，49 子命令） | 2058 行 | Python CLI 入口就绪后删除 bash 层（Windows 可用性） |
| systemd 单元硬编码 ~/agent-stack | 7 个 | install 按实际路径渲染模板后删硬编码版 |

## 不删（核心，继续强化）

Unit 树控制面、确定性验证/交付、执行壳与 driver 协议、agent 注册表与
每 Unit 路由、外部网关适配、attempt 账本与同预算基准、探索者/管理者提议、
预算配额、typed port、失败局部化。这些与设计一致，投入修复与强化。

## 判定规则（以后新增代码先过这关）

1. 与"任意 agent/API、不锁死"冲突的厂商硬编码 → 不写；已有的删。
2. 自研已有成熟替代的聚合/路由/tracing → 不写；已有的删，改协议接入。
3. 只服务作者一台机器的残留 → 删。
4. 为兼容已退役路径保留的分支 → drain 达标即删，不修。
5. 文档/帮助指向不存在的东西 → 删引用，不补造。
