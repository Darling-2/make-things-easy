# tests — 测试地图

## 目录

| 路径 | 内容 |
|---|---|
| `tests/unit/` | 257 个单元/集成脚本，覆盖 Quad、容器、交付、外部、模型、运行时、Swarm 集成面（清单见 `docs/ARCHITECTURE_ZH.md` §14.1，A14 会核对） |
| `tests/` 顶层 | 75 个回归脚本：架构、分层、面板旋钮、策略、安装漂移、卫生闸 |
| `tests/fixtures/` | 迁移夹具（旧 Topic/Workstream 形状） |
| `tests/run-local.py` | 汇总器：逐文件子进程运行，跳过 live/Linux-only 标记 |
| `tests/functest.sh` | 功能级冒烟 |
| `tests/_fixtures.py` | 测试共享夹具 |

## 运行

```bash
python3 tests/run-local.py            # 全量离线回归
python3 tests/run-local.py delivery   # 按子串过滤
python3 tests/test-architecture.py    # A1–A15 架构/测试纪律
```

## 纪律

- 不测替身：`test-architecture.py` A13 拒绝只测假对象的测试。
- 单测清单 == 磁盘：A14 会核对 `docs/ARCHITECTURE_ZH.md §14.1`。
- 新闸门必须配**负向测试**：故意破坏，证明它真的红。
- 测试文件是独立进程脚本，**不要用 pytest 收集**。
- Windows 上只能跑纯 Python 单测与静态闸；git worktree、bwrap、systemd、
  Hermes/Gateway 联调必须在 Linux / Pi 上跑。
- 联网探针（e2e/smoke）会花真实模型额度，不在默认回归内。

新增测试后：

1. 放进 `tests/unit/` 或 `tests/`；
2. 在 `docs/ARCHITECTURE_ZH.md §14.1` 登记（A14）；
3. 在 [TESTING-INVENTORY.md](../docs/TESTING-INVENTORY.md) 归组；
4. 跑 `tests/run-local.py <你的测试>` 与 `test-architecture.py`。
