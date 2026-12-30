#!/usr/bin/env python3
"""系统状态卡（用户口径 2026-11-14：不让其他 agent 探索时读到过时信息/误判）。

每次 flow 启动（考卷换届时机）与 due 每日刷新 life/SYSTEM-STATUS.md：
当前版本、git HEAD、服务状态、交付指标、闸命中账、最近交付、能力清单。
自主线探索/外部 agent 读这一张卡，看到的就是"现在"而不是记忆里的过去。
零模型调用、只读账本与 metrics。
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

LIFE = Path(os.environ.get("AGENT_STACK_LIFE_DIR")
            or (Path(os.environ.get("AGENT_STACK_HOME") or Path.home()) / "life"))


def _metrics() -> dict:
    """从账本直读与 metrics 相同口径的数字（不起 HTTP）。"""
    out = {}
    try:
        from agent_stack.apps import console as C
        q = C.eval_quality() if hasattr(C, "eval_quality") else {}
        out["quality"] = (q.get("latest") or {})
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（指标读不到留空，不挡状态卡）
        out["quality_error"] = type(exc).__name__
    return out


def _services() -> list[str]:
    """服务状态（S3b：统一服务层；问不到显式 unknown，不显示成 ?/inactive）。"""
    units = ("agent-flow", "agent-autonomy", "agent-system-manager", "agent-dashboard")
    try:
        from agent_stack.ops import services
        from agent_stack.ops.loopd import service_state_text
    except Exception:  # noqa: BLE001  # noqa: swallow（服务层未就绪：unknown）
        return [f"{u}=unknown" for u in units]
    states = []
    for u in units:
        try:
            state = service_state_text(services.status(u))
        except Exception:  # noqa: BLE001  # noqa: swallow（单个单元异常=unknown）
            state = "unknown"
        states.append(f"{u}={state}")
    return states


def _recent_deliveries(n: int = 3) -> list[str]:
    try:
        lines = (LIFE / "autonomy.jsonl").read_text(
            encoding="utf-8", errors="replace").splitlines()[-800:]
    except OSError:
        return []
    out = []
    for line in reversed(lines):
        try:
            d = json.loads(line)
        except ValueError:  # noqa: swallow（丢一条残缺账本行 = 状态卡少展示一条 integrated 记录：只读卡片无写副作用，其余行照常渲染）
            continue
        if str(d.get("kind")) == "integrated":
            tname = str(d.get("topic") or "")
            # 幻影过滤（2026-11-15）：并行 agent 的沙盒流水线会把 integrated
            # 行写进生产 life 账（其 tmp topics 不在生产 topics/）——账上行
            # 在、目录不存在 = 不是真实交付，不进状态卡。
            topics_root = Path(os.environ.get("AGENT_STACK_TOPICS")
                               or (Path(os.environ.get("AGENT_STACK_HOME")
                                        or Path.home()) / "topics"))
            if not (topics_root / tname / "meta.json").is_file():
                continue
            out.append(f"{tname[:44]}"
                       f"（轮数 {d.get('rounds')}，缺陷 {d.get('defects')}）")
            if len(out) >= n:
                break
    return out


def render() -> str:
    import importlib.metadata as _md
    try:
        version = _md.version("agent-stack")
    except Exception:  # noqa: BLE001  # noqa: swallow（元数据读不到回退文件常量）
        try:
            version = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
            version = version.split('version = "')[1].split('"')[0]
        except Exception:  # noqa: BLE001  # noqa: swallow（连 pyproject 都读不到：版本留问号）
            version = "?"
    head = ""
    try:
        from agent_stack.ports import gitcmd as GITCMD
        head = GITCMD.run(["rev-parse", "HEAD"], cwd=ROOT,
                          timeout=15).stdout.strip()[:12]
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（git 不可用=HEAD 留空）
        head = f"git-error({type(exc).__name__})"

    q = _metrics().get("quality") or {}
    lines = [
        "# 系统状态卡（自动刷新，勿手改）",
        f"- 刷新时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"- 版本：{version}（HEAD {head}）",
        f"- 服务：{'、'.join(_services())}",
        f"- 交付指标：一次通过率 {q.get('first_pass_rate')}｜"
        f"部分交付（近7天） {q.get('skip_continue_recent')}｜"
        f"闭环 {q.get('closed_total')}｜中位耗时 {q.get('median_hours')}h",
        f"- 闸命中账：{json.dumps(q.get('gates') or {}, ensure_ascii=False)}",
        "- 最近交付：",
    ]
    lines += [f"  - {x}" for x in _recent_deliveries()]
    lines += [
        "- 能力边界（详见 docs/STATUS_ZH.md §8）：确定性控制面 + "
        "任意 agent 执行、Quad 唯一引擎；真实 agent 同预算 pilot 与 "
        "magpie/LiteLLM/MCP 实机联调未证明，不宣称优于单 agent",
        "- 交互入口：agent-stack flow submit / agent-stack dash / "
        "控制台 :9200（token 在 config/private/secrets.env，兼容旧版 config/stack.env）",
    ]
    return "\n".join(lines) + "\n"


def main() -> int:
    out = LIFE / "SYSTEM-STATUS.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render(), encoding="utf-8")
    print(f"SYSTEM-STATUS.md 已刷新（{out}）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
