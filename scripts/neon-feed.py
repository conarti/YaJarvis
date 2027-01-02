#!/usr/bin/env python3
"""Validate and optionally deliver an already signed Stable bundle. Never signs a release."""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import time

REPO = "conarti/YaJarvis"
GH_REPO = "github.com/" + REPO
BASE = "https://github.com/" + REPO + "/releases/download"
SPKI = bytes.fromhex("302a300506032b6570032100")
ID = r"[a-z0-9][a-z0-9-]{1,31}"
VERSION = r"[0-9][0-9A-Za-z._+-]{0,63}"
MAX_META = 256 << 10
MAX_CORE = 32 << 20
MAX_PLUGIN = 24 << 20


def require(condition, message):
    if not condition:
        raise ValueError(message)


def no_duplicates(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "Duplicate JSON field")
        result[key] = value
    return result


def decode(raw):
    return json.loads(raw, object_pairs_hook=no_duplicates)


def safe_path(path, directory=False):
    """Reject symlinks in every existing component, including the selected parent."""
    path = Path(os.path.abspath(path))
    for item in reversed((path, *path.parents)):
        info = item.lstat()
        require(not stat.S_ISLNK(info.st_mode), "Symlinks are forbidden")
    require(path.is_dir() if directory else path.is_file(), "Unexpected filesystem object")
    return path


def read_file(path, maximum):
    path = safe_path(path)
    with path.open("rb") as source:
        data = source.read(maximum + 1)
    require(len(data) <= maximum, "File exceeds limit")
    return data


def public_der(path):
    raw = read_file(path, 16 << 10)
    if raw.startswith(b"-----BEGIN PUBLIC KEY-----"):
        result = subprocess.run(["openssl", "pkey", "-pubin", "-in", str(path), "-outform", "DER"],
                                check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout
    else:
        result = SPKI + base64.b64decode(raw.strip(), validate=True)
    require(len(result) == len(SPKI) + 32 and result.startswith(SPKI), "An Ed25519 public key is required")
    return result


def signature(payload, signed, der):
    require(len(der) == len(SPKI) + 32 and der.startswith(SPKI) and len(signed) == 64,
            "Invalid Ed25519 material")
    with tempfile.TemporaryDirectory(prefix="neon-feed-verify-") as temporary:
        root = Path(temporary)
        for name, value in (("key.der", der), ("payload", payload), ("signature", signed)):
            (root / name).write_bytes(value)
        result = subprocess.run(["openssl", "pkeyutl", "-verify", "-pubin", "-keyform", "DER",
                                 "-inkey", str(root / "key.der"), "-rawin", "-in", str(root / "payload"),
                                 "-sigfile", str(root / "signature")],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        require(result.returncode == 0, "Stable signature is invalid")


def fields(value, expected, optional=()):
    require(isinstance(value, dict) and set(expected) <= set(value)
            and set(value) <= set(expected) | set(optional), "Unsupported manifest schema")


def integer(value, maximum):
    return type(value) is int and 0 < value <= maximum


def artifact(value, url, maximum, extras=()):
    fields(value, {"url", "sha256", "bytes", *extras})
    require(value["url"] == url, "Artifact URL is outside the fixed Stable namespace")
    require(isinstance(value["sha256"], str) and re.fullmatch(r"[0-9a-f]{64}", value["sha256"]),
            "Invalid artifact digest")
    require(integer(value["bytes"], maximum), "Invalid artifact size")


def manifest(raw, der, approve):
    require(integer(approve, 2**64 - 1), "Approval must be a positive release number")
    require(len(raw) <= MAX_META, "Manifest exceeds limit")
    envelope = decode(raw)
    fields(envelope, {"payload", "signature"})
    payload = base64.b64decode(envelope["payload"], validate=True)
    signed = base64.b64decode(envelope["signature"], validate=True)
    signature(payload, signed, der)
    m = decode(payload)
    fields(m, {"schema_version", "release_id", "approved", "version", "models", "arch", "modules", "core", "plugins"}, {"notes", "retained"})
    require(type(m["schema_version"]) is int and m["schema_version"] == 1 and m["approved"] is True,
            "Release must use approved schema 1")
    require(integer(m["release_id"], 2**64 - 1) and m["release_id"] == approve,
            "Explicit approval must match the signed release number")
    require(m["models"] == ["midi"] and m["arch"] == "arm64", "Only the Midi Stable variant is accepted")
    require(isinstance(m["version"], str) and re.fullmatch(VERSION, m["version"]), "Invalid version")
    require(isinstance(m["modules"], list) and all(isinstance(item, str) and re.fullmatch(ID, item) for item in m["modules"])
            and len(set(m["modules"])) == len(m["modules"]), "Invalid module list")
    require(isinstance(m.get("notes", ""), str) and len(m.get("notes", "").encode()) <= 32000, "Invalid release notes")
    prefix = f"{BASE}/neon-family-{approve}/"
    artifact(m["core"], prefix + "jarvisd", MAX_CORE)
    require(isinstance(m["plugins"], list) and len(m["plugins"]) <= 64, "Invalid plugin list")
    expected = {"jarvisd": m["core"]}
    for plugin in m["plugins"]:
        fields(plugin, {"id", "version", "repo", "url", "sha256", "bytes"})
        pid = plugin["id"]
        require(isinstance(pid, str) and re.fullmatch(ID, pid)
                and pid not in {"pc-screen", "web-browser", "pc-control", "wake-pc"}, "Invalid family plugin")
        require(isinstance(plugin["version"], str) and re.fullmatch(VERSION, plugin["version"]), "Invalid plugin version")
        require(isinstance(plugin["repo"], str) and re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,99}/[A-Za-z0-9_-][A-Za-z0-9_.-]{0,99}", plugin["repo"]), "Invalid plugin repository")
        name = pid + ".zip"
        require(name not in expected, "Duplicate plugin")
        artifact(plugin, prefix + name, MAX_PLUGIN, {"id", "version", "repo"})
        expected[name] = plugin
    retained = m.get("retained", [])
    require(isinstance(retained, list) and len(retained) + len(m["plugins"]) <= 64, "Invalid retained plugins")
    used = {plugin["id"] for plugin in m["plugins"]}
    allowed_files = {"plugin.json", "main.lua", "plugin", "xray", "geoip.dat", "geosite.dat", "icon.svg", "README.md", "LICENSE", "yandex-maps"}
    for plugin in retained:
        fields(plugin, {"id", "version", "files"})
        pid = plugin["id"]
        require(isinstance(pid, str) and re.fullmatch(ID, pid) and pid not in used
                and pid not in {"pc-screen", "web-browser", "pc-control", "wake-pc"}, "Invalid retained plugin identity")
        used.add(pid)
        require(isinstance(plugin["version"], str) and re.fullmatch(VERSION, plugin["version"]), "Invalid retained version")
        files = plugin["files"]
        require(isinstance(files, dict) and set(files) <= allowed_files and "plugin.json" in files
                and set(files).intersection({"main.lua", "plugin", "yandex-maps"})
                and all(isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest) for digest in files.values()), "Invalid retained file pins")
        if pid == "vpn":
            require({"xray", "geoip.dat", "geosite.dat"} <= set(files), "Incomplete retained VPN pins")
    return m, expected


def check_artifact(raw, description):
    require(len(raw) == description["bytes"] and hashlib.sha256(raw).hexdigest() == description["sha256"],
            "Artifact content does not match signed metadata")


def validate(root, der, approve):
    root = safe_path(root, directory=True)
    require(not any(item.is_symlink() for item in root.rglob("*")), "Source tree contains a symlink")
    raw = read_file(root / "stable.json", MAX_META)
    m, expected = manifest(raw, der, approve)
    release = safe_path(root / str(approve), directory=True)
    require({item.name for item in release.iterdir()} == set(expected) | {"manifest.json"},
            "Release directory has missing or extra files")
    require(read_file(release / "manifest.json", MAX_META) == raw,
            "Version manifest and stable.json differ")
    for name, description in expected.items():
        check_artifact(read_file(release / name, MAX_CORE), description)
    return m, expected, raw


def gh(*args, binary=False, cwd=None):
    # Pin both REST host and release repository, independently of local Git remotes.
    env = dict(os.environ, GH_HOST="github.com", GH_PROMPT_DISABLED="1", GH_PAGER="cat")
    result = subprocess.run(["gh", *args], check=True, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, env=env, cwd=cwd)
    return result.stdout if binary else decode(result.stdout)


def api(endpoint, pages=False):
    args = ["api", "--hostname", "github.com", "--method", "GET", "repos/" + REPO + "/" + endpoint]
    if pages:
        args += ["--paginate", "--slurp"]
    result = gh(*args)
    if pages:
        require(isinstance(result, list) and all(isinstance(page, list) for page in result), "Invalid API pages")
        return [item for page in result for item in page]
    return result


def family_number(tag):
    if not isinstance(tag, str) or not tag.startswith("neon-family-"):
        return None
    require(re.fullmatch(r"neon-family-[1-9][0-9]{0,19}", tag), "Malformed family tag")
    number = int(tag.removeprefix("neon-family-"))
    require(integer(number, 2**64 - 1), "Invalid family number")
    return number


def preflight(approve, commit, own_id=None):
    require(isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}", commit), "Supply a full lowercase commit SHA")
    repo = gh("api", "--hostname", "github.com", "--method", "GET", "repos/" + REPO)
    require(repo.get("full_name") == REPO and repo.get("private") is False
            and repo.get("html_url") == "https://github.com/" + REPO and repo.get("archived") is False,
            "The exact public fork is required")
    require(api("commits/" + commit).get("sha") == commit, "Target commit is not present in the fork")
    releases = api("releases?per_page=100", pages=True)
    own = None
    for release in releases:
        number = family_number(release.get("tag_name"))
        if number is None:
            continue
        require(number <= approve, "A newer family release already exists")
        if number == approve:
            require(own_id is not None and release.get("id") == own_id and own is None,
                    "Release number already exists, including drafts")
            own = release
    if own_id is not None:
        require(own is not None, "The created draft disappeared")
    tag = "neon-family-" + str(approve)
    refs = api("git/matching-refs/tags/neon-family-", pages=True)
    target = None
    for ref in refs:
        name = ref.get("ref", "").removeprefix("refs/tags/")
        number = family_number(name)
        if number is not None:
            require(number <= approve, "A newer family tag already exists")
        if name == tag:
            require(target is None, "Duplicate tag reference")
            target = ref.get("object")
    # Annotated tags are peeled explicitly. An absent tag may only be created by
    # the explicit upload flow with --target pointing at the verified full SHA.
    for _ in range(16):
        if target is None:
            break
        require(isinstance(target, dict) and re.fullmatch(r"[0-9a-f]{40}", target.get("sha", "")), "Invalid Git object")
        if target.get("type") == "commit":
            require(target["sha"] == commit, "Existing tag points at another commit")
            break
        require(target.get("type") == "tag", "Tag does not reference a commit")
        target = api("git/tags/" + target["sha"]).get("object")
    else:
        raise ValueError("Too many nested annotated tags")
    return own, target is not None


def release_url(url, approve, draft):
    expected = f"https://github.com/{REPO}/releases/tag/neon-family-{approve}"
    return url == expected or (draft and isinstance(url, str) and re.fullmatch(
        re.escape(f"https://github.com/{REPO}/releases/tag/untagged-") + r"[A-Za-z0-9_-]+", url))


def check_release(release, approve, commit, draft):
    require(type(release.get("id")) is int and release["id"] > 0
            and release.get("tag_name") == f"neon-family-{approve}"
            and release.get("target_commitish") == commit and release.get("draft") is draft
            and release.get("prerelease") is False
            and release_url(release.get("html_url"), approve, draft),
            "Release metadata changed")


def verify_assets(release_id, approve, stage, names, draft=False):
    assets = api(f"releases/{release_id}/assets?per_page=100", pages=True)
    require(len(assets) == len(names) and {a.get("name") for a in assets} == set(names), "Unexpected release assets")
    for asset in assets:
        name = asset["name"]
        raw = read_file(stage / name, MAX_CORE)
        require(type(asset.get("id")) is int and asset["id"] > 0
                and asset.get("state") == "uploaded" and asset.get("size") == len(raw)
                and (asset.get("browser_download_url") == f"{BASE}/neon-family-{approve}/{name}"
                     or (draft and isinstance(asset.get("browser_download_url"), str) and re.fullmatch(
                         re.escape(BASE + "/untagged-") + r"[A-Za-z0-9_-]+/" + re.escape(name), asset["browser_download_url"]))),
                "Uploaded asset metadata differs")
        downloaded = gh("api", "--hostname", "github.com", "--method", "GET",
                        f"repos/{REPO}/releases/assets/{asset['id']}",
                        "--header", "Accept: application/octet-stream", binary=True)
        require(downloaded == raw and hashlib.sha256(downloaded).digest() == hashlib.sha256(raw).digest(),
                "Uploaded asset bytes differ")
        if asset.get("digest") is not None:
            require(asset["digest"] == "sha256:" + hashlib.sha256(raw).hexdigest(), "GitHub asset digest differs")


def upload(root, key, approve, commit):
    der = public_der(key)
    _, expected, raw = validate(root, der, approve)
    tag = f"neon-family-{approve}"
    # Snapshot only the allowlisted bytes into a private directory. No source,
    # private key, glob, arbitrary release notes, or manifest.json is uploaded.
    with tempfile.TemporaryDirectory(prefix="neon-feed-assets-") as temporary:
        stage = Path(temporary).resolve()
        (stage / "stable.json").write_bytes(raw)
        for name, description in expected.items():
            content = read_file(root / str(approve) / name, MAX_CORE)
            check_artifact(content, description)
            (stage / name).write_bytes(content)
        names = ["stable.json", *sorted(expected)]
        preflight(approve, commit)
        gh("release", "create", tag, "--repo", GH_REPO, "--target", commit,
           "--draft", "--latest=false", "--prerelease=false", "--title", f"Neon family {approve}",
           "--notes", f"Signed Midi Stable {approve}. Verified release assets.", binary=True)
        # Never resume/modify a pre-existing draft. An interrupted attempt remains
        # a draft for explicit owner review, and a duplicate attempt fails closed.
        matches = []
        for attempt in range(5):
            releases = api("releases?per_page=100", pages=True)
            matches = [r for r in releases if r.get("tag_name") == tag]
            if matches or attempt == 4:
                break
            time.sleep(1.5)
        require(len(matches) == 1, "Cannot identify the newly created draft")
        release = matches[0]
        check_release(release, approve, commit, draft=True)
        release_id = release["id"]
        require(api(f"releases/{release_id}/assets?per_page=100", pages=True) == [], "New draft already has assets")
        gh("release", "upload", tag, "--repo", GH_REPO, "--", *names, binary=True, cwd=stage)
        verify_assets(release_id, approve, stage, names, draft=True)
        release, _ = preflight(approve, commit, own_id=release_id)
        check_release(release, approve, commit, draft=True)
        # No --clobber, deletion, editing an older release, or latest feed pointer.
        gh("release", "edit", tag, "--repo", GH_REPO, "--draft=false",
           "--latest=false", "--prerelease=false", binary=True)
        release = api(f"releases/{release_id}")
        check_release(release, approve, commit, draft=False)
        _, tag_exists = preflight(approve, commit, own_id=release_id)
        require(tag_exists, "Published release tag is missing")
        verify_assets(release_id, approve, stage, names)
        print(f"Published and verified {REPO} {tag}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--public-key", type=Path, required=True)
    parser.add_argument("--approve", type=int, required=True)
    parser.add_argument("--target-commit")
    parser.add_argument("--upload", action="store_true")
    args = parser.parse_args()
    root = safe_path(args.root, directory=True)
    der = public_der(args.public_key)
    _, expected, _ = validate(root, der, args.approve)
    print(f"Validated Stable {args.approve}, {len(expected)} artifacts, owner SHA256 {hashlib.sha256(der).hexdigest()}")
    if args.upload:
        require(args.target_commit is not None, "Upload requires --target-commit FULL_SHA")
        upload(root, args.public_key, args.approve, args.target_commit)
    else:
        require(args.target_commit is None, "Target commit requires explicit --upload")
        print("Validation only. No connection or publication was performed.")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError):
        raise SystemExit("Stable validation or delivery failed. Check any remaining draft before repeating. No automatic retry.") from None
