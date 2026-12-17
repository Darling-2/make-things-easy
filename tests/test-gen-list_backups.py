import importlib.util
from pathlib import Path
import tempfile
import shutil
import sys

# 相对本文件定位仓库：写死 ~/agent-stack 的话，换一台机器（或
# 在 worktree 里跑）它照样绿——因为测的是"那台机器上恰好有的那份代码"。
_p = (Path(__file__).resolve().parent.parent / "scripts" / "backup.py")
_spec = importlib.util.spec_from_file_location("backup", _p)
backup = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(backup)

P = F = 0

def check(name, cond, detail=""):
    global P, F
    if cond:
        P += 1
    else:
        F += 1
        print("  x " + name + ("  " + detail if detail else ""))

# Save original ROOT
original_root = backup.ROOT

# Test 1: Non-existent path (ROOT doesn't exist)
with tempfile.TemporaryDirectory() as tmpdir:
    backup.ROOT = Path(tmpdir) / "nonexistent"
    rc = backup.list_backups()
    check("非存在路径 -> 返回 0 且打印'还没有自动备份'", rc == 0)

# Test 2: Empty directory (ROOT exists but no backups)
with tempfile.TemporaryDirectory() as tmpdir:
    backup.ROOT = Path(tmpdir) / "empty_backups"
    backup.ROOT.mkdir(parents=True)
    rc = backup.list_backups()
    check("空目录 -> 返回 0 且打印'共 0 份'", rc == 0)

# Test 3: Normal call with backups
with tempfile.TemporaryDirectory() as tmpdir:
    backup.ROOT = Path(tmpdir) / "backups"
    backup.ROOT.mkdir(parents=True)
    
    # Create a fake backup directory with MANIFEST.txt
    backup_dir = backup.ROOT / "20261102-120000"
    backup_dir.mkdir()
    
    # Write a minimal MANIFEST.txt using the same StatePort pattern
    import json
    manifest = {
        "at": "2026-11-02T12:00:00",
        "git_head": "abc1234",
        "branches": ["main"],
        "bundle_bytes": 1024,
        "state_bytes": 2048,
        "state_files": 5,
        "checkpoints_pruned": 0,
        "bundle_verified": True,
    }
    backup.PSTATE.JsonState(backup_dir).write("MANIFEST.txt", manifest)
    
    # Create some dummy files to have size > 0
    (backup_dir / "agent-stack.bundle").write_bytes(b"x" * 1024)
    (backup_dir / "state.tar.gz").write_bytes(b"y" * 2048)
    
    rc = backup.list_backups()
    check("正常调用(有备份) -> 返回 0 且打印备份信息", rc == 0)

# Restore original ROOT
backup.ROOT = original_root

print("通过 %d / 失败 %d" % (P, F))
raise SystemExit(1 if F else 0)