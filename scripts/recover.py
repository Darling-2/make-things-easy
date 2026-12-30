#!/usr/bin/env python3
"""recover.py — 独立于主执行器的恢复路径

为什么需要它
------------
自主循环（life.py）会改配置、改脚本、改服务。如果它把配置改坏了、
或者它自己起不来，**谁来修？** 原来没有答案：所有恢复逻辑都在 life.py 里，
而被改坏的恰好可能是 life.py 依赖的东西。这是"用同一个执行器修它自己"
的经典死结。

这个脚本刻意做成**最小依赖**：
  · 不 import life.py、不 import agent-bridge
  · 只用标准库 + yaml
  · 只做四件事：配置能解析吗、关键服务活着吗、网关通吗、hermes 能起吗
  · 修不好就大声记录，不做更激进的事

四步
----
1. **配置自愈**：每个受管 config.yaml 先试解析。
   解析成功 → 存一份 last-known-good（带 sha256）。
   解析失败 → 从 last-known-good 还原，并记录。
   这一条覆盖了"life 把 YAML 改坏导致 hermes 起不来"这个最危险的情况。
2. **服务重启**：白名单里的用户服务不在 active → restart。
   每个单元每小时最多重启 3 次（防重启风暴）。
3. **网关探测**：FreeLLMAPI /v1/models 不通 → 重启一次网关。
4. **运行时探测**：`hermes --version` 失败 → 只记录，不自作主张。
   这一步失败通常意味着 Hermes 自身坏了，改配置救不回来。

用法
----
    recover.py                # 跑一轮
    recover.py --dry-run      # 只说会做什么
    recover.py --status       # 只看状态，不修

退出码：0 = 一切正常或已修复；1 = 仍有未解决的问题（会写进日志）
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

# 直接 `python3 scripts/recover.py` 时不会自动带 PYTHONPATH=src：引导必须
# 在任何 agent_stack / scripts 内模块 import 之前（entrypoint-check 锁顺序）。
_HERE = Path(__file__).resolve().parent
for _p in (str(_HERE.parent / "src"), str(_HERE)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from agent_stack.ports import exec as PEXEC  # noqa: E402  唯一执行实现
from agent_stack import config as STACKCONF  # noqa: E402  密钥/敏感分区唯一入口
from agent_stack.runtime.paths import home as _paths_home, life_dir  # noqa: E402

import priv as PRIV  # noqa: E402  特权动作唯一通路（docker 组已摘）

# 个人目录根走 AGENT_STACK_HOME（测试/多 home 隔离）；仓库根优先 env，
# 否则按本文件定位——写死 `~/agent-stack` 时仓库不在默认位置（或换了
# 检出目录）heal_units 会拿另一份 systemd/ 副本当基准、租约清理也会
# import 到另一份 agent_stack。
HOME = _paths_home()
HERMES = HOME / ".hermes"
STACK = Path(os.environ.get("AGENT_STACK_ROOT")
             or Path(__file__).resolve().parents[1])
STATE = HERMES / "state"
LASTGOOD = STATE / "lastgood"
COUNTER = STATE / "recover-restarts.json"
LOG = HERMES / "logs" / "recover.log"

# 期望一直活着的用户服务。故意不含 bot-*（图形桌面掉了不影响 agent），
# 也不含 xrdp（系统级，需要 sudo）。
EXPECT_UNITS = [
    "hermes-gateway",
    "hermes-dashboard",
    "agent-dashboard",
    # agent-task-runtime 已停用（见 bin/agent-stack 的同名说明）。
    "agent-bridge.path",
]
MAX_RESTARTS_PER_HOUR = 3


def log(msg: str) -> None:
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line)
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:  # noqa: BLE001  # noqa: swallow（上一行已经 print（journal 收得到），落副本失败不再叠噪声）
        pass


_FIXES: list[str] = []


def fixed(msg: str) -> None:
    """记一条"已经修好"的动作。

    和 log 分开的原因：最终汇总必须能说清"这轮修了几件事"。
    只报"一切正常"会让巡检的人误以为没动手，实际刚改过系统。
    """
    _FIXES.append(msg)
    log(f"✓ {msg}")


def sh(cmd: list[str], timeout: int = 20) -> tuple[int, str]:
    """走 ExecPort（唯一执行实现）。"""
    r = PEXEC.run(cmd, timeout=timeout)
    return r.rc, r.all


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()[:16]


# ── 1. 配置自愈 ──────────────────────────────────────────────
def managed_configs() -> list[Path]:
    out = [HERMES / "config.yaml"]
    prof = HERMES / "profiles"
    if prof.is_dir():
        out += sorted(p / "config.yaml" for p in prof.iterdir() if p.is_dir())
    return [p for p in out if p.exists()]


def _parse_ok(p: Path) -> tuple[bool, str]:
    try:
        import yaml

        yaml.safe_load(p.read_text(encoding="utf-8"))
        return True, ""
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"


def heal_configs(dry: bool) -> list[str]:
    """返回仍未解决的问题列表。"""
    problems: list[str] = []
    LASTGOOD.mkdir(parents=True, exist_ok=True)

    for cfg in managed_configs():
        # last-known-good 的键用相对 ~/.hermes 的路径，换机器也能对上
        try:
            rel = cfg.relative_to(HERMES)
        except ValueError:
            rel = Path(cfg.name)
        key = str(rel).replace("/", "__").replace(os.sep, "__")
        good = LASTGOOD / key
        shafile = LASTGOOD / (key + ".sha")

        ok, err = _parse_ok(cfg)
        if ok:
            try:
                cur = _sha(cfg)
                if not good.exists() or _sha(good) != cur:
                    if not dry:
                        shutil.copy2(cfg, good)
                        shafile.write_text(cur, encoding="utf-8")
                        log(f"配置正常，已更新 last-known-good：{rel}")
            except Exception as exc:  # noqa: BLE001
                log(f"! 保存 last-known-good 失败 {rel}: {exc}")
            continue

        # 解析失败 —— 这才是需要恢复的场景
        log(f"✗ 配置无法解析：{rel}（{err[:120]}）")
        if not good.exists():
            problems.append(f"{rel} 损坏且没有可用的 last-known-good")
            log(f"! {rel} 没有可用备份，无法自动恢复")
            continue
        if dry:
            log(f"[dry-run] 会从 last-known-good 还原 {rel}")
            continue
        try:
            shutil.copy2(good, cfg)
            saved = shafile.read_text(encoding="utf-8").strip() if shafile.exists() else "?"
            fixed(f"已从 last-known-good 还原 {rel}（备份 sha={saved}）")
        except Exception as exc:  # noqa: BLE001
            problems.append(f"{rel} 还原失败：{exc}")
            log(f"! 还原 {rel} 失败：{exc}")
            continue
        ok2, err2 = _parse_ok(cfg)
        if not ok2:
            problems.append(f"{rel} 还原后仍无法解析：{err2[:80]}")
            log(f"✗ 还原后仍无法解析 {rel}：{err2[:120]}")

    return problems


# ── 2. 服务重启 ──────────────────────────────────────────────
def _load_counter() -> dict:
    try:
        return json.loads(COUNTER.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001  # noqa: swallow（恢复计数文件读坏按空计数起步，重启恢复流程照常走）
        return {}


def _save_counter(d: dict) -> None:
    try:
        COUNTER.parent.mkdir(parents=True, exist_ok=True)
        COUNTER.write_text(json.dumps(d), encoding="utf-8")
    except Exception:  # noqa: BLE001  # noqa: swallow（计数器写不下去就少计一次：最坏这一轮多试一次恢复）
        pass


def heal_services(dry: bool) -> list[str]:
    problems: list[str] = []
    counter = _load_counter()
    now = time.time()

    for unit in EXPECT_UNITS:
        rc, out = sh(["systemctl", "--user", "is-active", unit], timeout=10)
        state = (out or "").strip().splitlines()[0] if out else "unknown"
        if state == "active":
            continue
        log(f"! {unit} 状态 = {state}")

        hist = [t for t in (counter.get(unit) or []) if now - t < 3600]
        if len(hist) >= MAX_RESTARTS_PER_HOUR:
            problems.append(f"{unit} 一小时内已重启 {len(hist)} 次，放弃（可能在崩溃循环）")
            log(f"✗ {unit} 重启次数超限，不再尝试")
            counter[unit] = hist
            continue

        if dry:
            log(f"[dry-run] 会重启 {unit}")
            continue

        sh(["systemctl", "--user", "restart", unit], timeout=60)
        hist.append(now)
        counter[unit] = hist
        time.sleep(2)
        rc2, out2 = sh(["systemctl", "--user", "is-active", unit], timeout=10)
        if (out2 or "").strip() == "active":
            fixed(f"已重启 {unit}")
        else:
            problems.append(f"{unit} 重启后仍不是 active（{(out2 or '').strip()}）")
            log(f"✗ {unit} 重启后仍不是 active：{(out2 or '').strip()}")

    _save_counter(counter)
    return problems


# ── 2a. systemd 单元自愈 ────────────────────────────────────
def heal_units(dry: bool) -> list[str]:
    """单元文件被改坏 → 从仓库副本还原 + daemon-reload。

    盲审指出的缺口（C1）：原来只有 `checkpoint.py restore` 能还原单元文件，
    而那是**人工**动作。recover.py 每 10 分钟跑一次却不管单元文件——
    单元坏了要等人发现。

    last-known-good 用**仓库里的 `systemd/`**：它受 git 保护、永远在，
    不需要时间戳快照。
    """
    problems: list[str] = []
    src_dir = STACK / "systemd"
    dst_dir = HOME / ".config" / "systemd" / "user"
    if not src_dir.is_dir() or not dst_dir.is_dir():
        return problems

    changed = 0
    for src in sorted(src_dir.iterdir()):
        if src.suffix not in (".service", ".timer", ".path"):
            continue
        dst = dst_dir / src.name
        try:
            want = src.read_bytes()
        except OSError as exc:
            log(f"! 读不出仓库里的单元 {src.name}：{exc}")
            continue
        if dst.exists():
            try:
                if dst.read_bytes() == want:
                    continue
            except OSError as exc:
                # 读不出来就当不一致，走还原（比"跳过"安全）
                log(f"! 读不出已安装的单元 {dst.name}：{exc}，按不一致处理")
        log(f"! 单元文件与仓库不一致：{src.name}")
        if dry:
            log(f"[dry-run] 会还原 {src.name}")
            continue
        try:
            dst.write_bytes(want)
            changed += 1
            fixed(f"已还原单元 {src.name}")
        except OSError as exc:
            problems.append(f"{src.name} 还原失败：{exc}")
            log(f"✗ {src.name} 还原失败：{exc}")

    if changed and not dry:
        rc, out = sh(["systemctl", "--user", "daemon-reload"], timeout=30)
        if rc == 0:
            fixed(f"daemon-reload（还原 {changed} 个单元）")
        else:
            problems.append(f"daemon-reload 失败：{out[:60]}")
            log(f"✗ daemon-reload 失败：{out[:80]}")
    return problems


# ── 2b. 容器参数自愈 ────────────────────────────────────────
def _latest_container_snapshot() -> dict | None:
    """取最新检查点里的 containers.json；坏检查点跳过并记日志。"""
    cps = sorted((life_dir() / "checkpoints").glob("2*"), reverse=True)
    for c in cps:
        f = c / "containers.json"
        if not f.exists():
            continue
        try:
            return json.loads(f.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            # 盲审 C2：恢复路径里"看不见的失败"最危险，必须记录
            log(f"! 检查点 {c.name} 的 containers.json 读不出来："
                f"{type(exc).__name__}")
            continue
    return None


def _heal_container_memory(name: str, hc: dict, wc: dict, dry: bool,
                           problems: list[str]) -> None:
    """内存上限不一致时按快照还原；dry-run 只打印。"""
    if int(hc.get("Memory") or 0) == int(wc.get("Memory") or 0):
        return
    m = int(wc.get("Memory") or 0)
    log(f"! {name} 内存上限 {hc.get('Memory')} ≠ 快照 {m}")
    if dry:
        log(f"[dry-run] 会 docker update --memory {m} {name}")
        return
    if m <= 0:
        return
    rc, out = sh(PRIV.docker(
        ["docker", "update", "--memory", str(m), name]), timeout=30)
    if rc == 0:
        fixed(f"已还原 {name} 内存上限为 {m}")
    else:
        problems.append(f"{name} 内存还原失败：{out[:60]}")
        log(f"✗ {name} 还原失败：{out[:60]}")


def _report_restart_drift(name: str, hc: dict, wc: dict) -> None:
    """重启策略不一致只报告（改策略需要重建容器，超出可逆操作范围）。"""
    cur_policy = str((hc.get("RestartPolicy") or {}).get("Name") or "")
    want_policy = str((wc.get("RestartPolicy") or {}).get("Name") or "")
    if cur_policy == want_policy:
        return
    log(f"! {name} 重启策略 {cur_policy} ≠ "
        f"快照 {want_policy}（需重建容器，只报告）")


def heal_containers(dry: bool) -> list[str]:
    """比对容器当前参数与最近检查点里的快照，不一致就还原。

    为什么需要：`docker update --memory 300m freellmapi` 这类改动
    **不落在任何文件里**，文件级检查点与 git 都还原不了。而容器内存上限
    被改小会直接导致上游 502/超时——这正是"改坏了没人修"的典型场景。
    """
    problems: list[str] = []
    snap = _latest_container_snapshot()
    if not snap:
        log("· 没有容器快照（先跑一次 checkpoint.py create）")
        return problems

    for name, want in snap.items():
        cur = sh(PRIV.docker(["docker", "inspect", name]), timeout=20)
        if cur[0] != 0:
            # 盲审 C2：不能静默跳过——恢复路径里的"看不见的失败"最危险。
            log(f"! {name} inspect 失败（容器可能已不存在），跳过")
            continue
        try:
            c = json.loads(cur[1])[0]
        except Exception as exc:  # noqa: BLE001
            log(f"! {name} 的 inspect 输出解析失败：{type(exc).__name__}，跳过")
            continue
        hc = (c.get("HostConfig") or {})
        wc = (want.get("HostConfig") or {})
        # 只比对这两项：内存上限与重启策略。其它参数（端口/挂载）改动需要重建容器，
        # 超出"可逆操作"的范围，只报告不动手。
        _heal_container_memory(name, hc, wc, dry, problems)
        _report_restart_drift(name, hc, wc)
    return problems


# ── 3. 网关探测 ──────────────────────────────────────────────
def _stack_env(key: str) -> str:
    try:
        return STACKCONF.secret(key)
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到密钥分区返回空串，网关探测按"没配"处理）
        return ""


def heal_gateway(dry: bool) -> list[str]:
    """网关探测。

    **必须区分"连不上"和"连上了但被拒"。**
    连不上（Connection refused / 超时）→ 进程或容器挂了，重启有意义。
    401/403 → 密钥不对或过期，重启一百次也没用，只会白抖一次服务；
    这时应该报出来让人换 key，而不是自动重启。
    """
    url = _stack_env("GATEWAY_URL") or "http://127.0.0.1:3001/v1"
    key = _stack_env("GATEWAY_KEY")
    target = f"{url.rstrip('/')}/models"
    req = urllib.request.Request(target, headers={"Authorization": f"Bearer {key}"} if key else {})

    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            r.read(2048)
        return []
    except urllib.error.HTTPError as exc:
        # 服务器有响应，只是拒绝了。这是配置问题，不是存活问题。
        hint = "密钥无效或过期" if exc.code in (401, 403) else f"HTTP {exc.code}"
        log(f"! 网关可达但返回 {exc.code}（{hint}）——不重启，重启修不了这个")
        return [f"网关返回 {exc.code}（{hint}）——检查 config/private/secrets.env（或 config/stack.env）的 GATEWAY_KEY"]
    except Exception as exc:  # noqa: BLE001
        log(f"! 网关连不上：{type(exc).__name__}: {exc}")

    if dry:
        log("[dry-run] 会重启 hermes-gateway")
        return []
    # 只有"连不上"才走到这里
    sh(["systemctl", "--user", "restart", "hermes-gateway"], timeout=60)
    time.sleep(3)
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            r.read(2048)
        fixed("重启网关后恢复正常")
        return []
    except Exception as exc2:  # noqa: BLE001
        log(f"✗ 重启后网关仍不通：{type(exc2).__name__}")
        return [f"网关仍不通（{type(exc2).__name__}）——检查 docker ps | grep freellmapi"]


# ── 4. 运行时探测 ────────────────────────────────────────────
def check_runtime() -> list[str]:
    rc, out = sh([str(HOME / ".local" / "bin" / "hermes"), "--version"], timeout=60)
    if rc == 0 and out:
        return []
    # 没有 Hermes 不等于这套部署坏了：壳（config/agents.json）可以把会话
    # 交给别的本机 CLI / 外部 agent（codebuddy / doubao / copilot / mcode…），
    # 那条路根本不经过 ~/.local/bin/hermes。问壳自己的解析结果：默认角色
    # 解析成外部/CLI manifest 后端时，Hermes 缺席是“不适用”，不是未解决项。
    try:
        sys.path.insert(0, str(STACK / "src"))
        from agent_stack.agents import shell as SHELL
        dec = SHELL.resolve("executor")
        meta = dec.meta or {}
        manifest = meta.get("manifest") or {}
        if dec.external or manifest.get("argv_template"):
            log(f"· Hermes 运行时不在（rc={rc}）；当前壳后端 = "
                f"{meta.get('backend') or meta.get('agent') or dec.kind}，不依赖 Hermes")
            return []
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（壳配置读不了就按原来的 Hermes 口径报）
        log(f"· 读壳配置失败（按 Hermes 口径继续）：{type(exc).__name__}: {exc}")
    log(f"✗ hermes 运行时异常 rc={rc}：{out[:160]}")
    return ["hermes 运行时不可用（这条本脚本修不了，需要人工）"]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--status", action="store_true", help="只看状态，不做任何修改")
    args = ap.parse_args()
    dry = args.dry_run or args.status

    problems: list[str] = []
    problems += heal_configs(dry)
    problems += heal_units(dry)
    problems += heal_services(dry)
    problems += heal_containers(dry)

    # 清理过期的模型租约。
    # 为什么放在恢复流程里：`_prune` 只在有人 acquire/available 时才跑。
    # 如果整晚没有 agent 要模型，一个卡住的持有会一直躺在状态文件里；
    # 虽然它不影响选择（读的时候也会剪枝），但"到期自动释放"这句话
    # 应该在没有流量时也成立。
    if not dry:
        try:
            import sys as _sys
            _sys.path.insert(0, str(STACK / "src"))
            from agent_stack.llm import policy as _pol
            n = _pol.reap()
            if n:
                fixed(f"清理 {n} 个过期模型租约")
        except Exception as exc:  # noqa: BLE001
            log(f"! 清理模型租约失败：{type(exc).__name__}")
    if not args.status:
        problems += heal_gateway(dry)
    problems += check_runtime()

    if problems:
        log(f"本轮有 {len(problems)} 个未解决问题：")
        for p in problems:
            log(f"  · {p}")
        return 1
    if _FIXES:
        log(f"本轮已修复 {len(_FIXES)} 项" + ("（只读模式，未动手）"
                                             if args.status else "："))
        for f in _FIXES:
            log(f"  · {f}")
    else:
        log("一切正常" + ("（只读模式）" if args.status else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
