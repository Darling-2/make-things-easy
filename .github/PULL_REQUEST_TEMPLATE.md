<!--
PR checklist — the regression suite is the contract:
python3 tests/run-local.py must be green (zero external calls).
-->

## What does this change? / 改了什么

<!-- One paragraph. If it fixes an issue, link it. -->

## Which gates did you run? / 跑了哪些闸

- [ ] `python3 tests/run-local.py` — 全量离线回归（~15 min）
- [ ] `python3 scripts/arch-map.py --check` — 分层与闭合
- [ ] `python3 scripts/docscheck.py` — 文档/CLI 一致
- [ ] `python3 scripts/privacy-scan.py` — 发布卫生：密钥/个人信息 0 命中
- [ ] New unit tests registered in `docs/ARCHITECTURE_ZH.md` §14.1
- [ ] New docs registered in `docs/README.md`

## Honesty notes / 诚实备注

<!-- Fail-closed semantics? Ledger changes? Knob sync (six places)?
     Anything the reviewers should be suspicious of. -->
