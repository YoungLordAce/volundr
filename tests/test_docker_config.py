"""Unit tests for Phase 1 Docker config, VOLUNDR_* env overrides, and volundr-tools installer."""

from __future__ import annotations

import hashlib
import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import zipfile

import main as cli_main
from src.config_loader import (
    ConfigError,
    get_active_env_overrides,
    load_config,
)
from src.models import PostProcessAction

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DOCKER_EXAMPLE_CONFIG = PROJECT_ROOT / "config.docker.example.toml"
INSTALL_TOOLS_SCRIPT = PROJECT_ROOT / "docker" / "install_tools.py"


def _load_install_tools_module():
    spec = importlib.util.spec_from_file_location("volundr_docker_install_tools", INSTALL_TOOLS_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class DockerEnvOverrideTests(unittest.TestCase):
    def test_docker_example_uses_clean_top_level_paths(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            cfg = load_config(DOCKER_EXAMPLE_CONFIG, platform_override="linux")
        self.assertEqual(cfg.paths.watch_dir.as_posix().endswith("/drop"), True)
        self.assertEqual(cfg.paths.staging_dir.as_posix().endswith("/staging"), True)
        self.assertEqual(cfg.paths.processed_dir.as_posix().endswith("/processed"), True)
        self.assertEqual(cfg.paths.quarantine_dir.as_posix().endswith("/quarantine"), True)
        self.assertEqual(cfg.paths.raw_library_root, "/library")

    def test_volundr_env_overrides_apply_across_sections(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            watch = root / "custom_drop"
            lib = root / "custom_lib"
            env = {
                "VOLUNDR_POST_PROCESS_ACTION": "delete",
                "VOLUNDR_STABILITY_POLL_SECONDS": "4.5",
                "VOLUNDR_STABILITY_CHECKS_REQUIRED": "5",
                "VOLUNDR_MIN_FREE_STAGING_GB": "12.5",
                "VOLUNDR_WATCH_DIR": str(watch),
                "VOLUNDR_LIBRARY_ROOT": str(lib),
                "VOLUNDR_PSX_MULTIDISC_PBP": "false",
                "VOLUNDR_PSX_PBP_COMPRESSION_LEVEL": "9",
                "VOLUNDR_PSP_TO_CHD": "0",
                "VOLUNDR_SWITCH_MERGE_FORMAT": "nsp",
                "VOLUNDR_CIA_GAMES_TO_CCI": "no",
                "VOLUNDR_WIIU_TO_WUA": "off",
                "VOLUNDR_STRIP_PCE_HEADER": "yes",
                # Blank value should be ignored cleanly (common in Unraid templates)
                "VOLUNDR_RVZ_COMPRESSION": "   ",
            }
            with mock.patch.dict(os.environ, env, clear=True):
                cfg = load_config(DOCKER_EXAMPLE_CONFIG, platform_override="linux")
                active = get_active_env_overrides()

            self.assertEqual(cfg.general.post_process_action, PostProcessAction.DELETE)
            self.assertEqual(cfg.general.stability_poll_seconds, 4.5)
            self.assertEqual(cfg.general.stability_checks_required, 5)
            self.assertEqual(cfg.general.min_free_staging_gb, 12.5)
            self.assertEqual(cfg.paths.watch_dir, watch.resolve())
            self.assertEqual(cfg.paths.raw_library_root, str(lib))
            self.assertFalse(cfg.conversion.psx_multidisc_pbp)
            self.assertEqual(cfg.conversion.psx_pbp_compression_level, 9)
            self.assertFalse(cfg.conversion.psp_to_chd)
            self.assertEqual(cfg.conversion.switch_merge_format, "nsp")
            self.assertFalse(cfg.conversion.cia_games_to_cci)
            self.assertFalse(cfg.conversion.wiiu_to_wua)
            self.assertTrue(cfg.conversion.strip_pce_header)
            self.assertEqual(cfg.conversion.rvz_compression, "zstd")

            self.assertEqual(active["general.post_process_action"], "VOLUNDR_POST_PROCESS_ACTION")
            self.assertNotIn("conversion.rvz_compression", active)

    def test_apply_env_false_ignores_env_overrides(self) -> None:
        with mock.patch.dict(os.environ, {"VOLUNDR_POST_PROCESS_ACTION": "delete"}, clear=True):
            cfg = load_config(DOCKER_EXAMPLE_CONFIG, platform_override="linux", apply_env=False)
        self.assertEqual(cfg.general.post_process_action, PostProcessAction.MOVE)

    def test_invalid_env_values_raise_clear_config_error(self) -> None:
        with mock.patch.dict(os.environ, {"VOLUNDR_PSP_TO_CHD": "maybe"}, clear=True):
            with self.assertRaises(ConfigError) as ctx:
                load_config(DOCKER_EXAMPLE_CONFIG, platform_override="linux")
            self.assertIn("VOLUNDR_PSP_TO_CHD", str(ctx.exception))

        with mock.patch.dict(os.environ, {"VOLUNDR_PSX_PBP_COMPRESSION_LEVEL": "abc"}, clear=True):
            with self.assertRaises(ConfigError) as ctx:
                load_config(DOCKER_EXAMPLE_CONFIG, platform_override="linux")
            self.assertIn("VOLUNDR_PSX_PBP_COMPRESSION_LEVEL", str(ctx.exception))

        with mock.patch.dict(os.environ, {"VOLUNDR_SWITCH_MERGE_FORMAT": "badfmt"}, clear=True):
            with self.assertRaises(ConfigError):
                load_config(DOCKER_EXAMPLE_CONFIG, platform_override="linux")

    def test_volundr_config_env_sets_cli_default(self) -> None:
        with mock.patch.dict(os.environ, {"VOLUNDR_CONFIG": "/config/config.toml"}, clear=True):
            parser = cli_main.build_parser()
            args = parser.parse_args(["doctor"])
        self.assertEqual(args.config, Path("/config/config.toml"))


class DockerInstallToolsTests(unittest.TestCase):
    def test_install_tools_verifies_sha256_and_extracts_layouts(self) -> None:
        mod = _load_install_tools_module()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            zips_dir = root / "zips"
            zips_dir.mkdir()

            def _make_zip(name: str, files: dict[str, bytes]) -> tuple[Path, str]:
                zp = zips_dir / name
                with zipfile.ZipFile(zp, "w") as zf:
                    for rel, data in files.items():
                        zf.writestr(rel, data)
                return zp, hashlib.sha256(zp.read_bytes()).hexdigest()

            z7_path, z7_sha = _make_zip("7z-linux-x64.zip", {"7zz": b"\x7fELF7zz"})
            sq_path, sq_sha = _make_zip(
                "squirrel-linux-x64.zip",
                {"ztools/squirrel": b"\x7fELFsq", "zconfig/conf.txt": b"ok"},
            )
            manifest = {
                "schema_version": 1,
                "release_tag": "tools-test",
                "platforms": {
                    "linux": {
                        "x64": {
                            "7z": {
                                "version": "26.06",
                                "filename": "7z-linux-x64.zip",
                                "url": str(z7_path),
                                "sha256": z7_sha,
                                "layout": "single_binary",
                                "binary": "7zz",
                                "dest_subdir": "7z",
                            },
                            "squirrel": {
                                "version": "master",
                                "filename": "squirrel-linux-x64.zip",
                                "url": str(sq_path),
                                "sha256": sq_sha,
                                "layout": "tree",
                                "binary": "ztools/squirrel",
                                "dest_subdir": "nscb",
                            },
                        }
                    }
                },
            }

            tools_root = root / "opt"
            bin_dir = root / "bin"

            def _fake_download(url: str, dest: Path) -> None:
                dest.write_bytes(Path(url).read_bytes())

            # Test symlink creation gracefully (on Windows without Developer Mode, symlink_to can raise OSError)
            try:
                installed = mod.install_tools_from_manifest(
                    manifest,
                    tools_root=tools_root,
                    bin_dir=bin_dir,
                    tool_keys=("7z", "squirrel"),
                    downloader=_fake_download,
                )
            except OSError:
                with mock.patch.object(mod, "PATH_SYMLINK_TOOLS", frozenset()):
                    installed = mod.install_tools_from_manifest(
                        manifest,
                        tools_root=tools_root,
                        bin_dir=bin_dir,
                        tool_keys=("7z", "squirrel"),
                        downloader=_fake_download,
                    )

            self.assertTrue(installed["7z"].is_file())
            self.assertTrue(installed["squirrel"].is_file())
            self.assertTrue((tools_root / "nscb" / "zconfig" / "conf.txt").is_file())

            # Bad SHA-256 must fail loudly
            bad_manifest = dict(manifest)
            bad_manifest["platforms"] = {
                "linux": {
                    "x64": {
                        "7z": {**manifest["platforms"]["linux"]["x64"]["7z"], "sha256": "0" * 64}
                    }
                }
            }
            with self.assertRaises(RuntimeError) as ctx:
                mod.install_tools_from_manifest(
                    bad_manifest,
                    tools_root=root / "opt_bad",
                    bin_dir=root / "bin_bad",
                    tool_keys=("7z",),
                    downloader=_fake_download,
                )
            self.assertIn("SHA-256 mismatch", str(ctx.exception))


class SwitchUnknownOutputHealingTests(unittest.TestCase):
    def test_heals_bare_unknown_xci_and_preserves_normal_names(self) -> None:
        from src.converter import _heal_unknown_switch_output
        from src.models import DetectionMethod, IdentificationResult

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base_in = root / "Bayonetta_[010076F0049A2000][v0](axekin.com).nsp"
            upd_in = root / "Bayonetta [010076F0049A2800][v65536][US](axekin.com).nsp"
            base_in.write_bytes(b"base")
            upd_in.write_bytes(b"upd")

            item = IdentificationResult(
                system_id="switch",
                method=DetectionMethod.BINARY_MAGIC,
                confidence="high",
                reason="test",
                primary_file=base_in,
                companion_files=(upd_in,),
                is_multifile_switch=True,
                canonical_stem="Bayonetta [010076F0049A2000] [v0]",
            )

            unk = root / "UNKNOWN.xci"
            unk.write_bytes(b"XCI_DATA")
            healed = _heal_unknown_switch_output(unk, item, [base_in, upd_in])
            self.assertEqual(healed.name, "Bayonetta [010076F0049A2000] [v65536] (1G+1U).xci")
            self.assertTrue(healed.is_file())
            self.assertFalse(unk.exists())

            # Normal squirrel output names must stay untouched
            normal = root / "Bayonetta [010076F0049A2000][v65536].xci"
            normal.write_bytes(b"XCI_DATA")
            kept = _heal_unknown_switch_output(normal, item, [base_in, upd_in])
            self.assertEqual(kept, normal)

    def test_merge_rejects_empty_62kb_stub_and_surfaces_squirrel_output(self) -> None:
        from dataclasses import replace
        from src.config_loader import load_config
        from src.converter import ConversionError, _merge_switch_bundle
        from src.models import DetectionMethod, IdentificationResult

        cfg = load_config(PROJECT_ROOT / "config.example.toml")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_sq = root / "squirrel"
            fake_keys = root / "keys.txt"
            fake_sq.write_bytes(b"stub")
            fake_keys.write_text("header_key = " + "0" * 64 + "\n", encoding="utf-8")
            cfg = replace(cfg, binaries=replace(cfg.binaries, squirrel=fake_sq, squirrel_keys=fake_keys))

            base_in = root / "Bayonetta_[010076F0049A2000][v0].NSP"
            upd_in = root / "Bayonetta_[010076F0049A2800][v65536].NSP"
            base_in.write_bytes(b"A" * (2 * 1024 * 1024))  # 2 MiB
            upd_in.write_bytes(b"B" * (256 * 1024))        # 256 KiB

            item = IdentificationResult(
                system_id="switch",
                method=DetectionMethod.BINARY_MAGIC,
                confidence="high",
                reason="test",
                primary_file=base_in,
                companion_files=(upd_in,),
                is_multifile_switch=True,
            )
            job_dir = root / "job"
            job_dir.mkdir()

            seen_mlist: list[str] = []
            seen_cmds: list[list[str]] = []
            seen_tmp_dirs: list[Path | None] = []

            def _fake_run(cmd, status_label="", cwd=None, abort_substrings=(), tmp_dir=None):
                seen_cmds.append(list(cmd))
                seen_tmp_dirs.append(tmp_dir)
                tfile_idx = cmd.index("-tfile") + 1
                seen_mlist.extend(Path(cmd[tfile_idx]).read_text(encoding="utf-8").splitlines())
                out_dir = Path(cmd[cmd.index("-o") + 1])
                (out_dir / "UNKNOWN.xci").write_bytes(b"\x00" * 63488)  # 62 KiB empty stub
                return ("Calculating final content:", "Filename: UNKNOWN.xci")

            with mock.patch("src.converter._run_streaming_subprocess", side_effect=_fake_run):
                with self.assertRaises(ConversionError) as ctx:
                    _merge_switch_bundle(item, job_dir, cfg)

            # Verify uppercase `.NSP` was normalized to lowercase `.nsp` in mlist.txt
            self.assertEqual(len(seen_mlist), 2)
            self.assertTrue(all(line.endswith(".nsp") for line in seen_mlist), seen_mlist)
            # Verify `-pv` and `-kp` are omitted (avoids upstream squirrel.py:5830 `int('false')` bug)
            self.assertNotIn("-pv", seen_cmds[0])
            self.assertNotIn("-kp", seen_cmds[0])
            self.assertEqual(seen_tmp_dirs[0], job_dir / "_tmp")
            # Verify corrupt 62 KiB stub was deleted and squirrel's output was surfaced
            self.assertFalse((job_dir / "_switch_merged" / "UNKNOWN.xci").exists())
            self.assertIn("refusing to route corrupt stub", str(ctx.exception))
            self.assertIn("Filename: UNKNOWN.xci", str(ctx.exception))

    def test_merge_rejects_squirrel_exception_and_reports_target_fmt_and_leftovers(self) -> None:
        from dataclasses import replace
        from src.config_loader import load_config
        from src.converter import ConversionError, _merge_switch_bundle
        from src.models import DetectionMethod, IdentificationResult

        cfg = load_config(PROJECT_ROOT / "config.example.toml")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_sq = root / "squirrel"
            fake_keys = root / "keys.txt"
            fake_sq.write_bytes(b"stub")
            fake_keys.write_text("header_key = " + "0" * 64 + "\n", encoding="utf-8")
            cfg = replace(
                cfg,
                binaries=replace(cfg.binaries, squirrel=fake_sq, squirrel_keys=fake_keys),
                conversion=replace(cfg.conversion, switch_merge_format="nsp"),
            )

            base_in = root / "Game [010066101A55A000][v0].nsp"
            upd_in = root / "Game [010066101A55A800][v589824].nsp"
            base_in.write_bytes(b"A" * (1024 * 1024))
            upd_in.write_bytes(b"B" * (256 * 1024))
            item = IdentificationResult(
                system_id="switch",
                method=DetectionMethod.BINARY_MAGIC,
                confidence="high",
                reason="test",
                primary_file=base_in,
                companion_files=(upd_in,),
                is_multifile_switch=True,
            )

            # Case 1: squirrel logs `Exception:` even after writing a full-size partial .nsp
            job_dir1 = root / "job1"
            job_dir1.mkdir()

            def _fake_exc_with_partial(cmd, status_label="", cwd=None, abort_substrings=(), tmp_dir=None):
                out_dir = Path(cmd[cmd.index("-o") + 1])
                (out_dir / "Game [010066101A55A000] [v589824] [rr].nsp").write_bytes(b"X" * (2 * 1024 * 1024))
                (out_dir / "abcd.cnmt.xml").write_text("<ContentMeta/>", encoding="utf-8")
                return ("* Appending: abcd.cnmt.xml", "Exception: invalid literal for int() with base 10: 'false'")

            with mock.patch("src.converter._run_streaming_subprocess", side_effect=_fake_exc_with_partial):
                with self.assertRaises(ConversionError) as ctx1:
                    _merge_switch_bundle(item, job_dir1, cfg)

            self.assertFalse((job_dir1 / "_switch_merged" / "Game [010066101A55A000] [v589824] [rr].nsp").exists())
            self.assertIn("-t cnsp", str(ctx1.exception))
            self.assertIn("abcd.cnmt.xml", str(ctx1.exception))
            self.assertIn("invalid literal for int()", str(ctx1.exception))

            # Case 2: squirrel exits 0 with no .nsp produced, only leftover .cnmt.xml files
            job_dir2 = root / "job2"
            job_dir2.mkdir()

            def _fake_empty_leftovers(cmd, status_label="", cwd=None, abort_substrings=(), tmp_dir=None):
                out_dir = Path(cmd[cmd.index("-o") + 1])
                (out_dir / "ef01.cnmt.xml").write_text("<ContentMeta/>", encoding="utf-8")
                return ("* Appending: ef01.cnmt.xml",)

            with mock.patch("src.converter._run_streaming_subprocess", side_effect=_fake_empty_leftovers):
                with self.assertRaises(ConversionError) as ctx2:
                    _merge_switch_bundle(item, job_dir2, cfg)

            self.assertIn("-t cnsp", str(ctx2.exception))
            self.assertIn("ef01.cnmt.xml", str(ctx2.exception))

    def test_decompress_rejects_truncated_output(self) -> None:
        from dataclasses import replace
        from src.config_loader import load_config
        from src.converter import ConversionError, _decompress_switch_package

        cfg = load_config(PROJECT_ROOT / "config.example.toml")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_sq = root / "squirrel"
            fake_keys = root / "keys.txt"
            fake_sq.write_bytes(b"stub")
            fake_keys.write_text("header_key = " + "0" * 64 + "\n", encoding="utf-8")
            cfg = replace(cfg, binaries=replace(cfg.binaries, squirrel=fake_sq, squirrel_keys=fake_keys))

            in_nsz = root / "Game [0100000000010000][v0].NSZ"
            in_nsz.write_bytes(b"Z" * (1024 * 1024))  # 1 MiB compressed input
            job_dir = root / "job"
            job_dir.mkdir()

            def _fake_run(cmd, status_label="", cwd=None, abort_substrings=(), tmp_dir=None):
                out_dir = Path(cmd[cmd.index("-o") + 1])
                (out_dir / "Game.nsp").write_bytes(b"\x00" * 4096)  # truncated 4 KiB
                return ("Exception: bad ncz header",)

            with mock.patch("src.converter._run_streaming_subprocess", side_effect=_fake_run):
                with self.assertRaises(ConversionError) as ctx:
                    _decompress_switch_package(in_nsz, job_dir, cfg)

            self.assertFalse((job_dir / "_switch_decomp" / "Game.nsp").exists())
            self.assertIn("truncated output", str(ctx.exception))
            self.assertIn("bad ncz header", str(ctx.exception))


class DockerStagingLeakPreventionTests(unittest.TestCase):
    def test_purge_stale_staging_preserves_tmp_and_dotnet_bundle(self) -> None:
        from dataclasses import replace
        from src.watcher import purge_stale_staging

        cfg = load_config(PROJECT_ROOT / "config.example.toml")
        with tempfile.TemporaryDirectory() as tmp:
            staging = Path(tmp) / "staging"
            staging.mkdir()
            (staging / ".gitkeep").write_text("", encoding="utf-8")
            stale_job = staging / "job_old_crash"
            stale_job.mkdir()
            (stale_job / "temp.bin").write_bytes(b"123")

            tmp_dir = staging / ".tmp"
            dotnet_dir = tmp_dir / "dotnet_bundle"
            dotnet_dir.mkdir(parents=True)
            dotnet_marker = dotnet_dir / "extracted.dll"
            dotnet_marker.write_bytes(b"dll")
            stale_mei = tmp_dir / "_MEI12345"
            stale_mei.mkdir()
            (stale_mei / "lib.so").write_bytes(b"so")
            stale_file = tmp_dir / "orphan.tmp"
            stale_file.write_bytes(b"tmp")

            cfg = replace(cfg, paths=replace(cfg.paths, staging_dir=staging))
            removed = purge_stale_staging(cfg)

            self.assertEqual(removed, 3)  # stale_job + _MEI12345 + orphan.tmp
            self.assertFalse(stale_job.exists())
            self.assertFalse(stale_mei.exists())
            self.assertFalse(stale_file.exists())
            self.assertTrue(tmp_dir.is_dir(), "`.tmp` must be preserved so TMPDIR never falls back to /tmp")
            self.assertTrue(dotnet_dir.is_dir(), "`.tmp/dotnet_bundle` must be preserved across startup sweeps")
            self.assertTrue(dotnet_marker.is_file())
            self.assertTrue((staging / ".gitkeep").is_file())

    def test_watcher_ignores_volundr_staging_fallback_dir(self) -> None:
        from src.constants import is_ignored_metadata_name
        from src.watcher import _collect_candidates_in_dir

        self.assertTrue(is_ignored_metadata_name(".volundr_staging"))
        with tempfile.TemporaryDirectory() as tmp:
            drop = Path(tmp) / "drop"
            drop.mkdir()
            fallback = drop / ".volundr_staging"
            (fallback / ".tmp").mkdir(parents=True)
            (fallback / "job_123" / "big.nsp").parent.mkdir(parents=True)
            (fallback / "job_123" / "big.nsp").write_bytes(b"NSP")
            real_rom = drop / "Game.gba"
            real_rom.write_bytes(b"GBA")

            candidates: list[Path] = []
            seen: set[Path] = set()
            _collect_candidates_in_dir(drop, candidates, seen)
            self.assertEqual([c.name for c in candidates], ["Game.gba"])

    def test_run_streaming_sets_tmp_dir_env_and_creates_dir(self) -> None:
        import sys
        from src.runner import run_streaming

        with tempfile.TemporaryDirectory() as tmp:
            custom_tmp = Path(tmp) / "nested" / "_tmp"
            self.assertFalse(custom_tmp.exists())
            output_lines = run_streaming(
                [sys.executable, "-c", "import os; print(os.environ['TMPDIR']); print(os.environ['TEMP']); print(os.environ['TMP'])"],
                status_label="test tmp_dir",
                tmp_dir=custom_tmp,
            )
            self.assertTrue(custom_tmp.is_dir())
            expected = str(custom_tmp.resolve())
            self.assertEqual(list(output_lines), [expected, expected, expected])

    def test_entrypoint_script_has_lf_endings_and_staging_fallback(self) -> None:
        ep = PROJECT_ROOT / "docker" / "entrypoint.sh"
        raw = ep.read_bytes()
        self.assertNotIn(b"\r", raw, "docker/entrypoint.sh must use LF-only line endings")
        text = raw.decode("utf-8")
        self.assertIn("for cand in /processed /quarantine /library /drop; do", text)
        self.assertIn("VOLUNDR_STAGING_DIR", text)
        self.assertIn("DOTNET_BUNDLE_EXTRACT_BASE_DIR", text)
        self.assertIn("/config/tools/ps3/dkeys", text)
        self.assertIn("custom-forge", text)



if __name__ == "__main__":
    unittest.main()
