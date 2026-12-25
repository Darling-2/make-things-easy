"""触发源巡检泵 —— schedule 到期 + file_drop 扫描的喂事件路径。

`triggers.py` 只做归一化与受理（谁来喂事件由部署层决定）；本模块是
那条喂事件路径的巡检实现：`pump_once()` 跑一轮——间隔型与 cron 型
定时触发到期则派发、文件投递目录扫描受理——webhook/github_issue 由
agent-gateway 的 HTTP 路由喂，不在这里。

规矩
----
- **默认无配置 = 行为不变**：`config/triggers.json` 不存在时
  `pump_once()` 直接返回空汇总，不建状态文件、不碰 intake。
- **幂等**：定时时隙键 = 间隔边界时间戳 / cron 触发时刻（本地时间，
  同一时隙重泵落同一 request_id，intake 去重）；文件投递键 = 文件名+内容哈希
  （triggers.scan_file_drop 已定）。状态文件只记每个定时源上次
  成功派发的时隙，泵崩了重跑不重复建 topic。
- **失败不吞、不连坐**：单个触发源出错记进汇总 errors 继续跑
  其余源；受理失败（配额/闸门）不更新 last_run，下一轮同槽重试。
- **cron 型真派发**：五字段表达式由 cron_expr 按本地时间求值；
  时隙 = 最近触发时刻，错过多个只派最近一个；首次运行只补派
  2 小时窗口内的时隙（防部署时补派陈年时隙）。表达式非法记进
  errors 明说，不跳过装没事。interval 与 cron 都配时 interval
  优先（既有行为不变）。

接线：supervisor 主循环每分钟调一次（scripts/supervisor.py §3.6）；
也可手动/外部调度跑 CLI：
`python3 -m agent_stack.gateways.external.trigger_pump --once`
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from agent_stack.gateways.external import cron_expr as CRON
from agent_stack.gateways.external import triggers as TR
from agent_stack.runtime.paths import life_dir


def _state_path() -> Path:
    """巡检状态文件（测试可传参覆盖）。运行状态不进仓库。"""
    env = os.environ.get("AGENT_STACK_TRIGGER_STATE", "").strip()
    if env:
        return Path(env).expanduser()
    return life_dir() / "trigger-pump-state.json"


def _load_state(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):  # noqa: swallow（状态文件缺失/损坏=从未跑过：时隙幂等键兜底去重，不会重复建 topic）
        return {}
    return data if isinstance(data, dict) else {}


def _save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    tmp.replace(path)


def _slot_for(cfg: TR.TriggerConfig, now: datetime) -> str:
    """间隔边界时隙标识：同一间隔窗内恒定，跨窗变化。"""
    window = cfg.interval_minutes * 60
    start = int(now.timestamp()) // window * window
    return datetime.fromtimestamp(start, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def pump_once(*, now: datetime | None = None,
              config_path: Path | str | None = None,
              state_path: Path | str | None = None,
              store=None) -> dict:
    """跑一轮巡检，返回汇总 dict（dispatched/filtered/skipped/errors）。

    无触发配置时返回空汇总且不写状态文件——默认部署行为不变。
    配置文件坏掉抛 TriggerError（明确报错，不静默当无配置）。
    """
    now = now or datetime.now(timezone.utc)
    summary: dict = {"at": now.isoformat(), "dispatched": [],
                     "skipped": [], "errors": []}
    configs = TR.load_triggers(config_path)
    if not configs:
        return summary
    spath = Path(state_path) if state_path else _state_path()
    state = _load_state(spath)
    last_runs: dict = state.get("last_run") or {}
    dirty = False
    for cfg in configs:
        try:
            if cfg.kind == TR.SCHEDULE:
                last = None
                raw_last = last_runs.get(cfg.name)
                if raw_last:
                    try:
                        last = datetime.fromisoformat(
                            str(raw_last).replace("Z", "+00:00"))
                    except ValueError:  # noqa: swallow（状态里的时间坏了当从未跑过：时隙键仍防重复建账）
                        last = None
                if cfg.interval_minutes > 0:
                    slot = _slot_for(cfg, now)
                    if last_runs.get(cfg.name) == slot:
                        summary["skipped"].append(
                            {"trigger": cfg.name,
                             "reason": f"时隙 {slot} 已派发"})
                        continue
                    if not TR.is_due(cfg, last_run=last, now=now):
                        summary["skipped"].append(
                            {"trigger": cfg.name, "reason": "未到期"})
                        continue
                elif cfg.cron.strip():
                    # cron 型：时隙 = 最近触发时刻（本地时间），幂等
                    # 与间隔型同口径。表达式非法抛 CronError 进
                    # errors 明说，不跳过装没事。
                    cron = CRON.parse(cfg.cron)
                    due = CRON.due_slot(cron, now, last_run=last)
                    if due is None:
                        prev = CRON.prev_at_or_before(cron, now)
                        if last is not None:
                            reason = f"时隙 {prev.isoformat()} 已派发"
                        else:
                            reason = (f"未到期（最近时隙 {prev.isoformat()} "
                                      "在首次补派窗口外，下次 "
                                      f"{CRON.next_after(cron, now).isoformat()}）")
                        summary["skipped"].append(
                            {"trigger": cfg.name, "reason": reason})
                        continue
                    slot = due.isoformat()
                    if last_runs.get(cfg.name) == slot:
                        summary["skipped"].append(
                            {"trigger": cfg.name,
                             "reason": f"时隙 {slot} 已派发"})
                        continue
                else:
                    summary["skipped"].append(
                        {"trigger": cfg.name,
                         "reason": "schedule 未配 interval_minutes/cron，"
                                   "无从判定到期"})
                    continue
                req, result = TR.dispatch_event(
                    cfg, {"slot": slot}, store=store)
                row = {"trigger": cfg.name, "slot": slot,
                       "ok": bool(result and result.ok),
                       "topic": result.topic if result else "",
                       "created": bool(result and result.created),
                       "error": result.error if result else ""}
                summary["dispatched"].append(row)
                if result and result.ok:
                    last_runs[cfg.name] = slot
                    dirty = True
            elif cfg.kind == TR.FILE_DROP:
                for req, result in TR.dispatch_file_drop(cfg, store=store):
                    summary["dispatched"].append(
                        {"trigger": cfg.name, "file": req.meta.get("path", ""),
                         "ok": bool(result.ok), "topic": result.topic,
                         "created": bool(result.created),
                         "error": result.error})
            else:
                summary["skipped"].append(
                    {"trigger": cfg.name,
                     "reason": f"{cfg.kind} 由 HTTP 路由喂事件，泵不处理"})
        except Exception as exc:  # noqa: BLE001
            # 单源失败不连坐其余源，但必须进汇总明说，不静默吞。
            summary["errors"].append(
                {"trigger": cfg.name,
                 "error": f"{type(exc).__name__}: {exc}"})
    if dirty:
        state["last_run"] = last_runs
        _save_state(spath, state)
    return summary


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="trigger-pump",
        description="触发源巡检：定时到期 + 文件投递扫描，跑一轮")
    ap.add_argument("--once", action="store_true",
                    help="跑一轮巡检并打印汇总 JSON（当前唯一模式）")
    ap.add_argument("--config", default="",
                    help="triggers.json 路径（默认 config/triggers.json）")
    ap.add_argument("--state", default="",
                    help="巡检状态文件（默认 ~/life/trigger-pump-state.json）")
    args = ap.parse_args(argv)
    try:
        summary = pump_once(config_path=args.config or None,
                            state_path=args.state or None)
    except TR.TriggerError as exc:
        print(json.dumps({"ok": False, "error": str(exc)},
                         ensure_ascii=False))
        return 1
    print(json.dumps({"ok": not summary["errors"], **summary},
                     ensure_ascii=False, indent=1))
    return 0 if not summary["errors"] else 1


if __name__ == "__main__":
    sys.exit(main())


__all__ = ["pump_once", "main"]
