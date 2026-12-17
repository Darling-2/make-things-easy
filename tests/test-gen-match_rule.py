import importlib.util
from pathlib import Path
_p = (Path(__file__).resolve().parent.parent
      / "scripts" / "action-exec.py")
_spec = importlib.util.spec_from_file_location("action_exec", _p)
M = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(M)

P = F = 0

def check(name, cond, detail=""):
    global P, F
    if cond:
        P += 1
    else:
        F += 1
        print("  x " + name + ("  " + detail if detail else ""))

rules = {"r1": {"cmd": ["systemctl", "restart", "{unit}"],
                "slots": {"unit": ["nginx", "agent-dashboard"]}}}
rid, rule, binds = M.match_rule(["systemctl", "restart", "nginx"], rules)
check("占位符在枚举里 -> 命中并绑定", rid == "r1" and binds.get("unit") == "nginx", str((rid, binds)))
rid2, _, _ = M.match_rule(["systemctl", "restart", "postgres"], rules)
check("占位符不在枚举里 -> 不匹配", rid2 == "", str(rid2))
rid3, _, _ = M.match_rule(["systemctl", "restart"], rules)
check("参数个数不同 -> 不匹配", rid3 == "", str(rid3))
rid4, _, _ = M.match_rule(["systemctl", "restart", "nginx"], {})
check("空规则表 -> 不匹配", rid4 == "", str(rid4))
print("通过 %d / 失败 %d" % (P, F))
raise SystemExit(1 if F else 0)
