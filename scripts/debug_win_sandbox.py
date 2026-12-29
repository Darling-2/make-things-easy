import pathlib, subprocess, sys, tempfile
from agent_stack.runtime import sandbox_windows as SW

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
