"""Unit tests for the optional guided setup script (`setup_volundr.py`)."""

from __future__ import annotations

from pathlib import Path
import hashlib
import shutil
import tempfile
import tomllib
import unittest
from unittest.mock import patch
import urllib.error
import zipfile

import setup_volundr as sm

PROJECT_ROOT = Path(__file__).resolve().parent.parent
EXAMPLE_CONFIG = PROJECT_ROOT / "config.example.toml"


class SetupVolundrTests(unittest.TestCase):
    def test_update_library_root_in_toml_windows_and_linux(self) -> None:
        template = EXAMPLE_CONFIG.read_text(encoding="utf-8")

        win_updated = sm.update_library_root_in_toml(template, "windows", r"D:\My ROMs\Library")
        parsed_win = tomllib.loads(win_updated)
        self.assertEqual(parsed_win["paths"]["windows"]["library_root"], r"D:\My ROMs\Library")
        self.assertEqual(parsed_win["paths"]["linux"]["library_root"], "/mnt/nas/games/library/roms")

        lin_updated = sm.update_library_root_in_toml(
            template, "linux", "smb://my-nas.local/share/roms"
        )
        parsed_lin = tomllib.loads(lin_updated)
        self.assertEqual(
            parsed_lin["paths"]["linux"]["library_root"], "smb://my-nas.local/share/roms"
        )
        self.assertEqual(parsed_lin["paths"]["windows"]["library_root"], r"Z:\games\library\roms")

    def test_setup_config_file_preserves_existing_and_supports_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config.example.toml").write_text(
                EXAMPLE_CONFIG.read_text(encoding="utf-8"), encoding="utf-8"
            )

            # Dry run must not write config.toml
            sm.setup_config_file(
                project_root=root,
                platform_key="windows",
                library_root=r"E:\Games\ROMs",
                interactive=False,
                dry_run=True,
            )
            self.assertFalse((root / "config.toml").exists())

            # Real run writes valid config.toml
            cfg_path = sm.setup_config_file(
                project_root=root,
                platform_key="windows",
                library_root=r"E:\Games\ROMs",
                interactive=False,
                dry_run=False,
            )
            self.assertTrue(cfg_path.is_file())
            parsed = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(parsed["paths"]["windows"]["library_root"], r"E:\Games\ROMs")

            # Existing config.toml must never be overwritten
            cfg_path.write_text("# custom personal config\n", encoding="utf-8")
            sm.setup_config_file(
                project_root=root,
                platform_key="windows",
                library_root=r"F:\ShouldNotOverwrite",
                interactive=False,
                dry_run=False,
            )
            self.assertEqual(cfg_path.read_text(encoding="utf-8"), "# custom personal config\n")

    def test_pick_github_release_asset_excludes_gui_and_matches_cli(self) -> None:
        release = {
            "html_url": "https://github.com/RupertAvery/PSXPackager/releases/tag/v1.8.0",
            "assets": [
                {
                    "name": "PSXPackagerGUI-win-x64.zip",
                    "browser_download_url": "https://example.invalid/gui.zip",
                },
                {
                    "name": "psxpackager-win-x64.zip",
                    "browser_download_url": "https://example.invalid/cli.zip",
                },
            ],
        }
        asset = sm.pick_github_release_asset(
            release,
            (r"psxpackager.*win.*x64.*\.zip$",),
            exclude_patterns=(r"gui",),
        )
        self.assertIsNotNone(asset)
        assert asset is not None
        self.assertEqual(asset.name, "psxpackager-win-x64.zip")
        self.assertEqual(asset.url, "https://example.invalid/cli.zip")

        # Verify `pkg2zip.zip` (lusid1/pkg2zip Windows asset) matches cleanly
        pkg2zip_release = {
            "html_url": "https://github.com/lusid1/pkg2zip/releases/tag/v2.3",
            "assets": [
                {"name": "pkg2zip.zip", "browser_download_url": "https://example.invalid/pkg2zip.zip"},
            ],
        }
        p2z_asset = sm.pick_github_release_asset(
            pkg2zip_release,
            (r"pkg2zip.*win64.*\.zip$", r"^pkg2zip\.zip$", r"pkg2zip.*\.zip$"),
            exclude_patterns=(r"linux", r"mac", r"darwin", r"arm", r"source"),
        )
        self.assertIsNotNone(p2z_asset)
        assert p2z_asset is not None
        self.assertEqual(p2z_asset.name, "pkg2zip.zip")

        # Verify Dolphin JSON update API constructs the official x64 .7z URL
        with patch.object(sm, "_fetch_json", return_value={"shortrev": "2609b"}):
            self.assertEqual(
                sm._find_latest_dolphin_win_url(),
                "https://dl.dolphin-emu.org/releases/2609b/dolphin-2609b-x64.7z",
            )

    def test_safe_extract_zip_blocks_traversal_and_extracts_valid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            good_zip = root / "good.zip"
            with zipfile.ZipFile(good_zip, "w") as zf:
                zf.writestr("pkg/zarchive.exe", b"MZ_FAKE")

            out_good = root / "out_good"
            sm._safe_extract_zip(good_zip, out_good)
            self.assertTrue((out_good / "pkg" / "zarchive.exe").is_file())

            bad_zip = root / "bad.zip"
            with zipfile.ZipFile(bad_zip, "w") as zf:
                zf.writestr("../escape.exe", b"EVIL")

            with self.assertRaises(ValueError):
                sm._safe_extract_zip(bad_zip, root / "out_bad")

    def test_install_selected_tools_skips_present_and_handles_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Pre-populate a fake chdman.exe so it should be skipped
            fake_chdman = root / "tools" / "chdman" / "chdman.exe"
            fake_chdman.parent.mkdir(parents=True)
            fake_chdman.write_bytes(b"FAKE_CHDMAN")

            results = sm.install_selected_tools(
                ["chdman", "psxpackager", "wiiu", "psvita"],
                project_root=root,
                platform_key="windows",
                arch="x64",
                force=False,
                dry_run=True,
            )
            by_id = {r.tool_id: r.status for r in results}
            self.assertEqual(by_id["chdman"], "skipped")
            self.assertEqual(by_id["psxpackager"], "dry-run")
            self.assertEqual(by_id["wiiu/zarchive"], "dry-run")
            self.assertEqual(by_id["wiiu/cdecrypt"], "dry-run")
            self.assertEqual(by_id["psvita/pkg2zip"], "dry-run")

    def test_mirror_manifest_sha256_verification_and_corrupted_hash_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            good_zip = root / "zarchive-linux-x64.zip"
            with zipfile.ZipFile(good_zip, "w") as zf:
                zf.writestr("zarchive", b"\x7fELF_FAKE_ZARCHIVE")
            good_sha = hashlib.sha256(good_zip.read_bytes()).hexdigest()

            self.assertTrue(sm._verify_sha256(good_zip, good_sha))
            self.assertTrue(sm._verify_sha256(good_zip, good_sha.upper()))
            self.assertFalse(sm._verify_sha256(good_zip, "0" * 64))

            manifest = {
                "schema_version": 1,
                "release_tag": "tools-2026.12.03",
                "platforms": {
                    "linux": {
                        "x64": {
                            "zarchive": {
                                "version": "master",
                                "filename": "zarchive-linux-x64.zip",
                                "url": "https://example.invalid/zarchive-linux-x64.zip",
                                "sha256": "deadbeef" * 8,  # deliberately wrong
                                "layout": "single_binary",
                                "binary": "zarchive",
                                "dest_subdir": "wiiu",
                            },
                        },
                    },
                },
            }

            def _fake_download(url: str, dest: Path, label: str) -> Path:
                _ = (url, label)
                shutil.copy2(good_zip, dest)
                return dest

            sm.clear_mirror_manifest_cache()
            with (
                patch.object(sm, "_load_mirror_manifest", return_value=manifest),
                patch.object(sm, "_download_file", side_effect=_fake_download),
            ):
                res = sm._install_tool_from_mirror(
                    tool_id="wiiu/zarchive",
                    manifest_tool_key="zarchive",
                    project_root=root,
                    platform_key="linux",
                    arch="x64",
                    dry_run=False,
                )
            self.assertIsNotNone(res)
            assert res is not None
            self.assertEqual(res.status, "failed")
            self.assertIn("SHA-256", res.detail)
            self.assertFalse((root / "tools" / "wiiu" / "zarchive").exists())

    def test_windows_upstream_http_403_falls_back_to_mirror_automatically(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mirror_zip = root / "zarchive-windows-x64.zip"
            with zipfile.ZipFile(mirror_zip, "w") as zf:
                zf.writestr("zarchive.exe", b"MZ_MIRROR_ZARCHIVE")
            mirror_sha = hashlib.sha256(mirror_zip.read_bytes()).hexdigest()

            manifest = {
                "schema_version": 1,
                "release_tag": "tools-2026.12.03",
                "platforms": {
                    "windows": {
                        "x64": {
                            "zarchive": {
                                "version": "v0.1.2",
                                "filename": "zarchive-windows-x64.zip",
                                "url": "https://example.invalid/zarchive-windows-x64.zip",
                                "sha256": mirror_sha,
                                "layout": "single_binary",
                                "binary": "zarchive.exe",
                                "dest_subdir": "wiiu",
                            },
                        },
                    },
                },
            }

            rate_err = urllib.error.HTTPError(
                "https://api.github.com/repos/Exzap/ZArchive/releases/latest",
                403,
                "rate limit exceeded",
                hdrs=None,
                fp=None,
            )

            def _fake_download(url: str, dest: Path, label: str) -> Path:
                _ = (url, label)
                shutil.copy2(mirror_zip, dest)
                return dest

            with (
                patch.object(sm, "fetch_latest_github_asset", side_effect=rate_err),
                patch.object(sm, "_load_mirror_manifest", return_value=manifest),
                patch.object(sm, "_download_file", side_effect=_fake_download),
                patch.object(sm.shutil, "which", return_value=None),
            ):
                res_list = sm._install_wiiu(root, "windows", "x64", force=False, dry_run=False)

            by_id = {r.tool_id: r for r in res_list}
            self.assertEqual(by_id["wiiu/zarchive"].status, "installed")
            self.assertIn("volundr-tools mirror", by_id["wiiu/zarchive"].detail)
            self.assertEqual((root / "tools" / "wiiu" / "zarchive.exe").read_bytes(), b"MZ_MIRROR_ZARCHIVE")

            # Also verify `--prefer-mirror` skips upstream API calls entirely
            (root / "tools" / "wiiu" / "zarchive.exe").unlink()
            with (
                patch.object(sm, "fetch_latest_github_asset", side_effect=AssertionError("should not call upstream")),
                patch.object(sm, "_load_mirror_manifest", return_value=manifest),
                patch.object(sm, "_download_file", side_effect=_fake_download),
                patch.object(sm.shutil, "which", return_value=None),
            ):
                res_pref = sm._install_simple_cli_tool(
                    tool_id="wiiu/zarchive",
                    manifest_tool_key="zarchive",
                    repo="Exzap/ZArchive",
                    bin_stem="zarchive",
                    dest_dir=root / "tools" / "wiiu",
                    asset_patterns=(r"\.zip$",),
                    project_root=root,
                    platform_key="windows",
                    arch="x64",
                    force=False,
                    dry_run=False,
                    prefer_mirror=True,
                )
            self.assertEqual(res_pref.status, "installed")
            self.assertTrue((root / "tools" / "wiiu" / "zarchive.exe").is_file())

    def test_linux_mirror_first_install_for_static_tools_and_squirrel_and_skip_when_present(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_zips: dict[str, Path] = {}

            def _make_zip(fname: str, entries: dict[str, bytes]) -> tuple[str, str]:
                zp = root / "_zips" / fname
                zp.parent.mkdir(parents=True, exist_ok=True)
                with zipfile.ZipFile(zp, "w") as zf:
                    for k, v in entries.items():
                        zf.writestr(k, v)
                url = f"https://example.invalid/{fname}"
                src_zips[url] = zp
                return url, hashlib.sha256(zp.read_bytes()).hexdigest()

            za_url, za_sha = _make_zip("zarchive-linux-x64.zip", {"zarchive": b"\x7fELF_ZA"})
            cd_url, cd_sha = _make_zip("cdecrypt-linux-x64.zip", {"cdecrypt": b"\x7fELF_CD"})
            p2z_url, p2z_sha = _make_zip("pkg2zip-linux-x64.zip", {"pkg2zip": b"\x7fELF_P2Z"})
            xd_url, xd_sha = _make_zip("xdelta3-linux-x64.zip", {"xdelta3": b"\x7fELF_XD"})
            sq_url, sq_sha = _make_zip(
                "squirrel-linux-x64.zip",
                {
                    "ztools/squirrel": b"\x7fELF_SQ",
                    "zconfig/NSCB_options.cmd": b"rem cfg\n",
                },
            )

            manifest = {
                "schema_version": 1,
                "release_tag": "tools-2026.12.03",
                "platforms": {
                    "linux": {
                        "x64": {
                            "zarchive": {"version": "master", "filename": "zarchive-linux-x64.zip", "url": za_url, "sha256": za_sha, "layout": "single_binary", "binary": "zarchive", "dest_subdir": "wiiu"},
                            "cdecrypt": {"version": "v4.8", "filename": "cdecrypt-linux-x64.zip", "url": cd_url, "sha256": cd_sha, "layout": "single_binary", "binary": "cdecrypt", "dest_subdir": "wiiu"},
                            "pkg2zip": {"version": "2.3", "filename": "pkg2zip-linux-x64.zip", "url": p2z_url, "sha256": p2z_sha, "layout": "single_binary", "binary": "pkg2zip", "dest_subdir": "psvita"},
                            "xdelta3": {"version": "v3.1.0", "filename": "xdelta3-linux-x64.zip", "url": xd_url, "sha256": xd_sha, "layout": "single_binary", "binary": "xdelta3", "dest_subdir": "xdelta3"},
                            "squirrel": {"version": "master", "filename": "squirrel-linux-x64.zip", "url": sq_url, "sha256": sq_sha, "layout": "tree", "binary": "ztools/squirrel", "dest_subdir": "nscb"},
                        },
                    },
                },
            }

            def _fake_download(url: str, dest: Path, label: str) -> Path:
                _ = label
                shutil.copy2(src_zips[url], dest)
                return dest

            with (
                patch.object(sm, "_load_mirror_manifest", return_value=manifest),
                patch.object(sm, "_download_file", side_effect=_fake_download),
                patch.object(sm.shutil, "which", return_value=None),
            ):
                results = sm.install_selected_tools(
                    ["switch", "wiiu", "psvita", "xdelta"],
                    project_root=root,
                    platform_key="linux",
                    arch="x64",
                    force=False,
                    dry_run=False,
                )

            by_id = {r.tool_id: r.status for r in results}
            self.assertEqual(by_id["switch"], "installed")
            self.assertEqual(by_id["wiiu/zarchive"], "installed")
            self.assertEqual(by_id["wiiu/cdecrypt"], "installed")
            self.assertEqual(by_id["psvita/pkg2zip"], "installed")
            self.assertEqual(by_id["xdelta"], "installed")

            self.assertTrue((root / "tools" / "nscb" / "ztools" / "squirrel").is_file())
            self.assertTrue((root / "tools" / "nscb" / "zconfig" / "NSCB_options.cmd").is_file())
            self.assertTrue((root / "tools" / "wiiu" / "zarchive").is_file())
            self.assertTrue((root / "tools" / "wiiu" / "cdecrypt").is_file())
            self.assertTrue((root / "tools" / "psvita" / "pkg2zip").is_file())
            self.assertTrue((root / "tools" / "xdelta3" / "xdelta3").is_file())

            # Re-running without `--force` must skip all already-installed Linux tools
            with (
                patch.object(sm, "_load_mirror_manifest", side_effect=AssertionError("should skip without fetching")),
                patch.object(sm.shutil, "which", return_value=None),
            ):
                results2 = sm.install_selected_tools(
                    ["switch", "wiiu", "psvita", "xdelta"],
                    project_root=root,
                    platform_key="linux",
                    arch="x64",
                    force=False,
                    dry_run=False,
                )
            self.assertTrue(all(r.status == "skipped" for r in results2))


if __name__ == "__main__":
    unittest.main()
