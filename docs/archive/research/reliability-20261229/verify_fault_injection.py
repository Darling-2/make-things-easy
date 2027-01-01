import json, os, subprocess, sys, tempfile
from pathlib import Path

if len(sys.argv) > 2 and sys.argv[2] == "child":
    sys.path.insert(0, str(Path.cwd() / "src"))
    from agent_stack.store.topic import TopicStore
    from agent_stack.store.quad import QuadStore
    qs = QuadStore(TopicStore(sys.argv[3]), "t")
    orig = qs._atomic_raw
    calls = [0]
    def flaky(path, raw):
        calls[0] += 1
        if calls[0] == 2:
            os._exit(9)
        return orig(path, raw)
    qs._atomic_raw = flaky
    qs.cas_many({"a": 0, "b": 0}, {"a": {"control_state": "paused"}, "b": {"control_state": "paused"}})
    raise SystemExit(0)

sys.path.insert(0, str(Path.cwd() / "src"))
from agent_stack.store.topic import TopicStore
from agent_stack.store.quad import QuadStore
with tempfile.TemporaryDirectory() as td:
    qs = QuadStore(TopicStore(td), "t")
    qs.init_root("root", "g")
    kids = qs.create_children("root", [{"unit_id": "a", "goal": "ga"}, {"unit_id": "b", "goal": "gb"}])
    print("initial", {u.unit_id: (u.rev, u.control_state) for u in qs.list()})
    p = subprocess.run([sys.executable, __file__, td, "child", td])
    print("child rc", p.returncode)
    marker = Path(td)/"t"/"nodes"/".batch-transaction.json"
    print("marker after crash", marker.exists())
    after_list = {u.unit_id: (u.rev, u.control_state) for u in qs.list()}
    print("after list()", after_list, "marker", marker.exists())
    after_load = {u: (qs.load(u).rev, qs.load(u).control_state) for u in ("a","b")}
    print("after load()", after_load)
