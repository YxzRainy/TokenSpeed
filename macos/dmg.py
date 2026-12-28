"""Finder layout for dmgbuild. Paths are passed by scripts/build-macos.sh."""

from pathlib import Path

work = Path(defines["work"])  # noqa: F821 - supplied by dmgbuild
format = "UDZO"
files = [str(work / "dist/TokenSpeed.app")]
symlinks = {"Applications": "/Applications"}
icon = str(work / "TokenSpeed.icns")
background = str(work / "background.png")
window_rect = ((200, 220), (640, 352))
icon_locations = {"TokenSpeed.app": (160, 200), "Applications": (480, 200)}
icon_size = 112
text_size = 14
default_view = "icon-view"
show_toolbar = False
show_sidebar = False
show_status_bar = False
