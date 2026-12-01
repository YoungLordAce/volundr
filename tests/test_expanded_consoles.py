"""Synthetic byte-level unit tests for Phase 4B: 26 expanded consoles, Dreamcast .cdi, .smd deinterleaving, .ngc disambiguation, and backward-compatible config merging."""

from __future__ import annotations

from dataclasses import replace as dataclass_replace
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from src.binary_headers import (
    GB_NINTENDO_LOGO_BYTES,
    deinterleave_smd_block,
    sniff_binary_header,
)
from src.config_loader import ConfigError, load_config
from src.constants import DEFAULT_BUILTIN_SYSTEMS, is_ignored_sidecar_file
from src.converter import (
    ConversionError,
    convert_identified_item,
    deinterleave_smd_to_md,
    plan_conversion,
)
from src.identifier import identify_directory, identify_single_file
from src.models import ArchivePolicy, DetectionMethod
from src.router import ingest_target

PROJECT_ROOT = Path(__file__).resolve().parent.parent
EXAMPLE_CONFIG = PROJECT_ROOT / "config.example.toml"
DOCKER_EXAMPLE_CONFIG = PROJECT_ROOT / "config.docker.example.toml"


def _build_gb_rom(title: str = "TETRIS", cgb_flag: int = 0x00, size: int = 0x8000) -> bytes:
    buf = bytearray(size)
    buf[0x104:0x134] = GB_NINTENDO_LOGO_BYTES
    t_bytes = title.encode("ascii")[:15]
    buf[0x134 : 0x134 + len(t_bytes)] = t_bytes
    buf[0x143] = cgb_flag
    chk = 0
    for b in buf[0x134:0x14D]:
        chk = (chk - b - 1) & 0xFF
    buf[0x14D] = chk
    return bytes(buf)


def _interleave_md_to_smd(linear_rom: bytes) -> bytes:
    assert len(linear_rom) % 16384 == 0
    hdr = bytearray(512)
    hdr[0] = len(linear_rom) // 16384
    hdr[1] = 0x03
    hdr[8] = 0xAA
    hdr[9] = 0xBB
    hdr[10] = 0x06
    out = bytearray(hdr)
    for off in range(0, len(linear_rom), 16384):
        blk = linear_rom[off : off + 16384]
        odd = blk[1::2]
        even = blk[0::2]
        out.extend(odd)
        out.extend(even)
    return bytes(out)


def _build_genesis_linear(
    sig: bytes = b"SEGA MEGA DRIVE ",
    title: str = "SONIC THE HEDGEHOG",
    serial: str = "GM 00001009-00",
    size: int = 32768,
    mars_32x: bool = False,
) -> bytes:
    buf = bytearray(size)
    buf[0x100 : 0x100 + len(sig)] = sig
    tb = title.encode("ascii")[:48]
    buf[0x150 : 0x150 + len(tb)] = tb
    sb = serial.encode("ascii")[:14]
    buf[0x180 : 0x180 + len(sb)] = sb
    if mars_32x:
        buf[0x3C0 : 0x3C0 + 15] = b"MARS CHECK MODE"
    return bytes(buf)


def _build_sfo(entries: dict[str, str | int]) -> bytes:
    keys_buf = bytearray()
    data_buf = bytearray()
    index_entries: list[bytes] = []
    for k, v in entries.items():
        k_off = len(keys_buf)
        keys_buf.extend(k.encode("utf-8") + b"\x00")
        d_off = len(data_buf)
        if isinstance(v, int):
            fmt = 0x0404
            raw = struct.pack("<I", v)
            max_len = 4
        else:
            fmt = 0x0204
            raw = v.encode("utf-8") + b"\x00"
            max_len = len(raw)
        data_buf.extend(raw)
        while len(data_buf) % 4 != 0:
            data_buf.append(0)
        index_entries.append(struct.pack("<HHIII", k_off, fmt, len(raw), max_len, d_off))
    while len(keys_buf) % 4 != 0:
        keys_buf.append(0)
    key_table_off = 20 + len(index_entries) * 16
    data_table_off = key_table_off + len(keys_buf)
    header = struct.pack("<4sIIII", b"\x00PSF", 0x00000101, key_table_off, data_table_off, len(index_entries))
    return header + b"".join(index_entries) + bytes(keys_buf) + bytes(data_buf)


def _build_minimal_iso9660(
    sys_ident: str,
    root_files: dict[str, bytes] | None = None,
    root_dirs: dict[str, dict[str, bytes]] | None = None,
    sec0_override: bytes | None = None,
    sec1_override: bytes | None = None,
) -> bytes:
    root_files = root_files or {}
    root_dirs = root_dirs or {}
    sectors: dict[int, bytearray] = {}

    def _put_sector(lba: int, data: bytes) -> None:
        blk = bytearray(2048)
        blk[: len(data)] = data[:2048]
        sectors[lba] = blk

    if sec0_override:
        _put_sector(0, sec0_override)
    if sec1_override:
        _put_sector(1, sec1_override)

    next_lba = 22
    root_dir_buf = bytearray()

    def _add_dir_rec(buf: bytearray, name: str, lba: int, length: int, is_dir: bool) -> None:
        nb = name.encode("latin-1")
        rec_len = 33 + len(nb)
        if rec_len % 2 == 1:
            rec_len += 1
        rec = bytearray(rec_len)
        rec[0] = rec_len
        rec[2:6] = lba.to_bytes(4, "little")
        rec[6:10] = lba.to_bytes(4, "big")
        rec[10:14] = length.to_bytes(4, "little")
        rec[14:18] = length.to_bytes(4, "big")
        rec[25] = 0x02 if is_dir else 0x00
        rec[32] = len(nb)
        rec[33 : 33 + len(nb)] = nb
        buf.extend(rec)

    for fname, fdata in root_files.items():
        start_lba = next_lba
        n_secs = max(1, (len(fdata) + 2047) // 2048)
        for i in range(n_secs):
            _put_sector(start_lba + i, fdata[i * 2048 : (i + 1) * 2048])
        _add_dir_rec(root_dir_buf, fname, start_lba, len(fdata), False)
        next_lba += n_secs

    for dname, sub_files in root_dirs.items():
        sub_dir_lba = next_lba
        next_lba += 1
        sub_buf = bytearray()
        for sfname, sfdata in sub_files.items():
            flba = next_lba
            n_secs = max(1, (len(sfdata) + 2047) // 2048)
            for i in range(n_secs):
                _put_sector(flba + i, sfdata[i * 2048 : (i + 1) * 2048])
            _add_dir_rec(sub_buf, sfname, flba, len(sfdata), False)
            next_lba += n_secs
        _put_sector(sub_dir_lba, bytes(sub_buf))
        _add_dir_rec(root_dir_buf, dname, sub_dir_lba, len(sub_buf), True)

    root_lba = 20
    _put_sector(root_lba, bytes(root_dir_buf))

    pvd = bytearray(2048)
    pvd[0:6] = b"\x01CD001"
    pvd[6] = 1
    si = sys_ident.encode("ascii")[:32].ljust(32, b" ")
    pvd[8:40] = si
    pvd[156] = 34
    pvd[158:162] = root_lba.to_bytes(4, "little")
    pvd[166:170] = len(root_dir_buf).to_bytes(4, "little")
    pvd[181] = 0x02
    _put_sector(16, bytes(pvd))

    total_secs = max(next_lba + 2, 24)
    img = bytearray(total_secs * 2048)
    for lba, blk in sectors.items():
        img[lba * 2048 : (lba + 1) * 2048] = blk
    return bytes(img)


class ExpandedConsoleBinaryTests(unittest.TestCase):
    def test_gb_and_gbc_binary_signatures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gb = root / "unknown_mono.bin"
            gb.write_bytes(_build_gb_rom("LINKS AWAKENING", cgb_flag=0x00))
            res_gb = identify_single_file(gb)
            self.assertEqual(res_gb.system_id, "gb")
            self.assertEqual(res_gb.method, DetectionMethod.BINARY_MAGIC)
            self.assertEqual(res_gb.internal_title, "LINKS AWAKENING")

            gbc_only = root / "pokemon_crystal.bin"
            gbc_only.write_bytes(_build_gb_rom("PM_CRYSTAL", cgb_flag=0xC0))
            res_gbc = identify_single_file(gbc_only)
            self.assertEqual(res_gbc.system_id, "gbc")
            self.assertEqual(res_gbc.method, DetectionMethod.BINARY_MAGIC)

            gbc_dual = root / "zelda_dx.gb"
            gbc_dual.write_bytes(_build_gb_rom("ZELDA", cgb_flag=0x80))
            self.assertEqual(identify_single_file(gbc_dual).system_id, "gbc")

    def test_virtualboy_footer_signature(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vb = Path(tmp) / "wario_land.bin"
            buf = bytearray(512 * 1024)
            info_off = len(buf) - 0x220
            buf[info_off : info_off + 10] = b"WARIO LAND"
            buf[info_off + 20 : info_off + 25] = b"\x00\x00\x00\x00\x00"
            buf[info_off + 25 : info_off + 27] = b"01"
            buf[info_off + 27 : info_off + 31] = b"VMCJ"
            # Non-zero V810 reset vector at EOF - 0x10
            buf[-0x10:-0x0C] = b"\x28\xA8\x00\x00"
            vb.write_bytes(buf)

            res = identify_single_file(vb)
            self.assertEqual(res.system_id, "virtualboy")
            self.assertEqual(res.method, DetectionMethod.BINARY_MAGIC)
            self.assertEqual(res.internal_title, "WARIO LAND")
            self.assertEqual(res.product_serial, "VMCJ")

    def test_genesis_linear_32x_and_md_sidecar_disambiguation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            md_rom = root / "Sonic the Hedgehog.md"
            md_rom.write_bytes(_build_genesis_linear(b"SEGA GENESIS    ", "SONIC THE HEDGEHOG"))
            readme = root / "README.md"
            readme.write_text("# Sonic ROM Pack\nEnjoy!\n", encoding="utf-8")

            self.assertFalse(is_ignored_sidecar_file(md_rom))
            self.assertTrue(is_ignored_sidecar_file(readme))

            items = identify_directory(root)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0].system_id, "genesis")
            self.assertEqual(items[0].primary_file.name, "Sonic the Hedgehog.md")

            rom_32x = root / "Knuckles Chaotix.bin"
            rom_32x.write_bytes(
                _build_genesis_linear(b"SEGA 32X        ", "KNUCKLES CHAOTIX", mars_32x=True)
            )
            res_32x = identify_single_file(rom_32x)
            self.assertEqual(res_32x.system_id, "sega32x")
            self.assertEqual(res_32x.method, DetectionMethod.BINARY_MAGIC)

    def test_genesis_smd_deinterleave_and_routing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            linear = _build_genesis_linear(b"SEGA MEGA DRIVE ", "STREETS OF RAGE 2", size=32768)
            smd_bytes = _interleave_md_to_smd(linear)
            smd_path = root / "Streets of Rage 2 (romsfun.co).smd"
            smd_path.write_bytes(smd_bytes)

            # Verify binary detection extracts internal title from deinterleaved block 0
            res = identify_single_file(smd_path)
            self.assertEqual(res.system_id, "genesis")
            self.assertEqual(res.method, DetectionMethod.BINARY_MAGIC)
            self.assertEqual(res.internal_title, "STREETS OF RAGE 2")

            # Verify direct deinterleave produces byte-exact linear `.md`
            out_md = root / "out.md"
            written = deinterleave_smd_to_md(smd_path, out_md)
            self.assertEqual(written, len(linear))
            self.assertEqual(out_md.read_bytes(), linear)

            # Verify end-to-end strategy execution routes linear `.md` into `genesis/`
            cfg = load_config(EXAMPLE_CONFIG, platform_override="windows")
            lib_dir = root / "library"
            job_dir = root / "job"
            cfg = dataclass_replace(cfg, paths=dataclass_replace(cfg.paths, library_root=lib_dir))
            plan = plan_conversion(res, job_dir, cfg)
            self.assertIn("Deinterleave .smd -> linear .md", plan.action_description)
            art = convert_identified_item(res, job_dir, cfg)
            self.assertTrue(art.converted)
            self.assertEqual(art.output_files[0].suffix, ".md")
            self.assertEqual(art.output_files[0].read_bytes(), linear)

    def test_sms_gamegear_and_sg1000(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # SMS export region nibble = 4 at 0x7FFF (+ 512B copier header -> 0x81FF)
            sms = root / "AlexKidd.bin"
            buf_sms = bytearray(0x8000 + 512)
            buf_sms[0x7FF0 + 512 : 0x7FF8 + 512] = b"TMR SEGA"
            buf_sms[0x7FFF + 512] = 0x4C
            sms.write_bytes(buf_sms)
            self.assertEqual(identify_single_file(sms).system_id, "sms")

            # Game Gear export region nibble = 6 at 0x3FFF
            gg = root / "SonicGG.bin"
            buf_gg = bytearray(0x4000)
            buf_gg[0x3FF0:0x3FF8] = b"TMR SEGA"
            buf_gg[0x3FFF] = 0x6C
            gg.write_bytes(buf_gg)
            self.assertEqual(identify_single_file(gg).system_id, "gamegear")

            # SG-1000 extension fallback + bucket hint
            sg = root / "Flicky.sg"
            sg.write_bytes(b"\x00" * 16384)
            self.assertEqual(identify_single_file(sg).system_id, "sg1000")

    def test_pcengine_optional_512b_header_strip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            payload = bytes([0x42]) * 16384
            pce = root / "Bonks Adventure.pce"
            pce.write_bytes((b"\x00" * 512) + payload)

            res = identify_single_file(pce)
            self.assertEqual(res.system_id, "pcengine")

            base_cfg = load_config(EXAMPLE_CONFIG, platform_override="windows")
            job_dir = root / "job"

            # Default (`strip_pce_header = False`): untouched passthrough
            art_keep = convert_identified_item(res, job_dir, base_cfg)
            self.assertFalse(art_keep.converted)
            self.assertEqual(art_keep.output_files[0].stat().st_size, 16384 + 512)

            # Enabled (`strip_pce_header = True`): 512B copier header stripped
            cfg_strip = dataclass_replace(
                base_cfg,
                conversion=dataclass_replace(base_cfg.conversion, strip_pce_header=True),
            )
            plan_strip = plan_conversion(res, job_dir, cfg_strip)
            self.assertIn("Strip 512B copier header", plan_strip.action_description)
            art_strip = convert_identified_item(res, job_dir, cfg_strip)
            self.assertTrue(art_strip.converted)
            self.assertEqual(art_strip.output_files[0].read_bytes(), payload)

    def test_ngp_ngpc_and_gamecube_ngc_disambiguation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # Neo Geo Pocket monochrome (`0x23 == 0x00`)
            ngp = root / "KingOfFightersR1.ngp"
            buf_ngp = bytearray(0x400)
            buf_ngp[0x00:0x1C] = b"COPYRIGHT BY SNK CORPORATION"
            buf_ngp[0x23] = 0x00
            buf_ngp[0x24:0x30] = b"KOF R-1     "
            ngp.write_bytes(buf_ngp)
            res_ngp = identify_single_file(ngp)
            self.assertEqual(res_ngp.system_id, "ngp")
            self.assertEqual(res_ngp.internal_title, "KOF R-1")

            # Neo Geo Pocket Color `.ngc` (`0x23 == 0x10`) -> `ngpc`
            ngpc = root / "MetalSlug1st.ngc"
            buf_ngpc = bytearray(0x400)
            buf_ngpc[0x00:0x1C] = b" LICENSED BY SNK CORPORATION"
            buf_ngpc[0x23] = 0x10
            buf_ngpc[0x24:0x30] = b"METAL SLUG  "
            ngpc.write_bytes(buf_ngpc)
            res_ngpc = identify_single_file(ngpc)
            self.assertEqual(res_ngpc.system_id, "ngpc")
            self.assertEqual(res_ngpc.method, DetectionMethod.BINARY_MAGIC)

            # GameCube disc image named `.ngc` (`0x1C == 0xC2339F3D`) -> MUST identify as `gc`!
            gc_ngc = root / "SuperSmashBrosMelee.ngc"
            buf_gc = bytearray(0x100)
            buf_gc[0x00:0x06] = b"GALE01"
            buf_gc[0x1C:0x20] = b"\xc2\x33\x9f\x3d"
            buf_gc[0x20:0x30] = b"Super Smash Bros"
            gc_ngc.write_bytes(buf_gc)
            res_gc = identify_single_file(gc_ngc)
            self.assertEqual(res_gc.system_id, "gc")
            self.assertEqual(res_gc.method, DetectionMethod.BINARY_MAGIC)
            self.assertEqual(res_gc.product_serial, "GALE01")

    def test_wonderswan_and_wonderswancolor_footers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for fname, color_flag, expected_sys in (
                ("Gunpey.bin", 0x00, "wonderswan"),
                ("FinalFantasy.bin", 0x01, "wonderswancolor"),
            ):
                p = root / fname
                buf = bytearray(0x20000)
                buf[0] = 0x55
                buf[-16] = 0xEA
                buf[-9] = color_flag
                buf[-6] = 0x01  # ROM size code
                buf[-3] = 0x00  # RTC
                chk = sum(buf[:-2]) & 0xFFFF
                buf[-2:] = chk.to_bytes(2, "little")
                p.write_bytes(buf)
                res = identify_single_file(p)
                self.assertEqual(res.system_id, expected_sys)
                self.assertEqual(res.method, DetectionMethod.BINARY_MAGIC)

    def test_atari_lynx_jaguar_coleco_msx_vectrex(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # Atari 2600 / 5200 extension fallback
            a26 = root / "Pitfall.a26"
            a26.write_bytes(b"\x78\xD8" + b"\x00" * 4094)
            self.assertEqual(identify_single_file(a26).system_id, "atari2600")

            a52 = root / "Defender.a52"
            a52.write_bytes(b"\x00" * 16384)
            self.assertEqual(identify_single_file(a52).system_id, "atari5200")

            # Atari 7800 binary header
            a78 = root / "MsPacMan.bin"
            b78 = bytearray(0x200)
            b78[0] = 3
            b78[1:10] = b"ATARI7800"
            b78[0x11:0x1B] = b"MS PAC-MAN"
            a78.write_bytes(b78)
            r78 = identify_single_file(a78)
            self.assertEqual(r78.system_id, "atari7800")
            self.assertEqual(r78.internal_title, "MS PAC-MAN")

            # Atari Lynx binary header
            lnx = root / "ChipsChallenge.bin"
            blnx = bytearray(256)
            blnx[0:4] = b"LYNX"
            blnx[8:10] = (1).to_bytes(2, "little")
            blnx[10:25] = b"CHIPS CHALLENGE"
            lnx.write_bytes(blnx)
            rlnx = identify_single_file(lnx)
            self.assertEqual(rlnx.system_id, "lynx")
            self.assertEqual(rlnx.internal_title, "CHIPS CHALLENGE")

            # Atari Jaguar 0x0400 boot header
            jag = root / "Tempest2000.bin"
            bjag = bytearray(0x2000)
            bjag[0x400:0x404] = b"\x04\x04\x04\x04"
            bjag[0x404:0x408] = (0x00802000).to_bytes(4, "big")
            bjag[0x408:0x40C] = (0x00000000).to_bytes(4, "big")
            jag.write_bytes(bjag)
            self.assertEqual(identify_single_file(jag).system_id, "jaguar")

            # ColecoVision
            col = root / "DonkeyKong.bin"
            bcol = bytearray(0x4000)
            bcol[0:2] = b"\xaa\x55"
            bcol[0x0A:0x0C] = (0x8024).to_bytes(2, "little")
            bcol[0x24:0x4A] = b"DONKEY KONG/PRESENTED BY NINTENDO/1982"
            col.write_bytes(bcol)
            rcol = identify_single_file(col)
            self.assertEqual(rcol.system_id, "colecovision")
            self.assertEqual(rcol.internal_title, "DONKEY KONG")

            # MSX
            msx = root / "MetalGear.bin"
            bmsx = bytearray(0x8000)
            bmsx[0:2] = b"AB"
            bmsx[2:4] = (0x4010).to_bytes(2, "little")
            bmsx[10:16] = b"\x00" * 6
            msx.write_bytes(bmsx)
            self.assertEqual(identify_single_file(msx).system_id, "msx")

            # Vectrex
            vec = root / "MineStorm.bin"
            bvec = bytearray(0x2000)
            bvec[0:10] = b"g GCE 1982"
            vec.write_bytes(bvec)
            self.assertEqual(identify_single_file(vec).system_id, "vectrex")

    def test_optical_neogeocd_3do_cdi_xbox_and_dreamcast_cdi(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = load_config(EXAMPLE_CONFIG, platform_override="windows")

            # 1. Neo Geo CD ISO9660 (`IPL.TXT` + `ABS.TXT`)
            ngcd = root / "MetalSlugCD.iso"
            ngcd.write_bytes(
                _build_minimal_iso9660(
                    "NEO-GEO",
                    root_files={"IPL.TXT;1": b"DEMO.PRG,0,0\r\n", "ABS.TXT;1": b"METAL SLUG"},
                )
            )
            r_ngcd = identify_single_file(ngcd)
            self.assertEqual(r_ngcd.system_id, "neogeocd")
            self.assertIn("chdman createcd", plan_conversion(r_ngcd, root / "job", cfg).action_description)

            # 2. 3DO Opera FS (`\x01ZZZZZ\x01` at Sector 0)
            tdo = root / "RoadRash.iso"
            b3do = bytearray(4096)
            b3do[0:7] = b"\x01ZZZZZ\x01"
            b3do[0x28:0x32] = b"ROAD_RASH\x00"
            tdo.write_bytes(b3do)
            r_3do = identify_single_file(tdo)
            self.assertEqual(r_3do.system_id, "3do")
            self.assertEqual(r_3do.internal_title, "ROAD_RASH")
            self.assertIn("chdman createcd", plan_conversion(r_3do, root / "job", cfg).action_description)

            # 3. Philips CD-i (`\x01CD-I ` at Sector 16 inside raw 2352B Mode 2 .bin + .cue)
            cdi_bin = root / "HotelMario.bin"
            bcdi = bytearray(20 * 2352)
            pvd_off = 16 * 2352 + 24
            bcdi[pvd_off : pvd_off + 6] = b"\x01CD-I "
            bcdi[pvd_off + 40 : pvd_off + 51] = b"HOTEL MARIO"
            cdi_bin.write_bytes(bcdi)
            cdi_cue = root / "HotelMario.cue"
            cdi_cue.write_text('FILE "HotelMario.bin" BINARY\n  TRACK 01 MODE2/2352\n    INDEX 01 00:00:00\n', encoding="utf-8")
            r_cdi = identify_single_file(cdi_cue)
            self.assertEqual(r_cdi.system_id, "cdi")
            self.assertEqual(r_cdi.internal_title, "HOTEL MARIO")
            self.assertIn("chdman createcd", plan_conversion(r_cdi, root / "job", cfg).action_description)

            # 4. Original Xbox XDVDFS (`MICROSOFT*XBOX*MEDIA` at `0x10000`)
            xbox = root / "Halo.iso"
            bxbox = bytearray(0x10040)
            bxbox[0x10000:0x10014] = b"MICROSOFT*XBOX*MEDIA"
            xbox.write_bytes(bxbox)
            r_xbox = identify_single_file(xbox)
            self.assertEqual(r_xbox.system_id, "xbox")
            self.assertEqual(r_xbox.method, DetectionMethod.BINARY_MAGIC)

            # 5. Dreamcast DiscJuggler `.cdi` + graceful fallback when `chdman` rejects selfboot `.cdi`
            dc_cdi = root / "CrazyTaxi.cdi"
            bdc = bytearray(0x10000)
            bdc[0x4000 : 0x4000 + 15] = b"SEGA SEGAKATANA"
            bdc[0x4040 : 0x4049] = b"MK-51035 "
            bdc[0x4080 : 0x408A] = b"CRAZY TAXI"
            bdc[-8:-4] = (0x80000006).to_bytes(4, "little")
            dc_cdi.write_bytes(bdc)
            r_dc = identify_single_file(dc_cdi)
            self.assertEqual(r_dc.system_id, "dreamcast")
            self.assertEqual(r_dc.internal_title, "CRAZY TAXI")

            fake_chdman = root / "chdman.exe"
            fake_chdman.write_bytes(b"FAKE")
            cfg_with_chd = dataclass_replace(cfg, binaries=dataclass_replace(cfg.binaries, chdman=fake_chdman))
            with patch("src.converter._convert_chd", side_effect=ConversionError("unsupported selfboot cdi")):
                art_dc = convert_identified_item(r_dc, root / "job_dc", cfg_with_chd)
            self.assertFalse(art_dc.converted)
            self.assertEqual(art_dc.output_files, (dc_cdi,))

    def test_ps3_iso_jb_folder_and_pkg(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = load_config(EXAMPLE_CONFIG, platform_override="windows")

            # 1. PS3 `.iso` with `PlayStation3` + `PS3_GAME/PARAM.SFO`
            sfo = _build_sfo({"TITLE": "Demon's Souls", "TITLE_ID": "BLUS30443", "APP_VER": "01.00"})
            ps3_iso = root / "BLUS30443.iso"
            ps3_iso.write_bytes(
                _build_minimal_iso9660(
                    "PS3VOLUME",
                    root_files={"PS3_DISC.SFB;1": b".SFB"},
                    root_dirs={"PS3_GAME": {"PARAM.SFO;1": sfo}},
                    sec1_override=b"PlayStation3" + b"\x00" * 32,
                )
            )
            r_iso = identify_single_file(ps3_iso)
            self.assertEqual(r_iso.system_id, "ps3")
            self.assertEqual(r_iso.internal_title, "Demon's Souls")
            self.assertEqual(r_iso.product_serial, "BLUS30443")

            # 2. PS3 `.pkg` (`pkg_type == 1`) + `.rap` companion
            ps3_pkg = root / "Journey.pkg"
            bpkg = bytearray(0x100)
            bpkg[0:4] = b"\x7fPKG"
            bpkg[6:8] = (1).to_bytes(2, "big")
            cid = b"UP9000-NPUA80275_00-JOURNEYPS3000001"
            bpkg[0x30 : 0x30 + len(cid)] = cid
            ps3_pkg.write_bytes(bpkg)
            rap = root / "UP9000-NPUA80275_00-JOURNEYPS3000001.rap"
            rap.write_bytes(b"\x11" * 16)
            r_pkg = identify_single_file(ps3_pkg)
            self.assertEqual(r_pkg.system_id, "ps3")
            self.assertEqual(r_pkg.product_serial, "NPUA80275")
            self.assertEqual(r_pkg.companion_files, (rap.resolve(),))

            # 3. PS3 Jailbreak folder (`PS3_GAME/PARAM.SFO`) staged & routed cleanly
            jb_root = root / "drop" / "Demons Souls (USA)"
            (jb_root / "PS3_GAME" / "USRDIR").mkdir(parents=True)
            (jb_root / "PS3_GAME" / "PARAM.SFO").write_bytes(sfo)
            (jb_root / "PS3_GAME" / "USRDIR" / "EBOOT.BIN").write_bytes(b"SCE\x00" + b"\x00" * 64)
            (jb_root / "PS3_DISC.SFB").write_bytes(b".SFB")

            items = identify_directory(jb_root)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0].system_id, "ps3")
            self.assertEqual(items[0].product_serial, "BLUS30443")

            lib_dir = root / "library"
            lib_dir.mkdir(parents=True, exist_ok=True)
            staging = root / ".staging"
            processed = root / "processed"
            quarantine = root / "quarantine"
            run_cfg = dataclass_replace(
                cfg,
                paths=dataclass_replace(
                    cfg.paths,
                    watch_dir=root / "drop",
                    staging_dir=staging,
                    processed_dir=processed,
                    quarantine_dir=quarantine,
                    library_root=lib_dir,
                ),
            )
            outcome = ingest_target(jb_root, run_cfg, dry_run=False)
            self.assertEqual(len(outcome.quarantined_files), 0)
            self.assertEqual(len(outcome.routed_files), 1)
            routed_dir = outcome.routed_files[0]
            self.assertTrue((routed_dir / "PS3_GAME" / "PARAM.SFO").is_file())
            self.assertTrue((routed_dir / "PS3_DISC.SFB").is_file())


class BackwardCompatibleConfigTests(unittest.TestCase):
    def test_legacy_23_system_config_auto_merges_all_builtin_systems(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(
                '[general]\npost_process_action = "move"\n'
                '[paths.windows]\nlibrary_root = "Z:\\\\roms"\n'
                '[paths.linux]\nlibrary_root = "/mnt/roms"\n'
                '[systems.psx]\nfolder = "custom_ps1"\narchive_policy = "extract"\n'
                '[systems.xbox]\nenabled = false\n',
                encoding="utf-8",
            )
            cfg = load_config(cfg_path, platform_override="windows")
            self.assertTrue(cfg.general.auto_register_builtin_systems)
            # Custom override preserved
            self.assertEqual(cfg.systems["psx"].folder, "custom_ps1")
            # Explicit `enabled = false` excluded
            self.assertNotIn("xbox", cfg.systems)
            # Newly added built-in systems auto-registered
            for expected_id in ("gb", "gbc", "genesis", "sega32x", "sms", "gamegear", "ngpc", "neogeocd", "3do", "cdi", "ps3"):
                self.assertIn(expected_id, cfg.systems)
            self.assertEqual(len(cfg.systems), len(DEFAULT_BUILTIN_SYSTEMS) - 1)

    def test_disable_auto_register_builtin_systems(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(
                '[general]\nauto_register_builtin_systems = false\n'
                '[paths.windows]\nlibrary_root = "Z:\\\\roms"\n'
                '[systems.gba]\nfolder = "gba"\narchive_policy = "keep_zip"\n',
                encoding="utf-8",
            )
            cfg = load_config(cfg_path, platform_override="windows")
            self.assertFalse(cfg.general.auto_register_builtin_systems)
            self.assertEqual(set(cfg.systems.keys()), {"gba"})
            self.assertEqual(cfg.systems["gba"].archive_policy, ArchivePolicy.KEEP_ZIP)

    def test_empty_systems_raises_when_auto_register_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(
                '[general]\nauto_register_builtin_systems = false\n'
                '[paths.windows]\nlibrary_root = "Z:\\\\roms"\n',
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                load_config(cfg_path, platform_override="windows")

    def test_example_and_docker_configs_cover_all_builtin_systems(self) -> None:
        ex_cfg = load_config(EXAMPLE_CONFIG, platform_override="windows")
        doc_cfg = load_config(DOCKER_EXAMPLE_CONFIG, platform_override="linux")
        self.assertEqual(set(ex_cfg.systems.keys()), set(DEFAULT_BUILTIN_SYSTEMS.keys()))
        self.assertEqual(set(doc_cfg.systems.keys()), set(DEFAULT_BUILTIN_SYSTEMS.keys()))


if __name__ == "__main__":
    unittest.main()
