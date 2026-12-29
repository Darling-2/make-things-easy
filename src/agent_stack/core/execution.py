"""execution —— 执行引擎适配缝（v6.5）。

栈的会话引擎默认是 hermes：`hermes --profile <p> -t <tools> -z <prompt>
[-m <model> --provider <p>] [--resume <id>]`。这一层把"起会话敲哪条命令"
变成**可配置**——`config/runtime.json` 存在且 `engine=="command"` 时，
agents/session.py 改用你给的 argv 模板起会话：任何能"吃一条提示词、吐一份
产物"的 agent CLI（claude -p、opencode、自研 runner…）都能当执行引擎，
栈的其余部分（角色/检查者/供给/账本）零改动。

契约（详见 docs/RUNTIME-ADAPTER.md）：
- 提示词经 `{prompt}` 占位符进 argv（引擎须接受"单参数全文"）；
- rc=0 视为会话成功，stdout 全文视为产物（与 hermes 通路同口径）；
- `{model}` / `{provider}` / `{resume}` 为空时，含占位符的条目自动剔除。

缺省（文件不存在 / `engine=="hermes"` / 配置坏 / 模板坏）**逐字节等价旧
路径**。hermes bin 解析优先级：env `HERMES_BIN` > 配置 `bin` 字段 >
`~/.local/bin/hermes`——env 优先是为了不改变既有部署的任何行为。

跨平台补充（6.55）：任意 CLI agent 未必有 Hermes 的 state.db 会话账本。
配置 `session_id_regex`（正则字符串）后，会话层会在输出里抓取新会话 id，
于是"继续上一段记忆"对 claude/codex/自研 runner 同样成立。抓不到就是
空串——下一轮新开，不伪造续跑。
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

_CACHE: dict | None = None


def _config_path() -> Path:
    """config/runtime.json 的位置（测试可 monkeypatch 本函数）。

    唯一推导在 runtime.paths：手写 parents[3] 不认 AGENT_STACK_ROOT，
    ROOT 指向另一棵树时引擎配置与 config_cli 校验的那份分叉。"""
    from agent_stack.runtime.paths import config_file
    return config_file("runtime.json")


def config(*, reload: bool = False) -> dict:
    """读执行引擎配置（模块级缓存）。缺文件/坏文件 → 出厂 {"engine": "hermes"}。"""
    global _CACHE
    if _CACHE is not None and not reload:
        return _CACHE
    cfg: dict = {"engine": "hermes"}
    try:
        d = json.loads(_config_path().read_text(encoding="utf-8"))
        if isinstance(d, dict):
            cfg.update(d)
    except Exception:  # noqa: swallow（配置缺/坏=退回出厂引擎：起会话是热路径，坏档不能砸会话）
        pass
    _CACHE = cfg
    return cfg


def engine_bin() -> str:
    """hermes 可执行文件路径：env `HERMES_BIN` > 配置 `bin` > 出厂路径。"""
    env = (os.environ.get("HERMES_BIN") or "").strip()
    if env:
        return env
    cfg_bin = str(config().get("bin") or "").strip()
    if cfg_bin:
        return cfg_bin
    # 保留裸 Path.home()：~/.local/bin 是宿主安装位置，隔离家下没有
    # 这份二进制；跟随 AGENT_STACK_HOME 只会指向不存在的路径。
    return str(Path.home() / ".local" / "bin" / "hermes")


_VARS = ("profile", "tools", "prompt", "prompt_file", "model", "provider", "resume")


def custom_argv(*, profile: str, tools: str, prompt: str,
                model: str = "", provider: str = "", resume: str = "",
                ) -> list[str] | None:
    """engine=="command" 时渲染 argv 模板；否则 None（走 hermes 出厂路径）。

    模板条目两种形态：
    - 字符串 `"{model}"`：渲染后若**任一占位符值为空则整条剔除**——所以
      标志与值写成一条（`--model={model}`）；拆成 `["--model", "{model}"]`
      在值为空时会丢值留标志，那是错的。
    - `{"when": "model", "argv": ["--model", "{model}"]}`：when 引用的
      变量**非空才展开**（展开只做占位符替换，不再因空值剔除——守卫已
      表达了意图）。

    返回 None 的三种情况：engine 不是 "command"；`argv_template` 不是
    列表；模板为空列表。调用方 None → 走 hermes。
    """
    cfg = config()
    if str(cfg.get("engine") or "hermes") != "command":
        return None
    tmpl = cfg.get("argv_template")
    if not isinstance(tmpl, list) or not tmpl:
        return None
    return render_template(tmpl, profile=profile, tools=tools,
                           prompt=prompt, model=model,
                           provider=provider, resume=resume)


def render_template(tmpl: list, *, profile: str = "", tools: str = "",
                    prompt: str = "", model: str = "",
                    provider: str = "", resume: str = "") -> list[str]:
    """渲染一份 argv 模板（全局 command 引擎与 per-agent manifest 共用）。

    同一渲染口径只留一份：全局模板与每个 CLI agent 的 manifest 模板
    若各写一份渲染，占位符语义迟早分叉。
    """
    vals = {"profile": profile, "tools": tools, "prompt": prompt,
            "model": model, "provider": provider, "resume": resume,
            "prompt_file": ""}
    # {prompt_file}：长提示词写进内容寻址文件（部分 harness 惯例从文件读，
    # 且 argv 有长度上限）。文件幂等：同内容同名，跨会话可复用；清理归
    # tidy（builder/prompt-files 超过 24h 的回收）。
    if any("{prompt_file}" in str(e) for e in tmpl):
        import hashlib
        from agent_stack.runtime.paths import home as _home
        d = _home() / "builder" / "prompt-files"
        d.mkdir(parents=True, exist_ok=True)
        name = hashlib.sha1(prompt.encode("utf-8")).hexdigest()[:24] + ".txt"
        pf = d / name
        if not pf.exists() or pf.stat().st_size != len(prompt.encode("utf-8")):
            pf.write_text(prompt, encoding="utf-8")
        vals["prompt_file"] = str(pf)

    def _render(s: str) -> tuple[str, bool]:
        ok = True
        out = s
        for k in _VARS:
            token = "{" + k + "}"
            if token in out:
                if not str(vals[k]):
                    ok = False
                out = out.replace(token, str(vals[k]))
        return out, ok

    argv: list[str] = []
    for e in tmpl:
        if isinstance(e, dict):
            sub = e.get("argv")
            if not isinstance(sub, list):
                continue
            when = str(e.get("when") or "")
            if when and not str(vals.get(when) or ""):
                continue
            argv += [_render(str(s))[0] for s in sub]
        elif isinstance(e, str):
            rendered, ok = _render(e)
            if ok:
                argv.append(rendered)
    return argv


def session_id_from_output(out: str, pattern: str = "") -> str:
    """从 CLI agent 的输出里抓取新会话 id（配置 `session_id_regex`）。

    用于没有 Hermes state.db 的执行引擎：有些 CLI 把会话 id 打在 JSON
    输出的 `session_id` 字段里。配了正则就抓一次；没配/正则坏/没抓到时
    返回空串——下一轮按新会话跑，**不伪造续跑**。``pattern`` 非空时
    用调用方给的（per-agent manifest 的正则优先于全局配置）。
    """
    pattern = str(pattern or config().get("session_id_regex") or "").strip()
    if not pattern or not out:
        return ""
    try:
        m = re.search(pattern, str(out), re.S)
    except re.error:  # noqa: swallow（配置里的正则写坏=当没配：会话照常跑完，只是记不到 id）
        return ""
    if not m:
        return ""
    value = m.group(1) if m.groups() else m.group(0)
    return str(value or "").strip()[:200]


def _dig(data, path: str):
    """按点号路径从嵌套 dict 取值；路径为空/中途不是 dict/缺键 → None。"""
    cur = data
    for key in str(path or "").split("."):
        if not key:
            continue
        if not isinstance(cur, dict) or key not in cur:
            return None
        cur = cur[key]
    return cur


def _first_dig(objs: list[dict], path: str):
    """按对象顺序取第一个有效（非 None、非空白串）的点号路径值。

    空串/纯空白视为**未命中**：结果对象里 `providerData.model=""` 这类占位
    不能截断回退，否则前面 assistant 事件里的真实 model/session_id 取不到
    （审查 B2）。
    """
    for obj in objs:
        val = _dig(obj, path)
        if val is None:
            continue
        if isinstance(val, str) and not val.strip():
            continue
        return val
    return None


def _cli_has_text(obj: dict, text_path: str) -> bool:
    val = _dig(obj, text_path)
    return isinstance(val, str) and bool(val.strip())


def _cli_event_ok(obj: dict, event_type_path: str, allowed_events: list) -> bool:
    if not event_type_path or not allowed_events:
        return True
    et = _dig(obj, event_type_path)
    return isinstance(et, str) and et in allowed_events


def _cli_event_types(spec: dict) -> tuple[str, list]:
    event_type_path = str(spec.get("event_type") or "").strip()
    allowed_events = spec.get("event_types")
    if isinstance(allowed_events, str):
        allowed_events = [allowed_events]
    elif isinstance(allowed_events, (list, tuple)):
        allowed_events = [str(x) for x in allowed_events if str(x).strip()]
    else:
        allowed_events = []
    return event_type_path, allowed_events


def _cli_pick_candidate(raw: str, text_path: str, event_type_path: str,
                        allowed_events: list) -> tuple:
    """从 JSON/数组/JSONL 混合输出里挑正文候选与元数据回退列表。"""
    obj = None
    data = None
    candidates: list[dict] = []
    try:
        obj = json.loads(raw)
    except Exception:  # noqa: swallow（不是纯 JSON：按行回退找信封）
        obj = None
    if isinstance(obj, dict):
        data = obj
        candidates.append(obj)
    elif isinstance(obj, list):
        # 数组：优先取最后一个带非空正文的对象（result 通常在末尾）。
        dicts = [x for x in obj if isinstance(x, dict)]
        candidates.extend(reversed(dicts))
        for cand in candidates:
            if _cli_event_ok(cand, event_type_path, allowed_events) \
                    and _cli_has_text(cand, text_path):
                data = cand
                break
    else:
        for line in reversed(raw.splitlines()):
            line = line.strip()
            if not (line.startswith("{") and line.endswith("}")):
                continue
            try:
                cand = json.loads(line)
            except Exception:  # noqa: swallow（这一行不是 JSON，看上一行）
                continue
            if not isinstance(cand, dict):
                continue
            candidates.append(cand)
            # 只认非空正文，且（声明了事件类型过滤时）只认目标事件类型：
            # copilot 的 assistant.reasoning 也有 data.content——空串会挡住
            # 正文，非空时又会把思考文本当正文，二者都要排除。
            if data is None and _cli_event_ok(
                    cand, event_type_path, allowed_events) \
                    and _cli_has_text(cand, text_path):
                data = cand
    return obj, data, candidates


def _cli_model_meta(meta_objs: list, spec: dict) -> str | None:
    name_path = str(spec.get("model_name") or "")
    name = _first_dig(meta_objs, name_path) if name_path else None
    prov_path = str(spec.get("model_provider") or "")
    prov = _first_dig(meta_objs, prov_path) if prov_path else None
    if isinstance(name, str) and name.strip():
        name = name.strip()
        prov = prov.strip() if isinstance(prov, str) else ""
        return f"{prov}/{name}" if prov else name
    return None


def _cli_extract_meta(meta_objs: list, spec: dict) -> dict:
    meta: dict = {}
    sid_path = str(spec.get("session_id") or "")
    sid = _first_dig(meta_objs, sid_path) if sid_path else None
    if isinstance(sid, str) and sid.strip():
        meta["session_id"] = sid.strip()[:200]
    for key in ("input_tokens", "output_tokens"):
        path = str(spec.get(key) or "")
        if not path:
            continue
        val = _first_dig(meta_objs, path)
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            continue
        meta[key] = max(0, int(val))
    model = _cli_model_meta(meta_objs, spec)
    if model is not None:
        meta["model"] = model
    return meta


def unwrap_cli_output(out: str, spec) -> tuple[str, dict]:
    """CLI agent 把结果包在 JSON 信封里时，按 manifest 的 `json_output` 拆包。

    `spec` 是字段路径表（点号分隔）：
      {"text": "output", "session_id": "sessionId",
       "input_tokens": "usage.inputTokens", "output_tokens": "usage.outputTokens",
       "model_name": "model.modelId", "model_provider": "model.providerId"}

    事件流还可以加 `event_type`（事件类型字段路径，如 "type"）与
    `event_types`（允许的事件类型列表，如 ["assistant.message"]）：只有类型
    命中的对象才作为正文候选——copilot 的 assistant.reasoning 事件也有
    data.content（非空时是思考文本），不筛类型会把思考当正文。

    支持三种真实 CLI 输出形状（正文取**最后一个**含 text 路径的对象，
    且后发现的候选优先）：
      · 单个 JSON 对象（如 mcode / doubao）；
      · JSON 数组（如 codebuddy `-p --output-format json`，result 在数组末尾）；
      · JSONL 事件流（如 copilot `--output-format json`，正文在
        最后一个 assistant.message 事件）；
    以及前后混有 stderr 日志行的输出（如 doubao 的 `[cli-chat] ...`）——
    混日志拆包只认**单行** JSON 对象/事件；多行 pretty-print 信封不重组、
    原样透传（不吞正文，审查 B1 已知边界）。
    正文/metadata 可以来自不同对象（copilot 的 sessionId 在 result 行、
    正文在 assistant.message 行），所以元数据先在正文对象找，找不到再按
    其余对象倒序回退；仍取不到就留空，不猜。

    输出不是带 text 字段的 JSON 对象、或 text 为空时**不吞输出**：原样
    返回 `out`、meta 为空。返回 `(text, meta)`，meta 只含实际取到的键
    （session_id / input_tokens / output_tokens / model）。
    """
    if not isinstance(spec, dict) or not spec or not out:
        return out, {}
    text_path = str(spec.get("text") or "").strip()
    if not text_path:
        return out, {}
    event_type_path, allowed_events = _cli_event_types(spec)
    raw = str(out).strip()
    obj, data, candidates = _cli_pick_candidate(
        raw, text_path, event_type_path, allowed_events)
    if data is None:
        return out, {}
    if isinstance(obj, dict) and not _cli_event_ok(
            data, event_type_path, allowed_events):
        return out, {}
    # 元数据回退列表：正文对象优先，其余候选按发现顺序（数组/JSONL 倒序）。
    meta_objs = [data] + [x for x in candidates if x is not data]
    text = _dig(data, text_path)
    if not isinstance(text, str) or not text.strip():
        return out, {}
    return text, _cli_extract_meta(meta_objs, spec)
