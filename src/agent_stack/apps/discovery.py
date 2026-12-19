"""本机能力发现报告：已装 agent + 外部模型网关健康（只读）。

把 agents/registry.discover 与 gateways/model/external_gateway.probe
接进生产入口（agent-stack agents）：装了什么 agent、magpie/LiteLLM
网关活没活、有哪些模型，一眼看清。探测失败是结果不是异常，
网关没起就如实报 ok=False，不伪造健康。
"""
from __future__ import annotations


def report(*, which=None, opener=None, gateways=("magpie", "litellm"),
           timeout: float = 2.0) -> dict:
    from agent_stack.agents import registry
    from agent_stack.gateways.model import external_gateway
    agents = registry.discover(which=which) if which else registry.discover()
    probes = []
    for name in gateways:
        gw = external_gateway.resolve(name)
        probes.append(external_gateway.probe(gw, timeout=timeout,
                                             opener=opener))
    return {"agents": agents, "gateways": probes}


def render(rep: dict) -> str:
    lines = ["本机 agent（PATH 发现）:"]
    agents = rep.get("agents") or []
    if agents:
        for a in agents:
            lines.append(f"  {a['name']:<10} {a.get('command', '')} "
                         f"[{','.join(a.get('capabilities') or [])}]")
    else:
        lines.append("  （未发现已知 CLI agent；可在 config/agents.json 声明）")
    lines.append("外部模型网关（magpie/LiteLLM 聚合）:")
    for g in rep.get("gateways") or []:
        if g.get("ok"):
            models = g.get("models") or []
            lines.append(f"  {g['gateway']:<10} OK {g['base_url']} "
                         f"模型 {len(models)} 个"
                         + (f"（{', '.join(models[:5])}…）" if models else ""))
        else:
            lines.append(f"  {g['gateway']:<10} 未响应 {g['base_url']} "
                         f"({g.get('error', '')})")
    return "\n".join(lines)


def main() -> int:
    print(render(report()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
