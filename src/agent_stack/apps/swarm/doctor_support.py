"""swarm doctor 纯渲染/告警格式化 helper（从 doctor.py 抽出）。

这些函数是 doctor 报告文本/告警字典的纯格式化片段，只依赖入参；
独立成模块是为了控制 doctor.py 的存量上帝文件体积（只许拆小不许增长）。
"""
from __future__ import annotations

def _warnings_switch_config(sw: dict, cfg: dict, warn) -> None:
    if sw["guardrails"]["effective"] == "off":
        warn("guardrails_off", "guardrails 全关（output 密钥护栏不在岗）",
             "确认是有意关闭；恢复删 AGENT_STACK_GUARDRAILS 或设 output,input")
    if sw["a2a_delegate"]["effective"] and not cfg["a2a_delegates"]["exists"]:
        warn("a2a_delegate_no_config",
             "A2A 委派开关开但 a2a-delegates.json 不存在，委派永不命中",
             "由 config/a2a-delegates.example.json 复制声明，或关开关")
    if sw["tool_approval"]["effective"] and not cfg["tool_approval"]["exists"]:
        warn("tool_approval_no_policy",
             "工具审批开但无 tool-approval.json，只走动词分类（写/执行/外发/未知需审批）",
             "需要声明式 allow/deny/ask 时由 example 复制配置")


def _warnings_otel(sw: dict, dep: dict, warn) -> None:
    otel_dep = dep.get("otel_sdk") or {}
    if sw["otel_endpoint"]["effective"] \
            and not otel_dep.get("trace_ready"):
        warn("otel_no_sdk",
             "配了 OTEL endpoint 但 OTel 管线未就绪"
             f"（{otel_dep.get('shape_status') or 'unknown'}），"
             "只降级不上报",
             "装可选依赖 extras（otel，sdk+exporter 齐备）或撤 endpoint")
    if sw["otel_metrics_endpoint"]["effective"] \
            and not otel_dep.get("metrics_ready"):
        warn("otel_metrics_no_sdk",
             "配了 OTEL metrics endpoint 但 OTel 管线未就绪"
             f"（{otel_dep.get('shape_status') or 'unknown'}），"
             "只降级不上报",
             "装可选依赖 extras（otel，sdk+exporter 齐备）"
             "或撤 AGENT_STACK_OTEL_METRICS_ENDPOINT")


def _warnings_orca_hermes(dep: dict, warn) -> None:
    orca_dep = dep.get("orca_cli") or {}
    orca_ver = orca_dep.get("version") or {}
    if orca_dep.get("available") and orca_ver.get("status") in (
            "drift", "unpinned", "unknown"):
        warn(f"orca_version_{orca_ver['status']}",
             orca_ver.get("warning") or "Orca 版本状态未知",
             "实测通过 Orca 契约测试后把版本写进 "
             "AGENT_STACK_ORCA_PINNED_VERSION（或驱动 "
             "opts.pinned_version）；版本变更先跑契约测试再更新 pin")
    hermes_dep = dep.get("hermes_cli") or {}
    hermes_ver = hermes_dep.get("version") or {}
    if hermes_dep.get("engine") == "hermes" \
            and not hermes_dep.get("available"):
        warn("hermes_cli_missing",
             "默认执行引擎 Hermes 缺失"
             f"（{hermes_dep.get('command') or '未解析'} 不存在或"
             "不可执行），CLI 会话必失败",
             "安装 Hermes，或设 HERMES_BIN/config/runtime.json 的 "
             "bin 指向 agent CLI，或改 engine=command 模板/"
             "http/mailbox/api 驱动（已全走外部驱动可忽略）")
    elif hermes_dep.get("available") \
            and hermes_ver.get("status") == "unknown":
        warn("hermes_version_unknown",
             hermes_ver.get("warning") or "Hermes 版本探不到",
             "手工跑 hermes --version 核对；命令在场但版本未知，"
             "升级/排障时无从比对")


def _warnings_misc_switches(sw: dict, dep: dict, warn) -> None:
    if sw["tokenizer"]["effective"] == "tiktoken" \
            and not dep["tiktoken"]["available"]:
        warn("tokenizer_no_tiktoken",
             "AGENT_STACK_TOKENIZER=tiktoken 但未装 tiktoken，降级字符口径",
             "装 tiktoken 或撤该 env")
    if "双键只到位一键" in sw["ast_fallback"]["note"]:
        warn("ast_fallback_half_key",
             "AST 降级双键只到位一键，未启用（这是设计，不是故障）",
             "真要降级须同时设 AGENT_STACK_AST_FALLBACK=1 与 ACK=not-a-sandbox")
    if sw["ledger_rotation"]["note"].startswith("配置错误"):
        warn("ledger_rotation_config_error",
             "账本轮转配置错误，五本账本轮不轮转、只追加/整表"
             "重写会继续涨"
             f"（{sw['ledger_rotation']['note']}）",
             "修 AGENT_STACK_LEDGER_ROTATION/_MAX_LINES/"
             "_MAX_BYTES/_KEEP_SEGMENTS env")
    if sw["agent_card"]["raw"] == "partial":
        warn("agent_card_partial",
             "agent-card 只配了 DESCRIPTION/URL 之一，well-known 路由回 503",
             "两个都配或都撤")


def _warnings_a2a(sw: dict, a2a: dict, out: list, warn) -> None:
    """A2A 声明与委派/推送账本告警。"""
    if a2a:
        rows = a2a["delegates"].get("delegates") or []
        for row in rows:
            for issue in row["issues"]:
                if issue["level"] in ("warn", "error"):
                    out.append({"code": f"a2a_{issue['code']}:{row['name']}",
                                "level": issue["level"],
                                "message": issue["message"],
                                "remedy": issue["remedy"]})
        declared = [r for r in rows if r["oauth_declared"]]
        if declared and not sw["a2a_delegate"]["effective"]:
            warn("a2a_oauth_declared_delegate_off",
                 "delegate 声明了 oauth 字段但 AGENT_STACK_A2A_DELEGATE"
                 " 未开，委派永不命中、oauth 配置闲置",
                 "开委派开关，或撤 oauth 字段声明")
        if rows and not sw["a2a_client"]["effective"]:
            warn("a2a_delegates_client_off",
                 "已声明 delegate 但 AGENT_STACK_A2A_CLIENT=off 硬拉闸，"
                 "委派联网前必被拒",
                 "撤拉闸，或撤 delegate 声明")
        for issue in a2a["own_card"]["issues"]:
            if issue["level"] in ("warn", "error"):
                out.append({"code": f"a2a_{issue['code']}",
                            "level": issue["level"],
                            "message": issue["message"],
                            "remedy": issue["remedy"]})
        push = a2a["push_ledger"]
        if push.get("error"):
            out.append({"code": "a2a_push_ledger_unreadable",
                        "level": "error",
                        "message": f"push 账本读不出来：{push['error']}",
                        "remedy": f"查 {push['path']} 权限/形状"})
        elif (push.get("bad_rows") or 0) > 0:
            warn("a2a_push_ledger_bad_rows",
                 f"push 账本有 {push['bad_rows']} 行坏账（计数跳过，"
                 "未静默当没发生）",
                 f"看 {push['path']} 坏行处置")
        if a2a["push_hints_enabled"] and push.get("exists") is False:
            warn("a2a_push_hints_no_ledger",
                 "push hints 开但账本不存在（从未收到回调或路径不对），"
                 "互斥提示永不命中",
                 "确认 gateway push 回调真在收，或关 hints")


def _warnings_trigger_sources(triggers: dict, out: list, warn) -> None:
    for row in triggers.get("sources") or []:
        for issue in row["issues"]:
            if issue["level"] in ("warn", "error"):
                out.append({
                    "code": f"trigger_{issue['code']}:{row['name']}",
                    "level": issue["level"],
                    "message": issue["message"],
                    "remedy": issue["remedy"]})
    tledger = triggers.get("ledger") or {}
    if tledger.get("error"):
        out.append({"code": "trigger_ledger_unreadable",
                    "level": "error",
                    "message": "受理账本读不出来："
                               f"{tledger['error']}"
                               "（dispatch 落账会明确失败）",
                    "remedy": f"查 {tledger.get('path')} "
                              "权限/形状，或 "
                              "AGENT_STACK_TRIGGER_LEDGER "
                              "改路径/关闭"})
    elif (tledger.get("bad_rows") or 0) > 0:
        warn("trigger_ledger_bad_rows",
             f"受理账本有 {tledger['bad_rows']} 行坏账"
             "（计数跳过，未静默当没发生）",
             f"看 {tledger.get('path')} 坏行处置")


def _warnings_ledger_error_tail(name: str) -> str:
    if name == "decision":
        return "（pending 计数未知，阻塞面可能漏读）"
    if name == "audit":
        return "（审计历史计数未知）"
    return ("（历史拒绝计数未知，落账会挂 "
            "ledger_error 明说）")


def _endpoint_desc(endpoint: dict | None) -> str:
    if not endpoint or not endpoint.get("set"):
        return "未设置"
    port = endpoint.get("port")
    return (f"{endpoint.get('scheme') or '未知scheme'}://"
            f"{endpoint.get('host_kind') or '未知host'}"
            + (f":{port}" if port else "")
            + f"/{endpoint.get('path_shape') or '未知path'}"
            + ("" if endpoint.get("valid") else "（形状非法）"))


def _credential_desc(credential: dict | None) -> str:
    if not credential:
        return "未知"
    if not credential.get("required"):
        return "免密钥" if credential.get("source") == "keyless" \
            else "未声明凭据"
    state = credential.get("set")
    label = "已设置" if state is True else "缺失" \
        if state is False else "未知"
    return f"{label}（来源 {credential.get('source')}）"


def _dep_otel_desc(d: dict) -> str:
    dists = d.get("distributions") or {}
    parts = []
    for key in ("api", "sdk", "exporter"):
        dist = dists.get(key) or {}
        if dist.get("installed") is True:
            parts.append(f"{key} {dist.get('version') or '未知'}")
        elif dist.get("installed") is False:
            parts.append(f"{key} 未装")
        else:
            parts.append(f"{key} 未知")
    return (f"（{'、'.join(parts)}；状态 "
            f"{d.get('shape_status') or '未知'}"
            "；形状面未 import 不探测，flush 时核）")


def _render_a2a(snap: dict, lines: list[str]) -> None:
    a2a = snap.get("a2a") or {}
    if a2a:
        lines.append("A2A/OAuth:")
        d = a2a["delegates"]
        if d["error"]:
            lines.append(f"  delegates: 配置校验失败（{d['error']}）")
        elif not d["config_exists"]:
            lines.append("  delegates: 未声明")
        else:
            for r in d["delegates"]:
                lines.append(
                    f"  delegate {r['name']}: oauth "
                    f"{'已声明' if r['oauth_declared'] else '未声明'}、"
                    f"凭据 env {'齐' if r['oauth_ready'] else '缺'}"
                    "（只报存在性）")
        card = a2a["own_card"]
        lines.append(
            "  本机 card: " + (
                f"security 声明 {card['security_schemes'] or '无'}、"
                f"oauth {'声明' if card['declares_oauth'] else '未声明'}"
                if card["configured"] and card["valid"]
                else "校验失败" if card["configured"] else "未配置完整"))
        push = a2a["push_ledger"]
        lines.append(
            f"  push 账本: 有效 {push['valid_rows']}、坏行 "
            f"{push['bad_rows']}、终态 {push['final_rows']}、"
            f"task {push['distinct_tasks']}"
            + ("（窗口截断）" if push.get("truncated") else "")
            + f"，hints {'开' if a2a['push_hints_enabled'] else '关'}")


def _render_trigger_row(r: dict) -> str:
    secret = ("未配" if r["secret"] is None else
              "已设置" if r["secret"]["set"] else "缺失")
    line = (f"  {r['name']}: {r['kind']}、签名 "
            f"{r['signature_scheme_label']}、secret {secret}"
            "（只报存在性）、payload "
            f"{r['payload_shape']}")
    if r["slack_events"] is not None:
        line += f"、slack_events {r['slack_events']}"
        if r.get("slack_slash_enabled"):
            line += ("、slack_slash_commands "
                     f"{r['slack_slash_commands']}"
                     "（ephemeral 应答，"
                     "response_url 不回发）")
        else:
            line += "、slack slash 未开启（默认关）"
    if r.get("linear_events") is not None:
        line += f"、linear_events {r['linear_events']}"
        off = [ev for ev in r["linear_default_off_events"]
               if ev in r["linear_events_disabled"]]
        if off:
            line += f"（默认关未开启 {off}）"
    if r.get("github_events") is not None:
        line += f"、github_events {r['github_events']}"
        off = [ev for ev in r["github_default_off_events"]
               if ev in r["github_events_disabled"]]
        if off:
            line += f"（默认关未开启 {off}）"
    return line


def _render_trigger_ledger_line(tledger: dict) -> str:
    if tledger.get("disabled"):
        return ("  受理账本: 已关闭"
                "（AGENT_STACK_TRIGGER_LEDGER=off，"
                "dispatch 结果不落账）")
    if tledger.get("error"):
        return f"  受理账本: 读不出来（{tledger['error']}）"
    if tledger.get("count") is None:
        return ("  受理账本: 计数未知"
                f"（{tledger.get('note') or '路径无从定位'}）")
    by = tledger.get("by_outcome") or {}
    entry = tledger.get("by_entry_outcome") or {}
    entry_n = tledger.get("entry_count") or 0
    return (
        f"  受理账本: 共 {tledger['count']} 行"
        f"（dispatch 受理 {by.get('accepted', 0)}、"
        f"过滤 {by.get('filtered', 0)}、"
        f"拒绝 {by.get('rejected', 0)}"
        + (f"；入口层 {entry_n}：未知源 "
           f"{entry.get('unknown_trigger', 0)}、配置坏 "
           f"{entry.get('config_error', 0)}、challenge "
           f"{entry.get('challenge', 0)}" if entry_n else "")
        + f"）、坏行 {tledger['bad_rows']}"
        + ("（窗口截断）" if tledger.get("truncated")
           else ""))


def _ledger_rotation_desc(rot_cfg: dict) -> str:
    if rot_cfg.get("error"):
        return f"内置轮转配置错误（{rot_cfg['error']}）"
    if rot_cfg.get("enabled"):
        return (f"内置轮转开（≥{rot_cfg.get('max_lines')} 行/"
                f"≥{rot_cfg.get('max_bytes')} 字节归档、保留 "
                f"{rot_cfg.get('keep_segments')} 段）")
    return "内置轮转已关闭（env）"


def _dist_text(counts: dict) -> str:
    shown = "、".join(f"{k} {v}" for k, v in counts.items() if v)
    return shown or "无（窗口内数过为零）"


def _ledger_decision_extra(r: dict) -> str:
    if r["name"] != "decision" \
            or r.get("gate_counts") is None:
        return ""
    gc = r["gate_counts"]
    return (f"、gate {r['gate_count']}（pending "
            f"{gc['pending']}、expired "
            f"{gc['expired']}、resolved "
            f"{gc['resolved']}、cancelled "
            f"{gc['cancelled']}"
            + (f"、unknown {gc['unknown']}"
               if gc.get("unknown") else "")
            + "，全保留段扫描）")


def _ledger_denial_trend_extra(r: dict) -> str:
    if r["name"] != "denial" or not r.get("trend"):
        return ""
    tr_ = r["trend"]
    cats = tr_.get("categories") or {}
    top = max(cats.items(),
              key=lambda kv: kv[1].get("recent") or 0,
              default=(None, {}))
    return (f"；拒绝趋势 {tr_.get('status')}"
            + (f"（激增分类 "
               f"{tr_.get('triggered_categories')}）"
               if tr_.get("triggered") else
               f"（近窗最多 {top[0]} "
               f"{top[1].get('recent')} 次，锚点 "
               f"{tr_.get('anchor_at')}）"
               if top[0] else ""))


def _ledger_arch_desc(rot: dict) -> str:
    if rot.get("archive_count") is None:
        return "归档探测未知"
    return (f"归档 {rot['archive_count']} 个/"
            f"{rot['archive_bytes']} 字节"
            f"（内置段 {rot.get('built_in_archive_count')}、"
            f"手工 {rot.get('manual_archive_count')}）")


def _render_session_items(snap: dict, lines: list[str]) -> None:
    session = snap.get("session_items") or {}
    if session:
        caps = session.get("default_caps") or {}
        cap_desc = (f"默认上限 {caps.get('max_items')} 条/"
                    f"{caps.get('max_bytes')} 字节/"
                    f"{caps.get('max_sessions')} session"
                    "（per-driver opts 可覆盖/关闭）")
        if session.get("path") is None:
            lines.append("session_items 库: 路径无从定位，"
                         f"大小/session 数/条数未知，{cap_desc}")
        elif session.get("error"):
            size = ("未知" if session.get("db_file_bytes") is None
                    else f"{session['db_file_bytes']} 字节")
            lines.append(
                f"session_items 库: 大小 {size}、读不出来"
                f"（{session['error']}），session 数/条数未知，"
                f"{cap_desc}（{session['path']}）")
        elif session.get("exists") is False:
            lines.append(
                "session_items 库: 不存在（从未启用或路径不对），"
                f"大小 0 字节、session 0、条目 0，{cap_desc}"
                f"（{session['path']}）")
        else:
            if session.get("evicted_sessions_total") is None:
                counter_desc = ("累计淘汰/裁剪未知"
                                "（meta 表未迁移或计数形状坏）")
            else:
                counter_desc = (
                    f"累计淘汰 {session['evicted_sessions_total']} "
                    f"session/{session['evicted_items_total']} 条、"
                    f"裁剪 {session['trimmed_items_total']} 条/"
                    f"{session['trimmed_payload_bytes_total']} 字节"
                    + (f"（自 {session['counters_since']} 起算）"
                       if session.get("counters_since") else ""))
            lines.append(
                f"session_items 库: 大小 "
                f"{session['db_file_bytes']} 字节"
                f"（主库 {session['size_bytes']}、WAL "
                f"{session['wal_bytes']}、SHM "
                f"{session['shm_bytes']}）、session "
                f"{session['sessions']}、条目 "
                f"{session['total_items']}、payload "
                f"{session['total_payload_bytes']} 字节、"
                f"单 session 最大 "
                f"{session['max_items_per_session']} 条/"
                f"{session['max_payload_bytes_per_session']} "
                f"字节、坏形状 {session['bad_shape_rows']} 行、"
                f"{counter_desc}、"
                f"journal {session['journal_mode']}、空闲页 "
                f"{session['freelist_bytes']} 字节，{cap_desc}"
                f"（{session['path']}）")


def _render_performance(snap: dict, lines: list[str]) -> None:
    perf = snap.get("performance") or {}
    if perf:
        lines.append(
            f"耗时剖面（单次墙钟，慢面阈值 "
            f"{perf['warn_threshold_ms']:g} ms"
            f"（{perf['threshold_source']}），总计 "
            f"{perf['total_ms']:g} ms、最慢 "
            f"{perf['slowest_face']} {perf['slowest_ms']:g} ms）:")
        for row in perf["faces"]:
            lines.append(
                f"  {row['name']}（{row['label']}）: "
                f"{row['elapsed_ms']:g} ms"
                + ("（慢，超阈值）" if row["slow"] else ""))
        if perf.get("threshold_error"):
            lines.append(f"  阈值配置错误：{perf['threshold_error']}，"
                         "已回默认")


def _render_history_lines(history: dict) -> list[str]:
    lines = []
    if history.get("first"):
        lines.append("历史存档：无上一份，本次存档作基线"
                     + (f"（{history['name']}）"
                        if history.get("name") else ""))
    elif history.get("previous"):
        lines.append(f"历史存档：上一份 {history['previous']}")
    if history.get("archived") and not history.get("first"):
        lines.append(f"历史存档：已存档 {history['name']}"
                     f"（保留 {history['kept']}/{history['keep']} 份"
                     + (f"，轮转删 {len(history['pruned'])} 份"
                        if history.get("pruned") else "") + "）")
    for err in history.get("errors") or []:
        lines.append(f"历史存档错误：{err}")
    return lines


def _render_trend_header(trend: dict) -> str:
    return (f"swarm doctor trend: {trend['included']} 份可用 / "
            f"{trend['archives_total']} 份存档"
            + (f"（跳过 {len(trend['skipped'])} 份坏存档）"
               if trend["skipped"] else "")
            + (f"（更早 {trend['omitted_older']} 份未纳入）"
               if trend["omitted_older"] else ""))


def _render_trend_level_lines(trend: dict) -> list[str]:
    rng = trend["range"]
    lines = [f"  范围 {rng['first']['timestamp']} → "
             f"{rng['latest']['timestamp']}"]
    level = trend["level"]
    counts = level["counts"]
    lines.append(
        f"  level ok×{counts['ok']} warn×{counts['warn']} "
        f"error×{counts['error']}；首 {level['first']} → "
        f"最新 {level['latest']}（{level['direction']}），"
        f"最新连续 {level['latest']} ×"
        f"{level['latest_streak']}")
    for t in level["transitions"]:
        lines.append(
            f"  level 变化 {t['from_level']} → "
            f"{t['to_level']} @ {t['timestamp']}"
            + (f"（中间跳过 {t['skipped_between']} 份坏存档）"
               if t["skipped_between"] else ""))
    return lines


def _render_trend_warnings_lines(trend: dict) -> list[str]:
    warnings = trend["warnings"]
    latest_w = trend["points"][-1]["warnings"]
    lines = [
        f"  warnings 最新 {latest_w['total']} 条"
        f"（warn {latest_w['warn']} / error "
        f"{latest_w['error']}）；持续 "
        f"{', '.join(warnings['persistent_all']) or '无'}；"
        f"最新新增 "
        f"{', '.join(warnings['new_in_latest']) or '无'}；"
        f"已消失 {', '.join(warnings['resolved']) or '无'}"]
    if warnings["codes_omitted"]:
        lines.append(
            f"  warnings code 共 {warnings['codes_total']} 个，"
            f"明细省略 {warnings['codes_omitted']} 个")
    return lines


def _render_trend_slow_lines(trend: dict) -> list[str]:
    slow = [r for r in trend["slow_faces"]["faces"]
            if r["slow_count"]]
    if slow:
        return [
            f"  慢面 {r['label']}（{r['face']}）慢 "
            f"{r['slow_count']}/{r['samples']} 次，中位 "
            f"{r['median_elapsed_ms']} ms，最大 "
            f"{r['max_elapsed_ms']} ms，最新 "
            f"{r['latest_elapsed_ms']} ms"
            + ("（慢）" if r["latest_slow"] else "")
            for r in slow]
    if trend["slow_faces"]["performance_samples"]:
        return ["  慢面 无（纳入样本均未超阈值）"]
    return ["  慢面 未知（样本无 performance 面）"]


def _render_trend_alert_lines(alerts) -> list[str]:
    if not isinstance(alerts, dict):
        return ["  趋势告警 未知（旧形状 trend 无 alerts 面）"]
    if alerts.get("errors"):
        return ["  趋势告警 不可判："
                + "；".join(alerts["errors"])]
    if alerts.get("triggered"):
        return [f"  趋势告警 触发：{reason}"
                for reason in alerts["reasons"]]
    rules = {r["rule"]: r for r in alerts.get("rules", [])}
    worsened = rules.get("consecutive_worsened", {})
    error_rule = rules.get("new_error_code_persistent", {})
    longest_new = max(
        (r["streak"] for r in error_rule.get("codes", [])
         if r["is_new_error"]), default=0)
    return [
        f"  趋势告警 未触发（连续 worsened "
        f"{worsened.get('observed_steps', 0)}/"
        f"{worsened.get('threshold')} 步"
        + ("，升档步跨坏存档断开"
           if worsened.get("broken_by_skipped") else "")
        + f"；新 error code 持续最长 {longest_new}/"
        f"{error_rule.get('threshold')} 份）"]


def _export_number(value):
    if isinstance(value, bool) \
            or not isinstance(value, (int, float)):
        return None
    return value


def _export_csv_cell(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value)
    # 公式注入防护：表格软件会把 =/+/-/@/|/% 或制表/回车
    # 起头的单元格当公式/命令执行，加单引号前缀按文本读。
    if text[:1] in ("\t", "\r") or text.lstrip()[:1] in (
            "=", "+", "-", "@", "|", "%"):
        return "'" + text
    return text
