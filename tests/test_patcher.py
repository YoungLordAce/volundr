"""Unit tests for the non-destructive ROM Patching engine (`src/patcher.py`)."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
import zipfile
import zlib

import main as cli_main
from src.config_loader import load_config
from src.models import PathSettings, PipelineConfig, PostProcessAction
from src.patcher import (
    PatchChecksumError,
    PatchError,
    PatchFormat,
    apply_bps,
    apply_ips,
    apply_ppf,
    apply_ups,
    inspect_patch_file,
    list_archive_patch_entries,
    patch_and_route,
    suggest_patched_output_name,
    verify_rom_against_patch,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
EXAMPLE_CONFIG = PROJECT_ROOT / "config.example.toml"


def _encode_vlq(val: int) -> bytes:
    out = bytearray()
    while True:
        x = val & 0x7F
        val >>= 7
        if val == 0:
            out.append(0x80 | x)
            break
        out.append(x)
        val -= 1
    return bytes(out)


def _build_bps_patch(source: bytes, target: bytes, *, metadata: str = "") -> bytes:
    """Build a valid minimal Beat BPS1 patch using TargetRead + SourceRead/Copy."""
    body = bytearray(b"BPS1")
    body += _encode_vlq(len(source))
    body += _encode_vlq(len(target))
    meta_bytes = metadata.encode("utf-8")
    body += _encode_vlq(len(meta_bytes))
    body += meta_bytes

    # Exercise SourceRead for matching prefix, TargetRead for changed tail
    common = 0
    while common < len(source) and common < len(target) and source[common] == target[common]:
        common += 1
    if common > 0:
        body += _encode_vlq(((common - 1) << 2) | 0)  # Action 0: SourceRead
    rem = len(target) - common
    if rem > 0:
        body += _encode_vlq(((rem - 1) << 2) | 1)  # Action 1: TargetRead
        body += target[common:]

    src_crc = zlib.crc32(source) & 0xFFFFFFFF
    tgt_crc = zlib.crc32(target) & 0xFFFFFFFF
    body += src_crc.to_bytes(4, "little")
    body += tgt_crc.to_bytes(4, "little")
    patch_crc = zlib.crc32(body) & 0xFFFFFFFF
    body += patch_crc.to_bytes(4, "little")
    return bytes(body)


def _build_ups_patch(source: bytes, target: bytes) -> bytes:
    """Build a valid UPS1 XOR-delta patch."""
    body = bytearray(b"UPS1")
    body += _encode_vlq(len(source))
    body += _encode_vlq(len(target))

    max_len = max(len(source), len(target))
    i = 0
    last_end = 0
    while i < max_len:
        sb = source[i] if i < len(source) else 0
        tb = target[i] if i < len(target) else 0
        if sb != tb:
            skip = i - last_end
            body += _encode_vlq(skip)
            while i < max_len:
                sb2 = source[i] if i < len(source) else 0
                tb2 = target[i] if i < len(target) else 0
                xor_b = sb2 ^ tb2
                if xor_b == 0:
                    break
                body.append(xor_b)
                i += 1
            body.append(0)
            last_end = i + 1
        i += 1

    src_crc = zlib.crc32(source) & 0xFFFFFFFF
    tgt_crc = zlib.crc32(target) & 0xFFFFFFFF
    body += src_crc.to_bytes(4, "little")
    body += tgt_crc.to_bytes(4, "little")
    patch_crc = zlib.crc32(body) & 0xFFFFFFFF
    body += patch_crc.to_bytes(4, "little")
    return bytes(body)


class RomPatcherTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.base_config = load_config(EXAMPLE_CONFIG)

    def _make_isolated_config(self, root: Path) -> PipelineConfig:
        drop = root / "drop"
        staging = root / ".staging"
        processed = root / "processed"
        quarantine = root / "quarantine"
        library = root / "library"
        for d in (drop, staging, processed, quarantine, library):
            d.mkdir(parents=True, exist_ok=True)
        paths = PathSettings(
            project_root=root,
            watch_dir=drop,
            staging_dir=staging,
            processed_dir=processed,
            quarantine_dir=quarantine,
            library_root=library,
            raw_library_root=str(library),
            auto_mount_smb=False,
        )
        return replace(
            self.base_config,
            paths=paths,
            general=replace(self.base_config.general, post_process_action=PostProcessAction.MOVE),
        )

    def test_ips_and_ips32_standard_rle_and_truncation(self) -> None:
        rom = bytearray(b"ABCDEFGH" * 4)  # 32 bytes
        # IPS: overwrite offset 4..8 with "WXYZ", RLE 4 bytes of '!' at offset 16, truncate to 24 bytes
        ips = (
            b"PATCH"
            + (4).to_bytes(3, "big") + (4).to_bytes(2, "big") + b"WXYZ"
            + (16).to_bytes(3, "big") + (0).to_bytes(2, "big") + (4).to_bytes(2, "big") + b"!"
            + b"EOF"
            + (24).to_bytes(3, "big")
        )
        out = apply_ips(bytes(rom), ips)
        self.assertEqual(len(out), 24)
        self.assertEqual(out[4:8], b"WXYZ")
        self.assertEqual(out[16:20], b"!!!!")

        # IPS32: 4-byte offsets + EEOF
        ips32 = (
            b"IPS32"
            + (0).to_bytes(4, "big") + (3).to_bytes(2, "big") + b"123"
            + b"EEOF"
        )
        out32 = apply_ips(b"ABCDEF", ips32)
        self.assertEqual(out32, b"123DEF")

    def test_bps_apply_crc_verification_and_snes_header_hint(self) -> None:
        base_rom = b"\x00" * 1024
        target_rom = b"\x00" * 128 + b"PATCHED_SNES_DATA" + b"\x00" * (1024 - 128 - 17)
        bps_data = _build_bps_patch(base_rom, target_rom, metadata="Test BPS v1.0")

        self.assertEqual(apply_bps(base_rom, bps_data), target_rom)

        # Wrong source ROM fails CRC32 unless ignore_checksum=True
        wrong_rom = b"\xFF" * 1024
        with self.assertRaises(PatchChecksumError):
            apply_bps(wrong_rom, bps_data)
        forced = apply_bps(wrong_rom, bps_data, ignore_checksum=True)
        self.assertEqual(len(forced), len(target_rom))

        # Verify SNES 512-byte copier header detection in `verify_rom_against_patch`
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p_file = root / "hack.bps"
            p_file.write_bytes(bps_data)
            info = inspect_patch_file(p_file)
            self.assertEqual(info.format, PatchFormat.BPS)
            self.assertEqual(info.description, "Test BPS v1.0")

            headered_rom = root / "game.smc"
            headered_rom.write_bytes((b"\xAA" * 512) + base_rom)
            matched, detail = verify_rom_against_patch(headered_rom, info)
            self.assertFalse(matched)
            self.assertIn("512-byte copier header", detail)

    def test_ups_apply_and_size_expansion(self) -> None:
        src = b"OLD_ROM_HEADER_" + (b"\x11" * 100)
        tgt = b"NEW_ROM_HEADER_" + (b"\x11" * 50) + (b"\x22" * 80)
        ups_data = _build_ups_patch(src, tgt)

        self.assertEqual(apply_ups(src, ups_data), tgt)
        with self.assertRaises(PatchChecksumError):
            apply_ups(b"WRONG" + src[5:], ups_data)

    def test_ppf3_streaming_patch_with_undo_and_diz(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rom_path = root / "disc.bin"
            rom_path.write_bytes(b"A" * 2048)

            # Build a PPF 3.0 patch (no blockcheck, undo_data=1, plus trailing FILE_ID.DIZ)
            ppf = bytearray(b"PPF30")
            ppf.append(2)  # encoding = PPF3
            ppf += b"PS1 Fan Translation".ljust(50, b" ")
            ppf += bytes([0, 0, 1, 0])  # imagetype=BIN, blockcheck=0, undo=1, dummy=0
            # Patch 5 bytes at offset 1024 + 5 undo bytes
            ppf += (1024).to_bytes(8, "little")
            ppf.append(5)
            ppf += b"HELLO"
            ppf += b"AAAAA"  # undo bytes (must be skipped)
            ppf += b"@BEGIN_FILE_ID.DIZ\nnotes\n@END_FILE_ID.DIZ"

            patch_path = root / "ps1.ppf"
            patch_path.write_bytes(ppf)
            info = inspect_patch_file(patch_path)
            self.assertEqual(info.format, PatchFormat.PPF)
            self.assertIn("PPF v3.0", info.description)

            out_path = root / "disc_patched.bin"
            apply_ppf(rom_path, patch_path, out_path)
            patched = out_path.read_bytes()
            self.assertEqual(patched[1024:1029], b"HELLO")
            self.assertEqual(patched[1029:1034], b"AAAAA")
            # Original must be untouched
            self.assertEqual(rom_path.read_bytes()[1024:1029], b"AAAAA")

    def test_archive_rom_and_multipatch_archive_forge_and_save_modes(self) -> None:
        base_gba = b"\x00" * 512
        patched_gba = b"\x00" * 16 + b"MOTHER3_ENG" + b"\x00" * (512 - 27)
        bps_eng = _build_bps_patch(base_gba, patched_gba)
        bps_alt = _build_bps_patch(base_gba, b"\x00" * 16 + b"ALT_VARIANT" + b"\x00" * (512 - 27))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._make_isolated_config(root)

            rom_zip = root / "Mother 3 (Japan).zip"
            with zipfile.ZipFile(rom_zip, "w") as zf:
                zf.writestr("Mother 3 (Japan).gba", base_gba)

            patch_zip = root / "Mother 3 Translations.zip"
            with zipfile.ZipFile(patch_zip, "w") as zf:
                zf.writestr("Mother 3 (English v1.3).bps", bps_eng)
                zf.writestr("Mother 3 (Alt).bps", bps_alt)

            entries = list_archive_patch_entries(patch_zip, cfg)
            self.assertEqual(len(entries), 2)
            self.assertIn("Mother 3 (English v1.3).bps", entries)

            # Default output name preserves base ROM name with optional ` (Patched)` suffix (off by default)
            self.assertEqual(
                suggest_patched_output_name(rom_zip, patch_zip, "Mother 3 (English v1.3).bps"),
                "Mother 3 (Japan)",
            )
            self.assertEqual(
                suggest_patched_output_name(rom_zip, root / "patch.bps", append_patched_tag=True),
                "Mother 3 (Japan) (Patched)",
            )
            self.assertEqual(
                suggest_patched_output_name(root / "Mother 3 (Japan) (Patched).gba", append_patched_tag=True),
                "Mother 3 (Japan) (Patched)",
            )

            # Mode A: Forge & Route to Library (GBA -> library/gba/)
            res_forge = patch_and_route(
                rom_zip,
                patch_zip,
                cfg,
                inner_patch_entry="Mother 3 (English v1.3).bps",
                route_to_library=True,
            )
            self.assertIsNotNone(res_forge.routing_outcome)
            routed_gba = cfg.paths.library_root / "gba" / "Mother 3 (Japan).gba"
            self.assertTrue(routed_gba.is_file())
            self.assertEqual(routed_gba.read_bytes(), patched_gba)
            # Originals must remain completely untouched
            self.assertTrue(rom_zip.is_file())
            self.assertTrue(patch_zip.is_file())

            # Mode B: Save directly to a custom folder + CLI `main.py patch` smoke
            out_dir = root / "custom_out"
            res_save = patch_and_route(
                rom_zip,
                patch_zip,
                cfg,
                output_name="Custom Name",
                inner_patch_entry="Mother 3 (Alt).bps",
                route_to_library=False,
                output_dir=out_dir,
            )
            self.assertIsNone(res_save.routing_outcome)
            saved_file = out_dir / "Custom Name.gba"
            self.assertTrue(saved_file.is_file())
            self.assertIn(b"ALT_VARIANT", saved_file.read_bytes())

            # Verify CLI `main.py patch` invokes cleanly
            cli_out = root / "cli_out"
            rc = cli_main.main([
                "--config", str(EXAMPLE_CONFIG),
                "patch", str(rom_zip), str(patch_zip),
                "--patch-entry", "Mother 3 (English v1.3).bps",
                "--name", "CLI Patched",
                "--output", str(cli_out),
            ])
            self.assertEqual(rc, 0)
            self.assertEqual((cli_out / "CLI Patched.gba").read_bytes(), patched_gba)

    def test_missing_xdelta3_error_message_is_os_aware(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._make_isolated_config(root)
            cfg_no_xd = replace(cfg, binaries=replace(cfg.binaries, xdelta3=None))

            rom = root / "Game.gba"
            rom.write_bytes(b"\x00" * 64)
            xd_patch = root / "hack.xdelta"
            xd_patch.write_bytes(b"\xd6\xc3\xc4\x00" + b"\x00" * 16)

            with self.assertRaises(PatchError) as ctx_lin:
                patch_and_route(
                    rom,
                    xd_patch,
                    replace(cfg_no_xd, platform_key="linux"),
                    route_to_library=False,
                    output_dir=root / "out",
                )
            self.assertIn("`xdelta3` in `tools/xdelta3/`", str(ctx_lin.exception))
            self.assertNotIn("xdelta3.exe", str(ctx_lin.exception))

            with self.assertRaises(PatchError) as ctx_win:
                patch_and_route(
                    rom,
                    xd_patch,
                    replace(cfg_no_xd, platform_key="windows"),
                    route_to_library=False,
                    output_dir=root / "out",
                )
            self.assertIn("`xdelta3.exe` in `tools/xdelta3/`", str(ctx_win.exception))


if __name__ == "__main__":
    unittest.main()
