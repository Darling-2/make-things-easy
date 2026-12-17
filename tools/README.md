# tools — 开发辅助

| 文件 | 用途 |
|---|---|
| `normalize-eol.py` | 检查/修复仓库换行符（`--check` 只检查）。由 `tests/test-eol.py` 钉住。 |

不是运行时依赖；不要把这些工具接进 systemd 或 `bin/agent-stack`。
