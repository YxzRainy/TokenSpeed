# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path

from PyInstaller.utils.hooks import copy_metadata

root = Path(SPECPATH).parent
a = Analysis(
    [str(root / 'macos/service.py')],
    pathex=[str(root / 'src')],
    datas=[(str(root / 'frontend/dist'), 'frontend/dist')] + copy_metadata("keyring"),
    hiddenimports=['uvicorn.lifespan.on', 'uvicorn.protocols.http.h11_impl',
                   'uvicorn.loops.asyncio', 'anyio._backends._asyncio',
                   'keyring.backends.macOS', 'socksio'],
    excludes=['tkinter', 'pytest', 'setuptools', 'IPython'],
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name='TokenSpeedService',
          console=True, strip=False, upx=False)
collect = COLLECT(exe, a.binaries, a.datas, name='TokenSpeedService', strip=False, upx=False)
app = BUNDLE(collect, name='TokenSpeed.app', icon=None,
             bundle_identifier='io.github.yxzrainy.tokenspeed')
