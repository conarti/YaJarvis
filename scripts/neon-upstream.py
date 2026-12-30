#!/usr/bin/env python3
"""Print official release metadata for human review. Never fetch or execute source code."""
import argparse
import json
import re
import sys
import unittest
import urllib.error
import urllib.request

REPOSITORY = "newfpv/YaJarvis"
API = "https://api.github.com"


def stable_releases(records):
    if not isinstance(records, list):
        raise ValueError("GitHub returned an invalid release list")
    releases = []
    for row in records:
        if not isinstance(row, dict):
            raise ValueError("GitHub returned an invalid release")
        if row.get("draft") or row.get("prerelease"):
            continue
        tag = row.get("tag_name", "")
        match = re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)", tag)
        if not match:
            continue
        releases.append((tuple(map(int, match.groups())), tag))
    return sorted(set(releases), reverse=True)


def report(records, baseline):
    matches = re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)", baseline)
    if not matches:
        raise ValueError("Baseline must be an official vMAJOR.MINOR.PATCH tag")
    current = tuple(map(int, matches.groups()))
    newer = [(version, tag) for version, tag in stable_releases(records) if version > current]
    lines = ["# Проверка официальных выпусков YaJarvis", "",
             f"Зафиксированная база для сравнения — {baseline}.", "",
             "Это обзор метаданных. Исходники и установочные файлы не скачиваются.",
             "Проверка не подтверждает совместимость, родство коммитов или подписи тегов.", ""]
    if not newer:
        lines.append("В просмотренных выпусках нет стабильной версии новее базы.")
    for _, tag in newer:
        lines.append(f"- {tag} — https://github.com/{REPOSITORY}/releases/tag/{tag}")
    if newer:
        lines += ["", "Перед переносом изучите изменения, зависимости и пересечения с форком.",
                  "Пробное слияние выполняется в отдельной ветке с проверкой точного SHA.",
                  "Обновления не сливаются и не публикуются автоматически."]
    return "\n".join(lines)


def fetch_releases():
    records = []
    # Bound pagination, redirects, response size and request time. Only public metadata is accepted.
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None
    opener = urllib.request.build_opener(NoRedirect())
    for page in range(1, 4):
        request = urllib.request.Request(
            f"{API}/repos/{REPOSITORY}/releases?per_page=100&page={page}",
            headers={"Accept": "application/vnd.github+json", "User-Agent": "YaJarvis-release-review"})
        with opener.open(request, timeout=20) as response:
            raw = response.read(2 * 1024 * 1024 + 1)
            if len(raw) > 2 * 1024 * 1024:
                raise ValueError("Release metadata exceeds 2 MiB")
            rows = json.loads(raw)
        if not isinstance(rows, list):
            raise ValueError("Invalid release response")
        records.extend(rows)
        if len(rows) < 100:
            break
    return records


class ReportTests(unittest.TestCase):
    def test_numeric_order_and_untrusted_fields(self):
        rows = [dict(tag_name=t, body="$(not-executed)", html_url="https://untrusted.invalid/")
                for t in ("v0.11.9", "v0.11.10", "v0.11.9-r1", "v0.11.7-neon.999", "bad\n::error::")]
        text = report(rows, "v0.11.7")
        self.assertLess(text.index("v0.11.10"), text.index("v0.11.9"))
        self.assertNotIn("untrusted", text)
        self.assertNotIn("not-executed", text)
        self.assertNotIn("::error::", text)
        self.assertNotIn("neon", text)

    def test_draft_prerelease_and_older_ignored(self):
        rows = [dict(tag_name="v0.11.9", draft=True), dict(tag_name="v0.11.10", prerelease=True),
                dict(tag_name="v0.11.7"), dict(tag_name="v0.10.0")]
        self.assertIn("нет стабильной версии новее", report(rows, "v0.11.7"))

    def test_invalid_baseline_and_shape(self):
        for baseline in ("main", "v0.11.7\n", "$(id)"):
            with self.assertRaises(ValueError):
                report([], baseline)
        for records in ({}, [None]):
            with self.assertRaises(ValueError):
                report(records, "v0.11.7")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", default="v0.11.7")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    if args.self_test:
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(ReportTests)
        return 0 if unittest.TextTestRunner().run(suite).wasSuccessful() else 1
    try:
        print(report(fetch_releases(), args.baseline))
        return 0
    except (OSError, ValueError, urllib.error.HTTPError):
        print("Не удалось подтвердить состояние выпусков. Повторите проверку позже.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
