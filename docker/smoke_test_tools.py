#!/usr/bin/env python3
"""
End-to-end functional smoke test for ALL 9 external CLI tools + built-in 3DS crypto
inside the Völundr Docker container (run as non-root PUID:PGID in CI).

Unlike `volundr doctor` (which checks binary presence/permissions), this script
actually executes every single tool on synthetic inputs and verifies valid outputs
so broken runtimes (e.g. missing `libicu` for .NET 10, Python 3.11 `IntEnum` bugs
in `squirrel`, missing shared libs in `dolphin-tool`, etc.) fail CI loudly.
"""

from __future__ import annotations

from dataclasses import replace
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile

sys.path.insert(0, "/app")

import main as volundr_main
from src.config_loader import load_config
from src.converter import _merge_switch_bundle, ensure_squirrel_keys_txt
from src.models import DetectionMethod, IdentificationResult


def _run(cmd: list[str], *, cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        timeout=90.0,
        check=False,
    )
    if check and proc.returncode != 0:
        raise RuntimeError(
            f"Command failed (rc={proc.returncode}): {' '.join(cmd)}\n"
            f"--- stdout ---\n{proc.stdout}\n--- stderr ---\n{proc.stderr}"
        )
    return proc


def _build_synthetic_switch_nsp(
    nsp_path: Path,
    keys_map: dict[str, str],
    title_id_hex: str,
    *,
    is_patch: bool = False,
    base_title_id_hex: str | None = None,
    version: int = 0,
    master_key_rev: int = 0,
    with_titlerights: bool = False,
) -> None:
    """
    Create a minimal AES-XTS-encrypted Switch `.nsp` (`Application` or `Patch`) with
    `Content.META` + `Content.CONTROL` + `Content.PROGRAM`, optionally using titlekey
    rights encryption (`.tik` + `.cert` + `rightsId`) and high `master_key_rev` (e.g. `0x12`).
    """
    from Crypto.Cipher import AES

    def _pfs0(entries: list[tuple[str, bytes]]) -> bytes:
        str_table = bytearray()
        name_offsets: list[int] = []
        for name, _ in entries:
            name_offsets.append(len(str_table))
            str_table.extend(name.encode("utf-8") + b"\x00")
        pad_len = (0x10 - ((0x10 + len(entries) * 0x18 + len(str_table)) % 0x10)) % 0x10
        str_table.extend(b"\x00" * pad_len)
        header = bytearray(b"PFS0")
        header.extend(struct.pack("<III", len(entries), len(str_table), 0))
        data_offset = 0
        for (_, data), noff in zip(entries, name_offsets):
            header.extend(struct.pack("<QQII", data_offset, len(data), noff, 0))
            data_offset += len(data)
        header.extend(str_table)
        for _, data in entries:
            header.extend(data)
        return bytes(header)

    def _xts_encrypt(header_key: bytes, data: bytes, sector_size: int = 0x200) -> bytes:
        k1 = AES.new(header_key[:16], AES.MODE_ECB)
        k2 = AES.new(header_key[16:], AES.MODE_ECB)
        out = bytearray()
        for sector in range(len(data) // sector_size):
            sec_data = data[sector * sector_size : (sector + 1) * sector_size]
            tweak = bytearray(k2.encrypt(sector.to_bytes(16, "big")))
            for blk in range(0, sector_size, 16):
                chunk = sec_data[blk : blk + 16]
                xored = bytes(a ^ b for a, b in zip(chunk, tweak))
                enc = k1.encrypt(xored)
                out.extend(a ^ b for a, b in zip(enc, tweak))
                carry = 0
                for j in range(16):
                    nxt = (tweak[j] >> 7) & 1
                    tweak[j] = ((tweak[j] << 1) | carry) & 0xFF
                    carry = nxt
                if carry:
                    tweak[0] ^= 0x87
        return bytes(out)

    def _derive_kek(src: bytes, master: bytes, kek_seed: bytes, key_seed: bytes) -> bytes:
        kek = AES.new(master, AES.MODE_ECB).decrypt(kek_seed)
        src_kek = AES.new(kek, AES.MODE_ECB).decrypt(src)
        return AES.new(src_kek, AES.MODE_ECB).decrypt(key_seed)

    mk_idx = max(0, master_key_rev - 1) if master_key_rev >= 2 else 0
    master_key = bytes.fromhex(keys_map[f"master_key_{mk_idx:02x}"])
    header_key = bytes.fromhex(keys_map["header_key"])
    kak_app = _derive_kek(
        bytes.fromhex(keys_map["key_area_key_application_source"]),
        master_key,
        bytes.fromhex(keys_map["aes_kek_generation_source"]),
        bytes.fromhex(keys_map["aes_key_generation_source"]),
    )
    plain_titlekey = bytes.fromhex("A5" * 16)
    enc_keyblock = AES.new(kak_app, AES.MODE_ECB).encrypt(bytes(range(64)))
    tid_be = bytes.fromhex(title_id_hex)
    tid_le = tid_be[::-1]
    rights_id = (tid_be + b"\x00" * 7 + bytes([master_key_rev])) if with_titlerights else (b"\x00" * 16)
    crypto_type = 2 if master_key_rev >= 2 else master_key_rev
    crypto_type2 = master_key_rev if master_key_rev >= 3 else 0

    def _make_nca(content_type: int, sec0_payload: bytes, fs_type: int = 0, *, use_rights: bool = False) -> bytes:
        aligned_len = ((len(sec0_payload) + 0x1FF) // 0x200) * 0x200
        padded_payload = sec0_payload + b"\x00" * (aligned_len - len(sec0_payload))
        total_size = 0xC00 + len(padded_payload)
        hdr = bytearray(0xC00)
        hdr[0x200:0x204] = b"NCA3"
        hdr[0x204] = 0
        hdr[0x205] = content_type
        hdr[0x206] = crypto_type
        hdr[0x207] = 0
        hdr[0x208:0x210] = struct.pack("<Q", total_size)
        hdr[0x210:0x218] = tid_le
        hdr[0x220] = crypto_type2
        if use_rights:
            hdr[0x230:0x240] = rights_id
        hdr[0x240:0x248] = struct.pack("<II", 0xC00 // 0x200, total_size // 0x200)
        hdr[0x300:0x340] = enc_keyblock
        if fs_type:
            hdr[0x403] = fs_type
            hdr[0x404] = 1
            hdr[0x440:0x448] = struct.pack("<Q", 0)
            hdr[0x448:0x450] = struct.pack("<Q", len(sec0_payload))
        return _xts_encrypt(header_key, bytes(hdr)) + padded_payload

    seed_byte = "44" if is_patch else "11"
    ctrl_byte = "66" if is_patch else "33"
    meta_byte = "55" if is_patch else "22"
    prog_nca_id = bytes.fromhex(seed_byte * 16)
    prog_nca_bytes = _make_nca(
        content_type=0,
        sec0_payload=(b"VOLUNDR_PATCH_DATA_" if is_patch else b"VOLUNDR_DOCKER_SWITCH_DATA") * 4000,
        fs_type=0,
        use_rights=with_titlerights,
    )

    ctrl_nca_id = bytes.fromhex(ctrl_byte * 16)
    ctrl_nca_bytes = _make_nca(content_type=2, sec0_payload=b"\x00" * 0x1000, fs_type=0, use_rights=with_titlerights)

    cnmt = bytearray(0x30 + 2 * 0x38)
    cnmt[0x00:0x08] = tid_le
    cnmt[0x08:0x0C] = struct.pack("<I", version)
    cnmt[0x0C] = 0x81 if is_patch else 0x80
    cnmt[0x0E:0x10] = struct.pack("<H", 0x10)
    cnmt[0x10:0x12] = struct.pack("<H", 2)
    cnmt[0x12:0x14] = struct.pack("<H", 0)
    if is_patch and base_title_id_hex:
        cnmt[0x20:0x28] = bytes.fromhex(base_title_id_hex)[::-1]
    cnmt[0x30 + 0x20 : 0x30 + 0x30] = prog_nca_id
    cnmt[0x30 + 0x30 : 0x30 + 0x36] = len(prog_nca_bytes).to_bytes(6, "little")
    cnmt[0x30 + 0x36] = 1
    cnmt[0x68 + 0x20 : 0x68 + 0x30] = ctrl_nca_id
    cnmt[0x68 + 0x30 : 0x68 + 0x36] = len(ctrl_nca_bytes).to_bytes(6, "little")
    cnmt[0x68 + 0x36] = 3

    cnmt_prefix = "Patch" if is_patch else "Application"
    cnmt_pfs0 = _pfs0([(f"{cnmt_prefix}_{title_id_hex.lower()}.cnmt", bytes(cnmt))])
    meta_nca_bytes = _make_nca(content_type=1, sec0_payload=cnmt_pfs0, fs_type=2, use_rights=False)

    entries: list[tuple[str, bytes]] = [
        ((meta_byte * 16) + ".cnmt.nca", meta_nca_bytes),
        (ctrl_nca_id.hex() + ".nca", ctrl_nca_bytes),
        (prog_nca_id.hex() + ".nca", prog_nca_bytes),
    ]
    if with_titlerights:
        titlekek = AES.new(master_key, AES.MODE_ECB).decrypt(bytes.fromhex(keys_map["titlekek_source"]))
        enc_titlekey = AES.new(titlekek, AES.MODE_ECB).encrypt(plain_titlekey)
        tik = bytearray(0x2C0)
        struct.pack_into("<I", tik, 0x00, 0x00010004)
        tik[0x180:0x190] = enc_titlekey
        tik[0x280] = 0x02
        tik[0x281] = 0x00
        tik[0x285] = master_key_rev
        tik[0x2A0:0x2B0] = rights_id
        entries.append((f"{rights_id.hex()}.tik", bytes(tik)))
        entries.append((f"{rights_id.hex()}.cert", b"\x00" * 0x700))

    nsp_path.write_bytes(_pfs0(entries))


def main() -> int:
    print(f"Running 9-tool functional container smoke test as uid={os.getuid()} gid={os.getgid()}...")

    # 0. Verify doctor checks & VOLUNDR_* env override
    cfg = load_config("/config/config.toml")
    assert cfg.general.post_process_action.value == "delete", cfg.general.post_process_action
    rows = {item: (status, detail) for _cat, item, status, detail in volundr_main.collect_doctor_checks(cfg)}
    required = [
        "7z (Archives)",
        "chdman (PS1/PS2/PSP/Sega)",
        "psxpackager (PS1 Multi-Disc)",
        "DolphinTool (GC/Wii)",
        "squirrel (Switch NSCB)",
        "zarchive (Wii U .wua)",
        "cdecrypt (Wii U NUS)",
        "pkg2zip (PS Vita .pkg)",
        "xdelta3 (ROM Patches)",
        "library_root (linux)",
    ]
    for key in required:
        st, det = rows.get(key, ("MISSING", ""))
        assert st == "OK", f"Doctor check failed: {key}: {st} ({det})"
    assert "VOLUNDR_* Env Overrides" in rows
    print("[OK] 0/10 Doctor checks & VOLUNDR_* env overrides")

    with tempfile.TemporaryDirectory(prefix="volundr_smoke_", dir="/staging") as tmp:
        work = Path(tmp)

        # 1. 7zz: pack + list (-slt) + extract-to-stdout + full extract
        seven_zip = str(cfg.binaries.seven_zip)
        src_bin = work / "payload.bin"
        payload = os.urandom(65536)
        src_bin.write_bytes(payload)
        arc_7z = work / "test.7z"
        _run([seven_zip, "a", "-y", str(arc_7z), str(src_bin)])
        lst = _run([seven_zip, "l", "-slt", str(arc_7z)])
        assert "payload.bin" in lst.stdout
        ext_dir = work / "ext_7z"
        _run([seven_zip, "x", "-y", f"-o{ext_dir}", str(arc_7z)])
        assert (ext_dir / "payload.bin").read_bytes() == payload
        print("[OK] 1/10 7zz (pack, -slt list, extract, byte verify)")

        # 2. chdman: createcd -> info -> extractcd -> byte verify
        chdman = str(cfg.binaries.chdman)
        cd_bin = work / "disc.bin"
        cd_cue = work / "disc.cue"
        # 150 raw Mode1/2352 sectors (150 * 2352 = 352,800 bytes)
        sector = bytearray(2352)
        sector[0:12] = b"\x00" + b"\xff" * 10 + b"\x00"
        sector[15] = 1  # Mode 1
        sector[16:2064] = (b"VOLUNDR_CD_TEST!" * 128)
        cd_bin.write_bytes(bytes(sector) * 150)
        cd_cue.write_text('FILE "disc.bin" BINARY\n  TRACK 01 MODE1/2352\n    INDEX 01 00:00:00\n', encoding="utf-8")
        out_chd = work / "disc.chd"
        _run([chdman, "createcd", "-i", str(cd_cue), "-o", str(out_chd), "-f"])
        assert out_chd.read_bytes()[:8] == b"MComprHD", f"Invalid CHD magic: {out_chd.read_bytes()[:8]!r}"
        info_out = _run([chdman, "info", "-i", str(out_chd)])
        assert "CHD" in info_out.stdout
        out_cue2 = work / "disc_out.cue"
        out_bin2 = work / "disc_out.bin"
        _run([chdman, "extractcd", "-i", str(out_chd), "-o", str(out_cue2), "-ob", str(out_bin2), "-f"])
        assert out_bin2.stat().st_size == cd_bin.stat().st_size
        print("[OK] 2/10 chdman (createcd -> info -> extractcd round-trip)")

        # 3. psxpackager: execute .NET 10 runtime + libicu globalization check
        psxp = str(cfg.binaries.psxpackager)
        psx_proc = _run([psxp, "-h"], check=False)
        psx_out = f"{psx_proc.stdout}\n{psx_proc.stderr}"
        assert "Couldn't find a valid ICU" not in psx_out, psx_out
        assert "Failed to load" not in psx_out, psx_out
        assert "PSXPackager" in psx_out or "Usage" in psx_out or psx_proc.returncode in (0, 1), psx_out
        print("[OK] 3/10 psxpackager (.NET 10 + libicu runtime execution)")

        # 4. dolphin-tool: optional ldd check + convert synthetic GameCube ISO -> RVZ (zstd)
        dolphin = str(cfg.binaries.dolphin_tool)
        if shutil.which("ldd"):
            ldd_out = _run(["ldd", dolphin])
            assert "not found" not in ldd_out.stdout, ldd_out.stdout
        gc_iso = work / "gc_test.iso"
        gc_hdr = bytearray(2 * 1024 * 1024)
        gc_hdr[0x00:0x06] = b"GALE01"
        gc_hdr[0x1C:0x20] = b"\xc2\x33\x9f\x3d"  # GameCube magic
        gc_hdr[0x20:0x30] = b"VolundrSmokeTest"
        gc_iso.write_bytes(bytes(gc_hdr))
        out_rvz = work / "gc_test.rvz"
        _run([dolphin, "convert", "-i", str(gc_iso), "-o", str(out_rvz), "-f", "rvz", "-b", "131072", "-c", "zstd", "-l", "5"])
        assert out_rvz.read_bytes()[:4] == b"RVZ\x01", f"Invalid RVZ magic: {out_rvz.read_bytes()[:8]!r}"
        print(f"[OK] 4/10 dolphin-tool (GC ISO -> RVZ zstd-5: {out_rvz.stat().st_size:,} bytes)")

        # 5. squirrel: full Völundr `_merge_switch_bundle()` pipeline in BOTH `xci` and `nsp` (`-t cnsp`)
        #    modes with uppercase `.NSP` Base + FW 19.0 (`masterKeyRev=0x12`) titlekey-encrypted Update!
        keys_map = {
            "header_key": "00" * 16 + "11" * 16,
            "aes_kek_generation_source": "22" * 16,
            "aes_key_generation_source": "33" * 16,
            "key_area_key_application_source": "44" * 16,
            "key_area_key_ocean_source": "55" * 16,
            "key_area_key_system_source": "66" * 16,
            "titlekek_source": "77" * 16,
            **{f"master_key_{i:02x}": f"{(0x80 + i):02x}" * 16 for i in range(0x14)},
        }
        dummy_prod_keys = Path("/config/tools/nscb/ztools/prod.keys")
        dummy_prod_keys.parent.mkdir(parents=True, exist_ok=True)
        dummy_prod_keys.write_text("\n".join(f"{k} = {v}" for k, v in keys_map.items()) + "\n", encoding="utf-8")
        try:
            cfg_with_keys = load_config("/config/config.toml")
            synced = ensure_squirrel_keys_txt(cfg_with_keys)
            assert synced.is_file(), synced
            test_tid = "0100000000010000"
            upd_tid = "0100000000010800"
            # Deliberately use uppercase `.NSP` to also verify case-normalization guard!
            nsp_path = work / f"BayonettaSmoke [{test_tid}][v0].NSP"
            upd_path = work / f"BayonettaSmoke [{upd_tid}][v65536].nsp"
            _build_synthetic_switch_nsp(nsp_path, keys_map, title_id_hex=test_tid)
            _build_synthetic_switch_nsp(
                upd_path,
                keys_map,
                title_id_hex=upd_tid,
                is_patch=True,
                base_title_id_hex=test_tid,
                version=65536,
                master_key_rev=0x12,
                with_titlerights=True,
            )
            in_sz = nsp_path.stat().st_size
            item = IdentificationResult(
                system_id="switch",
                method=DetectionMethod.BINARY_MAGIC,
                confidence="high",
                reason="smoke-test",
                primary_file=nsp_path,
                companion_files=(upd_path,),
                is_multifile_switch=True,
            )

            # 5a. `-t xci` multi-file merge (Base + FW19 titlekey-encrypted Update)
            sw_job_xci = work / "switch_job_xci"
            sw_job_xci.mkdir()
            cfg_xci = replace(cfg_with_keys, conversion=replace(cfg_with_keys.conversion, switch_merge_format="xci"))
            merged_xci = _merge_switch_bundle(item, sw_job_xci, cfg_xci)
            assert len(merged_xci) == 1
            out_xci = merged_xci[0]
            out_sz = out_xci.stat().st_size
            assert not out_xci.stem.upper().startswith("UNKNOWN"), out_xci.name
            assert test_tid in out_xci.name.upper(), out_xci.name
            assert out_sz >= in_sz, f"Truncated XCI: {out_sz} < {in_sz}"
            assert out_xci.read_bytes()[0x100:0x104] == b"HEAD", "Missing XCI HEAD magic"

            # 5b. `-t cnsp` multi-file merge (regression test for `int('false')` crash!)
            sw_job_nsp = work / "switch_job_nsp"
            sw_job_nsp.mkdir()
            cfg_nsp = replace(cfg_with_keys, conversion=replace(cfg_with_keys.conversion, switch_merge_format="nsp"))
            merged_nsp = _merge_switch_bundle(item, sw_job_nsp, cfg_nsp)
            assert len(merged_nsp) == 1
            out_nsp = merged_nsp[0]
            nsp_sz = out_nsp.stat().st_size
            assert not out_nsp.stem.upper().startswith("UNKNOWN"), out_nsp.name
            assert test_tid in out_nsp.name.upper(), out_nsp.name
            assert nsp_sz >= in_sz, f"Truncated NSP: {nsp_sz} < {in_sz}"
            assert out_nsp.read_bytes()[:4] == b"PFS0", "Missing NSP PFS0 magic"
            print(
                f"[OK] 5/10 squirrel (Base + FW19 .tik Update -> `{out_xci.name}` [{out_sz:,} B] "
                f"& `{out_nsp.name}` [{nsp_sz:,} B])"
            )
        finally:
            dummy_prod_keys.unlink(missing_ok=True)
            if cfg.binaries.squirrel is not None:
                (cfg.binaries.squirrel.parent / "keys.txt").unlink(missing_ok=True)

        # 6. zarchive: pack synthetic Wii U Loadiine tree -> .wua and verify ZArchive magic
        zarchive = str(cfg.binaries.zarchive)
        wiiu_tree = work / "wiiu_loadiine"
        (wiiu_tree / "code").mkdir(parents=True)
        (wiiu_tree / "content").mkdir(parents=True)
        (wiiu_tree / "meta").mkdir(parents=True)
        (wiiu_tree / "code" / "app.rpx").write_bytes(b"RPX_SMOKE_TEST" * 256)
        (wiiu_tree / "content" / "data.bin").write_bytes(os.urandom(8192))
        (wiiu_tree / "meta" / "meta.xml").write_text("<menu><title_id>000500001010EC00</title_id></menu>", encoding="utf-8")
        out_wua = work / "smoke.wua"
        _run([zarchive, str(wiiu_tree), str(out_wua)])
        wua_bytes = out_wua.read_bytes()
        assert len(wua_bytes) > 64 and wua_bytes[-4:] == b"\x16\x9f\x52\xd6", f"Invalid ZArchive footer: {wua_bytes[-4:]!r}"
        print(f"[OK] 6/10 zarchive (Loadiine -> .wua: {len(wua_bytes):,} bytes)")

        # 7. cdecrypt: verify static binary runs cleanly without linker/runtime failure
        cdecrypt = str(cfg.binaries.cdecrypt)
        cd_proc = _run([cdecrypt], check=False)
        cd_out = f"{cd_proc.stdout}\n{cd_proc.stderr}".lower()
        assert cd_proc.returncode >= 0 and ("cdecrypt" in cd_out or "usage" in cd_out), cd_out
        print("[OK] 7/10 cdecrypt (static binary execution)")

        # 8. pkg2zip: verify static binary runs cleanly without linker/runtime failure
        pkg2zip = str(cfg.binaries.pkg2zip)
        p2z_proc = _run([pkg2zip], check=False)
        p2z_out = f"{p2z_proc.stdout}\n{p2z_proc.stderr}".lower()
        assert p2z_proc.returncode >= 0 and ("pkg2zip" in p2z_out or "usage" in p2z_out), p2z_out
        print("[OK] 8/10 pkg2zip (static binary execution)")

        # 9. xdelta3: encode + decode round-trip patch test
        xdelta3 = str(cfg.binaries.xdelta3)
        xd_base = work / "base.rom"
        xd_mod = work / "mod.rom"
        xd_patch = work / "delta.xdelta"
        xd_restored = work / "restored.rom"
        base_bytes = b"A" * 32768 + b"B" * 32768
        mod_bytes = b"A" * 32768 + b"VOLUNDR_PATCHED!" + b"B" * (32768 - 16)
        xd_base.write_bytes(base_bytes)
        xd_mod.write_bytes(mod_bytes)
        _run([xdelta3, "-e", "-f", "-s", str(xd_base), str(xd_mod), str(xd_patch)])
        _run([xdelta3, "-d", "-f", "-s", str(xd_base), str(xd_patch), str(xd_restored)])
        assert xd_restored.read_bytes() == mod_bytes
        print("[OK] 9/10 xdelta3 (encode + decode byte-for-byte round-trip)")

        # 10. Built-in 3DS & PS3 pycryptodome runtime check (+ optional native PS3Dec)
        from Crypto.Cipher import AES
        ct = AES.new(b"\x00" * 16, AES.MODE_ECB).encrypt(b"\x00" * 16)
        assert len(ct) == 16
        if cfg.binaries.ps3dec is not None and cfg.binaries.ps3dec.is_file():
            ps3_proc = _run([str(cfg.binaries.ps3dec)], check=False)
            assert ps3_proc.returncode >= 0
            print("[OK] 10/10 built-in 3DS/PS3 AES crypto + native PS3Dec")
        else:
            print("[OK] 10/10 built-in 3DS/PS3 AES crypto (pycryptodome)")

    print("ALL 9 EXTERNAL TOOLS + BUILT-IN 3DS CRYPTO PASSED FUNCTIONAL CONTAINER SMOKE TESTS!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
