"""任务与目标文件。

`Task` 保留 v2 字段（执行者与账本都依赖它们），新增 `part` 字段承载
"这是哪个部分"——v2 只有 goal，规划者把"部分"信息塞进自然语言 goal，
于是调度层无法判断两个任务是不是同一部分的不同侧面。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .base import Contract


@dataclass(frozen=True)
class Target(Contract):
    """提案要动的一个文件。`dest` 是最终落盘位置，`artifact` 是沙箱里的文件名。"""

    dest: str = ""
    artifact: str = ""
    kind: str = ""          # new / modify

    @classmethod
    def from_dict(cls, d):
        from .base import _from_dict
        return _from_dict(cls, d)


@dataclass(frozen=True)
class Task(Contract):
    """一个可执行任务。字段与 `pipeline.PLAN_SCHEMA` 一一对应。

    `write_set` / `read_set` 必须分开：write_set 只放**会动**的文件，
    执行者只能改这些，改别的会被判越界；read_set 是只读参考。
    把只读文件塞进 write_set 会被冻结区闸门整体拦死。
    """

    id: str = ""
    goal: str = ""
    write_set: list[str] = field(default_factory=list)
    read_set: list[str] = field(default_factory=list)
    verify_commands: list[str] = field(default_factory=list)
    depends_on: list[str] = field(default_factory=list)
    difficulty: str = "normal"      # light / normal / heavy
    role: str = "executor"
    part: str = ""                  # 属于项目的哪个部分（并行分解的依据）

    @classmethod
    def from_dict(cls, d):
        from .base import _from_dict
        return _from_dict(cls, d)
