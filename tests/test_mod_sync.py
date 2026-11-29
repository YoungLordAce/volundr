"""Offline unit tests for Völundr's multi-system Mod Sync engine and `main.py sync-mods` CLI."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import main as cli_main
from src.config_loader import load_config, save_basic_settings
from src.mod_sync import (
    BUILTIN_MOD_REPOS,
    MANIFEST_FILENAME,
    ModSyncError,
    default_mods_dir,
    fetch_repo_tree,
    match_repo_mods,
    parse_github_repo_spec,
    presets_for_system,
    scan_owned_games,
    sync_selected_mods,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
EXAMPLE_CONFIG = PROJECT_ROOT / "config.example.toml"


def _make_zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _make_fake_ncsd(title_id_hex: str) -> bytes:
    buf = bytearray(0x200)
    buf[0x100:0x104] = b"NCSD"
    buf[0x108:0x110] = int(title_id_hex, 16).to_bytes(8, "little")
    return bytes(buf)


class ModSyncTests(unittest.TestCase):
    def _make_isolated_config(self, root: Path):
        cfg_file = root / "config.toml"
        cfg_file.write_text(EXAMPLE_CONFIG.read_text(encoding="utf-8"), encoding="utf-8")
        lib_dir = root / "library"
        lib_dir.mkdir(parents=True, exist_ok=True)
        save_basic_settings(
            cfg_file,
            "windows" if os.name == "nt" else "linux",
            watch_dir=str(root / "drop"),
            library_root=str(lib_dir),
            post_process_action="move",
        )
        return load_config(cfg_file)

    def test_repo_spec_parser_and_presets(self) -> None:
        self.assertGreaterEqual(len(presets_for_system("switch")), 5)
        self.assertGreaterEqual(len(presets_for_system("3ds")), 1)
        self.assertGreaterEqual(len(BUILTIN_MOD_REPOS), 6)

        p1 = parse_github_repo_spec("https://github.com/Fl4sh9174/Switch-Emulator-Ultrawide-FPS-Mods")
        self.assertEqual(p1.slug, "Fl4sh9174/Switch-Emulator-Ultrawide-FPS-Mods")
        self.assertEqual(p1.branch, "main")

        p2 = parse_github_repo_spec("SomeUser/Custom-Switch-Mods@dev", system_id="switch")
        self.assertEqual(p2.owner, "SomeUser")
        self.assertEqual(p2.repo, "Custom-Switch-Mods")
        self.assertEqual(p2.branch, "dev")

        with self.assertRaises(ModSyncError):
            parse_github_repo_spec("https://example.com/foo/bar")
        with self.assertRaises(ModSyncError):
            parse_github_repo_spec("not-a-valid-slug")

    def test_switch_and_3ds_library_scanners_ignore_mods_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._make_isolated_config(root)

            # Switch library: tagged .xci, untagged HFS0 .xci, plus ignored _mods & local Mods
            sw_dir = cfg.paths.library_root / "switch"
            sw_dir.mkdir(parents=True)
            (sw_dir / "Metroid Dread [010093801237C000][v131072].xci").write_bytes(b"FAKE_XCI")

            # Untagged .xci carrying a TitleID inside an embedded `<Id>0x...</Id>` tag (update TID normalizes to base!)
            (sw_dir / "Super Mario Odyssey.xci").write_bytes(b"\x00" * 64 + b"<Id>0x0100000000010800</Id>")

            # Must ignore _mods and local Mods folders
            (sw_dir / "_mods").mkdir()
            (sw_dir / "_mods" / "Should Ignore [0100152000022000].xci").write_bytes(b"FAKE")
            (sw_dir / "Mods").mkdir()
            (sw_dir / "Mods" / "Local Thor Mod [0100F2C0115B6000].xci").write_bytes(b"FAKE")

            owned_sw = scan_owned_games("switch", cfg)
            sw_tids = {g.title_id: g.display_name for g in owned_sw}
            self.assertEqual(
                sw_tids,
                {
                    "010093801237C000": "Metroid Dread",
                    "0100000000010000": "Super Mario Odyssey",
                },
            )

            # 3DS library: NCSD .cci (Title ID at offset 0x108) + ignored _cia_install
            ctr_dir = cfg.paths.library_root / "3ds"
            ctr_dir.mkdir(parents=True)
            (ctr_dir / "Pokemon Ultra Sun (USA).cci").write_bytes(_make_fake_ncsd("00040000001B5000"))
            (ctr_dir / "_cia_install").mkdir()
            (ctr_dir / "_cia_install" / "Update.cci").write_bytes(_make_fake_ncsd("0004000E001B5000"))

            owned_3ds = scan_owned_games("3ds", cfg)
            self.assertEqual(len(owned_3ds), 1)
            self.assertEqual(owned_3ds[0].title_id, "00040000001B5000")
            self.assertEqual(owned_3ds[0].display_name, "Pokemon Ultra Sun (USA)")

    def test_etag_cache_fl4sh_zip_ultrawide_filter_and_manifest_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._make_isolated_config(root)
            sw_dir = cfg.paths.library_root / "switch"
            sw_dir.mkdir(parents=True)
            (sw_dir / "Metroid Dread [010093801237C000].xci").write_bytes(b"FAKE")
            (sw_dir / "13 Sentinels [01003FC01670C000].xci").write_bytes(b"FAKE")

            # Fake Fl4sh9174 zip packs (including nested zip like Sonic x Shadow Generations + raw WxH ultrawide)
            inner_sonic_zip = _make_zip_bytes({
                "[60FPS v1.0.1]/exefs/1.0.1.pchtxt": b"@enabled\n00000000 1F2003D5\n",
                "[2580x1080 V1.0.1]/exefs/1.0.1.pchtxt": b"@enabled\n00000004 1F2003D5\n",
                "[2560x1440 v1.0.1]/exefs/1.0.1.pchtxt": b"@enabled\n00000008 1F2003D5\n",
                "[16.10 Ultrawide v1.0.1]/exefs/1.0.1.pchtxt": b"@enabled\n0000000C 1F2003D5\n",
            })
            dread_zip = _make_zip_bytes({
                "Mod info.txt": b"Metroid Dread mods",
                "[60 FPS]/exefs/1.0.0.pchtxt": b"@enabled\n00000000 1F2003D5\n",
                "[21.9 Ultrawide]/exefs/1.0.0.pchtxt": b"@enabled\n00000004 1F2003D5\n",
                "SubGame [010093801237C001].zip": inner_sonic_zip,
            })
            sentinels_uw_only_zip = _make_zip_bytes({
                "Mod info.txt": b"Ultrawide only",
                "[21.9 Ultrawide v1.10]/exefs/1.10.pchtxt": b"@enabled\n",
                "[32.9 Ultrawide v1.10]/exefs/1.10.pchtxt": b"@enabled\n",
            })

            tree_v1 = {
                "truncated": False,
                "tree": [
                    {"type": "blob", "path": "Metroid Dread [010093801237C000][mods].zip", "sha": "aaa111", "size": len(dread_zip)},
                    {"type": "blob", "path": "13 Sentinels [01003FC01670C000][USA][mods].zip", "sha": "bbb222", "size": len(sentinels_uw_only_zip)},
                    {"type": "blob", "path": "Unowned Game [0100DEADBEEF0000][mods].zip", "sha": "ccc333", "size": 100},
                ],
            }
            calls: list[tuple[str, str | None]] = []

            def fake_http_get(url: str, *, etag: str | None = None, timeout: float = 30.0):
                calls.append((url, etag))
                if "git/trees/" in url:
                    if etag == 'W/"etag-v1"':
                        return 304, b"", etag
                    return 200, json.dumps(tree_v1).encode("utf-8"), 'W/"etag-v1"'
                if "Metroid%20Dread" in url:
                    return 200, dread_zip, None
                if "13%20Sentinels" in url:
                    return 200, sentinels_uw_only_zip, None
                raise AssertionError(f"Unexpected URL: {url}")

            preset = presets_for_system("switch")[0]
            cache_dir = root / ".cache" / "mod_sync"
            dest_dir = default_mods_dir(cfg, "switch")

            # First fetch populates ETag cache; second fetch hits 304 Not Modified
            br1, blobs1, cached1 = fetch_repo_tree(preset, cache_dir, http_get=fake_http_get)
            self.assertEqual(br1, "main")
            self.assertFalse(cached1)
            self.assertEqual(len(blobs1), 3)

            br2, blobs2, cached2 = fetch_repo_tree(preset, cache_dir, http_get=fake_http_get)
            self.assertTrue(cached2)
            self.assertEqual(len(blobs2), 3)
            self.assertEqual(calls[1][1], 'W/"etag-v1"')

            owned = scan_owned_games("switch", cfg)
            matches = match_repo_mods(owned, blobs2, preset, br2, dest_dir)
            # Only 2 owned games matched (Unowned Game ignored!)
            self.assertEqual([m.owned_game.title_id for m in matches], ["01003FC01670C000", "010093801237C000"])
            self.assertTrue(all(m.status == "new" for m in matches))

            # Sync with skip_ultrawide=True -> Metroid Dread keeps [60 FPS], drops [21.9 Ultrawide];
            # 13 Sentinels (ultrawide-only) is cleanly skipped without writing an empty folder!
            res = sync_selected_mods(
                matches,
                preset,
                dest_dir,
                cfg,
                layout="readable",
                skip_ultrawide=True,
                http_get=fake_http_get,
            )
            self.assertEqual(len(res.synced_games), 1)
            self.assertEqual(len(res.skipped_games), 1)
            self.assertEqual(len(res.failed_games), 0)

            dread_dir = dest_dir / "Metroid Dread [010093801237C000]"
            self.assertTrue((dread_dir / "[60 FPS]" / "exefs" / "1.0.0.pchtxt").is_file())
            self.assertFalse((dread_dir / "[21.9 Ultrawide]").exists())
            # Nested zip must be extracted, non-16:9 `2580x1080` & `16.10` pruned, 16:9 `2560x1440` & `60FPS` kept
            nested_dir = dread_dir / "SubGame [010093801237C001]"
            self.assertTrue((nested_dir / "[60FPS v1.0.1]" / "exefs" / "1.0.1.pchtxt").is_file())
            self.assertTrue((nested_dir / "[2560x1440 v1.0.1]" / "exefs" / "1.0.1.pchtxt").is_file())
            self.assertFalse((nested_dir / "[2580x1080 V1.0.1]").exists())
            self.assertFalse((nested_dir / "[16.10 Ultrawide v1.0.1]").exists())
            self.assertFalse((dread_dir / "SubGame [010093801237C001].zip").exists())
            self.assertFalse((dest_dir / "13 Sentinels [01003FC01670C000]").exists())
            self.assertTrue((dest_dir / MANIFEST_FILENAME).is_file())

            # Re-match -> Metroid Dread is now `up_to_date`
            matches_after = match_repo_mods(owned, blobs2, preset, br2, dest_dir)
            status_map = {m.owned_game.title_id: m.status for m in matches_after}
            self.assertEqual(status_map["010093801237C000"], "up_to_date")
            self.assertEqual(status_map["01003FC01670C000"], "new")

            # Simulate upstream SHA change -> status becomes `update`
            blobs_v2 = [
                type(b)(path=b.path, sha=("aaa999" if "Metroid" in b.path else b.sha), size=b.size)
                for b in blobs2
            ]
            matches_upd = match_repo_mods(owned, blobs_v2, preset, br2, dest_dir)
            upd_map = {m.owned_game.title_id: m.status for m in matches_upd}
            self.assertEqual(upd_map["010093801237C000"], "update")

    def test_stevensnd_exefs_normalization_3ds_cheats_zipslip_and_cli_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._make_isolated_config(root)

            # Switch game for StevensND loose `.pchtxt` normalization + titleid direct layout
            sw_dir = cfg.paths.library_root / "switch"
            sw_dir.mkdir(parents=True)
            (sw_dir / "Advance Wars [0100300012F2A000].xci").write_bytes(b"FAKE")

            stevens_preset = parse_github_repo_spec("StevensND/switch-port-mods", system_id="switch")
            stevens_blobs = [
                type("B", (), {})  # replaced below via fetch_repo_tree mock
            ]
            del stevens_blobs

            stevens_tree = {
                "truncated": False,
                "tree": [
                    {"type": "blob", "path": "Advance Wars/[0100300012F2A000]/60fps/1.0.0.pchtxt", "sha": "s1", "size": 24},
                    {"type": "blob", "path": "Advance Wars/[0100300012F2A000]/readme.md", "sha": "s2", "size": 10},
                ],
            }

            def fake_stevens_http(url: str, *, etag: str | None = None, timeout: float = 30.0):
                if "git/trees/" in url:
                    return 200, json.dumps(stevens_tree).encode("utf-8"), None
                if url.endswith(".pchtxt"):
                    return 200, b"@enabled\n0010 1F2003D5\n", None
                return 200, b"# README\n", None

            br, blobs, _ = fetch_repo_tree(stevens_preset, root / ".cache", http_get=fake_stevens_http)
            owned_sw = scan_owned_games("switch", cfg)
            matches = match_repo_mods(owned_sw, blobs, stevens_preset, br, root / "load")
            res = sync_selected_mods(
                matches,
                stevens_preset,
                root / "load",
                cfg,
                layout="titleid",
                http_get=fake_stevens_http,
            )
            self.assertEqual(len(res.synced_games), 1)
            # Loose `60fps/1.0.0.pchtxt` MUST be normalized to `0100300012F2A000/60fps/exefs/1.0.0.pchtxt`
            self.assertTrue((root / "load" / "0100300012F2A000" / "60fps" / "exefs" / "1.0.0.pchtxt").is_file())

            # 3DS Reshiban cheat file -> direct `cheats/<TID>.txt` in `titleid` layout
            ctr_dir = cfg.paths.library_root / "3ds"
            ctr_dir.mkdir(parents=True)
            (ctr_dir / "Pokemon Ultra Sun.cci").write_bytes(_make_fake_ncsd("00040000001B5000"))

            ctr_preset = presets_for_system("3ds")[0]
            ctr_tree = {
                "truncated": False,
                "tree": [
                    {"type": "blob", "path": "Cheats/Pokemon Ultra Sun (USA)/00040000001B5000.txt", "sha": "c1", "size": 30},
                ],
            }

            def fake_3ds_http(url: str, *, etag: str | None = None, timeout: float = 30.0):
                if "git/trees/" in url:
                    return 200, json.dumps(ctr_tree).encode("utf-8"), None
                return 200, b"[60 FPS]\nD3000000 00000000\n", None

            br3, blobs3, _ = fetch_repo_tree(ctr_preset, root / ".cache", http_get=fake_3ds_http)
            owned_3ds = scan_owned_games("3ds", cfg)
            m3 = match_repo_mods(owned_3ds, blobs3, ctr_preset, br3, root / "azahar_out")
            r3 = sync_selected_mods(m3, ctr_preset, root / "azahar_out", cfg, layout="titleid", http_get=fake_3ds_http)
            self.assertEqual(len(r3.synced_games), 1)
            self.assertTrue((root / "azahar_out" / "cheats" / "00040000001B5000.txt").is_file())

            # Zip-Slip inside a malicious mod zip must fail safely without escaping staging
            evil_zip = _make_zip_bytes({"../../evil.txt": b"pwn"})
            evil_tree = {
                "truncated": False,
                "tree": [{"type": "blob", "path": "Advance Wars [0100300012F2A000][mods].zip", "sha": "e1", "size": len(evil_zip)}],
            }

            def fake_evil_http(url: str, *, etag: str | None = None, timeout: float = 30.0):
                if "git/trees/" in url:
                    return 200, json.dumps(evil_tree).encode("utf-8"), None
                return 200, evil_zip, None

            br_e, blobs_e, _ = fetch_repo_tree(
                parse_github_repo_spec("Evil/Mods@main", "switch"),
                root / ".cache",
                http_get=fake_evil_http,
            )
            m_e = match_repo_mods(owned_sw, blobs_e, parse_github_repo_spec("Evil/Mods@main", "switch"), br_e, root / "evil_out")
            r_e = sync_selected_mods(
                m_e,
                parse_github_repo_spec("Evil/Mods@main", "switch"),
                root / "evil_out",
                cfg,
                http_get=fake_evil_http,
            )
            self.assertEqual(len(r_e.synced_games), 0)
            self.assertEqual(len(r_e.failed_games), 1)
            self.assertFalse((root / "evil.txt").exists())

            # CLI `main.py sync-mods --dry-run` smoke test (mocked HTTP)
            with patch("src.mod_sync._http_get", side_effect=fake_3ds_http):
                rc = cli_main.main([
                    "--config", str(cfg.config_path),
                    "sync-mods",
                    "--system", "3ds",
                    "--dry-run",
                ])
            self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
