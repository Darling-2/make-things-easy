# Lancer Light UI（内置副本）

这里是 [Lancer](https://github.com/raylee-ai/lancer) 的 Light UI 实际渲染代码，
用于 `/obs` 观测台的「消息气泡 → 工作树节点」同色光线与运行中流动边框。

## 来源与许可

- 上游：`https://github.com/raylee-ai/lancer`
- 提取自 Lancer 桌面端的 light-trail 渲染实现；Lancer 是 pi-gui 的 fork
  （`https://github.com/minghinmatthewlam/pi-gui`）。
- 许可：MIT。原始版权声明见同目录 `LICENSE`（Copyright (c) 2026 Matthew Lam）。
- 补充来源与边界说明见同目录 `NOTICE`。
- 本目录不包含也不需要任何模型 SDK、网关配置、凭据、用户会话、角色素材或下载媒体。

## 文件

| 文件 | 作用 |
| --- | --- |
| `light-ui.js` | 已编译 IIFE，浏览器全局 `LancerLight`（约 14.7KB） |
| `running-border.css` | 运行中节点的流动边框（`.light-running-border` / `.light-motion-paused`） |
| `LICENSE` | 上游 MIT 许可证原文 |
| `NOTICE` | 来源、上游 fork 关系与内容边界 |

## 构建方式

上游使用 TypeScript 编写，产物是 **esbuild IIFE** 单文件：

```sh
# 在上游仓库内（示例，参数以当次上游 package.json 为准）
npx esbuild src/index.ts --bundle --format=iife --global-name=LancerLight \
  --minify --target=es2020 --outfile=light-ui.js
```

本仓库只保存**已编译产物**，不在构建期联网、不引入 Node/npm 依赖。
`agent-dashboard.py` 仅按固定文件名白名单提供这两个静态文件，不新增监听端口。

## 暴露 API（本页面实际使用）

```js
const layer = LancerLight.createLightLayer(document.body);
const flight = layer.emit({
  id: "unique-event-id",   // 必填且当前层内唯一
  source: bubbleEl,        // DOM 元素或 {x, y}
  target: treeNodeEl,
  color: "#2789c3",
  duration: 1200,
  seed: 0.42,              // 可选 [0, 1)
});
flight.finished.then(() => {});
flight.cancel();

layer.pause();
layer.resume();
layer.destroy();
layer.activeCount;
```

- `prefers-reduced-motion: reduce` 时直接完成，不飞行动画。
- 页面隐藏时调用 `pause()`，恢复可见时 `resume()`。
- 同一层内事件 id 必须唯一；本页面用 `job_id:seq` 去重，历史消息和切换 job 不重播。

## 升级方式

1. 从上游对应版本重新执行上面的 esbuild 命令，得到新的 `light-ui.js`；
2. 同时更新 `running-border.css`、`LICENSE`、`NOTICE`（若上游有变化）；
3. 用 `tests/test-obs.py` 的前端静态检查（`node --check`、vendor 文件存在）
   与 `/obs` 演示模式做一次人工回归：
   - 新消息出现时气泡/模型 chip → 节点有同色光线；
   - 运行中节点有流动边框；
   - 页面隐藏后动画暂停，恢复后继续；
   - 减少动态效果设置下无飞行动画。
4. 记录上游 commit 或 release tag，便于审计。

## 设计边界

Light UI 只负责**绘制**。观测台的数据、颜色、节点布局、轮询与 ETag、
只读 API 都在 `scripts/agent-dashboard.py` 与 `dashboard/obs.html`，
上游代码不读取 agent-stack 的任何数据，也不发起网络请求。
