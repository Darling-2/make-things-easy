import os, subprocess, sys, tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from agent_stack.runtime import sandbox as SANDBOX
wd = Path(tempfile.mkdtemp(prefix="dbgcmd-"))
(wd / "test_greeting.py").write_text("import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\nif __name__ == '__main__': unittest.main()\n", encoding="utf-8")
cmd = subprocess.list2cmdline([sys.executable, "-m", "unittest", "-q", "test_greeting.py"])
argv, note = SANDBOX.wrap(cmd, wd)
print("CMD=", cmd)
print("ARGV=", argv)
print("NOTE=", note)
pyq = f'"{sys.executable}"'
cases = [
    ("echo hi", wd),
    (f"{pyq} -c \"print(1)\"", wd),
    (cmd, wd),
]
for c2, wd2 in cases:
    argv, note = SANDBOX.wrap(c2, wd2)
    r = subprocess.run(argv, capture_output=True, text=True, cwd=str(wd2), timeout=120)
    print("RUN", c2[:60], "RC", r.returncode)
    print("STDOUT<<", r.stdout, ">>")
    print("STDERR<<", r.stderr[-3000:], ">>")
argv2, _ = SANDBOX.wrap_argv([sys.executable, "-c", "print('direct ok')"], wd)
r2 = subprocess.run(argv2, capture_output=True, text=True, cwd=str(wd), timeout=120)
print("DIRECT RC", r2.returncode, r2.stdout, r2.stderr[-1000:])
