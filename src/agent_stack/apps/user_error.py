"""面向人的错误契约 —— 每个用户可见错误必须回答三件事。

现状问题（2026-12-22 产品审计）：CLI 错误面是拼凑的——有的回 JSON
``{"ok": false, "why": "topic 不存在"}`` 不给下一步，有的只说
「未知来源」不列合法值，有的裸抛 traceback / URLError。用户看到
错误后不知道发生了什么、为什么、下一条命令敲什么。

本模块把 diagnostics 已有的 remedy 纪律（error/warn 无 remedy
直接抛错）推广为全 CLI 的错误形状：

    UserError(code, what, why, next_cmd)

- ``what``：发生了什么（一句人话，不带内部黑话）；
- ``why``：为什么（证据/原因，可为空但不能代替 what）；
- ``next_cmd``：下一步敲什么——**必填**，构造时缺失直接抛
  ValueError。没有下一步的错误不许上屏，这是机制不是口号。

渲染双通道：人读文本与机器 JSON 同源，退出码统一映射。
traceback 不进用户面：``from_exception`` 把未预期异常收敛成
UserError，原始异常类型保留在 why 里供定位，完整堆栈由调用方
写日志。
"""

from __future__ import annotations

import json
from dataclasses import dataclass

#: 退出码口径：2=用法/参数错，1=运行失败，3=需要人决定（watch 用）。
EXIT_BY_CODE = {
    "usage": 2,
    "not_found": 2,
    "invalid_state": 1,
    "blocked": 3,
    "needs_human": 3,
    "backend_unavailable": 1,
    "internal": 1,
}


@dataclass(frozen=True)
class UserError(Exception):
    """用户可见错误。next_cmd 必填——没有下一步就不许构造。"""

    code: str
    what: str
    next_cmd: str
    why: str = ""

    def __post_init__(self) -> None:
        if not str(self.what or "").strip():
            raise ValueError("UserError.what 不能为空：先说发生了什么")
        if not str(self.next_cmd or "").strip():
            raise ValueError(
                "UserError.next_cmd 不能为空：每个用户可见错误必须"
                "给出下一步命令（没有下一步的错误不许上屏）")

    @property
    def exit_code(self) -> int:
        return EXIT_BY_CODE.get(self.code, 1)

    def to_dict(self) -> dict:
        return {"ok": False, "error": {
            "code": self.code, "what": self.what, "why": self.why,
            "next": self.next_cmd}}

    def render(self) -> str:
        lines = [f"✗ {self.what}"]
        if self.why:
            lines.append(f"  原因：{self.why}")
        lines.append(f"  下一步：{self.next_cmd}")
        return "\n".join(lines)

    def render_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False)


def not_found(kind: str, name: str, *, list_cmd: str) -> UserError:
    """「找不到 X」类错误：必须同时给出列出已有项的命令。"""
    return UserError(
        code="not_found",
        what=f"找不到{kind}：{name}",
        why="名字可能拼错，或它还没被创建/已被清理",
        next_cmd=list_cmd)


def invalid_choice(what: str, value: str, choices) -> UserError:
    """「未知取值」类错误：必须列出合法值，不让用户猜。"""
    opts = "、".join(str(c) for c in choices)
    return UserError(
        code="usage",
        what=f"{what}不合法：{value!r}",
        why=f"合法取值只有：{opts}",
        next_cmd=f"改用合法取值重试（{opts}）")


def from_exception(exc: BaseException, *, what: str,
                   next_cmd: str) -> UserError:
    """把未预期异常收敛成用户错误：类型与消息进 why，堆栈不进用户面。"""
    if isinstance(exc, UserError):
        return exc
    return UserError(
        code="internal", what=what,
        why=f"{type(exc).__name__}: {exc}",
        next_cmd=next_cmd)
