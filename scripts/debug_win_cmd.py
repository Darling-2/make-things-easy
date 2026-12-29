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
import shutil
shutil.copy2(r"C:\\Windows\\System32\\whoami.exe", wd / "whoami.exe")
cases = [
    ("echo hi", wd),
    ("whoami.exe", wd),
    (".\\whoami.exe", wd),
    (str(wd / "whoami.exe"), wd),
    (f'"{sys.executable}" -c "print(2)"', wd),
    ("python.exe -c \"print(3)\"", wd),
    (r"cd /d C:\\hostedtoolcache\\windows\\Python\\3.12.10\\x64 && python.exe -c \"print(4)\"", wd),
    (cmd, wd),
]
for c2, wd2 in cases:
    argv, note = SANDBOX.wrap(c2, wd2)
    r = subprocess.run(argv, capture_output=True, text=True, cwd=str(wd2), timeout=120)
    print("RUN", c2[:60], "RC", r.returncode)
    print("STDOUT<<", r.stdout, ">>")
    print("STDERR<<", r.stderr[-3000:], ">>")
for label, code in (("direct ok", "print('direct ok')"), ("spawn whoami", "import subprocess; r=subprocess.run([r'C:\\Windows\\System32\\whoami.exe'],capture_output=True,text=True); print(r.returncode,r.stdout,r.stderr)")):
    argv2, _ = SANDBOX.wrap_argv([sys.executable, "-c", code], wd)
    r2 = subprocess.run(argv2, capture_output=True, text=True, cwd=str(wd), timeout=120)
    print("DIRECT", label, "RC", r2.returncode, r2.stdout, r2.stderr[-1000:])
