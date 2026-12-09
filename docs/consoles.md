# Supported Consoles & Conversion Rules

Völundr uses a strict **4-tier binary-first identification pipeline** — verifying binary magic bytes, cartridge checksum headers, ISO9660/Opera/CD-RTOS/XDVDFS disc structures, and zero-extraction FBNeo chip CRC32 hashes before falling back to directory context or file extensions.

All **50 built-in console definitions** are auto-registered by default (`auto_register_builtin_systems = true` in `[general]`), so existing `config.toml` files support every console automatically while honoring custom folder names, `archive_policy` overrides, and per-system `enabled = false` exclusions.

---

## Arcade (5-Way FBNeo Split)
- Peeks inside `.zip`/`.7z`/`.rar` archives in memory **without extracting them**.
- Matches internal chip CRC32 hashes against the bundled offline FBNeo index (~8,800+ romsets) and routes recognized sets (`archive_policy = "passthrough"`) under their canonical emulator shortname (e.g. `sf2.zip`, `mslug.zip`) into `cps1/`, `cps2/`, `cps3/`, `neogeo/`, or `fbneo/`.
- Automatically repacks `.rar` arcade sets into bootable `<shortname>.zip` files in `.staging/`.

## PlayStation 1 (`psx`)
- **Single-disc games:** Converted to `.chd` via `chdman createcd`.
- **Multi-disc sets:** Merged into a single `<Title>.pbp` via `PSXPackager` (`psxpackager`) so standalone DuckStation and frontends like Cocoon FE launch cleanly with built-in disc switching (avoiding Android SAF `.m3u` errors), and cleans up any legacy `.m3u` / `_discs/` files in the destination.
- **LibCrypt `.sbi` sidecars:** Automatically staged into `psx/subchannels/`.
- **CUE Healing & `.ecm` Recovery:** Repairs single- and multi-track `.cue` sheets with single quotes or watermarked track filenames, and reconstructs `.bin.ecm`/`.img.ecm` images in pure Python.

## PlayStation 2, PSP, Sega, NEC, SNK, 3DO & CD-i Optical Systems
- **CD-ROM → `.chd` (`chdman createcd`):** Sega CD (`segacd`), Saturn (`saturn`), Dreamcast (`dreamcast`), PC Engine CD (`pcenginecd`), Neo Geo CD (`neogeocd`), 3DO (`3do`), Philips CD-i (`cdi`), and `<750 MiB` non-UDF PS2 CDs (`ps2`).
- **Dreamcast DiscJuggler `.cdi`:** Detected via DiscJuggler footer / `SEGA SEGAKATANA` scan; converts via `chdman createcd` when supported and gracefully passes `.cdi` through intact if `chdman` rejects scrambled selfboot images.
- **PS2 DVDs (`ps2`):** Converted via `chdman createdvd` (`.chd`), including `.cso`/`.zso` Sector-16 disambiguation and decompression.
- **PSP UMDs (`psp`):** Converted via `chdman createdvd -hs 2048` (PPSSPP optimal 2 KiB hunk size), supporting `.iso`, `.cso`, and `.zso`.
- **Multi-disc playlists:** Non-PS1 multi-disc sets (`gc`, `dreamcast`, `saturn`, `ps2`, `neogeocd`, `3do`, `cdi`, etc.) store raw `(Disc 1..N)` files inside `<system>/_discs/` with a single `<Title>.m3u` playlist in `<system>/` using POSIX `/` relative paths.

## PlayStation 3 (`ps3`), Original Xbox (`xbox`) & Xbox 360 (`xbox360`)
- **PlayStation 3 (`ps3`):** Identifies PS3 `.iso` discs (`PlayStation3` / `PS3_DISC.SFB` / `PS3_GAME/PARAM.SFO`), unpacked Jailbreak folders (`PS3_GAME/PARAM.SFO`), and PS3 `.pkg` packages (`\x7fPKG` `pkg_type == 1`, claiming sibling `.rap` licenses).
  - **Encrypted Redump `.iso` Decryption:** Automatically detects encrypted Redump PS3 `.iso` images via sector-0 region tables + `LIC.DAT`/`EBOOT.BIN` verification, resolves matching 16-byte / 32-hex-char `.dkey` keys (from sibling `<Game>.dkey`, archive-bundled `.dkey`, `tools/ps3/dkeys/<Serial>.dkey`, or `tools/ps3/dkeys.txt`), and decrypts using native `PS3Dec` (or the built-in pure-Python `pycryptodome` fallback).
  - **Output Formats (`[conversion].ps3_format`):** `"iso"` (default decrypted `.iso` for RPCS3 / ARMSX3 / CFW), `"jb"` (extracted `<Game>/PS3_GAME/` folder for RPCS3), or `"chd"` (compressed DVD `.chd` via `chdman createdvd` for ARMSX3 / mobile). Encrypted ISOs missing a `.dkey` are safely routed to `ps3/_encrypted/` with an actionable notice.
- **Original Xbox (`xbox`):** Identifies XISO (`0x10000` without `default.xex`) and Redump (`0x18310000`) XDVDFS images (`MICROSOFT*XBOX*MEDIA`) and routes extracted `.iso` files cleanly into `xbox/`.
- **Xbox 360 (`xbox360`):** Identifies XGD2 (`0x0FDA0000` / `XGD2DVD_*` PVD), XGD3 (`0x02090000`), Xbox 360 XISO (`0x10000` with `default.xex`), unpacked `default.xex` (`XEX2`) game folders, and STFS (`LIVE`/`PIRS`/`CON `) Title Updates, DLC, XBLA, and GOD packages. Configurable via `[conversion].xbox360_format = "iso"` (keep `.iso` and raw STFS packages in `xbox360/_updates_dlc/` for Xenia) or `"xex"` (pure-Python XDVDFS/STFS extraction to `<Game Name>/default.xex` and `xbox360/_updates_dlc/<Title> [MediaID]/default.xexp` for UnleashedRecomp / XenonRecomp Android & PC ports, RGH/Aurora, or Xenia), with optional `$SystemUpdate` stripping (`xbox360_strip_system_update = true`) and automatic Media ID filtering (`xbox360_filter_tu_by_media_id = true`) that skips Title Updates for non-matching disc pressings whenever the base game is present in `library_root/xbox360/`.

## GameCube & Wii (`gc`, `wii`)
- Converts `.iso`, `.gcm`, `.wbfs` (including FAT32-split `.wbf1`..`.wbf9`), `.ciso`, and `.gcz` images to `.rvz` via `DolphinTool convert -f rvz -b 131072 -c zstd -l 5`.
- Binary magic at `0x1C` (`0xC2339F3D`) disambiguates GameCube `.ngc` discs from Neo Geo Pocket Color `.ngc` cartridges, and Wii `.wad` verification rejects DOOM `IWAD`/`PWAD` archives.

## Nintendo Switch (`switch`)
- **TitleID Family Grouping:** Reads binary Title IDs from `.nsp`/`.nsz` (`PFS0`) and `.xci`/`.xcz` (`HEAD`/`HFS0`/optional NCA XTS header decryption), grouping Base + Update + DLC by Horizon OS 16-hex TitleID family with strict TitleID conflict vetoes.
- **Library Donor Upgrading:** When a newer Update or DLC arrives later for a game already in `library_root/switch/`, Völundr pulls the existing `.xci`/`.nsp` Base donor into local `.staging/`, merges with `NSC_Builder` (`squirrel`), routes the upgraded `.xci`, and deletes the superseded file.
- **Duplicate/Older Update Guard:** Update-only drops with a numeric version `<=` the version already merged in the library donor are skipped automatically without copying or rebuilding.
- **`.nsz`/`.xcz` Decompression:** Automatically decompresses compressed Switch packages for emulators requiring uncompressed `.nsp`/`.xci`.

## Nintendo 3DS (`3ds`)
- **Streaming Decryption:** Pure-Python streaming NCSD/NCCH AES-CTR decryption (`.3ds`, `.cci`, `.cxi`, `.cfa`) when user-supplied `tools/3ds/boot9.bin` or `tools/3ds/aes_keys.txt` is present (ZeroKey-encrypted dumps decrypt automatically without external key files).
- **Base Game `.cia` → `.cci` & Azahar Normalization:** Converts Base Game `.cia` packages and renames decrypted `.3ds` dumps to `.cci`; routes installable `.cia` updates/DLC into `3ds/_cia_install/`.

## Nintendo Wii U (`wiiu`)
- **ZArchive `.wua` Compression:** Packs Loadiine (`code/`, `content/`, `meta/`) folders into compressed `.wua` archives via `zarchive` (using `<16-hex-titleId>_v<version>` virtual slots for Cemu).
- **WUP/NUS Decryption:** Automatically decrypts encrypted `title.tmd` + `.app`/`.h3` packages when `cdecrypt` is present (quarantines safely if absent).
- **Clean Fallback & Passthrough:** Falls back to routing clean `{code, content, meta}` folders when `zarchive` is absent, and verifies single-file `.wua`, `.wux`, `.wud`, and `.wuhb` magic bytes.

## PlayStation Vita (`psvita`)
- **Binary `param.sfo` Parsing:** Reads `TITLE_ID`, `APP_VER`, `CATEGORY` (`gd`/`gp`/`ac`), and `TITLE` directly from `sce_sys/param.sfo` (`\x00PSF`).
- **Vita3K `.zip` Repacking:** Repacks unpacked or `.zip`/`.7z`/`.rar` NoNpDrm / MaiDump / Vitamin trees (including multi-package Base + Update + DLC bundles) into clean `<Title> [<TitleID>] [v<Ver>].zip` archives with watermark sidecars stripped.
- **Sony `.pkg` Unpacking:** Unpacks Vita `.pkg` (`\x7fPKG`, `pkg_type == 2`) + `work.bin`/`.zrif` (or user-supplied `tools/psvita/PSV_*.tsv` lookup) via `pkg2zip`.
- **Frontend Shortcuts & Add-ons:** Generates Cocoon FE `<Title>.dpt` tag shortcuts (`[vita_game_id] <TitleID>`) in `psvita/` and routes standalone Updates/DLC into `psvita/_updates_dlc/`.

## Cartridge & Handheld Systems
Extracts ROMs from `.zip`/`.7z`/`.rar`/single-stream archives (or preserves `.zip` when configured with `archive_policy = "keep_zip"`), strips ROM-site watermarks, and routes cleanly into `<library_root>/<system>/`:

| System ID | Platform | Primary Tier-1 Binary Verification | Extensions (Fallback) | Normalization |
| :--- | :--- | :--- | :--- | :--- |
| `nes` | NES / Famicom / FDS | `NES\x1a` (iNES/NES 2.0), `UNIF`, `FDS\x1a`, `*NINTENDO-HVC*` | `.nes`, `.fds`, `.unf`, `.unif` | Extract / `keep_zip` |
| `snes` | Super Nintendo / SFC | LoROM/HiROM/ExHiROM complement checksum + reset vector | `.sfc`, `.smc`, `.fig`, `.swc` | Extract / `keep_zip` |
| `n64` | Nintendo 64 / 64DD | `.z64`/`.v64`/`.n64` endian magic + title/serial | `.z64`, `.v64`, `.n64`, `.ndd` | Extract / `keep_zip` |
| `gb` | Game Boy | `0x104..0x134` Nintendo logo + `0x14D` checksum (`0x143` non-CGB) | `.gb`, `.sgb` | Extract / `keep_zip` |
| `gbc` | Game Boy Color | `0x104..0x134` Nintendo logo + `0x14D` checksum (`0x143` `0x80`/`0xC0`) | `.gbc`, `.cgb` | Extract / `keep_zip` |
| `gba` | Game Boy Advance | `0x04..0x24` Nintendo logo + `0xB2 == 0x96` + `0xBD` checksum | `.gba`, `.agb` | Extract / `keep_zip` |
| `virtualboy` | Virtual Boy | Footer `EOF-0x220..EOF-0x200` + V810 reset vector | `.vb`, `.vboy` | Extract / `keep_zip` |
| `nds` | Nintendo DS / DSi | Nintendo logo CRC16 `0xCF56` + header CRC16 | `.nds`, `.dsi`, `.ids`, `.srl` | Extract / `keep_zip` |
| `genesis` | Sega Genesis / Mega Drive | `0x100` `SEGA MEGA DRIVE`/`SEGA GENESIS` or `.smd` `0xAA 0xBB` | `.md`, `.gen`, `.smd` | **Auto-deinterleave `.smd` → linear `.md`** |
| `sega32x` | Sega 32X | `0x100` `SEGA 32X` + `0x3C0` `MARS CHECK MODE` | `.32x` | Extract / `keep_zip` (or `.smd` deinterleave) |
| `sms` | Sega Master System | `TMR SEGA` at `0x7FF0`/`0x3FF0`/`0x1FF0` + region nibble `3`/`4` | `.sms` | Extract / `keep_zip` |
| `gamegear` | Sega Game Gear | `TMR SEGA` at `0x7FF0`/`0x3FF0`/`0x1FF0` + region nibble `5`/`6`/`7` | `.gg` | Extract / `keep_zip` |
| `sg1000` | Sega SG-1000 | Bucket hint / extension | `.sg` | Extract / `keep_zip` |
| `pcengine` | PC Engine / TurboGrafx-16 | Bucket hint / extension (`size % 8192 == 512` copier header) | `.pce`, `.sgx` | Optional 512B header strip (`strip_pce_header`) |
| `ngp` / `ngpc` | Neo Geo Pocket / Color | `0x00` `COPYRIGHT BY SNK` / ` LICENSED BY SNK` + `0x23` (`0x00`/`0x10`) | `.ngp`, `.ngc` | Extract / `keep_zip` (disambiguates `.ngc` vs GC) |
| `wonderswan` / `wonderswancolor` | WonderSwan / Color | `0xEA` at `EOF-16` + color byte at `EOF-9` + 16-bit checksum | `.ws`, `.wsc` | Extract / `keep_zip` |
| `atari2600` / `atari5200` / `atari7800` | Atari 2600 / 5200 / 7800 | `ATARI7800` at `0x01..0x0A` (7800); extension fallback (2600/5200) | `.a26`, `.a52`, `.a78` | Extract / `keep_zip` |
| `lynx` / `jaguar` | Atari Lynx / Jaguar | `LYNX` at `0x00` (Lynx); `0x0400` boot header / `JAGR` (Jaguar) | `.lnx`, `.lyx`, `.j64`, `.jag` | Extract / `keep_zip` |
| `colecovision` / `msx` / `vectrex` | ColecoVision / MSX / Vectrex | `\xaa\x55`/`\x55\xaa` (Coleco); `AB` + 6 zero bytes (MSX); `g GCE ` (Vectrex) | `.col`, `.mx1`, `.mx2`, `.vec` | Extract / `keep_zip` |
