#!/usr/bin/env python3
"""模型数据表哈希清单。

model-rank.json 等由 scripts/model-supply-sync.py 生成，手工改了就会和
model-provenance.json 不一致。本脚本：

    python3 scripts/model-provenance.py            # 检查（不一致退出 1）
    python3 scripts/model-provenance.py --write    # 重新生成清单

只做字节级 sha256 + 字节数，不解析 JSON：哈希一致只证明文件未被悄悄改，
不证明内容语义正确。核心口径在 src/agent_stack/ops/model_provenance.py，
config_cli.validate 复用同一实现。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_SRC = _HERE.parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from agent_stack.ops import model_provenance as MP  # noqa: E402

ROOT = Path(os.environ.get("AGENT_STACK_ROOT", _HERE.parent))
CONFIG_DIR = ROOT / "config"
MANIFEST = MP.manifest_path(CONFIG_DIR)
FILES = MP.FILES


def _root() -> Path:
    return Path(os.environ.get("AGENT_STACK_ROOT", _HERE.parent))


def _sha256(path: Path) -> str:
    return MP.sha256_file(path)


def _current(config_dir: Path | None = None) -> dict:
    return MP.current_manifest(config_dir or (_root() / "config"))


def _check(config_dir: Path | None = None) -> list[str]:
    return MP.check_manifest(config_dir or (_root() / "config"))


def _write(config_dir: Path | None = None) -> dict:
    cfg = Path(config_dir) if config_dir is not None else _root() / "config"
    manifest = MP.write_manifest(cfg)
    print(f"已写 {MP.manifest_path(cfg)}")
    for name, entry in manifest["files"].items():
        print(f"  {name}: {entry['sha256'][:16]}… {entry['bytes']}B")
    return manifest


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--write" in argv:
        _write()
        return 0
    problems = _check()
    if problems:
        print("模型数据哈希不一致或清单损坏：")
        for problem in problems:
            print(f"  - {problem}")
        print("修复：先确认生成源/手工改动，再跑 "
              "python3 scripts/model-provenance.py --write")
        return 1
    print(f"模型数据哈希一致（{len(FILES)} 个文件）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
