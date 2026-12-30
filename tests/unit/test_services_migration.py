#!/usr/bin/env python3
"""S3b 服务调用面迁移的回归测试。

两件事：

1. **静态闸门**：S3b 允许修改的生产文件里，不得再把 `systemctl` 当作
   子进程命令执行。remedy 文案（`service_remedy` 拼出来的提示字符串）、
   注释、docstring 里出现 systemctl 是允许的——AST 只检查"执行类调用的
   argv/命令串"，不检查普通字符串常量。`systemd-run` 是 transient 单元
   派发（契约暂无对应 API），不属于本次 `systemctl` 迁移范围。

2. **平台状态语义**：
   - active=None 且不是明确"未安装"时必须是 unknown，不能默认 inactive/0；
   - 明确未安装（本地无单元文件/任务）是 not-installed，不算掉线；
   - failed 单元在 S3a 非运行态不回填 substate，由调用方用
     `failed_units()` 成员判定补成 failed；
   - remedy 按 backend 给出 systemctl/launchctl/schtasks 三套命令；
   - 系统级单元在 S3a 补 scope 前显式 unknown（不拿 user 总线"查无此单元"
     冒充 inactive）；
   - health 的采集器可疑判定不能把"全未安装"误报成"全挂"。

运行：`python tests/unit/test_services_migration.py`
"""

from __future__ import annotations

import ast
import importlib.util
import os
import re
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from agent_stack.ops import services as SVC  # noqa: E402
from agent_stack.ops.loopd import (  # noqa: E402
    service_remedy,
    service_state_text,
)

# S3b 允许修改的生产文件（相对仓库根）。S3a 拥有的文件不在此列：
# ops/services.py、ops/engine.py、scripts/supervisor.py、bin/agent-stack 等。
MIGRATED_FILES = [
    "src/agent_stack/ops/loopd.py",
    "src/agent_stack/apps/dashboard_data.py",
    "src/agent_stack/apps/console_core.py",
    "src/agent_stack/apps/diagnostics_checks.py",
    "src/agent_stack/apps/console_insights.py",
    "src/agent_stack/apps/life_observe.py",
    "src/agent_stack/apps/life_apply.py",
    "src/agent_stack/flow/autonomy_roles.py",
    "src/agent_stack/gateways/external/api.py",
    "scripts/health.py",
    "scripts/system_status.py",
    "scripts/system_manager.py",
    "scripts/daily_review.py",
    "scripts/patch-selfheal.py",
    "scripts/checkpoint.py",
    "scripts/manager.py",
    "scripts/obs_snapshot.py",
    "scripts/agent-dashboard.py",
    "scripts/flow.py",
]

# 这些文件迁移后必须真的走到统一服务层（或经 obs_snapshot/loopd 间接走）。
# 只做宽松子串断言，避免把实现细节钉死。
REQUIRED_USAGE = {
    "src/agent_stack/ops/loopd.py": ("services.status", "def service_remedy"),
    "src/agent_stack/apps/dashboard_data.py": ("services.is_active",),
    "src/agent_stack/apps/console_core.py": ("services.list_installed",),
    "src/agent_stack/apps/diagnostics_checks.py": ("service_remedy",
                                                  "backend_name"),
    "src/agent_stack/apps/console_insights.py": ("agent_stack_service_up",
                                                  "unknown"),
    "src/agent_stack/apps/life_observe.py": ("services.status",),
    "src/agent_stack/apps/life_apply.py": ("services.reload",),
    "src/agent_stack/flow/autonomy_roles.py": ("services.status",),
    "src/agent_stack/gateways/external/api.py": (
        "agent_stack.ops.services", "failed_units", "has_bus",
        "set_failed_units_provider"),
    "scripts/health.py": ("services.status", "services.failed_units"),
    "scripts/system_status.py": ("services.status",),
    "scripts/system_manager.py": ("services.status",),
    "scripts/daily_review.py": ("services.failed_units",
                                "failed_units_unknown"),
    "scripts/patch-selfheal.py": ("services.restart",),
    "scripts/checkpoint.py": ("services.reload", "backend_name"),
    "scripts/manager.py": ("services.status",),
    "scripts/obs_snapshot.py": ("services.status", "user_scope"),
    "scripts/flow.py": ("_daemon_start_hint", "service_remedy"),
}

# 执行类调用的函数名/属性名。只检查这些调用的参数里是否出现 systemctl，
# 避免把 remedy 文案、日志、dict 里的字符串误判成"直调"。
_EXEC_ATTRS = {
    "run", "check_output", "check_call", "call", "Popen", "exec",
    "execute", "spawn", "sh", "cmd", "system",
}
_EXEC_NAMES = {
    "run", "_sh", "sh", "exec", "execute", "spawn", "system",
    "check_output", "check_call", "Popen",
}

# 命令串里出现 systemctl（允许前面是路径分隔符 / 空白 / 分号 / 管道）。
_SYSCTL_RE = re.compile(r"(?:^|[\s;&|/])systemctl\b")


def _is_exec_call(node: ast.Call) -> bool:
    f = node.func
    if isinstance(f, ast.Attribute):
        return f.attr in _EXEC_ATTRS
    if isinstance(f, ast.Name):
        return f.id in _EXEC_NAMES
    return False


_COMMAND_KW = {"cmd", "command", "argv", "args", "shell", "script", "executable"}


def _call_arg_strings(call: ast.Call):
    """递归收集命令参数里的所有字符串常量。

    位置参数全部扫描（第一个通常就是 argv/命令串）；关键字只扫命令承载
    类参数（cmd/argv/...），避免把 timeout/env 等无关字符串误判。覆盖
    argv 列表、`bash -c "..."`、`run(cmd=[...])` 与外层 wrapper 内联串。
    """
    candidates = list(call.args)
    for kw in call.keywords:
        if kw.arg in _COMMAND_KW:
            candidates.append(kw.value)
    for arg in candidates:
        for n in ast.walk(arg):
            if isinstance(n, ast.Constant) and isinstance(n.value, str):
                yield n.value


def _executed_systemctl(source: str) -> list[str]:
    """返回源码中"作为子进程执行"的 systemctl 命令片段（应为空）。"""
    tree = ast.parse(source)
    hits = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not _is_exec_call(node):
            continue
        for text in _call_arg_strings(node):
            if _SYSCTL_RE.search(text):
                hits.append(text.strip()[:120])
    return hits


class StaticMigrationTests(unittest.TestCase):
    def test_no_direct_systemctl_exec_in_allowed_files(self):
        offenders = {}
        for rel in MIGRATED_FILES:
            src = (ROOT / rel).read_text(encoding="utf-8")
            hits = _executed_systemctl(src)
            if hits:
                offenders[rel] = hits
        self.assertEqual(
            offenders, {},
            "这些文件仍把 systemctl 当子进程执行；请改走 "
            "agent_stack.ops.services（remedy 文案字符串不算）：\n"
            + "\n".join(f"{k}: {v}" for k, v in offenders.items()),
        )

    def test_migrated_files_reference_service_layer(self):
        missing = {}
        for rel, needles in REQUIRED_USAGE.items():
            src = (ROOT / rel).read_text(encoding="utf-8")
            absent = [n for n in needles if n not in src]
            if absent:
                missing[rel] = absent
        self.assertEqual(
            missing, {},
            "迁移后应经统一服务层/平台感知 helper，缺少：\n"
            + "\n".join(f"{k}: {v}" for k, v in missing.items()),
        )

    def test_remedy_strings_may_still_mention_systemctl(self):
        # 反向保护：AST 闸门不能把"提示文案里的 systemctl"也误杀。
        # loopd 仍按后端生成 Linux remedy。
        src = (ROOT / "src/agent_stack/ops/loopd.py").read_text("utf-8")
        self.assertIn("systemctl --user", src)

    def test_switch_tier_sh_has_no_executable_systemctl(self):
        p = ROOT / "scripts/switch-tier.sh"
        lines = p.read_text(encoding="utf-8").splitlines()
        bad = []
        for i, line in enumerate(lines, 1):
            stripped = line.lstrip()
            if stripped.startswith("#"):
                continue  # 注释
            # 去掉行内注释（本脚本的行内 # 均为注释；命令中不含 #）。
            code = line.split("#", 1)[0]
            if _SYSCTL_RE.search(code):
                bad.append(f"{i}: {line.strip()}")
        self.assertEqual(bad, [],
                         "switch-tier.sh 仍直接执行 systemctl：" + "; ".join(bad))
        # 且确实改走 services Python 入口。
        self.assertIn("agent_stack.ops import services",
                      p.read_text(encoding="utf-8"))


class StateMappingTests(unittest.TestCase):
    def _st(self, **kw):
        return types.SimpleNamespace(
            unit=kw.get("unit", "x"),
            backend=kw.get("backend", "systemd"),
            installed=kw.get("installed", True),
            enabled=kw.get("enabled", True),
            active=kw.get("active", False),
            main_pid=kw.get("main_pid"),
            detail=kw.get("detail", "installed"),
            substate=kw.get("substate", ""),
        )

    def test_active_and_substate(self):
        self.assertEqual(
            service_state_text(self._st(active=True, substate="active")),
            "active")
        self.assertEqual(
            service_state_text(self._st(active=True, substate="activating")),
            "activating")
        # 非运行态 S3a 不回填 substate：已安装但停止 → inactive。
        self.assertEqual(
            service_state_text(self._st(active=False, installed=True)),
            "inactive")

    def test_failed_membership_override(self):
        st = self._st(active=False, installed=True, detail="installed")
        self.assertEqual(service_state_text(st), "inactive")
        self.assertEqual(service_state_text(st, failed=True), "failed")

    def test_unknown_when_bus_probe_fails(self):
        # active=None 且 detail 表明查询失败/总线不可用 → unknown，
        # 即使本地单元文件存在也不冒充 inactive。
        st = self._st(active=None, installed=True,
                     detail="systemd bus unavailable or output unrecognized")
        self.assertEqual(service_state_text(st), "unknown")
        st2 = self._st(active=None, installed=None, detail="")
        self.assertEqual(service_state_text(st2), "unknown")

    def test_not_installed_is_distinct_from_unknown(self):
        # macOS plist 不存在 / Windows 任务未注册：本地事实明确。
        mac = self._st(active=False, installed=False,
                       detail="plist not installed", backend="launchd")
        self.assertEqual(service_state_text(mac), "not-installed")
        linux_absent = self._st(
            active=False, installed=False, detail="unit not installed")
        self.assertEqual(service_state_text(linux_absent), "not-installed")
        # 但"文件不存在 + 总线查询失败"仍是 unknown（S3a 显式区分）。
        bus_fail = self._st(
            active=None, installed=False,
            detail="systemd status query failed")
        self.assertEqual(service_state_text(bus_fail), "unknown")


class RemedyBackendTests(unittest.TestCase):
    def setUp(self):
        self._bn = SVC.backend_name
        self._label = SVC.label

    def tearDown(self):
        SVC.backend_name = self._bn
        SVC.label = self._label

    def _patch(self, backend: str, label: str):
        SVC.backend_name = lambda: backend  # noqa: E731
        SVC.label = lambda unit: label  # noqa: E731

    def test_linux_remedy(self):
        self._patch("systemd", "agent-flow.service")
        self.assertEqual(
            service_remedy("start", "agent-flow"),
            "systemctl --user start agent-flow.service")
        # 带参数的动词（disable --now）保留完整参数。
        self.assertEqual(
            service_remedy("disable --now", "agent-flow"),
            "systemctl --user disable --now agent-flow.service")
        self.assertIn("journalctl --user",
                      service_remedy("", "agent-flow", log=True))

    def test_macos_remedy(self):
        self._patch("launchd", "com.agent-stack.agent-flow")
        cmd = service_remedy("start", "agent-flow")
        self.assertIn("launchctl kickstart -k gui/", cmd)
        self.assertIn("com.agent-stack.agent-flow", cmd)
        self.assertIn("launchctl print gui/",
                      service_remedy("status", "agent-flow"))
        self.assertIn("~/Library/Logs/agent-stack",
                      service_remedy("", "agent-flow", log=True))

    def test_windows_remedy(self):
        # S3a 的 Windows backend 名是 taskscheduler（不是 windows_task）。
        self._patch("taskscheduler", r"AgentStack\agent-flow")
        start = service_remedy("start", "agent-flow")
        self.assertIn("schtasks /Run /TN", start)
        self.assertIn(r"AgentStack\agent-flow", start)
        restart = service_remedy("restart", "agent-flow")
        self.assertIn("/End", restart) and self.assertIn("/Run", restart)


class QueryStatesTests(unittest.TestCase):
    """obs_snapshot.query_states：user 总线失败成员补全 + system scope unknown。"""

    def setUp(self):
        spec = importlib.util.spec_from_file_location(
            "obs_snapshot_under_test",
            ROOT / "scripts" / "obs_snapshot.py")
        self.obs = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.obs)
        self._bn = SVC.backend_name
        self._has = SVC.has_bus
        self._status = SVC.status
        self._failed = SVC.failed_units

    def tearDown(self):
        SVC.backend_name = self._bn
        SVC.has_bus = self._has
        SVC.status = self._status
        SVC.failed_units = self._failed

    def test_user_scope_failed_membership(self):
        SVC.has_bus = lambda *a, **k: True  # noqa: E731
        SVC.failed_units = lambda *a, **k: ["agent-bridge.path"]  # noqa: E731

        def status(unit):
            # active=False、installed=True、substate 空（S3a 非运行态）。
            return types.SimpleNamespace(
                active=False, installed=True, substate="",
                detail="installed")

        SVC.status = status
        states = self.obs.query_states(
            ["agent-bridge"], user_scope=True)
        self.assertEqual(states["agent-bridge"], "failed")

    def test_system_scope_is_unknown_without_status_probe(self):
        calls = []

        def status(unit):
            calls.append(unit)
            return types.SimpleNamespace(
                active=True, installed=True, substate="active", detail="")

        SVC.status = status
        states = self.obs.query_states(["xrdp"], user_scope=False)
        self.assertEqual(states["xrdp"], "unknown")
        # 系统级在 S3a 补 scope 前不应去问 user 总线（更不能据此判 inactive）。
        self.assertEqual(calls, [])


class HealthFieldsTests(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location(
            "health_under_test", ROOT / "scripts" / "health.py")
        self.health = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.health)
        self._has = SVC.has_bus
        self._status = SVC.status
        self._failed = SVC.failed_units
        self.services = list(self.health.SERVICES)

    def tearDown(self):
        SVC.has_bus = self._has
        SVC.status = self._status
        SVC.failed_units = self._failed

    def _patch(self, state_by_name, *, failed=()):
        SVC.has_bus = lambda *a, **k: True  # noqa: E731
        SVC.failed_units = lambda *a, **k: list(failed)  # noqa: E731

        def status(unit):
            spec = state_by_name.get(unit, "active")
            if spec == "unknown":
                return types.SimpleNamespace(
                    active=None, installed=True, substate="",
                    detail="systemd bus unavailable")
            if spec == "not-installed":
                return types.SimpleNamespace(
                    active=False, installed=False, substate="",
                    detail="plist not installed")
            if spec == "failed":
                return types.SimpleNamespace(
                    active=False, installed=True, substate="",
                    detail="installed")
            return types.SimpleNamespace(
                active=True, installed=True, substate=spec, detail="")

        SVC.status = status

    def test_all_active(self):
        self._patch({n: "active" for n in self.services})
        f = self.health._service_fields()
        self.assertEqual(f["services_down_n"], 0)
        self.assertFalse(f["collector_suspect"])

    def test_all_unknown_is_suspect_but_not_down(self):
        self._patch({n: "unknown" for n in self.services})
        f = self.health._service_fields()
        self.assertEqual(f["services_down_n"], 0)
        self.assertEqual(f["services_unknown_n"], len(self.services))
        self.assertTrue(f["collector_suspect"])

    def test_all_not_installed_is_not_collector_failure(self):
        # 非 Linux 平台/未部署：本地确实没装，既不掉线也不是采集器坏。
        self._patch({n: "not-installed" for n in self.services})
        f = self.health._service_fields()
        self.assertEqual(f["services_down_n"], 0)
        self.assertEqual(f["services_not_installed_n"], len(self.services))
        self.assertFalse(f["collector_suspect"])

    def test_failed_member_counted_down(self):
        names = self.services
        self._patch({n: "active" for n in names},
                    failed=[names[0] + ".service"])
        f = self.health._service_fields()
        self.assertIn(names[0], f["services_down"])
        self.assertEqual(f["services_state"][names[0]], "failed")


if __name__ == "__main__":
    unittest.main(verbosity=2)
