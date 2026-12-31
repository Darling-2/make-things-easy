#!/usr/bin/env python3
"""端口层回归：exec / state / event / clock。零 token、不联网。

为什么值得写：这四个端口是"副作用"的唯一入口。它们坏掉的方式都很隐蔽——
超时不杀孙进程（额度被孤儿会话继续烧）、原子写退化成直接写（断电留半截 JSON）、
事件同名不触发 inotify（supervisor 收不到）。这些都不会报错，只会"看起来正常"。
"""
from __future__ import annotations

import json
import sys
import tempfile
import time
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(STACK / "src"))

from agent_stack.ports import clock as PCLOCK      # noqa: E402
from agent_stack.ports import event as PEVENT      # noqa: E402
from agent_stack.ports import exec as PEXEC        # noqa: E402
from agent_stack.ports import state as PSTATE      # noqa: E402

P = F = 0
FAILED: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global P, F
    if cond:
        P += 1
        print(f"  ✓ {name}")
    else:
        F += 1
        FAILED.append(name)
        print(f"  ✗ {name}" + (f"\n      {detail}" if detail else ""))


E = PEXEC.SubprocessExec(default_timeout=10)


def _py(code: str, *args: str) -> list[str]:
    """跨平台 Python 子进程夹具（不依赖 /bin/sh、/bin/echo、/bin/sleep）。"""
    return [sys.executable, "-c", code, *args]


print("\n[X1] exec：基本语义")
r = E.run(_py("print('hello')"))
check("rc=0", r.rc == 0, str(r))
check("stdout 拿到", r.out == "hello", str(r.out))
check("ok 为真", r.ok)
r2 = E.run(_py(
    "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"))
check("rc 透传", r2.rc == 3, str(r2.rc))
check("stdout 与 stderr 分开", r2.out == "out" and r2.err == "err",
      f"out={r2.out!r} err={r2.err!r}")
check("all 同时含两者", "out" in r2.all and "err" in r2.all, r2.all)

print("\n[X2] exec：命令不存在返回 127（不是抛异常）")
r3 = E.run(["/definitely/not/a/binary"])
check("rc=127", r3.rc == 127, str(r3))
check("错误信息可读", "不存在" in r3.err or "No such" in r3.err, r3.err)

print("\n[X3] exec：超时要真的杀掉（不是等到自然结束）")
t0 = time.time()
r4 = E.run(_py("import time; time.sleep(10)"), timeout=0.5)
cost = time.time() - t0
check("rc=124", r4.rc == 124, str(r4.rc))
check("timed_out 标记为真", r4.timed_out is True, str(r4))
check("耗时远小于 10 秒（证明杀了）", cost < 5.0, f"{cost:.2f}s")

print("\n[X4] exec：超时杀整组（孙进程不能活下来）")
# 起一个父 Python，它再起一个 sleep 孙进程；父进程结束后才写标记文件。
# 只杀父进程的话孙进程会变孤儿继续跑，标记仍可能在 8s 后出现。
marker = Path(tempfile.mkdtemp()) / "alive"
_parent = (
    "import subprocess,sys,time\n"
    "m=sys.argv[1]\n"
    "g=subprocess.Popen([sys.executable,"
    "'-c','import time;time.sleep(8)'])\n"
    "g.wait()\n"
    "open(m,'w').write('done')\n"
)
E.run(_py(_parent, str(marker)), timeout=0.6)
time.sleep(1.5)
check("孙进程被杀（标记文件没被创建）", not marker.exists(), str(marker))

print("\n[X5] exec：env 与 stdin")
r5 = E.run(_py("import os; print(os.environ['MY_TEST_VAR'])"),
           env={"MY_TEST_VAR": "abc"})
check("env 传进去了", r5.out == "abc", r5.out)
r6 = E.run(_py("import sys; print(sys.stdin.read())"), stdin="piped")
check("stdin 传进去了", r6.out == "piped", r6.out)

print("\n[X6] exec：中文输出不会因为编码炸掉")
r7 = E.run(_py("print('中文输出')"))
check("中文正常", r7.out == "中文输出", r7.out)

print("\n[S1] state：写读往返")
with tempfile.TemporaryDirectory() as td:
    st = PSTATE.JsonState(Path(td))
    check("写成功", st.write("a.json", {"k": 1, "中文": "值"}))
    check("读回一致", st.read("a.json") == {"k": 1, "中文": "值"}, str(st.read("a.json")))
    check("不存在返回默认", st.read("nope.json", {"d": 1}) == {"d": 1})
    check("写后没有 .tmp 残留", not list(Path(td).glob("*.tmp")), str(list(Path(td).iterdir())))

print("\n[S2] state：坏文件不炸，返回默认（不能删，证据要留）")
with tempfile.TemporaryDirectory() as td:
    st = PSTATE.JsonState(Path(td))
    (Path(td) / "bad.json").write_text("{半截", encoding="utf-8")
    check("坏 JSON 返回默认", st.read("bad.json", {"x": 1}) == {"x": 1})
    check("坏文件仍然存在（没被静默清理）", (Path(td) / "bad.json").exists())

print("\n[S3] state：jsonl 追加与容错读")
with tempfile.TemporaryDirectory() as td:
    st = PSTATE.JsonState(Path(td))
    for i in range(3):
        st.append("log.jsonl", {"i": i})
    (Path(td) / "log.jsonl").write_text(
        (Path(td) / "log.jsonl").read_text(encoding="utf-8") + "坏行\n",
        encoding="utf-8")
    rows = st.read_lines("log.jsonl")
    check("三条都读到（坏行被跳过）", len(rows) == 3, str(rows))
    check("limit 生效", len(st.read_lines("log.jsonl", limit=2)) == 2)

print("\n[S4] state：jsonl 整表回写（读 → 去重 → 写回那一类）")
with tempfile.TemporaryDirectory() as td:
    st = PSTATE.JsonState(Path(td))
    check("回写成功", st.write_lines("todo.jsonl", [{"a": 1}, {"a": 2}]))
    check("读回一致（一条一行，不是缩进数组）",
          st.read_lines("todo.jsonl") == [{"a": 1}, {"a": 2}],
          repr((Path(td) / "todo.jsonl").read_text(encoding="utf-8")))
    st.write_lines("cn.jsonl", [{"问题": "中文值"}])
    check("中文不被转义成 \\uXXXX（清单是给人读的）",
          "中文值" in (Path(td) / "cn.jsonl").read_text(encoding="utf-8"),
          str(st.read_lines("cn.jsonl")))
    check("整表替换而不是追加（同一条不会越写越多）",
          st.write_lines("todo.jsonl", [{"a": 1}])
          and len(st.read_lines("todo.jsonl")) == 1)
    check("写后没有 .tmp 残留", not list(Path(td).glob("*.tmp")),
          str(list(Path(td).iterdir())))
    st.write_lines("txn.jsonl", [{"a": 1}])
    st.update_lines("txn.jsonl", lambda rows: (rows or []) + [{"b": 2}])
    check("update_lines：锁内读改写一条龙",
          st.read_lines("txn.jsonl") == [{"a": 1}, {"b": 2}],
          str(st.read_lines("txn.jsonl")))
    st.update_lines("txn.jsonl", lambda rows: None)
    check("update_lines：fn 返回 None 就不写（本轮无变化）",
          st.read_lines("txn.jsonl") == [{"a": 1}, {"b": 2}])
    check("update_lines 不留 .lock 之外的垃圾（.lock 是伴生锁文件，允许存在）",
          not list(Path(td).glob("*.tmp")),
          str(list(Path(td).iterdir())))
    check("空表 = 空文件，而不是把文件删掉",
          st.write_lines("todo.jsonl", [])
          and (Path(td) / "todo.jsonl").exists()
          and st.read_lines("todo.jsonl") == [])

print("\n[S5] state：子目录自动创建")
with tempfile.TemporaryDirectory() as td:
    st = PSTATE.JsonState(Path(td))
    check("能写到子目录", st.write("sub/dir/x.json", {"a": 1}))
    check("读得回来", st.read("sub/dir/x.json") == {"a": 1})

print("\n[E1] event：每次文件名不同（否则 inotify 只看到 MODIFY，会被去重吃掉）")
with tempfile.TemporaryDirectory() as td:
    ev = PEVENT.FileEvent(Path(td))
    p1 = ev.emit("test", x=1)
    time.sleep(0.01)
    p2 = ev.emit("test", x=1)
    check("两次都写成功", p1 is not None and p2 is not None, f"{p1} {p2}")
    check("文件名不同", p1 != p2, f"{p1} {p2}")
    d = json.loads(p1.read_text(encoding="utf-8"))
    check("内容含 event 与 payload", d["event"] == "test" and d["x"] == 1, str(d))

print("\n[C1] clock：FakeClock 让时间可控")
c = PCLOCK.FakeClock()
t0 = c.ts()
c.sleep(3600)
check("sleep 让时间前进（不真的睡）", c.ts() - t0 == 3600, str(c.ts() - t0))
check("now() 同步前进", c.now().timestamp() == c.ts(), str(c.now()))

print("\n[C2] clock：SystemClock 的 ts 单调可用")
s = PCLOCK.SystemClock()
check("ts 是浮点数", isinstance(s.ts(), float))
check("now 是 datetime", hasattr(s.now(), "year"))

print("\n[C3] clock：now_ts 显式 now 优先 / 缺省取系统时间")
check("显式 now 归一为 float", PCLOCK.now_ts(12) == 12.0 and isinstance(PCLOCK.now_ts(12), float))
check("缺省取当前时间", PCLOCK.now_ts() > 1_600_000_000)

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if F:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
