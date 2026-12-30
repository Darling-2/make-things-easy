"""角色会话、探索报告/角色 JSON、实现会话与产物收集、实现沙箱命令构造（自 scripts/life.py 拆出）。"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, date
from pathlib import Path

from agent_stack.apps.life_runtime import host as _H


def _profile_dir(profile: str) -> Path | None:
    """hermes profile 目录（真实可写点），建不出来返回 None。

    为什么要单独可写：沙箱对 `~/.hermes` 用 overlay——写入进临时层，
    进程退出即消失。这对配置是好事（会话改不了真实配置），对**会话库**
    却是灾难：state.db 里的历史和 `--resume` 每轮都丢，"会话记忆"只剩下
    提示词里的一句话。实测：同一角色每次都在新会话里重新 prime，慢且贵。
    只把 profiles/<name> 这一个子目录真实可写，其余 `~/.hermes` 仍然
    overlay——配置依旧改不动，其它 profile 由 `_session_hide` 遮掉。

    建不出来就返回 None：宁可丢会话记忆，也不让一次 mkdir 失败拖垮整轮。
    """
    if not profile:
        return None
    p = _H().HERMES / "profiles" / profile
    try:
        p.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    return p


def _session_hide(profile: str) -> tuple[Path, ...]:
    """显式挂载树内要遮掉的：仓库密钥分区 + 其它 hermes profile。

    最小可见下没点名的宿主路径不存在，但仓库与 `~/.hermes` 是显式
    overlay 进来的，树内的密钥分区和**别的角色的会话库**会跟着进来
    ——盲审审计若能读实现者 profile 的 state.db，attempts 遮得再严
    也白搭。hide 在树内把它们换成空 tmpfs / /dev/null。
    """
    hide = list(_H().SANDBOX.secret_partition_paths(_H().STACK))
    try:
        hide += [p for p in (_H().HERMES / "profiles").iterdir()
                 if p.name != profile]
    except OSError:  # noqa: swallow（profiles 还不存在就没有别的会话库可遮）
        pass
    return tuple(hide)


def _provider_env() -> dict[str, str]:
    """模型出口密钥（hermes_env 口径）：沙箱 env 显式声明清单。

    沙箱 argv 带 --clearenv，只带安全白名单 + 这里声明的出口密钥；
    宿主 env 其它密钥不进会话。拿不到返回空——会话靠 profile
    配置或显式降级，不回退全量 os.environ。
    """
    try:
        return {str(k): str(v)
                for k, v in (_H().LLM.providers.hermes_env() or {}).items()}
    except Exception:  # noqa: swallow（拿不到出口密钥就空声明，不全量继承）
        return {}


def _session_profile(role: str) -> str:
    return "worker" if role == "audit" else str(_H().cfg().get("implementer_profile") or "life")


def _session_read_only(role: str) -> tuple[Path, ...]:
    # 角色要读的宿主路径显式点名只读挂入，不再靠全盘只读顺带可见：
    # 探索者读归档与 needs-human，提案者读 attempts 历史；盲审审计
    # 恰恰相反，attempts 不挂载（沙箱里不存在，见 ROLE_SESSIONS）。
    _role_read = {"explore": (_H().LIFE / "archive", _H().NEEDS_HUMAN),
                  "propose": (_H().ATTEMPTS,)}.get(role, ())
    return tuple(p for p in _role_read if p.exists())


def _prepare_session_target(writable, spec):
    """可写目录：显式参数优先，否则用角色默认；先建目录供 bwrap bind。

    建不出来（权限/路径问题）时降级为不挂可写目录，而不是让整个会话失败。
    """
    target = writable if writable is not None else spec.get("writable")
    if target is not None:
        try:
            target = Path(target)
            target.mkdir(parents=True, exist_ok=True)
        except OSError:
            target = None
    return target


def _prepare_session_workdir(workdir):
    """cwd 一律是仓库根；建不出来时退到 life 目录。"""
    wd = workdir or _H().STACK
    try:
        wd.mkdir(parents=True, exist_ok=True)
    except OSError:
        wd = _H().LIFE
    return wd


def _build_session_argv(prompt: str, profile: str, toolsets: str,
                        model: str) -> list[str]:
    """拼 hermes 启动参数；工具集只有一份来源（capabilities）。"""
    hermes = str(_H().HOME / ".local" / "bin" / "hermes")
    inner = [hermes, "--profile", profile]
    if toolsets:
        inner += ["-t", toolsets]
    inner += ["-z", prompt]
    if model:
        inner += ["-m", model]
    return inner


def _wait_session_result(argv, wd, profile: str, timeout: float,
                         t_start: float):
    """等会话结束；启动/等待异常返回 (错误文本, -1)，超时原样带出原因。"""
    try:
        rc, out = _H().LIVE.wait_session(
            argv, _H().STACK, env={**os.environ, "AGENT_STACK_DEPTH": "1",
                              "AGENT_STACK_SELF": "life"},
            profile=profile, since=t_start, session_cwd=str(wd),
            operator_timeout=float(timeout or 0))
    except Exception as exc:  # noqa: BLE001
        return f"{type(exc).__name__}: {exc}", -1
    if rc == 124 and out:
        # 走到这里只有两种：会话账本判定为 orphaned（没有合法持有者），
        # 或者运维显式设了上限。原因由 liveness 写在 out 里，原样带出去。
        return out, rc
    return (out or "").strip(), rc


def agent_session(prompt: str, *, role: str, model: str = "",
                  writable: Path | None = None,
                  hide: tuple[Path, ...] = (), timeout: float = 0,
                  workdir: Path | None = None) -> tuple[str, int]:
    """起一个**带工具**的会话，返回 (输出, rc)。rc<0 表示没跑起来。

    沙箱和实现者那条一样（默认拒绝最小可见 + 显式 overlay，见
    `sandbox.wrap_overlay_session`），差别只在多挂一个可写目录、
    以及遮掉不该看的路径（attempts、密钥分区、其它 profile）。

    `timeout` **不是存活判据**，只是显式运维上限（默认 0 = 不设）。
    正常结束 / 卡死由 `liveness.wait_session` 读会话账本判定。

    停止中一个进程都不起。**通路层 `liveness.wait_session` 也会查同一面旗**，
    这里拦的是更早的一步：不建可写目录（角色默认那个也要建）、不拼几百字节的
    提示词、不进 bwrap 参数拼装。模型租约不在这一层占，由调用方与
    Quad 执行壳各自管。
    rc 用 `runtime/shutdown.STOPPED_RC`，`rc<0 = 没跑起来` 的既有语义正好接得住。
    """
    if _H().SHUTDOWN.requested():
        return (f"停止中：不起 {role} 会话（{_H().SHUTDOWN.reason()}）",
                _H().SHUTDOWN.STOPPED_RC)
    spec = _H().ROLE_SESSIONS.get(role) or {}
    # **工具集只有一份来源**：所有角色同一套完整工具（见 capabilities）。
    # 角色表里不再有 "toolsets"，想临时调就走 AGENT_STACK_TOOLSETS。
    toolsets = _H().CAP.role_toolsets(role)
    hide = tuple(hide or spec.get("hide") or ())
    # 可写目录：调用方显式给优先，否则用角色默认（propose/audit/explore）。
    # 目录先建出来：bwrap 的 `--bind` 要求目标存在，不存在会直接失败。
    target = _prepare_session_target(writable, spec)

    # **盲审不能和实现者共用一个 profile。**
    # 实现者用 `life` profile，`state.db` 里存着完整执行会话；审计带工具后
    # 如果也绑 `profiles/life`，它可以直接读那个库，`attempts/` 不挂载
    # 就白遮了（其它 profile 另由 _session_hide 在树内遮掉）。
    # 审计改用 worker profile（任务线执行者用的那个），它看不到
    # life 实现者的历史；每条审计都是 `-z` 新会话，也不续审计自己的历史。
    profile = _H()._session_profile(role)
    inner = _build_session_argv(prompt, profile, toolsets, model)

    # **cwd 一律是仓库根**，不是可写目录。
    #
    # 实测 2026-11-02 15:28：探索者第一版报告开头写「`ls scripts/` 报 No such
    # file，`tests/` 也不存在，`flow-check.py` 在全盘找不到」——它说的是真话，
    # 因为 cwd 被设成了 `~/life/notes`。仓库是显式 overlay 挂着的，绝对路径能读，
    # 但相对路径全废。**给了工具却给错工作目录，等于工具没用。**
    # 可写目录靠 `--bind` 单独挂，不靠 cwd。
    wd = _prepare_session_workdir(workdir)

    writable_paths = tuple(
        p for p in (_H()._profile_dir(profile), target) if p is not None)
    read_only = _H()._session_read_only(role)
    argv, note = _H().SANDBOX.wrap_overlay_session(
        inner, wd=wd,
        overlay_paths=(_H().HERMES, _H().STACK),
        read_only_paths=read_only,
        writable_paths=writable_paths,
        hide_paths=(*hide, *_H()._session_hide(profile)),
        env=_H()._provider_env(),
        enabled=bool(_H().cfg().get("sandbox", True)),
        # pydeps 按角色隔离（life-explore/propose/audit 互不可见），
        # 旧共享 ~/life/pydeps 不再挂入——跨会话投毒面关闭。
        pydeps=True, pydeps_key=f"life-{role}",
        label=f"life-{role}")
    if "降级" in note or "未隔离" in note:
        print(f"            ! {role} 会话沙箱{note}")
    t_start = time.time()
    return _wait_session_result(argv, wd, profile, timeout, t_start)


def explore_report(aid: str = "") -> str:
    """**探索者也能写报告**——用户 2026-11-02 举的例子。

    为什么要在"没事可做"的时候写：空转是纯浪费。而探索者手里有 115 条候选、
    一份代码体检结果、一份失败历史——这些信息现在只用来排序，用完就丢。
    让它带着工具把"我看了什么、为什么这些都不能做、下一步该动哪块"写成
    一份人可读的报告，比睡 30 分钟有价值。

    边界：只写 `~/life/notes/`，不动仓库（最小可见 + 仓库 overlay）。
    频率由 `explore_note_hours` 控制（默认 6 小时一次），否则每个空转轮次
    都会写一份，把额度烧在"总结自己没事做"上。
    """
    h = float(_H().cfg().get("explore_note_hours", 6) or 0)
    if h <= 0:
        return ""
    try:
        _H().EXPLORE_NOTES.mkdir(parents=True, exist_ok=True)
        newest = max((p.stat().st_mtime for p in _H().EXPLORE_NOTES.glob("explore-*.md")),
                     default=0.0)
    except OSError:
        return ""
    if newest and (time.time() - newest) < h * 3600:
        return ""

    out_path = _H().EXPLORE_NOTES / f"explore-{time.strftime('%Y%m%d-%H%M')}.md"
    prompt = f"""你现在没有可执行的任务（候选都在冷却里）。用这轮时间做一次**探索**，
并把结论写成一份报告。

要求：
1. 用 terminal / file 工具**真的去看**：`ls scripts/ tests/`、
   读 `~/life/archive/` 最近几天的记录、看 `~/life/needs-human.jsonl`、
   跑 `python3 scripts/flow-check.py --n 5 --quiet` 之类的只读命令。
2. 把结论写到 `{out_path}`（这个目录**可写**；仓库只读，写不进去也别试）。
3. 报告写四段：**看到什么**（带具体文件名/数字）、**哪里在漏**、
   **下一步该动哪一块**、**什么不该动**（附理由）。
   **每条结论后面带证据**：`文件:行号` 或一条命令的输出摘录；
   区分「已证实 / 推测 / 未验证」，查不到就写查不到，不要编。
4. 报告里不要有客套话，不要复述我这段话。写给人看，一页以内。

只写这一个文件，不要改仓库里的任何东西。做完用一句话说明报告在哪。"""
    out, rc = _H().agent_session(prompt, role="explore", writable=_H().EXPLORE_NOTES)
    if rc != 0 or not out_path.exists():
        print(f"            ! 探索报告没写出来（rc={rc}）")
        return ""
    print(f"            + 探索报告：{out_path.name}（{out_path.stat().st_size} 字节）")
    return out_path.name


def role_json(role: str, prompt: str, *, model: str = "",
              timeout: float = 0) -> dict:
    """带工具地要一个 JSON。拿不到就返回 `{}`，由调用方退回单次调用。

    为什么返回空 dict 而不是抛异常：这条路上"有工具"是**加分项**，不是必需。
    模型不支持工具、会话被判 orphaned、输出里没 JSON——都该安静地退回老路，
    而不是让整轮失败。

    `timeout` 只是显式运维上限，默认 0；会话是否还活着由 liveness 判定，
    不再用"这个角色给 300 秒"这种秒表。
    """
    out, rc = _H().agent_session(prompt, role=role, model=model,
                            timeout=float(timeout or 0))
    if rc != 0 or not out.strip():
        return {}
    d = _H().extract_json(out)
    return d if isinstance(d, dict) else {}


def _salvage_cap() -> int:
    """零产物抢救几次——跟着面板 `pipeline.max_rework` 走，但硬顶 2 次。

    任务线的返工可以放很宽（波内是若干小任务）；这里是 life 自己的改造路径，
    一次会话就是几十分钟加一串模型调用，同一个 attempt 里连试 7 次不叫"更努力"，
    叫把整条链路堵死。所以取 `max_rework - 1` 与 2 的较小值：
    「不限量」给 2 次，「安静」给 1 次，预设真的会改变这里的行为。
    """
    try:
        from agent_stack import limits as _L
        return max(0, min(2, int(_L.overlay_pipeline().get("max_rework") or 2) - 1))
    except Exception:  # noqa: BLE001  # noqa: swallow（max_rework面板读不到退回1次返工，预设语义不被放大）
        return 1


def _run_impl_session(profile: str, prompt: str, model: str,
                      attempt_dir: Path, c: dict) -> tuple[int, str]:
    """沙箱里跑一次实现会话，等它**真的结束**。

    `implement_timeout` 不在这里当杀手：它是给选模型用的"这一轮大概做
    多久"的预算（单次调用不能吃掉预算的 5%）。会话是否还活着由
    `liveness` 读 state.db 判定；需要强制上限时显式配
    `implement_operator_timeout`（默认 0 = 不设）。
    """
    cmd = _H().sandboxed_cmd(profile, prompt, model, attempt_dir)
    t0 = time.time()
    return _H().LIVE.wait_session(
        cmd, _H().STACK,
        env={**os.environ, "AGENT_STACK_DEPTH": "1",
             "AGENT_STACK_SELF": "life"},
        profile=profile, since=t0,
        session_cwd=str(attempt_dir / "artifact"),
        operator_timeout=float(c.get("implement_operator_timeout", 0) or 0),
        log_fn=print)


def _note_impl_artifacts(text: str, rc: int, attempt_dir: Path) -> str:
    """被判定 orphaned / 显式上限结束时，写清产物到了哪一步。

    零产物 = 空转或题目太大；有产物 = 卡在验证那一步。只写"超时"三个字，
    两种情况看起来一模一样，处置却完全不同。
    """
    if rc != 124:
        return text
    art = attempt_dir / "artifact"
    made = sorted(p.name for p in art.rglob("*")
                  if p.is_file()) if art.exists() else []
    return f"{text}｜结束时" + (f"产物：{made[:5]}" if made else "零产物")


def _run_impl_annotated(profile: str, prompt: str, model: str,
                        attempt_dir: Path, c: dict) -> tuple[int, str]:
    """跑一次实现会话并附上结束时产物注记；异常转成 rc=1 的文本结果。"""
    try:
        rc, out = _H()._run_impl_session(profile, prompt, model, attempt_dir, c)
    except Exception as exc:  # noqa: BLE001
        return 1, f"{type(exc).__name__}: {exc}"
    return rc, _H()._note_impl_artifacts(out, rc, attempt_dir)


def _impl_retry_after_apt(c: dict, attempt_dir: Path, sandbox: Path,
                          prompt: str, model: str, rc: int,
                          out: str) -> tuple[int, str]:
    """它申请了系统包？装好再给它一次机会。

    只在**真的装上了**才重试：包名被 denylist 拒了、或者本来就装过，
    重试一次只是白烧 6-30 分钟。
    """
    if not (rc != 0 or not sandbox.exists() or not any(sandbox.rglob("*"))):
        return rc, out
    req = _H().read_apt_request(attempt_dir)
    if not req:
        return rc, out
    print(f"            · 实现者申请系统包：{req}（沙箱里装不了，外层代劳）")
    done = _H().apt_install(req)
    if not done:
        return rc, out
    print(f"            ↻ 已装 {len(done)} 个，再给它一次机会（同一模型）")
    return _H()._run_impl_annotated(c["implementer_profile"], prompt, model,
                               attempt_dir, c)


def _impl_retry_on_model_fail(c: dict, attempt_dir: Path, prompt: str,
                              model: str, rc: int, out: str
                              ) -> tuple[str, int, str]:
    """模型侧失败 → 换一个模型重试一次。免费额度本来就会抖。"""
    if rc == 0 or not any(k.lower() in out.lower()
                          for k in _H()._IMPL_MODEL_FAIL_MARKS):
        return model, rc, out
    _H().release_model("life")
    # **重试也要带预算**。这里原来漏了 budget_s，于是"换一个模型重试"
    # 会退回不判延迟的选法——正好在最需要快模型的时刻把约束丢掉。
    alt = _H().alloc_model("code", "life", budget_s=float(c["implement_timeout"]))
    if not alt or alt == model:
        return model, rc, out
    print(f"            ! {model} 失败，换 {alt} 重试")
    rc, out = _H()._run_impl_annotated(c["implementer_profile"], prompt, alt,
                                  attempt_dir, c)
    return alt, rc, out


def _impl_retry_context_fallback(c: dict, attempt_dir: Path, prompt: str,
                                 model: str, rc: int, out: str
                                 ) -> tuple[int, str]:
    """降级：专用 profile 的上下文预算比主 profile 小，稍长的指令会被判
    "conversation too large" 而秒退（实测 rc=2，10 秒内失败）。
    与其卡在这里，不如退回主 profile 再试一次——身份标识靠环境变量保留。
    """
    if rc == 0 or not ("grown too large" in out
                       or "too large to send" in out):
        return rc, out
    fallback = "default"
    if c["implementer_profile"] == fallback:
        return rc, out
    print(f"            ! profile={c['implementer_profile']} 上下文不足，回退到 {fallback} 重试")
    return _H()._run_impl_annotated(fallback, prompt, model, attempt_dir, c)


def _impl_salvage_prompt(prompt: str, rc: int) -> str:
    """零产物抢救时追加的缩题指令。"""
    return (prompt +
            "\n\n## 上一轮的结果：一个文件都没写出来\n"
            "上一轮 rc=" + str(rc) + " 且**零产物**。这几乎不是因为做不到，"
            "而是把题目理解成了「先把整个仓库读明白再动手」——"
            "探索吃光了预算，交付没开始。\n"
            "这一轮请倒过来做：\n"
            "1. 先按对照表写**第一个**文件的最小可用版本（几十行也算交付，"
            "能跑就行，别追求完整）\n"
            "2. 写完立刻自测，把命令与完整输出写进 selftest.txt\n"
            "3. 有余力再补其余文件；没有余力就停在这里，"
            "并在最后一行写清剩下该做什么、为什么没做\n")


def _impl_retry_salvage(c: dict, attempt_dir: Path, sandbox: Path,
                        prompt: str, model: str, rc: int, out: str
                        ) -> tuple[int, str, int]:
    """零产物抢救：把题**缩小**再试，而不是拿同一份指令再跑一遍。

    这条链路最常见的死法是 rc=0 + 零产物：审计被跳过、记一次 error、
    连续三振、冷却 900 秒，然后**下一轮用完全相同的提示词再来一次**——
    于是同样的三振每周重演。空转的真实原因通常是题目太大：一个会话要在
    只读沙箱里先把仓库读明白再动手，预算全花在探索上，一个字没写就到期。
    所以第二次必须换要求：先交最小的那一件，剩下的说明清楚。
    有产物之后再走原有的归位/收产物逻辑，一行都不动。
    """
    def _empty() -> bool:
        return not any(p.is_file() for p in sandbox.rglob("*"))

    salvage = 0
    while _empty() and salvage < _H()._salvage_cap():
        salvage += 1
        print(f"            ↻ 零产物，第 {salvage} 次抢救：缩题后重跑"
              f"（rc={rc}，上一轮最后 200 字：{(out or '').strip()[-200:]}）")
        prompt = _H()._impl_salvage_prompt(prompt, rc)
        rc, out = _H()._run_impl_annotated(c["implementer_profile"], prompt,
                                      model, attempt_dir, c)
    return rc, out, salvage


def _relocate_impl_targets(proposal: dict, sandbox: Path,
                           attempt_dir: Path) -> None:
    """模型经常把 `docs/HEALTH.md` 写成 `HEALTH.md`（丢了目录），
    或者反过来多套一层。按 basename 兜底找一次，归位到声明的路径，
    否则审计会按声明路径找不到文件，直接判 reject。
    """
    for t in proposal.get("targets") or []:
        name = (t.get("artifact") or "").strip()
        if not name:
            continue
        want = sandbox / name
        if want.exists():
            continue
        base = Path(name).name
        # 先在本目录搜，再往上一层（attempt 目录）搜。
        # 后者是给"cwd 和提示词不一致"那类事故兜底的：文件建在了
        # `<attempt>/tests/x.py`，而这里期待 `<attempt>/artifact/tests/x.py`。
        _cands = list(sandbox.rglob(base))
        if not any(c.is_file() for c in _cands):
            _cands = [c for c in attempt_dir.rglob(base)
                      if "artifact" not in c.parts]
        for cand in _cands:
            if cand.is_file() and cand != want:
                try:
                    want.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(cand), str(want))
                except Exception:  # noqa: BLE001  # noqa: swallow（候选产物搬不回原位就算了，break 之后仍按当前路径继续用）
                    pass
                break


def _is_scratch_artifact(p: Path) -> bool:
    """沙箱里的缓存/字节码草稿，不算产物。"""
    return "__pycache__" in p.parts or p.suffix in (".pyc", ".pyo")


def _collect_impl_artifacts(proposal: dict, sandbox: Path) -> list[str]:
    """**只收"声明过的产物"，不把沙箱目录里的一切都算产物。**

    实测 2026-11-02 05:01：实现者为了跑通测试，把 `build-model-catalog.py`
    复制进了工作目录（连字符文件名必须按路径加载，这是对的），还留下一个
    `build-model-catalog.cpython-314.pyc`。而这里原来把目录里**所有**文件
    都当产物，日志就成了：
        产物=['build-model-catalog.cpython-314.pyc', 'build-model-catalog.py',
              'test-gen-kind_of.py']
    真正做出来的那个文件和两个草稿混在一起，读日志的人分不出哪个是成果。

    对照表已经把"该产出什么"说清楚了（`最终落盘 X → 你在当前目录创建 Y`），
    照着收就够；其余是它自己的草稿，不该参与落地判定，也不该出现在报告里。
    """
    _want = set()
    for _t in proposal.get("targets") or []:
        for _k in ("artifact", "dest"):
            _v = str(_t.get(_k) or "").strip()
            if _v:
                _want.add(Path(_v).name)
    _all = [p for p in sandbox.rglob("*")
            if p.is_file() and not _H()._is_scratch_artifact(p)]
    if _want:
        _picked = [p for p in _all if p.name in _want]
        _left = sorted(p.name for p in _all if p.name not in _want)
        if _left:
            print(f"            （另有 {len(_left)} 个非声明文件，是草稿，不计入产物："
                  f"{_left[:3]}）")
    else:
        _picked = _all
    return sorted(p.name for p in _picked)


def implement(proposal: dict, aid: str) -> dict:
    c = _H().cfg()
    sandbox = _H().ATTEMPTS / aid / "artifact"
    sandbox.mkdir(parents=True, exist_ok=True)
    (_H().ATTEMPTS / aid).mkdir(parents=True, exist_ok=True)
    _H().write_json(_H().ATTEMPTS / aid / "proposal.json", proposal)

    prompt = _H().implement_prompt(proposal, aid)

    # 挑模型：把**这一轮的时间预算**一起传下去。
    #
    # 原来这里按"用户忙不忙"决定让不让出链头（background/agent）。那个思路
    # 在 policy 接管后是多余的：用户真在用的时候整轮已经 defer 了
    # （`defer_when_user_busy`），而额度/冷却/`free_only` 由 policy 自己管。
    # 现在真正要传的是预算——多回合任务的单次延迟会乘上回合数，
    # 不传预算就必然挑到"单次 47 秒、20 回合撑爆 900 秒"的模型。
    model = _H().alloc_model("code", "life", budget_s=float(c["implement_timeout"]))
    if model:
        print(f"            model={model}")

    attempt_dir = _H().ATTEMPTS / aid
    rc, out = _H()._run_impl_annotated(c["implementer_profile"], prompt, model,
                                  attempt_dir, c)
    rc, out = _H()._impl_retry_after_apt(c, attempt_dir, sandbox, prompt, model,
                                    rc, out)
    model, rc, out = _H()._impl_retry_on_model_fail(c, attempt_dir, prompt, model,
                                               rc, out)
    rc, out = _H()._impl_retry_context_fallback(c, attempt_dir, prompt, model,
                                           rc, out)
    rc, out, salvage = _H()._impl_retry_salvage(c, attempt_dir, sandbox, prompt,
                                           model, rc, out)

    _H()._relocate_impl_targets(proposal, sandbox, attempt_dir)
    files = _H()._collect_impl_artifacts(proposal, sandbox)
    selftest = attempt_dir / "selftest.txt"
    # 实现者的完整输出必须落盘：失败时只有 rc 码根本查不出原因
    try:
        (attempt_dir / "impl_output.txt").write_text(
            f"rc={rc}\nmodel={model}\n\n{out}", encoding="utf-8")
        (attempt_dir / "model.txt").write_text(model or "", encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        # 不静默：这份输出是"失败时唯一能查出原因的东西"，写不下必须让人知道，
        # 否则下一轮只剩一个 rc，跟以前一样查不动。
        print(f"! 实现输出落盘失败（{aid}）：{type(exc).__name__}: {exc}",
              file=sys.stderr, flush=True)
    _H().release_model("life")
    return {
        "rc": rc,
        "output": out[-2000:],
        "files": files,
        "salvage": salvage,
        "has_selftest": selftest.exists() and selftest.stat().st_size > 0,
    }


def sandboxed_cmd(profile: str, prompt: str, model: str, workdir: Path) -> list[str]:
    """把实现者关进文件系统沙箱。

    为什么必须做：原来只是"在 prompt 里要求不要改目录外文件"——那限制的是
    agent 应该怎么操作，不是它**能够**操作什么。它有 terminal 工具，
    技术上可以改 config.yaml、删 state、改 systemd 单元。

    方案：bubblewrap 默认拒绝最小可见 + overlay（`wrap_overlay_session`）。
      tmpfs 根 + 系统必需 + 工具链闭包
                               没点名的宿主路径不存在（~/.ssh、其它项目）
      --overlay-src X --tmp-overlay X
                               ~/.hermes 和仓库"看起来可写"，但写入进临时层，
                               进程退出即消失——真实文件一个字节都不会变；
                               树内密钥分区与其它 profile 被遮掉
      --bind <attempt> <attempt>  只有这次尝试的目录（与 profile 会话库、
                               pydeps）是真的可写

    没装 bwrap / 沙箱被关 / overlay 不受支持时明确降级（日志警告 +
    obslog 事件），绝不静默回退全盘只读。
    """
    hermes = str(_H().HOME / ".local" / "bin" / "hermes")
    inner = [hermes, "--profile", profile]
    # 工具集只有一个来源（与 propose/audit/explore 相同）。`implement_toolsets`
    # 保留为**显式覆盖**：某些 auto:* 辅助模型窗口装不下全量提示时，运维可以
    # 临时收窄；不写就跟随注册表，不再默认把实现者锁在 3 个 toolset 上。
    ts = (_H().cfg().get("implement_toolsets") or "").strip()
    if not ts:
        ts = _H().CAP.role_toolsets("implement")
    if ts:
        inner += ["-t", ts]
    inner += ["-z", prompt]
    if model:
        inner += ["-m", model]

    # **pip 的可写点**走 wrap_overlay_session 的隔离 pydeps（用户
    # 2026-11-02 追问"为什么 pip 还没有权限"——原来这条路径另写一份
    # bwrap 参数、漏了 pydeps）。按 workdir 派生：attempt 在
    # topics/<name> 下时与该 topic 的 verify/Quad 会话共用同一隔离
    # 目录，其它 topic 互不可见；旧共享 ~/life/pydeps 不再挂入。
    writable_paths = tuple(
        p for p in (_H()._profile_dir(profile), workdir)
        if p is not None)
    # **cwd 必须是 `artifact/`，不是 attempt 目录。**提示词里写的是
    # "当前工作目录：<attempt>/artifact"，而这里原来 `--chdir` 到
    # attempt 目录——实测 2026-11-02 05:51 实现者按提示词建了
    # `tests/test-gen-gc.py`，实际落到 `<attempt>/tests/`，收集产物
    # 只看 `<attempt>/artifact/`，于是"活干完了被判没产出"。
    # 说法和实际必须一致，否则模型再听话也没用。
    cmd, note = _H().SANDBOX.wrap_overlay_session(
        inner, wd=workdir / "artifact",
        overlay_paths=(_H().HERMES, _H().STACK),
        writable_paths=writable_paths,
        hide_paths=_H()._session_hide(profile),
        env=_H()._provider_env(),
        enabled=bool(_H().cfg().get("sandbox", True)),
        pydeps=True,
        label="life-implementer")
    if "降级" in note or "未隔离" in note:
        print(f"            ! 实现者沙箱{note}（安装 bubblewrap 可启用隔离）")
    return cmd
