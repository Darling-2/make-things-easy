#!/usr/bin/env python3
"""swarm doctor 依赖面 OTel/tiktoken 版本与形状状态（第四十八批）。

钉住：版本只读发行元数据不 import 包本体；OTel 三发行包
（api/sdk/exporter）逐个报，只装 api 时命名空间在场也报
partial、trace/metrics 不就绪，不拿 find_spec 在场冒充管线
可用；元数据读错写未知不冒充未装；tiktoken 报发行版本与
配置编码名，编码形状/数据不探测；配了 trace/metrics endpoint
而管线未就绪进 warnings；render 带版本与未探测明说。
假 spec + 假发行元数据，不碰真安装。
"""

from __future__ import annotations

import sys
import tempfile
import types
from importlib.metadata import PackageNotFoundError
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.apps import swarm_doctor as SD              # noqa: E402
from agent_stack.store.topic import TopicStore               # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name: str, cond, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name} {detail}")
    return bool(cond)


def _deps(env=None, specs=(), versions=None):
    """假 spec 在场集合 + 假发行元数据跑 dependency_states。"""
    versions = versions or {}
    fake = types.SimpleNamespace(origin="/fake/pkg/__init__.py")

    def fake_version(dist):
        if dist in versions:
            value = versions[dist]
            if isinstance(value, Exception):
                raise value
            return value
        raise PackageNotFoundError(dist)

    merged = {"ORCA_CLI_COMMAND": "definitely-not-a-real-orca-cli"}
    merged.update(env or {})
    with mock.patch.object(
            SD, "find_spec",
            side_effect=lambda m: fake if m in specs else None), \
            mock.patch("importlib.metadata.version",
                       side_effect=fake_version):
        return {d["name"]: d for d in SD.dependency_states(merged)}


def main() -> int:
    # ── 真环境行形状（装没装都成立） ──
    deps = {d["name"]: d for d in SD.dependency_states(
        {"ORCA_CLI_COMMAND": "definitely-not-a-real-orca-cli"})}
    otel = deps["otel_sdk"]
    check("otel 行带三发行包与就绪字段",
          set(otel["distributions"]) == {"api", "sdk", "exporter"}
          and otel["shape_status"] in (
              "installed", "partial", "unknown", "not_installed")
          and otel["surfaces"] is None, str(otel))
    if not otel["available"]:
        check("otel 未装不就绪版本 None",
              otel["trace_ready"] is False
              and otel["metrics_ready"] is False
              and otel["version"] is None, str(otel))
    tik = deps["tiktoken"]
    check("tiktoken 行带版本字段与默认编码",
          "version" in tik and tik["surfaces"] is None
          and tik["encoding"] == "cl100k_base", str(tik))
    if not tik["available"]:
        check("tiktoken 未装版本 None 来源 not_installed",
              tik["version"] is None
              and tik["version_source"] == "not_installed", str(tik))

    # ── OTel 只装 api：命名空间在场也报 partial ──
    deps = _deps(specs={"opentelemetry"},
                 versions={"opentelemetry-api": "1.30.0"})
    otel = deps["otel_sdk"]
    check("只装 api 报 partial 不就绪",
          otel["available"] is True
          and otel["shape_status"] == "partial"
          and otel["trace_ready"] is False
          and otel["metrics_ready"] is False, str(otel))
    check("partial 逐包真数与缺包明说",
          otel["distributions"]["api"]["version"] == "1.30.0"
          and otel["distributions"]["sdk"]["installed"] is False
          and otel["distributions"]["exporter"]["installed"] is False
          and "opentelemetry-sdk" in otel["note"]
          and "exporter-otlp" in otel["note"], str(otel))

    # ── OTel 三包齐备 ──
    deps = _deps(specs={"opentelemetry"}, versions={
        "opentelemetry-api": "1.30.0",
        "opentelemetry-sdk": "1.30.0",
        "opentelemetry-exporter-otlp-proto-http": "1.30.0"})
    otel = deps["otel_sdk"]
    check("三包齐备 installed 就绪版本取 sdk",
          otel["shape_status"] == "installed"
          and otel["trace_ready"] is True
          and otel["metrics_ready"] is True
          and otel["version"] == "1.30.0"
          and otel["version_source"] == "distribution", str(otel))

    # ── OTel 全未装 / 元数据读错 / 元数据在但包找不着 ──
    otel = _deps()["otel_sdk"]
    check("全未装 not_installed",
          otel["shape_status"] == "not_installed"
          and otel["available"] is False
          and otel["trace_ready"] is False, str(otel))
    deps = _deps(specs={"opentelemetry"}, versions={
        "opentelemetry-api": "1.30.0",
        "opentelemetry-sdk": RuntimeError("metadata boom"),
        "opentelemetry-exporter-otlp-proto-http": "1.30.0"})
    otel = deps["otel_sdk"]
    check("元数据读错写未知不冒充未装",
          otel["shape_status"] == "unknown"
          and otel["distributions"]["sdk"]["installed"] is None
          and otel["distributions"]["sdk"]["version"] is None
          and otel["trace_ready"] is False, str(otel))
    deps = _deps(versions={
        "opentelemetry-api": "1.30.0",
        "opentelemetry-sdk": "1.30.0",
        "opentelemetry-exporter-otlp-proto-http": "1.30.0"})
    otel = deps["otel_sdk"]
    check("元数据在但命名空间找不着不就绪",
          otel["available"] is False
          and otel["shape_status"] == "partial"
          and otel["trace_ready"] is False, str(otel))

    # ── tiktoken 版本与编码名 ──
    deps = _deps(specs={"tiktoken"}, versions={"tiktoken": "0.8.0"})
    tik = deps["tiktoken"]
    check("tiktoken 读发行版本不 import",
          tik["available"] is True and tik["version"] == "0.8.0"
          and tik["version_source"] == "distribution"
          and tik["surfaces"] is None
          and "tiktoken" not in sys.modules, str(tik))
    deps = _deps(
        env={"AGENT_STACK_TOKENIZER_ENCODING": "o200k_base"},
        specs={"tiktoken"}, versions={"tiktoken": "0.8.0"})
    check("编码名读 env 配置",
          deps["tiktoken"]["encoding"] == "o200k_base",
          str(deps["tiktoken"]))
    deps = _deps(specs={"tiktoken"},
                 versions={"tiktoken": RuntimeError("boom")})
    check("tiktoken 元数据读不到版本未知",
          deps["tiktoken"]["version"] is None
          and deps["tiktoken"]["version_source"] == "unknown",
          str(deps["tiktoken"]))

    # ── endpoint 配了但管线未就绪进 warnings ──
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / "config").mkdir()
        (tmp / "topics").mkdir()
        fake = types.SimpleNamespace(origin="/fake/pkg/__init__.py")

        def fake_version(dist):
            if dist == "opentelemetry-api":
                return "1.30.0"
            raise PackageNotFoundError(dist)

        with mock.patch.object(
                SD, "find_spec",
                side_effect=lambda m: fake
                if m == "opentelemetry" else None), \
                mock.patch("importlib.metadata.version",
                           side_effect=fake_version):
            snap = SD.snapshot(
                store=TopicStore(tmp / "topics"),
                config_dir=tmp / "config",
                env={"HOME": str(tmp), "USERPROFILE": str(tmp),
                     "ORCA_CLI_COMMAND": "definitely-not-orca",
                     "AGENT_STACK_OTEL_ENDPOINT": "https://x.invalid",
                     "AGENT_STACK_OTEL_METRICS_ENDPOINT":
                     "https://x.invalid"})
        codes = {w["code"] for w in snap["warnings"]}
        check("partial 时 trace/metrics endpoint 双警告",
              "otel_no_sdk" in codes
              and "otel_metrics_no_sdk" in codes, str(codes))

    # ── render 带版本与未探测明说 ──
    deps = _deps(specs={"opentelemetry", "tiktoken"}, versions={
        "opentelemetry-api": "1.30.0",
        "opentelemetry-sdk": "1.30.0",
        "opentelemetry-exporter-otlp-proto-http": "1.30.0",
        "tiktoken": "0.8.0"})
    snap = {"level": "ok", "switches": [], "configs": [],
            "dependencies": [deps["otel_sdk"], deps["tiktoken"]],
            "ledger": {"corrupt_topics": 0, "corrupt_units": 0},
            "warnings": []}
    text = SD.render_text(snap)
    check("render otel 三包版本与状态",
          "api 1.30.0" in text and "sdk 1.30.0" in text
          and "exporter 1.30.0" in text
          and "状态 installed" in text, text)
    check("render tiktoken 版本编码与未探测",
          "tiktoken: 可用（版本 0.8.0" in text
          and "编码 cl100k_base" in text
          and "形状面未 import 不探测" in text, text)

    print(f"\n通过 {_ok} / 失败 {len(_bad)}")
    if _bad:
        print("失败项：" + ", ".join(_bad))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
