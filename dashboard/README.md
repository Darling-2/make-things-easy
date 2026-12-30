# dashboard — 控制台静态资源

无构建步骤，纯静态文件 + 标准库 HTTP 服务。

## 入口（唯一）

**`/console` 是唯一入口**（PWA `start_url`、登录跳转、`agent-stack dash`
打印的地址都指它）。`/flow`（实时拓扑）与 `/obs`（观测台）是功能不与
控制台重叠的命名子视图，从控制台侧栏「实时」组进入，子视图顶栏可返回
`/console`；不要再新增并列入口页。

旧路径由 `scripts/agent-dashboard.py` 的 `LEGACY_REDIRECTS` 302 到规范
路由并保留查询串：`/`、`/index.html`、`/console.html` → `/console`，
`/flow.html` → `/flow`，`/obs.html` → `/obs`。无引用的拼写别名
`/consolea` 已退役（404）。路由表唯一事实源是服务脚本的
`PAGE_ROUTES` / `LEGACY_REDIRECTS` / `STATIC_ROUTES`，本表只作说明。

| 文件 | 路由 | 用途 |
|---|---|---|
| `console.html` | `/console` | 主控制台（唯一入口）：13 个页签（总览 / 项目 / 交付物 / 回执 / 全部主题 / 事件 / 诊断 / 执行者 / Swarm 面 / 运行逻辑 / 运行时架构 / 代码分层 / 设置）、真实拓扑、会话介入、交付物、诊断（体检 + 深度追踪）、执行者（现在能不能跑的默认后端/上手判定、内建角色名册与可派性、本机 CLI agent 与声明的后端、可接入的后端类型目录、角色路由、沙箱、MCP 声明、近 24h 调用画像，数据来自 `/api/console/agents`）；只留标记与防闪烁主题引导 |
| `console.css`、`console.js` | `/console.css`、`/console.js` | 控制台专属样式/脚本（从 `console.html` 抽出，同源静态文件、零外链；不是三页共享层） |
| `flow.html` | `/flow` | 子视图：agent 消息拓扑 + 消息流 + 活动流（`/api/flow`、`/api/activity`） |
| `cockpit.html` | `/cockpit` | 任务驾驶舱（产品线）：提交目标 + 待我决定队列 + 任务卡 + 最近完成验收，只消费 `/api/console/cockpit` 投影；与「唯一入口」约定的关系见下 |
| `obs.html` | `/obs` | 子视图：观测台 jobs/对话/工作树 + 限额抽屉（`/api/obs`、`/api/limits`）；`scripts/dash-shot.py` 的单文件快照直接读此文件，勿改名 |
| `manifest.webmanifest`、`icon-*.png` | 同名路径 | PWA 图标与清单（`start_url=/console`） |
| `vendor/light-ui/` | `/vendor/light-ui/*` | 本地 vendored UI 组件（含 LICENSE/NOTICE） |

控制台样式/脚本是同源独立文件；`flow`/`obs`/`cockpit` 仍内联在自身 HTML 里
（零外链、离线可用）；曾经声称三页共享的 `base.css` 无任何页面引用，
已删除，不要恢复成「共享」名义的死文件。新增静态资产先登记进服务脚本
`STATIC_ROUTES` 白名单（精确路由，不给目录遍历），再同步本表。

`/cockpit` 已接入控制台导航（「观察」组）与总览待办卡，不再隐形；
2026-12-30 产品四批后它已是完整产品面（提交/暂停/恢复/补要求/
验收打回/决策裁决齐全），console 总览 hero 与待办卡改渲染同一份
cockpit 投影摘要（同源，不再两套口径）。**是否升为默认入口**
（`/` 与 PWA `start_url` 改指它，console 降为运维下钻）或折进
console 总览，仍待用户拍板——两边完整度对比见
docs/PRODUCT_UX_ZH.md「未完成」段。

## 服务方式

前台（开发/临时看一眼）：

```bash
python3 scripts/agent-dashboard.py --port 9200
# 打开 http://127.0.0.1:9200/console
```

后台常驻（macOS / 无 systemd 的机器，**可复现**）：

```bash
scripts/dashboard-serve.sh start     # nohup 后台起 + pidfile + 轮询 /api/state 直到 200
scripts/dashboard-serve.sh status    # pid 是否活着 + /api/state 是否 200（未运行时退出码 1）
scripts/dashboard-serve.sh logs      # tail ~/life/logs/agent-dashboard-9200.log
scripts/dashboard-serve.sh stop      # 只停 pidfile 里那个进程（不碰别人起的）
```

- pid 文件 `~/life/run/agent-dashboard-<port>.pid`，日志 `~/life/logs/agent-dashboard-<port>.log`
  （`AGENT_STACK_DASHBOARD_RUN_DIR` / `AGENT_STACK_DASHBOARD_LOG_DIR` 可改）。
- 端口已有服务在响应（如另一会话起的进程 / systemd 单元）时 `start` **不会覆盖也不会杀它**，只如实报告 pid。
- `PORT=9201`、`PYTHON=$HOME/miniconda3/envs/make-things-easy/bin/python` 可覆盖端口与解释器。
- Linux 常驻仍以 systemd 用户单元 `agent-dashboard` 为准（模板见 `systemd/`）；本脚本是跨平台手动入口。

`scripts/agent-dashboard.py` 按 `PAGE_ROUTES` 读取本目录页面，
数据来自 `apps/console.py` 的只读数据层。控制台动作走受限 API，按 IP 限速，
不是无鉴权的写入口。

## 规则

- 不要在这里放业务逻辑；数据组装在 `apps/console.py`。
- 不要引入需要构建步骤的前端框架；目标是 4GB 设备也能直接跑。
- 新增页签要同步 `apps/console.py` 的数据端点与 `docs/ARCHITECTURE_ZH.md`；
  新增页面先证明控制台页签装不下，再登记进 `PAGE_ROUTES` 与本表。
- vendored 代码保留 LICENSE/NOTICE，不修改上游版权头。
