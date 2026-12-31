# Make Things Easy 桌面端（desktop/）

面向本机多智能体交付系统（agent-stack v6.88.0）的**原生桌面工作台**：独立窗口、
原生菜单/快捷键/Dock 角标/托盘/系统通知、本地文件预览与 Finder 集成。界面参考
[stablyai/orca](https://github.com/stablyai/orca) 的 `monochrome & quiet` 设计语言——
中性灰阶承载外壳、颜色只留给状态（选中 / Needs you / 成败）、句子式排版、pill 标签页、
36px 工具栏、底部状态栏、拓扑画布与右侧详情抽屉——把
「发出目标 → 驾驶舱看焦点进展 → 项目/任务展开单元树与会话 → 需要你时拍板 → 取回交付」做成一个常驻桌面的操作台。

同时把仓库既有**网页控制台**里最有价值的可视化合并了进来（不是套壳）：

- `dashboard/console.html` 的「项目 / 拓扑」页 → 桌面 **项目** 视图：
  **Quad Unit 树图表**（横向树 + SVG 连线 + 折叠/缩放/平移）、**真实 agent 拓扑图**
  （流水线分列 + 检查者折叠 + 边类型/标签 + 缩放/折叠）、阶段轨与阶段分布流水线、
  右侧抽屉（单元契约/检查/会话转录/事件，节点/边的详情与会话）。
- `dashboard/flow.html` 的实时拓扑 → **实时** 视图的消息拓扑图（点节点筛选消息流）。
- 交付物页的「外部回执」口径 → **交付物** 视图新增「外部回执」页签。

不是网页套壳：渲染层不做业务判断，所有状态来自既有本机控制面 HTTP API
（`scripts/agent-dashboard.py`，与网页控制台同一个只读数据层），桌面端只负责
编排界面、原生交互和受限的人机动作。零前端构建步骤、零运行时第三方依赖。

## 快速开始

```bash
cd desktop
npm install                 # 只装 devDependencies：electron + @electron/packager
npm start                   # 启动桌面端（自动拉起本机控制面 sidecar）
npm run dev                 # 同上，附 --remote-debugging-port=9333
npm run smoke               # 逐视图截图 + 渲染错误检查（输出到 desktop/.smoke/）
npm run pack                # 打包、本地 ad-hoc 签名并校验（输出到 desktop/dist/）
npm run pack:release        # 打包 + 隐私扫描 + 生成干净的 zip/dmg（desktop/dist/release/）
npm run pack:install        # 打包并原子安装到 /Applications/Make Things Easy.app
npm run pack:verify         # 校验已安装应用；未安装时校验最新 dist
npm run pack:uninstall      # 把已安装 .app 移到废纸篓（保留用户数据）
```

- **Node**：≥ 20（Electron 45 自带 Chromium/Node，无需系统装 Node 运行）。
- **Python**：≥ 3.10。自动探测顺序：`MTE_PYTHON` / `AGENT_STACK_PYTHON` /
  设置里的 `pythonPath` / `~/miniconda3/envs/make-things-easy/bin/python` /
  `~/miniconda3/bin/python` / `python3.13`…`python3`。本机 conda 环境
  `make-things-easy` 会被优先命中。
- **仓库根**：只接受显式来源：`MTE_REPO` / 设置里保存的 `repoPath`；开发态
  （未打包）额外自动识别 `desktop/..`。打包态不会探测宿主 home 或安装位置上级，
  也不读取任何本机已有 config/topics 历史；都不命中时界面会给出「选择仓库目录」
  引导，不会静默失败。
- **隔离数据目录**：设置 `MTE_USER_DATA_DIR` 可把 Electron `userData`、会话缓存与
  日志指到隔离目录（单实例锁也随之隔离），用于验收与多环境测试；配合隔离 `HOME`
  可让 Python 侧 `~/topics`、`~/life`、`~/deliverables` 等也完全落入临时目录。
- 网络受限时下载 Electron 二进制可用镜像：

  ```bash
  ELECTRON_MIRROR=https://cdn.npmmirror.com/binaries/electron/ node node_modules/electron/install.js
  ```

  打包同理：`ELECTRON_MIRROR=... npm run pack`。

## macOS 打包、签名、安装与卸载

`npm run pack` 输出 `desktop/dist/Make Things Easy-darwin-arm64/Make Things Easy.app`。
打包使用**显式 staging 白名单**（不按目录加 ignore 正则）：只把
`main.js`、`preload.js`、精简运行期 `package.json`、`src/**`、`renderer/**` 与
`assets/` 里的图标打进 `Contents/Resources/app.asar`（当前 27 个条目）；`scripts/`、
`tests/`、`docs/`、`README`、`package-lock.json`、`node_modules/`、`.smoke/`、
`dist/`、`.env`、`.miora`、`.workbuddy`、`.localtest`、config 与任何数据/源码映射
都不会进入 staging 或包内。
打包后脚本会自动执行本地 ad-hoc 重签与严格校验：

```bash
codesign --force --deep --timestamp=none --sign - "<App>.app"
codesign --verify --deep --strict --verbose=2 "<App>.app"
plutil -lint "<App>.app/Contents/Info.plist"
```

校验的关键字段包括 `CFBundleName` / `CFBundleDisplayName`、
`CFBundleIdentifier=dev.make-things-easy.desktop`、版本号、可执行文件名、
`CFBundleIconFile=icon.icns`、`LSMinimumSystemVersion`、
`NSHighResolutionCapable=true`、`LSUIElement=false`、应用分类和版权信息。
自定义图标会复制为 `Contents/Resources/icon.icns`，不再沿用 Electron 的
`electron.icns` 文件名。

### 发布隐私扫描与 zip/dmg 归档

`build` / `verify` / `install` / `archive` 都会对最终 `.app` 执行强制的隐私与白名单
扫描（命中即非零退出，不安装、不产出归档）：校验 bundle 与 asar 条目白名单；扫描
运行期源码、Info.plist、asar 文本与二进制中的本机用户名/路径、个人项目/历史标记、
配置文件、私钥与常见 token 形态。Electron Framework 等上游二进制不要求通用
`/Users/` 为 0，但只允许强个人标识命中数为 0。

```bash
npm run pack:release
# 输出到 desktop/dist/release/：
#   Make-Things-Easy-6.88.0-macOS-arm64.zip
#   Make-Things-Easy-6.88.0-macOS-arm64.dmg
```

归档后会回读 zip/挂载 dmg 重新扫描，并打印文件大小与 SHA-256；zip 不包含
`__MACOSX` 或 `._*` 资源叉条目。构建产物只用于 Release 资产，不提交进 Git。

### 安装到 /Applications

```bash
npm run pack:install
# 等价于：
node scripts/pack.mjs --install
```

安装流程是：构建 → ad-hoc 签名 → `plutil` 与 `codesign` 校验 → 若应用正在运行则
先通过 AppleScript 优雅退出（超时后发 `SIGTERM`，不发 `SIGKILL`）→ 用 `ditto`
复制到 `/Applications` 下的隐藏临时目录并复检 → 旧版本先改名为同目录备份 →
原子 `rename` 到 `/Applications/Make Things Easy.app` → 安装后再次校验并执行
`lsregister -f` 刷新 LaunchServices。若安装后校验失败，脚本会尝试恢复旧版本，
并把失败产物保留在 `/Applications` 下的隐藏 `*.failed-*` 目录。

- 不需要 `sudo`；当前用户必须对 `/Applications` 有写权限。
- 如果 `/Applications/Make Things Easy.app` 的 Bundle ID 不是
  `dev.make-things-easy.desktop`，安装脚本会拒绝覆盖，避免误删同名但不同来源的应用。
- 也可以复用已有产物：`node scripts/pack.mjs --install --no-build`，或指定
  `node scripts/pack.mjs --install --app /path/to/Make Things Easy.app`。
- 单独校验已安装应用或最新构建：`npm run pack:verify`；指定包：
  `node scripts/pack.mjs --verify --app /path/to/Make Things Easy.app`。
- 默认使用本地 ad-hoc 签名（`Signature=adhoc`），不是 Developer ID 签名，也没有
  公证。本机直接构建的产物通常没有 `com.apple.quarantine`；若产物来自其他机器或
  下载渠道并带隔离属性，可在 Finder 中右键“打开”，或由用户显式执行
  `xattr -dr com.apple.quarantine "<App>.app"`。脚本不会关闭系统 Gatekeeper。
- 如需使用本机 Developer ID 证书，可设置 `MTE_CODESIGN_IDENTITY` 或传
  `--identity "Developer ID Application: ..."`；当前离线环境未验证公证流程。

安装后的应用不依赖 `/private/tmp` 下的开发 worktree，也不会自动绑定宿主上的
开发仓库或读取本机已有配置/历史。打包态仓库根只按 `MTE_REPO` → 设置中显式保存的
`repoPath` 解析；首次启动以干净空状态停在「选择仓库目录」（`needs-repo`），不会拉起
Python sidecar，直到用户显式选择有效仓库或设置 `MTE_REPO`。设置、日志与缓存都在
标准用户数据目录 `~/Library/Application Support/Make Things Easy/`（或
`MTE_USER_DATA_DIR` 指定的隔离目录）。

### 退出、自启动与卸载

- 应用不会注册登录项、LaunchAgent、后台守护进程或开机自启；桌面端拉起的
  `agent-dashboard.py` 是应用子进程，退出时会走统一清理流程并终止进程树。
- 当前 macOS 主进程在关闭最后一个窗口时也会触发退出：保存窗口状态、移除托盘和
  通知、停止控制面 sidecar 与 flow 子进程，并有硬超时兜底；`Cmd+Q`、终端信号和
  系统注销走同一条退出路径。
- 用户数据、设置和日志位于：

  ```text
  ~/Library/Application Support/Make Things Easy/
  ├── settings.json
  └── logs/
      ├── desktop.log
      └── backend.log
  ```

- 干净卸载只移除应用包：

  ```bash
  npm run pack:uninstall
  # 等价于：node scripts/pack.mjs --uninstall
  ```

  该命令会先优雅退出应用，再把 `/Applications/Make Things Easy.app` 移到
  `~/.Trash`，并注销旧路径的 LaunchServices 注册。它**不会删除**
  `~/Library/Application Support/Make Things Easy`；确认不再需要设置、日志和缓存后，
  可在退出应用后手动删除该目录。

## 它长什么样

左侧栏：品牌 + 8 个视图 + 任务列表（需要你决定 / 正在推进 / 最近）+ 仓库版本页脚；
标题栏：侧栏开关、当前视图与主题面包屑、搜索（⌘K）、刷新、新建任务（⌘N）；
主视图底部是**状态栏**（连接/端口、引擎、内存、主题数、待决定数、版本）：主视图：

| 视图 | 回答的问题 | 主要数据源 |
|---|---|---|
| **驾驶舱** | 以目标为主线：需要你决定什么、当前焦点目标的单元进度与下一步动作、其余目标的紧凑状态行 | `/api/console/cockpit` |
| **项目** | 项目栏（搜索/筛选）+ 阶段轨 + **Unit 树图表**（节点可折叠/坦幅缩放，图上直接看状态/门禁/阻塞）+ **拓扑图**（阶段分布流水线 + 真实 agent 拓扑 SVG，检查者折进节点底部）+ 概览（任务书/评分卡/交付包/黑板/报告）；点节点打开右侧**抽屉**：概览/契约/检查/会话转录/事件，单元可暂停/恢复/下达重规划指令 | `/api/console/topics`、`topic`、`project_tree`、`quad_unit`、`session`、`blackboard` |
| **任务** | 列表过滤 + 任务详情：概览 / **单元树图表**（与项目页同一组件）+ 检查器 / **会话**（transcript 聊天气泡）/ 时间线 / **交付与文件**（内联预览）/ 事件 | `/api/console/topic`、`graph`、`timeline`、`quad_unit`、`session`、`delivery` |
| **交付物** | 已收口交付包的门禁、完整性、评分卡、文件预览、打开交付目录；「外部回执」页签展示 `~/delivery-outbox` 的待投递/送达/失败/死信与最近投递 | `/api/console/deliveries`、`delivery`、`delivery_outbox` |
| **执行者** | 默认/回退 agent、角色路由、本机 CLI 状态（可探测版本）、沙箱、后端类型 | `/api/console/agents` |
| **实时** | **消息拓扑图**（入口/总线/编排/执行四列，点节点筛选 · 热点边流动虚线）、当前 agent 活动、消息流、动作流、跨主题全局事件 | `/api/flow`、`/api/activity`、`/api/console/events` |
| **诊断** | 体检结论、按级别/领域筛选、逐项证据/路径/主题/修复建议 | `/api/console/diagnostics` |
| **设置** | 桌面偏好 + 系统旋钮（`config/limits.json`，按合法域校验并写回） | `/api/console/settings`、`/api/console/action` |

还有：⌘K 命令面板（跳转 / 动作 / 任务模糊搜索）、⌘N 新建任务、⌘R 刷新、
⌘1–8 切视图、⌥⌘S 切侧栏；深色（默认）/ 浅色 / 跟随系统主题；Dock 角标、
macOS 菜单栏托盘数字与「需要你决定」列表、新的待决定事项系统通知
（点击聚焦窗口并跳到对应任务）；任务与交付文件在 Finder 中显示/打开。

### Agent 卡片（会话 / 实时）

会话不再以裸 key 哈希与整段 prompt 示人，每个 agent 是一张与子智能体面板同构的卡片：

- **标题**：任务 goal 去掉套话后的第一个实义分句（超长在分句处收口加 `…`）；无任务时
  `角色动作 · 单元`（如「汇总交付 · 根单元」）。
- **状态药丸**：`已开始`（蓝）/`已完成`（绿）/`失败`（红）/`待开始`（灰），由该会话
  session_id 的转录末轮判定（退出码 0 且无 error 才算完成）；没记录的槽位不画成完成。
- **一行摘要**：末轮输出/错误首行，未跑时退回任务目标；`轮次 · 用时 · 入/出 token · 相对时间`。
- **详情折叠**：会话键 / 会话 id / 完整目标 / 模型 / 执行者 收进 `<details>`；会话转录里
  超长任务指令默认折叠成两行（「展开全文 · N 字」）。
- **筛选与排序**：全部 / 已开始 / 失败 / 已完成，按 已开始 → 失败 → 待开始 → 已完成 排。
- **正在进行**：主题在 running/paused 时，左侧顶部列出尚未结算的 agent 调用
  （已派发未完成的任务 + 未结算的预算预留，含检查者），状态即「已开始」、显示已运行时长；
  主题结束后自动消失。
- **单元树短标题**：节点标题用 goal 的首句（悬停看完整 goal）；实时页中文状态、零值指标不占位。

### 两张结构图怎么读

- **Unit 树图表**（项目 → 单元树 / 任务详情 → 单元树）：从左到右是
  `根 Unit → 子 Unit → 孙 Unit…`；节点左侧色条 = 阶段状态（蓝=进行、绿=完成、
  黄=等待/暂停、红=失败），底部是 `C1 / C2 / E1 / C3 / C4 / F1` 门禁结论章，
  右上角 `▾+n` 折叠/展开子树，`+n` 是被折叠的后代数；连线颜色跟随子节点状态。
  画布支持「适应 / − / 1:1 / ＋」、拖空白平移、⌘/Ctrl+滚轮以指针为中心缩放；
  折叠状态按主题记在本地（`localStorage`），重开仍在。
- **真实 agent 拓扑图**（项目 → 拓扑图）：按 受理 → 自主发现 → 规划 → 并行执行 →
  汇总·终审 五列排开；节点显示标题/副标题/角色/状态条，底部挂折叠的「检查者」行
  （点开看该检查者详情），右上角 `▾` 折叠下级、`会话 n` 提示可看对话；
  实线=派发/收口、虚线=审查、红线=返工、青色虚线=依赖，边上的标签来自账本
  （`通过 / 派发 / 依赖 / 返工 / 汇总…`）。数据来自 `/api/console/project_tree`；
  Quad 主题的真实 agent 账本通常为空（执行记录在单元树/会话里），此时会显示
  阶段分布流水线与空状态说明，不会伪造节点。

### 视觉优先的信息组织

界面以卡片、图标、进度条、门禁轨、步骤卡与数据指标承载信息，单个区域内不铺大段纯文字：
`renderer/components/visual-blocks.js` 提供与业务无关的 `metricStrip / progressRail / gateRail /
visualGoal / specGrid / eventRail / digestBanner / messageDistribution`，长原文一律折进按需展开的
`<details>`（默认不占可见面积）。任务目标、单元契约、门禁结论、会话转录与交付文件预览均已接入；
`smoke.mjs` 的 `assertVisualDensity` 对关键区域做可见长文本与视觉块密度断言。

### 层级小窗口（通用交互模式）

不做整页跳转，也不把全部内容一次铺开：`renderer/components/layered-window.js` 提供与业务无关的
**嵌套局部窗口**引擎——每一层都作为有界小窗口嵌在父层内容区里（DOM 嵌套 == 层级关系），
只有最顶层可交互（祖先层保留为可见上下文并置为 `inert`），逐层面包屑可回退任一层，
`Esc` / `⌘[` / 返回按钮退一层，关闭按钮关本层及后代并把焦点归还触发元素。

复用方式：`new LayeredWindowHost(el)` 后，用 `createChain(host, { levels })` 声明任意场景的层级链
（每层只需 `{ kind, title, subtitle, badge, render }`），导航、面包屑、焦点、键盘与生命周期全部复用。
当前已接入三条链：

- **任务**：`主题 → 单元 → 具体会话`（任务详情的「层级展开」、单元树检查器的「进入单元小窗口」与本单元会话卡片；顶层不再有平铺「会话」页签；支持 `{ topic, unit, session }` 深链参数，通知/托盘可直达失败单元或会话）。
- **交付物**：`交付包 → 文件清单 → 文件内容`（「层级展开」按钮；文件读取按所属交付包定位，不受列表当前选中项影响）。
- **项目抽屉**：`详情对象 → 会话列表 → 会话详情`（单元/节点/边抽屉的「会话」页改为卡片底层 + 嵌套转录层，与全局交互一致）。

层级路径同时同步到标题栏面包屑（`主题 › 单元 › 会话`），每段可点击整体回退；切视图自动清空。
引擎边界均已处理：层级深度上限、重复打开、未知层级类型给出 Toast 提示；层内容渲染失败显示
可重试错误块；`refresh()` 保留各层滚动位置；关闭时焦点归还触发元素或父层。
单元树画布在画布真正入 DOM 后立即挂载（纯 rAF 在窗口被遮挡时会被节流导致空白）。

其他可用性补全：⌘K 命令面板支持子序列模糊匹配、最近使用置顶、输入 `?` 直接进入快捷键速查；
项目抽屉左缘可拖拽调宽（340–680px，持久化到 `settings.drawerWidth`）；诊断页资源指标卡化、
修复建议 chip 化、领域分组渐进披露（错误/警告默认展开、通过/未知默认折叠且按组记忆）；
标题栏轮询重绘后原位归还按钮焦点；弹窗触发元素已卸载时把焦点交还主视图容器。

## 写动作与安全边界

桌面端**不发明第二条控制路径**，写动作全部走既有控制面：

- `/api/console/cockpit_action`：`pause` / `resume` / `accept` / `nh_do` / `nh_recover`。
- `/api/console/action`：`submit`（新建任务）、`intervene`（steer）、`close`（终止）、
  `outbox_*` 等控制台白名单动作、`set_limit` / `preset`（系统旋钮，按 limits 合法域校验）。
- `retry` / `reject` 两个驾驶舱动作没有对应 HTTP 白名单，主进程用当前 Python 子进程
  调 `scripts/flow.py retry|reject`（参数只接受任务名 + 打回原因，白名单固定）。
- needs-human 处置（resolve / snooze / retry / recover）同样走 `cockpit_action`。

进程与权限模型：

- **主进程**负责：拉起/守护本机控制面 sidecar
  （`scripts/agent-dashboard.py --port <空闲端口> --bind 127.0.0.1`，每次启动生成随机
  `AGENT_DASH_TOKEN`；异常退出自动重启最多 3 次；退出时 SIGTERM/SIGKILL 清理）、
  HTTP 代理、原生菜单/托盘/通知、文件系统受限访问。
- **渲染层**：`contextIsolation: true`、`nodeIntegration: false`、`sandbox: true`；
  页面经自定义安全协议 `mte://app/` 加载；CSP
  `default-src 'none'; script-src 'self'; connect-src 'none'` —— 渲染层自己不能联网、
  不能碰 Node/文件系统，只能通过 preload 暴露的窄 IPC 调主进程。
- **文件访问**：`app:read-file` 只读两类根下的文件（`~/topics/<topic>/workspace/`
  与 `~/deliverables/<topic>/`），路径做 `..`/前缀校验；文本 ≤ 2MB（界面再截断）、
  图片 ≤ 8MB 转 data URL；其余类型不内联。`app:open-external` 只放行 http/https。
- **域名/输出访问**：只访问 `127.0.0.1` 的控制面；外部链接一律交给系统浏览器。

## 配置（环境变量）

| 变量 | 作用 |
|---|---|
| `MTE_REPO` | 显式指定 agent-stack 仓库根（覆盖自动探测） |
| `MTE_PYTHON` / `AGENT_STACK_PYTHON` | 显式指定 Python 解释器 |
| `MTE_USER_DATA_DIR` | 隔离 Electron `userData`/session/日志（单实例锁随之隔离） |
| `MTE_DASHBOARD_URL` | 不自己斜杠 sidecar，改连外部控制面（如 `http://127.0.0.1:9200`） |
| `MTE_DASHBOARD_TOKEN` | 配合上一项的可选令牌（`?t=`） |
| `AGENT_STACK_HOME` / `AGENT_STACK_ROOT` | 沿用系统既有口径（数据根/仓库根） |
| `ELECTRON_MIRROR` | 仅安装/打包 Electron 二进制时的下载镜像 |

桌面端自身偏好写在 Electron `userData` 下的 `settings.json`：主题、通知开关、
轮询间隔、仓库路径、窗口位置尺寸、侧栏折叠、上次视图/主题。日志在
`userData/logs/{desktop,backend}.log`（菜单「帮助 → 打开桌面端日志」）。
`MTE_USER_DATA_DIR` 只隔离 Electron 数据；Python 侧的 `~/topics`、`~/life`、
`~/deliverables` 等仍由 `HOME` / `AGENT_STACK_HOME` 决定，完全隔离时两者都要指定。

## 目录

```
desktop/
├── main.js              Electron 主进程：窗口/协议/菜单/托盘/通知/IPC/文件访问
├── preload.js           contextBridge 窄接口：window.mte.api / window.mte.app / on.*
├── src/
│   ├── backend.js       仓库/Python/端口探测，sidecar 启动/健康检查/重启/停止
│   ├── api.js           主进程 HTTP 客户端（路径白名单 + 超时 + 大小上限）
│   └── settings.js      用户偏好 JSON 存储
├── renderer/            界面（无构建步骤的 ES modules）
│   ├── index.html       壳 + CSP
│   ├── styles.css       设计系统（Orca 式中性单色，颜色仅表状态，明暗双主题，三层 elevation）
│   ├── app.js           侧栏/标题栏/状态栏/轮询/路由/命令面板/新建任务/启动引导
│   ├── dom.js           安全 DOM 构建、SVG 构建器、格式化、安全 Markdown-lite
│   ├── overlay.js       Toast / 确认 / 输入弹窗
│   ├── components/
│   │   ├── unit-tree.js       Quad Unit 树图表（布局/连线/缩放/折叠）+ 阶段分布流水线
│   │   ├── topology-graph.js  真实 agent 拓扑 SVG（流水线布局/检查者折叠/边与抽屉）
│   │   ├── session-card.js    agent 卡片（标题/状态药丸/摘要/meta/详情折叠/筛选排序）
│   │   ├── transcript.js      会话转录气泡（任务详情与项目抽屉共用）
│   │   ├── layered-window.js  通用「层级小窗口」引擎（嵌套局部展开/单焦点/面包屑/回退关闭）
│   │   └── visual-blocks.js   视觉优先信息块（指标卡/进度轨/门禁轨/步骤卡/契约格/事件点阵/文档摘要）
│   └── views/           cockpit / projects / topics / deliveries / agents / live / diagnostics / settings
├── scripts/
│   ├── make-icons.mjs   纯 Node 生成应用图标与托盘模板（SDF + PNG 编码）
│   ├── smoke.mjs        CDP 驱动逐视图截图 + 渲染错误检查（可测打包产物）
│   └── pack.mjs         白名单打包/签名/隐私扫描/zip+dmg 归档/原子安装
├── assets/              应用图标 icon.png、托盘模板图标（icon.icns 由 make-icons 按需生成，不入库）
└── package.json / package-lock.json
```

## 验证方式

```bash
# 开发态（启动 Electron + 本机控制面 sidecar，逐视图截图并收集渲染错误）
cd desktop && node scripts/smoke.mjs

# 打包产物（macOS 例）
npm run pack
npm run pack:release        # 生成 zip/dmg 并回读扫描
npm run pack:verify
SMOKE_APP_BIN="$PWD/dist/Make Things Easy-darwin-arm64/Make Things Easy.app/Contents/MacOS/Make Things Easy" \
  node scripts/smoke.mjs
```

安装到 `/Applications` 后，也可以用 `npm run pack:verify` 复检已安装包；
安装/卸载命令见上文「macOS 打包、签名、安装与卸载」。

`smoke.mjs` 覆盖：驾驶舱 → 项目（单元树图表 → 点节点开抽屉 → 抽屉内会话转录 →
拓扑图 → 概览）→ 任务列表 → 任务详情（概览 / 单元树图表 + 点子单元 / 会话 /
交付与文件预览 / 时间线）→ 交付物 + 文件预览 + 外部回执 → 执行者 → 实时消息拓扑 →
诊断 → 设置 → 新建任务弹窗 → 命令面板 → **真实拓扑图组件合成数据回归**
（16 个节点/检查者折叠/边标签）→ 深色与浅色主题；截图落在 `desktop/.smoke/`
（已忽略）；另覆盖「任务 → 单元 → 会话」与「交付包 → 文件清单 → 文件内容」两条层级小窗口链的嵌套、单焦点、返回与关闭断言。它断言页面无 `Runtime.exceptionThrown` / `console.error` / `Log error`，
合成拓扑图的节点/边/折叠检查者数量正确，并断言 agent 卡片：项目抽屉 `.as-head`
存在、任务会话页 `.as-card` 卡片与「已完成/已开始」药丸、`.as-head-title` 存在且不
再露出裸 `.session-key`、超长 prompt 有 `.msg-toggle` 折叠按钮。

## 已知限制与边界

- **真机验收平台**：当前只在 macOS（arm64）上跑通开发态与打包产物；Linux/Windows
  代码路径按 Electron 跨平台 API 编写（非 macOS 使用默认窗口框、菜单用
  `CmdOrCtrl`），但未做真机验收、没有 AppImage/NSIS 打包产物。
- **通知权限**：首次系统通知由 macOS 弹出授权；拒绝后不弹通知，但 Dock 角标、
  托盘数字与驾驶舱仍更新。`notify` 偏好可一键关闭。
- **控制面仍是数据权威**：桌面端不缓存写状态、不自己造数；控制面未就绪时只展示
  引导/错误与最近一帧（重启期间保留上一帧并显示顶部提示条）。
- **截图类能力**：只内联 `png/jpg/jpeg/gif/webp`；其余二进制只提供「在 Finder 显示」。
- **打包分发**：macOS 本机构建会自动做 ad-hoc 深签并通过 `codesign --verify --deep --strict`，
  支持原子安装到 `/Applications`、移到废纸篓的卸载与干净的 zip/dmg 归档；发布资产
  通过 GitHub Release 分发，构建产物不入库。仍未配置 Developer ID 签名、公证或
  自动更新；首次打开 ad-hoc 包可能需要在 Finder 中右键“打开”。Electron 二进制从
  `devDependencies` 获取，离线环境需要预先有缓存或镜像。图标源在
  `scripts/make-icons.mjs`（纯 Node + macOS `sips`/`iconutil`）；`assets/icon.icns`
  属于生成物不入库，macOS 打包时会自动补生成。
- **关窗与退出**：当前实现为 macOS 关闭最后一个窗口即退出，并清理 sidecar/flow
  子进程；最终安装验证仍需确认真实关窗、`Cmd+Q`、异常退出和残留 Python 进程。
- **与网页控制台的关系**：网页控制台（`dashboard/`，:9200）保持原样，仍是运维
  全量面板与 PWA 入口；桌面端复用同一数据层与动作白名单，并已合并「项目/拓扑、
  实时拓扑、外部回执」等核心可视化，不替代网页端。网页端独有的 **Swarm 面、
  `/obs` 观测台、运行逻辑 / 运行时架构 / 代码分层** 只读科普页暂未搬进桌面端。
- **真实拓扑账本**：`/api/console/project_tree` 为空的 Quad 主题在「拓扑图」页只见
  阶段分布流水线与空状态说明；合成数据回归由 `smoke.mjs` 注入临时 overlay 验证
  组件本身（截图 `18b-topology-demo.png`，不写入运行数据）。
