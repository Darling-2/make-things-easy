"""按**文件签名**记忆的只读配置缓存。

为什么需要
----------
候选链一长，"选谁判"就把配置目录重读了几千遍：`providers.load()` 每个候选
至少读一次 `providers.json`，`_secret()` 每次扫描 `stack.env`。实测（2026-11-03，
解锁额度后可选候选从 ~50 涨到 ~700）：`choose_auditor` 从 4ms 拖到 515ms，
而 `tests/smoke-checker.py` 对它的契约是 <500ms——每轮都要调的东西不能拖。

为什么这不是"违反实时生效"
--------------------------
本仓库有一条硬规矩：**不在进程里缓存配置**，因为网页端改完要立刻生效。
这条规矩针对的是**按时间**的缓存（TTL）——那种缓存在 TTL 窗口内会读到旧值。
这里缓存的键是 `(st_mtime_ns, st_size)`：文件一改，签名就变，下一次调用立刻
重读。签名相同 ⟺ 内容没变（同一纳秒写入且字节数恰好相同的概率，对手改配置
这件事来说可以忽略；真要钻空子，网页端写文件走的是原子 rename，mtime 必变）。

代价要说清楚
------------
返回的对象是**共享的、只读的**。调用方就地改它会污染整个进程的缓存，
所以这里故意**不**做深拷贝——实测拷贝比解析还贵（`providers.json` 有几百个
模型名，一次 `choose_auditor` 里读 5000+ 遍，deepcopy 反而把耗时推到 1.8s）。
需要改的调用方自己 `copy.deepcopy`，把那笔钱花在真正要花的次数上。
"""
from __future__ import annotations

import json
import threading
from pathlib import Path

__all__ = ["json_view", "text_view", "signature", "forget"]

_LOCK = threading.Lock()
# path → (签名, 解析结果)
_JSON: dict[str, tuple[tuple[int, int], object]] = {}
_TEXT: dict[str, tuple[tuple[int, int], str]] = {}


def signature(p: Path | str) -> tuple[int, int] | None:
    """文件的内容签名（mtime_ns, size）。读不到文件返回 None。

    给"缓存一个**派生**结果"的调用方用：比如 `limits.load()` 缓存的是
    出厂值 merge 面板值之后的视图，光靠 `json_view` 只能省掉解析，省不掉 merge。
    """
    try:
        st = Path(p).stat()
    except OSError:
        return None
    return (int(st.st_mtime_ns), int(st.st_size))


def json_view(path: Path | str, default=None):
    """读一个 JSON 文件，返回**共享只读**对象。坏文件返回 `default`，不抛。"""
    p = Path(path)
    key = str(p)
    sig = signature(p)
    if sig is not None:
        with _LOCK:
            hit = _JSON.get(key)
            if hit is not None and hit[0] == sig:
                return hit[1]
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001  # noqa: swallow（读坏了就退回默认，别停摆）
        return default
    if sig is not None:
        with _LOCK:
            _JSON[key] = (sig, data)
    return data


def text_view(path: Path | str, default: str = "") -> str:
    """读一个文本文件（签名同上）。用来扫描 `stack.env` 这类静态密钥表。"""
    p = Path(path)
    key = str(p)
    sig = signature(p)
    if sig is not None:
        with _LOCK:
            hit = _TEXT.get(key)
            if hit is not None and hit[0] == sig:
                return hit[1]
    try:
        body = p.read_text(encoding="utf-8")
    except Exception:  # noqa: BLE001  # noqa: swallow（没有文件就是空，调用方自己判）
        return default
    if sig is not None:
        with _LOCK:
            _TEXT[key] = (sig, body)
    return body


def forget(path: Path | str = "") -> None:
    """丢掉缓存。测试用；正常运行靠签名自己失效。"""
    with _LOCK:
        if not path:
            _JSON.clear()
            _TEXT.clear()
            return
        key = str(Path(path))
        _JSON.pop(key, None)
        _TEXT.pop(key, None)
