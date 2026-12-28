# 安全配置与 GitHub 发布边界

> 核对基线：2026-12-28（v6.85.0 + 12-28 修复批次）；当前跟踪文件 **892** 个，`privacy-scan.py`（Git 跟踪口径）0 命中。开发机上 `--all` 仅会因被 `.gitignore` 排除的本地 `config/agents.json` 中的个人解释器路径产生 1 处预期命中，该文件不属于发布内容。

## 绝不提交

- API key、bot token、DASH token、cookie、SSH 私钥、认证 URL 或数据库中的密钥。
- `config/stack.env`、个人 Hermes profile、模型/provider 账户配置、真实的 mission/soul 私人规则。
- `topics/`、`life/`、`deliverables/`、状态数据库、handoff、聊天正文、日志、备份和截图。
- 私人研究、自动探索提案、个人资产路径、局域网服务地址、Pi 用户名和桌面认证信息。

`.gitignore` 是第二道保险，不能代替发布前审查。密钥应由目标系统 secret store 或权限为 `0600` 的本机配置注入。不要在命令行参数、shell history、Issue、CI 日志或终端截图中传递密钥。

## 敏感文件分区

- 密钥、令牌与个人信息放在 `config/private/`（目录 `0700`，文件 `0600`；`.gitignore` 已排除）：推荐文件 `config/private/secrets.env`，模板见 `config/stack.env.example`（已列出核心网关、控制台、直连供应商与消息平台的占位键名；`install.sh` 也写入这里）。
- 读取顺序唯一由 `agent_stack.config.secret()` 实现：进程环境变量 → `config/private/secrets.env` → 兼容旧路径 `config/stack.env`；空值视为未设置。不要在新代码里自己解析 env 文件。
- `AGENT_STACK_PRIVATE_DIR` 可把分区挪出仓库（例如加密盘挂载点）；沙箱会同时遮住该分区、`config/stack.env`、`config/.env` 与仓库 `secrets/`，模型写出的验证与实现命令读不到这些文件（目录用空 tmpfs 覆盖，文件用 `/dev/null` 覆盖）。
- `python3 scripts/bootstrap-check.py` 与 `agent_stack.config.secret_permission_issues()` 在 POSIX 上检查 group/other 权限位并给出 `chmod` 修复命令（Windows 走 ACL，不检查 st_mode）。
- 个人信息（邮箱、住址、身份证件等）与密钥一样只放 `config/private/` 或 `~/life/`（已被 git 忽略），不要写进 `config/*.json`、测试夹具或 `topics/`。

## 安全运行原则

- Gateway 与 Dashboard 默认只监听 loopback；通过经过认证的反向代理或安全隧道提供远程访问。
- Agent 接口（`scripts/agent-gateway.py`，默认 :9300）无 token 时只接受直连回环，
  带 `X-Forwarded-For` / `X-Real-IP` 的匿名请求会被拒绝；访问日志里的
  `?t=`/`?token=` 会被脱敏；并发上限 32、读写超时 30 秒，超限返回 503。
  对外提供服务时必须显式配置 token。
- 外部 agent 信箱（`mailbox` 驱动）是外部可写边界：任务 id 只允许单层安全
  文件名，结果里的产物只复制并哈希、绝不执行。信箱根只暴露给可信 agent。
- 任何外部发送、账户操作、支付、提权和公开发布动作需有单独策略和人工门。
- 沙箱隔离、Git write-set、模型授权是不同的防护层；write-set 不等于 OS 写权限。
- 对任务内容、模型输出和工件都按不可信输入处理；执行工具需超时、资源上限、审计和可恢复边界。
- CI 使用虚构凭据和临时目录。禁止在离线测试中自动调用真实 provider 或向外部渠道发消息。

## 上传前检查

先跑自动化闸门（与 CI 同一个脚本，命中即退出 1，证据已脱敏）：

```bash
python3 scripts/privacy-scan.py            # 扫 Git 跟踪的文件（GitHub 上可见的那份）
python3 scripts/privacy-scan.py --staged   # 只扫暂存区（pre-commit）
python3 scripts/privacy-scan.py --all      # 扫工作目录全部文件（含未跟踪）
```

规则住在 `src/agent_stack/ops/privacy.py`：私钥块、常见 token 前缀、`Bearer` 令牌、
个人 home 路径（`/home/<name>`、`/Users/<name>`、`C:\Users\<name>`）、私网 IP、
真实邮箱、以及被跟踪的敏感文件名（`.env`、`config/private/`、`config/stack.env`、
`secrets/`、`topics/`、`life/`、`deliverables/`、`*.pem`/`*.key`/`*.db`/`*.log` 等）。
`example.com` / `.invalid` / `/home/user` 这类占位符放行；报告只显示脱敏片段
（token 前 4 位、邮箱 `a***@domain`、路径 `/home/***`），不会把敏感值写进公开 CI 日志。

自动化闸门查的是"形状明确"的泄漏；仍然需要人眼确认的步骤：

1. 审查 `git status --short` 和 `git diff --cached --stat`，确认只有预期源码与通用文档。
2. 除上述正则覆盖外，再检查图片、日志、测试 fixture、Git 历史、子模块和大文件；
   截图也可能包含个人数据。
3. 运行离线测试与静态检查，确认没有意外访问 live 服务。
4. 如果敏感值曾进入 Git 历史，删除当前文件不够；应轮换密钥并清理历史后再公开。

本仓库 `main` 已同步到 GitHub 公开仓库；每次提交/推送前仍应在本地跑上述闸门，并在目标 GitHub 仓库检查最终提交、Actions 日志与 Git 历史中没有敏感值。

