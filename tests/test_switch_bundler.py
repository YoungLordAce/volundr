"""Unit and integration tests for Switch TitleID family bundling (`src/switch_bundler.py`)."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from src.config_loader import load_config
from src.identifier import identify_directory
from src.models import ConversionArtifact, PostProcessAction
from src.router import ingest_switch_bundle
from src.switch_bundler import (
    SwitchContentRole,
    classify_switch_title_id,
    extract_title_ids_from_pfs0_bytes,
    group_candidates_with_switch_families,
    has_explicit_addon_only_tag,
    probe_switch_source,
)
from src.watcher import scan_watch_dir_once

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = PROJECT_ROOT / "config.example.toml"


def _build_minimal_pfs0_with_tik(rights_id_hex32: str) -> bytes:
    """Build a binary-accurate `PFS0` header containing `<rights_id>.tik` in its string table."""
    tik_name = f"{rights_id_hex32.lower()}.tik\x00".encode("ascii")
    nca_name = b"00112233445566778899aabbccddeeff.nca\x00"
    str_table = tik_name + nca_name
    num_files = 2
    header = bytearray(16 + num_files * 24 + len(str_table))
    header[0:4] = b"PFS0"
    header[4:8] = num_files.to_bytes(4, "little")
    header[8:12] = len(str_table).to_bytes(4, "little")
    # Entry 0 points to str_table offset 0 (`<rights_id>.tik`)
    # Entry 1 points to str_table offset len(tik_name)
    entry1_off = 16 + 24
    header[entry1_off + 16 : entry1_off + 20] = len(tik_name).to_bytes(4, "little")
    header[16 + num_files * 24 :] = str_table
    return bytes(header)


class SwitchBundlerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.base_config = load_config(CONFIG_PATH)

    def _make_isolated_config(self, root: Path):
        drop = root / "drop"
        staging = root / ".staging"
        processed = root / "processed"
        quarantine = root / "quarantine"
        nas = root / "mock_nas_roms"
        for d in (drop, staging, processed, quarantine, nas):
            d.mkdir(parents=True, exist_ok=True)

        new_paths = replace(
            self.base_config.paths,
            watch_dir=drop,
            staging_dir=staging,
            processed_dir=processed,
            quarantine_dir=quarantine,
            library_root=nas,
            raw_library_root=str(nas),
        )
        new_general = replace(
            self.base_config.general,
            post_process_action=PostProcessAction.MOVE,
            stability_poll_seconds=0.02,
            stability_checks_required=1,
            min_free_staging_gb=0.01,
        )
        return replace(self.base_config, paths=new_paths, general=new_general)

    def test_horizon_os_title_id_family_math_and_pfs0_tik(self) -> None:
        # Cult of the Lamb exact TitleIDs
        self.assertEqual(
            classify_switch_title_id("01002E7016C46000"),
            ("01002E7016C46000", SwitchContentRole.BASE),
        )
        self.assertEqual(
            classify_switch_title_id("01002E7016C46800"),
            ("01002E7016C46000", SwitchContentRole.UPDATE),
        )
        for dlc_idx in range(1, 6):
            self.assertEqual(
                classify_switch_title_id(f"01002E7016C4700{dlc_idx}"),
                ("01002E7016C46000", SwitchContentRole.DLC),
            )
        # High-index DLC (`+0x1800`) must still classify as DLC, NOT Update!
        self.assertEqual(
            classify_switch_title_id("01002E7016C47800"),
            ("01002E7016C46000", SwitchContentRole.DLC),
        )

        # NSCB tag check
        self.assertTrue(has_explicit_addon_only_tag("Cult of the Lamb [01002E7016C47005]  (5D).xci"))
        self.assertFalse(
            has_explicit_addon_only_tag("Cult of the Lamb [01002E7016C46000] [v1966080] (1G+1U+5D).xci")
        )

        # Binary PFS0 `.tik` extraction when filename lacks `[0100...]`
        pfs0_bytes = _build_minimal_pfs0_with_tik("01002E7016C46800000000000000000D")
        self.assertEqual(extract_title_ids_from_pfs0_bytes(pfs0_bytes), ("01002E7016C46800",))

        # Binary PFS0 ticketless `cnmt.xml` extraction (e.g. Fire Emblem Three Houses)
        xml_content = b'<?xml version="1.0"?><ContentMeta><Type>Application</Type><Id>0x010055d009f78000</Id></ContentMeta>'
        pfs0_with_xml = bytearray(b"PFS0\x01\x00\x00\x00\x00\x00\x00\x00" + b"\x00" * 32 + xml_content)
        pfs0_with_xml[4:8] = (1).to_bytes(4, "little")
        pfs0_with_xml[8:12] = (10).to_bytes(4, "little")
        self.assertEqual(extract_title_ids_from_pfs0_bytes(bytes(pfs0_with_xml)), ("010055D009F78000",))

    def test_multi_game_switch_directory_does_not_falsely_merge_unrelated_games(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sw_lib = Path(tmp)
            (sw_lib / "Cult of the Lamb [01002E7016C46000].xci").write_bytes(b"HEAD" * 64)
            (sw_lib / "Mario Kart 8 Deluxe [0100152000022000].xci").write_bytes(b"HEAD" * 64)

            items = identify_directory(sw_lib)
            self.assertEqual(len(items), 2)
            self.assertFalse(any(i.is_multifile_switch for i in items))

    def test_cross_archive_grouping_orphan_deferral_and_unified_merge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._make_isolated_config(Path(tmp))
            drop = cfg.paths.watch_dir
            nas_switch = cfg.paths.library_root / "switch"
            nas_switch.mkdir(parents=True, exist_ok=True)

            # 1. Drop ONLY the 5-DLC zip + Update .nsp first (Base game missing!)
            dlc_zip = drop / "Cult of the Lamb (5 DLCs).zip"
            with zipfile.ZipFile(dlc_zip, "w") as zf:
                for i in range(1, 6):
                    zf.writestr(f"DLC {i} [01002E7016C4700{i}][v0].nsp", b"PFS0" * 64)
                zf.writestr("Axekin.desktop", b"[Desktop Entry]\nURL=https://example.com\n")

            upd_nsp = drop / "Cult of the Lamb [01002E7016C46800][v1966080](axekin.com).nsp"
            upd_nsp.write_bytes(b"PFS0" * 128)

            info_dlc = probe_switch_source(dlc_zip, cfg)
            self.assertIsNotNone(info_dlc)
            assert info_dlc is not None
            self.assertEqual(info_dlc.primary_family_id, "01002E7016C46000")
            self.assertTrue(info_dlc.is_addon_only)

            # Scan while Base game is absent -> must defer safely without routing `(5D).xci`!
            outcomes_defer, errs_defer = scan_watch_dir_once(cfg, dry_run=False, verify_stability=False)
            self.assertEqual(errs_defer, 0)
            self.assertEqual(len(outcomes_defer), 1)
            self.assertEqual(outcomes_defer[0].routed_files, ())
            self.assertEqual(outcomes_defer[0].quarantined_files, ())
            self.assertTrue(outcomes_defer[0].post_action_taken.startswith("deferred"))
            self.assertTrue(dlc_zip.exists())
            self.assertTrue(upd_nsp.exists())
            self.assertEqual(list(nas_switch.iterdir()), [])

            # 2. Pre-seed NAS with the 3 split files from an older split run to verify auto-replacement
            old_bad_xci = nas_switch / "Cult of the Lamb [01002E7016C47005]  (5D).xci"
            old_upd_nsp = nas_switch / "Cult of the Lamb [01002E7016C46800](axekin.com).nsp"
            old_base_nsp = nas_switch / "Cult of the Lamb [01002E7016C46000](axekin.com).nsp"
            for old_f in (old_bad_xci, old_upd_nsp, old_base_nsp):
                old_f.write_bytes(b"OLD_SPLIT_FILE" * 32)

            # 3. Now Base game archive arrives in `drop/` alongside an unrelated Switch game!
            base_zip = drop / "Cult_of_the_Lamb_[01002E7016C46000][v0](axekin.com).zip"
            with zipfile.ZipFile(base_zip, "w") as zf:
                zf.writestr(
                    "Cult of the Lamb [01002E7016C46000][v0](axekin.com).nsp",
                    b"PFS0_BASE_PAYLOAD" * 128,
                )
                zf.writestr("Axekin.desktop", b"[Desktop Entry]\nURL=https://example.com\n")

            mk8_nsp = drop / "Mario Kart 8 [0100152000022000][v0].nsp"
            mk8_nsp.write_bytes(b"PFS0_MK8" * 64)

            batches = group_candidates_with_switch_families(
                sorted(drop.iterdir(), key=lambda p: p.name.lower()),
                cfg,
            )
            self.assertEqual(len(batches), 2)
            # First batch should be the 3 Cult of the Lamb items ordered `[Base, Update, DLC]`
            self.assertEqual(batches[0], [base_zip.resolve(), upd_nsp.resolve(), dlc_zip.resolve()])
            self.assertEqual(batches[1], [mk8_nsp.resolve()])

            merged_calls = []

            def _fake_convert(item, job_dir: Path, _config):
                merged_calls.append(item)
                if item.is_multifile_switch:
                    out_xci = job_dir / "Cult of the Lamb [01002E7016C46000] [v1966080] (1G+1U+5D).xci"
                    out_xci.write_bytes(b"UNIFIED_XCI_IMAGE" * 256)
                    return ConversionArtifact(
                        system_id="switch",
                        output_files=(out_xci,),
                        converted=True,
                        tool_used="squirrel",
                    )
                return ConversionArtifact(
                    system_id="switch",
                    output_files=(item.primary_file,),
                    converted=False,
                )

            with patch("src.router.convert_identified_item", side_effect=_fake_convert):
                outcomes, errs = scan_watch_dir_once(cfg, dry_run=False, verify_stability=False)

            self.assertEqual(errs, 0)
            self.assertEqual(len(outcomes), 2)
            cotl_out = outcomes[0]

            # Verify Base (`01002E7016C46000`) was passed as primary + 6 companions (1 Update + 5 DLCs)
            self.assertTrue(merged_calls[0].is_multifile_switch)
            self.assertIn("01002E7016C46000", merged_calls[0].primary_file.name)
            self.assertEqual(len(merged_calls[0].companion_files), 6)

            # Verify unified `.xci` is on NAS, zero `.desktop` quarantined, and all 3 split files replaced!
            unified_nas = nas_switch / "Cult of the Lamb [01002E7016C46000] [v1966080] (1G+1U+5D).xci"
            self.assertTrue(unified_nas.is_file())
            self.assertEqual(cotl_out.quarantined_files, ())
            self.assertEqual(len(cotl_out.superseded_files), 3)
            self.assertFalse(old_bad_xci.exists())
            self.assertFalse(old_upd_nsp.exists())
            self.assertFalse(old_base_nsp.exists())

            # Verify all 3 Cult of the Lamb source items moved to `processed/`
            for src_name in (base_zip.name, upd_nsp.name, dlc_zip.name):
                self.assertTrue((cfg.paths.processed_dir / src_name).is_file())
            self.assertEqual(list(cfg.paths.staging_dir.iterdir()), [])

    def test_nas_base_donor_pulled_and_protected_when_drop_dlc_tagged_with_base_tid(self) -> None:
        """
        Verify that when dropped DLC archives are tagged with the Base game's TitleID
        in their filename (e.g. `[3 DLCs][0100606026F12000].zip`), the pipeline:
          1. Recognizes them as add-ons, NOT Base games.
          2. Pulls the existing Base game from the NAS as a donor.
          3. Protects the Base game from ever being deleted by an add-on-only (0G) output.
        """
        with tempfile.TemporaryDirectory() as tmp_root:
            cfg = self._make_isolated_config(Path(tmp_root))
            drop = cfg.paths.watch_dir
            nas_switch = cfg.paths.library_root / "switch"
            nas_switch.mkdir(parents=True, exist_ok=True)

            # NAS already has the Base game (v0)
            nas_base = nas_switch / "Final Fantasy Resonance [0100606026F12000][v0].nsp"
            nas_base.write_bytes(b"EXISTING_NAS_BASE_GAME" * 512)

            # Drop has an Update archive
            upd_zip = drop / "Final Fantasy Resonance [0100606026F12800].zip"
            with zipfile.ZipFile(upd_zip, "w") as zf:
                zf.writestr(
                    "Final Fantasy Resonance [0100606026F12800][v65536].nsp",
                    _build_minimal_pfs0_with_tik("0100606026F128000000000000000000"),
                )

            # Drop has a DLC archive tagged with Base TID in brackets and `[3 DLCs]` in name
            dlc_zip = drop / "Final Fantasy Resonance [3 DLCs][0100606026F12000].zip"
            with zipfile.ZipFile(dlc_zip, "w") as zf:
                zf.writestr(
                    "Final Fantasy Resonance [DLC - Pack 1][0100606026F12000].nsp",
                    _build_minimal_pfs0_with_tik("0100606026F130010000000000000000"),
                )
                zf.writestr(
                    "Final Fantasy Resonance [DLC - Pack 2][0100606026F12000].nsp",
                    _build_minimal_pfs0_with_tik("0100606026F130020000000000000000"),
                )

            merged_calls = []

            def _fake_convert(item, job_dir: Path, _config):
                merged_calls.append(item)
                # Output unified (1G+1U+2D).xci
                out_xci = job_dir / "Final Fantasy Resonance [0100606026F12000] [v65536] (1G+1U+2D).xci"
                out_xci.write_bytes(b"UNIFIED_FINAL_FANTASY_XCI" * 512)
                return ConversionArtifact(
                    system_id="switch",
                    output_files=(out_xci,),
                    converted=True,
                    tool_used="squirrel",
                )

            with patch("src.router.convert_identified_item", side_effect=_fake_convert):
                outcomes, errs = scan_watch_dir_once(cfg, dry_run=False, verify_stability=False)

            self.assertEqual(errs, 0)
            self.assertEqual(len(outcomes), 1)

            # Verify the NAS Base donor was pulled into staging and included in merge
            self.assertEqual(len(merged_calls), 1)
            id_item = merged_calls[0]
            all_files = [id_item.primary_file, *id_item.companion_files]
            self.assertTrue(any("nas_donor" in str(p) or "[v0]" in p.name for p in all_files))

            # Verify the unified XCI was routed and the old standalone base NSP replaced
            unified_nas = nas_switch / "Final Fantasy Resonance [0100606026F12000] [v65536] (1G+1U+2D).xci"
            self.assertTrue(unified_nas.is_file())
            self.assertFalse(nas_base.exists())

    def test_addon_only_output_never_deletes_nas_base_game(self) -> None:
        """
        Verify that if an add-on only container (0G, e.g. `(1U+2D)`) is produced,
        the safety guard in router.py prevents deleting the existing Base game on the NAS.
        """
        with tempfile.TemporaryDirectory() as tmp_root:
            cfg = self._make_isolated_config(Path(tmp_root))
            drop = cfg.paths.watch_dir
            nas_switch = cfg.paths.library_root / "switch"
            nas_switch.mkdir(parents=True, exist_ok=True)

            nas_base = nas_switch / "Game [0100606026F12000][v0].nsp"
            nas_base.write_bytes(b"EXISTING_NAS_BASE_GAME" * 512)

            upd_zip = drop / "Game [0100606026F12800].zip"
            with zipfile.ZipFile(upd_zip, "w") as zf:
                zf.writestr(
                    "Game [0100606026F12800][v65536].nsp",
                    _build_minimal_pfs0_with_tik("0100606026F128000000000000000000"),
                )

            # Fake conversion returns an add-on-only file (1U) without base game
            def _fake_convert_addon_only(item, job_dir: Path, _config):
                out_xci = job_dir / "Game [0100606026F12800] (1U).xci"
                out_xci.write_bytes(b"ADDON_ONLY_IMAGE" * 256)
                return ConversionArtifact(
                    system_id="switch",
                    output_files=(out_xci,),
                    converted=True,
                    tool_used="squirrel",
                )

            with patch("src.router.convert_identified_item", side_effect=_fake_convert_addon_only):
                outcomes, errs = scan_watch_dir_once(cfg, dry_run=False, verify_stability=False)

            self.assertEqual(errs, 0)
            self.assertEqual(len(outcomes), 1)

            # The add-on only file was routed, BUT the Base game on the NAS was PROTECTED and NOT deleted!
            self.assertTrue((nas_switch / "Game [0100606026F12800] (1U).xci").is_file())
            self.assertTrue(nas_base.is_file(), "Base game on NAS must NEVER be deleted by an addon-only output!")

    def test_bounded_lru_caches_on_probe_switch_source_and_find_nas_switch_family_files(self) -> None:
        from src.switch_bundler import (
            _extract_switch_tids_cached,
            _find_nas_switch_family_files_cached,
            _probe_switch_file_cached,
            find_nas_switch_family_files,
        )

        self.assertEqual(_extract_switch_tids_cached.cache_info().maxsize, 4096)
        self.assertEqual(_probe_switch_file_cached.cache_info().maxsize, 4096)
        self.assertEqual(_find_nas_switch_family_files_cached.cache_info().maxsize, 64)

        with tempfile.TemporaryDirectory() as tmp_root:
            cfg = self._make_isolated_config(Path(tmp_root))
            drop = cfg.paths.watch_dir
            nas_switch = cfg.paths.library_root / "switch"
            nas_switch.mkdir(parents=True, exist_ok=True)

            upd_zip = drop / "CacheTest [0100AAA000000800].zip"
            with zipfile.ZipFile(upd_zip, "w") as zf:
                zf.writestr(
                    "CacheTest [0100AAA000000800][v65536].nsp",
                    _build_minimal_pfs0_with_tik("0100AAA0000008000000000000000000"),
                )

            _probe_switch_file_cached.cache_clear()
            _find_nas_switch_family_files_cached.cache_clear()

            with patch("src.switch_bundler.list_archive_entries", wraps=__import__("src.archive_handler", fromlist=["list_archive_entries"]).list_archive_entries) as spy_list:
                info1 = probe_switch_source(upd_zip, cfg)
                info2 = probe_switch_source(upd_zip, cfg)
                self.assertEqual(info1, info2)
                self.assertEqual(spy_list.call_count, 1)
                self.assertEqual(_probe_switch_file_cached.cache_info().hits, 1)

            # Repeated NAS family polls on unchanged directory must hit `_find_nas_switch_family_files_cached`
            donor1, matches1 = find_nas_switch_family_files(nas_switch, "0100AAA000000000", cfg)
            donor2, matches2 = find_nas_switch_family_files(nas_switch, "0100AAA000000000", cfg)
            self.assertIsNone(donor1)
            self.assertEqual(matches1, [])
            self.assertEqual(donor2, donor1)
            self.assertEqual(matches2, matches1)
            self.assertGreaterEqual(_find_nas_switch_family_files_cached.cache_info().hits, 1)

            # Adding a Base donor to `nas_switch` must automatically invalidate the directory signature and find it
            nas_base = nas_switch / "CacheTest [0100AAA000000000][v0].nsp"
            nas_base.write_bytes(_build_minimal_pfs0_with_tik("0100AAA0000000000000000000000000"))
            donor3, matches3 = find_nas_switch_family_files(nas_switch, "0100AAA000000000", cfg)
            self.assertEqual(donor3, nas_base)
            self.assertEqual(matches3, [nas_base])

    def test_hybrid_folder_with_untagged_nointro_xci_archive_and_loose_update_dlc(self) -> None:
        """
        Verify a Switch release folder mixing an untagged No-Intro Base `.xci` archive,
        a loose scene Update `.nsp` in a subfolder, a loose `(DLC).nsp`, and `.json`/`.jpg`/`.html`
        sidecars recognizes `has_base == True` and merges all 3 with the Base `.xci` first.
        """
        with tempfile.TemporaryDirectory() as tmp_root:
            cfg = self._make_isolated_config(Path(tmp_root))
            drop = cfg.paths.watch_dir
            nas_switch = cfg.paths.library_root / "switch"
            nas_switch.mkdir(parents=True, exist_ok=True)

            rel_dir = drop / "Sea of Stars (USA, Europe) (Rev 1)"
            upd_sub = rel_dir / "Sea_of_Stars_Update_v2.0.59001_NSW-VENOM"
            covers_sub = rel_dir / "imgs" / "covers"
            upd_sub.mkdir(parents=True, exist_ok=True)
            covers_sub.mkdir(parents=True, exist_ok=True)

            # 1. Untagged No-Intro Base `.xci` inside archive
            base_arc = rel_dir / "Sea of Stars (USA, Europe) (Rev 1).zip"
            with zipfile.ZipFile(base_arc, "w") as zf:
                zf.writestr("Sea of Stars (USA, Europe) (Rev 1).xci", b"XCI_BASE_CARTRIDGE_DUMP" * 256)

            # 2. Loose DLC `.nsp` (`01008C0016545001`)
            dlc_nsp = rel_dir / "Sea of Stars - Throes of the Watchmaker (World) (v524288) (DLC).nsp"
            dlc_nsp.write_bytes(_build_minimal_pfs0_with_tik("01008C00165450010000000000000000"))

            # 3. Loose Update `.nsp` (`01008C0016544800`) inside scene subfolder
            upd_nsp = upd_sub / "v-sea_of_stars_v786432.nsp"
            upd_nsp.write_bytes(_build_minimal_pfs0_with_tik("01008C00165448000000000000000000"))

            # 4. Sidecars that must be ignored
            (rel_dir / "BLUEROMS.WS.html").write_text("<html></html>", encoding="utf-8")
            (rel_dir / "metadata.json").write_text('{"platform": "switch"}', encoding="utf-8")
            (covers_sub / "cover1.jpg").write_bytes(b"\xff\xd8\xff\xe0JFIF")
            (upd_sub / "v-sea_of_stars_v786432.nfo").write_text("NFO", encoding="utf-8")

            info = probe_switch_source(rel_dir, cfg)
            self.assertIsNotNone(info)
            assert info is not None
            self.assertEqual(info.primary_family_id, "01008C0016544000")
            self.assertTrue(info.has_base)
            self.assertFalse(info.is_addon_only)
            self.assertEqual(info.package_count, 3)

            merged_items = []

            def _fake_convert(item, job_dir: Path, _config):
                merged_items.append(item)
                out_xci = job_dir / "Sea of Stars [01008C0016544000] [v786432] (1G+1U+1D).xci"
                out_xci.write_bytes(b"MERGED_SEA_OF_STARS_XCI" * 256)
                return ConversionArtifact(
                    system_id="switch",
                    output_files=(out_xci,),
                    converted=True,
                    tool_used="squirrel",
                )

            with patch("src.router.convert_identified_item", side_effect=_fake_convert):
                outcomes, errs = scan_watch_dir_once(cfg, dry_run=False, verify_stability=False)

            self.assertEqual(errs, 0)
            self.assertEqual(len(outcomes), 1)
            self.assertEqual(len(merged_items), 1)

            # Base `.xci` must be ordered first (`primary_file`), followed by Update `.nsp`, then DLC `.nsp`
            id_item = merged_items[0]
            self.assertEqual(id_item.primary_file.name, "Sea of Stars (USA, Europe) (Rev 1).xci")
            self.assertEqual(len(id_item.companion_files), 2)
            self.assertEqual(id_item.companion_files[0].name, "v-sea_of_stars_v786432.nsp")
            self.assertEqual(
                id_item.companion_files[1].name,
                "Sea of Stars - Throes of the Watchmaker (World) (v524288) (DLC).nsp",
            )

    def test_duplicate_or_older_switch_update_skips_merge_while_newer_and_dlc_merge(self) -> None:
        """
        Verify Update-only drops with version <= NAS donor skip copying/merging and clean up,
        while Update+DLC bundles and strictly newer updates still merge normally.
        """
        with tempfile.TemporaryDirectory() as tmp_root:
            cfg = self._make_isolated_config(Path(tmp_root))
            drop = cfg.paths.watch_dir
            nas_switch = cfg.paths.library_root / "switch"
            nas_switch.mkdir(parents=True, exist_ok=True)

            nas_xci = nas_switch / "Sea of Stars [01008C0016544000] [v786432] (1G+1U+1D).xci"
            nas_xci.write_bytes(b"NAS_MERGED_V786432" * 256)

            # 1. Exact duplicate update (`[v786432]`) -> skip merge & move source to processed/
            dup_upd = drop / "Sea of Stars [01008C0016544800][v786432].nsp"
            dup_upd.write_bytes(_build_minimal_pfs0_with_tik("01008C00165448000000000000000000"))

            with patch("src.router.convert_identified_item") as mock_conv:
                out_dup = ingest_switch_bundle([dup_upd], cfg, dry_run=False)
                self.assertEqual(mock_conv.call_count, 0)

            self.assertEqual(out_dup.routed_files, ())
            self.assertIn("skipped duplicate/older Switch update", out_dup.post_action_taken)
            self.assertIn("v786432 <= NAS v786432", out_dup.post_action_taken)
            self.assertFalse(dup_upd.exists())
            self.assertTrue((cfg.paths.processed_dir / dup_upd.name).is_file())
            self.assertTrue(nas_xci.is_file())

            # 2. Older update with parenthesized `(v524288)` -> skip merge too
            old_upd = drop / "Sea of Stars (World) (v524288) (v1.0.8) (Update).nsp"
            old_upd.write_bytes(_build_minimal_pfs0_with_tik("01008C00165448000000000000000000"))

            with patch("src.router.convert_identified_item") as mock_conv:
                out_old = ingest_switch_bundle([old_upd], cfg, dry_run=False)
                self.assertEqual(mock_conv.call_count, 0)

            self.assertIn("v524288 <= NAS v786432", out_old.post_action_taken)
            self.assertFalse(old_upd.exists())

            # 3. Same-version update bundled with a NEW DLC -> must NOT skip!
            same_upd = drop / "Sea of Stars [01008C0016544800][v786432].nsp"
            same_upd.write_bytes(_build_minimal_pfs0_with_tik("01008C00165448000000000000000000"))
            new_dlc = drop / "Sea of Stars [01008C0016545002][v0].nsp"
            new_dlc.write_bytes(_build_minimal_pfs0_with_tik("01008C00165450020000000000000000"))

            def _fake_merge_dlc(item, job_dir: Path, _config):
                out_xci = job_dir / "Sea of Stars [01008C0016544000] [v786432] (1G+1U+2D).xci"
                out_xci.write_bytes(b"MERGED_WITH_2D" * 256)
                return ConversionArtifact(
                    system_id="switch",
                    output_files=(out_xci,),
                    converted=True,
                    tool_used="squirrel",
                )

            with patch("src.router.convert_identified_item", side_effect=_fake_merge_dlc) as mock_conv:
                out_dlc = ingest_switch_bundle([same_upd, new_dlc], cfg, dry_run=False)
                self.assertEqual(mock_conv.call_count, 1)
            self.assertEqual(len(out_dlc.routed_files), 1)
            nas_2d = nas_switch / "Sea of Stars [01008C0016544000] [v786432] (1G+1U+2D).xci"
            self.assertTrue(nas_2d.is_file())
            self.assertFalse(nas_xci.exists())

            # 4. Strictly newer update (`[v983040]`) -> must merge and replace `[v786432]`!
            new_upd = drop / "Sea of Stars [01008C0016544800][v983040](axekin.com).nsp"
            new_upd.write_bytes(_build_minimal_pfs0_with_tik("01008C00165448000000000000000000"))

            def _fake_merge_new(item, job_dir: Path, _config):
                out_xci = job_dir / "Sea of Stars [01008C0016544000] [v983040] (1G+1U+2D).xci"
                out_xci.write_bytes(b"MERGED_V983040" * 256)
                return ConversionArtifact(
                    system_id="switch",
                    output_files=(out_xci,),
                    converted=True,
                    tool_used="squirrel",
                )

            with patch("src.router.convert_identified_item", side_effect=_fake_merge_new) as mock_conv:
                out_new = ingest_switch_bundle([new_upd], cfg, dry_run=False)
                self.assertEqual(mock_conv.call_count, 1)
            self.assertEqual(len(out_new.routed_files), 1)
            self.assertTrue(
                (nas_switch / "Sea of Stars [01008C0016544000] [v983040] (1G+1U+2D).xci").is_file()
            )
            self.assertFalse(nas_2d.exists())

    def test_mistagged_base_xci_with_update_tid_and_colon_in_zip_entry(self) -> None:
        """
        Verify a Switch `[BASE]` `.xci` archive whose filename accidentally carries an Update
        TitleID (`...800`) is recognized as `BASE`, bundled with its Update (even when the Update
        zip entry contains a literal `:` colon in the game title) and DLC, and sorted Base-first.
        """
        from src.archive_handler import ArchiveError, validate_safe_entries
        from src.models import ArchiveEntry

        with tempfile.TemporaryDirectory() as tmp_root:
            cfg = self._make_isolated_config(Path(tmp_root))
            drop = cfg.paths.watch_dir
            nas_switch = cfg.paths.library_root / "switch"
            nas_switch.mkdir(parents=True, exist_ok=True)

            # Zip-Slip guard still blocks real Windows drive-letter prefixes (`C:...`)
            with self.assertRaises(ArchiveError):
                validate_safe_entries(
                    (ArchiveEntry(path="C:/Windows/evil.nsp", size=10, is_dir=False),),
                    cfg.paths.staging_dir,
                )

            base_zip = (
                drop
                / "The Legend of Zelda Breath of the Wild [01007EF00011E800][BASE][v1.5.0](axekin.com).zip"
            )
            with zipfile.ZipFile(base_zip, "w") as zf:
                zf.writestr("Axekin.fr - Accueil.url", b"[InternetShortcut]\nURL=https://example.invalid\n")
                zf.writestr(
                    "The Legend of Zelda Breath of the Wild [01007EF00011E800][BASE][v1.5.0](axekin.fr).xci",
                    b"XCI_BOTW_BASE" * 128,
                )

            dlc_zip = drop / "The Legend of Zelda Breath of the Wild DLC.zip"
            with zipfile.ZipFile(dlc_zip, "w") as zf:
                zf.writestr(
                    "The Legend of Zelda Breath of the Wild DLC/DLC Pack 1 [01007EF00011F001][v196608].nsp",
                    _build_minimal_pfs0_with_tik("01007EF00011F0010000000000000000"),
                )
                zf.writestr(
                    "The Legend of Zelda Breath of the Wild DLC/DLC Pack 2 [01007EF00011F002][v196608].nsp",
                    _build_minimal_pfs0_with_tik("01007EF00011F0020000000000000000"),
                )

            upd_zip = (
                drop
                / "The Legend of Zelda_ Breath of the Wild [01007EF00011E800][v1114112](axekin.com).nsp.zip"
            )
            with zipfile.ZipFile(upd_zip, "w") as zf:
                zf.writestr(
                    "The Legend of Zelda: Breath of the Wild [01007EF00011E800][v1114112](axekin.com).nsp",
                    _build_minimal_pfs0_with_tik("01007EF00011E8000000000000000000"),
                )

            base_info = probe_switch_source(base_zip, cfg)
            self.assertIsNotNone(base_info)
            assert base_info is not None
            self.assertEqual(base_info.primary_family_id, "01007EF00011E000")
            self.assertTrue(base_info.has_base)
            self.assertFalse(base_info.is_addon_only)

            merged_items = []

            def _fake_botw_convert(item, job_dir: Path, _config):
                merged_items.append(item)
                out_xci = job_dir / "The Legend of Zelda Breath of the Wild [01007EF00011E000] [v1114112] (1G+1U+2D).xci"
                out_xci.write_bytes(b"MERGED_BOTW" * 128)
                return ConversionArtifact(
                    system_id="switch",
                    output_files=(out_xci,),
                    converted=True,
                    tool_used="squirrel",
                )

            with patch("src.router.convert_identified_item", side_effect=_fake_botw_convert):
                outcomes, errs = scan_watch_dir_once(cfg, dry_run=False, verify_stability=False)

            self.assertEqual(errs, 0)
            self.assertEqual(len(outcomes), 1)
            self.assertEqual(len(merged_items), 1)
            id_item = merged_items[0]
            self.assertTrue(id_item.primary_file.name.endswith(".xci"))
            self.assertEqual(len(id_item.companion_files), 3)
            self.assertIn("01007EF00011E800", id_item.companion_files[0].name)

    def test_deluxe_xci_archive_forges_and_keep_source_preserves_deferred_reason(self) -> None:
        """
        Verify:
          1. A Deluxe Edition retail `.xci` (many tiny DLC/Update NCAs + large Base Program NCA,
             even if the inner filename contains `[DLC]`) is recognized as a Base game and forged.
          2. When a genuine Update/DLC-only Switch source is deferred with `keep_source=True`
             (e.g. GUI drag-and-drop from outside `drop/`), `post_action_taken` preserves the
             full `deferred [...] (waiting for Base game ...)` explanation instead of masking it
             as bare `kept source (--keep-source)`.
          3. `has_explicit_base_tag()` recognizes unbracketed `Base Game` while rejecting negations.
        """
        try:
            from Crypto.Cipher import AES  # noqa: F401
        except ImportError:
            try:
                from Cryptodome.Cipher import AES  # noqa: F401
            except ImportError:
                self.skipTest("Requires pycryptodome")

        from src.switch_bundler import has_explicit_base_tag
        from tests.test_phase2b_binary_first_and_xci import _build_encrypted_cnmt_nca, _build_xci

        self.assertTrue(has_explicit_base_tag("Hello Kitty Island Adventure Deluxe Edition Switch XCI Base Game.rar"))
        self.assertFalse(has_explicit_base_tag("Game Update (Requires Base Game).nsp"))
        self.assertFalse(has_explicit_base_tag("Game [Update v1.2] Base Game.nsp"))

        with tempfile.TemporaryDirectory() as tmp_root:
            root = Path(tmp_root)
            header_key = bytes.fromhex(
                "0123456789ABCDEF0123456789ABCDEF"
                "FEDCBA9876543210FEDCBA9876543210"
            )
            keys_file = root / "keys.txt"
            keys_file.write_text(f"header_key = {header_key.hex()}\n", encoding="utf-8")

            cfg = replace(
                self._make_isolated_config(root),
                binaries=replace(self.base_config.binaries, squirrel=root / "fake_squirrel.exe", squirrel_keys=keys_file),
            )
            external_dir = root / "external_downloads"
            external_dir.mkdir(parents=True, exist_ok=True)
            nas_switch = cfg.paths.library_root / "switch"
            nas_switch.mkdir(parents=True, exist_ok=True)

            # 1. Deluxe `.xci` archive outside `drop/` (`keep_source=True`) with 10 tiny DLC NCAs
            #    + large Base Program NCA, and even a `[DLC]` tag in the inner `.xci` filename
            base_prog_nca = _build_encrypted_cnmt_nca(0x010027901C89C000, header_key) + (b"\x00" * 0x3C00)
            dlc_ncas = [
                (f"000000000000000000000000000000{i:02x}.nca", _build_encrypted_cnmt_nca(0x010027901C89D001 + (i % 3), header_key))
                for i in range(10)
            ]
            deluxe_xci_bytes = _build_xci(
                [*dlc_ncas, ("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.nca", base_prog_nca)],
                update_padding_bytes=300 * 1024,
            )
            deluxe_zip = external_dir / "Deluxe Adventure Switch XCI Base Game.zip"
            with zipfile.ZipFile(deluxe_zip, "w") as zf:
                zf.writestr("Deluxe Adventure [DLC].xci", deluxe_xci_bytes)

            def _fake_passthrough(item, job_dir: Path, _config):
                return ConversionArtifact(
                    system_id="switch",
                    output_files=(item.primary_file,),
                    converted=False,
                )

            with patch("src.router.convert_identified_item", side_effect=_fake_passthrough):
                out_deluxe = ingest_switch_bundle([deluxe_zip], cfg, dry_run=False, keep_source=True)

            self.assertEqual(len(out_deluxe.routed_files), 1)
            self.assertTrue((nas_switch / "Deluxe Adventure [DLC].xci").is_file())
            self.assertEqual(out_deluxe.post_action_taken, "kept source (--keep-source)")
            self.assertTrue(deluxe_zip.is_file())

            # 2. Genuine addon-only `.xci` (ONLY DLC NCAs for an unowned family, NO Base NCA)
            #    dropped with `keep_source=True`: must defer post-extraction AND preserve the
            #    `deferred [...]` reason!
            orphan_dlc_ncas = [
                (f"110000000000000000000000000000{i:02x}.nca", _build_encrypted_cnmt_nca(0x0100999000001001 + (i % 3), header_key))
                for i in range(6)
            ]
            addon_only_xci = _build_xci(orphan_dlc_ncas, update_padding_bytes=300 * 1024)
            addon_zip = external_dir / "AddonOnlyPack.zip"
            with zipfile.ZipFile(addon_zip, "w") as zf:
                zf.writestr("AddonOnlyPack.xci", addon_only_xci)

            out_defer = ingest_switch_bundle([addon_zip], cfg, dry_run=False, keep_source=True)
            self.assertEqual(out_defer.routed_files, ())
            self.assertIn("deferred [0100999000000000]", out_defer.post_action_taken)
            self.assertIn("waiting for Base game", out_defer.post_action_taken)
            self.assertIn("kept source (--keep-source)", out_defer.post_action_taken)
            self.assertTrue(addon_zip.is_file())

    def test_externally_merged_nas_switch_rom_detected_as_base_donor_for_new_update(self) -> None:
        """
        Verify externally-merged Switch ROMs (e.g. merged with Update + DLC outside Völundr)
        placed in `library/switch/` are detected as Base donors (`has_base == True`) when a new
        Update arrives, even with `[Base] [Update] [DLC]` / `[Merged]` filenames or addon-only `.tik`s.
        """
        try:
            from Crypto.Cipher import AES  # noqa: F401
        except ImportError:
            try:
                from Cryptodome.Cipher import AES  # noqa: F401
            except ImportError:
                self.skipTest("Requires pycryptodome")

        import struct
        from tests.test_phase2b_binary_first_and_xci import _build_encrypted_cnmt_nca

        # Merged-container filename tags must NOT be misclassified as addon-only
        self.assertFalse(has_explicit_addon_only_tag("Super Game [Base] [Update v1.2] [DLC].xci"))
        self.assertFalse(has_explicit_addon_only_tag("Super Game [Merged] [Update v1.2].nsp"))
        self.assertFalse(has_explicit_addon_only_tag("Super Game (Base+Update+DLC).xci"))
        self.assertFalse(has_explicit_addon_only_tag("Super Game [AIO] [3 DLCs].nsp"))
        self.assertFalse(has_explicit_addon_only_tag("Super Game (1G+1U+3D) [DLC].xci"))
        self.assertTrue(has_explicit_addon_only_tag("Super Game [Update v1.2] (Requires Base Game).nsp"))

        def _build_pfs0(entries: list[tuple[str, bytes]]) -> bytes:
            str_table = bytearray()
            str_offsets: list[int] = []
            for name, _payload in entries:
                str_offsets.append(len(str_table))
                str_table.extend(name.encode("ascii") + b"\x00")
            while len(str_table) % 16 != 0:
                str_table.append(0)
            entry_table = bytearray()
            data_blob = bytearray()
            for idx, (_name, payload) in enumerate(entries):
                rel_off = len(data_blob)
                entry = bytearray(24)
                struct.pack_into("<Q", entry, 0, rel_off)
                struct.pack_into("<Q", entry, 8, len(payload))
                struct.pack_into("<I", entry, 16, str_offsets[idx])
                entry_table.extend(entry)
                data_blob.extend(payload)
            hdr = struct.pack("<4sIII", b"PFS0", len(entries), len(str_table), 0)
            return hdr + bytes(entry_table) + bytes(str_table) + bytes(data_blob)

        with tempfile.TemporaryDirectory() as tmp_root:
            root = Path(tmp_root)
            header_key = bytes.fromhex(
                "0123456789ABCDEF0123456789ABCDEF"
                "FEDCBA9876543210FEDCBA9876543210"
            )
            keys_file = root / "keys.txt"
            keys_file.write_text(f"header_key = {header_key.hex()}\n", encoding="utf-8")

            cfg = replace(
                self._make_isolated_config(root),
                binaries=replace(self.base_config.binaries, squirrel=root / "fake_squirrel.exe", squirrel_keys=keys_file),
            )
            drop = cfg.paths.watch_dir
            nas_switch = cfg.paths.library_root / "switch"
            nas_switch.mkdir(parents=True, exist_ok=True)

            # Externally-merged NSP in `library/switch/` (SAK/NSCB style: addon `.tik`s + ticketless Base NCA,
            # no Völundr `(1G+1U+1D)` suffix and no TitleID in filename!)
            base_prog_nca = _build_encrypted_cnmt_nca(0x0100444011220000, header_key) + (b"\x00" * 0x2000)
            ext_merged_nas = nas_switch / "Super Quest [Merged] [Update v65536] [DLC].nsp"
            ext_merged_nas.write_bytes(
                _build_pfs0(
                    [
                        ("01004440112208000000000000000000.tik", b"\x00" * 32),
                        ("01004440112210010000000000000000.tik", b"\x00" * 32),
                        ("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.nca", base_prog_nca),
                    ]
                )
            )

            # Drop a newer Update `.nsp` (`v131072`) for the same family
            new_upd = drop / "Super Quest [0100444011220800][v131072].nsp"
            new_upd.write_bytes(_build_minimal_pfs0_with_tik("01004440112208000000000000000000"))

            merged_calls = []

            def _fake_merge(item, job_dir: Path, _config):
                merged_calls.append(item)
                out_xci = job_dir / "Super Quest [0100444011220000] [v131072] (1G+1U+1D).xci"
                out_xci.write_bytes(b"MERGED_UPDATED_XCI" * 256)
                return ConversionArtifact(
                    system_id="switch",
                    output_files=(out_xci,),
                    converted=True,
                    tool_used="squirrel",
                )

            with patch("src.router.convert_identified_item", side_effect=_fake_merge):
                out = ingest_switch_bundle([new_upd], cfg, dry_run=False)

            self.assertEqual(len(merged_calls), 1)
            self.assertEqual(len(out.routed_files), 1)
            self.assertTrue(
                (nas_switch / "Super Quest [0100444011220000] [v131072] (1G+1U+1D).xci").is_file()
            )
            self.assertFalse(ext_merged_nas.exists())

    def test_update_nsp_with_base_program_id_in_non_meta_ncas_not_misclassified_as_base(self) -> None:
        """
        Regression test: real Horizon OS Update/Patch `.nsp` packages contain Control (`0x02`),
        Manual/Legal (`0x03`), and BKTR Patch Program (`0x00`) NCAs whose NCA header `ProgramId`
        (`0x210`) is the Base game's TitleID (`...000`), while only the Meta NCA (`0x01`) and
        `.tik`/`.xml` carry `...800`. With `prod.keys` present, `_scan_container_entries_for_tids`
        must NOT treat those non-Meta NCAs as a Base game and route the Update `.nsp` standalone.
        """
        try:
            from Crypto.Cipher import AES  # noqa: F401
        except ImportError:
            try:
                from Cryptodome.Cipher import AES  # noqa: F401
            except ImportError:
                self.skipTest("Requires pycryptodome")

        import struct
        from src.switch_bundler import extract_title_ids_from_pfs0
        from tests.test_phase2b_binary_first_and_xci import _build_encrypted_cnmt_nca

        def _build_pfs0(entries: list[tuple[str, bytes]]) -> bytes:
            str_table = bytearray()
            str_offsets: list[int] = []
            for name, _payload in entries:
                str_offsets.append(len(str_table))
                str_table.extend(name.encode("ascii") + b"\x00")
            while len(str_table) % 16 != 0:
                str_table.append(0)
            entry_table = bytearray()
            data_blob = bytearray()
            for idx, (_name, payload) in enumerate(entries):
                rel_off = len(data_blob)
                entry = bytearray(24)
                struct.pack_into("<Q", entry, 0, rel_off)
                struct.pack_into("<Q", entry, 8, len(payload))
                struct.pack_into("<I", entry, 16, str_offsets[idx])
                entry_table.extend(entry)
                data_blob.extend(payload)
            hdr = struct.pack("<4sIII", b"PFS0", len(entries), len(str_table), 0)
            return hdr + bytes(entry_table) + bytes(str_table) + bytes(data_blob)

        with tempfile.TemporaryDirectory() as tmp_root:
            root = Path(tmp_root)
            header_key = bytes.fromhex(
                "0123456789ABCDEF0123456789ABCDEF"
                "FEDCBA9876543210FEDCBA9876543210"
            )
            keys_file = root / "prod.keys"
            keys_file.write_text(f"header_key = {header_key.hex()}\n", encoding="utf-8")

            cfg = replace(
                self._make_isolated_config(root),
                binaries=replace(self.base_config.binaries, squirrel=root / "fake_squirrel.exe", squirrel_keys=keys_file),
            )
            drop = cfg.paths.watch_dir
            nas_switch = cfg.paths.library_root / "switch"
            nas_switch.mkdir(parents=True, exist_ok=True)

            base_tid = 0x010066101A55A000
            upd_tid = 0x010066101A55A800

            upd_meta_nca = _build_encrypted_cnmt_nca(upd_tid, header_key, content_type=1)
            patch_prog_nca = _build_encrypted_cnmt_nca(base_tid, header_key, content_type=0) + (b"\x00" * 0x2000)
            control_nca = _build_encrypted_cnmt_nca(base_tid, header_key, content_type=2) + (b"\x00" * 0x800)
            manual_nca = _build_encrypted_cnmt_nca(base_tid, header_key, content_type=3) + (b"\x00" * 0x400)

            # 1. Realistic ticketed Update NSP (like Little Nightmares III Update 1.2.2)
            upd_nsp = drop / "Little Nightmares III [010066101A55A800] [v589824] [Update 1.2.2].nsp"
            upd_nsp.write_bytes(
                _build_pfs0(
                    [
                        ("010066101a55a800000000000000000f.tik", b"\x00" * 32),
                        ("11111111111111111111111111111111.cnmt.nca", upd_meta_nca),
                        ("22222222222222222222222222222222.nca", patch_prog_nca),
                        ("33333333333333333333333333333333.nca", control_nca),
                        ("44444444444444444444444444444444.nca", manual_nca),
                    ]
                )
            )

            self.assertEqual(
                extract_title_ids_from_pfs0(upd_nsp, keys_path=keys_file),
                ("010066101A55A800",),
            )
            info = probe_switch_source(upd_nsp, cfg)
            self.assertIsNotNone(info)
            assert info is not None
            self.assertEqual(info.primary_family_id, "010066101A55A000")
            self.assertFalse(info.has_base)
            self.assertTrue(info.is_addon_only)
            self.assertEqual(info.roles, frozenset({SwitchContentRole.UPDATE}))

            # 2. Ticketless Update NSP (only `.cnmt.nca` + non-Meta NCAs carrying Base ProgramId)
            ticketless_upd = drop / "Little Nightmares III Ticketless Update.nsp"
            ticketless_upd.write_bytes(
                _build_pfs0(
                    [
                        ("11111111111111111111111111111111.cnmt.nca", upd_meta_nca),
                        ("22222222222222222222222222222222.nca", patch_prog_nca),
                        ("33333333333333333333333333333333.nca", control_nca),
                    ]
                )
            )
            info_tl = probe_switch_source(ticketless_upd, cfg)
            self.assertIsNotNone(info_tl)
            assert info_tl is not None
            self.assertFalse(info_tl.has_base)
            self.assertEqual(info_tl.roles, frozenset({SwitchContentRole.UPDATE}))

            # 3. Without a Base game in library/switch/, ingest_switch_bundle MUST defer (not route standalone!)
            deferred = ingest_switch_bundle([upd_nsp], cfg, dry_run=False)
            self.assertEqual(deferred.routed_files, ())
            self.assertIn("deferred", deferred.post_action_taken.lower())
            self.assertFalse((nas_switch / upd_nsp.name).exists())

            # 4. With Base game present in library/switch/, ingest_switch_bundle MUST merge with NAS donor!
            base_nas = nas_switch / "Little Nightmares III [010066101A55A000] [v0].nsp"
            base_nas.write_bytes(_build_minimal_pfs0_with_tik("010066101a55a0000000000000000000"))

            merged_items = []

            def _fake_merge(item, job_dir: Path, _config):
                merged_items.append(item)
                out_xci = job_dir / "Little Nightmares III [010066101A55A000] [v589824] (1G+1U).xci"
                out_xci.write_bytes(b"MERGED_LN3_XCI" * 256)
                return ConversionArtifact(
                    system_id="switch",
                    output_files=(out_xci,),
                    converted=True,
                    tool_used="squirrel",
                )

            with patch("src.router.convert_identified_item", side_effect=_fake_merge):
                out = ingest_switch_bundle([upd_nsp], cfg, dry_run=False)

            self.assertEqual(len(merged_items), 1)
            self.assertTrue(merged_items[0].is_multifile_switch)
            self.assertEqual(len(merged_items[0].companion_files), 1)
            self.assertTrue(
                (nas_switch / "Little Nightmares III [010066101A55A000] [v589824] (1G+1U).xci").is_file()
            )
            self.assertFalse((nas_switch / upd_nsp.name).exists())
            self.assertFalse(base_nas.exists())

    def test_switch_older_update_downgrade_prompt_strip_and_merge(self) -> None:
        """
        Verify:
          1. Exact duplicate Switch update (`v2031616 == v2031616`) still skips silently even when
             `hold_on_switch_downgrade=True`.
          2. Strictly older Switch update (`v1966080 < v2031616`) with `hold_on_switch_downgrade=True`
             holds safely in `drop/` and emits a structured `SwitchDowngradePrompt`.
          3. Confirming (`allow_switch_downgrade=True`) runs `strip_switch_updates_from_donor()`
             (keeping Base + DLC, dropping the higher update) and merges with the older update.
        """
        from src.converter import strip_switch_updates_from_donor

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._make_isolated_config(root)
            drop = cfg.paths.watch_dir
            nas_switch = cfg.paths.library_root / "switch"
            drop.mkdir(parents=True, exist_ok=True)
            nas_switch.mkdir(parents=True, exist_ok=True)

            keys_file = root / "prod.keys"
            keys_file.write_text("header_key = " + ("00" * 32) + "\n", encoding="utf-8")
            fake_sq = root / "squirrel.exe"
            fake_sq.write_bytes(b"FAKE_SQ")
            cfg = replace(cfg, binaries=replace(cfg.binaries, squirrel=fake_sq, squirrel_keys=keys_file))

            existing_xci = nas_switch / "Cult of the Lamb [01002E7016C46000] [v2031616] (1G+1U+5D).xci"
            existing_xci.write_bytes(b"EXISTING_MERGED_XCI" * 64)

            # 1. Exact duplicate version -> silently skipped (NO downgrade_prompts)
            same_upd = drop / "Cult of the Lamb [01002E7016C46800] [v2031616].nsp"
            same_upd.write_bytes(_build_minimal_pfs0_with_tik("01002e7016c468000000000000000000"))
            out_same = ingest_switch_bundle([same_upd], cfg, hold_on_switch_downgrade=True)
            self.assertEqual(out_same.downgrade_prompts, ())
            self.assertEqual(out_same.routed_files, ())
            self.assertIn("skipped duplicate/older", out_same.post_action_taken.lower())

            # 2. Strictly older update with hold_on_switch_downgrade=True -> HELD with prompt
            older_upd = drop / "Cult of the Lamb [01002E7016C46800] [v1966080].nsp"
            older_upd.write_bytes(_build_minimal_pfs0_with_tik("01002e7016c468000000000000000000"))
            out_hold = ingest_switch_bundle([older_upd], cfg, hold_on_switch_downgrade=True)
            self.assertEqual(out_hold.routed_files, ())
            self.assertTrue(out_hold.action_required)
            self.assertEqual(len(out_hold.downgrade_prompts), 1)
            self.assertEqual(out_hold.downgrade_prompts[0].incoming_version, 1966080)
            self.assertEqual(out_hold.downgrade_prompts[0].nas_version, 2031616)
            self.assertTrue(older_upd.is_file(), "Held older update must stay untouched in drop/")

            # 3. strip_switch_updates_from_donor() drops Update and preserves Base + DLC
            split_job = root / "split_job"
            split_job.mkdir()

            def _fake_dspl(cmd, **_kwargs):
                out_idx = cmd.index("-o") + 1
                out_dir = Path(cmd[out_idx])
                (out_dir / "Cult of the Lamb [01002E7016C46000][v0].nsp").write_bytes(
                    _build_minimal_pfs0_with_tik("01002e7016c460000000000000000000")
                )
                (out_dir / "Cult of the Lamb [01002E7016C46800][v2031616].nsp").write_bytes(
                    _build_minimal_pfs0_with_tik("01002e7016c468000000000000000000")
                )
                (out_dir / "Cult of the Lamb DLC [01002E7016C47001][v0].nsp").write_bytes(
                    _build_minimal_pfs0_with_tik("01002e7016c470010000000000000000")
                )
                return ("split ok",)

            with patch("src.converter._run_streaming_subprocess", side_effect=_fake_dspl):
                kept = strip_switch_updates_from_donor(existing_xci, split_job, cfg)
            kept_names = [p.name for p in kept]
            self.assertEqual(len(kept_names), 2)
            self.assertTrue(any("01002E7016C46000" in n for n in kept_names))
            self.assertTrue(any("01002E7016C47001" in n for n in kept_names))
            self.assertFalse(any("01002E7016C46800" in n for n in kept_names))

            # 4. allow_switch_downgrade=True -> strips donor update, merges Base + DLC + older update
            merged_inputs: list[list[str]] = []

            def _fake_downgrade_merge(item, job_dir: Path, _config):
                merged_inputs.append([item.primary_file.name, *(c.name for c in item.companion_files)])
                out_xci = job_dir / "Cult of the Lamb [01002E7016C46000] [v1966080] (1G+1U+1D).xci"
                out_xci.write_bytes(b"DOWNGRADED_XCI" * 256)
                return ConversionArtifact(
                    system_id="switch",
                    output_files=(out_xci,),
                    converted=True,
                    tool_used="squirrel",
                )

            with (
                patch("src.converter._run_streaming_subprocess", side_effect=_fake_dspl),
                patch("src.router.convert_identified_item", side_effect=_fake_downgrade_merge),
            ):
                out_dg = ingest_switch_bundle([older_upd], cfg, allow_switch_downgrade=True)

            self.assertEqual(len(merged_inputs), 1)
            self.assertEqual(len(merged_inputs[0]), 3)  # Base + DLC + older update
            self.assertTrue(
                (nas_switch / "Cult of the Lamb [01002E7016C46000] [v1966080] (1G+1U+1D).xci").is_file()
            )
            self.assertFalse(existing_xci.exists(), "Superseded higher-version XCI should be cleaned up")

    def test_multifamily_dlc_bonus_archive_coalesces_with_base_and_never_drops_deferred_dlcs(self) -> None:
        """
        Regression test (Sonic X Shadow Generations 5-DLC pack with standalone Digital Art Book):
          1. When a DLC archive contains BOTH game DLCs (`01005EA01C0FD001..`) AND a standalone
             bonus app (`010021301E9A4000`), `group_candidates_with_switch_families()` must coalesce
             it with Base + Update (`01005EA01C0FC000`) in one batch!
          2. If that multi-family archive is ingested alone before Base arrives, routing the
             standalone bonus app must NOT move/delete the archive while the game DLCs are deferred.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._make_isolated_config(root)
            drop = cfg.paths.watch_dir
            nas_switch = cfg.paths.library_root / "switch"
            drop.mkdir(parents=True, exist_ok=True)
            nas_switch.mkdir(parents=True, exist_ok=True)

            base_zip = drop / "Sonic X Shadow Generations BASE.zip"
            with zipfile.ZipFile(base_zip, "w") as zf:
                zf.writestr(
                    "Sonic X Shadow Generations [01005EA01C0FC000][v0].nsp",
                    _build_minimal_pfs0_with_tik("01005ea01c0fc0000000000000000000"),
                )
            upd_zip = drop / "Sonic X Shadow Generations Update 1.10.zip"
            with zipfile.ZipFile(upd_zip, "w") as zf:
                zf.writestr(
                    "Sonic X Shadow Generations [01005EA01C0FC800][v131072].nsp",
                    _build_minimal_pfs0_with_tik("01005ea01c0fc8000000000000000000"),
                )
            dlc_bonus_zip = drop / "Sonic X Shadow Generations (5 DLC).zip"
            with zipfile.ZipFile(dlc_bonus_zip, "w") as zf:
                zf.writestr(
                    "Sonic x Shadow Generation [Standalone DLC Digital Art Book][010021301E9A4000][v0].nsp",
                    _build_minimal_pfs0_with_tik("010021301e9a40000000000000000000"),
                )
                zf.writestr(
                    "Sonic X Shadow Generations DLC1 [01005EA01C0FD001][v0].nsp",
                    _build_minimal_pfs0_with_tik("01005ea01c0fd0010000000000000000"),
                )

            # 1. Grouping all 3 together must coalesce into ONE 3-item batch
            batches = group_candidates_with_switch_families([dlc_bonus_zip, upd_zip, base_zip], cfg)
            self.assertEqual(len(batches), 1)
            self.assertEqual({p.name for p in batches[0]}, {base_zip.name, upd_zip.name, dlc_bonus_zip.name})

            # 2. Ingesting `dlc_bonus_zip` alone before Base arrives must route Art Book AND keep archive intact!
            out_partial = ingest_switch_bundle([dlc_bonus_zip], cfg, dry_run=False)
            self.assertEqual(len(out_partial.routed_files), 1)
            self.assertIn("010021301E9A4000", out_partial.routed_files[0].name)
            self.assertTrue(out_partial.action_required)
            self.assertTrue(dlc_bonus_zip.is_file(), "Archive with deferred DLCs must stay in drop/!")

            # 3. Verify Windows MAX_PATH (>200 char) Switch input shortening via hardlink
            from src.converter import _normalize_switch_input_ext_for_squirrel

            deep_dir = root / ("A" * 60) / ("B" * 60) / ("C" * 50)
            deep_dir.mkdir(parents=True, exist_ok=True)
            long_nsp = deep_dir / "Sonic x Shadow Generation [Digital Deluxe Edition Content Pack DLC][01005EA01C0FD001][v0].nsp"
            long_nsp.write_bytes(b"PFS0" + b"\x00" * 32)
            self.assertGreaterEqual(len(str(long_nsp.resolve())), 200)
            shortened = _normalize_switch_input_ext_for_squirrel(long_nsp, root / "_sq", index=1)
            self.assertTrue(shortened.is_file())
            self.assertLess(len(str(shortened.resolve())), len(str(long_nsp.resolve())))
            self.assertTrue(shortened.name.startswith("01_"))
            self.assertTrue(shortened.name.endswith(".nsp"))

    def test_multipart_switch_update_drop_folder_watcher_and_cache_resilience(self) -> None:
        """
        Regression test for split multi-volume Switch updates (`.part1.rar`/`.part2.rar` and
        `.7z.001`/`.7z.002`) across Drop Zone (`expand_dropped_paths`), folder drops
        (`probe_switch_source` on a directory), Auto Forge stability (`probe_target_snapshot`),
        and LRU cache resilience when volume 1 arrives before volume 2.
        """
        import subprocess
        from src.router import ingest_target
        from src.watcher import expand_dropped_paths, probe_target_snapshot

        seven_zip = self.base_config.binaries.seven_zip
        if not seven_zip:
            self.skipTest("Requires 7z")

        with tempfile.TemporaryDirectory() as tmp_root:
            root = Path(tmp_root)
            cfg = self._make_isolated_config(root)
            drop = cfg.paths.watch_dir
            nas_switch = cfg.paths.library_root / "switch"
            drop.mkdir(parents=True, exist_ok=True)
            nas_switch.mkdir(parents=True, exist_ok=True)

            # 1. `probe_target_snapshot` must wait while `.part1.rar` is missing `.part2.rar`,
            #    and `expand_dropped_paths` must collapse dropped `.part1.rar` + `.part2.rar`.
            rar_dir = root / "downloads"
            rar_dir.mkdir()
            rar_p1 = rar_dir / "My Time at Sandrock Update.part1.rar"
            rar_p2 = rar_dir / "My Time at Sandrock Update.part2.rar"
            rar_p1.write_bytes(b"Rar!\x1a\x07\x00" + b"A" * 128)

            ready_missing_p2, _ = probe_target_snapshot(rar_p1)
            self.assertFalse(ready_missing_p2, "Primary `.part1.rar` must wait until `.part2.rar` arrives")

            rar_p2.write_bytes(b"B" * 128)
            ready_both, sig_both = probe_target_snapshot(rar_p1)
            self.assertTrue(ready_both)
            self.assertEqual(sig_both[0], 2)

            batches_both = expand_dropped_paths([rar_p1, rar_p2], cfg)
            self.assertEqual(len(batches_both), 1)
            self.assertEqual(batches_both[0][1], [rar_p1.resolve()])

            batches_p2_only = expand_dropped_paths([rar_p2], cfg)
            self.assertEqual(len(batches_p2_only), 1)
            self.assertEqual(batches_p2_only[0][1], [rar_p1.resolve()])

            orphan_p2 = root / "orphan_dir" / "Orphan.part2.rar"
            orphan_p2.parent.mkdir()
            orphan_p2.write_bytes(b"C" * 64)
            self.assertEqual(expand_dropped_paths([orphan_p2], cfg), [])

            # 2. Real split `.7z.001` + `.7z.002` Switch Update: verify no LRU cache poisoning
            #    when `.7z.001` is probed before `.7z.002` arrives, and verify folder probing + merge.
            upd_folder = drop / "SandrockUpdate"
            upd_folder.mkdir()
            src_upd_nsp = root / "My Time at Sandrock [0100123456780800][v131072].nsp"
            # Make payload > 8 KiB so `7z -v4k` splits cleanly into `.7z.001` + `.7z.002`
            pfs0 = _build_minimal_pfs0_with_tik("01001234567808000000000000000000")
            src_upd_nsp.write_bytes(pfs0 + (b"\x55" * 10240))

            split_base = upd_folder / "My Time at Sandrock Update v131072.7z"
            subprocess.run(
                [str(seven_zip), "a", "-mx=0", "-v4k", "-y", str(split_base), str(src_upd_nsp)],
                check=True,
                capture_output=True,
            )
            part1 = upd_folder / "My Time at Sandrock Update v131072.7z.001"
            part2 = upd_folder / "My Time at Sandrock Update v131072.7z.002"
            self.assertTrue(part1.is_file())
            self.assertTrue(part2.is_file())

            # Temporarily hide `.002` and probe `.001`: must return None WITHOUT poisoning cache!
            hidden_p2 = root / "hidden_part2"
            part2.rename(hidden_p2)
            self.assertIsNone(probe_switch_source(part1, cfg))
            self.assertFalse(probe_target_snapshot(part1)[0])

            # Restore `.002`: probing `.001` AND the parent folder must both succeed immediately!
            hidden_p2.rename(part2)
            self.assertTrue(probe_target_snapshot(part1)[0])
            self.assertIsNone(probe_switch_source(part2, cfg))

            info_p1 = probe_switch_source(part1, cfg)
            self.assertIsNotNone(info_p1)
            assert info_p1 is not None
            self.assertEqual(info_p1.primary_family_id, "0100123456780000")
            self.assertEqual(info_p1.roles, frozenset({SwitchContentRole.UPDATE}))

            info_dir = probe_switch_source(upd_folder, cfg)
            self.assertIsNotNone(info_dir, "Folder containing split Switch archive must probe as Switch!")
            assert info_dir is not None
            self.assertEqual(info_dir.primary_family_id, "0100123456780000")
            self.assertEqual(info_dir.roles, frozenset({SwitchContentRole.UPDATE}))

            # Place NAS Base donor and verify `ingest_target(upd_folder)` extracts both parts & merges!
            nas_base = nas_switch / "My Time at Sandrock [0100123456780000][v0].nsp"
            nas_base.write_bytes(_build_minimal_pfs0_with_tik("01001234567800000000000000000000"))

            def _fake_merge(item, job_dir: Path, _config):
                out_xci = job_dir / "My Time at Sandrock [0100123456780000] [v131072] (1G+1U).xci"
                out_xci.write_bytes(b"MERGED_SPLIT_UPDATE" * 128)
                return ConversionArtifact(
                    system_id="switch",
                    output_files=(out_xci,),
                    converted=True,
                    tool_used="squirrel",
                )

            with patch("src.router.convert_identified_item", side_effect=_fake_merge) as mock_conv:
                outcome = ingest_target(upd_folder, cfg, dry_run=False)
                self.assertEqual(mock_conv.call_count, 1)

            self.assertEqual(len(outcome.routed_files), 1)
            self.assertTrue(
                (nas_switch / "My Time at Sandrock [0100123456780000] [v131072] (1G+1U).xci").is_file()
            )


if __name__ == "__main__":
    unittest.main()
