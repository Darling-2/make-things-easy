# 便携插件架构：任意设备、任意 agent、任意 API

目标：不锁死。系统像插件一样装在任何设备上（电脑/服务器/树莓派/容器），
用这台机器上已有的 agent 与模型供应，厂商与模型升级不影响系统本身。

## 一条命令上手（新用户路径）

```bash
git clone https://github.com/Darling-2/make-things-easy.git
cd make-things-easy
python3 scripts/bootstrap.py --check   # 先看能力矩阵，零写入
python3 scripts/bootstrap.py           # 生成配置（不覆盖已有文件）
python3 scripts/flow.py submit "你的第一个任务" --origin human --name my-task
python3 scripts/flow.py run --topic my-task
```

bootstrap 做三件事：探测能力矩阵（平台/已装 agent/本地网关/MCP 声明/
配置状态）、按探测结果生成 config/agents.json（已存在绝不覆盖，
`--force` 先备份）、config/private/secrets.env 只增不删合并模板键。
它不装 Hermes、不 enable 自治、不假设 bash/systemd，Windows 同样可跑。
`install.sh` 是给已装 Hermes 的老部署重新应用定制的脚本，不是新用户
前置条件。随时可跑 `agent-stack agents` 或
`python3 -m agent_stack.apps.discovery --json` 看当前设备能力矩阵。

## 三层解耦

```
Unit 树（控制面：分解/预算/验证/交付）   ← 本系统，只认契约
   │  spec.agent / cognitive_type / 角色路由
Agent 层（claude/codex/hermes/gemini/opencode/aider/任意 CLI·HTTP·信箱·API）
   │  各自协议或经聚合网关
模型供应层（magpie / LiteLLM / OpenRouter / Ollama / 任意 OpenAI 兼容端点）
```

- **控制面不认厂商**：只认工作契约（deliverable/acceptance/interface/ports）
  与执行壳协议（RunRequest/RunResult）。换 agent 不改流程。
- **Agent 层可发现**：`agents/registry.build_registry()` 合并 PATH
  发现与 config/agents.json 声明；配置驱动可用性如实判定
  （endpoint 没配、二进制不在 PATH 都标不可用并给原因）。
- **每 Unit 选 agent**：`spec.agent` 指定，优先级 Unit > 角色 >
  `fallbacks` > 默认，经 `registry.route()` 路由；指定者不可用时
  显式降级（`degraded` + `tried` 链进转录），无 fallback 时
  fail-closed 点名，绝不静默换人。例：第一个 Unit 用 claude、
  第二个用 codex、checker 用 hermes——三者 argv 形状各走各的
  manifest（见下），不是同一个引擎换名字。
- **供应层外包聚合**：模型池化/协议翻译/额度/故障转移交给成熟项目——
  magpie（本地网关 :3425）或 LiteLLM（proxy :4000）、Ollama、
  OpenRouter 或任意 OpenAI 兼容端点。本系统带鉴权探测
  （`gateways/model/external_gateway.probe`，密钥名统一：
  magpie=`MAGPIE_KEY`、litellm=`LITELLM_API_KEY`，只报有无不回显），
  `/models` 元数据（上下文长度/工具支持）存在才记、缺失标 unknown
  不编造；预设可生成 provider/driver 条目（`provider_entry` /
  `driver_entry`），不是孤儿展示层。api 驱动条目可只写
  `"provider": "magpie"` 引用预设，endpoint 与密钥名运行时从
  预设补（显式字段优先，未知 provider 拒绝）；密钥与模型主路
  同源读取（环境 → secrets.env → stack.env），不再有
  「主路读得到、api 驱动读不到」的双口径。

## CLI agent manifest（加新 agent 零核心改动）

本机 CLI agent 的启动形状是数据（`agents/manifests.py`）：内置清单
覆盖 claude/codex/gemini/opencode/aider/goose/crush/qwen/kimi/hermes，
每家一份 `argv_template`（占位符 `{prompt} {model} {resume} …`，
条件展开 `{"when": "model", "argv": [...]}`）。三级覆盖：
驱动条目字段 > config/agents.d/<name>.json 用户 manifest > 内置。
新 CLI agent = 在 agents.json 写一条带 `command`/`argv_template`
的驱动，或丢一份 agents.d 文件，不改核心代码。模板缺 `{prompt}`
直接拒绝，不猜提示词传递方式。

诚实标注：内置模板按各工具公开的 headless 用法写，
`template_source="builtin-unverified"`——未经逐家真机验证；
`discovery --probe` 的版本探测只证明二进制在、版本可读，
不证明 flag 语义与登录态。厂商改 flag 时改配置覆盖即可，
不等系统发版。真机留证靠 opt-in 冒烟（见下「真机冒烟」）。非 Hermes 本机 CLI 自带模型供给：不占本机模型
租约，但仍套本机沙箱（隔离责任不外包给 agent 自觉）。

## 厂商更新免疫（能力探测与参数协商）

- **API 参数协商**：网关 400 点名 `temperature`/`tools`/
  `response_format` 时摘除重试，`max_tokens` 改名
  `max_completion_tokens`；结论按 (endpoint, model) 缓存，
  后续请求直接用协商后形状。推理模型拒 temperature、新模型
  改参数名这类演进自动吸收，不整轮判死。
- **原生工具调用优先**：ApiAgent 工具开启时发原生 `tools`
  schema（含 MCP 工具的 inputSchema），`tool_calls` 执行后以
  `role=tool` 回填；网关拒 tools 时协商降级回文本 JSON 协议。
  分段 content（列表型）正常拼接；completion id 不再冒充
  会话续跑锚。
- **MCP 工具生态**：stdio 与远程 Streamable HTTP（JSON/SSE
  双响应、session id 回带）同一 client 面；协议版本协商接受
  对端新版（缺失才拒）；server 子进程 env 白名单（宿主密钥
  不全继承，声明里 `${VAR}` 显式引用才给）；工具提示注入
  参数 schema 摘要；发现缓存键含声明哈希，改配置立即失效；
  每次调用过控制面审计。生态 `.mcp.json` 可一键导入：
  `python3 scripts/bootstrap.py --import-mcp <path>` 合并声明
  但一律 `enabled: false`（导入外部代码声明不等于授权运行，
  审查后人工启用），同名冲突跳过不覆盖，env/headers 里的
  明文密钥警告点名（只报字段不报值），`--check` 可先预演。
- **配置 schema 版本与迁移**：agents.json 带 `schema_version`
  （bootstrap 生成即写入，当前 1）；无版本旧格式按 1 兼容，
  高于本版的未来格式运行时 fail-closed 拒绝猜测。
  `python3 scripts/bootstrap.py --upgrade` 把现有配置迁移到
  当前格式（补版本、旧密钥名 `MAGPIE_API_KEY` 归一
  `MAGPIE_KEY`、`opts.mcp` 误放上提顶层），先备份
  `.bak-<时间戳>` 再写，幂等、已最新明说无事可做。
  `config validate` 报告版本状态（缺失=旧格式警告提示迁移，
  未来版本=错误），并对未知字段、`opts.mcp` 误放、密钥名
  别名不一致等给出警告点名，不再静默吞坏配置。

## 任意设备

- 运行时 Python 标准库 only：有 Python ≥3.10 就能跑控制面。
- Linux 有 bwrap 沙箱全能力；macOS/Windows 控制面+编排+外部驱动，
  沙箱显式降级。systemd 是可选部署形态，不是前提；无 systemd 时
  `scripts/flow.py run` 单步推进、gateway/dashboard 独立起。
- 数据根可配（AGENT_STACK_HOME/TOPICS），仓库不存运行状态。

## 设备迁移（换机器零手抄）

`python3 scripts/bootstrap.py --export bundle.json` 把可移植
配置打包单个 JSON（`export_version=1`、导出时间、来源平台）：
agents.json 全文、config/agents.d/ 全部用户 manifest、
secrets.env **键名清单**、已发现 agent/网关能力矩阵摘要。
密钥**值**绝不导出（配置里误放的明文密钥字段导出时抹掉并
点名）、绝对路径脱敏（配置根→`<config-root>`、家目录→`~`，
不带用户名）。新设备 `python3 scripts/bootstrap.py --import
bundle.json` 落盘：已有文件不覆盖、冲突逐项报告跳过
（`--force` 先备份 `.bak-<时间戳>` 再覆盖）、secrets.env 按
导出键名只补空键待重填、导入后与本机能力矩阵对比——导出时
声明的 agent/网关本机缺失时点名并给 fallback 建议（装它、
fallbacks 显式降级或改 default）。`--check` 只预演；导入包
版本高于本版 fail-closed 拒绝，坏 JSON/缺字段点名。
边界：只迁**配置**，不含 topics/life 运行数据与交付物——
数据迁移另走备份，不混进配置包。

## 真机冒烟（把「未证明」一键变成留证）

`python3 -m agent_stack.apps.discovery --smoke`（或
`python3 scripts/bootstrap.py --smoke` 转发同一实现）：
逐个已发现 CLI agent 用 manifest 模板在临时空目录跑最小提示
（只回复 OK，不含用户数据）、每个活网关选第一个模型发一条
最小 chat、每个已启用 MCP server 数工具，结果进能力矩阵
`smoke` 分区（rc/耗时/回复摘录封顶 200 字/成败跳过汇总）。
冒烟费 token、起进程，所以默认绝不跑——未显式 `--smoke` 时
分区如实标 skipped。单项超时 `--smoke-timeout`（默认 60 秒，
超时杀进程组、不重试）；`--smoke-out <path>` 存留证 JSON
（平台 + smoke 分区，无密钥、无完整输出，给了即隐含
`--smoke`）。任一项失败退出码 1。native agent（hermes）无
argv 模板，冒烟标 skipped 不冒充原生路径已验证；disabled
的 MCP server 不会被冒烟启用。

## 未证明项（如实）

- 内置 CLI 模板未逐家真机验证（见上）；Claude/Codex 同树混跑
  已有假二进制端到端测试，真机混跑待实测。在装有这些 CLI 的
  机器上跑一次 `--smoke --smoke-out` 即可留证，仓库内尚无
  此类留证文件。
- magpie/LiteLLM/Ollama 带鉴权 probe 与参数协商经本地假网关
  契约测试验证；真网关最小 chat 已可由 `--smoke` 留证，
  尚未在真机跑过。
- MCP 真第三方 server 已实连留证（2026-12-22）：官方
  @modelcontextprotocol/server-filesystem 经 npx 启动，
  discover 18 个工具、list_directory 调用返回正确结果；
  实连同时暴露 env 白名单剥代理变量的问题，已补出网必需项。
  远程 Streamable HTTP 真 server 实连尚未留证（本地假 server
  契约测试覆盖 JSON/SSE/session）。
- pip/pipx 分发已做：wheel 经 data-files 带 config/roles/dashboard
  出厂资源（share/agent-stack），`agent-stack-bootstrap` entry point
  物化到用户配置目录并生成配置（本地 venv 实装验证）；但 flow
  推进器（scripts/、bin/）未入包，包形态还不能直接跑任务，
  其余入口需 AGENT_STACK_ROOT 指向用户配置目录。

## 未来裕量（防锁死规则）

1. 协议优先于 SDK：只依赖 OpenAI 兼容协议、MCP 与 CLI argv，
   不 import 任何厂商 SDK。
2. 描述符/契约带 schema 版本、未知字段容忍、缺字段不编造。
3. 能力探测与协商优先于名字判断：不写 `if agent == "某厂商"`
   的流程分支；厂商差异收进 manifest/协商缓存。
4. 供应与执行双可换：agent 可换、网关可换、模型可换，任一层升级
   不要求其他层改代码；降级必须显式可见。
5. 新执行形态（A2A/远程 MCP/远程沙箱等）以新 driver type 接入，
   旧 driver 保持兼容。
