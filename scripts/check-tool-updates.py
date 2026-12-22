#!/usr/bin/env python3
"""Report approved upstream updates without weakening immutable image inputs."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent.parent
CATALOG_PATH = ROOT / "catalog/tool-catalog.json"
NODE_FINAL = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+")
VERSION = re.compile(r"(?:^|[^0-9])(\d+(?:\.\d+){0,3})(?:$|[^0-9])")


def version_key(value: str) -> tuple[int, ...]:
    match = VERSION.search(value)
    if not match:
        raise ValueError(f"no numeric version in {value}")
    return tuple(int(part) for part in match.group(1).split("."))


def newer(candidate: str, installed: str) -> bool:
    left = version_key(candidate)
    right = version_key(installed)
    width = max(len(left), len(right))
    return left + (0,) * (width - len(left)) > right + (0,) * (width - len(right))


def request_json(url: str) -> Any:
    request = Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "f5-sales-demo-self-hosted-runner-update-check",
        },
    )
    with urlopen(request, timeout=30) as response:
        return json.load(response)


def github_release(config: dict[str, Any]) -> str:
    release = request_json(
        "https://api.github.com/repos/{}/releases/latest".format(config["repository"])
    )
    return str(release["tag_name"])


def npm(config: dict[str, Any]) -> str:
    package = config["package"].replace("/", "%2F")
    document = request_json(f"https://registry.npmjs.org/{package}")
    return str(document["dist-tags"][config.get("tag", "latest")])


def antigravity_manifest(config: dict[str, Any]) -> str:
    document = request_json(str(config["manifest_url"]))
    return str(document["version"])


def google_cloud_sdk() -> str:
    document = request_json(
        "https://dl.google.com/dl/cloudsdk/channels/rapid/components-2.json"
    )
    version = document.get("version") if isinstance(document, dict) else None
    if not isinstance(version, str) or not re.fullmatch(
        r"[0-9]+\.[0-9]+\.[0-9]+", version
    ):
        raise ValueError("invalid Google Cloud SDK rapid-channel version")
    return version


def node(config: dict[str, Any], installed: str) -> str:
    major = int(installed.split(".", 1)[0])
    releases = request_json("https://nodejs.org/dist/index.json")
    candidates = [
        str(item["version"])
        for item in releases
        if NODE_FINAL.fullmatch(str(item["version"]))
        and int(str(item["version"])[1:].split(".", 1)[0]) == major
    ]
    if not candidates:
        raise ValueError(f"no Node {major} release")
    return max(candidates, key=version_key)


def signed_node_archives(candidate: str) -> set[str]:
    keyring_url = (
        "https://raw.githubusercontent.com/nodejs/release-keys/main/"
        "gpg-only-active-keys/pubring.kbx"
    )
    sums_url = f"https://nodejs.org/dist/v{candidate}/SHASUMS256.txt.asc"
    with tempfile.TemporaryDirectory(prefix="node-check-") as directory:
        keyring = Path(directory) / "node-release-keys.kbx"
        with urlopen(keyring_url, timeout=30) as response:
            keyring.write_bytes(response.read())
        with urlopen(sums_url, timeout=30) as response:
            signed = response.read()
        result = subprocess.run(
            ["gpgv", "--homedir", directory, "--keyring", str(keyring), "--output", "-", "-"],
            input=signed,
            capture_output=True,
            timeout=30,
            check=False,
        )
        if result.returncode:
            raise ValueError(f"Node.js {candidate} checksum signature could not be verified")
    return set(re.findall(r"(?m)^[a-f0-9]{64}  (\S+)$", result.stdout.decode()))


def node_release(config: dict[str, Any], installed: str) -> str:
    releases = request_json("https://nodejs.org/dist/index.json")
    versions = [
        release["version"][1:] for release in releases if NODE_FINAL.fullmatch(release["version"])
    ]
    if not versions:
        raise ValueError("Node.js did not return any published final releases")
    candidate = max(versions, key=version_key)
    if not newer(candidate, installed):
        return candidate

    missing = []
    manifest = request_json(
        "https://raw.githubusercontent.com/actions/node-versions/main/versions-manifest.json"
    )
    available = {
        (asset["platform"], asset["arch"])
        for entry in manifest
        if entry["version"] == candidate and entry.get("stable") is True
        for asset in entry["files"]
        if asset["download_url"].startswith(
            "https://github.com/actions/node-versions/releases/download/"
        )
    }
    missing.extend(
        "Actions " + "/".join(platform)
        for platform in config["actions_platforms"]
        if tuple(platform) not in available
    )
    brew = request_json("https://formulae.brew.sh/api/formula/node.json")
    bottles = brew.get("bottle", {}).get("stable", {}).get("files", {})
    missing.extend(
        "Homebrew " + platform
        for platform in config["homebrew_bottles"]
        if brew.get("versions", {}).get("stable") != candidate
        or not re.fullmatch(r"[0-9a-f]{64}", bottles.get(platform, {}).get("sha256", ""))
    )
    archives = signed_node_archives(candidate)
    missing.extend(
        "signed Linux " + arch
        for arch in ("x64", "arm64")
        if f"node-v{candidate}-linux-{arch}.tar.xz" not in archives
    )
    for variant in config["image_variants"]:
        tag = f"{candidate}-{variant}"
        try:
            image = request_json(f"https://hub.docker.com/v2/repositories/library/node/tags/{tag}")
        except HTTPError as error:
            if error.code != 404:
                raise
            image = {}
        architectures = {
            entry["architecture"]
            for entry in image.get("images", [])
            if entry.get("os") == "linux" and entry.get("digest", "").startswith("sha256:")
        }
        if not {"amd64", "arm64"} <= architectures:
            missing.append(f"container {tag} for amd64 and arm64")
    if missing:
        raise ValueError(f"Node.js {candidate} is waiting for " + ", ".join(missing))
    return candidate


def go_module(config: dict[str, Any]) -> str:
    document = request_json(
        "https://proxy.golang.org/{}/@latest".format(config["module"])
    )
    return str(document["Version"])


def python_release(config: dict[str, Any], installed: str) -> str:
    releases = request_json("https://www.python.org/api/v2/downloads/release/")
    candidates = [
        release["name"].removeprefix("Python ")
        for release in releases
        if release.get("is_published") is True
        and release.get("pre_release") is False
        and re.fullmatch(r"Python 3\.[0-9]+\.[0-9]+", release.get("name", ""))
    ]
    if not candidates:
        raise ValueError("Python.org did not return any published final Python 3 releases")
    candidate = max(candidates, key=version_key)
    if not newer(candidate, installed):
        return candidate

    manifest = request_json(
        "https://raw.githubusercontent.com/actions/python-versions/main/versions-manifest.json"
    )
    available = {
        (asset["platform"], asset.get("platform_version"), asset["arch"])
        for entry in manifest
        if entry["version"] == candidate and entry.get("stable") is True
        for asset in entry["files"]
        if asset.get("download_url", "").startswith(
            "https://github.com/actions/python-versions/releases/download/"
        )
    }
    missing = [
        "Actions " + "/".join(part for part in platform if part)
        for platform in config["actions_platforms"]
        if tuple(platform) not in available
    ]

    major_minor = ".".join(candidate.split(".")[:2])
    try:
        brew = request_json(f"https://formulae.brew.sh/api/formula/python@{major_minor}.json")
    except HTTPError as error:
        if error.code != 404:
            raise
        brew = {}
    bottles = brew.get("bottle", {}).get("stable", {}).get("files", {})
    missing.extend(
        "Homebrew " + platform
        for platform in config["homebrew_bottles"]
        if brew.get("versions", {}).get("stable") != candidate
        or not re.fullmatch(r"[0-9a-f]{64}", bottles.get(platform, {}).get("sha256", ""))
    )

    uv_release = request_json("https://api.github.com/repos/astral-sh/uv/releases/latest")
    uv_tag = uv_release["tag_name"]
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", uv_tag):
        raise ValueError("uv returned an invalid stable release tag")
    downloads = request_json(
        f"https://raw.githubusercontent.com/astral-sh/uv/{uv_tag}/"
        "crates/uv-python-managed/download-metadata.json"
    )
    for platform in config["uv_platforms"]:
        build = downloads.get(f"cpython-{candidate}-linux-{platform}-gnu", {})
        if not re.fullmatch(r"[0-9a-f]{64}", build.get("sha256", "")) or not build.get(
            "url", ""
        ).startswith("https://github.com/astral-sh/python-build-standalone/releases/download/"):
            missing.append("uv Linux " + platform)
    if missing:
        raise ValueError(f"CPython {candidate} is waiting for " + ", ".join(missing))
    return candidate


def latest(tool: dict[str, Any], config: dict[str, Any]) -> str:
    strategy = config["strategy"]
    if strategy == "python-release":
        return python_release(config, str(tool["version"]))
    if strategy == "github-release":
        return github_release(config)
    if strategy == "npm":
        return npm(config)
    if strategy == "antigravity-manifest":
        return antigravity_manifest(config)
    if strategy == "google-cloud-sdk":
        return google_cloud_sdk()
    if strategy == "node-release":
        return node_release(config, str(tool["version"]))
    if strategy == "node":
        return node(config, str(tool["version"]))
    if strategy == "go-module":
        return go_module(config)
    raise ValueError(f"unsupported update strategy {strategy}")


def check(
    catalog: dict[str, Any],
) -> tuple[list[dict[str, str]], list[dict[str, str]], list[dict[str, str]], int]:
    updates: list[dict[str, str]] = []
    errors: list[dict[str, str]] = []
    skipped: list[dict[str, str]] = []
    update_sources = catalog.get("update_sources", {})
    monitored = 0
    for tool in catalog.get("tools", []):
        name = str(tool.get("name", "unknown"))
        config = update_sources.get(name)
        if not isinstance(config, dict):
            skipped.append({"name": name, "reason": "no update source declared"})
            continue
        monitored += 1
        try:
            candidate = latest(tool, config)
            if newer(candidate, str(tool["version"])):
                updates.append(
                    {
                        "name": name,
                        "installed": str(tool["version"]),
                        "available": candidate,
                        "source": str(tool["source"]),
                    }
                )
        except (
            KeyError,
            TypeError,
            ValueError,
            URLError,
            OSError,
            subprocess.TimeoutExpired,
            json.JSONDecodeError,
        ) as error:
            errors.append({"name": name, "error": str(error)})
    return updates, errors, skipped, monitored


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Check catalogued runner tools for upstream versions"
    )
    parser.add_argument("--catalog", type=Path, default=CATALOG_PATH)
    parser.add_argument("--format", choices=("text", "json"), default="text")
    parser.add_argument("--fail-on-update", action="store_true")
    args = parser.parse_args()
    catalog = json.loads(args.catalog.read_text(encoding="utf-8"))
    updates, errors, skipped, monitored = check(catalog)
    report = {
        "updates": updates,
        "errors": errors,
        "skipped": skipped,
        "summary": {
            "monitored": monitored,
            "updates": len(updates),
            "errors": len(errors),
            "unmonitored": len(skipped),
        },
    }
    if args.format == "json":
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        for update in updates:
            print(
                "UPDATE {name}: {installed} -> {available} ({source})".format(**update)
            )
        for error in errors:
            print("ERROR {name}: {error}".format(**error), file=sys.stderr)
        print(
            f"checked {monitored} monitored tools; {len(updates)} updates; {len(skipped)} unmonitored"
        )
    if errors:
        return 2
    return 1 if updates and args.fail_on_update else 0


if __name__ == "__main__":
    raise SystemExit(main())
