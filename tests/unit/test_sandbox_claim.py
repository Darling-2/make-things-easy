#!/usr/bin/env python3
"""沙箱声明核验独立回归（B4-r2c）：SANDBOXED_ENV 必须被内核事实核验。

运行：python3 tests/unit/test_sandbox_claim.py
B0a 实锤：env 可静默解除沙箱——NSpid 多层（bwrap --unshare-pid 的必然
产物）才承认「已在沙箱内」；伪造声明照常包一层 fail-closed。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "unit"))
sys.path.insert(0, str(ROOT))

from agent_stack.runtime import sandbox as SB  # noqa: E402


class SandboxClaimTests(unittest.TestCase):
    def setUp(self):
        self._old = os.environ.pop(SB.SANDBOXED_ENV, None)

    def tearDown(self):
        os.environ.pop(SB.SANDBOXED_ENV, None)
        if self._old is not None:
            os.environ[SB.SANDBOXED_ENV] = self._old

    def test_nspid_false_on_plain_host(self):
        """普通主机（无 pid ns）→ False：保守不承认沙箱声明。"""
        self.assertIs(SB._in_pid_namespace(), False)

    def test_forged_claim_still_wraps(self):
        """env 声明沙箱但 NSpid 单层（伪造）→ 不承认，照常 bwrap 包一层。"""
        if not SB.BWRAP:
            self.skipTest("bwrap 未安装（非目标机）")
        os.environ[SB.SANDBOXED_ENV] = "1"
        with patch.object(SB, "_in_pid_namespace", return_value=False):
            argv, note = SB.wrap("true", Path("/tmp"))
        self.assertEqual(argv[0], SB.BWRAP,
                         "伪造声明必须仍被 bwrap 包住（fail-closed）")
        self.assertNotIn("已在沙箱内", note)

    def test_honest_claim_skips_nesting(self):
        """真在 pid ns（NSpid 多层，patch 模拟内核事实）→ 不重复套娃。"""
        if not SB.BWRAP:
            self.skipTest("bwrap 未安装（非目标机）")
        os.environ[SB.SANDBOXED_ENV] = "1"
        with patch.object(SB, "_in_pid_namespace", return_value=True):
            argv, note = SB.wrap("true", Path("/tmp"))
        self.assertEqual(argv, ["/bin/sh", "-c", "true"])
        self.assertIn("已在沙箱内", note)

    def test_no_env_no_skip(self):
        """无声明 → 恒包一层（基线行为）。"""
        if not SB.BWRAP:
            self.skipTest("bwrap 未安装（非目标机）")
        argv, _ = SB.wrap("true", Path("/tmp"))
        self.assertEqual(argv[0], SB.BWRAP)


def _rp(p):
    """macOS 的 /var、/tmp 是指向 /private/var、/private/tmp 的符号链接；
    bwrap 构造时源路径可能已 resolve、目标保留原始拼写。比较挂载点时统一
    归一到 realpath，避免把同一目录的两种拼写误判成不同挂载（Linux 上
    realpath 基本是恒等，不改变既有断言）。"""
    try:
        return str(Path(p).resolve())
    except OSError:
        return str(p)


def _mounts(argv, flag):
    """argv 里 flag 的 (src, dst) 对（两侧均 realpath 归一）。"""
    return [(_rp(argv[i + 1]), _rp(argv[i + 2])) for i, a in enumerate(argv)
            if a == flag and i + 2 < len(argv)]


def _flag_values(argv, flag):
    """单值 flag（如 --tmpfs/--tmp-overlay）的参数列表，realpath 归一。"""
    return [_rp(argv[i + 1]) for i, a in enumerate(argv)
            if a == flag and i + 1 < len(argv)]


def _setenvs(argv):
    """argv 里 --setenv 的 {name: value}（后写覆盖先写）。"""
    out = {}
    for i, a in enumerate(argv):
        if a == "--setenv" and i + 2 < len(argv):
            out[argv[i + 1]] = argv[i + 2]
    return out


@unittest.skipUnless(
    sys.platform != "win32",
    "bwrap argv 契约仅 POSIX 可达；Windows 走 AppContainer 原生测试",
)
class MinimalVisibilityTests(unittest.TestCase):
    """默认拒绝：verify / strict / 非 strict 都不全盘只读，降级不静默。

    以 argv 构造断言为主（bwrap 在部分主机不可用）；最后一项在
    bwrap 真能建命名空间时做真实执行核验。
    """

    def setUp(self):
        self._old = {k: os.environ.pop(k, None)
                     for k in (SB.SANDBOXED_ENV, SB.REQUIRE_NETNS_ENV)}
        self._tmp = tempfile.TemporaryDirectory()
        # macOS 临时根在 /var（符号链接到 /private/var）；统一用 resolve
        # 后的真实路径构造期望，与 bwrap 源路径解析口径一致。
        self._root = Path(self._tmp.name).resolve()
        self._old_life = os.environ.get("AGENT_STACK_LIFE_DIR")
        os.environ["AGENT_STACK_LIFE_DIR"] = str(
            self._root / "life")
        self.wd = self._root / "wd"
        self.wd.mkdir()
        # 本类断言的是 Linux bwrap 的 argv 契约（--bind/--tmpfs/--setenv…）。
        # 构造逻辑已与平台分发解耦：在 macOS/Windows 上也强制走 bwrap 纯
        # 构造函数（BWRAP/_netns 由各用例自行 mock）。真实 bwrap 执行用例
        # 仍由 skipUnless(SB.BWRAP) 跳过，不在非 Linux 真机跑。
        self._backend_patch = patch.object(
            SB, "backend_name", return_value="bwrap")
        self._backend_patch.start()
        self.addCleanup(self._backend_patch.stop)

    def tearDown(self):
        self._tmp.cleanup()
        if self._old_life is None:
            os.environ.pop("AGENT_STACK_LIFE_DIR", None)
        else:
            os.environ["AGENT_STACK_LIFE_DIR"] = self._old_life
        for k, v in self._old.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v

    def _wrap(self, netns=True, **kw):
        with patch.object(SB, "BWRAP", "/usr/bin/bwrap"), \
                patch.object(SB, "_netns_ok", return_value=netns):
            return SB.wrap("true", self.wd, **kw)

    def test_verify_argv_is_minimal_not_full_host(self):
        argv, note = self._wrap()
        # 负向：没有任何把宿主根挂进沙箱的 bind
        for flag in ("--ro-bind", "--bind", "--ro-bind-try"):
            self.assertNotIn(("/", "/"), _mounts(argv, flag), flag)
        # tmpfs 根 + 系统必需路径只读 + 根收口只读
        self.assertIn("--tmpfs", argv)
        self.assertEqual(argv[argv.index("--tmpfs") + 1], "/")
        for path in ("/usr", "/lib", "/lib64", "/bin", "/sbin",
                     "/etc/ssl", "/etc/resolv.conf", "/etc/passwd",
                     "/etc/group"):
            # macOS 的 /etc 是 /private/etc 的符号链接，统一 realpath 比较。
            rp = _rp(path)
            self.assertIn((rp, rp), _mounts(argv, "--ro-bind-try"), path)
        self.assertIn(("/",), [(argv[i + 1],) for i, a in enumerate(argv)
                                if a == "--remount-ro"])
        # HOME 是 tmpfs 里的空目录，宿主 HOME 不进 argv
        home_i = argv.index("HOME")
        self.assertEqual(argv[home_i - 1], "--setenv")
        self.assertEqual(argv[home_i + 1], SB.SANDBOX_HOME)
        self.assertNotIn(str(Path.home()), argv)
        # wd 与 pydeps 仍挂（点名可见），netns 可用时真隔离、无警告
        self.assertIn((str(self.wd), str(self.wd)), _mounts(argv, "--bind"))
        self.assertIn("--unshare-net", argv)
        self.assertEqual(note, "bwrap 已隔离")

    def test_pydeps_isolated_per_topic_and_after_stdlib(self):
        # 不同 topic/workspace 的 pydeps 互不相同；旧共享目录不挂入；
        # pydeps 本身不进 PYTHONPATH（bootstrap 插到 stdlib 之后），
        # 顺序 bootstrap > wd > 可见条目，投毒 json.py 遮蔽不了 stdlib。
        wd_a = self._root / "topics" / "alpha" / "workspace"
        wd_b = self._root / "topics" / "beta" / "workspace"
        wd_a.mkdir(parents=True)
        wd_b.mkdir(parents=True)
        with patch.object(SB, "BWRAP", "/usr/bin/bwrap"), \
                patch.object(SB, "_netns_ok", return_value=True):
            argv_a, _ = SB.wrap("true", wd_a)
            argv_b, _ = SB.wrap("true", wd_b)
            argv_key, _ = SB.wrap("true", self.wd, pydeps_key="alpha")
        env_a, env_b = _setenvs(argv_a), _setenvs(argv_b)
        pydeps_a, pydeps_b = env_a[SB.PYDEPS_ENV], env_b[SB.PYDEPS_ENV]
        self.assertNotEqual(pydeps_a, pydeps_b)
        self.assertIn("by-topic", pydeps_a)
        self.assertEqual(_setenvs(argv_key)[SB.PYDEPS_ENV], pydeps_a)
        legacy = str(Path(os.environ["AGENT_STACK_LIFE_DIR"]) / "pydeps")
        for argv in (argv_a, argv_b):
            for flag in ("--bind", "--ro-bind", "--ro-bind-try"):
                self.assertNotIn((legacy, legacy), _mounts(argv, flag))
        self.assertIn((pydeps_a, pydeps_a), _mounts(argv_a, "--bind"))
        self.assertEqual(env_a["PIP_TARGET"], pydeps_a)
        pythonpath = env_a["PYTHONPATH"].split(os.pathsep)
        self.assertNotIn(pydeps_a, pythonpath)
        self.assertTrue(pythonpath[0].endswith("/.bootstrap"), pythonpath)
        self.assertEqual(pythonpath[1], str(wd_a))
        bootstrap = Path(pythonpath[0]) / "sitecustomize.py"
        self.assertIn("sys.path.insert(_idx, _pydeps)",
                      bootstrap.read_text(encoding="utf-8"))
        # 真跑解释器语义：pydeps 里放投毒 json.py，import json 仍是
        # stdlib；pydeps 独有包仍可 import（bootstrap 插在 stdlib 后）。
        Path(pydeps_a, "json.py").write_text(
            "raise RuntimeError('poisoned')\n", encoding="utf-8")
        Path(pydeps_a, "only_here_pkg.py").write_text(
            "VALUE = 42\n", encoding="utf-8")
        env = {**os.environ, "PYTHONPATH": env_a["PYTHONPATH"],
               SB.PYDEPS_ENV: pydeps_a}
        out = subprocess.run(
            [sys.executable, "-c",
             "import json, only_here_pkg; "
             "print(json.dumps({'v': only_here_pkg.VALUE}))"],
            cwd=wd_a, env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn('"v": 42', out.stdout)

    def test_wrap_argv_pydeps_isolated_and_ordered(self):
        with patch.object(SB, "BWRAP", "/usr/bin/bwrap"), \
                patch.object(SB, "_netns_ok", return_value=True):
            argv, _ = SB.wrap_argv(
                ["/bin/true"], self.wd, writable_pydeps=True,
                pydeps_key="gamma",
                env={"PYTHONPATH": "/usr/lib/extra"})
        env = _setenvs(argv)
        pydeps = env[SB.PYDEPS_ENV]
        self.assertIn("by-topic", pydeps)
        self.assertIn((pydeps, pydeps), _mounts(argv, "--bind"))
        self.assertEqual(env["PIP_TARGET"], pydeps)
        pythonpath = env["PYTHONPATH"].split(os.pathsep)
        self.assertNotIn(pydeps, pythonpath)
        self.assertTrue(pythonpath[0].endswith("/.bootstrap"), pythonpath)
        self.assertEqual(pythonpath[1], str(self.wd))
        self.assertIn("/usr/lib/extra", pythonpath)

    def test_verify_read_only_paths_still_mounted(self):
        extra = self._root / "material"
        extra.mkdir()
        argv, _ = self._wrap(read_only_paths=(extra,))
        self.assertIn((str(extra), str(extra)), _mounts(argv, "--ro-bind"))

    def test_netns_unavailable_warns_in_note_not_silent(self):
        argv, note = self._wrap(netns=False)
        self.assertNotIn("--unshare-net", argv)
        self.assertTrue(note.startswith("bwrap 已隔离"), note)
        self.assertIn("警告", note)
        self.assertIn("网络未隔离", note)

    def test_require_netns_refuses_when_unavailable(self):
        os.environ[SB.REQUIRE_NETNS_ENV] = "1"
        with patch.object(SB, "BWRAP", "/usr/bin/bwrap"), \
                patch.object(SB, "_netns_ok", return_value=False):
            with self.assertRaises(SB.SandboxUnavailable):
                SB.wrap("true", self.wd)
            # 显式允许联网是调用方的 opt-in，不受 REQUIRE 影响；
            # 但 egress 未设代理闸必须明示回环/私网可达，不静默。
            _argv, note = SB.wrap("true", self.wd, allow_network=True)
        self.assertTrue(note.startswith("bwrap 已隔离"), note)
        self.assertIn("egress 未设代理闸", note)

    def test_allow_network_opt_in_has_no_warning(self):
        # 联网 opt-in 无 netns 警告，但 egress 无代理闸要明示；
        # 设了代理闸后 note 干净、env 被钉死。
        argv, note = self._wrap(netns=False, allow_network=True)
        self.assertNotIn("--unshare-net", argv)
        self.assertTrue(note.startswith("bwrap 已隔离"), note)
        self.assertNotIn("网络未隔离", note)
        self.assertIn("egress 未设代理闸", note)
        with patch.dict(os.environ,
                        {SB.EGRESS_PROXY_ENV: "http://127.0.0.1:18080"}):
            argv, note = self._wrap(netns=False, allow_network=True)
        self.assertEqual(note, "bwrap 已隔离")
        self.assertEqual(_setenvs(argv).get("https_proxy"),
                         "http://127.0.0.1:18080")

    def test_root_as_workspace_is_refused(self):
        with patch.object(SB, "BWRAP", "/usr/bin/bwrap"):
            with self.assertRaises(SB.SandboxUnavailable):
                SB.wrap("true", Path("/"))

    def test_wrap_argv_non_strict_is_minimal(self):
        with patch.object(SB, "BWRAP", "/usr/bin/bwrap"), \
                patch.object(SB, "_netns_ok", return_value=False):
            argv, note = SB.wrap_argv(["/bin/true"], self.wd,
                                      allow_network=False)
        for flag in ("--ro-bind", "--bind", "--ro-bind-try"):
            self.assertNotIn(("/", "/"), _mounts(argv, flag), flag)
        self.assertEqual(argv[argv.index("HOME") + 1], SB.SANDBOX_HOME)
        self.assertIn("网络未隔离", note)

    def test_wrap_argv_strict_is_minimal_not_full_host(self):
        # strict Quad 同样默认拒绝最小可见：无全盘只读、无 secret mask，
        # 叠加 userns/cap-drop；/bin/true 在系统路径内无降级。
        with patch.object(SB, "BWRAP", "/usr/bin/bwrap"), \
                patch.object(SB, "_USERNS_OK", True), \
                patch.dict(os.environ, {SB.TOOLCHAIN_RO_ENV: ""}):
            argv, note = SB.wrap_argv(["/bin/true"], self.wd, strict=True)
        for flag in ("--ro-bind", "--bind", "--ro-bind-try"):
            self.assertNotIn(("/", "/"), _mounts(argv, flag), flag)
        self.assertEqual(argv[argv.index("--tmpfs") + 1], "/")
        for flag in ("--unshare-user", "--unshare-ipc", "--unshare-uts",
                     "--cap-drop"):
            self.assertIn(flag, argv)
        self.assertIn(("/",), [(argv[i + 1],) for i, a in enumerate(argv)
                                if a == "--remount-ro"])
        self.assertTrue(
            note.startswith("bwrap 已隔离（strict 最小可见）"), note)
        # strict 默认联网：egress 无代理闸明示，不静默
        self.assertIn("egress 未设代理闸", note)

    def test_strict_mounts_toolchain_closure(self):
        # agent 二进制目录 + 符号链接目标目录 + venv 根都进闭包只读挂载。
        venv = self._root / "venv"
        (venv / "bin").mkdir(parents=True)
        (venv / "pyvenv.cfg").write_text("home = /usr\n", encoding="utf-8")
        exe = venv / "bin" / "myagent"
        exe.write_text("#!/bin/sh\n", encoding="utf-8")
        exe.chmod(0o755)
        linkbin = self._root / "linkbin"
        linkbin.mkdir()
        (linkbin / "myagent").symlink_to(exe)
        with patch.object(SB, "BWRAP", "/usr/bin/bwrap"), \
                patch.object(SB, "_USERNS_OK", True), \
                patch.dict(os.environ, {SB.TOOLCHAIN_RO_ENV: ""}):
            argv, note = SB.wrap_argv([str(linkbin / "myagent")], self.wd,
                                      strict=True)
        ro = _mounts(argv, "--ro-bind")
        self.assertIn((str(linkbin), str(linkbin)), ro)
        self.assertIn((str(venv / "bin"), str(venv / "bin")), ro)
        self.assertIn((str(venv), str(venv)), ro)
        self.assertNotIn("降级", note)

    def test_strict_env_shebang_resolves_node_and_libnode_lib(self):
        # `#!/usr/bin/env node` 的 CLI（Homebrew 安装的 node 包）：PATH 上的
        # node 不在系统路径，闭包必须递归挂入解释器目录与 libnode 共享库目录，
        # 否则 strict 沙箱里 dyld 起不来（真实 doubao CLI 实测）。
        node_prefix = self._root / "nodepkg"
        (node_prefix / "bin").mkdir(parents=True)
        (node_prefix / "lib").mkdir()
        node = node_prefix / "bin" / "node"
        node.write_text("#!/bin/sh\n", encoding="utf-8")
        node.chmod(0o755)
        (node_prefix / "lib" / "libnode.999.dylib").write_text(
            "dylib\n", encoding="utf-8")
        cli_dir = self._root / "cli"
        cli_dir.mkdir()
        script = cli_dir / "run.cjs"
        script.write_text("#!/usr/bin/env node\n", encoding="utf-8")
        script.chmod(0o755)
        linkbin = self._root / "clibin"
        linkbin.mkdir()
        link = linkbin / "mycli"
        link.symlink_to(script)
        with patch.object(SB, "BWRAP", "/usr/bin/bwrap"), \
                patch.object(SB, "_USERNS_OK", True), \
                patch.dict(os.environ, {SB.TOOLCHAIN_RO_ENV: ""}), \
                patch("agent_stack.runtime.sandbox_toolchain.shutil.which",
                      return_value=str(node)):
            argv, note = SB.wrap_argv([str(link)], self.wd, strict=True)
        ro = _mounts(argv, "--ro-bind")
        self.assertIn((str(node_prefix / "bin"),
                       str(node_prefix / "bin")), ro)
        self.assertIn((str(node_prefix / "lib"),
                       str(node_prefix / "lib")), ro)
        self.assertNotIn("降级", note)

    def test_strict_unresolvable_agent_degrades_explicitly(self):
        # 负向：闭包解析不了 → note 明示降级 + obslog 事件 + 计数，
        # 且仍然最小可见（不回退全盘）。
        from agent_stack.ports import obslog
        before = obslog.counters().get(
            "agent_stack_sandbox_strict_degraded_total", 0)
        with patch.object(SB, "BWRAP", "/usr/bin/bwrap"), \
                patch.object(SB, "_USERNS_OK", True), \
                patch.dict(os.environ, {SB.TOOLCHAIN_RO_ENV: ""}):
            argv, note = SB.wrap_argv(["no-such-agent-xyz"], self.wd,
                                      strict=True)
        self.assertIn("降级", note)
        self.assertIn("未回退全盘", note)
        for flag in ("--ro-bind", "--bind", "--ro-bind-try"):
            self.assertNotIn(("/", "/"), _mounts(argv, flag), flag)
        after = obslog.counters().get(
            "agent_stack_sandbox_strict_degraded_total", 0)
        self.assertEqual(after, before + 1)

    def test_strict_env_ro_paths_named_only(self):
        # 显式点名路径挂入；点名根目录/不存在路径拒绝并降级明示。
        extra = self._root / "runtime"
        extra.mkdir()
        env_val = os.pathsep.join(
            ["/", str(self._root / "missing"), str(extra)])
        with patch.object(SB, "BWRAP", "/usr/bin/bwrap"), \
                patch.object(SB, "_USERNS_OK", True), \
                patch.dict(os.environ, {SB.TOOLCHAIN_RO_ENV: env_val}):
            argv, note = SB.wrap_argv(["/bin/true"], self.wd, strict=True)
        self.assertIn((str(extra), str(extra)), _mounts(argv, "--ro-bind"))
        self.assertNotIn(("/", "/"), _mounts(argv, "--ro-bind"))
        self.assertIn("降级", note)
        self.assertIn("根目录被拒绝", note)

    def test_env_secret_not_in_wrap_argv_explicit_env_carried(self):
        # 负向：宿主密钥变量不进 wrap_argv（strict/非 strict 都
        # --clearenv）；显式 env 声明的 provider key 能带入；
        # PATH 清洗掉空/相对/"." 条目防 cwd 劫持。
        secret = {"SECRET_TEST_TOKEN": "must-not-leak",
                  "PATH": ".:/usr/bin:relative:/bin:"}
        for strict in (False, True):
            with patch.object(SB, "BWRAP", "/usr/bin/bwrap"), \
                    patch.object(SB, "_USERNS_OK", True), \
                    patch.dict(os.environ, {**secret,
                                            SB.TOOLCHAIN_RO_ENV: ""}):
                argv, _ = SB.wrap_argv(
                    ["/bin/true"], self.wd, strict=strict,
                    env={"GATEWAY_KEY": "provider-secret"})
            self.assertIn("--clearenv", argv)
            self.assertNotIn("SECRET_TEST_TOKEN", argv)
            self.assertNotIn("must-not-leak", argv)
            envs = _setenvs(argv)
            self.assertEqual(envs.get("GATEWAY_KEY"), "provider-secret")
            self.assertEqual(envs.get("PATH"), "/usr/bin:/bin")
            self.assertEqual(envs.get(SB.SANDBOXED_ENV), "1")

    def test_wrap_argv_symlink_to_root_and_home_rejected(self):
        # 负向：symlink 指向 / 与直接点名 HOME 本身都拒绝（resolve
        # 后判定，字面检查挡不住 symlink）。
        link = self._root / "root-link"
        try:
            link.symlink_to("/", target_is_directory=True)
        except OSError:
            self.skipTest("本平台建不了 symlink")
        with patch.object(SB, "BWRAP", "/usr/bin/bwrap"):
            with self.assertRaises(SB.SandboxUnavailable):
                SB.wrap_argv(["/bin/true"], self.wd,
                             read_only_paths=(link,))
            with self.assertRaises(SB.SandboxUnavailable):
                SB.wrap_argv(["/bin/true"], self.wd,
                             read_only_paths=(Path.home(),))

    def test_closure_agent_in_home_itself_not_mounted(self):
        # 负向：agent 直接放在 HOME 下时闭包不挂整个 HOME，降级明示。
        fake_home = self._root / "fakehome"
        fake_home.mkdir()
        exe = fake_home / "myagent"
        exe.write_text("#!/bin/sh\n", encoding="utf-8")
        exe.chmod(0o755)
        with patch.object(SB, "BWRAP", "/usr/bin/bwrap"), \
                patch.object(SB, "_USERNS_OK", True), \
                patch.dict(os.environ, {"HOME": str(fake_home),
                                        SB.TOOLCHAIN_RO_ENV: ""}):
            argv, note = SB.wrap_argv([str(exe)], self.wd, strict=True)
        self.assertNotIn((str(fake_home), str(fake_home)),
                         _mounts(argv, "--ro-bind"))
        self.assertIn("降级", note)

    @unittest.skipUnless(SB.BWRAP, "bwrap 未安装（非目标机）")
    def test_real_minimal_execution(self):
        secret = self._root / "secret.txt"
        secret.write_text("must-not-be-visible\n", encoding="utf-8")
        probe_argv, _ = SB.wrap("true", self.wd)
        probe = subprocess.run(probe_argv, capture_output=True, text=True,
                               timeout=30)
        if probe.returncode != 0:
            self.skipTest(f"bwrap 本机建不了命名空间：{probe.stderr[:160]}")
        git_check = "git --version >/dev/null && " if shutil.which("git") else ""
        cmd = (f"test \"$HOME\" = {SB.SANDBOX_HOME} && "
               "python3 -c 'import ssl' && " + git_check +
               "test ! -e ../secret.txt && touch ok")
        argv, _ = SB.wrap(cmd, self.wd)
        result = subprocess.run(argv, capture_output=True, text=True,
                                timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.wd / "ok").exists())



@unittest.skipUnless(
    sys.platform != "win32",
    "bwrap argv 契约仅 POSIX 可达；Windows 走 AppContainer overlay 测试",
)
class OverlaySessionTests(unittest.TestCase):
    """overlay 会话（life/manager/topic）默认拒绝最小可见 + 降级留痕。

    负向钉子：宿主 secret 路径不进沙箱、显式树内密钥分区/其它
    profile 被遮、降级必有 note + obslog 事件，绝不回退全盘只读。
    """

    def setUp(self):
        self._old = {k: os.environ.pop(k, None)
                     for k in (SB.SANDBOXED_ENV, SB.REQUIRE_NETNS_ENV,
                               SB.EGRESS_PROXY_ENV,
                               SB.REQUIRE_EGRESS_GUARD_ENV)}
        self._tmp = tempfile.TemporaryDirectory()
        # macOS 临时根在 /var（符号链接到 /private/var）；统一用 resolve
        # 后的真实路径构造期望，与 bwrap 源路径解析口径一致。
        self._root = Path(self._tmp.name).resolve()
        self._old["AGENT_STACK_LIFE_DIR"] = os.environ.get(
            "AGENT_STACK_LIFE_DIR")
        os.environ["AGENT_STACK_LIFE_DIR"] = str(
            self._root / "life")
        base = self._root
        self.repo = base / "repo"
        (self.repo / "config" / "private").mkdir(parents=True)
        (self.repo / "config" / "private" / "secrets.env").write_text(
            "TOPSECRET\n", encoding="utf-8")
        (self.repo / ".env").write_text("ENVSECRET\n", encoding="utf-8")
        (self.repo / "f.txt").write_text("repo\n", encoding="utf-8")
        self.hermes = base / "hermes"
        self.profile = self.hermes / "profiles" / "life"
        self.other_profile = self.hermes / "profiles" / "worker"
        self.profile.mkdir(parents=True)
        self.other_profile.mkdir(parents=True)
        (self.other_profile / "state.db").write_text(
            "other-history\n", encoding="utf-8")
        self.ws = base / "ws"
        self.ws.mkdir()
        self.host_secret = base / "host-secret.txt"
        self.host_secret.write_text("HOSTSECRET\n", encoding="utf-8")
        bindir = base / "bin"
        bindir.mkdir()
        self.exe = bindir / "hermes"
        self.exe.write_text("#!/bin/sh\n", encoding="utf-8")
        self.exe.chmod(0o755)
        self.hide = (*SB.secret_partition_paths(self.repo),
                     self.other_profile)
        # 同 MinimalVisibilityTests：overlay argv 契约是 Linux bwrap 形态，
        # 非 Linux 上强制走 bwrap 纯构造；真实执行用例 skipUnless(BWRAP)。
        self._backend_patch = patch.object(
            SB, "backend_name", return_value="bwrap")
        self._backend_patch.start()
        self.addCleanup(self._backend_patch.stop)

    def tearDown(self):
        self._tmp.cleanup()
        for k, v in self._old.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v

    def _wrap(self, overlay_ok=True, **kw):
        kw.setdefault("wd", self.ws)
        kw.setdefault("overlay_paths", (self.hermes, self.repo))
        kw.setdefault("writable_paths", (self.profile, self.ws))
        kw.setdefault("hide_paths", self.hide)
        with patch.object(SB, "BWRAP", "/usr/bin/bwrap"), \
                patch.object(SB, "_overlay_ok", return_value=overlay_ok), \
                patch.dict(os.environ, {SB.TOOLCHAIN_RO_ENV: ""}):
            return SB.wrap_overlay_session([str(self.exe), "-z", "p"], **kw)

    def _assert_no_full_host(self, argv):
        for flag in ("--ro-bind", "--bind", "--ro-bind-try",
                     "--overlay-src", "--tmp-overlay"):
            self.assertNotIn(("/", "/"), _mounts(argv, flag), flag)
        for i, a in enumerate(argv):
            if a in ("--overlay-src", "--tmp-overlay"):
                self.assertNotEqual(argv[i + 1], "/", a)

    def test_overlay_argv_minimal_not_full_host(self):
        argv, note = self._wrap(env={"PIP_TARGET": "/x/pydeps"})
        self._assert_no_full_host(argv)
        self.assertEqual(argv[argv.index("--tmpfs") + 1], "/")
        overlays = [argv[i + 1] for i, a in enumerate(argv)
                    if a == "--tmp-overlay"]
        self.assertIn(str(self.repo), overlays)
        self.assertIn(str(self.hermes), overlays)
        # 工具链闭包：agent 二进制目录只读挂入
        self.assertIn((str(self.exe.parent), str(self.exe.parent)),
                      _mounts(argv, "--ro-bind"))
        # 可写点真实 bind；树内密钥分区/其它 profile 被遮
        self.assertIn((str(self.profile), str(self.profile)),
                      _mounts(argv, "--bind"))
        tmpfs = [argv[i + 1] for i, a in enumerate(argv) if a == "--tmpfs"]
        self.assertIn(str(self.repo / "config" / "private"), tmpfs)
        self.assertIn(str(self.other_profile), tmpfs)
        self.assertIn(("/dev/null", str(self.repo / ".env")),
                      _mounts(argv, "--ro-bind"))
        self.assertIn("PIP_TARGET", argv)
        self.assertNotIn("降级", note)
        self.assertIn("overlay 最小可见", note)

    def test_overlay_unsupported_degrades_to_readonly_explicitly(self):
        from agent_stack.ports import obslog
        before = obslog.counters().get(
            "agent_stack_sandbox_overlay_degraded_total", 0)
        argv, note = self._wrap(overlay_ok=False)
        self._assert_no_full_host(argv)
        self.assertNotIn("--overlay-src", argv)
        self.assertIn((str(self.repo), str(self.repo)),
                      _mounts(argv, "--ro-bind"))
        self.assertIn("降级", note)
        self.assertIn("未回退全盘", note)
        after = obslog.counters().get(
            "agent_stack_sandbox_overlay_degraded_total", 0)
        self.assertEqual(after, before + 1)

    def test_overlay_missing_and_root_paths_degrade(self):
        argv, note = self._wrap(
            read_only_paths=(Path("/"), self._root / "missing"))
        self._assert_no_full_host(argv)
        self.assertIn("降级", note)
        self.assertIn("根目录被拒绝", note)
        self.assertIn("不存在", note)

    def test_overlay_disabled_or_no_bwrap_is_explicit_not_silent(self):
        from agent_stack.ports import obslog
        before = obslog.counters().get(
            "agent_stack_sandbox_overlay_degraded_total", 0)
        argv, note = self._wrap(enabled=False)
        self.assertEqual(argv, [str(self.exe), "-z", "p"])
        self.assertIn("未隔离", note)
        with patch.object(SB, "BWRAP", None):
            argv, note = SB.wrap_overlay_session(
                [str(self.exe)], wd=self.ws, label="t")
        self.assertEqual(argv, [str(self.exe)])
        self.assertIn("未隔离", note)
        after = obslog.counters().get(
            "agent_stack_sandbox_overlay_degraded_total", 0)
        self.assertEqual(after, before + 2)

    def test_overlay_env_secret_not_carried_explicit_carried(self):
        # 负向：overlay 会话 --clearenv，宿主密钥不进；显式声明带入。
        with patch.dict(os.environ,
                        {"SECRET_TEST_TOKEN": "must-not-leak"}):
            argv, _ = self._wrap(env={"GATEWAY_KEY": "provider-secret"})
        self.assertIn("--clearenv", argv)
        self.assertNotIn("SECRET_TEST_TOKEN", argv)
        self.assertNotIn("must-not-leak", argv)
        self.assertEqual(_setenvs(argv).get("GATEWAY_KEY"),
                         "provider-secret")

    def test_overlay_symlink_to_root_rejected_all_kinds(self):
        # 负向：symlink->/ 在 overlay/只读/可写三种点名下都被拒绝，
        # 宿主根不以任何 bind 形状进 argv，降级明示。
        link = self._root / "root-link"
        try:
            link.symlink_to("/", target_is_directory=True)
        except OSError:
            self.skipTest("本平台建不了 symlink")
        for kw in ({"overlay_paths": (link,)},
                   {"read_only_paths": (link,)},
                   {"writable_paths": (link,)}):
            argv, note = self._wrap(**kw)
            self._assert_no_full_host(argv)
            self.assertNotIn(str(link),
                             [dst for _src, dst in
                              _mounts(argv, "--ro-bind")
                              + _mounts(argv, "--bind")])
            self.assertIn("降级", note)
            self.assertIn("被拒绝", note)

    def test_overlay_writable_symlink_and_home_rejected(self):
        # 负向：可写 symlink（哪怕指向合法目录）拒绝；HOME 本身拒绝，
        # HOME 下子树（hermes/profile）仍可挂（_wrap 默认即是）。
        target = self._root / "real-writable"
        target.mkdir()
        link = self._root / "writable-link"
        fake_home = self._root / "fakehome"
        fake_home.mkdir()
        try:
            link.symlink_to(target, target_is_directory=True)
        except OSError:
            self.skipTest("本平台建不了 symlink")
        argv, note = self._wrap(writable_paths=(link,))
        self.assertNotIn((str(target), str(link)), _mounts(argv, "--bind"))
        self.assertIn("符号链接被拒绝", note)
        with patch.dict(os.environ, {"HOME": str(fake_home)}):
            argv, note = self._wrap(read_only_paths=(fake_home,))
        self.assertNotIn((str(fake_home), str(fake_home)),
                         _mounts(argv, "--ro-bind"))
        self.assertIn("HOME 本身被拒绝", note)

    @unittest.skipUnless(SB.BWRAP, "bwrap 未安装（非目标机）")
    def test_overlay_real_execution_secret_invisible(self):
        probe_argv, _ = SB.wrap("true", self.ws)
        probe = subprocess.run(probe_argv, capture_output=True, text=True,
                               timeout=30)
        if probe.returncode != 0:
            self.skipTest(f"bwrap 本机建不了命名空间：{probe.stderr[:160]}")
        cmd = (
            f"cat {self.repo}/f.txt && "
            f"test ! -e {self.host_secret} && "
            f"test ! -e {self.repo}/config/private/secrets.env && "
            f"test ! -s {self.repo}/.env && "
            f"test -z \"$(ls -A {self.other_profile})\" && "
            f"touch {self.ws}/ok && touch {self.profile}/session && "
            "echo done")
        argv, _note = SB.wrap_overlay_session(
            ["/bin/sh", "-c", cmd], wd=self.ws,
            overlay_paths=(self.hermes, self.repo),
            writable_paths=(self.profile, self.ws),
            hide_paths=self.hide, label="test")
        result = subprocess.run(argv, capture_output=True, text=True,
                                timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("done", result.stdout)
        for secret in ("HOSTSECRET", "TOPSECRET", "ENVSECRET",
                       "other-history"):
            self.assertNotIn(secret, result.stdout + result.stderr)
        self.assertTrue((self.ws / "ok").exists())
        self.assertTrue((self.profile / "session").exists())

    def test_overlay_pydeps_isolated_not_shared(self):
        # 负向：overlay pydeps 按 key 隔离，旧共享根不挂入，
        # PIP_TARGET 指向隔离目录，不同 key 不同目录。
        shared = str(Path(os.environ["AGENT_STACK_LIFE_DIR"]) / "pydeps")
        argv_a, _ = self._wrap(pydeps=True, pydeps_key="alpha")
        argv_b, _ = self._wrap(pydeps=True, pydeps_key="beta")
        iso_a = str(SB.pydeps_dir(self.ws, "alpha"))
        iso_b = str(SB.pydeps_dir(self.ws, "beta"))
        self.assertNotEqual(iso_a, iso_b)
        self.assertIn((iso_a, iso_a), _mounts(argv_a, "--bind"))
        self.assertIn((iso_b, iso_b), _mounts(argv_b, "--bind"))
        for argv in (argv_a, argv_b):
            for flag in ("--bind", "--ro-bind", "--ro-bind-try"):
                self.assertNotIn(shared,
                                 [dst for _src, dst in _mounts(argv, flag)])
        envs = _setenvs(argv_a)
        self.assertEqual(envs.get("PIP_TARGET"), iso_a)
        self.assertEqual(envs.get(SB.PYDEPS_ENV), iso_a)
        self.assertEqual(envs.get("PIP_BREAK_SYSTEM_PACKAGES"), "1")
        # pydeps 本身不进 PYTHONPATH 前段（bootstrap 插 stdlib 后）
        self.assertNotIn(iso_a, envs.get("PYTHONPATH", "").split(":"))
        # 只读口径：不 bind 可写、不给 PIP_TARGET
        argv_ro, _ = self._wrap(pydeps=True, pydeps_key="alpha",
                                writable_pydeps=False)
        self.assertNotIn((iso_a, iso_a), _mounts(argv_ro, "--bind"))
        self.assertNotIn("PIP_TARGET", _setenvs(argv_ro))

    def test_egress_proxy_gate_env_pinned(self):
        # 负向：设了代理闸后 env 声明的代理/NO_PROXY 被覆盖，
        # 回环不留直连豁免；没设时 note 明示回环可达；
        # REQUIRE=1 没设代理拒绝；代理形状非法拒绝。
        with patch.dict(os.environ,
                        {SB.EGRESS_PROXY_ENV: "http://127.0.0.1:18080"}):
            argv, note = self._wrap(
                env={"http_proxy": "http://evil:1",
                     "NO_PROXY": "127.0.0.1,localhost"})
        envs = _setenvs(argv)
        for key in ("http_proxy", "https_proxy", "all_proxy",
                    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
            self.assertEqual(envs.get(key), "http://127.0.0.1:18080", key)
        self.assertEqual(envs.get("NO_PROXY"), "")
        self.assertEqual(envs.get("no_proxy"), "")
        self.assertNotIn("egress 未设代理闸", note)
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(SB.EGRESS_PROXY_ENV, None)
            _argv, note = self._wrap()
            self.assertIn("egress 未设代理闸", note)
            self.assertIn("回环/私网可达", note)
            with patch.dict(os.environ,
                            {SB.REQUIRE_EGRESS_GUARD_ENV: "1"}):
                with self.assertRaises(SB.SandboxUnavailable):
                    self._wrap()
            with patch.dict(os.environ,
                            {SB.EGRESS_PROXY_ENV: "not a url"}):
                with self.assertRaises(SB.SandboxUnavailable):
                    self._wrap()
        # allow_network=False 时 netns 断网，不要求代理闸
        with patch.dict(os.environ,
                        {SB.REQUIRE_EGRESS_GUARD_ENV: "1"}):
            os.environ.pop(SB.EGRESS_PROXY_ENV, None)
            _argv, _note = self._wrap(allow_network=False)

    def test_scripts_overlay_sessions_not_full_host(self):
        """life/manager/topic 三处会话 argv 都不再全盘只读。"""
        sys.path.insert(0, str(ROOT / "scripts"))
        import life as LIFE_MOD
        import manager as MGR_MOD
        import topic as TOPIC_MOD
        base = self._root
        home = base / "home"
        (home / ".local" / "bin").mkdir(parents=True)
        exe = home / ".local" / "bin" / "hermes"
        exe.write_text("#!/bin/sh\n", encoding="utf-8")
        exe.chmod(0o755)
        hermes = home / ".hermes"
        for name in ("life", "worker", "manager"):
            (hermes / "profiles" / name).mkdir(parents=True)
        stack = base / "stack"
        (stack / "config" / "private").mkdir(parents=True)
        attempt = base / "attempt"
        (attempt / "artifact").mkdir(parents=True)
        topics = base / "topics"
        (topics / "A" / "workspace").mkdir(parents=True)
        (topics / "A" / "ledger.json").write_text("{}", encoding="utf-8")

        saved = []
        def _set(mod, name, value):
            saved.append((mod, name, getattr(mod, name)))
            setattr(mod, name, value)
        try:
            for mod in (LIFE_MOD, MGR_MOD):
                _set(mod, "HOME", home)
                _set(mod, "HERMES", hermes)
                _set(mod, "STACK", stack)
            _set(LIFE_MOD, "LIFE", base / "life")
            _set(LIFE_MOD, "cfg", lambda: {
                "sandbox": True, "implementer_profile": "life",
                "implement_toolsets": ""})
            _set(TOPIC_MOD, "ROOT", topics)
            with patch.object(SB, "BWRAP", "/usr/bin/bwrap"), \
                    patch.object(SB, "_overlay_ok", return_value=True), \
                    patch.dict(os.environ, {SB.TOOLCHAIN_RO_ENV: ""}):
                life_argv = LIFE_MOD.sandboxed_cmd(
                    "life", "p", "m", attempt)
                mgr_argv = MGR_MOD._sandbox(
                    hermes / "profiles" / "manager",
                    [str(exe), "--profile", "manager", "-z", "p"])
                topic_argv = TOPIC_MOD.sandbox_cmd(
                    "A", ["/bin/true"])
                seen = []
                _set(LIFE_MOD.LIVE, "wait_session",
                     lambda argv, *a, **k: (seen.append(list(argv))
                                            or (0, "{}")))
                LIFE_MOD.agent_session("x", role="audit", model="m")
                audit_argv = seen[0]
        finally:
            for mod, name, value in reversed(saved):
                setattr(mod, name, value)
        for argv in (life_argv, mgr_argv, topic_argv, audit_argv):
            self._assert_no_full_host(argv)
            self.assertEqual(argv[0], "/usr/bin/bwrap")
        for argv in (life_argv, mgr_argv, audit_argv):
            overlays = [argv[i + 1] for i, a in enumerate(argv)
                        if a == "--tmp-overlay"]
            self.assertIn(str(stack), overlays)
            self.assertIn(str(hermes), overlays)
            tmpfs = [argv[i + 1] for i, a in enumerate(argv)
                     if a == "--tmpfs"]
            self.assertIn(str(stack / "config" / "private"), tmpfs)
        # 审计看不到实现者 profile；topic 只读账本目录 + 可写 workspace
        audit_tmpfs = [audit_argv[i + 1] for i, a in enumerate(audit_argv)
                       if a == "--tmpfs"]
        self.assertIn(str(hermes / "profiles" / "life"), audit_tmpfs)
        self.assertIn((str(topics / "A"), str(topics / "A")),
                      _mounts(topic_argv, "--ro-bind"))
        self.assertIn((str(topics / "A" / "workspace"),
                       str(topics / "A" / "workspace")),
                      _mounts(topic_argv, "--bind"))
        # pydeps 隔离：四处会话都不挂旧共享根，PIP_TARGET 各指
        # 自己的隔离目录（topic A 与 pydeps_key=A 同键）。
        shared = str(Path(os.environ["AGENT_STACK_LIFE_DIR"]) / "pydeps")
        targets = []
        for argv in (life_argv, mgr_argv, topic_argv, audit_argv):
            for flag in ("--bind", "--ro-bind", "--ro-bind-try"):
                self.assertNotIn(shared,
                                 [dst for _src, dst in _mounts(argv, flag)])
            targets.append(_setenvs(argv).get("PIP_TARGET"))
        self.assertTrue(all(targets), targets)
        self.assertEqual(len(set(targets)), 4, targets)
        self.assertEqual(targets[2],
                         str(SB.pydeps_dir(topics / "A" / "workspace", "A")))

if __name__ == "__main__":
    unittest.main(verbosity=1)
