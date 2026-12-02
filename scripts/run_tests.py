#!/usr/bin/env python3
"""Run each regression script against its own temporary copy of the public files."""
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from package_template import ROOT, release_files


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tests", nargs="*", help="Test filenames; default is the complete suite")
    parser.add_argument("--exclude", action="append", default=[], help="Skip a test filename")
    args = parser.parse_args()
    files = release_files(ROOT)
    available = {Path(name).name for name in files
                 if name.startswith("tests/test_") and name.endswith(".py")}
    tests = args.tests or sorted(available)
    for name in [*tests, *args.exclude]:
        if name not in available:
            parser.error(f"Unknown test: {name}")
    tests = [name for name in tests if name not in args.exclude]
    failed = []
    for name in tests:
        with tempfile.TemporaryDirectory(prefix="agentmemory-test-") as tmp:
            work = Path(tmp) / "source"
            home = Path(tmp) / "home"
            home.mkdir()
            for rel in files:
                dst = work / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ROOT / rel, dst)
            env = os.environ.copy()
            env.update(HOME=str(home), USERPROFILE=str(home), PYTHONUTF8="1",
                       AGENTMEMORY_DAEMON_URL="http://127.0.0.1:1/memory",
                       GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
            env.pop("DEEPSEEK_API_KEY", None)
            print(f"===== {name} =====", flush=True)
            result = subprocess.run([sys.executable, str(work / "tests" / name)],
                                    cwd=work, env=env)
            if result.returncode:
                failed.append(name)
    print(f"{len(tests) - len(failed)}/{len(tests)} test scripts passed", flush=True)
    if failed:
        print("Failed: " + ", ".join(failed), file=sys.stderr)
    return int(bool(failed))


if __name__ == "__main__":
    sys.exit(main())
