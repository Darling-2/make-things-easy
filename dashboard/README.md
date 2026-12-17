# dashboard — 控制台静态资源

无构建步骤，纯静态文件 + 标准库 HTTP 服务。

| 文件 | 用途 |
|---|---|
| `console.html` | 主控制台：10 个页签、真实拓扑、会话介入、交付物、诊断（体检 + 深度追踪） |
| `base.css` | 控制台共享设计令牌与布局 |
| `flow.html` | 流程视图 |
| `obs.html` | 观测/指标视图 |
| `manifest.webmanifest`、`icon-*.png` | PWA 图标与清单 |
| `vendor/light-ui/` | 本地 vendored UI 组件（含 LICENSE/NOTICE） |

## 服务方式

```bash
python3 scripts/agent-dashboard.py --port 9200
```

`scripts/agent-dashboard.py` 读取本目录的 `console.html` / `base.css`，
数据来自 `apps/console.py` 的只读数据层。控制台动作走受限 API，按 IP 限速，
不是无鉴权的写入口。

## 规则

- 不要在这里放业务逻辑；数据组装在 `apps/console.py`。
- 不要引入需要构建步骤的前端框架；目标是 4GB 设备也能直接跑。
- 新增页签要同步 `apps/console.py` 的数据端点与 `docs/ARCHITECTURE_ZH.md`。
- vendored 代码保留 LICENSE/NOTICE，不修改上游版权头。
