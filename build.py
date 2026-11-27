#!/usr/bin/env python3
"""Build a standalone app with PyInstaller (no Python needed to run the result).

    python3 -m pip install -r requirements.txt pyinstaller
    python3 build.py

macOS  -> dist/Ruckus CLI Runner.app
Windows -> dist/Ruckus CLI Runner.exe
Build on each OS for that OS (PyInstaller does not cross-compile).
"""
import sys
from pathlib import Path

import PyInstaller.__main__

HERE = Path(__file__).resolve().parent
NAME = "Ruckus CLI Runner"

args = [
    str(HERE / "ruckus_cli_runner.py"),
    "--name", NAME,
    "--windowed",            # GUI app, no console window
    "--noconfirm",
    "--clean",
    "--distpath", str(HERE / "dist"),
    "--workpath", str(HERE / "build"),
    "--specpath", str(HERE / "build"),
]
if sys.platform == "darwin":
    args += ["--osx-bundle-identifier", "io.github.ruckus-sw-ap-cli-tool"]
elif sys.platform.startswith("win"):
    args += ["--onefile"]    # a single portable .exe

PyInstaller.__main__.run(args)
print(f"\nDone. Output is in {HERE / 'dist'}")
