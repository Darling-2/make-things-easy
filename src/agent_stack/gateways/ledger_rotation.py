"""ledger_rotation —— 账本轮转策略（第三十七批 trigger + a2a push，
第三十八批 decision gate 接入，第三十九批 human-actions 审计账本接入）。

三本只追加账（trigger 受理账本 / A2A push 回调账本 /
human-actions 审计账本）此前只追加、
无轮转，长期量级靠部署层手工归档；读面又只扫尾部窗口，
归档段里的行读面看不见（push 判重还会因归档漏判重复落账）。
本模块给它们同一套轮转 + 跨段读口径，一处实现不漂移。

decision gate 账本是状态行整表重写、不是只追加事件：它共用
本模块的配置/阈值判定/归档命名/段列举（rotation_config /
rotation_due / archive_active_segment / archive_segments），
但清理编排自理——被清理段里的 pending gate 要先在现役段落
expired 墓碑行再删段（见 flow/decision_gate 模块头），不能
像只追加账那样直接删段。append_ledger_line 只服务只追加账。

轮转口径：
  · **写路径触发、写前轮转**：append 前看现役段，非空且
    行数 ≥ max_lines 或字节 ≥ max_bytes 就先把现役段改名
    归档，再把新行写进新现役段。现役段因此至多 max_lines
    行；字节是近似上限（触发判断在写前，段可被最后一行
    顶过阈值，单行本身超阈也照常落账不截断）。
  · **归档段唯一命名不覆盖**：`<账本名>.<YYYYmmddHHMMSS>.<微秒>`
    （同微秒撞名加 `-NNNN` 序号），不做 .1→.2 逐级移位——
    移位中途失败会把保留段加速老化甚至覆盖，唯一命名下
    失败只是多留一段，下次写再清理。段序按文件名升序
    = 时间序（旧→新）。
  · **保留 N 段**：轮转后按段序删最旧归档，只留最近
    keep_segments 段（0 = 不留归档，旧段轮转时直接删，
    新行仍进新现役段不丢）。被删段里的行读面计数不再
    覆盖——total_lines 是「保留段内总行数」，不是历史
    全量，读面字段明说（rotation.keep_segments + 段数）。
  · **轮转失败不丢新行**：改名/清理/计数任一步失败都记进
    返回的 rotation_error，append 照常尝试（写进旧现役段）；
    只有 append 本身失败才抛 OSError（两本账既有口径：
    调用方据此让对面重试）。配置写错（阈值非整数/负数、
    开关词不认识）同样不挡落账：本轮不轮转、config_error
    明说，doctor 面报 warn。现役段是符号链接时不轮转
    （改名会把链接本身换成普通文件、真文件留在原地，
    部署口径被悄悄改掉），rotation_error 明说。
  · **读面跨段**：扫描按归档段（旧→新）+ 现役段拼行，
    窗口截断/total_lines/坏行计数口径与单文件时一致，
    只是行源扩到保留段；段数/archive 段数随扫描结果
    给出，计数覆盖范围不靠猜。现役段不存在但有归档段
    （轮转后还没新行、或现役段被手工删）exists 照常
    True、行从归档段读，不冒充从未落账。

开关配置（四本账共用 env）：
  · `AGENT_STACK_LEDGER_ROTATION`：默认开；off/none/disabled/
    0/false/no 关闭（回到只追加无轮转，读面仍跨段读已有
    归档段——关的是写路径轮转，不是读口径）；
    on/1/true/yes 显式开；其它词 config_error 不猜。
  · `AGENT_STACK_LEDGER_MAX_LINES`：默认 10000；0 = 行数维
    不触发（只看字节）。
  · `AGENT_STACK_LEDGER_MAX_BYTES`：默认 8 MiB；0 = 字节维
    不触发（只看行数）。两维都 0 = 永不轮转（等效关闭，
    但 rotation.enabled 照常 True 明说配置形状）。
  · `AGENT_STACK_LEDGER_KEEP_SEGMENTS`：默认 3；0 = 不留归档。

并发：gateway 与 supervisor 泵两进程同写 trigger 账本时，
轮转改名与对方 append 可能交错——append 用 O_APPEND 打开
路径，改名后对方新打开的 fd 落新现役段，已打开的 fd 写进
归档段（行不丢，只是落在归档段，读面跨段照常数到）；
两边同时轮转时一方改名成功、另一方改名源已不存在记
rotation_error 后 append 新段。计数读文件与 append 交错时
行数是近似值，阈值触发晚一两行无害。不另加锁文件，
与两本账既有 append 纪律一致。
"""

from __future__ import annotations

import os
import re
import time
from pathlib import Path

ROTATION_ENV = "AGENT_STACK_LEDGER_ROTATION"
MAX_LINES_ENV = "AGENT_STACK_LEDGER_MAX_LINES"
MAX_BYTES_ENV = "AGENT_STACK_LEDGER_MAX_BYTES"
KEEP_SEGMENTS_ENV = "AGENT_STACK_LEDGER_KEEP_SEGMENTS"
DEFAULT_MAX_LINES = 10000
DEFAULT_MAX_BYTES = 8 * 1024 * 1024
DEFAULT_KEEP_SEGMENTS = 3
_OFF_WORDS = ("off", "none", "disabled", "0", "false", "no")
_ON_WORDS = ("on", "1", "true", "yes")
#: 归档段后缀：.<8位日期><6位时间>.<6位微秒>[-序号]
_ARCHIVE_SUFFIX = re.compile(r"\.\d{14}\.\d{6}(-\d{4})?$")


def _raw(env: dict | None, name: str) -> str:
    source = os.environ if env is None else env
    return str(source.get(name) or "").strip()


def env_value(env: dict | None, name: str) -> str:
    """账本开关 env 原值（注入 env 优先、strip 后）：各账本
    的 off/路径开关共用一处读法（第六十八批拒绝账本接入
    时提取，防逐账复制）。"""
    return _raw(env, name)


def rotation_config(env: dict | None = None) -> dict:
    """轮转配置：env 解析 + 校验。写错不抛——error 明说、
    enabled 按 False 处理（本轮不轮转），落账不被配置
    错误挡住；doctor 据 error 报 warn。"""
    cfg: dict = {"enabled": True,
                 "max_lines": DEFAULT_MAX_LINES,
                 "max_bytes": DEFAULT_MAX_BYTES,
                 "keep_segments": DEFAULT_KEEP_SEGMENTS,
                 "error": ""}
    errors: list[str] = []
    word = _raw(env, ROTATION_ENV).lower()
    if word in _OFF_WORDS:
        cfg["enabled"] = False
    elif word and word not in _ON_WORDS:
        errors.append(f"{ROTATION_ENV}={word!r} 不认识"
                      "（开 on/1/true/yes，关 off/none/disabled）")
    for name, key in ((MAX_LINES_ENV, "max_lines"),
                      (MAX_BYTES_ENV, "max_bytes"),
                      (KEEP_SEGMENTS_ENV, "keep_segments")):
        raw = _raw(env, name)
        if not raw:
            continue
        try:
            value = int(raw, 10)
        except ValueError:  # noqa: swallow（配置错误进 error 明说，不挡落账）
            errors.append(f"{name}={raw!r} 不是整数")
            continue
        if value < 0:
            errors.append(f"{name}={value} 为负数")
            continue
        cfg[key] = value
    if errors:
        cfg["enabled"] = False
        cfg["error"] = "；".join(errors)
    return cfg


def archive_segments(path: Path | str) -> list[Path]:
    """账本的归档段（旧→新，文件名升序=时间序）。

    只认本模块的归档命名；部署层手工改名的 .1/.gz 不算
    保留段（doctor 文件面单独探测那些）。目录读不出来
    抛 OSError 由调用方明说，不冒充没有归档。
    """
    target = Path(path)
    if not target.parent.exists():
        return []
    found = [p for p in target.parent.iterdir()
             if p.name.startswith(target.name)
             and _ARCHIVE_SUFFIX.fullmatch(p.name[len(target.name):])
             and p.is_file()]
    return sorted(found, key=lambda p: p.name)


def ledger_segments(path: Path | str) -> list[Path]:
    """全部保留段（归档旧→新 + 现役段在最后，存在才列）。"""
    target = Path(path)
    segments = archive_segments(target)
    if target.exists():
        segments.append(target)
    return segments


def read_ledger_lines(path: Path | str) -> dict:
    """跨段读全部非空行（归档旧→新 + 现役）。

    返回 lines/segments/archive_segments/exists。任一段读
    不出来抛 OSError（调用方明说计数 null，不拿读到的
    部分冒充全量）。exists = 任一段存在。
    """
    target = Path(path)
    archives = archive_segments(target)
    segments = list(archives)
    if target.exists():
        segments.append(target)
    lines: list[str] = []
    for segment in segments:
        lines.extend(ln for ln in segment.read_text(
            encoding="utf-8").splitlines() if ln.strip())
    return {"lines": lines, "segments": len(segments),
            "archive_segments": len(archives),
            "exists": bool(segments)}


def rotation_state(path: Path | str | None,
                   env: dict | None = None) -> dict:
    """读面用的轮转状态：配置 + 现有段数（只 stat/列目录）。

    path 为 None（账本关闭/无从定位）段数写 null 不写 0。
    目录读不出来段数 null + error 明说。
    """
    cfg = rotation_config(env)
    state: dict = {**cfg, "segments": None, "archive_segments": None}
    if path is None:
        return state
    try:
        archives = archive_segments(path)
    except OSError as exc:  # noqa: swallow（段数读不到写 null 明示）
        state["error"] = (state["error"] + "；" if state["error"]
                          else "") + f"归档段探测失败：{exc}"
        return state
    state["archive_segments"] = len(archives)
    state["segments"] = len(archives) + (1 if Path(path).exists()
                                         else 0)
    return state


def _count_lines(path: Path) -> int:
    """数非空行（与读面口径一致）。二进制分块数换行，
    末行无换行也算一行；空行不计——账本行不含空行，
    手工塞的空行不该顶轮转阈值。"""
    count = 0
    tail = b""
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1 << 20)
            if not chunk:
                break
            data = tail + chunk
            count += sum(1 for ln in data.split(b"\n")[:-1]
                         if ln.strip())
            tail = data.rsplit(b"\n", 1)[-1]
    if tail.strip():
        count += 1
    return count


def _archive_name(target: Path) -> Path:
    now = time.time()
    stamp = time.strftime("%Y%m%d%H%M%S", time.localtime(now))
    base = f"{target.name}.{stamp}.{int((now % 1) * 1_000_000):06d}"
    candidate = target.parent / base
    seq = 0
    while candidate.exists():
        seq += 1
        candidate = target.parent / f"{base}-{seq:04d}"
    return candidate


def rotation_due(path: Path | str, cfg: dict) -> tuple[bool, str]:
    """现役段是否到轮转阈值。返回 (due, error)。

    不存在/空段 = 不轮转无错误（新账本正常态）；符号链接/
    stat/数行失败 = 不轮转 + error 明说，调用方照常写现役段
    不丢新行。cfg 取 rotation_config()。
    """
    target = Path(path)
    if target.is_symlink():
        return False, "现役段是符号链接，不轮转（改名会换掉链接本身）"
    try:
        size = target.stat().st_size
    except FileNotFoundError:  # noqa: swallow（账本还没建，不轮转无错误）
        return False, ""
    except OSError as exc:  # noqa: swallow（轮转失败不丢新行，写照常）
        return False, f"轮转前 stat 失败：{exc}"
    if size == 0:
        return False, ""
    if cfg["max_bytes"] and size >= cfg["max_bytes"]:
        return True, ""
    if cfg["max_lines"]:
        try:
            return _count_lines(target) >= cfg["max_lines"], ""
        except OSError as exc:  # noqa: swallow（计数失败不丢新行）
            return False, f"轮转前数行失败：{exc}"
    return False, ""


def archive_active_segment(
        path: Path | str) -> tuple[Path | None, str]:
    """现役段改名归档（唯一命名不覆盖）。返回 (归档段, error)。

    失败返回 (None, error) 不抛：调用方写回现役段不丢新行。
    不做阈值判定与清理——判定走 rotation_due，清理口径各账
    自理（只追加账删最旧段，decision gate 先落墓碑再删）。
    """
    target = Path(path)
    if target.is_symlink():
        return None, "现役段是符号链接，不轮转（改名会换掉链接本身）"
    archive = _archive_name(target)
    try:
        os.replace(target, archive)
    except OSError as exc:  # noqa: swallow（改名失败新行写回现役段）
        return None, f"归档改名失败：{exc}"
    return archive, ""


def _rotate(target: Path, cfg: dict) -> dict:
    """现役段改名归档 + 清理超保留段。失败记 error 不抛，
    调用方照常 append（不丢新行）。"""
    info: dict = {"rotated": False, "archive": None, "pruned": 0,
                  "rotation_error": ""}
    due, error = rotation_due(target, cfg)
    if error:
        info["rotation_error"] = error
        return info
    if not due:
        return info
    archive, error = archive_active_segment(target)
    if archive is None:
        info["rotation_error"] = error
        return info
    info["rotated"] = True
    info["archive"] = str(archive)
    # 清理超保留段：删最旧，失败只记 error（多留段下次再清，
    # 读面段数照常明说，不静默当已清理）。
    try:
        archives = archive_segments(target)
    except OSError as exc:  # noqa: swallow（清理失败不丢新行）
        info["rotation_error"] = f"归档段列举失败，未清理：{exc}"
        return info
    excess = archives[:max(0, len(archives) - cfg["keep_segments"])]
    for old in excess:
        try:
            old.unlink()
            info["pruned"] += 1
        except OSError as exc:  # noqa: swallow（单段删不掉记 error 继续）
            info["rotation_error"] = (
                (info["rotation_error"] + "；")
                if info["rotation_error"] else "") \
                + f"旧段 {old.name} 删除失败：{exc}"
    return info


def append_ledger_line(path: Path | str, line: str, *,
                       env: dict | None = None,
                       fsync: bool = False) -> dict:
    """轮转（按配置）+ append 一行。返回轮转信息。

    轮转/配置失败不丢新行：rotation_error/config_error 明说，
    append 照常。append 本身失败抛 OSError（既有口径）。
    line 不带换行时自动补。fsync=True 时写后刷盘才返回
    （human-actions 审计账本沿用接入前 JsonState.append 的
    耐久口径：动作报成功前审计行须落盘）。
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    cfg = rotation_config(env)
    info: dict = {"rotated": False, "archive": None, "pruned": 0,
                  "rotation_error": "", "config_error": cfg["error"],
                  "rotation_enabled": cfg["enabled"]}
    if cfg["enabled"] and target.exists():
        info.update(_rotate(target, cfg))
        info["config_error"] = cfg["error"]
        info["rotation_enabled"] = cfg["enabled"]
    from agent_stack.ports.obslog import open_secure_append
    # 现役段是运维符号链接（指向大盘）时跟随到目标再安全追加；
    # 轮转本身对符号链接仍拒绝（见 _rotate）。植入链接的风险由
    # 目录权限承担，与旧版 append 语义一致。
    _dest = target.resolve() if target.is_symlink() else target
    with open_secure_append(_dest) as f:
        f.write(line if line.endswith("\n") else line + "\n")
        if fsync:
            f.flush()
            os.fsync(f.fileno())
    return info


__all__ = ["ROTATION_ENV", "MAX_LINES_ENV", "MAX_BYTES_ENV",
           "KEEP_SEGMENTS_ENV", "DEFAULT_MAX_LINES",
           "DEFAULT_MAX_BYTES", "DEFAULT_KEEP_SEGMENTS",
           "env_value",
           "rotation_config", "archive_segments", "ledger_segments",
           "read_ledger_lines", "rotation_state", "rotation_due",
           "archive_active_segment", "append_ledger_line"]
