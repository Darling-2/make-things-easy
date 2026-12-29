import shutil, subprocess, sys, tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from agent_stack.runtime import sandbox as SANDBOX
wd = Path(tempfile.mkdtemp(prefix="dbgcmd-"))
shutil.copy2(r"C:\Windows\System32\whoami.exe", wd / "whoami.exe")
for p in (r"C:\Users", r"C:\hostedtoolcache", str(wd)):
    r = subprocess.run(["icacls", p], capture_output=True, text=True)
    print("ICACLS", p, "RC", r.returncode, r.stdout[:800], flush=True)
cases = [(".\\whoami.exe", wd), (str(wd / "whoami.exe"), wd), (r"C:\Windows\System32\whoami.exe", wd)]
for c2, wd2 in cases:
    print("WRAP", c2, flush=True)
    argv, note = SANDBOX.wrap(c2, wd2)
    r = subprocess.run(argv, capture_output=True, text=True, cwd=str(wd2), timeout=30)
    print("CASE", c2, "RC", r.returncode, "OUT<<", r.stdout, ">>", flush=True)
    print("ERRHEAD<<", r.stderr[:800], ">>", flush=True)
