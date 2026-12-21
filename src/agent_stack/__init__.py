"""agent_stack —— 树莓派上的多智能体自主系统。

分层（依赖只能向下，AST 锁死：scripts/arch-map.py --check）：

    contracts/   数据形状，零依赖
    ports/       IO 边界：exec / state / clock / event / session
    runtime/     沙箱、特权、容量、会话判活、优雅停止
    gateways/    model / message / external 三条对外通道
    agents/      一角色一文件，不知道流程
    flow/        编排：状态机、返工环、并行、Epic、自主、介入
    apps/        控制台数据层（只读）与活动流水
    ops/         引擎判定、租约、节律、审计、文档/卫生检查
    store/       topic / 工作流 / 会话 / outbox 持久化
    llm/         gateways/model 的兼容入口，不是第二套实现
    limits.py    面板旋钮合法域；config.py 唯一配置入口

为什么要有这一层：原来 39 个脚本平铺在 scripts/ 里，应用、运维、内核、
执行边界混在一起；模型供应散在 5 个地方（life.chat / pipeline.pick_model /
model-allocator.py / lib/apply-config.py / bridge.run_agent），
其中 pick_model 甚至是**用正则解析另一个脚本的文本输出**来选模型。

现在所有模型访问都走 `gateways/model`（`llm/` 是它的兼容入口），
其他模块不再直接碰 HTTP、不再解析别的脚本的输出。

冷启动地图见仓库根 AGENTS.md；现状架构全文见 docs/ARCHITECTURE_ZH.md。
"""

__version__ = "6.80.1"
