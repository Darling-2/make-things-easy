import io, json, sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from agent_stack.agents.registry import discover, merge_configured, route
from agent_stack.gateways.model.external_gateway import probe, resolve
from agent_stack.contracts.unit_spec import normalize_spec

class PortableTests(unittest.TestCase):
    def test_discover_installed_agents(self):
        found = discover(which=lambda c: "/usr/bin/" + c if c in {"claude", "codex"} else None)
        self.assertEqual([d["name"] for d in found], ["claude", "codex"])
    def test_unit_agent_wins_and_fallback_is_explicit(self):
        reg = merge_configured(discover(which=lambda c: "/x" if c == "codex" else None), {})
        r = route(unit_agent="claude", role_agent="codex", registry=reg)
        self.assertEqual(r["agent"], "codex"); self.assertTrue(r["degraded"])
        r2 = route(unit_agent="codex", registry=reg)
        self.assertEqual((r2["agent"], r2["source"], r2["degraded"]), ("codex", "unit", False))
    def test_spec_agent_field(self):
        self.assertEqual(normalize_spec({"agent": "claude"})["agent"], "claude")
    def test_gateway_presets_and_probe(self):
        self.assertIn("3425", resolve("magpie")["base_url"])
        payload = json.dumps({"data": [{"id": "provider/model-a"}]}).encode()
        class Resp(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *a): return False
        r = probe(resolve("litellm"), opener=lambda req, timeout: Resp(payload))
        self.assertTrue(r["ok"]); self.assertEqual(r["models"], ["provider/model-a"])
        bad = probe(resolve("magpie"), opener=lambda req, timeout: (_ for _ in ()).throw(OSError("down")))
        self.assertFalse(bad["ok"])

if __name__ == "__main__":
    unittest.main()
