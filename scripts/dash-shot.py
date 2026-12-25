#!/usr/bin/env python3
"""dash-shot.py — 把观测台截成图，发到手机（Telegram 等）。

为什么用截图而不是"做个手机版网页"
----------------------------------
Telegram 的 bot 只能发文字和文件，**不能内嵌网页**。想在手机上看同一页，
只有两条路：重做一个移动端页面（等于两套 UI 要同步维护），或者把现有页面
截成图发过去。后者零维护，而且看到的就是你在电脑上看到的那一页。

实现要点
--------
1. 用本机 chromium 的 headless 截图（不装新依赖）。
2. 令牌从 `config/private/secrets.env`（兼容旧版 config/stack.env）的 DASH_TOKEN 读——页面会把消息原文吐出来，
   不能无鉴权暴露。
3. 发图走 `hermes send` 的 `MEDIA:<path>`，不需要模型、不需要网关会话。

用法
----
    dash-shot.py                 # 截首页（观测台）并发到手机
    dash-shot.py --page flow     # 截旧看板（拓扑图 + 活动流）
    dash-shot.py --out /tmp/a.png --no-send
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from agent_stack.ports import exec as PEXEC  # noqa: E402  唯一执行实现
from agent_stack import config as STACKCONF  # noqa: E402  密钥/敏感分区唯一入口

from agent_stack.runtime.paths import home as _paths_home

HOME = _paths_home()
STACK = Path(os.environ.get("AGENT_STACK_ROOT") or Path(__file__).resolve().parent.parent)
CHROME = HOME / ".hermes" / "tools" / "chromium-1208" / "chrome-linux" / "chrome"
PORT = 9200


def token() -> str:
    try:
        return STACKCONF.secret("DASH_TOKEN")
    except Exception:  # noqa: BLE001  # noqa: swallow（没有密钥文件就不带令牌）
        return ""


def shot(page: str, out: Path, width: int = 1500, height: int = 1000) -> bool:
    if not CHROME.is_file():
        print(f"✗ 找不到 chromium：{CHROME}", file=sys.stderr)
        return False
    url = f"http://127.0.0.1:{PORT}/{'flow' if page == 'flow' else ''}"
    t = token()
    if t:
        url += f"?t={t}"
    r = PEXEC.run([str(CHROME), "--headless=new", "--no-sandbox", "--disable-gpu",
                   "--hide-scrollbars", f"--window-size={width},{height}",
                   "--virtual-time-budget=9000", f"--screenshot={out}", url],
                  timeout=90)
    ok = out.is_file() and out.stat().st_size > 5000
    if not ok:
        print(f"✗ 截图失败：{(r.err or r.out)[:200]}", file=sys.stderr)
    return ok


def snapshot_html(out: Path) -> bool:
    """生成**单文件**观测台快照：CSS/JS 内联 + 数据内嵌。

    为什么除了截图还要这个：截图是一张图，不能滚动、不能展开节点、
    看不清长文本。单文件 HTML 发到 Telegram 后，点开用浏览器就能像看真页面
    一样看——但它**不依赖服务**（CSS/JS/数据全在文件里），所以是"那一刻的快照"，
    不是"实时"。

    做法：把 vendor 资源内联、用 fetch 垫片把 `/api/obs` 换成内嵌数据。
    不去改 obs.html 自己的代码——垫片比改源码稳，页面以后改版也不受影响。
    """
    page = STACK / "dashboard" / "obs.html"
    vendor = STACK / "dashboard" / "vendor" / "light-ui"
    try:
        html = page.read_text(encoding="utf-8")
        css = (vendor / "running-border.css").read_text(encoding="utf-8")
        js = (vendor / "light-ui.js").read_text(encoding="utf-8")
    except OSError as exc:
        print(f"✗ 读页面/资源失败：{exc}", file=sys.stderr)
        return False

    # 数据：直接 import 快照模块，不经过 HTTP（省一次请求，也不依赖服务在跑）
    try:
        sys.path.insert(0, str(STACK / "scripts"))
        import json as _json
        import obs_snapshot as OBS
        data = _json.dumps(OBS.obs_snapshot(), ensure_ascii=False)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（取不到数据就发个空壳）
        print(f"· 取快照失败（{type(exc).__name__}），发空壳页面", file=sys.stderr)
        data = "{}"

    html = html.replace(
        '<link rel="stylesheet" href="/vendor/light-ui/running-border.css">',
        f"<style>\n{css}\n</style>", 1)
    html = html.replace(
        '<script src="/vendor/light-ui/light-ui.js"></script>',
        f"<script>\n{js}\n</script>", 1)

    # fetch 垫片：命中 /api/obs 就返回内嵌数据，其它照旧
    shim = ("<script>window.__OBS__=" + data + ";"
            "(function(){var f=window.fetch;window.fetch=function(u,o){"
            "if(String(u).indexOf('/api/obs')>=0){return Promise.resolve({"
            "ok:true,status:200,headers:{get:function(){return 'snapshot';}},"
            "json:function(){return Promise.resolve(window.__OBS__);}});}"
            "return f(u,o);};})();</script>")
    html = html.replace("</head>", shim + "\n</head>", 1)

    # 顶栏写死一句"这是快照"，免得有人以为在看实时
    html = html.replace(">LIVE<", ">快照<", 1)
    try:
        out.write_text(html, encoding="utf-8")
    except OSError as exc:
        print(f"✗ 写文件失败：{exc}", file=sys.stderr)
        return False
    return out.is_file() and out.stat().st_size > 20000


def send(path: Path, caption: str) -> bool:
    """MEDIA:<path> 是 hermes send 发附件的写法。"""
    try:
        import notify as NOTIFY  # 复用同一套"有通道就发、没通道就静默"
        return NOTIFY.send(f"{caption}\nMEDIA:{path}")
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（发不出去不该报错退出）
        print(f"✗ 发送失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--page", choices=["obs", "flow"], default="obs")
    ap.add_argument("--out", default="")
    ap.add_argument("--width", type=int, default=1500)
    ap.add_argument("--height", type=int, default=1000)
    ap.add_argument("--no-send", action="store_true")
    ap.add_argument("--html", action="store_true",
                    help="生成单文件 HTML 快照（可滚动/可展开，不是截图）")
    a = ap.parse_args()

    if a.html:
        out = Path(a.out) if a.out else Path(
            f"/tmp/dash-{time.strftime('%Y%m%d-%H%M')}.html")
        if not snapshot_html(out):
            return 1
        print(f"✓ 单文件快照 {out}（{out.stat().st_size // 1024}KB）")
        if a.no_send:
            return 0
        ok = send(out, "观测台快照（单文件，点开用浏览器看，不依赖服务）")
        print("✓ 已发到手机" if ok else "· 未发送")
        return 0

    out = Path(a.out) if a.out else Path(f"/tmp/dash-{a.page}-{int(time.time())}.png")
    if not shot(a.page, out, a.width, a.height):
        return 1
    size = out.stat().st_size
    print(f"✓ 截图 {out}（{size // 1024}KB）")
    if a.no_send:
        return 0
    cap = ("观测台（实时）" if a.page == "obs" else "旧看板：拓扑 + 活动流")
    ok = send(out, cap)
    print("✓ 已发到手机" if ok else "· 未发送（没配平台或发送失败）")
    return 0 if ok else 0


if __name__ == "__main__":
    raise SystemExit(main())
