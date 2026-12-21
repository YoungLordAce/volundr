"""Offline unit tests for Völundr's Key/TSV Manager, drop/ auto-install, and beginner notices."""

from __future__ import annotations

import os
from pathlib import Path
import struct
import tempfile
import unittest
import zipfile

from src.config_loader import load_config, save_basic_settings
from src.keys_manager import (
    CTR_AES_KEYS_RELPATH,
    CTR_BOOT9_RELPATH,
    CTR_SEEDDB_RELPATH,
    PSVITA_TOOLS_RELDIR,
    SWITCH_KEYS_RELPATH,
    SWITCH_KEYS_TXT_RELPATH,
    classify_key_or_tsv_file,
    detect_emulator_keys,
    get_key_slot_statuses,
    import_key_files,
    is_recognized_key_or_tsv_drop,
)
from src.router import ingest_target
from src.watcher import expand_dropped_paths, probe_target_snapshot, scan_watch_dir_once

PROJECT_ROOT = Path(__file__).resolve().parent.parent
EXAMPLE_CONFIG = PROJECT_ROOT / "config.example.toml"

_SAMPLE_PROD_KEYS = (
    "master_key_00 = 00112233445566778899AABBCCDDEEFF\n"
    "header_key = 00112233445566778899AABBCCDDEEFF00112233445566778899AABBCCDDEEFF\n"
).encode("utf-8")

_SAMPLE_AES_KEYS = (
    "slot0x2CX=00112233445566778899AABBCCDDEEFF\n"
    "slot0x25KeyX=FFEEDDCCBBAA99887766554433221100\n"
).encode("utf-8")

_SAMPLE_PSV_TSV = (
    "Title ID\tRegion\tName\tPKG direct link\tzRIF\tContent ID\n"
    "PCSE00120\tUS\tPersona 4 Golden\thttp://example.invalid/p4g.pkg\tKO5ifR\tUP0005-PCSE00120_00-0000000000000000\n"
).encode("utf-8")


def _make_fake_seeddb(entry_count: int = 2) -> bytes:
    header = struct.pack("<I12x", entry_count)
    body = b"\x01" * (32 * entry_count)
    return header + body


def _make_encrypted_3ds_base_cia(title_id_hex: str = "0004000000194400") -> bytes:
    """Build a minimal structurally valid CIA-encrypted Base Game `.cia` header + TMD."""
    header_size = 0x2020
    cert_size = 0x40
    tik_size = 0x40
    # TMD with RSA-2048 sig (0x00010004 -> sig block 0x140 bytes) + header (0xC4) + info (0x900) + 1 chunk (0x30)
    tmd = bytearray(0x140 + 0xC4 + 0x900 + 0x30)
    struct.pack_into(">I", tmd, 0, 0x00010004)
    tid_bytes = bytes.fromhex(title_id_hex)
    tmd[0x140 + 0x4C : 0x140 + 0x54] = tid_bytes
    struct.pack_into(">H", tmd, 0x140 + 0x9E, 1)  # content_count = 1
    chunk_off = 0x140 + 0xC4 + 0x900
    struct.pack_into(">I", tmd, chunk_off + 0, 0)       # content_id
    struct.pack_into(">H", tmd, chunk_off + 4, 0)       # cindex = 0
    struct.pack_into(">H", tmd, chunk_off + 6, 0x0001)  # ctype = encrypted!
    struct.pack_into(">Q", tmd, chunk_off + 8, 0x400)   # size

    cia_hdr = bytearray(header_size)
    struct.pack_into("<I", cia_hdr, 0x00, header_size)
    struct.pack_into("<I", cia_hdr, 0x08, cert_size)
    struct.pack_into("<I", cia_hdr, 0x0C, tik_size)
    struct.pack_into("<I", cia_hdr, 0x10, len(tmd))
    struct.pack_into("<Q", cia_hdr, 0x18, 0x400)

    def _pad64(b: bytes) -> bytes:
        rem = len(b) % 0x40
        return b + (b"\x00" * ((0x40 - rem) % 0x40))

    return (
        _pad64(bytes(cia_hdr))
        + _pad64(b"\x00" * cert_size)
        + _pad64(b"\x00" * tik_size)
        + _pad64(bytes(tmd))
        + (b"\xAB" * 0x400)
    )


class KeysManagerTests(unittest.TestCase):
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

    def test_classify_import_zip_bundle_and_reject_invalid_and_zipslip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_dir = root / "downloads"
            src_dir.mkdir()

            prod = src_dir / "prod.keys"
            prod.write_bytes(_SAMPLE_PROD_KEYS)
            boot9 = src_dir / "boot9.bin"
            boot9.write_bytes(b"\x55" * 65536)
            seeddb = src_dir / "seeddb.bin"
            seeddb.write_bytes(_make_fake_seeddb(3))
            psv_tsv = src_dir / "PSV_GAMES.tsv"
            psv_tsv.write_bytes(_SAMPLE_PSV_TSV)
            junk_txt = src_dir / "keys.txt"
            junk_txt.write_text("just a random shopping list\n", encoding="utf-8")

            self.assertIsNotNone(classify_key_or_tsv_file(prod))
            self.assertIsNotNone(classify_key_or_tsv_file(boot9))
            self.assertIsNotNone(classify_key_or_tsv_file(seeddb))
            self.assertIsNotNone(classify_key_or_tsv_file(psv_tsv))
            self.assertIsNone(classify_key_or_tsv_file(junk_txt))

            # Bundle aes_keys.txt + PSV_DLCS.tsv inside a .zip and import alongside loose files
            bundle_zip = src_dir / "keys_bundle.zip"
            with zipfile.ZipFile(bundle_zip, "w") as zf:
                zf.writestr("3ds/aes_keys.txt", _SAMPLE_AES_KEYS)
                zf.writestr("vita/PSV_DLCS.tsv", _SAMPLE_PSV_TSV)
                zf.writestr("readme.txt", b"notes")

            self.assertTrue(is_recognized_key_or_tsv_drop(bundle_zip))

            res = import_key_files([prod, boot9, seeddb, psv_tsv, bundle_zip, junk_txt], root)
            self.assertEqual(len(res.errors), 0)
            self.assertEqual(len(res.skipped), 1)  # junk_txt skipped
            self.assertEqual(len(res.imported), 6)

            self.assertTrue((root / SWITCH_KEYS_RELPATH).is_file())
            self.assertTrue((root / SWITCH_KEYS_TXT_RELPATH).is_file())  # auto-synced!
            self.assertTrue((root / CTR_BOOT9_RELPATH).is_file())
            self.assertTrue((root / CTR_AES_KEYS_RELPATH).is_file())
            self.assertTrue((root / CTR_SEEDDB_RELPATH).is_file())
            self.assertTrue((root / PSVITA_TOOLS_RELDIR / "PSV_GAMES.tsv").is_file())
            self.assertTrue((root / PSVITA_TOOLS_RELDIR / "PSV_DLCS.tsv").is_file())

            # Zip-Slip archive must be rejected cleanly
            evil_zip = src_dir / "evil.zip"
            with zipfile.ZipFile(evil_zip, "w") as zf:
                zf.writestr("../../prod.keys", _SAMPLE_PROD_KEYS)
            res_evil = import_key_files([evil_zip], root)
            self.assertEqual(len(res_evil.imported), 0)
            self.assertEqual(len(res_evil.errors), 1)

    def test_detect_emulator_keys_from_mocked_roots(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            eden_dir = root / "emu_eden" / "keys"
            azahar_dir = root / "emu_azahar" / "sysdata"
            eden_dir.mkdir(parents=True)
            azahar_dir.mkdir(parents=True)

            (eden_dir / "prod.keys").write_bytes(_SAMPLE_PROD_KEYS)
            (azahar_dir / "aes_keys.txt").write_bytes(_SAMPLE_AES_KEYS)
            (azahar_dir / "seeddb.bin").write_bytes(_make_fake_seeddb(1))

            found = detect_emulator_keys(
                root / "proj",
                search_roots=[("Eden", eden_dir), ("Azahar", azahar_dir)],
            )
            self.assertEqual(len(found), 3)
            self.assertEqual({d.emulator for d in found}, {"Eden", "Azahar"})

            # After importing them, a repeat scan skips already-installed slots
            import_key_files([d.classified.source_path for d in found], root / "proj")
            found_again = detect_emulator_keys(
                root / "proj",
                search_roots=[("Eden", eden_dir), ("Azahar", azahar_dir)],
            )
            self.assertEqual(found_again, [])

    def test_drop_auto_installs_keys_and_3ds_missing_keys_emits_action_needed_and_folder_guide(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._make_isolated_config(root)

            # 1. Encrypted 3DS Base Game `.cia` WITHOUT 3DS keys -> `_cia_install/`, `action_required=True`,
            #    plain-English "Not a bad dump!" notice, and `WHAT IS THIS FOLDER.txt` created
            cia_path = root / "drop" / "Conveni Dream (USA) (eShop).cia"
            cia_path.parent.mkdir(parents=True, exist_ok=True)
            cia_path.write_bytes(_make_encrypted_3ds_base_cia("0004000000194400"))

            # Force no 3DS keys in isolated config (even if host user has Azahar installed)
            from dataclasses import replace as dc_replace
            cfg_no_keys = dc_replace(
                cfg,
                binaries=dc_replace(cfg.binaries, ctr_keys=None, ctr_seeddb=None),
            )
            outcome = ingest_target(cia_path, cfg_no_keys, dry_run=False, keep_source=True)
            self.assertTrue(outcome.action_required)
            self.assertTrue(any("Not a bad dump!" in n for n in outcome.user_notices))
            cia_install_dir = cfg.paths.library_root / "3ds" / "_cia_install"
            self.assertTrue((cia_install_dir / "Conveni Dream (USA) (eShop).cia").is_file())
            guide = cia_install_dir / "WHAT IS THIS FOLDER.txt"
            self.assertTrue(guide.is_file())
            self.assertIn("NOT bad dumps", guide.read_text(encoding="utf-8"))

            # Verify PS Vita `_updates_dlc` zip emits a friendly Vita3K Update/DLC tip
            from src.router import _derive_user_notices
            vita_upd_notices, vita_upd_act = _derive_user_notices(
                [cfg.paths.library_root / "psvita" / "_updates_dlc" / "Unit 13 [Update v01.01].zip"],
                cfg,
            )
            self.assertFalse(vita_upd_act)
            self.assertTrue(any("_updates_dlc/" in n and "Vita3K" in n for n in vita_upd_notices))

            # 2. Drop `prod.keys` and `PSV_GAMES.tsv` straight into `drop/` -> auto-installed into `tools/`
            drop_prod = root / "drop" / "prod.keys"
            drop_prod.write_bytes(_SAMPLE_PROD_KEYS)
            drop_tsv = root / "drop" / "PSV_GAMES.tsv"
            drop_tsv.write_bytes(_SAMPLE_PSV_TSV)
            cia_path.unlink()

            outcomes, errs = scan_watch_dir_once(cfg, dry_run=False, verify_stability=False)
            self.assertEqual(errs, 0)
            installed_all = [k for o in outcomes for k in o.keys_installed]
            self.assertEqual(len(installed_all), 2)
            self.assertTrue((root / SWITCH_KEYS_RELPATH).is_file())
            self.assertTrue((root / SWITCH_KEYS_TXT_RELPATH).is_file())
            self.assertTrue((root / PSVITA_TOOLS_RELDIR / "PSV_GAMES.tsv").is_file())

            reloaded = load_config(cfg.config_path)
            slots = {s.slot_id: s for s in get_key_slot_statuses(reloaded)}
            self.assertTrue(slots["switch_keys"].installed)
            self.assertEqual(slots["switch_keys"].state, "ready")
            self.assertEqual(slots["ctr_seeddb"].state, "optional")
            # Only 1 of 3 core PSV TSVs present -> Partial (1/3) instead of Ready ✓
            self.assertEqual(slots["psvita_tsv"].state, "partial")
            self.assertEqual(slots["psvita_tsv"].badge_text, "Partial (1/3)")

            # Adding PSV_UPDATES.tsv + PSV_DLCS.tsv transitions PS Vita slot to Ready ✓
            (root / PSVITA_TOOLS_RELDIR / "PSV_UPDATES.tsv").write_bytes(_SAMPLE_PSV_TSV)
            (root / PSVITA_TOOLS_RELDIR / "PSV_DLCS.tsv").write_bytes(_SAMPLE_PSV_TSV)
            slots_full = {s.slot_id: s for s in get_key_slot_statuses(reloaded)}
            self.assertEqual(slots_full["psvita_tsv"].state, "ready")
            self.assertEqual(slots_full["psvita_tsv"].badge_text, "Ready ✓")

            # Partial aes_keys.txt (missing slot0x3DKeyX) must show Partial (.3ds only), not Ready ✓
            from unittest.mock import patch

            ctr_dir = root / "tools" / "3ds"
            ctr_dir.mkdir(parents=True, exist_ok=True)
            partial_aes = ctr_dir / "aes_keys.txt"
            partial_aes.write_bytes(_SAMPLE_AES_KEYS)
            with patch("src.ctr_decrypt._resolve_boot9_path", return_value=None):
                cfg_partial = dc_replace(reloaded, binaries=dc_replace(reloaded.binaries, ctr_keys=partial_aes))
                slots_ctr = {s.slot_id: s for s in get_key_slot_statuses(cfg_partial)}
            self.assertEqual(slots_ctr["ctr_keys"].state, "partial")
            self.assertEqual(slots_ctr["ctr_keys"].badge_text, "Partial (.3ds only)")

    def test_key_and_tsv_drops_pass_stability_probe_and_verified_scan(self) -> None:
        from dataclasses import replace as dc_replace
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "config.toml"
            cfg_path.write_text(EXAMPLE_CONFIG.read_text(encoding="utf-8"), encoding="utf-8")
            (root / "drop").mkdir(parents=True, exist_ok=True)
            (root / "library").mkdir(parents=True, exist_ok=True)
            cfg = load_config(cfg_path)
            cfg = dc_replace(
                cfg,
                general=dc_replace(
                    cfg.general,
                    stability_poll_seconds=0.01,
                    stability_checks_required=2,
                ),
            )

            drop_prod = root / "drop" / "prod.keys"
            drop_prod.write_bytes(_SAMPLE_PROD_KEYS)
            drop_aes = root / "drop" / "aes_keys.txt"
            drop_aes.write_bytes(_SAMPLE_AES_KEYS)
            drop_tsv = root / "drop" / "PSV_GAMES.tsv"
            drop_tsv.write_bytes(_SAMPLE_PSV_TSV)
            unrelated = root / "drop" / "notes.txt"
            unrelated.write_text("just a note\n", encoding="utf-8")

            for key_file in (drop_prod, drop_aes, drop_tsv):
                ready, sig = probe_target_snapshot(key_file)
                self.assertTrue(ready, f"Expected {key_file.name} to pass probe_target_snapshot")
                self.assertEqual(sig, (1, key_file.stat().st_size))

            ready_other, _ = probe_target_snapshot(unrelated)
            self.assertFalse(ready_other)

            # Full verified scan (`verify_stability=True`) must install all recognized keys/TSVs
            outcomes, errs = scan_watch_dir_once(cfg, dry_run=False, verify_stability=True)
            self.assertEqual(errs, 0)
            installed_all = [k for o in outcomes for k in o.keys_installed]
            self.assertEqual(len(installed_all), 3)
            self.assertTrue((root / SWITCH_KEYS_RELPATH).is_file())
            self.assertTrue((root / SWITCH_KEYS_TXT_RELPATH).is_file())
            self.assertTrue((root / CTR_AES_KEYS_RELPATH).is_file())
            self.assertTrue((root / PSVITA_TOOLS_RELDIR / "PSV_GAMES.tsv").is_file())

            # Folder drag-and-drop must not drop `keys.txt` or `aes_keys.txt` as ignored `.txt` sidecars
            folder_drop = root / "keys_folder"
            folder_drop.mkdir()
            (folder_drop / "keys.txt").write_bytes(_SAMPLE_PROD_KEYS)
            (folder_drop / "aes_keys.txt").write_bytes(_SAMPLE_AES_KEYS)
            (folder_drop / "readme.txt").write_text("ignore me\n", encoding="utf-8")
            batches = expand_dropped_paths([folder_drop], cfg)
            batch_names = {p.name for _, paths, _ in batches for p in paths}
            self.assertEqual(batch_names, {"keys.txt", "aes_keys.txt"})

            # Stability timeout in `scan_watch_dir_once` must increment the returned error count
            stuck_prod = root / "drop" / "prod.keys"
            stuck_prod.write_bytes(_SAMPLE_PROD_KEYS)
            reported_errors: list[tuple[Path, Exception]] = []
            with patch("src.watcher.wait_until_target_stable", return_value=False):
                _, timeout_errs = scan_watch_dir_once(
                    cfg,
                    dry_run=False,
                    verify_stability=True,
                    on_error=lambda p, exc: reported_errors.append((p, exc)),
                )
            self.assertEqual(timeout_errs, 1)
            self.assertEqual(len(reported_errors), 1)
            self.assertEqual(reported_errors[0][0].name, "prod.keys")

    def test_default_emulator_search_roots_include_linux_flatpak_paths(self) -> None:
        from src.keys_manager import _default_emulator_search_roots

        roots = _default_emulator_search_roots()
        by_label = {label: path.as_posix() for label, path in roots}
        expected_flatpaks = {
            "Eden (Flatpak)": "/.var/app/dev.eden_emu.eden/data/eden/keys",
            "Citron (Flatpak)": "/.var/app/org.citron_emu.citron/data/citron/keys",
            "Sudachi (Flatpak)": "/.var/app/org.sudachi_emu.sudachi/data/sudachi/keys",
            "Yuzu (Flatpak)": "/.var/app/org.yuzu_emu.yuzu/data/yuzu/keys",
            "Ryujinx (Flatpak)": "/.var/app/org.ryujinx.Ryujinx/config/Ryujinx/system",
            "Ryujinx / GreemDev (Flatpak)": "/.var/app/io.github.ryubing.Ryujinx/config/Ryujinx/system",
            "Azahar (Flatpak)": "/.var/app/org.azahar_emu.Azahar/data/azahar-emu/sysdata",
            "Citra (Flatpak)": "/.var/app/org.citra_emu.citra/data/citra-emu/sysdata",
            "Lime3DS (Flatpak)": "/.var/app/io.github.lime3ds.Lime3DS/data/lime3ds-emu/sysdata",
        }
        for label, suffix in expected_flatpaks.items():
            self.assertIn(label, by_label)
            self.assertTrue(
                by_label[label].endswith(suffix),
                f"{label} expected suffix {suffix}, got {by_label[label]}",
            )

    def test_missing_key_hold_for_3ds_cia_and_switch_and_watcher_retry(self) -> None:
        """
        Verify `hold_on_missing_key=True` holds encrypted 3DS Base `.cia` and multi-file Switch bundles
        safely in `drop/` (without routing or quarantining), while standalone Switch `.nsp` still routes,
        and `PipelineWatcher.retry_held_batches()` re-queues held jobs cleanly.
        """
        from src.keys_manager import KEY_KIND_CTR_KEYS, KEY_KIND_SWITCH
        from src.router import ingest_switch_bundle
        from src.watcher import PipelineWatcher

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._make_isolated_config(root)
            cfg.paths.watch_dir.mkdir(parents=True, exist_ok=True)

            # 1. Encrypted 3DS Base Game .cia without boot9.bin/aes_keys.txt -> HELD
            cia_path = root / "drop" / "Kirby (USA).cia"
            cia_path.write_bytes(_make_encrypted_3ds_base_cia("0004000000194400"))
            out_3ds = ingest_target(cia_path, cfg, hold_on_missing_key=True)
            self.assertEqual(out_3ds.routed_files, ())
            self.assertEqual(out_3ds.quarantined_files, ())
            self.assertTrue(out_3ds.action_required)
            self.assertEqual(len(out_3ds.missing_keys), 1)
            self.assertEqual(out_3ds.missing_keys[0].key_kind, KEY_KIND_CTR_KEYS)
            self.assertTrue(cia_path.is_file(), "Held 3DS .cia must remain untouched in drop/")

            # 2. Switch Base + Update bundle without prod.keys -> HELD
            sw_base = root / "drop" / "Celeste [01002B30028F6000][v0].nsp"
            sw_upd = root / "drop" / "Celeste [01002B30028F6800][v65536].nsp"
            sw_base.write_bytes(b"PFS0" + b"\x00" * 64)
            sw_upd.write_bytes(b"PFS0" + b"\x00" * 64)
            out_sw = ingest_switch_bundle([sw_base, sw_upd], cfg, hold_on_missing_key=True)
            self.assertEqual(out_sw.routed_files, ())
            self.assertTrue(out_sw.action_required)
            self.assertEqual(len(out_sw.missing_keys), 1)
            self.assertEqual(out_sw.missing_keys[0].key_kind, KEY_KIND_SWITCH)
            self.assertTrue(sw_base.is_file() and sw_upd.is_file())

            # 3. Standalone Switch .nsp without prod.keys -> NOT held (still routes as-is)
            sw_solo = root / "drop" / "Hades [0100535012974000][v0].nsp"
            sw_solo.write_bytes(b"PFS0" + b"\x00" * 64)
            out_solo = ingest_target(sw_solo, cfg, hold_on_missing_key=True)
            self.assertEqual(out_solo.missing_keys, ())
            self.assertEqual(len(out_solo.routed_files), 1)

            # 4. PipelineWatcher held tracking + retry_held_batches()
            watcher = PipelineWatcher(cfg)
            batch = (cia_path.resolve(),)
            watcher._held_for_key[batch] = ("single", out_3ds.missing_keys)
            watcher._held_key_paths.add(cia_path.resolve())
            requeued = watcher.retry_held_batches(key_kinds={KEY_KIND_CTR_KEYS})
            self.assertEqual(requeued, 1)
            self.assertEqual(watcher.job_queue.qsize(), 1)
            self.assertNotIn(cia_path.resolve(), watcher._held_key_paths)

    def test_ps3_redump_key_and_bulk_zip_consolidation(self) -> None:
        """
        Verify loose `.key`, `dkeys.txt`, and bulk Redump PS3 Keys `.zip` packs (containing
        many 16-byte `.key` files) are recognized, consolidated into `tools/ps3/dkeys/dkeys.txt`,
        counted in `get_key_slot_statuses()`, and discoverable by `find_ps3_dkey()`.
        """
        from src.keys_manager import KEY_KIND_PS3_DKEY, is_recognized_key_or_tsv_drop
        from src.ps3_decrypt import find_ps3_dkey

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._make_isolated_config(root)

            # 1. Loose 16-byte `.key` file (Redump format)
            loose_key = root / "Demon's Souls (USA).key"
            loose_key.write_bytes(bytes.fromhex("00112233445566778899AABBCCDDEEFF"))
            self.assertTrue(is_recognized_key_or_tsv_drop(loose_key))
            res_loose = import_key_files([loose_key], root)
            self.assertEqual(len(res_loose.imported), 1)
            self.assertEqual(res_loose.imported[0].kind, KEY_KIND_PS3_DKEY)
            self.assertTrue((root / "tools" / "ps3" / "dkeys" / "Demon's Souls (USA).key").is_file())

            # 2. Bulk Redump PS3 Keys `.zip` with 20 binary `.key` files
            redump_zip = root / "Sony - PlayStation 3 - Keys (20).zip"
            with zipfile.ZipFile(redump_zip, "w") as zf:
                for idx in range(20):
                    raw_16 = bytes([idx] * 16)
                    zf.writestr(f"PS3 Test Game {idx:02d} (USA).key", raw_16)
            self.assertTrue(is_recognized_key_or_tsv_drop(redump_zip))
            res_zip = import_key_files([redump_zip], root)
            self.assertEqual(len(res_zip.imported), 1)
            self.assertEqual(res_zip.imported[0].kind, KEY_KIND_PS3_DKEY)
            self.assertIn("20 keys", res_zip.imported[0].label)

            dkeys_txt = root / "tools" / "ps3" / "dkeys" / "dkeys.txt"
            self.assertTrue(dkeys_txt.is_file())

            # Verify find_ps3_dkey() finds a key from the consolidated dkeys.txt
            fake_iso = root / "PS3 Test Game 07 (USA).iso"
            fake_iso.write_bytes(b"\x00" * 64)
            found_hex, found_src = find_ps3_dkey(fake_iso, cfg)
            self.assertEqual(found_hex, "07" * 16)
            self.assertIsNotNone(found_src)

            # Verify Tools & Keys badge reflects exact key count (1 loose + 20 indexed = 21 keys)
            slots = {s.slot_id: s for s in get_key_slot_statuses(cfg)}
            self.assertEqual(slots[KEY_KIND_PS3_DKEY].state, "ready")
            self.assertIn("21 keys", slots[KEY_KIND_PS3_DKEY].badge_text)

    def test_ps3_redump_7z_pack_bulk_loose_keys_and_ps3_nps_tsv_guidance(self) -> None:
        """
        Verify Redump PS3 Keys `.7z` packs and bulk loose `.key` selections consolidate into
        `tools/ps3/dkeys/dkeys.txt`, while PS3 NoPayStation `.tsv` (PSN RAP DB) is skipped with
        a clear explanation.
        """
        import subprocess
        from src.keys_manager import KEY_KIND_PS3_DKEY, _find_seven_zip_bin, is_recognized_key_or_tsv_drop
        from src.ps3_decrypt import find_ps3_dkey

        sz_bin = _find_seven_zip_bin()
        if sz_bin is None:
            self.skipTest("Requires 7z")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._make_isolated_config(root)

            # 1. Redump PS3 Keys `.7z` pack (`REDKEY/*.key`)
            src_dir = root / "pack_src" / "REDKEY"
            src_dir.mkdir(parents=True)
            for idx in range(15):
                (src_dir / f"Redump PS3 Game {idx:02d} (USA).key").write_bytes(bytes([idx + 1] * 16))

            redump_7z = root / "REDUMP_KEY.7z"
            subprocess.run(
                [str(sz_bin), "a", "-y", str(redump_7z), str(src_dir)],
                check=True,
                capture_output=True,
            )
            self.assertTrue(is_recognized_key_or_tsv_drop(redump_7z, seven_zip_bin=sz_bin))
            res_7z = import_key_files([redump_7z], root, seven_zip_bin=sz_bin)
            self.assertEqual(res_7z.errors, ())
            self.assertEqual(len(res_7z.imported), 1)
            self.assertEqual(res_7z.imported[0].kind, KEY_KIND_PS3_DKEY)
            self.assertIn("15 keys", res_7z.imported[0].label)

            fake_iso = root / "Redump PS3 Game 05 (USA).iso"
            fake_iso.write_bytes(b"\x00" * 64)
            found_hex, _ = find_ps3_dkey(fake_iso, cfg)
            self.assertEqual(found_hex, "06" * 16)

            # 2. Bulk loose `.key` files (>= 10) consolidate into dkeys.txt instead of scattering files
            loose_dir = root / "loose_bulk"
            loose_dir.mkdir()
            loose_paths = []
            for idx in range(12):
                kp = loose_dir / f"Loose PS3 Game {idx:02d} (USA).key"
                kp.write_bytes(bytes([0xA0 + idx] * 16))
                loose_paths.append(kp)
            res_bulk = import_key_files(loose_paths, root)
            self.assertEqual(res_bulk.errors, ())
            self.assertEqual(len(res_bulk.imported), 1)
            self.assertIn("12 keys", res_bulk.imported[0].label)
            self.assertFalse((root / "tools" / "ps3" / "dkeys" / "Loose PS3 Game 00 (USA).key").exists())

            # 3. PS3 NoPayStation `.tsv` (RAP table) is rejected with a specific, helpful message
            ps3_tsv = root / "PS3_GAMES (1).tsv"
            ps3_tsv.write_text(
                "Title ID\tRegion\tName\tPKG direct link\tRAP\tContent ID\n"
                "NPEB00113\tEU\tCall of Duty Classic\thttp://example.invalid/a.pkg\t1763B2473C1553028847437992400021\tEP0002-NPEB00113_00-TEST\n",
                encoding="utf-8",
            )
            self.assertFalse(is_recognized_key_or_tsv_drop(ps3_tsv))
            res_tsv = import_key_files([ps3_tsv], root)
            self.assertEqual(res_tsv.imported, ())
            self.assertEqual(len(res_tsv.skipped), 1)
            self.assertIn("PS3 NoPayStation .tsv", res_tsv.skipped[0][1])

    def test_find_seven_zip_bin_checks_windows_install_dirs(self) -> None:
        """
        Verify `_find_seven_zip_bin()` falls back to standard Windows 7-Zip install directories
        (e.g. `%ProgramFiles%/7-Zip/7z.exe`) when `tools/7z/` is absent and PATH has no 7z binary.
        """
        import os
        from unittest.mock import patch
        import src.keys_manager as km

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_repo_file = root / "src" / "keys_manager.py"
            fake_repo_file.parent.mkdir(parents=True)
            fake_repo_file.write_text("", encoding="utf-8")

            win_7z = root / "ProgramFiles" / "7-Zip" / "7z.exe"
            win_7z.parent.mkdir(parents=True)
            win_7z.write_bytes(b"MZ")

            env_override = {
                "ProgramFiles": str(root / "ProgramFiles"),
                "ProgramFiles(x86)": "",
                "ProgramW6432": "",
                "LOCALAPPDATA": "",
            }
            with (
                patch.object(km, "__file__", str(fake_repo_file)),
                patch.object(km.shutil, "which", return_value=None),
                patch.dict(os.environ, env_override, clear=False),
            ):
                found = km._find_seven_zip_bin(project_root=root)

            self.assertEqual(found, win_7z)


if __name__ == "__main__":
    unittest.main()
