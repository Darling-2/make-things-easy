# 验证记录（VERIFY）

日期：2026-12-29
工作目录：`<repo-root>`
环境：`conda run -n make-things-easy python`（项目 conda 环境；不使用系统 Python，不安装新依赖）
约束：本任务未修改任何仓库源码/测试/配置，未 commit/push/切分支；仅在 `docs/research/integration-20261229/` 写入本目录产物，并在 `/tmp/integration-harness/` 独立副本运行原型。

## 1. 离线联调 harness 原型

- 原型文件：`/tmp/integration-harness/scripts/integration-harness.py`（独立副本，未写入仓库 `scripts/`；补丁见 [changes.patch](changes.patch)）
- 运行命令：
  ```bash
  cd <repo-root>
  AGENT_STACK_REPO=<repo-root> \
    conda run -n make-things-easy python /tmp/integration-harness/scripts/integration-harness.py
  ```
- 结果：**PASS 27 / FAIL 0**（退出码 0）
- 实际覆盖断言（节选完整 stdout 摘要）：
  - `[1] Agent Card / 鉴权声明`：3 项通过（缺 description/url 503；bearer 声明一致时 200；card 不冒充未实现能力）
  - `[2] Slack Events API / Slash Command`：6 项通过（challenge、合法 event 建 topic 且 <3s、同 event_id created=False 同 topic、坏签名 401、slash form 验签 ephemeral）
  - `[3] GitHub webhook 签名与 delivery 幂等`：3 项通过（验签受理、同 delivery 重投 created=False、坏签名 401）
  - `[4] A2A client ↔ push receiver`：9 项通过（fetch_card、未知 skill 预检、message/send working、pushNotificationConfig url+token、tasks/get completed、push 落账、重放 duplicate、无 token 401、账本单行）
  - `[5] outbox 幂等/退避/死信`：6 项通过（入队 queued、同幂等键同一行、claim 预增 attempts、失败退避 next_attempt_ts、退避未到 claim=None、max_attempts 转 dead 保留 last_error）
- 原型自身限制：只验证本地离线真实模块链路；未启动真实外网、未验证真实 Slack/GitHub/A2A/IdP；不把未实现的 v1.0.1 协议或服务端任务入口写成通过。

## 2. 原型 patch 校验

- 生成方式：独立副本目录 `/tmp/integration-harness` 内 `git diff --no-index /dev/null scripts/integration-harness.py` 导出到 [changes.patch](changes.patch)。
- 校验命令与结果：
  ```bash
  cd <repo-root>
  git apply --check docs/research/integration-20261229/changes.patch
  # 退出码 0（PATCH_OK），未实际 apply，工作树源码保持未改动
  ```
- patch 内容为新增文件 `scripts/integration-harness.py`（400 行），不是对仓库现有文件的修改；当前仓库 `scripts/integration-harness.py` 不存在（`git status --short docs/research/integration-20261229` 仅显示本目录未跟踪）。

## 3. 要求的仓库闸门

### 3.1 `tests/test-architecture.py`

- 初次运行（本目录文件写入过程中 `VERIFY.md` 尚未创建时）出现 1 条失败：`[A15] 文档里的链接必须指向真实文件` 指向本目录 `VERIFY.md`（因为该文件当时还未写完），其余 `通过 49 / 失败 1`。
- 写入 `VERIFY.md` 后最终复跑结果：**通过 50 / 失败 0**，退出码 0（`docscheck 计数闸正向：当前文档计数与实测一致`、`hygiene 上帝文件闸正向：存量豁免内无增长` 均通过）。
- 结论：本任务在目标目录新增的 Markdown 相对链接均指向同目录真实文件，无新增失败；与上轮其他 agent 并行修改后的仓库状态相比，本次没有引入失败。

### 3.2 `scripts/lint.py`

- 运行命令：`conda run -n make-things-easy python scripts/lint.py`
- 最终结果：`lint_rc=0`，输出 `✓ 静态检查通过（417 个文件）`。
- 结论：无新增 lint 失败（本次未改源码，检查通过）。

### 3.3 `scripts/docscheck.py`（附加复核）

- 运行命令：`conda run -n make-things-easy python scripts/docscheck.py`
- 结果：`docs_rc=0`，输出 `文档与 CLI 一致（子命令与选项都能在 bin/agent-stack 找到）`。
- 结论：本目录文档新增链接/内容未破坏文档闸门。

## 4. 来源与可核验性

- 所有外部来源见 [SOURCES.md](SOURCES.md)，访问日期均为 2026-12-29；包含 A2A v1.0.1/v0.2.1 官方规范与 proto、A2A Releases、A2A/MCP 官方对比、MCP 2026-07-28 规范/Streamable HTTP/Authorization/Tools/Agents IG、GitHub webhook 三页、Slack 签名/Events/HTTP Request URLs/slash commands、Microsoft Transactional Outbox/Idempotent Consumer、Debezium Outbox Event Router、AWS SQS at-least-once/DLQ/backoff-jitter、IETF Idempotency-Key draft、Stripe idempotent requests，共 26 组可核验来源（超过要求的至少 8 条）。
- 所有代码对照均在 [PROTOCOL_GAP.md](PROTOCOL_GAP.md) 中给出 `file:line`（例如 `agent_card.py:65`、`scripts/agent-gateway.py:401/783-810`、`a2a_client.py:919/1227/1285`、`a2a_push.py:136-215`、`triggers.py:1031-1042`、`delivery_outbox.py:90/681-701`、`delivery_dispatch.py:279-295`）；未修改源码，无自造测试结果。

## 5. 未证明 / 未联调项（诚实边界）

- 未访问真实 A2A 远端、真实 MCP server、真实 GitHub/Slack/Linear 平台、真实 OAuth IdP；未发外网 webhook 或运行 systemd 服务。
- 协议版本结论基于 2026-12-29 访问的官方规范/文档；A2A v1.0.1 规范页面顶部横幅显示 1.0.0 的站点不一致已在 [SOURCES.md](SOURCES.md) 标注。
- A2A 服务端任务协议、v1.0.1 wire 兼容、Webhook 异步 ACK/真实平台鉴权桥、outbox DLQ 重放等均按“缺口/建议”记录在 [PROTOCOL_GAP.md](PROTOCOL_GAP.md) 与 [REPORT.md](REPORT.md)，未实现也未伪造验证。
