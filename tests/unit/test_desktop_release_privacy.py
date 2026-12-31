#!/usr/bin/env python3
"""桌面端发布隐私、白名单与归档产物测试。

为什么单独存在：
- 打包输入曾经直接是整个 desktop/，未来出现 .env、.miora、本地配置或历史目录时，
  仅靠 ignore 正则可能漏网。这里钉住“显式 staging 白名单”。
- 发布产物可能包含 app.asar、Info.plist、二进制资源和 zip；源码扫描不能证明
  打包结果干净，因此在有本机构建产物时直接解析产物。
- 无构建产物的 CI 如实 skip 产物段，不伪造通过。

规则常量与 desktop/scripts/pack.mjs 保持同口径；检测字面量用拼接构造，避免
本测试文件自身被仓库级隐私扫描误报。
"""
from __future__ import annotations

import io
import json
import os
import plistlib
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DESKTOP = REPO / "desktop"
DIST = DESKTOP / "dist"
RELEASE = DIST / "release"

USERNAME = "shi" + "xiang"
PERSONAL_ID = "1086" + "14441"
TASK_MARKER = "e2e-split-" + "1228"
PERSONAL_DOC = "优化美化" + "桌面端"
DEV_REPO = "orca" + "/" + "make-things-easy"
TEMP_MARKER = "/private" + "/tmp"

RUNTIME_TOP_FILES = {"main.js", "preload.js", "package.json"}
RUNTIME_DIRS = {"src", "renderer"}
TRAY_TEMPLATE_2X = "trayTemplate" + "@2x.png"
RUNTIME_ASSETS = {
    "assets/icon.icns",
    "assets/icon.png",
    "assets/trayTemplate.png",
    f"assets/{TRAY_TEMPLATE_2X}",
}
SOURCE_EXTENSIONS = {".js", ".mjs", ".cjs", ".html", ".css"}
TEXT_EXTENSIONS = SOURCE_EXTENSIONS | {
    ".json", ".txt", ".md", ".strings", ".plist", ".svg",
}
FORBIDDEN_SEGMENTS = {
    ".git", ".svn", ".hg", ".env", ".miora", ".workbuddy", ".localtest",
    ".smoke", ".github", ".vscode", ".idea", "node_modules", "scripts",
    "tests", "test", "docs", "doc", "config", "examples", "example",
    "dist", "build", "release", "coverage", "topics", "life",
    "deliverables", "delivery-outbox", "transcripts", "captures", "logs",
    "runs", "state", "secrets", "private", "analysis",
}
FORBIDDEN_FILES = {
    ".env", ".env.local", ".env.production", "package-lock.json",
    "yarn.lock", "pnpm-lock.yaml", "agents.json", "hermes-profiles.json",
    "secrets.env", "stack.env", "backend-runtime.json", "settings.json",
    "state.db", "state.sqlite", "state.sqlite3",
}
FORBIDDEN_EXTENSIONS = {
    ".map", ".log", ".db", ".sqlite", ".sqlite3", ".bak", ".backup",
    ".pem", ".key", ".p12", ".pfx", ".zip", ".tar", ".gz", ".tgz",
}
PLACEHOLDER_USERS = {
    "shared", "user", "username", "you", "runner", "example", "name", "...",
}
PLACEHOLDER_EMAIL_DOMAINS = {
    "example.com", "example.org", "example.net", "example.invalid",
}
BINARY_NEEDLES = [
    USERNAME,
    PERSONAL_ID,
    TASK_MARKER,
    PERSONAL_DOC,
    ".miora",
    ".workbuddy",
    ".localtest",
    "mte-wt-",
]
SYMLINK_TARGET_NEEDLES = BINARY_NEEDLES + [TEMP_MARKER, DEV_REPO]
PATH_RESOLUTION_FILES = {
    "main.js",
    "preload.js",
    "src/api.js",
    "src/backend.js",
    "src/settings.js",
}

TEXT_RULES = [
    (
        "absolute-user-home",
        "error",
        re.compile(r"(?:/Users|C:\\Users)[/\\]([^/\\\s\"']+)", re.I),
        "home",
    ),
    ("personal-username", "error", re.compile(rf"\b{re.escape(USERNAME)}\b", re.I), None),
    (
        "personal-email",
        "error",
        re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
        "email",
    ),
    ("personal-numeric-id", "error", re.compile(rf"\b{re.escape(PERSONAL_ID)}\b"), None),
    (
        "personal-task-marker",
        "error",
        re.compile(rf"{re.escape(TASK_MARKER)}|mte-wt-", re.I),
        None,
    ),
    (
        "personal-local-marker",
        "error",
        re.compile(
            r"\.miora|\.workbuddy|\.localtest|"
            + re.escape(TEMP_MARKER),
            re.I,
        ),
        None,
    ),
    ("personal-doc-name", "error", re.compile(re.escape(PERSONAL_DOC)), None),
    (
        "dev-repo-path",
        "error",
        re.compile(re.escape(DEV_REPO), re.I),
        "dev-repo",
    ),
    ("private-key", "error", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), None),
    (
        "token-prefix",
        "error",
        re.compile(
            r"\b(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
            r"|sk-[A-Za-z0-9_-]{12,}|AKIA[0-9A-Z]{16}"
            r"|xox[baprs]-[A-Za-z0-9-]{12,})"
        ),
        None,
    ),
    (
        "secret-assignment",
        "error",
        re.compile(
            r"\b(?:api[_-]?key|secret|password|passwd|cookie|authorization)\b"
            r"\s*[:=]\s*['\"][^'\"\n]{12,}['\"]",
            re.I,
        ),
        None,
    ),
]


def posix_rel(rel: str) -> str:
    return rel.replace("\\", "/").lstrip("./").lstrip("/")


def line_number(text: str, index: int) -> int:
    return text.count("\n", 0, index) + 1


def is_placeholder_home(match: re.Match) -> bool:
    return match.group(1).lower() in PLACEHOLDER_USERS


def is_placeholder_email(match: re.Match) -> bool:
    domain = match.group(0).split("@", 1)[1].lower()
    return (
        domain in PLACEHOLDER_EMAIL_DOMAINS
        or domain.endswith(".example.com")
        or domain.endswith(".example.invalid")
    )


def scan_text(rel: str, text: str) -> list[dict]:
    findings: list[dict] = []
    seen: set[tuple[str, int, str]] = set()

    for rule_id, severity, pattern, kind in TEXT_RULES:
        for match in pattern.finditer(text):
            if kind == "home" and is_placeholder_home(match):
                continue
            if kind == "email" and is_placeholder_email(match):
                continue

            actual_severity = severity
            if rule_id == "dev-repo-path":
                line_start = text.rfind("\n", 0, match.start()) + 1
                line_end = text.find("\n", match.end())
                line_text = text[line_start:line_end if line_end != -1 else len(text)]
                # 用户可见的目录选择示例不是仓库自动探测回退；路径代码中的
                # 同名字符串仍由 path-resolution 测试按硬错误处理。
                if re.search(r"例如|example|choose|select", line_text, re.I):
                    actual_severity = "warning"

            line = line_number(text, match.start())
            key = (rule_id, line, actual_severity)
            if key in seen:
                continue
            seen.add(key)
            findings.append({
                "file": rel,
                "line": line,
                "rule": rule_id,
                "severity": actual_severity,
            })
    return findings


def forbidden_path(rel: str) -> str | None:
    normalized = posix_rel(rel)
    parts = normalized.split("/")
    for part in parts:
        lower = part.lower()
        if lower in FORBIDDEN_SEGMENTS:
            return f"禁止目录/路径段：{part}"
        if lower.startswith(".") and lower != ".lproj":
            return f"隐藏路径：{part}"
    base = parts[-1].lower() if parts else ""
    if base in FORBIDDEN_FILES:
        return f"禁止文件：{base}"
    if Path(base).suffix.lower() in FORBIDDEN_EXTENSIONS:
        return f"禁止扩展名：{base}"
    return None


def is_allowed_asar_path(rel: str) -> bool:
    normalized = posix_rel(rel)
    if normalized in RUNTIME_TOP_FILES or normalized in RUNTIME_ASSETS:
        return True
    if normalized.startswith("src/") or normalized.startswith("renderer/"):
        base = Path(normalized).name
        return (
            not base.startswith(".")
            and not base.endswith(".map")
            and Path(base).suffix.lower() in SOURCE_EXTENSIONS
        )
    return False


def is_allowed_bundle_path(rel: str) -> bool:
    if rel in {"Contents", "Contents/Info.plist", "Contents/PkgInfo"}:
        return True
    if rel == "Contents/_CodeSignature" or rel.startswith("Contents/_CodeSignature/"):
        return True
    if rel == "Contents/MacOS" or rel.startswith("Contents/MacOS/"):
        return True
    if rel == "Contents/Frameworks" or rel.startswith("Contents/Frameworks/"):
        return True
    if rel == "Contents/PlugIns" or rel.startswith("Contents/PlugIns/"):
        return True
    if rel == "Contents/Resources" or rel.startswith("Contents/Resources/"):
        rest = "" if rel == "Contents/Resources" else rel[len("Contents/Resources/"):]
        if rest in {"", "app.asar", "icon.icns", "electron.icns"}:
            return True
        if rest.startswith("app.asar.unpacked/"):
            return True
        if re.match(r"^[^/]+\.lproj(?:/|$)", rest, re.I):
            return True
        if re.match(
            r"^(?:icudtl\.dat|resources\.pak|chrome_[^/]+\.pak|[^/]+\.pak|"
            r"[^/]+\.bin|snapshot_blob\.bin|v8_context_snapshot\.bin)$",
            rest,
            re.I,
        ):
            return True
    return False


def parse_asar(data: bytes) -> list[dict]:
    if len(data) < 16:
        raise ValueError("ASAR 文件过短")
    header_size = struct.unpack("<I", data[4:8])[0]
    header_buf = data[8:8 + header_size]
    json_length = struct.unpack("<I", header_buf[4:8])[0]
    header = json.loads(header_buf[8:8 + json_length].decode("utf-8"))
    data_start = 8 + header_size

    entries: list[dict] = []

    def walk(node: dict, prefix: str) -> None:
        for name, child in (node.get("files") or {}).items():
            rel = f"{prefix}/{name}" if prefix else f"/{name}"
            if child.get("files"):
                walk(child, rel)
            else:
                entries.append({
                    "path": rel,
                    "size": int(child.get("size") or 0),
                    "offset": child.get("offset"),
                    "unpacked": bool(child.get("unpacked")),
                    "link": child.get("link"),
                })

    walk(header, "")
    for entry in entries:
        offset = entry["offset"]
        if offset is None:
            entry["content"] = b""
        else:
            start = data_start + int(offset)
            entry["content"] = data[start:start + entry["size"]]
    return entries


def scan_binary_bytes(rel: str, data: bytes) -> list[dict]:
    lowered = data.lower()
    findings = []
    for needle in BINARY_NEEDLES:
        if needle.lower().encode("utf-8") in lowered:
            findings.append({
                "file": rel,
                "line": 0,
                "rule": "binary-personal-marker",
                "severity": "error",
            })
    return findings


def scan_asar_bytes(label: str, data: bytes) -> list[dict]:
    findings: list[dict] = []
    for entry in parse_asar(data):
        rel = posix_rel(entry["path"])
        forbidden = forbidden_path(rel)
        if forbidden:
            findings.append({"file": f"{label}:{rel}", "line": 0,
                             "rule": "forbidden-path", "severity": "error"})
        if not is_allowed_asar_path(rel):
            findings.append({"file": f"{label}:{rel}", "line": 0,
                             "rule": "asar-whitelist", "severity": "error"})
        if entry["unpacked"] or entry["link"]:
            findings.append({"file": f"{label}:{rel}", "line": 0,
                             "rule": "asar-self-contained", "severity": "error"})

        content = entry.get("content", b"")
        ext = Path(rel).suffix.lower()
        if ext in TEXT_EXTENSIONS or (len(content) <= 2_000_000 and b"\0" not in content):
            findings.extend(scan_text(f"{label}:{rel}", content.decode("utf-8", "replace")))
        else:
            findings.extend(scan_binary_bytes(f"{label}:{rel}", content))
    return findings


def collect_plist_strings(value, output: list[str] | None = None) -> list[str]:
    if output is None:
        output = []
    if isinstance(value, str):
        output.append(value)
    elif isinstance(value, list):
        for item in value:
            collect_plist_strings(item, output)
    elif isinstance(value, dict):
        for item in value.values():
            collect_plist_strings(item, output)
    return output


def is_absolute_symlink_target(target: str) -> bool:
    return bool(target) and (
        os.path.isabs(target)
        or re.match(r"^[a-z]:[\\/]", target, re.I) is not None
    )


def scan_symlink_target(rel: str, target: str) -> list[dict]:
    findings: list[dict] = []
    if is_absolute_symlink_target(target):
        findings.append({
            "file": rel,
            "line": 0,
            "rule": "absolute-symlink-target",
            "severity": "error",
            "message": "符号链接指向构建机绝对路径",
        })

    lowered = target.lower()
    for needle in SYMLINK_TARGET_NEEDLES:
        if needle.lower() in lowered:
            findings.append({
                "file": rel,
                "line": 0,
                "rule": "personal-symlink-target",
                "severity": "error",
                "message": "符号链接目标包含个人路径/任务标记",
            })
            break
    return findings


def scan_app_bundle(app: Path) -> list[dict]:
    findings: list[dict] = []
    for root, dirs, files in os.walk(app):
        # 先检查目录型符号链接；os.walk 不会递归进入它们，但链接字符串本身必须审计。
        for name in dirs:
            link_path = Path(root) / name
            if link_path.is_symlink():
                rel = link_path.relative_to(app).as_posix()
                try:
                    target = os.readlink(link_path)
                except OSError as exc:
                    findings.append({
                        "file": rel,
                        "line": 0,
                        "rule": "unreadable-symlink",
                        "severity": "error",
                        "message": str(exc),
                    })
                else:
                    findings.extend(scan_symlink_target(rel, target))

        # 不跟随符号链接目录；Electron Framework 的 Current 链接只做清单检查。
        dirs[:] = [d for d in dirs if not (Path(root) / d).is_symlink()]
        for name in files:
            path = Path(root) / name
            rel = path.relative_to(app).as_posix()

            if path.is_symlink():
                try:
                    target = os.readlink(path)
                except OSError as exc:
                    findings.append({
                        "file": rel,
                        "line": 0,
                        "rule": "unreadable-symlink",
                        "severity": "error",
                        "message": str(exc),
                    })
                else:
                    link_findings = scan_symlink_target(rel, target)
                    findings.extend(link_findings)
                    if hard_findings(link_findings):
                        continue

            forbidden = forbidden_path(rel)
            if forbidden:
                findings.append({"file": rel, "line": 0,
                                 "rule": "forbidden-path", "severity": "error",
                                 "message": forbidden})
            if not is_allowed_bundle_path(rel):
                findings.append({"file": rel, "line": 0,
                                 "rule": "bundle-whitelist", "severity": "error"})

            try:
                data = path.read_bytes()
            except OSError:
                continue

            if rel == "Contents/Info.plist":
                try:
                    plist = plistlib.loads(data)
                    for value in collect_plist_strings(plist):
                        findings.extend(scan_text(rel, value))
                except Exception as exc:  # noqa: BLE001 - 产物损坏应变成失败
                    findings.append({"file": rel, "line": 0,
                                     "rule": "invalid-plist", "severity": "error",
                                     "message": str(exc)})
                continue

            if rel == "Contents/Resources/app.asar":
                findings.extend(scan_asar_bytes(rel, data))
                continue

            ext = Path(rel).suffix.lower()
            if ext in TEXT_EXTENSIONS or (len(data) <= 2_000_000 and b"\0" not in data):
                findings.extend(scan_text(rel, data.decode("utf-8", "replace")))
            else:
                findings.extend(scan_binary_bytes(rel, data))
    return findings


def runtime_files() -> list[Path]:
    files = [DESKTOP / name for name in RUNTIME_TOP_FILES]
    for directory in RUNTIME_DIRS:
        base = DESKTOP / directory
        for path in sorted(base.rglob("*")):
            if path.is_file() and not path.name.startswith("."):
                files.append(path)
    for asset in RUNTIME_ASSETS:
        path = DESKTOP / asset
        # icon.icns 是打包时生成的 gitignored 产物；干净 checkout/CI 中不存在，按实际存在文件扫描。
        if path.is_file():
            files.append(path)
    return files


def hard_findings(findings: list[dict]) -> list[dict]:
    return [item for item in findings if item.get("severity") == "error"]


class DesktopReleasePrivacyTests(unittest.TestCase):
    def test_runtime_source_has_no_hard_personal_or_secret_hits(self) -> None:
        all_findings: list[dict] = []
        for path in runtime_files():
            rel = path.relative_to(DESKTOP).as_posix()
            if path.suffix.lower() in TEXT_EXTENSIONS:
                text = path.read_text(encoding="utf-8")
                all_findings.extend(scan_text(rel, text))
            else:
                all_findings.extend(scan_binary_bytes(rel, path.read_bytes()))

        errors = hard_findings(all_findings)
        self.assertEqual(errors, [], f"运行期源码/资源存在硬隐私命中：{errors}")

    def test_dev_repo_path_is_only_ui_example_not_discovery_fallback(self) -> None:
        path_code_findings: list[dict] = []
        ui_hints: list[dict] = []

        for path in runtime_files():
            rel = path.relative_to(DESKTOP).as_posix()
            if path.suffix.lower() not in TEXT_EXTENSIONS:
                continue
            text = path.read_text(encoding="utf-8")
            for finding in scan_text(rel, text):
                if finding["rule"] != "dev-repo-path":
                    continue
                if rel in PATH_RESOLUTION_FILES:
                    path_code_findings.append(finding)
                elif finding["severity"] == "warning":
                    ui_hints.append(finding)
                else:
                    path_code_findings.append(finding)

        self.assertEqual(
            path_code_findings,
            [],
            "打包后的路径探测/进程参数不应包含开发仓库本地路径："
            f"{path_code_findings}",
        )
        # UI 帮助文案允许作为显式校准后的 warning；若运行期 agent 改成真实回退，
        # 上面的 path-resolution 断言会变红。
        for hint in ui_hints:
            self.assertEqual(hint["severity"], "warning")

    def test_packager_uses_explicit_whitelist_and_not_desktop_input(self) -> None:
        pack = (DESKTOP / "scripts" / "pack.mjs").read_text(encoding="utf-8")

        for token in (
            "RUNTIME_TOP_FILES",
            "RUNTIME_DIRS",
            "RUNTIME_ASSETS",
            "prepareStaging",
            "scanAppBundle",
            "inspectSymlinkEntry",
            "readlinkSync",
            "lstatSync",
            "absolute-symlink-target",
            "createReleaseArchives",
            "--archive",
            "--release",
            "electronVersion",
        ):
            self.assertIn(token, pack, f"pack.mjs 缺少发布能力：{token}")

        self.assertRegex(pack, r"dir:\s*staging\.dir")
        self.assertNotRegex(pack, r"dir:\s*ROOT\b", "不能再把整个 desktop/ 作为 packager input")
        self.assertIn("ignore: []", pack)
        self.assertRegex(
            pack,
            r"run\('ditto',\s*\[app,\s*dmgApp\]",
            "DMG staging 必须用 ditto 保留符号链接，不能用 cpSync 解析成绝对路径",
        )
        self.assertNotRegex(
            pack,
            r"fs\.cpSync\(\s*app\s*,\s*path\.join\(dmgRoot",
            "DMG staging 不能使用会改写符号链接的 fs.cpSync",
        )
        self.assertRegex(
            pack,
            r"const dmgApp[\s\S]{0,240}?await verifyApp\(dmgApp\)",
            "DMG 生成前必须校验 staging app 的签名和隐私扫描",
        )
        self.assertRegex(
            pack,
            r"async function verifyArchiveContents[\s\S]{0,2500}?await verifyApp\(app\)",
            "zip/DMG 回读必须独立执行 verifyApp（含 strict codesign）",
        )
        self.assertRegex(
            pack,
            r"hdiutil', \['detach', mounted\]",
            "DMG 回读结束必须卸载挂载点",
        )

        package_block = re.search(
            r"const runtimePackage = \{(.*?)\};", pack, re.S
        )
        self.assertIsNotNone(package_block, "缺少精简运行期 package.json 生成逻辑")
        block = package_block.group(1)
        for forbidden in ("scripts:", "devDependencies:", "repository:", "bugs:", "homepage:"):
            self.assertNotIn(forbidden, block, f"精简 package.json 不应包含 {forbidden}")

    def test_desktop_package_metadata_is_release_safe(self) -> None:
        package = json.loads((DESKTOP / "package.json").read_text(encoding="utf-8"))
        self.assertEqual(package["name"], "mte-desktop")
        self.assertEqual(package["productName"], "Make Things Easy")
        self.assertEqual(package["version"], "6.88.0")
        self.assertEqual(package["main"], "main.js")
        self.assertIn("pack:release", package["scripts"])
        self.assertIn("--archive", package["scripts"]["pack:release"])

        findings = scan_text(
            "package.json",
            (DESKTOP / "package.json").read_text(encoding="utf-8"),
        )
        self.assertEqual(hard_findings(findings), [])

    def test_release_zip_manifest_and_asar_are_clean(self) -> None:
        zips = sorted(RELEASE.glob("*.zip")) if RELEASE.exists() else []
        if os.environ.get("MTE_TEST_RELEASE_ZIP"):
            zips = [Path(os.environ["MTE_TEST_RELEASE_ZIP"])]

        if not zips:
            self.skipTest("本机没有发布 zip；CI 未构建桌面归档时如实跳过")

        for zip_path in zips:
            with zipfile.ZipFile(zip_path) as archive:
                names = archive.namelist()
                self.assertTrue(names, f"{zip_path} 是空 zip")
                top_levels = {name.split("/", 1)[0] for name in names}
                self.assertEqual(
                    top_levels,
                    {"Make Things Easy.app"},
                    f"zip 顶层只能是应用包：{sorted(top_levels)}",
                )
                self.assertFalse(
                    any("__MACOSX" in name or "/._" in name for name in names),
                    "zip 包含 macOS 资源叉/元数据目录",
                )

                asar_name = "Make Things Easy.app/Contents/Resources/app.asar"
                self.assertIn(asar_name, names)
                findings = scan_asar_bytes(
                    asar_name, archive.read(asar_name)
                )
                self.assertEqual(
                    hard_findings(findings),
                    [],
                    f"发布 zip 内 asar 有硬命中：{hard_findings(findings)[:5]}",
                )

    def test_symlink_target_rules_allow_relative_and_reject_build_paths(self) -> None:
        relative = scan_symlink_target(
            "Contents/Frameworks/Electron Framework.framework/Versions/Current",
            "A",
        )
        self.assertEqual(hard_findings(relative), [])

        absolute = scan_symlink_target(
            "Contents/Frameworks/Electron Framework.framework/Versions/Current",
            f"/Users/{USERNAME}/orca/make-things-easy/desktop/dist/Electron.app",
        )
        self.assertEqual(
            [item["rule"] for item in hard_findings(absolute)],
            ["absolute-symlink-target", "personal-symlink-target"],
        )

        windows = scan_symlink_target(
            "Contents/Frameworks/Helper.app/Contents/MacOS/Helper",
            r"C:\Users\runner\build\Electron.app",
        )
        self.assertEqual(
            [item["rule"] for item in hard_findings(windows)],
            ["absolute-symlink-target"],
        )

    def test_release_dmg_mount_symlinks_and_codesign_when_present(self) -> None:
        if sys.platform != "darwin":
            self.skipTest("DMG 挂载与 codesign 实跑仅支持 macOS")

        dmgs = sorted(RELEASE.glob("*.dmg")) if RELEASE.exists() else []
        env_dmg = os.environ.get("MTE_TEST_RELEASE_DMG", "").strip()
        if env_dmg:
            dmgs = [Path(env_dmg)]
        if not dmgs:
            self.skipTest("本机没有发布 DMG；CI 未构建桌面归档时如实跳过")

        for dmg_path in dmgs:
            with self.subTest(dmg=str(dmg_path)):
                mount_point = Path(tempfile.mkdtemp(prefix="mte-dmg-test-"))
                attached = False
                try:
                    attach = subprocess.run(
                        [
                            "hdiutil", "attach", "-nobrowse", "-readonly",
                            "-mountpoint", str(mount_point), str(dmg_path),
                        ],
                        capture_output=True,
                        text=True,
                        timeout=180,
                        check=False,
                    )
                    if attach.returncode != 0:
                        self.fail(
                            "DMG 挂载失败："
                            f"{attach.stderr.strip() or attach.stdout.strip()}"
                        )
                    attached = True

                    app = mount_point / "Make Things Easy.app"
                    self.assertTrue(
                        (app / "Contents" / "Info.plist").exists(),
                        f"DMG 内缺少应用包：{app}",
                    )

                    symlink_count = 0
                    link_errors: list[dict] = []
                    for root, dirs, files in os.walk(app):
                        for name in [*dirs, *files]:
                            link_path = Path(root) / name
                            if not link_path.is_symlink():
                                continue
                            symlink_count += 1
                            rel = link_path.relative_to(app).as_posix()
                            target = os.readlink(link_path)
                            link_errors.extend(
                                hard_findings(scan_symlink_target(rel, target))
                            )

                    self.assertGreater(symlink_count, 0, "DMG 中没有检查到符号链接")
                    self.assertEqual(
                        link_errors,
                        [],
                        f"DMG 存在绝对/个人化符号链接：{link_errors[:10]}",
                    )

                    bundle_errors = hard_findings(scan_app_bundle(app))
                    self.assertEqual(
                        bundle_errors,
                        [],
                        f"DMG 挂载应用隐私/白名单扫描失败：{bundle_errors[:10]}",
                    )

                    codesign = subprocess.run(
                        [
                            "codesign", "--verify", "--deep", "--strict",
                            "--verbose=2", str(app),
                        ],
                        capture_output=True,
                        text=True,
                        timeout=180,
                        check=False,
                    )
                    self.assertEqual(
                        codesign.returncode,
                        0,
                        "DMG 挂载应用 codesign strict 校验失败："
                        f"{codesign.stderr.strip() or codesign.stdout.strip()}",
                    )
                finally:
                    if attached:
                        detach = subprocess.run(
                            ["hdiutil", "detach", str(mount_point)],
                            capture_output=True,
                            text=True,
                            timeout=60,
                            check=False,
                        )
                        if detach.returncode == 0:
                            shutil.rmtree(mount_point, ignore_errors=True)

    def test_built_app_bundle_is_clean_when_present(self) -> None:
        apps: list[Path] = []
        env_app = os.environ.get("MTE_TEST_APP", "").strip()
        if env_app:
            candidate = Path(env_app)
            if candidate.exists():
                apps.append(candidate)

        if DIST.exists():
            apps.extend(
                path for path in DIST.glob("*/*.app")
                if path.is_dir() and (path / "Contents" / "Info.plist").exists()
            )

        if not apps:
            self.skipTest("本机没有已构建 .app；CI 未构建桌面产物时如实跳过")

        for app in apps:
            findings = scan_app_bundle(app)
            errors = hard_findings(findings)
            self.assertEqual(
                errors,
                [],
                f"构建产物 {app} 存在隐私/白名单硬命中：{errors[:10]}",
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
