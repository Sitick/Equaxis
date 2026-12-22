"""Metadata and selection rules for stable Equaxis releases."""

import json
import re
from dataclasses import dataclass
from datetime import datetime


REPOSITORY = "Sitick/Equaxis"
RELEASES_URL = f"https://github.com/{REPOSITORY}/releases"
RELEASES_API = f"https://api.github.com/repos/{REPOSITORY}/releases"
_NUMBER = r"(?:0|[1-9][0-9]{0,8})"
_VERSION = rf"({_NUMBER})\.({_NUMBER})\.({_NUMBER})"
_STABLE_TAG = re.compile(rf"v?({_VERSION})")
_INSTALLED_VERSION = re.compile(rf"{_VERSION}(?:(a|b|rc|\.dev)({_NUMBER}))?")


@dataclass(frozen=True)
class Installer:
    name: str
    url: str
    size: int
    digest: str | None
    checksum_url: str | None = None


@dataclass(frozen=True)
class Release:
    version: str
    published_at: datetime
    notes: str
    url: str
    installer: Installer


@dataclass(frozen=True)
class UpdateResult:
    release: Release | None = None
    missing_installer: bool = False


def version_key(version: str) -> tuple[int, int, int, int, int]:
    match = _INSTALLED_VERSION.fullmatch(version)
    if match is None:
        raise ValueError("Invalid Equaxis version")
    major, minor, patch, phase, serial = match.groups()
    return (int(major), int(minor), int(patch), (".dev", "a", "b", "rc", None).index(phase),
            int(serial or 0))


def _installer(assets: object, version: str, tag: str) -> Installer | None:
    if not isinstance(assets, list):
        raise ValueError("Invalid release assets")
    name = f"Equaxis-{version}-windows-x64-Setup.exe"
    url = f"{RELEASES_URL}/download/{tag}/{name}"
    installer = None
    checksum_url = None
    for asset in assets:
        if not isinstance(asset, dict) or not isinstance(asset.get("name"), str):
            raise ValueError("Invalid release asset")
        if asset.get("state") == "starter":
            continue
        if asset["name"] == f"{name}.sha256":
            if (checksum_url is not None or asset.get("state") != "uploaded"
                    or asset.get("browser_download_url") != f"{url}.sha256"):
                raise ValueError("Invalid installer checksum asset")
            checksum_url = f"{url}.sha256"
        elif asset["name"] == name:
            if installer is not None:
                raise ValueError("Duplicate installer asset")
            installer = asset
    if installer is not None:
        asset = installer
        size = asset.get("size")
        digest = asset.get("digest")
        if (asset.get("state") != "uploaded" or asset.get("browser_download_url") != url
                or type(size) is not int or size <= 0 or (digest is not None and not isinstance(digest, str))):
            raise ValueError("Invalid installer metadata")
        return Installer(name, url, size, digest, checksum_url)
    return None


def select_update(payload: bytes | bytearray, installed: str, previous: UpdateResult = UpdateResult()) -> UpdateResult:
    """Scan a page of release metadata, retaining the best candidate across pages."""
    data = json.loads(payload)
    if not isinstance(data, list):
        raise ValueError("Invalid GitHub releases response")
    current = version_key(installed)
    best = previous.release
    missing = previous.missing_installer
    for item in data:
        if (not isinstance(item, dict) or type(item.get("draft")) is not bool
                or type(item.get("prerelease")) is not bool or not isinstance(item.get("tag_name"), str)):
            raise ValueError("Invalid GitHub release")
        if item["draft"] or item["prerelease"]:
            continue
        tag = item["tag_name"]
        match = _STABLE_TAG.fullmatch(tag)
        if match is None:
            continue
        version = match[1]
        candidate = version_key(version)
        if candidate <= current or (best and candidate <= version_key(best.version)):
            continue
        url = f"{RELEASES_URL}/tag/{tag}"
        published = item.get("published_at")
        notes = item.get("body")
        if item.get("html_url") != url or not isinstance(published, str) or (
                notes is not None and not isinstance(notes, str)):
            raise ValueError("Invalid release metadata")
        published_at = datetime.fromisoformat(published)
        if published_at.tzinfo is None:
            raise ValueError("Missing release timezone")
        installer = _installer(item.get("assets"), version, tag)
        if installer is None:
            missing = True
        else:
            best = Release(version, published_at, notes or "", url, installer)
    return UpdateResult(best, missing and best is None)
