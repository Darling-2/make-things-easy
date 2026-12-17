---
name: skill-capture
description: "把刚做完的事沉淀成可复用的 skill。适用于：解决了一个非平凡问题、摸索出一条固定流程、踩过坑并找到解法、或者发现某个做法反复用到第二次的时候。写完 skill 之后用它，避免下次从零开始。"
license: MIT
metadata:
  author: "agent-stack"
  version: "1.0.0"
  tags: "skill, distillation, memory, reuse, capture, learning"
---

# 沉淀（skill-capture）

## 什么时候用

`reuse-first` 管的是入口——开工前先找现成的。
这个 skill 管出口——**干完之后，把方法留下来**。

触发条件（任一即写）：

- 同一件事你已经做了第二次
- 摸索过程超过 10 分钟，或者试错了 3 次以上
- 踩了一个坑，并且找到了根因
- 拼出了一条固定的多步流程（检查 → 改 → 验证）
- 发现某个 API/命令的真实行为与文档不符

**不该写的**：一次性的调试记录、只对当前机器某个临时状态成立的结论、
没有验证过的猜测。垃圾 skill 的代价是未来每一轮都在传错知识。

## 怎么写才算合格

一个 skill 值不值钱，八成看 `description`。它决定这个 skill 以后**什么时候被想起来**。

| 要素 | 要求 | 反例 |
|---|---|---|
| description | 写「什么时候用它」，带具体触发词 | "关于部署的笔记" |
| 何时使用 | 独立章节，列触发条件 | 只有步骤，没有入口 |
| 步骤 | 能照着做，带真实命令 | "配置好服务" |
| 坑 | 你实际踩到的，带现象和根因 | 不写 |
| 验证 | 怎么确认做对了 | 不写 |

## 步骤

### 1. 先查重（别造第 21 个重叠的）

```bash
python3 ~/agent-stack/scripts/reuse-search.py "<这件事的关键词>"
```

有同类的，**改它**（`skill_manage action=patch`），不要新建。
重叠的 skill 会让 curator 每 7 天做一次无意义的合并，也让模型选错。

### 2. 写内容

```markdown
---
name: <小写连字符，和目录名一致>
description: "什么时候用 + 触发词。这是最重要的字段。"
license: MIT
metadata:
  author: "<谁>"
  version: "1.0.0"
  tags: "<逗号分隔>"
---

# <标题>

## 何时使用
- 具体场景 1
- 具体场景 2

## 步骤
1. 命令/操作（可复制）
2. ...

## 坑
| 现象 | 根因 | 解法 |
|---|---|---|

## 怎么验证
- 跑什么命令，看到什么算对
```

### 3. 提交前自检

- [ ] `description` 里有没有「什么时候用」的信息
- [ ] 命令是**真跑过**的，不是凭印象写的
- [ ] 有没有明文密钥（skill 是模型可见文件）
- [ ] 和已有 skill 不重复（第 1 步查过）
- [ ] 半年后你自己看得懂

### 4. 落地

```bash
# 交给工具，不要手写文件（它会处理目录、frontmatter、索引）
skill_manage action=create name=<名字> content=<全文> category=<分类>
```

写完会在下次会话的 skills 索引里出现。

## 坑（都是实测踩到的）

| 现象 | 根因 | 解法 |
|---|---|---|
| skill 建了但从不被用 | description 写成了"关于 X 的说明" | 改成"当你要 X 的时候用"，带触发词 |
| 建完发现和旧的重复 | 没查重 | 先跑 reuse-search，有就 patch |
| 内容对但参数是编的 | 凭印象写，没跑过 | 命令必须先执行一遍再抄进去 |
| 同名 skill 建了第二个 | 用 create 覆盖 | 已存在就用 patch，工具会拒绝重复 create |

## 和 nudge 的关系

`skills.creation_nudge_interval` 每 15 轮会提醒一次"该沉淀了"。那个提醒是**对的**，
它保证沉淀这件事不会被忘掉。但它只管提醒，不管质量——所以才有这个 skill
和 `skill-gate.sh`（建 skill 前做质检）。

三个东西配合：**nudge 提醒 → 这个 skill 教怎么写 → gate 拦住不合格的**。
