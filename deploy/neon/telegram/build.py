#!/usr/bin/env python3
"""Offline exact patch replay and deterministic ZIP. No signing, network or device operations."""
import argparse
import hashlib
import io
import json
from pathlib import Path
import re
import zipfile

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parents[2]
FILES = ("plugin.json", "main.lua")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def apply_patch(base, patch):
    """Apply this two-file unified patch with exact context and no fuzz."""
    lines = patch.decode("utf-8").splitlines(keepends=True)
    result = {}
    cursor = 0
    while cursor < len(lines):
        require(lines[cursor].startswith("--- a/"), "Unexpected patch header")
        name = lines[cursor][6:].rstrip("\r\n")
        require(name in FILES and name not in result, "Unexpected patch path")
        require(cursor + 1 < len(lines) and lines[cursor + 1].rstrip("\r\n") == "+++ b/" + name,
                "Patch paths differ")
        cursor += 2
        original = base[name].decode("utf-8").splitlines(keepends=True)
        position = 0
        output = []
        while cursor < len(lines) and not lines[cursor].startswith("--- a/"):
            match = re.fullmatch(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@[^\n]*\n?", lines[cursor])
            require(match is not None, "Invalid patch hunk")
            start = int(match[1]) - 1
            old_count = int(match[2] or 1)
            new_count = int(match[4] or 1)
            require(position <= start <= len(original), "Patch hunk is out of order")
            output.extend(original[position:start])
            position = start
            consumed = produced = 0
            cursor += 1
            while cursor < len(lines) and lines[cursor][:1] in (" ", "-", "+") and not lines[cursor].startswith("--- a/"):
                line = lines[cursor]
                if line[0] in " -":
                    require(position < len(original) and original[position] == line[1:], "Patch context changed")
                    position += 1
                    consumed += 1
                if line[0] in " +":
                    output.append(line[1:])
                    produced += 1
                cursor += 1
            require(consumed == old_count and produced == new_count, "Patch hunk size differs")
        output.extend(original[position:])
        result[name] = "".join(output).encode("utf-8")
    require(set(result) == set(FILES), "Patch must cover both code files")
    return result


def materialize(base_directory=None, official_zip=None):
    expected = json.loads((ROOT / "expected.json").read_bytes())
    if official_zip is not None:
        raw = Path(official_zip).read_bytes()
        require(sha(raw) == expected["base_archive_sha256"], "Official ZIP digest differs")
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            require(set(archive.namelist()) == set(FILES), "Unexpected official ZIP members")
            base = {name: archive.read(name) for name in FILES}
    else:
        directory = Path(base_directory) if base_directory else REPO / "jarvis/core/src/plugins/testdata/telegram"
        base = {name: (directory / name).read_bytes() for name in FILES}
    require({name: sha(data) for name, data in base.items()} == expected["base_files"], "Base fixture digest differs")
    patch = (ROOT / "telegram-1.1.0-neon.1.patch").read_bytes()
    require(sha(patch) == expected["patch_sha256"], "Patch digest differs")
    files = apply_patch(base, patch)
    require({name: sha(data) for name, data in files.items()} == expected["output_files"], "Patched code digest differs")
    manifest = json.loads(files["plugin.json"])
    require(manifest["id"] == "telegram" and manifest["version"] == expected["version"]
            and manifest["kind"] == "lua" and manifest["api"] == 1 and manifest["main"] == "main.lua"
            and manifest["provides"] == ["tools"] and manifest["network_allow"] == ["api.telegram.org"]
            and manifest["category"] == "assistant" and not manifest.get("reboot_on_update"), "Manifest differs")
    settings = {item["key"]: item for item in manifest["settings"]}
    require("receive_updates" in settings and settings["receive_updates"]["type"] == "bool", "receive_updates was lost")
    require(all(not settings[key].get("default") for key in ("bot_token", "allowed_users")), "Private defaults are forbidden")
    require(len(files["main.lua"]) <= 512 << 10, "Lua code exceeds runtime limit")
    require(set(manifest["permissions"]) == {"tools", "network", "storage", "timers", "ask", "transcribe"}, "Unexpected permissions")
    return files, expected


def build(base_directory=None, official_zip=None):
    files, expected = materialize(base_directory, official_zip)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_STORED) as archive:
        for name in FILES:
            info = zipfile.ZipInfo(name, (2026, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            info.compress_type = zipfile.ZIP_STORED
            archive.writestr(info, files[name])
    raw = buffer.getvalue()
    require(len(raw) == expected["zip_bytes"] and sha(raw) == expected["zip_sha256"], "Final ZIP digest differs")
    return raw, expected


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    inputs = parser.add_mutually_exclusive_group()
    inputs.add_argument("--base", type=Path)
    inputs.add_argument("--official-zip", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    raw, expected = build(args.base, args.official_zip)
    if args.output.exists():
        require(args.output.read_bytes() == raw, "Output exists with different bytes")
    else:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("xb") as file:
            file.write(raw)
    print(expected["zip_sha256"], args.output)


if __name__ == "__main__":
    main()
