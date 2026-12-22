#!/usr/bin/env python3
"""Build the frontend, zip the probe for Decky's "Install Plugin from ZIP File", and check the zip."""

import json
import os
import subprocess
import sys
import zipfile

PROBE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LICENSE = os.path.join(os.path.dirname(PROBE), "LICENSE")
FOLDER = "shrinkray-probe"
FILES = {
    "dist/index.js": os.path.join(PROBE, "dist", "index.js"),
    "main.py": os.path.join(PROBE, "main.py"),
    "py_modules/probe_core.py": os.path.join(PROBE, "py_modules", "probe_core.py"),
    "plugin.json": os.path.join(PROBE, "plugin.json"),
    "package.json": os.path.join(PROBE, "package.json"),
    "LICENSE": LICENSE,
}


def main():
    subprocess.run(["npx", "--yes", "pnpm@9", "install", "--frozen-lockfile"], cwd=PROBE, check=True)
    subprocess.run(["npx", "--yes", "pnpm@9", "run", "build"], cwd=PROBE, check=True)

    with open(os.path.join(PROBE, "package.json"), encoding="utf-8") as f:
        version = json.load(f)["version"]
    os.makedirs(os.path.join(PROBE, "out"), exist_ok=True)
    target = os.path.join(PROBE, "out", "%s-v%s.zip" % (FOLDER, version))
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, source in FILES.items():
            archive.write(source, "%s/%s" % (FOLDER, name))

    with zipfile.ZipFile(target) as archive:
        if archive.testzip() is not None:
            sys.exit("The zip is damaged.")
        expected = {"%s/%s" % (FOLDER, name): source for name, source in FILES.items()}
        if sorted(archive.namelist()) != sorted(expected):
            sys.exit("Unexpected files in the zip: %s" % archive.namelist())
        for name, source in expected.items():
            with open(source, "rb") as f:
                if archive.read(name) != f.read() or not archive.getinfo(name).file_size:
                    sys.exit("Wrong or empty file in the zip: %s" % name)
        for info in archive.infolist():
            print("%8d  %s" % (info.file_size, info.filename))
    print("OK: %s" % target)


if __name__ == "__main__":
    main()
