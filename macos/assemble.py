"""Finish the app layout and collect notices from the exact build environment."""

import json
import plistlib
import shutil
import sys
import sysconfig
import tomllib
from importlib import metadata
from pathlib import Path

root = Path(__file__).resolve().parents[1]
work = Path(sys.argv[1]).resolve()
contents = work / "dist/TokenSpeed.app/Contents"
resources = contents / "Resources"
version = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
assert metadata.version("tokenspeed") == version
shutil.copy2(work / "TokenSpeed", contents / "MacOS/TokenSpeed")
info_file = contents / "Info.plist"
info = plistlib.loads(info_file.read_bytes())
shutil.copyfile(work / "TokenSpeed.icns", resources / info["CFBundleIconFile"])
info.pop("LSBackgroundOnly", None)
info.update(
    CFBundleExecutable="TokenSpeed",
    CFBundleName="TokenSpeed",
    CFBundleDisplayName="TokenSpeed",
    CFBundleDevelopmentRegion="zh_CN",
    CFBundleShortVersionString=version,
    CFBundleVersion=version,
    LSMinimumSystemVersion="13.0",
    LSApplicationCategoryType="public.app-category.developer-tools",
    NSHighResolutionCapable=True,
    NSAppTransportSecurity={"NSAllowsLocalNetworking": True},
    NSHumanReadableCopyright="© 2026 TokenSpeed contributors · MIT",
)
info_file.write_bytes(plistlib.dumps(info))
shutil.copyfile(root / "LICENSE", resources / "LICENSE.txt")
licenses = [("CPython " + sys.version.split()[0], Path(sysconfig.get_path("stdlib")) / "LICENSE.txt")]
for dist in sorted(metadata.distributions(), key=lambda item: item.name):
    if dist.name.lower() == "tokenspeed":
        continue
    for entry in dist.files or ():
        if entry.name.upper().startswith(("LICENSE", "NOTICE", "COPYING")) and (
            ".dist-info/" in str(entry) or entry.name == "LICENSE"
        ):
            licenses.append((f"{dist.name} {dist.version}", dist.locate_file(entry)))
for package in ["react", "react-dom", "scheduler", "lucide-react"]:
    folder = root / "frontend/node_modules" / package
    release = json.loads((folder / "package.json").read_text())["version"]
    licenses.append((f"{package} {release}", folder / "LICENSE"))
with (resources / "ThirdPartyNotices.txt").open("w", encoding="utf-8") as out:
    for heading, path in licenses:
        out.write(heading + "\n" + "-" * len(heading) + "\n")
        out.write(path.read_text(encoding="utf-8").strip() + "\n\n")
print(f"TokenSpeed {version} · {len(licenses)} license notices")
