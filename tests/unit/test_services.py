#!/usr/bin/env python3
"""Cross-platform service abstraction tests.

The generated plist/XML and CSV/launchctl/systemd output parsers are exercised
for real.  Only process boundaries (``subprocess``/``launchctl``/``schtasks``)
are replaced by scripted runners; generated files are written into temporary
homes and removed with the test directory.
"""

from __future__ import annotations

import csv
import io
import json
import os
import plistlib
import shlex
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.ops import services as S  # noqa: E402
from agent_stack.ops import service_runner as RUNNER  # noqa: E402


def _runner(script: dict[tuple[str, ...], tuple[int, str]]):
    """Create a positional-arg compatible fake command runner."""

    calls: list[list[str]] = []

    def run(argv, timeout=15.0):
        args = [str(x) for x in argv]
        calls.append(args)
        for prefix, result in script.items():
            if tuple(args[: len(prefix)]) == prefix:
                return result
        return 1, f"unexpected command: {' '.join(args)}"

    run.calls = calls
    return run


class LabelTests(unittest.TestCase):
    def test_idempotent_normalization(self):
        self.assertEqual(
            S.label("agent-flow.service", "systemd"), "agent-flow.service"
        )
        self.assertEqual(
            S.label("com.agent-stack.agent-flow", "launchd"),
            "com.agent-stack.agent-flow",
        )
        self.assertEqual(
            S.label(r"AgentStack\agent-flow", "windows_task"),
            r"AgentStack\agent-flow",
        )
        # Inputs already in another backend's canonical form normalize back
        # to the requested backend instead of being treated as a raw base.
        self.assertEqual(
            S.label("com.agent-stack.agent-flow", "systemd"),
            "agent-flow.service",
        )

    def test_explicit_backend_labels(self):
        self.assertEqual(
            S.label("agent-flow", "systemd"), "agent-flow.service"
        )
        self.assertEqual(
            S.label("agent-flow.service", "launchd"),
            "com.agent-stack.agent-flow",
        )
        self.assertEqual(
            S.label("agent-flow.service", "windows_task"),
            r"AgentStack\agent-flow",
        )


class LinuxBackendTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="svc-linux-"))
        self.config = self.tmp / "config"
        self.config.mkdir()
        self.env = mock.patch.dict(
            os.environ, {"XDG_CONFIG_HOME": str(self.config)}, clear=False
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_enabled_active_and_pid_classification(self):
        cases = {
            "enabled": True,
            "enabled-runtime": True,
            "static": True,
            "disabled": False,
            "masked": False,
            "not-found": False,
        }
        for output, expected in cases.items():
            with self.subTest(output=output):
                run = _runner({
                    ("systemctl", "--user", "is-enabled"): (0, output),
                })
                self.assertIs(
                    S._linux_enabled_state("agent-flow", run=run), expected
                )

        active_cases = {
            "active": True,
            "activating": True,
            "reloading": True,
            "inactive": False,
            "failed": False,
            "deactivating": False,
        }
        for output, expected in active_cases.items():
            with self.subTest(output=output):
                run = _runner({
                    ("systemctl", "--user", "is-active"): (0, output),
                })
                self.assertIs(
                    S._linux_active_state("agent-flow", run=run), expected
                )

        for output in (
            "Failed to connect to bus: No such file or directory",
            "Connection reset by peer",
            "",
        ):
            run = _runner({
                ("systemctl", "--user", "is-enabled"): (1, output),
                ("systemctl", "--user", "is-active"): (1, output),
            })
            self.assertIsNone(
                S._linux_enabled_state("agent-flow", run=run)
            )
            self.assertIsNone(
                S._linux_active_state("agent-flow", run=run)
            )

    def test_main_pid_known_zero_and_unknown(self):
        zero = _runner({
            ("systemctl", "--user", "show"): (0, "MainPID=0"),
        })
        self.assertEqual(
            S._linux_pid_state("agent-flow", run=zero), (None, True)
        )
        pid = _runner({
            ("systemctl", "--user", "show"): (0, "4242"),
        })
        self.assertEqual(
            S._linux_pid_state("agent-flow", run=pid), (4242, True)
        )
        failed = _runner({
            ("systemctl", "--user", "show"): (1, "Failed to connect"),
        })
        self.assertEqual(
            S._linux_pid_state("agent-flow", run=failed), (None, False)
        )

    def test_install_writes_escaped_unit_and_enables(self):
        workdir = self.tmp / "repo"
        (workdir / "src" / "agent_stack").mkdir(parents=True)
        logs = self.tmp / "logs"
        argv = [
            "/usr/bin/python3", "-m", "agent_stack.ops.loopd",
            "--name", "a b&c", "--quote", 'say "hi"',
        ]
        run = _runner({
            ("systemctl", "--user", "daemon-reload"): (0, ""),
            ("systemctl", "--user", "enable"): (0, ""),
        })
        ok, message = S._linux_install(
            "agent-flow.service",
            argv,
            cwd=workdir,
            env={"SECRET_TEST": "x&y"},
            log_dir=logs,
            run=run,
        )
        self.assertTrue(ok, message)
        unit = S._linux_unit_file("agent-flow.service")
        self.assertEqual(
            unit, self.config / "systemd" / "user" / "agent-flow.service"
        )
        text = unit.read_text(encoding="utf-8")
        self.assertIn("WorkingDirectory=" + str(workdir.resolve()), text)
        src_text = str((workdir / "src").resolve())
        # systemd unit quoting escapes backslashes (host Windows paths hit
        # this in cross-backend tests; POSIX paths are unchanged).
        quoted_src = src_text.replace("\\", "\\\\")
        self.assertIn(f'Environment=PYTHONPATH="{quoted_src}"', text)
        self.assertIn('Environment=SECRET_TEST="x&y"', text)
        self.assertIn("StandardOutput=append:" + str(logs), text)
        self.assertIn("ExecStart=" + shlex.join(argv), text)
        self.assertEqual(
            run.calls[0], ["systemctl", "--user", "daemon-reload"]
        )
        self.assertEqual(
            run.calls[1][:4],
            ["systemctl", "--user", "enable", "--now"],
        )
        self.assertEqual(run.calls[1][-1], "agent-flow.service")

    def test_install_failure_is_action_result_not_exception(self):
        workdir = self.tmp / "repo"
        workdir.mkdir()
        run = _runner({
            ("systemctl", "--user", "daemon-reload"): (
                1, "Failed to connect to bus"
            ),
        })
        ok, message = S._linux_install(
            "agent-flow", ["python3", "-c", "pass"],
            cwd=workdir, run=run,
        )
        self.assertFalse(ok)
        self.assertIn("Failed to connect", message)

    def test_actions_and_failed_units(self):
        run = _runner({
            ("systemctl", "--user", "restart"): (0, ""),
            ("systemctl", "--user", "reset-failed"): (0, ""),
            ("systemctl", "--user", "list-units"): (
                0,
                "agent-flow.service loaded failed failed\n"
                "agent-supervisor.service loaded failed failed\n",
            ),
        })
        self.assertTrue(
            S._linux_action("agent-flow", "restart", run=run)[0]
        )
        self.assertEqual(
            S._linux_action("agent-flow", "reset-failed", run=run)[0],
            True,
        )
        failed = S._linux_failed_units(run=run)
        self.assertEqual(
            failed, ["agent-flow.service", "agent-supervisor.service"]
        )

    def test_reload_dispatch_and_real_failure(self):
        run = _runner({("systemctl", "--user", "daemon-reload"): (0, "")})
        with mock.patch.object(S, "backend_name", return_value="systemd"):
            ok, msg = S.reload(run=run)
        self.assertTrue(ok, msg)
        self.assertEqual(run.calls,
                         [["systemctl", "--user", "daemon-reload"]])
        bad = _runner({("systemctl", "--user", "daemon-reload"):
                       (1, "Failed to connect to bus")})
        with mock.patch.object(S, "backend_name", return_value="systemd"):
            ok, msg = S.reload(run=bad)
        self.assertFalse(ok)
        self.assertIn("Failed to connect to bus", msg)
        # launchd / Task Scheduler 没有 daemon-reload，按真实语义 no-op；
        # 未知后端 fail-closed。
        for backend in ("launchd", "windows_task"):
            with mock.patch.object(S, "backend_name", return_value=backend):
                self.assertTrue(S.reload()[0], backend)
        with mock.patch.object(S, "backend_name", return_value="plan9"):
            self.assertFalse(S.reload()[0])

    def test_list_installed_only_agent_units(self):
        directory = self.config / "systemd" / "user"
        directory.mkdir(parents=True)
        (directory / "agent-flow.service").write_text("", encoding="utf-8")
        (directory / "agent-bridge.path").write_text("", encoding="utf-8")
        (directory / "other.service").write_text("", encoding="utf-8")
        self.assertEqual(
            S._linux_list_installed(),
            ["agent-bridge.path", "agent-flow.service"],
        )


class MacBackendTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="svc-mac-"))
        self.home_patch = mock.patch.object(S, "_home", return_value=self.tmp)
        self.home_patch.start()
        self.addCleanup(self.home_patch.stop)
        self.uid_patch = mock.patch.object(S, "_mac_uid", return_value="501")
        self.uid_patch.start()
        self.addCleanup(self.uid_patch.stop)

    def test_generated_plist_fields_and_escaped_arguments(self):
        workdir = self.tmp / "repo"
        (workdir / "src" / "agent_stack").mkdir(parents=True)
        logs = self.tmp / "logs"
        argv = ["python3", "-m", "agent_stack.ops.loopd", "--x", 'a"b']
        path = S._mac_write_plist(
            "agent-flow",
            argv,
            workdir,
            {"PYTHONPATH": str(workdir / "src"), "K": "v&w"},
            logs,
        )
        self.assertEqual(
            path,
            self.tmp / "Library" / "LaunchAgents"
            / "com.agent-stack.agent-flow.plist",
        )
        data = plistlib.loads(path.read_bytes())
        self.assertEqual(data["Label"], "com.agent-stack.agent-flow")
        self.assertEqual(data["ProgramArguments"], argv)
        self.assertEqual(data["WorkingDirectory"], str(workdir))
        self.assertEqual(data["RunAtLoad"], True)
        self.assertEqual(data["KeepAlive"], True)
        self.assertEqual(data["ThrottleInterval"], 10)
        self.assertEqual(
            data["StandardOutPath"], str(logs / "agent-flow.out.log")
        )
        self.assertEqual(
            data["StandardErrorPath"], str(logs / "agent-flow.err.log")
        )
        self.assertEqual(data["EnvironmentVariables"]["K"], "v&w")
        self.assertEqual(
            data["EnvironmentVariables"]["PYTHONPATH"],
            str(workdir / "src"),
        )

    def test_print_parse_running_and_pid(self):
        parsed = S._mac_parse_print(
            "state = running\npid = 4242\nlast exit code = 0\n"
        )
        self.assertEqual(parsed["state"], "running")
        self.assertEqual(parsed["pid"], 4242)
        self.assertIsNone(S._mac_parse_print("state = not running")["pid"])

    def test_status_unknown_on_launchctl_failure_not_false(self):
        plist = S._mac_plist_path("agent-flow")
        plist.parent.mkdir(parents=True, exist_ok=True)
        plist.write_bytes(plistlib.dumps({"Label": "x"}))
        run = _runner({
            ("launchctl", "print-disabled"): (1, "denied"),
            ("launchctl", "print"): (1, "denied"),
        })
        status = S._status_macos("agent-flow", run=run)
        self.assertTrue(status.installed)
        self.assertIsNone(status.enabled)
        self.assertIsNone(status.active)
        self.assertIsNone(status.main_pid)

    def test_absent_plist_is_known_inactive_unless_query_fails(self):
        missing = _runner({
            ("launchctl", "print"): (
                1, "Could not find service com.agent-stack.agent-flow"
            ),
        })
        status = S._status_macos("agent-flow", run=missing)
        self.assertFalse(status.installed)
        self.assertFalse(status.enabled)
        self.assertFalse(status.active)
        self.assertIsNone(status.main_pid)

    def test_install_bootout_bootstrap_and_kickstart(self):
        workdir = self.tmp / "repo"
        workdir.mkdir()
        commands: list[list[str]] = []

        def run(argv, timeout=15.0):
            commands.append([str(x) for x in argv])
            if argv[:2] == ["launchctl", "bootout"]:
                return 0, ""
            if argv[:2] == ["launchctl", "bootstrap"]:
                return 0, ""
            if argv[:2] == ["launchctl", "kickstart"]:
                return 0, ""
            return 1, "unexpected"

        ok, message = S._mac_install(
            "agent-flow",
            ["python3", "-c", "pass"],
            cwd=workdir,
            log_dir=self.tmp / "logs",
            run=run,
        )
        self.assertTrue(ok, message)
        self.assertTrue(
            any(c[:2] == ["launchctl", "bootout"] for c in commands)
        )
        bootstrap = next(c for c in commands if c[1] == "bootstrap")
        self.assertEqual(bootstrap[2], "gui/501")
        self.assertTrue(Path(bootstrap[3]).is_file())
        self.assertTrue(
            any(c[:3] == ["launchctl", "kickstart", "-k"] for c in commands)
        )

    def test_start_stop_restart_and_uninstall(self):
        workdir = self.tmp / "repo"
        workdir.mkdir()
        plist = S._mac_plist_path("agent-flow")
        plist.parent.mkdir(parents=True)
        plist.write_bytes(plistlib.dumps({"Label": "x"}))

        loaded = _runner({
            ("launchctl", "print"): (0, "state = running\npid = 9\n"),
            ("launchctl", "kickstart"): (0, ""),
            ("launchctl", "bootout"): (0, ""),
        })
        self.assertTrue(
            S._mac_action("agent-flow", "restart", run=loaded)[0]
        )
        self.assertTrue(S._mac_action("agent-flow", "stop", run=loaded)[0])

        unloaded = _runner({
            ("launchctl", "print"): (1, "Could not find service"),
            ("launchctl", "bootstrap"): (0, ""),
            ("launchctl", "kickstart"): (0, ""),
        })
        self.assertTrue(
            S._mac_action("agent-flow", "start", run=unloaded)[0]
        )
        self.assertTrue(
            S._mac_action("agent-flow", "restart", run=unloaded)[0]
        )

        fail = _runner({
            ("launchctl", "bootstrap"): (1, "permission denied"),
        })
        ok, reason = S._mac_action("agent-flow", "start", run=fail)
        self.assertFalse(ok)
        self.assertIn("permission denied", reason)

        uninstall = _runner({
            ("launchctl", "bootout"): (0, ""),
        })
        ok, message = S._mac_uninstall("agent-flow", run=uninstall)
        self.assertTrue(ok, message)
        self.assertFalse(plist.exists())

    @unittest.skipUnless(sys.platform == "darwin", "macOS launchctl query")
    def test_real_readonly_launchctl_query_does_not_raise(self):
        status = S._status_macos(
            "definitely-not-installed-agent-stack-test"
        )
        self.assertEqual(status.backend, "launchd")
        # A missing service is a definite inactive/not-installed result or
        # an unknown query; both are acceptable.  It must never be a fake PID.
        self.assertIsNone(status.main_pid)


class WindowsBackendTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="svc-win-"))
        self.local = self.tmp / "LocalAppData"
        self.local.mkdir()
        self.env = mock.patch.dict(
            os.environ, {"LOCALAPPDATA": str(self.local)}, clear=False
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        self.home = mock.patch.object(S, "_home", return_value=self.tmp)
        self.home.start()
        self.addCleanup(self.home.stop)
        self._real_windows_user = S._windows_user
        self.user = mock.patch.object(
            S, "_windows_user", return_value=r"DOMAIN\alice"
        )
        self.user.start()
        self.addCleanup(self.user.stop)
        self.platform = mock.patch.object(sys, "platform", "win32")
        self.platform.start()
        self.addCleanup(self.platform.stop)

    def test_xml_fields_escaping_and_runner_arguments(self):
        workdir = self.tmp / "repo"
        (workdir / "src" / "agent_stack").mkdir(parents=True)
        logs = self.tmp / "logs"
        argv = [
            "python.exe", "-c", "print('<a>&\"')",
        ]
        xml = S._windows_xml(
            "agent-flow", argv, workdir,
            {"PATH": r"C:\bin;%PATH%", "K": "v<&>"},
            logs, "description <x>&",
        )
        root = ET.fromstring(xml)
        ns = {"t": S._WINDOWS_NS}
        self.assertEqual(
            root.findtext(".//t:Principal/t:UserId", namespaces=ns),
            r"DOMAIN\alice",
        )
        self.assertEqual(
            root.findtext(".//t:Principal/t:LogonType", namespaces=ns),
            "InteractiveToken",
        )
        self.assertEqual(
            root.findtext(".//t:Principal/t:RunLevel", namespaces=ns),
            "LeastPrivilege",
        )
        self.assertEqual(
            root.findtext(".//t:Triggers/t:LogonTrigger/t:UserId",
                          namespaces=ns),
            r"DOMAIN\alice",
        )
        self.assertEqual(
            root.findtext(
                ".//t:Settings/t:MultipleInstancesPolicy", namespaces=ns
            ),
            "IgnoreNew",
        )
        self.assertEqual(
            root.findtext(".//t:Settings/t:ExecutionTimeLimit",
                          namespaces=ns),
            "PT0S",
        )
        self.assertEqual(
            root.findtext(
                ".//t:Settings/t:RestartOnFailure/t:Count", namespaces=ns
            ),
            "3",
        )
        command = root.findtext(".//t:Actions/t:Exec/t:Command", namespaces=ns)
        arguments = root.findtext(".//t:Actions/t:Exec/t:Arguments", namespaces=ns)
        working = root.findtext(".//t:Actions/t:Exec/t:WorkingDirectory", namespaces=ns)
        self.assertEqual(command, os.environ.get("COMSPEC", "cmd.exe"))
        self.assertEqual(working, str(workdir))
        self.assertIn('set "PYTHONPATH=', arguments)
        self.assertIn("agent_stack.ops.service_runner", arguments)
        self.assertIn("agent-flow", arguments)
        self.assertIn("--log-dir", arguments)
        self.assertIn("--", arguments)
        self.assertIn("print(", arguments)
        # Raw XML must escape markup and ampersands.
        self.assertIn("&lt;", xml)
        self.assertIn("&amp;", xml)
        self.assertIn("&gt;", xml)

    def test_csv_status_and_localized_headers(self):
        csv_text = (
            "TaskName,Status,Scheduled Task State,Last Result\n"
            r"\AgentStack\agent-flow,Running,Enabled,0"
        )
        run = _runner({
            ("schtasks", "/Query"): (0, csv_text),
        })
        query = S._windows_query("agent-flow", run=run)
        self.assertTrue(query["exists"])
        self.assertEqual(query["status"], "Running")
        self.assertTrue(query["enabled"])

        chinese = (
            "任务名,状态,计划任务状态,上次结果\n"
            r"\AgentStack\agent-flow,Ready,Disabled,0"
        )
        run = _runner({
            ("schtasks", "/Query"): (0, chinese),
        })
        query = S._windows_query("agent-flow", run=run)
        self.assertEqual(query["status"], "Ready")
        self.assertFalse(query["enabled"])

    def test_missing_task_and_query_failure_are_not_fake_active(self):
        missing = _runner({
            ("schtasks", "/Query"): (
                1,
                "ERROR: The specified task name does not exist.",
            ),
        })
        status = S._status_windows("agent-flow", run=missing)
        self.assertFalse(status.active)
        self.assertFalse(status.enabled)
        self.assertIsNone(status.main_pid)

        denied = _runner({
            ("schtasks", "/Query"): (1, "Access is denied."),
        })
        status = S._status_windows("agent-flow", run=denied)
        self.assertIsNone(status.active)
        self.assertIsNone(status.enabled)
        self.assertIsNone(status.main_pid)
        self.assertIn("Access is denied", status.detail)

    def test_running_with_stale_pid_is_unknown(self):
        query = _runner({
            ("schtasks", "/Query"): (
                0,
                "TaskName,Status,Scheduled Task State,Last Result\n"
                r"\AgentStack\agent-flow,Running,Enabled,0",
            ),
        })
        pid_file = S._pid_file("agent-flow")
        pid_file.parent.mkdir(parents=True, exist_ok=True)
        pid_file.write_text("999999", encoding="utf-8")
        with mock.patch.object(S._process, "alive", return_value=False):
            status = S._status_windows("agent-flow", run=query)
        self.assertIsNone(status.active)
        self.assertIsNone(status.main_pid)
        self.assertIn("stale", status.detail)

    def test_install_writes_xml_sidecar_and_runs_task(self):
        workdir = self.tmp / "repo"
        workdir.mkdir()
        run = _runner({
            ("schtasks", "/Create"): (0, "success"),
            ("schtasks", "/Run"): (0, "success"),
        })
        ok, message = S._windows_install(
            "agent-flow",
            [sys.executable, "-c", "pass"],
            cwd=workdir,
            log_dir=self.tmp / "logs",
            run=run,
        )
        self.assertTrue(ok, message)
        xml_path = S._windows_xml_path("agent-flow")
        self.assertTrue(xml_path.is_file())
        raw_xml = xml_path.read_bytes()
        self.assertTrue(raw_xml.startswith(b"\xff\xfe"))
        parsed = ET.fromstring(raw_xml.decode("utf-16"))
        self.assertIn("Task", parsed.tag)
        sidecar = S._argv_sidecar("agent-flow")
        self.assertTrue(sidecar.is_file())
        data = json.loads(sidecar.read_text(encoding="utf-8"))
        self.assertEqual(data["argv"][-1], "pass")
        self.assertEqual(
            run.calls[0][:4],
            ["schtasks", "/Create", "/TN", r"AgentStack\agent-flow"],
        )
        self.assertIn("/XML", run.calls[0])
        self.assertEqual(run.calls[1][:3], ["schtasks", "/Run", "/TN"])

    @unittest.skipUnless(sys.platform == "win32", "real schtasks user task")
    def test_real_schtasks_create_query_delete(self):
        workdir = self.tmp / "repo"
        workdir.mkdir()
        base = "agent-stack-svc-test"
        # Real Task Scheduler must see the real account, not DOMAIN\alice.
        with mock.patch.object(S, "_windows_user", self._real_windows_user):
            ok, message = S._windows_install(
                base, [sys.executable, "-c", "pass"],
                cwd=workdir, restart=False,
            )
        try:
            self.assertTrue(ok, message)
            query = S._windows_query(base)
            self.assertTrue(query["exists"], query)
            ok, message = S._windows_uninstall(base)
            self.assertTrue(ok, message)
        finally:
            S._windows_uninstall(base)


class UnsupportedPlatformTests(unittest.TestCase):
    def test_unknown_backend_fails_closed(self):
        with mock.patch.object(S, "backend_name", return_value="unsupported"):
            status = S.status("agent-flow")
            self.assertEqual(status.backend, "unsupported")
            self.assertIsNone(status.installed)
            self.assertIsNone(status.enabled)
            self.assertIsNone(status.active)
            self.assertIsNone(status.main_pid)
            self.assertFalse(S.is_active("agent-flow"))
            self.assertFalse(S.is_enabled("agent-flow"))

            workdir = Path(tempfile.mkdtemp(prefix="svc-unsupported-"))
            self.assertFalse(
                S.install(
                    "agent-flow",
                    argv=[sys.executable, "-c", "pass"],
                    cwd=workdir,
                )[0]
            )
            for action in ("start", "stop", "restart", "reset_failed"):
                self.assertFalse(getattr(S, action)("agent-flow")[0])
            self.assertEqual(S.uninstall("agent-flow")[0], False)
            self.assertEqual(S.list_installed(), [])
            self.assertEqual(S.failed_units(), [])
            self.assertFalse(S.diagnose()["available"])


class ServiceRunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="runner-"))
        self.local = self.tmp / "LocalAppData"
        self.local.mkdir()
        self.env = mock.patch.dict(
            os.environ, {"LOCALAPPDATA": str(self.local)}, clear=False
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_exit_code_logs_and_pid_cleanup(self):
        log_dir = self.tmp / "logs"
        code = RUNNER.main([
            "demo", "--log-dir", str(log_dir), "--",
            sys.executable, "-c",
            "import sys; print('out-line'); print('err-line', file=sys.stderr); sys.exit(7)",
        ])
        self.assertEqual(code, 7)
        self.assertFalse(RUNNER.pid_path("demo").exists())
        self.assertIn("out-line", (log_dir / "demo.out.log").read_text())
        self.assertIn("err-line", (log_dir / "demo.err.log").read_text())

    def test_missing_command_returns_127_and_cleans_pid(self):
        code = RUNNER.main([
            "demo", "--log-dir", str(self.tmp / "logs"), "--",
            str(self.tmp / "does-not-exist"),
        ])
        self.assertEqual(code, 127)
        self.assertFalse(RUNNER.pid_path("demo").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
