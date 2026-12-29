import pathlib, subprocess, sys, tempfile
from agent_stack.runtime import sandbox_windows as SW

import subprocess as _sp
for _p in ("C:\\", "C:\\Windows", "C:\\Program Files", "C:\\npm\\prefix", "C:\\hostedtoolcache\\windows\\Python\\3.12.10\\x64"):
    try:
        r = _sp.run(["icacls", _p], capture_output=True, text=True, timeout=10)
        print("ICACLS", _p, r.returncode, flush=True)
        print(r.stdout[:1800], flush=True)
    except Exception as exc:
        print("ICACLS_ERR", _p, exc, flush=True)
from agent_stack.runtime import sandbox_windows_launch as _LA
print("HASREAD", {p: _LA._dacl_grants_appcontainer_read(p) for p in ("C:\\", "C:\\npm\\prefix", "C:\\hostedtoolcache\\windows\\Python\\3.12.10\\x64")}, flush=True)
wd = pathlib.Path(tempfile.mkdtemp())
argv, note = SW.wrap_shell("echo hi", wd)
print("ARGV", argv[:2], note, flush=True)
try:
    r = subprocess.run(argv, capture_output=True, text=True, timeout=20, cwd=str(wd))
    print("RC", r.returncode, repr(r.stdout), repr(r.stderr), flush=True)
except Exception as exc:
    print("EXC", type(exc).__name__, flush=True)
    print("OUT", repr(getattr(exc, "stdout", "")), flush=True)
    print("ERR", getattr(exc, "stderr", ""), flush=True)
