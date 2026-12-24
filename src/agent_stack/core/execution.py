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
