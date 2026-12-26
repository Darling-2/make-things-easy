"""computer_use —— 给项目 agent 用的桌面 GUI 工具面（工具，不是固定流程）。

和 `drivers/desktop.py` 的区别：desktop 驱动是“一轮固定 RPA”（打开→输入→
等回复）；这里给的是**给 agent 用的工具**：模型自己决定先列 App、看 UI 树、
点哪个 ref、往哪个输入框写什么、按什么键、何时读窗口文本、何时拍工作区
快照/diff。这样项目里的 agent（ApiAgent 等）才是真正“去使用这些桌面
agent”，而不是被写死的脚本替代。

工具清单（OpenAI function calling schema 同形状，Anthropic 模式自动转换）：
  desktop_apps / desktop_open / desktop_ui / desktop_click / desktop_type
  desktop_key / desktop_texts / desktop_snapshot / desktop_diff

底层默认 `drivers.desktop.MacBackend`（项目自己的 macOS AX/CGEvent 实现，
不依赖 Trae/厂商 computer-use）；测试可注入 fake backend。
任何工具失败都返回 `ERROR: ...` 文本给模型（模型可换路继续），不抛到
主循环；权限未授予时同样以清晰错误返回。
"""
from __future__ import annotations

import json
from pathlib import Path

from agent_stack.agents.drivers import desktop as DESK

TOOL_NAMES = (
    "desktop_apps", "desktop_open", "desktop_ui", "desktop_click",
    "desktop_type", "desktop_key", "desktop_texts", "desktop_snapshot",
    "desktop_diff",
)
_INPUT_ROLES = {"AXTextArea", "AXTextField", "AXSearchField"}
MAX_CHARS = 6000


def _schema(name: str, desc: str, props: dict,
            required: list[str] | None = None) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": desc,
        "parameters": {"type": "object", "properties": props,
                       "required": required or []}}}


SCHEMAS: dict[str, dict] = {
    "desktop_apps": _schema(
        "desktop_apps", "列出当前运行的桌面 App（名称/pid）", {}),
    "desktop_open": _schema(
        "desktop_open", "打开/激活一个桌面 App（可选工作区目录）",
        {"app": {"type": "string"},
         "cwd": {"type": "string"}}, ["app"]),
    "desktop_ui": _schema(
        "desktop_ui", "读取指定 App 的 UI 元素树（带 ref 编号，供点击/输入引用）",
        {"app": {"type": "string"},
         "hint": {"type": "string", "description": "可选过滤关键字"}},
        ["app"]),
    "desktop_click": _schema(
        "desktop_click", "点击 desktop_ui 返回的某个 ref 元素",
        {"app": {"type": "string"},
         "ref": {"type": "integer"}}, ["app", "ref"]),
    "desktop_type": _schema(
        "desktop_type", "往输入框写文字（ref 缺省用第一个可编辑输入框）",
        {"app": {"type": "string"},
         "text": {"type": "string"},
         "ref": {"type": "integer"}}, ["app", "text"]),
    "desktop_key": _schema(
        "desktop_key", "发送组合键（如 enter / cmd+v / cmd+n / esc）",
        {"app": {"type": "string"},
         "key": {"type": "string"}}, ["app", "key"]),
    "desktop_texts": _schema(
        "desktop_texts", "读取 App 窗口当前可见文本（静态文本列表）",
        {"app": {"type": "string"}}, ["app"]),
    "desktop_snapshot": _schema(
        "desktop_snapshot", "对工作区拍文件快照作为 diff 基线（默认当前 cwd）",
        {"path": {"type": "string"}}),
    "desktop_diff": _schema(
        "desktop_diff", "对比工作区相对上次 desktop_snapshot 的文件新增/修改/删除",
        {"path": {"type": "string"}}),
}


class ComputerUseTools:
    """Agent 工具面：把 AX/CGEvent 后端包装成可调用工具。"""

    def __init__(self, backend=None, *, max_chars: int = MAX_CHARS) -> None:
        self.backend = backend
        self.max_chars = int(max_chars)
        self._refs: dict[str, dict[int, dict]] = {}
        self._baselines: dict[str, dict[str, str]] = {}

    def _b(self):
        if self.backend is None:
            self.backend = DESK.MacBackend()
        return self.backend

    def schemas(self) -> list[dict]:
        return [SCHEMAS[name] for name in TOOL_NAMES]

    def call(self, name: str, args: dict | None, *, cwd: str = "") -> str:
        args = dict(args or {})
        try:
            if name == "desktop_snapshot":
                return self._snapshot(args, cwd)
            if name == "desktop_diff":
                return self._diff(args, cwd)
            if name == "desktop_apps":
                return self._apps()
            if name == "desktop_open":
                return self._open(args, cwd)
            self._b().check()
            if name == "desktop_ui":
                return self._ui(args)
            if name == "desktop_click":
                return self._click(args)
            if name == "desktop_type":
                return self._type(args)
            if name == "desktop_key":
                return self._key(args)
            if name == "desktop_texts":
                return self._texts(args)
            return f"ERROR: 未知桌面工具 {name}"
        except Exception as exc:  # noqa: BLE001（工具错误回给模型，不炸主循环）
            return f"ERROR: {type(exc).__name__}: {exc}"[:800]

    def _apps(self) -> str:
        rows = self._b().list_apps()
        if not rows:
            return "（没有发现运行中的桌面 App）"
        return "\n".join(
            f"- {r.get('name')} (pid={r.get('pid')})" for r in rows)[:self.max_chars]

    def _open(self, args: dict, cwd: str) -> str:
        app = str(args.get("app") or "").strip()
        if not app:
            return "ERROR: desktop_open 需要 app"
        self._b().check()
        target = str(args.get("cwd") or cwd or "").strip()
        self._b().launch(app, Path(target) if target else Path(""))
        return f"OK: 已打开/激活 {app}"

    def _ui(self, args: dict) -> str:
        app = str(args.get("app") or "").strip()
        if not app:
            return "ERROR: desktop_ui 需要 app"
        elements = self._b().ui_elements(app)
        hint = str(args.get("hint") or "").strip().lower()
        refs: dict[int, dict] = {}
        lines: list[str] = []
        for item in elements:
            hay = " ".join(str(item.get(k) or "") for k in (
                "role", "title", "value", "placeholder")).lower()
            if hint and hint not in hay:
                continue
            ref = len(refs) + 1
            refs[ref] = item
            bits = [f"[{ref}] {item.get('role')}"]
            if item.get("title"):
                bits.append(f"title={item['title'][:120]!r}")
            if item.get("placeholder"):
                bits.append(f"placeholder={item['placeholder'][:120]!r}")
            if item.get("value"):
                bits.append(f"value={str(item['value'])[:160]!r}")
            if item.get("focused"):
                bits.append("focused")
            lines.append(" ".join(bits))
            if sum(len(x) for x in lines) > self.max_chars:
                lines.append("…（已截断）")
                break
        self._refs[app] = refs
        return "\n".join(lines) or "（没有匹配的 UI 元素）"

    def _click(self, args: dict) -> str:
        app = str(args.get("app") or "").strip()
        ref = int(args.get("ref") or 0)
        item = self._refs.get(app, {}).get(ref)
        if not item:
            return f"ERROR: 找不到 ref={ref}（先调用 desktop_ui {app}）"
        ok = self._b().press_element(item.get("el"))
        return f"OK: 已点击 [{ref}] {item.get('role')}" if ok \
            else f"ERROR: 点击 [{ref}] 失败"

    def _type(self, args: dict) -> str:
        app = str(args.get("app") or "").strip()
        text = args.get("text")
        if not isinstance(text, str):
            return "ERROR: desktop_type 需要字符串 text"
        ref = args.get("ref")
        item = None
        if ref is not None:
            item = self._refs.get(app, {}).get(int(ref))
            if not item:
                return f"ERROR: 找不到 ref={ref}（先调用 desktop_ui {app}）"
        if item is None:
            for cand in self._b().ui_elements(app):
                if cand.get("role") in _INPUT_ROLES:
                    item = cand
                    break
        if item is None:
            return f"ERROR: 在 {app} 找不到可编辑输入框"
        self._b().set_element_text(item.get("el"), text)
        return f"OK: 已写入 {len(text)} 字"

    def _key(self, args: dict) -> str:
        key = str(args.get("key") or "").strip()
        if not key:
            return "ERROR: desktop_key 需要 key"
        self._b().press_combo(key)
        return f"OK: 已发送按键 {key}"

    def _texts(self, args: dict) -> str:
        app = str(args.get("app") or "").strip()
        texts = self._b().texts(app)
        if not texts:
            return "（窗口内没有可见文本）"
        out = "\n".join(texts)
        return out[:self.max_chars] + ("…（截断）" if len(out) > self.max_chars
                                       else "")

    def _base(self, args: dict, cwd: str) -> Path:
        raw = str(args.get("path") or cwd or ".").strip() or "."
        return Path(raw)

    def _snapshot(self, args: dict, cwd: str) -> str:
        base = self._base(args, cwd)
        snap = DESK._snapshot(base)
        self._baselines[str(base.resolve())] = snap
        return f"OK: 已拍快照 {base}（{len(snap)} 个文件）"

    def _diff(self, args: dict, cwd: str) -> str:
        base = self._base(args, cwd)
        key = str(base.resolve())
        before = self._baselines.get(key)
        after = DESK._snapshot(base)
        diff = DESK._diff(before or {}, after)
        if before is None:
            diff["note"] = "未先 desktop_snapshot，按空基线比较"
        return json.dumps(diff, ensure_ascii=False)[:self.max_chars]


__all__ = ["TOOL_NAMES", "SCHEMAS", "ComputerUseTools"]
