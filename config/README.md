# 本机配置说明

本发布包故意不复制 Pi 上的个人模型、provider、Hermes profile、自主规则和运行参数。`stack.env.example` 只展示密钥环境变量的名称。

1. 先阅读根目录安装脚本与系统架构文档，确认目标机器满足 Hermes、Python、systemd 等依赖。
2. 敏感文件分区：`mkdir -p config/private && chmod 700 config/private`，复制 `stack.env.example` 为 `config/private/secrets.env` 并 `chmod 600`；该分区已被 Git 忽略。`stack.env.example` 列出了核心网关、控制台、直连供应商与消息平台所需的全部占位键名，未用到的保持空值即可。读取顺序唯一由 `agent_stack.config.secret()` 实现：进程环境变量 → `config/private/secrets.env` → 兼容旧路径 `config/stack.env`（优先级最低，可迁移后删除）。`DASH_TOKEN` 应使用强随机值：控制台包含提交、介入、关闭和限额修改等写操作。默认只监听回环；显式绑定 `0.0.0.0` 等非回环地址时必须提供该令牌，否则服务拒绝启动。
3. 如需自主实现者，从 `life.example.json` 复制为本机 `life.json`。样例关闭自动集成、限制目标路径为空，并只使用本机回环网关；填入真实模型和写入范围前先确认权限边界。`life.json` 已被 Git 忽略。
4. 要把某些角色交给外部 agent（HTTP 端点 / 系统外文件信箱），从 `agents.example.json` 复制为本机 `agents.json` 并按角色配置 `roles.<role>.driver`；不配置就是 `default: cli`，行为与旧版一致。协议见 `docs/AGENT-ADAPTER.md`。`agents.json` 已被 Git 忽略（可能含端点与鉴权环境变量名）。
5. `runtime.json` 控制 CLI 引擎与沙箱策略：`engine`（hermes / command）、`argv_template`、`session_id_regex`、`sandbox`（auto / required / off）。默认 `auto` 在 Linux 上仍 fail-closed 要求 bwrap，在无 bwrap 的平台显式降级。详见 `docs/RUNTIME-ADAPTER.md`。
6. Hermes 会话 profile：从 `hermes-profiles.example.json` 复制为本机 `hermes-profiles.json`（已被 Git 忽略）改 `execution_profile`；缺文件固定跑出厂 `worker`。按目标部署补齐模型路由与 Hermes profile 配置。不要直接复制另一台设备的个人配置。
7. 运行配置检查和离线测试，再进行受限的 Hermes 联调。

当前代码对缺失 JSON 配置有部分回退，但这不代表空配置能完成模型路由或自主运行。Provider 注册表和模型路由基线是无密钥的通用配置；外部 Gateway、模型凭据、Hermes profile 仍需在本机设置。

