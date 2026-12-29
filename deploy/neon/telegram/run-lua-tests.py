#!/usr/bin/env python3
"""Run mocked Lua tests with existing project build artifacts. No downloads or installation."""
import argparse
import importlib.util
import os
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("telegram_offline_build", ROOT / "build.py")
build = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(build)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--deps", type=Path, default=build.REPO / "jarvis/target/debug/deps")
    args = parser.parse_args()
    mlua = next(args.deps.glob("libmlua-*.rlib"), None)
    serde = next(args.deps.glob("libserde_json-*.rlib"), None)
    lua = next(args.deps.parent.glob("build/mlua-sys-*/out/lib/liblua5.4.a"), None)
    if not all((mlua, serde, lua)):
        raise SystemExit("Existing host mlua/Lua 5.4 test artifacts are required. No dependencies were installed.")
    files, _ = build.materialize()
    with tempfile.TemporaryDirectory(prefix="neon-telegram-test-") as temporary:
        directory = Path(temporary)
        for name, raw in files.items():
            (directory / name).write_bytes(raw)
        executable = directory / "tests"
        subprocess.run(["rustc", "--edition", "2024", "--test", str(ROOT / "tests.rs"),
                        "--extern", "mlua=" + str(mlua), "--extern", "serde_json=" + str(serde),
                        "-L", "dependency=" + str(args.deps), "-L", "native=" + str(lua.parent),
                        "-o", str(executable)], check=True)
        environment = dict(os.environ, NEON_TELEGRAM_BASE=str(build.REPO / "jarvis/core/src/plugins/testdata/telegram"),
                           NEON_TELEGRAM_CANDIDATE=str(directory))
        subprocess.run([str(executable)], env=environment, check=True)


if __name__ == "__main__":
    main()
