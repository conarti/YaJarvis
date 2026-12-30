#!/usr/bin/env python3
"""Inspect upstream YaJarvis tags, preview merge conflicts and prepare upgrade branches."""
import argparse
import re
import subprocess
import sys
import unittest
from pathlib import Path

TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")

SUBSYSTEMS = (
    ("Сборка и зависимости", ("Cargo.toml", "Cargo.lock", "package.json", "package-lock.json", ".github/")),
    ("Обновления, бэкапы и станция", ("jarvis/station-runtime/", "jarvis/core/src/updates", "jarvis/core/src/web/update",
                                      "jarvis/core/src/web/backup", "jarvis/core/src/web/sale_prep",
                                      "jarvis/core/src/family_profile.rs", "station/")),
    ("Аудио, Bluetooth и мультирум", ("jarvis/core/src/audio", "jarvis/core/src/bluetooth", "jarvis/core/src/mp3_stream",
                                      "jarvis/core/src/multiroom", "jarvis/core/src/music", "jarvis/core/src/speakervol")),
    ("Голос, диалог и инструменты", ("jarvis/core/src/engine", "jarvis/core/src/session", "jarvis/core/src/voice",
                                     "jarvis/core/src/classic_voice", "jarvis/core/src/cloud_voice",
                                     "jarvis/core/src/plugin_voice", "jarvis/core/src/wake", "jarvis/core/src/bio",
                                     "jarvis/core/src/memory", "jarvis/core/src/tools", "jarvis/core/src/tooldefs",
                                     "jarvis/core/src/tg_media", "jarvis/dsp/", "jarvis/modules/")),
    ("Плагины и сеть", ("jarvis/core/src/plugins", "jarvis/core/src/vpn", "jarvis/core/src/web/vpn",
                        "jarvis/core/src/web/plugins", "plugins/")),
    ("Веб-панель (UI)", ("jarvisd/ui/",)),
    ("Скрипты и деплой", ("scripts/", "deploy/", "docs/")),
)


def parse_semver_tags(lines):
    found = []
    for raw in lines:
        tag = raw.strip()
        match = TAG_RE.fullmatch(tag)
        if match:
            found.append((tuple(int(part) for part in match.groups()), tag))
    return [tag for _, tag in sorted(set(found), reverse=True)]


def classify_path(path):
    for label, prefixes in SUBSYSTEMS:
        for prefix in prefixes:
            if path == prefix or path.startswith(prefix) or path.endswith("/" + prefix):
                return label
    return "Ядро и прочее"


def parse_merge_tree_conflicts(output):
    conflicts = set()
    for line in output.splitlines():
        if line.startswith("CONFLICT "):
            match = re.search(r"Merge conflict in (.+)$", line)
            if match:
                conflicts.add(match.group(1).strip())
            continue
        parts = line.split("\t", 1)
        if len(parts) == 2 and parts[0].strip():
            meta = parts[0].split()
            if len(meta) >= 3 and meta[2] in {"1", "2", "3"}:
                conflicts.add(parts[1].strip())
    return sorted(conflicts)


def group_by_subsystem(paths):
    grouped = {}
    for path in sorted(set(paths)):
        grouped.setdefault(classify_path(path), []).append(path)
    return grouped


def git(repo, *args, check=True):
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        text=True,
        capture_output=True,
    )
    if check and proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"git {' '.join(args)} failed")
    return proc


def sync_origin(repo, remote):
    shallow = (repo / ".git" / "shallow").exists()
    fetch_args = ["fetch", remote, "--tags"]
    if shallow:
        fetch_args.insert(1, "--unshallow")
    git(repo, *fetch_args)
    current = git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    remote_main = f"{remote}/main"
    if git(repo, "rev-parse", "--verify", remote_main, check=False).returncode == 0:
        if current == "main":
            git(repo, "merge", "--ff-only", remote_main)
        else:
            git(repo, "branch", "-f", "main", remote_main)


def build_preview(repo, target):
    if not TAG_RE.fullmatch(target):
        raise ValueError("Target tag must match vMAJOR.MINOR.PATCH")
    target_commit = git(repo, "rev-parse", "--verify", f"{target}^{{commit}}").stdout.strip()
    head_commit = git(repo, "rev-parse", "HEAD").stdout.strip()
    head_branch = git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    base = git(repo, "merge-base", head_commit, target_commit).stdout.strip()
    ahead = int(git(repo, "rev-list", "--count", f"{base}..{head_commit}").stdout.strip())
    behind = int(git(repo, "rev-list", "--count", f"{base}..{target_commit}").stdout.strip())

    our_files = set(git(repo, "diff", "--name-only", f"{base}..{head_commit}").stdout.splitlines())
    their_files = set(git(repo, "diff", "--name-only", f"{base}..{target_commit}").stdout.splitlines())
    overlap = sorted(our_files & their_files)

    mt = git(repo, "merge-tree", "--write-tree", head_commit, target_commit, check=False)
    conflicts = [] if mt.returncode == 0 else parse_merge_tree_conflicts(mt.stdout + "\n" + mt.stderr)

    lines = [
        f"# Сверка форка с {target}",
        "",
        f"- Текущая ветка: {head_branch} ({head_commit[:12]})",
        f"- Целевой релиз: {target} ({target_commit[:12]})",
        f"- Общий предок: {base[:12]}",
        f"- Коммитов в форке поверх базы: {ahead}",
        f"- Новых коммитов в апстриме: {behind}",
        f"- Пересекающихся файлов: {len(overlap)}",
        f"- Конфликтов сухого слияния (merge-tree): {len(conflicts)}",
    ]
    if conflicts:
        lines.append("")
        lines.append("## Потенциальные конфликты по зонам")
        for group, items in group_by_subsystem(conflicts).items():
            lines.append(f"### {group} ({len(items)})")
            for item in items:
                lines.append(f"- {item}")
    return "\n".join(lines), target_commit


def prepare_branch(repo, target):
    dirty = git(repo, "status", "--porcelain", "--untracked-files=no").stdout.strip()
    if dirty:
        raise RuntimeError("Working tree has uncommitted tracked changes")
    branch = f"upgrade/{target}"
    if git(repo, "rev-parse", "--verify", branch, check=False).returncode == 0:
        raise RuntimeError(f"Branch {branch} already exists")
    git(repo, "checkout", "-b", branch)
    return branch


class SyncUpstreamTests(unittest.TestCase):
    def test_semver_sorting_ignores_fork_tags(self):
        tags = ["v0.11.7", "v0.11.7-neon.24", "v0.11.10", "v0.11.9", "neon-family-1"]
        self.assertEqual(parse_semver_tags(tags), ["v0.11.10", "v0.11.9", "v0.11.7"])

    def test_subsystem_grouping(self):
        grouped = group_by_subsystem([
            "jarvis/core/src/multiroom/mixer.rs",
            "jarvis/core/src/updates/stable.rs",
            "jarvisd/ui/src/App.svelte",
        ])
        self.assertIn("Аудио, Bluetooth и мультирум", grouped)
        self.assertIn("Обновления, бэкапы и станция", grouped)
        self.assertIn("Веб-панель (UI)", grouped)

    def test_merge_tree_conflict_parser(self):
        sample = (
            "treehash\n"
            "100644 deadbeef 1\tjarvis/core/src/engine.rs\n"
            "100644 cafebabe 2\tjarvis/core/src/engine.rs\n"
            "\n"
            "Auto-merging jarvis/core/src/engine.rs\n"
            "CONFLICT (content): Merge conflict in jarvis/core/src/engine.rs\n"
            "CONFLICT (content): Merge conflict in jarvis/Cargo.lock\n"
        )
        self.assertEqual(
            parse_merge_tree_conflicts(sample),
            ["jarvis/Cargo.lock", "jarvis/core/src/engine.rs"],
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--remote", default="origin")
    parser.add_argument("--target", help="Official tag vMAJOR.MINOR.PATCH (defaults to newest tag)")
    parser.add_argument("--fetch", action="store_true", help="Fetch tags from upstream remote and fast-forward main")
    parser.add_argument("--prepare", action="store_true", help="Create upgrade/vX.Y.Z branch from HEAD")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()

    if args.self_test:
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(SyncUpstreamTests)
        return 0 if unittest.TextTestRunner().run(suite).wasSuccessful() else 1

    repo = Path(__file__).resolve().parent.parent
    try:
        if args.fetch:
            sync_origin(repo, args.remote)
        target = args.target
        if not target:
            tags = parse_semver_tags(git(repo, "tag", "-l", "v*").stdout.splitlines())
            if not tags:
                raise RuntimeError("No official vMAJOR.MINOR.PATCH tags found locally; pass --fetch")
            target = tags[0]
        summary, _ = build_preview(repo, target)
        print(summary)
        if args.prepare:
            branch = prepare_branch(repo, target)
            print(f"\nСоздана интеграционная ветка: {branch}")
        return 0
    except (RuntimeError, ValueError) as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
