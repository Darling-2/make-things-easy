#!/usr/bin/env python3
"""v6.80 结构化日志/指标地基（ports/obslog）。

覆盖：JSON 事件形状、字段脱敏（密钥形状+敏感键名）、level 过滤、
counter 聚合与 Prometheus 导出、日志目标不可写不抛且失败计数可见、
配置幂等、intake 受理接线。全程临时目录，不上网、不调模型。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests" / "unit"))

from agent_stack.ports import obslog as OBS  # noqa: E402


class ObslogCase(unittest.TestCase):
    def setUp(self):
        self._saved = {k: os.environ.get(k)
                       for k in (OBS.ENV_LEVEL, OBS.ENV_FILE, OBS.ENV_COUNTER_FILE)}
        self._tmp = tempfile.TemporaryDirectory()
        self.log_path = Path(self._tmp.name) / "obs.log"
        os.environ[OBS.ENV_LEVEL] = "INFO"
        os.environ[OBS.ENV_FILE] = str(self.log_path)
        os.environ[OBS.ENV_COUNTER_FILE] = str(Path(self._tmp.name) / "counters.json")
        OBS.reset_for_tests()

    def tearDown(self):
        OBS.reset_for_tests()
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    def rows(self) -> list[dict]:
        if not self.log_path.exists():
            return []
        return [json.loads(ln) for ln in
                self.log_path.read_text(encoding="utf-8").splitlines()
                if ln.strip()]


class JsonShapeTests(ObslogCase):
    def test_event_row_shape(self):
        OBS.log_event(OBS.get_logger("agent_stack.flow.demo"),
                      "quad.unit.step", topic="t1", unit_id="u1",
                      from_phase="INIT", to_phase="MICRO_PLANNING",
                      action="advance")
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(set(row),
                         {"ts", "ts_utc", "pid", "level", "logger",
                          "event", "fields"})
        self.assertEqual(row["level"], "INFO")
        self.assertEqual(row["logger"], "agent_stack.flow.demo")
        self.assertEqual(row["event"], "quad.unit.step")
        self.assertEqual(row["fields"]["to_phase"], "MICRO_PLANNING")
        self.assertIn("T", row["ts"])  # ISO8601

    def test_plain_logger_call_also_json(self):
        OBS.get_logger("agent_stack.demo").warning("plain message")
        rows = self.rows()
        self.assertEqual(rows[0]["event"], "plain message")
        self.assertEqual(rows[0]["fields"], {})

    def test_name_outside_namespace_is_adopted(self):
        log = OBS.get_logger("somewhere.else")
        self.assertEqual(log.name, "agent_stack.somewhere.else")

    def test_configure_idempotent_no_duplicate_rows(self):
        for _ in range(3):
            OBS.get_logger("agent_stack.demo")
        OBS.log_event(OBS.get_logger("agent_stack.demo"), "once.only")
        self.assertEqual(len(self.rows()), 1)


class RedactionTests(ObslogCase):
    def test_secret_shapes_redacted_in_fields(self):
        # 假密钥动态拼接：字面量写进文件会被 privacy-scan 当真密钥命中。
        fake_sk = "sk-" + "a" * 24
        fake_ghp = "ghp_" + "b" * 30
        OBS.log_event(
            OBS.get_logger("agent_stack.demo"), "demo.event",
            note=f"api_key={fake_sk} done",
            header="Authorization: Bearer abcdef123456",
            nested={"token_value": fake_ghp})
        raw = self.log_path.read_text(encoding="utf-8")
        self.assertNotIn(fake_sk, raw)
        self.assertNotIn("abcdef123456", raw)
        self.assertNotIn(fake_ghp, raw)
        self.assertIn("[REDACTED]", raw)

    def test_sensitive_key_names_redacted_wholesale(self):
        OBS.log_event(OBS.get_logger("agent_stack.demo"), "demo.event",
                      api_key="plain-looking-value",
                      password="hunter2",
                      ordinary="visible")
        fields = self.rows()[0]["fields"]
        self.assertEqual(fields["api_key"], "[REDACTED]")
        self.assertEqual(fields["password"], "[REDACTED]")
        self.assertEqual(fields["ordinary"], "visible")


    def test_json_jwt_dsn_cookie_shapes_redacted(self):
        # 地基补齐：JSON 形/JWT/DSN/Cookie/header/URL 密钥在日志侧
        # 同样打码（此前只在 transcripts 增量里，日志/审计会漏）。
        jwt = "eyJ" + "a" * 12 + "." + "b" * 12 + "." + "c" * 12
        dirty = (
            '{"api_key": "jsonsecret1", "ok": 1}\n'
            "Authorization: Basic dXNlcjpwYXNz\n"
            "Cookie: session=cookiesecret; theme=dark\n"
            "x-api-key: headersecret\n"
            "https://x.test/cb?key=urlsecret&ok=1\n"
            "postgres://user:dsnsecret@db:5432/app\n"
            f"jwt={jwt}")
        clean = OBS.redact(dirty)
        for leaked in ("jsonsecret1", "dXNlcjpwYXNz", "cookiesecret",
                       "headersecret", "urlsecret", "dsnsecret", jwt):
            self.assertNotIn(leaked, clean)
        self.assertIn('"api_key"', clean)
        self.assertIn("ok=1", clean)

    def test_token_count_fields_not_redacted(self):
        # 词界判定：input_tokens/output_tokens 是计数不是凭据。
        cleaned = OBS.clean_fields({
            "input_tokens": 42, "output_tokens": 7,
            "api_key": "x", "token_value": "y",
            "note": "input_tokens=42"})
        self.assertEqual(cleaned["input_tokens"], 42)
        self.assertEqual(cleaned["output_tokens"], 7)
        self.assertEqual(cleaned["api_key"], "[REDACTED]")
        self.assertEqual(cleaned["token_value"], "[REDACTED]")
        self.assertIn("input_tokens=42", cleaned["note"])
        self.assertFalse(OBS.is_sensitive_key("input_tokens"))
        self.assertTrue(OBS.is_sensitive_key("access_token"))


class LevelFilterTests(ObslogCase):
    def test_default_warning_hides_info(self):
        os.environ.pop(OBS.ENV_LEVEL)
        OBS.reset_for_tests()
        log = OBS.get_logger("agent_stack.demo")
        OBS.log_event(log, "quiet.info")
        OBS.log_event(log, "loud.warning", level=OBS.WARNING)
        events = [r["event"] for r in self.rows()]
        self.assertEqual(events, ["loud.warning"])

    def test_env_level_reconfigures(self):
        log = OBS.get_logger("agent_stack.demo")
        OBS.log_event(log, "at.info")
        os.environ[OBS.ENV_LEVEL] = "ERROR"
        log = OBS.get_logger("agent_stack.demo")
        OBS.log_event(log, "hidden.warning", level=OBS.WARNING)
        OBS.log_event(log, "shown.error", level=OBS.ERROR)
        events = [r["event"] for r in self.rows()]
        self.assertEqual(events, ["at.info", "shown.error"])

    def test_invalid_level_falls_back_and_counts(self):
        os.environ[OBS.ENV_LEVEL] = "LOUD"
        OBS.reset_for_tests()
        log = OBS.get_logger("agent_stack.demo")
        OBS.log_event(log, "hidden.info")
        OBS.log_event(log, "shown.warning", level=OBS.WARNING)
        self.assertEqual([r["event"] for r in self.rows()],
                         ["shown.warning"])
        self.assertGreaterEqual(OBS.failures(), 1)


class CounterTests(ObslogCase):
    def test_aggregation_and_prometheus_export(self):
        OBS.counter("quad_check_verdicts", {"gate": "C2", "verdict": "pass"})
        OBS.counter("quad_check_verdicts", {"gate": "C2", "verdict": "pass"})
        OBS.counter("quad_check_verdicts", {"gate": "C2", "verdict": "reject"})
        OBS.counter("autonomy_proposals", {"kind": "manager"}, value=3)
        text = OBS.snapshot()
        self.assertIn("# TYPE agent_stack_quad_check_verdicts_total counter",
                      text)
        self.assertIn(
            'agent_stack_quad_check_verdicts_total{gate="C2",verdict="pass"} 2',
            text)
        self.assertIn(
            'agent_stack_quad_check_verdicts_total{gate="C2",verdict="reject"} 1',
            text)
        self.assertIn(
            'agent_stack_autonomy_proposals_total{kind="manager"} 3', text)
        counts = OBS.counters()
        self.assertEqual(
            counts['agent_stack_quad_check_verdicts_total{gate="C2",verdict="pass"}'],
            2)

    def test_name_normalization(self):
        OBS.counter("agent_stack_already_total")
        OBS.counter("weird-name.with.dots")
        text = OBS.snapshot()
        self.assertIn("agent_stack_already_total 1", text)
        self.assertIn("agent_stack_weird_name_with_dots_total 1", text)

    def test_empty_snapshot_is_empty_not_fabricated_zero(self):
        self.assertEqual(OBS.snapshot(), "")


class FailureDisciplineTests(ObslogCase):
    def test_unwritable_target_falls_back_without_raising(self):
        blocker = Path(self._tmp.name) / "blocker"
        blocker.write_text("not a directory", encoding="utf-8")
        os.environ[OBS.ENV_FILE] = str(blocker / "obs.log")
        OBS.reset_for_tests()
        log = OBS.get_logger("agent_stack.demo")  # 不抛
        OBS.log_event(log, "still.alive", level=OBS.WARNING)  # 不抛
        self.assertGreaterEqual(OBS.failures(), 1)
        self.assertIn("agent_stack_obslog_failures_total", OBS.snapshot())

    def test_log_event_never_raises_on_bad_fields(self):
        class Exploding:
            def __str__(self):
                raise RuntimeError("boom")

        log = OBS.get_logger("agent_stack.demo")
        OBS.log_event(log, "bad.fields", value=Exploding())  # 不抛
        self.assertGreaterEqual(OBS.failures(), 1)


class IntakeWiringTests(ObslogCase):
    def test_submit_emits_accepted_event_and_counter(self):
        from _home_ctx import home_ctx
        from agent_stack.flow import intake as IN

        # home_ctx 的隔离 ROOT 下没有 config/limits.json，受理闸按
        # SAFE_FALLBACK（intake_cutover=False）fail-closed 拒绝——与
        # test_intake_cutover 同口径，显式种一份闸开配置再提交。
        import agent_stack.limits as L
        orig = L.LIMITS_FILE
        cfg = Path(self._tmp.name) / "config" / "limits.json"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(json.dumps({"unit": {
            "intake_cutover": True, "max_depth": 1,
            "topic_max_calls": 100, "topic_max_tokens": 100000,
            "topic_max_active_wall_h": 2.0, "max_total_units": 10}}),
            encoding="utf-8")
        L.LIMITS_FILE = cfg
        L._MERGED.clear()
        try:
            with home_ctx():
                result = IN.submit("写一份结构化日志地基的验收报告并自测",
                                   origin="human")
        finally:
            L.LIMITS_FILE = orig
            L._MERGED.clear()
        self.assertTrue(result.created)
        events = [r for r in self.rows() if r["event"] == "intake.accepted"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["fields"]["origin"], "human")
        self.assertTrue(events[0]["fields"]["created"])
        self.assertIn("agent_stack_intake_accepted_total", OBS.snapshot())


if __name__ == "__main__":
    unittest.main()
