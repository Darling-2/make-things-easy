# Security Policy / 安全策略

## Reporting a vulnerability

Open a GitHub **Security Advisory** (Security tab → Report a vulnerability)
or contact the maintainers privately. Please do not open a public issue for
exploitable findings.

## Design posture (what the system already enforces)

- **Keys never enter git.** Secrets live in the private partition
  `config/private/secrets.env` (dir 0700 / file 0600, gitignored; legacy
  `config/stack.env` still read at lower priority); `config/providers.json`
  routes only. `scripts/privacy-scan.py` scans every Git-tracked file for
  key-shaped tokens, private keys, personal home paths, private IPs, real
  email addresses and sensitive filenames; it exits 1 on a hit and runs in CI
  (unit test `tests/unit/test_privacy_scan.py` also pins the real repo to
  zero findings). Sandboxes mask the private partition so commands run by
  models cannot read it.
- **Loopback by default.** The console (`:9200`) and the agent gateway
  (`:9300`) bind to loopback unless a token is configured — do not
  port-forward them unauthenticated. Console actions are rate-limited per IP
  and token-gated (`?t=<DASH_TOKEN>`).
- **Authorization-only human gate.** The autonomy loop may modify itself,
  restart itself, and re-plan itself. It must stop for a human only on
  outward side effects: publishing to external repos, creating accounts,
  spending money, uploading data off-device. Escalations are recorded in
  `needs-human.jsonl` with a dedup signature.
- **Fail-closed everywhere.** Merges without a verified common ancestor are
  refused; milestones without real final-review passes cannot land;
  deliveries without checker passes cannot close.
- **Supply chain is fail-closed.** Skills/plugins installed into the runtime
  are inventoried and audited (`test_skills_audit`); knowledge/proposals are
  written append-only with lineage so poisoned "improvements" can be traced
  and reverted (the Darwin Gödel Machine reward-hacking lesson).

## Deployment hardening checklist

1. Keep the host off the public internet; use Tailscale/WireGuard for remote access.
2. `config/private/secrets.env`: least-privilege keys (a free-tier aggregator key that
   can't spend is better than a production key).
3. `DASH_TOKEN`: long random string; rotate if it ever appears in a screenshot.
4. Review `needs-human.jsonl` regularly — it is the system asking for consent.
5. The sandbox (`runtime/sandbox.py`) and privilege layer (`runtime/priv.py`)
   gate execution paths; do not weaken them to "make something work" — open
   an issue describing the wall you hit instead.
