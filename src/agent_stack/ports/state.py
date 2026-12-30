"""StatePort —— 读写持久状态的唯一实现。

为什么要收口
------------
改造前 `json.load / write_text` 在 `scripts/` 里有 **194 处**，散在 20 多个文件上：

  · 有的用 `tmp + os.replace` 原子写，有的直接 `write_text`（写一半断电就废了）；
  · 有的读失败返回 `{}`，有的返回带默认字段的 dict，有的直接抛；
  · 有的文件有 schema 概念，有的字段随手加——没人能回答"系统记住了什么"。

这里把三件事定死：
  1. **写必须原子**：tmp + `os.replace`，中途断电不会留半截文件。
  2. **读必须容错**：文件不存在/坏 JSON → 返回默认值，不抛异常。
  3. **追加必须单行单写**：`open("a")` 写一整行，避免两个进程交错写坏行。
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Protocol

from agent_stack.ports import filelock as FILELOCK


def _replace(src: Path, dst: Path) -> None:
    """原子替换；Windows 上目标被短暂占用（Defender/并发读句柄）时短重试，
    不把偶发 sharing violation 当成整笔事务失败（否则 rateplan 并发里会
    凭空多出一个 blocked）。"""
    if os.name != "nt":
        os.replace(src, dst)
        return
    last: OSError | None = None
    for delay in (0.01, 0.02, 0.05, 0.1, 0.2, 0.3, 0.5, 0.8, 1.2):
        try:
            os.replace(src, dst)
            return
        except PermissionError as exc:
            last = exc
            time.sleep(delay)
    if last is not None:
        raise last


class StatePort(Protocol):
    def read(self, name: str, default: Any = None) -> Any: ...
    def write(self, name: str, data: Any) -> bool: ...
    def append(self, name: str, row: dict) -> bool: ...
    def write_lines(self, name: str, rows: list[dict]) -> bool: ...
    def read_lines(self, name: str, limit: int | None = None) -> list[dict]: ...
    def path(self, name: str) -> Path: ...


def fsync_dir(path: Path | str) -> None:
    """fsync 目录本身：目录项（名字→inode 的映射）不刷就不算落盘。

    `os.replace` 之后只 fsync 文件是不够的：rename 改的是**父目录**的
    内容，断电后完全可能出现"文件内容是新写好的，目录里却还是旧名字"
    ——原子写防的两半事故，这就是另一半。U2 补课（B1）：所有原子写的
    replace 之后都要跟一次这个。

    失败**raise**（fail-closed）：调用方要么在各自的失败路径里把这次写
    报成失败（JsonState 返回 False / 轮转吞掉继续记账），要么让异常向上
    传。绝不在这里静默吞——"看起来写成功了其实没落盘"比失败更糟。
    """
    if os.name == "nt":
        # Windows 不能以 O_RDONLY 打开目录，也没有等价的目录 fsync；
        # 数据文件本身的 os.replace 已经是原子的。这里只跳过目录刷盘，
        # 不跳过任何数据写入。
        return
    fd = os.open(str(Path(path)), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def store_resolver(root_fn, module_globals: dict, name: str = "STORE"):
    """动态 JsonState 解析器：root 调用时求值（不 import 冻结），
    同 root 缓存同一实例（patch.object 契约），模块全局显式赋值
    `name` 优先（测试/eval 注入），删掉赋值恢复动态。"""
    cache: dict = {}

    def resolve():
        override = module_globals.get(name)
        if override is not None:
            return override
        root = Path(root_fn())
        if root not in cache:
            cache.clear()
            cache[root] = JsonState(root)
        return cache[root]

    return resolve


class JsonState:
    """基于文件的实现。`root` 下的相对路径即 `name`（可含子目录）。"""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def _resolve(self, name: str) -> Path:
        """解析并拒绝越出 root 的路径（读/写/追加共用同一口径）。

        root 存在时必须走 resolve() 拦住符号链接逃逸；root 尚不存在时（例如
        多线程首次并发写同一个新 state 根）只做词法越界检查——Windows 上
        `resolve()` 对"尚不存在的路径"与"已存在目录"可能分别返回 8.3 短名/长名，
        并发 mkdir 落在两次 resolve() 之间会让同一个 root 的两种解析结果互不
        `is_relative_to`，把合法写入误判成越界（rateplan 并发测试已真实踩中）。
        """
        root = self.root
        if root.exists():
            root_real = root.resolve()
            p = (root_real / name).resolve()
            if not p.is_relative_to(root_real):
                raise ValueError(f"状态路径越出根目录：{name!r}")
            return p
        lexical_root = Path(os.path.abspath(root))
        p = Path(os.path.abspath(root / name))
        if not p.is_relative_to(lexical_root):
            raise ValueError(f"状态路径越出根目录：{name!r}")
        return p

    def path(self, name: str) -> Path:
        p = self._resolve(name)
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    def read(self, name: str, default: Any = None) -> Any:
        try:
            p = self._resolve(name)
            return json.loads(p.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return default
        except (json.JSONDecodeError, UnicodeDecodeError, OSError, ValueError):
            # 坏文件 = 当作没有。**不要**自动备份/删除：那是运维动作，
            # 静默清理会把"为什么坏了"的证据一起抹掉。
            return default

    def write(self, name: str, data: Any) -> bool:
        p = self.path(name)
        tmp: Path | None = None
        try:
            # 先序列化再建临时文件：坏数据（不可 JSON 化）不留孤儿 .tmp。
            payload = json.dumps(data, ensure_ascii=False, indent=1)
            # 唯一临时文件（mkstemp）：固定名 `.tmp` 在两个写者并发时互相
            # 覆盖，os.replace 可能把别人写了一半的文件换上去。
            fd, tmp_name = tempfile.mkstemp(dir=str(p.parent),
                                            prefix=p.name + ".", suffix=".tmp")
            tmp = Path(tmp_name)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            _replace(tmp, p)
            tmp = None
            fsync_dir(p.parent)
            return True
        except (OSError, TypeError, ValueError):
            if tmp is not None:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:  # noqa: swallow（临时文件没删掉：正式文件未被污染，只是留一个孤儿文件）
                    pass
            return False

    def append(self, name: str, row: dict) -> bool:
        try:
            p = self.path(name)
            with p.open("a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
                f.flush()
                os.fsync(f.fileno())
            return True
        except (OSError, TypeError, ValueError):
            return False

    def write_lines(self, name: str, rows: list[dict]) -> bool:
        """整表重写 jsonl（读 → 去重 → 回写那一类）。

        为什么要有这个方法而不是各调用点自己 `write_text`：待办清单是
        "读出来改完再写回去"，直接 `write_text` 断电就只剩半截清单——而
        它记的正是"该有人来处理的事"，丢一条等于那件事从来没被上报过。
        和 `write` 一样走 tmp + `os.replace`。空表 = 写一个空文件（不是
        删文件：区分"清单空了"和"清单没建过"）。
        """
        p = self.path(name)
        tmp: Path | None = None
        try:
            payload = "".join(json.dumps(r, ensure_ascii=False) + "\n"
                              for r in rows)
            fd, tmp_name = tempfile.mkstemp(dir=str(p.parent),
                                            prefix=p.name + ".", suffix=".tmp")
            tmp = Path(tmp_name)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            _replace(tmp, p)
            tmp = None
            fsync_dir(p.parent)
            return True
        except (OSError, TypeError, ValueError):
            if tmp is not None:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:  # noqa: swallow（临时清单没删掉：正式清单仍是旧版本，下次写不受影响）
                    pass
            return False

    def update_lines(self, name: str, fn, limit: int | None = None) -> bool:
        """锁内的 读→改→写 事务（多进程共写一份清单的正确姿势）。

        write_lines 的 tmp+replace 只保证"写"原子，保证不了读→改→写三步
        之间没有别的进程插进来：flow 的闭环清理与巡检的授权 escalate 会
        同时整表重写 needs-human.jsonl，互相覆盖等于静默丢待办。flock 把
        三步圈进临界区（.lock 伴生文件，不碰清单本身）；fn(rows) 返回新
        清单，返回 None = 本轮不写。
        """
        p = self.path(name)
        lock = p.with_suffix(p.suffix + ".lock")
        lock.parent.mkdir(parents=True, exist_ok=True)
        with lock.open("a+") as lf:
            FILELOCK.lock(lf)
            try:
                rows = self.read_lines(name, limit=limit)
                new = fn(rows)
                if new is None:
                    return True
                return self.write_lines(name, new)
            finally:
                FILELOCK.unlock(lf)

    def read_lines(self, name: str, limit: int | None = None) -> list[dict]:
        out: list[dict] = []
        try:
            p = self._resolve(name)
            for line in p.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:  # noqa: swallow（坏行跳过，不因为一行坏掉丢整份历史）
                    continue
        except (FileNotFoundError, UnicodeDecodeError, OSError, ValueError):
            return []
        return out[-limit:] if limit else out


# 默认实例（组合根可替换）惰性求值：旧版 import 时冻结
# Path.home()/"life"，进程启动后再设 AGENT_STACK_HOME（隔离测试正是
# 先 import 再设）状态仍读写真 ~/life。
# 分层约束：ports 在 arch-map 里低于 runtime，不能 import
# runtime.paths（向上依赖会被 arch-map/A12 判红），故本地按同一
# 契约推导；改契约时两处一起改。
_default: StatePort | None = None


def _default_port() -> StatePort:
    if _default is not None:
        return _default
    life = Path(os.environ.get("AGENT_STACK_LIFE_DIR")
                or (Path(os.environ.get("AGENT_STACK_HOME") or Path.home())
                    / "life")).expanduser()
    return JsonState(life)


def set_default(port: StatePort | None) -> None:
    """替换默认实现；传 None 恢复惰性默认（按当前 env 推导）。"""
    global _default
    _default = port


def read(name: str, default: Any = None) -> Any:
    return _default_port().read(name, default)


def write(name: str, data: Any) -> bool:
    return _default_port().write(name, data)


def append(name: str, row: dict) -> bool:
    return _default_port().append(name, row)


def read_lines(name: str, limit: int | None = None) -> list[dict]:
    return _default_port().read_lines(name, limit)
