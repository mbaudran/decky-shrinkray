#!/usr/bin/env python3
"""Build the interface and zip the plugin for Decky's "Install Plugin from ZIP File".

The zip holds one folder with exactly the files that git knows and the plugin needs,
and is checked afterwards: the same commit gives the same list of files.
"""

import json
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FOLDER = "decky-shrinkray"
SINGLE = ["main.py", "plugin.json", "package.json", "LICENSE", "README.md"]
BUILT = "dist/index.js"


def plugin_files() -> list:
    tracked = subprocess.run(
        ["git", "ls-files", "py_modules"],
        cwd=ROOT, check=True, capture_output=True, text=True,
    ).stdout.splitlines()
    return sorted([*SINGLE, BUILT, *tracked])


def main() -> None:
    for command in (["install", "--frozen-lockfile"], ["run", "build"]):
        subprocess.run(["npx", "--yes", "pnpm@9", *command], cwd=ROOT, check=True)
    names = plugin_files()
    version = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))["version"]
    target = ROOT / "out" / f"{FOLDER}-v{version}.zip"
    target.parent.mkdir(exist_ok=True)
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in names:
            archive.write(ROOT / name, f"{FOLDER}/{name}")

    with zipfile.ZipFile(target) as archive:
        if archive.testzip() is not None:
            sys.exit("The zip is damaged.")
        if archive.namelist() != [f"{FOLDER}/{name}" for name in names]:
            sys.exit("The zip has other files than it should.")
        for name in names:
            if archive.read(f"{FOLDER}/{name}") != (ROOT / name).read_bytes():
                sys.exit(f"Wrong file in the zip: {name}")
    print(f"OK: {len(names)} files, {target.stat().st_size} bytes: {target}")


if __name__ == "__main__":
    main()
