"""Read installed client versions without reading configuration or credentials."""

import os
import plistlib
import shutil
import subprocess
import sys
from functools import lru_cache
from pathlib import Path


def client_path() -> str:
    """Keep user PATH precedence and find CLI launchers and their runtimes under launchd."""
    path = os.environ.get("PATH") or os.defpath
    if sys.platform != "darwin":
        return path
    directories = [
        *path.split(os.pathsep),
        str(Path.home() / ".npm-global" / "bin"),
        str(Path.home() / ".local" / "bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
    ]
    return os.pathsep.join(dict.fromkeys(directories))


@lru_cache(maxsize=1)
def installed_clients() -> list[dict]:
    result = []
    path = client_path()
    for name in ("codex", "claude"):
        executable = shutil.which(name, path=path)
        version = None
        if executable:
            try:
                command = subprocess.run(
                    [executable, "--version"],
                    env={**os.environ, "PATH": path},
                    capture_output=True,
                    text=True,
                    timeout=3,
                    check=False,
                )
                version = (
                    command.stdout.strip().splitlines()[0][:100] if command.stdout.strip() else None
                )
            except (OSError, subprocess.TimeoutExpired):
                pass
        result.append(
            {
                "client": name,
                "surface": "cli",
                "installed": bool(executable),
                "version": version,
                "capability_status": "以收到的实际事件为准",
            }
        )
    for name, bundle in (
        ("codex", "Codex.app"),
        ("codex", "ChatGPT.app"),
        ("claude", "Claude.app"),
    ):
        for directory in (Path("/Applications"), Path.home() / "Applications"):
            path = directory / bundle / "Contents" / "Info.plist"
            if not path.is_file():
                continue
            try:
                metadata = plistlib.loads(path.read_bytes())
                result.append(
                    {
                        "client": name,
                        "surface": "desktop",
                        "installed": True,
                        "version": str(metadata.get("CFBundleShortVersionString", "未知")),
                        "capability_status": "待遥测验证",
                    }
                )
            except (OSError, plistlib.InvalidFileException):
                pass
    return result
