# 本机配置说明

本发布包故意不复制 Pi 上的个人模型、provider、Hermes profile、自主规则和运行参数。`stack.env.example` 只展示密钥环境变量的名称。

1. 先阅读根目录安装脚本与系统架构文档，确认目标机器满足 Hermes、Python、systemd 等依赖。
2. 敏感文件分区：`mkdir -p config/private && chmod 700 config/private`，复制 `stack.env.example` 为 `config/private/secrets.env` 并 `chmod 600`；该分区已被 Git 忽略。`stack.env.example` 列出了核心网关、控制台、直连供应商与消息平台所需的全部占位键名，未用到的保持空值即可。读取顺序唯一由 `agent_stack.config.secret()` 实现：进程环境变量 → `config/private/secrets.env` → 兼容旧路径 `config/stack.env`（优先级最低，可迁移后删除）。`DASH_TOKEN` 应使用强随机值：控制台包含提交、介入、关闭和限额修改等写操作。默认只监听回环；显式绑定 `0.0.0.0` 等非回环地址时必须提供该令牌，否则服务拒绝启动。
3. 如网关地址与出厂默认不同，可从 `life.example.json` 复制为本机 `life.json` 覆写 `gateway_url`（只使用本机回环网关示例）。其余运行参数分别在 `limits.json`、`agents.json` 与 `runtime.json` 中配置。`life.json` 已被 Git 忽略。
4. 要把某些角色交给外部 agent（HTTP 端点 / 系统外文件信箱），从 `agents.example.json` 复制为本机 `agents.json` 并按角色配置 `roles.<role>.driver`；不配置就是 `default: cli`，行为与旧版一致。协议见 `docs/AGENT-ADAPTER.md`。`agents.json` 已被 Git 忽略（可能含端点与鉴权环境变量名）。
5. `runtime.json` 控制 CLI 引擎与沙箱策略：`engine`（hermes / command）、`argv_template`、`session_id_regex`、`sandbox`（auto / required / off）。默认 `auto` 在 Linux 上仍 fail-closed 要求 bwrap，在无 bwrap 的平台显式降级。详见 `docs/RUNTIME-ADAPTER.md`。
6. Hermes 会话 profile：从 `hermes-profiles.example.json` 复制为本机 `hermes-profiles.json`（已被 Git 忽略）改 `execution_profile`；缺文件固定跑出厂 `worker`。按目标部署补齐模型路由与 Hermes profile 配置。不要直接复制另一台设备的个人配置。
7. 运行配置检查和离线测试，再进行受限的 Hermes 联调。

当前代码对缺失 JSON 配置有部分回退，但空配置无法完成模型路由或自主运行。Provider 注册表和模型路由基线是无密钥的通用配置；外部 Gateway、模型凭据、Hermes profile 仍需在本机设置。

## 文件地图

| 文件 | 类别 | 用途 |
|---|---|---|
| `limits.json` | 冻结区出厂值（7 组共 64 个旋钮，合法域见 `src/agent_stack/limits.py`） | 并发/预算/闸门/循环等全局旋钮；`agent-stack config explain <key>` 查生效域，`validate --strict` 校验 |
| `frozen.json` | 冻结区 | 代理不可自动改动的路径 glob（合约/端口/运行时/存储/检查者/合并器等） |
| `runtime.json` | 运行时策略（示例/校验 schema `schemas/runtime.schema.json`） | CLI 引擎模板、session 正则、sandbox 策略（auto/required/off） |
| `scheduler.json`、`selfheal.json` | 冻结区/运维 | 调度节律与自愈策略 |
| `actions.json` | 动作定义 | 受限控制台/运维动作白名单 |
| `models.json`、`providers.json`、`model-rank*.json`、`model-limits.json`、`model-provenance.json`、`rateplan.json` | 模型供给 | 目录、provider 注册、能力榜/家族、限额、生成数据 provenance、费率计划 |
| `agents.example.json` | 需复制为本机 `agents.json`（已忽略） | 执行壳/驱动声明（`schema_version` 高于当前会 fail-closed） |
| `life.example.json`、`hermes-profiles.example.json` | 需复制为本机文件（已忽略） | `gateway_url` 覆盖示例；Hermes profile 映射 |
| `tool-approval.example.json`、`triggers.example.json`、`a2a-delegates.example.json` | 可选集成（默认关） | 工具审批策略、多触发源 intake、A2A 委派 |
| `webhooks.json`、`webhooks.example.json` | 可选集成（出厂 `enabled=false` 且随库入库） | 出站交付 webhook 通道：HMAC 签名/时间戳防重放、稳定幂等键、有限退避重试、禁重定向、SSRF 防护；密钥仅 `env:`/`secret:` 引用，见 [../docs/OUTBOUND_WEBHOOK_ZH.md](../docs/OUTBOUND_WEBHOOK_ZH.md) |
| `stack.env.example` | 密钥占位模板（只列键名） | 复制到 `config/private/secrets.env`（0700/0600，已忽略） |

`providers.json` 的 `free_default: false` 表示该供应商未明确标记为免费的模型都按收费处理；旧 `model-rank*.json` 快照中的 `free: true` 不能覆盖它。只有逐模型显式 `free: true` 才能作为免费证据。LLM7 当前注册为需 `LLM7_TOKEN` 的直连供应商；2026-12-27 实时目录没有免费档，所列模型均有正单价。目录和价格可能变化，运行前应重新核实供应商实时目录，不能把静态 rank 快照当成计费凭据。

