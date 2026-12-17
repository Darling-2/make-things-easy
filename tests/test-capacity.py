#!/usr/bin/env python3
"""并发度自适应（U2）：旧纯函数闸 + 新两层上限（设计内存 / 真实硬件）。

[A]–[G] 钉的是旧 `plan()/plan_parallelism()` 的利用率闸口径（设备没到高
占用就没有预估性限制），经典调度器与发现扇出仍在用。

[H]–[I] 钉的是统一准入 `system_slots()`：
  · 设计上限 `concurrency.system_budget_mb`（默认 4GB）÷
    `concurrency.session_mb`（默认 320MB）= 会话槽总数；
  · 设备比设计上限宽裕时跑满设计上限；设备更紧时只拿“可用内存 - 300MB
    保留线”的 75%（可用 2GB → 最多约 1.3GB），不把设备占满；
  · 最小占用单位是 agent 会话；槽位释放按优先级发
    （同 Unit task > 同 Topic Unit > 其他 Topic，见 test_api_pressure）。
"""
from __future__ import annotations

import sys
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent  # 本测试所在的仓库根（worktree 也适用）
sys.path.insert(0, str(STACK / "src"))

from agent_stack.runtime.capacity import (  # noqa: E402
    MEM_RESERVE_MB, plan, describe, wave_target, topic_target)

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


print("\n[A] 内存高于保留线 → 保险丝档（不再按每会话预估折算）")
n, why = plan(1754, 4, 0.3)
check("4GB 空闲（1754MB）→ 保险丝 16", n == 16, f"{n}｜{why}")
check("理由带内存/保留线/保险丝三个数",
      "内存" in why and "保留线" in why and "保险丝" in why, why)
check("理由明示不按预估折算（利用率闸口径）",
      "不按每会话预估" in why, why)

print("\n[B] 设备好坏不影响并发数（只有触底与否是闸）")
n16, why16 = plan(14000, 8, 0.5)
check("16GB → 同样是保险丝 16", n16 == 16, f"{n16}｜{why16}")
check("好坏设备并发数相同（预估折算已废除）", n16 == n, f"{n16} vs {n}")
n_ceiling, _ = plan(32000, 16, 0.0, ceiling=4)
check("运营上限能压住保险丝", n_ceiling == 4, str(n_ceiling))
n_big, _ = plan(32000, 16, 0.0, ceiling=32)
check("上限调高后真的开更多", n_big > n16, f"{n_big} vs {n16}")

print("\n[C] 资源低于保留线时必须返回 0（宁可不跑，不要 OOM）")
n0, why0 = plan(200, 4, 0.0)
check("可用内存低于保留线（300MB）→ 0", n0 == 0, f"{n0}｜{why0}")
check("理由说明了会 OOM", "OOM" in why0, why0)
n_floor, _ = plan(MEM_RESERVE_MB, 4, 0.0)
check("恰好等于保留线 → 0（≤ 判定）", n_floor == 0, str(n_floor))
n_above, _ = plan(MEM_RESERVE_MB + 1, 4, 0.0)
check("保留线上方 1MB → 放行（唯一真闸是下限）", n_above == 16, str(n_above))

print("\n[D] 只看内存：负载再高也不压并行度")
n_load, why_load = plan(4000, 2, 2.0)
check("2 核满载也不压（高于保留线 → 保险丝 16）", n_load == 16,
      f"{n_load}｜{why_load}")
n_half, _ = plan(4000, 4, 1.6)
check("负载 1.6 与 0.0 结果相同", n_half == plan(4000, 4, 0.0)[0], str(n_half))
check("负载只写进理由，不参与计算",
      "仅记录不限流" in why_load, why_load)
check("内存低于保留线返回 0（唯一硬约束）", plan(200, 4, 0.0)[0] == 0,
      str(plan(200, 4, 0.0)))

print("\n[E] 边界输入不崩")
for args in [(0, 0, 0.0), (-1, 4, 0.0), (1000, 0, 0.0), (1000, 4, -5.0),
             (1000, 4, 0.0, 0)]:
    try:
        nn, ww = plan(*args)
        check(f"plan{args} 返回合法值", isinstance(nn, int) and nn >= 0 and bool(ww),
              f"{nn}｜{ww}")
    except Exception as exc:  # noqa: BLE001
        check(f"plan{args} 不抛异常", False, f"{type(exc).__name__}: {exc}")

print("\n[G] 调度器真的接上了（配置 auto → 按利用率闸算）")
sys.path.insert(0, str(STACK / "scripts"))
import scheduler as S  # noqa: E402

n_now, why_now = S.max_concurrent_now()
check("当前设备算出 ≥1", n_now >= 1, f"{n_now}｜{why_now}")
check("理由非空（上限必须能在日志里看见）", bool(why_now.strip()), why_now)
check("配置里已改成 auto（不是写死数字）",
      not isinstance(S.cfg().get("max_concurrent"), int),
      str(S.cfg().get("max_concurrent")))
_exec_base = int((S.cfg().get("role_caps") or {}).get("executor", 3))
check("executor 上限随总并发放大", S.role_cap_now("executor", 8) > _exec_base,
      str(S.role_cap_now("executor", 8)))
check("planner 可以并行（子规划工作流），并随总并发放大",
      S.role_cap_now("planner", 8) > 1,
      str(S.role_cap_now("planner", 8)))
check("总并发回到基准时保持原比例",
      S.role_cap_now("executor", S.BASE_CONCURRENT) == _exec_base,
      str(S.role_cap_now("executor", S.BASE_CONCURRENT)))
_checker_base = int((S.cfg().get("role_caps") or {}).get("checker", 99))
if _checker_base <= 1:
    check("checker 配成单例时不放大", S.role_cap_now("checker", 8) == _checker_base,
          str(S.role_cap_now("checker", 8)))
else:
    _checker_want = max(1, round(_checker_base * 8 / 3))
    check(f"checker 按比例（{_checker_base}×8/3≈{_checker_want}）",
          S.role_cap_now("checker", 8) == _checker_want,
          str(S.role_cap_now("checker", 8)))

print("\n[F] 日志行")
check("describe 带出上限与理由",
      describe(3, "理由").startswith("并发上限 3："), describe(3, "理由"))

print("\n[H] plan_parallelism：三上界取最小；唯一真闸是内存下限")
from agent_stack.runtime.capacity import plan_parallelism  # noqa: E402

n_lo, why_lo = plan_parallelism(4, 4, avail_mb=200, cores=4)
check("内存低于保留线 → 0（不是 1，不许假装开工）", n_lo == 0, f"{n_lo}｜{why_lo}")
check("理由说明会 OOM", "OOM" in why_lo, why_lo)

n_ok, why_ok = plan_parallelism(2, 3, avail_mb=2000, cores=4, load1=0.0)
check("内存够 + 有 2 个任务 → 真的开到 2", n_ok == 2, f"{n_ok}｜{why_ok}")

n_wave, why_wave = plan_parallelism(4, 1, avail_mb=2000, cores=4, load1=0.0)
check("只有 1 个任务（拆不开的目标）→ 请求 4 也是 1",
      n_wave == 1, f"{n_wave}｜{why_wave}")
check("理由里点名「本波只有 1 个任务」", "本波" in why_wave, why_wave)

n_req, _ = plan_parallelism(1, 8, avail_mb=3000, cores=8, load1=0.0)
check("请求 1 → 1（请求值是上限，不许偷偷调大）", n_req == 1, str(n_req))

n_cpu, why_cpu = plan_parallelism(4, 4, avail_mb=3000, cores=4, load1=3.0)
check("高负载不再压并行度", n_cpu == 4, f"{n_cpu}｜{why_cpu}")
check("理由里仍记录 CPU/负载（排障要看）", "负载" in why_cpu, why_cpu)

n_ceil, _ = plan_parallelism(9, 9, avail_mb=30000, cores=16, load1=0.0, ceiling=4)
check("运营上限能压住并行度", n_ceil == 4, str(n_ceil))

n_many, _ = plan_parallelism(9, 9, avail_mb=1250, cores=16, load1=0.0)
check("1250MB 高于保留线 → 9（请求上界；预估折算已废除）",
      n_many == 9, f"{n_many}（闸只在 ≤300 收；保险丝只封顶不抬升）")

for args in [(0, 0, 0, 0), (-1, -1, 1000, 4), (4, 4, 1000, 0)]:
    try:
        nn, ww = plan_parallelism(*args)
        check(f"plan_parallelism{args} 返回合法值（0 是合法结果）",
              isinstance(nn, int) and nn >= 0 and bool(ww), f"{nn}｜{ww}")
    except Exception as exc:  # noqa: BLE001
        check(f"plan_parallelism{args} 不抛异常", False,
              f"{type(exc).__name__}: {exc}")

print("\n[I] 调度器状态：并发注册不许丢更新，死实例不许占槽位")
import tempfile  # noqa: E402
import threading  # noqa: E402

_td = tempfile.TemporaryDirectory()
S.STATE = Path(_td.name) / "state"
S.SCHED = S.STATE / "scheduler.json"
S.max_concurrent_now = lambda: (8, "测试固定 8")

_lost = 0
for _ in range(30):
    if S.SCHED.exists():
        S.SCHED.unlink()
    _bar = threading.Barrier(2)

    def _reg(name):
        _bar.wait()
        S.register("executor", name, "", 0, "P1")

    _ts = [threading.Thread(target=_reg, args=(x,)) for x in ("a", "b")]
    for _t in _ts:
        _t.start()
    for _t in _ts:
        _t.join()
    if len(S._load_state().get("instances") or {}) != 2:
        _lost += 1
check("并发注册不丢更新（无锁时实测 90/100 丢）", _lost == 0, f"{_lost}/30")

ok_r, why_r = S.register("executor", "dup", "", 0, "P1")
ok_r2, why_r2 = S.register("executor", "dup", "", 0, "P1")
check("重复注册是幂等的", ok_r and ok_r2 and "幂等" in why_r2, why_r2)
S.unregister("dup")

_import_time = __import__("time")
S._save_state({"instances": {
    "ghost_old": {"role": "executor", "pid": 0, "class": "P1",
                  "started_at": _import_time.time() - 99999},
    "ghost_dead": {"role": "executor", "pid": 999999, "class": "P1",
                   "started_at": _import_time.time()},
    "alive": {"role": "executor", "pid": __import__("os").getpid(),
              "class": "P1", "started_at": _import_time.time()},
}})
_live = S._load_live().get("instances") or {}
check("超龄实例被判死（40 小时僵尸就是这么来的）", "ghost_old" not in _live,
      str(sorted(_live)))
check("pid 已死的实例被判死", "ghost_dead" not in _live, str(sorted(_live)))
check("活着的实例保留", "alive" in _live, str(sorted(_live)))

_n, _why = S.sweep()
check("sweep 落盘回收", _n == 2 and len(
    S._load_state().get("instances") or {}) == 1, f"{_n}｜{_why}")

S.max_concurrent_now = lambda: (2, "测试固定 2")
S._save_state({"instances": {}})
_r = [S.register("executor", f"x{i}", "", 0, "P1")[0] for i in range(3)]
check("锁内再判并发上限：第 3 个被拒", _r == [True, True, False], str(_r))
_td.cleanup()

print("\n[H] 统一系统准入（系统上限 + 真实硬件；触顶不新增，结束才降）")
from agent_stack.runtime.capacity import system_slots  # noqa: E402

_w1, _ = system_slots(6, cpu=10.0, avail_mb=2000, active=0, cap=8)
check("CPU 10% / 内存充足：按请求放行 6 路", _w1 == 6, str(_w1))
_w2, _w2why = system_slots(10, cpu=95.0, avail_mb=2000, active=6, cap=8)
check("CPU 95% 且已有 6 路：不再新增（返回 0）", _w2 == 0, f"{_w2}｜{_w2why}")
check("理由说明维持当前 6 路", "维持当前 6 路" in _w2why, _w2why)
_w3, _w3why = system_slots(6, cpu=10.0, avail_mb=250, active=3, cap=8)
check("MemAvailable 250MB ≤ 300MB 保留线：不放新会话",
      _w3 == 0, f"{_w3}｜{_w3why}")
_t1, _ = system_slots(8, cpu=10.0, avail_mb=2000, active=3, cap=8)
check("系统上限 8、活跃 3 → 只新增 5", _t1 == 5, str(_t1))
_t2, _t2why = system_slots(8, cpu=95.0, avail_mb=2000, active=0, cap=8)
check("CPU 触顶但零活跃 → 允许 1 路探活", _t2 == 1, f"{_t2}｜{_t2why}")
_t3, _t3why = system_slots(8, cpu=10.0, avail_mb=2000, active=8, cap=8)
check("系统上限已占满 → 不再新增", _t3 == 0, f"{_t3}｜{_t3why}")
_t4, _ = topic_target(3, cpu=10.0, avail_mb=2000)
check("topic_target 走同一准入（请求 3 最多 3）", 0 <= _t4 <= 3, str(_t4))
_w4, _ = wave_target(3, cpu=10.0, avail_mb=2000)
check("wave_target 走同一准入（请求 3 最多 3）", 0 <= _w4 <= 3, str(_w4))

print("\n[I] 两层上限：系统设计内存 + 真实硬件额度（会话是最小占用单位）")
from unittest.mock import patch  # noqa: E402
from agent_stack.runtime import capacity as CAP  # noqa: E402
from agent_stack.runtime.capacity import (  # noqa: E402
    design_budget_mb, session_mb, hardware_allowance_mb, configured_ceiling)

check("设计上限是 4GB（配置项，不随设备变）", design_budget_mb() == 4096,
      str(design_budget_mb()))
check("设备可用 10GB → 硬件额度就是设计上限 4GB",
      hardware_allowance_mb(10240) == 4096, str(hardware_allowance_mb(10240)))
check("设备只剩 2GB → 系统最多约 1.3GB（给其他程序/OS 留余量）",
      1024 <= hardware_allowance_mb(2048) <= 1536,
      str(hardware_allowance_mb(2048)))
check("可用 250MB ≤ 保留线 → 0（会 OOM）", hardware_allowance_mb(250) == 0)

with patch.object(CAP, "session_cost",
                  return_value=(320, "实测夹具 320MB（样本 9）")):
    check("实测会话 320MB ÷ 4GB 设计上限 → 12 个会话槽",
          session_mb() == 320 and configured_ceiling() == 12,
          f"{session_mb()}MB={configured_ceiling()}")
    _s1, _s1why = system_slots(99, cpu=10.0, avail_mb=10240, active=0)
check("硬件宽裕：放行到设计上限 12 路", _s1 == 12, f"{_s1}｜{_s1why}")
with patch.object(CAP, "session_cost",
                  return_value=(320, "实测夹具 320MB（样本 9）")):
    _s2, _s2why = system_slots(99, cpu=10.0, avail_mb=2048, active=0)
check("硬件只剩 2GB：放行 4 路（约 1.3GB），不是 12 路",
      _s2 == 4, f"{_s2}｜{_s2why}")
with patch.object(CAP, "session_cost",
                  return_value=(320, "实测夹具 320MB（样本 9）")):
    _s3, _s3why = system_slots(99, cpu=10.0, avail_mb=2048, active=5)
check("已占 5 路超过当前硬件额度：不新增，维持现有等结束",
      _s3 == 0, f"{_s3}｜{_s3why}")
with patch.object(CAP, "session_cost", return_value=(0, "尚无实测样本")):
    _s4, _s4why = system_slots(99, cpu=10.0, avail_mb=10240, active=0)
check("还没有任何实测样本：只放 1 路取样，不拿默认 MB 冒充",
      _s4 == 1, f"{_s4}｜{_s4why}")

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if F:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
