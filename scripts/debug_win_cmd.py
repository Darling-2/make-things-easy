import subprocess, sys, tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from agent_stack.runtime import sandbox as SANDBOX
wd = Path(tempfile.mkdtemp(prefix="dbgcmd-"))
(wd / "test_greeting.py").write_text("import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\nif __name__ == '__main__': unittest.main()\n", encoding="utf-8")
cmd = subprocess.list2cmdline([sys.executable, "-m", "unittest", "-q", "test_greeting.py"])
for c2 in ("echo hi", r"C:\Windows\System32\whoami.exe", cmd):
    print("WRAP", c2[:50], flush=True)
    argv, note = SANDBOX.wrap(c2, wd)
    print("SPAWN", c2[:50], "NOTE", note, flush=True)
    try:
        r = subprocess.run(argv, capture_output=True, text=True, cwd=str(wd), timeout=30)
        print("RC", r.returncode, "OUT<<", r.stdout, ">>ERR<<", r.stderr[-2000:], ">>", flush=True)
    except subprocess.TimeoutExpired as e:
        print("TIMEOUT", c2[:50], "ERR<<", (e.stderr or b"")[-1500:], ">>", flush=True)
