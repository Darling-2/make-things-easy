# lib — 安装/配置辅助

| 文件 | 用途 |
|---|---|
| `apply-config.py` | 把 agent-stack/Hermes 配置段**幂等**写入 `config.yaml`；支持 `--profile`、`--check`、`--target`。由 `install.sh` 和 `tests/test-install-drift.py` 调用。 |

这不是运行时包的一部分；运行时逻辑在 `src/agent_stack/`。修改它时必须同步
`install.sh`、`scripts/supervisor.py` 的配置监听逻辑和安装漂移测试。
