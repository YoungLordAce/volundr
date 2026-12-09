#!/usr/bin/env python3
"""
Fetch and SHA-256 verify prebuilt Linux CLI tools from `volundr-tools` for Docker builds.

Pure Python standard library (zero third-party deps) so it runs cleanly during `docker build`
before Völundr's `.venv` is even created.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.request
import zipfile

DEFAULT_MANIFEST_URL = (
    "https://github.com/YoungLordAce/volundr-tools/releases/latest/download/manifest.json"
)
USER_AGENT = "Volundr-Docker-Build/1.0 (+https://github.com/YoungLordAce/volundr)"

REQUIRED_LINUX_TOOLS: tuple[str, ...] = (
    "7z",
    "psxpackager",
    "squirrel",
    "zarchive",
    "cdecrypt",
    "pkg2zip",
    "xdelta3",
)

# Optional tools installed when present in the volundr-tools manifest
OPTIONAL_LINUX_TOOLS: tuple[str, ...] = (
    "ps3dec",
)

# Single-binary tools that should also be symlinked onto PATH under `/usr/local/bin/`
PATH_SYMLINK_TOOLS: frozenset[str] = frozenset({
    "7z",
    "zarchive",
    "cdecrypt",
    "pkg2zip",
    "xdelta3",
    "ps3dec",
})


def _http_headers() -> dict[str, str]:
    headers = {"User-Agent": USER_AGENT}
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token and token.strip():
        headers["Authorization"] = f"Bearer {token.strip()}"
    return headers


def fetch_manifest(manifest_url: str) -> dict:
    req = urllib.request.Request(manifest_url, headers=_http_headers())
    with urllib.request.urlopen(req, timeout=45.0) as resp:
        return json.loads(resp.read().decode("utf-8"))


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(256 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def verify_sha256(path: Path, expected_hex: str, label: str) -> None:
    expected = expected_hex.strip().lower()
    if not expected:
        raise ValueError(f"Missing expected SHA-256 digest for `{label}`.")
    actual = sha256_file(path).lower()
    if actual != expected:
        raise RuntimeError(
            f"SHA-256 mismatch for `{label}`: expected {expected}, got {actual}"
        )


def safe_extract_zip(zip_path: Path, dest_dir: Path) -> None:
    resolved = dest_dir.resolve()
    resolved.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            norm = info.filename.replace("\\", "/").lstrip("/")
            if not norm:
                continue
            parts = PurePosixPath(norm).parts
            if ".." in parts:
                raise ValueError(f"Unsafe zip entry path: {info.filename!r}")
            target = (resolved / Path(*parts)).resolve()
            if not target.is_relative_to(resolved):
                raise ValueError(f"Zip path escape detected: {info.filename!r}")
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, target.open("wb") as dst:
                shutil.copyfileobj(src, dst, length=256 * 1024)
            unix_mode = (info.external_attr >> 16) & 0o777
            if unix_mode:
                try:
                    target.chmod(unix_mode)
                except OSError:
                    pass


def resolve_platform_tools(manifest: dict, *, platform_key: str = "linux", arch: str = "x64") -> dict[str, dict]:
    platforms = manifest.get("platforms")
    if not isinstance(platforms, dict):
        raise ValueError("Invalid volundr-tools manifest: missing `platforms` object.")
    plat_block = platforms.get(platform_key)
    if not isinstance(plat_block, dict):
        raise ValueError(f"Manifest has no `{platform_key}` entries.")
    arch_block = plat_block.get(arch)
    if not isinstance(arch_block, dict):
        raise ValueError(f"Manifest has no `{platform_key}/{arch}` entries.")
    return arch_block


def _download_file(url: str, dest: Path) -> None:
    req = urllib.request.Request(url, headers=_http_headers())
    with urllib.request.urlopen(req, timeout=180.0) as resp, dest.open("wb") as out:
        shutil.copyfileobj(resp, out, length=256 * 1024)


def install_tools_from_manifest(
    manifest: dict,
    *,
    tools_root: Path,
    bin_dir: Path,
    arch: str = "x64",
    tool_keys: tuple[str, ...] = REQUIRED_LINUX_TOOLS,
    optional_tool_keys: tuple[str, ...] = OPTIONAL_LINUX_TOOLS,
    downloader=_download_file,
) -> dict[str, Path]:
    """Download, SHA-256 verify, extract, and wire up all requested Linux tools."""
    arch_tools = resolve_platform_tools(manifest, platform_key="linux", arch=arch)
    tools_root.mkdir(parents=True, exist_ok=True)
    bin_dir.mkdir(parents=True, exist_ok=True)

    installed: dict[str, Path] = {}
    all_keys = list(tool_keys) + [k for k in optional_tool_keys if k not in tool_keys]
    optional_set = set(optional_tool_keys)
    with tempfile.TemporaryDirectory(prefix="volundr_docker_tools_") as tmp:
        tmp_path = Path(tmp)
        for key in all_keys:
            entry = arch_tools.get(key)
            if not isinstance(entry, dict):
                if key in optional_set:
                    print(f"[volundr-tools] Optional tool `{key}` not present in manifest (`linux/{arch}`) — skipping.")
                    continue
                raise RuntimeError(f"Required tool `{key}` missing from manifest (`linux/{arch}`).")

            url = str(entry["url"])
            expected_sha = str(entry["sha256"])
            filename = str(entry.get("filename") or f"{key}.zip")
            dest_subdir = str(entry.get("dest_subdir") or key).strip("/")
            binary_rel = str(entry["binary"]).replace("\\", "/").lstrip("/")

            arc_path = tmp_path / filename
            print(f"[volundr-tools] Fetching {key} ({entry.get('version', 'unknown')})...")
            downloader(url, arc_path)
            verify_sha256(arc_path, expected_sha, f"{key} ({filename})")

            target_dir = tools_root / dest_subdir
            safe_extract_zip(arc_path, target_dir)

            bin_path = (target_dir / binary_rel).resolve()
            if not bin_path.is_file():
                raise RuntimeError(f"Extracted `{key}` archive, but binary not found: {bin_path}")
            bin_path.chmod(bin_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            installed[key] = bin_path

            if key in PATH_SYMLINK_TOOLS:
                link_path = bin_dir / bin_path.name
                if link_path.exists() or link_path.is_symlink():
                    link_path.unlink()
                link_path.symlink_to(bin_path)

    return installed


def smoke_test_installed(installed: dict[str, Path]) -> None:
    """Quick build-time sanity check that downloaded binaries execute cleanly."""
    checks: list[tuple[str, list[str], Path | None]] = []
    if "7z" in installed:
        checks.append(("7zz", [str(installed["7z"]), "i"], None))
    if "xdelta3" in installed:
        checks.append(("xdelta3", [str(installed["xdelta3"]), "-V"], None))
    if "squirrel" in installed:
        sq = installed["squirrel"]
        checks.append(("squirrel", [str(sq), "--help"], sq.parent.parent))

    for label, cmd, cwd in checks:
        print(f"[volundr-tools] Smoke-testing {label}...")
        proc = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"Smoke test failed for `{label}` (rc={proc.returncode}): {proc.stderr.strip()}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install SHA-256 verified Linux tools from volundr-tools.")
    parser.add_argument(
        "--manifest-url",
        default=os.environ.get("VOLUNDR_TOOLS_MANIFEST_URL") or DEFAULT_MANIFEST_URL,
        help="URL to volundr-tools manifest.json",
    )
    parser.add_argument("--arch", default="x64", help="Target architecture key in manifest (default: x64)")
    parser.add_argument("--tools-root", type=Path, default=Path("/opt/volundr-tools"))
    parser.add_argument("--bin-dir", type=Path, default=Path("/usr/local/bin"))
    parser.add_argument("--skip-smoke-test", action="store_true")
    args = parser.parse_args(argv)

    print(f"[volundr-tools] Loading manifest: {args.manifest_url}")
    manifest = fetch_manifest(args.manifest_url)
    print(f"[volundr-tools] Release tag: {manifest.get('release_tag', 'unknown')}")

    installed = install_tools_from_manifest(
        manifest,
        tools_root=args.tools_root,
        bin_dir=args.bin_dir,
        arch=args.arch,
    )

    if not args.skip_smoke_test:
        smoke_test_installed(installed)

    print(f"[volundr-tools] Installed {len(installed)} verified tools cleanly.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
