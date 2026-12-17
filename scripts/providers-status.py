#!/usr/bin/env python3
"""打印模型供应商摘要，供 doctor / status 使用。

输出一行一个供应商，制表符分隔（10 列）：

    name <TAB> usable <TAB> has_key <TAB> chat模型数 <TAB> 是否默认
    <TAB> base_url <TAB> fallback <TAB> 是否必需 <TAB> 实际出口 <TAB> 全局出口

列的口径必须分开，别合并：
  · usable  —— **这条链路现在真的能发请求**（自己或出口有凭据）。
               doctor 用它决定是不是故障。
  · has_key —— 这家**自己**配没配密钥。用来区分"直连没配"和"不能用"。
  · 出口    —— `endpoint` 解析后真正发请求的供应商。2026-11-02 起注册表
               写 `egress: gateway`，所有模型来源的出口都是 gateway；
               路由器（magpie）例外，它只做选择、不发模型请求。
  · 必需    —— 默认兜底，或者自己的 hermes provider 就是它的出口。
               单出口时只有 gateway 是必需的；nous/amd/nvidia 缺直连密钥
               只是目录项没凭据，不影响任何请求。

**不含密钥内容**——只报"有没有"。密钥在 config/private/secrets.env（兼容旧版 config/stack.env，已 gitignore）。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

try:
    from agent_stack.llm import providers
except Exception as exc:  # noqa: BLE001
    print(f"# 无法导入 agent_stack.llm：{type(exc).__name__}: {exc}")
    raise SystemExit(1)

egress = providers.egress_name()
for d in providers.describe():
    # "必需" = 请求真的会从它出网：默认兜底，或它自己就是 hermes 出口。
    required = bool(d["default"] or (d.get("hermes") and d.get("hermes_route")
                                     and d.get("route") == d["name"]))
    print(f"{d['name']}\t{d.get('usable', d['has_key'])}\t{d['has_key']}\t"
          f"{d['chat_models']}\t{d['default']}\t{d['base_url']}\t"
          f"{d.get('fallback') or ''}\t{required}\t{d.get('route') or ''}\t"
          f"{egress}")
