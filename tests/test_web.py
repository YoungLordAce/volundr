"""Unit tests for the optional FastAPI Web UI (`src/web/`)."""

from __future__ import annotations

import base64
import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import main as cli_main

PROJECT_ROOT = Path(__file__).resolve().parent.parent
EXAMPLE_CONFIG = PROJECT_ROOT / "config.example.toml"

HAS_WEB_TEST_DEPS = all(
    importlib.util.find_spec(mod) is not None
    for mod in ("fastapi", "httpx", "multipart")
)


def _make_temp_config(root: Path) -> tuple[Path, Path, Path]:
    """Create an isolated config.toml, watch_dir, and library_root inside `root`."""
    watch = root / "drop"
    lib = root / "library"
    watch.mkdir(parents=True, exist_ok=True)
    lib.mkdir(parents=True, exist_ok=True)

    cfg_text = EXAMPLE_CONFIG.read_text(encoding="utf-8")
    cfg_path = root / "config.toml"
    cfg_path.write_text(cfg_text, encoding="utf-8")

    from src.config_loader import detect_platform_key, save_basic_settings

    save_basic_settings(
        cfg_path,
        detect_platform_key(),
        watch_dir=str(watch),
        library_root=str(lib),
        post_process_action="move",
    )
    return cfg_path, watch, lib


def _clean_volundr_env(**overrides: str) -> dict[str, str]:
    """Return a copy of `os.environ` stripped of any `VOLUNDR_*` vars plus `overrides`."""
    cleaned = {k: v for k, v in os.environ.items() if not k.startswith("VOLUNDR_")}
    cleaned.update(overrides)
    return cleaned


class WebCliParsingTests(unittest.TestCase):
    def test_web_subcommand_parses_flags(self) -> None:
        parser = cli_main.build_parser()
        args = parser.parse_args(["web", "--host", "127.0.0.1", "--port", "9090", "--autowatch"])
        self.assertEqual(args.command, "web")
        self.assertEqual(args.host, "127.0.0.1")
        self.assertEqual(args.port, 9090)
        self.assertTrue(args.autowatch)
        self.assertFalse(args.no_autowatch)


@unittest.skipUnless(HAS_WEB_TEST_DEPS, "fastapi / httpx / python-multipart not installed")
class WebServerApiTests(unittest.TestCase):
    def test_shell_health_status_and_basic_auth(self) -> None:
        from fastapi.testclient import TestClient
        from src.web import create_app

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path, _watch, _lib = _make_temp_config(Path(tmp))

            # 1. Open by default on LAN when auth env vars are unset
            with mock.patch.dict(os.environ, _clean_volundr_env(), clear=True):
                app = create_app(cfg_path, auto_watch=False)
                with TestClient(app) as client:
                    r_health = client.get("/api/health")
                    self.assertEqual(r_health.status_code, 200)
                    self.assertTrue(r_health.json()["ok"])

                    r_home = client.get("/")
                    self.assertEqual(r_home.status_code, 200)
                    self.assertIn("Völundr", r_home.text)
                    # Settings tab exposes a single unified Save & Apply button (no split Core/Advanced buttons)
                    self.assertIn('id="btn-save-settings"', r_home.text)
                    self.assertNotIn('id="btn-save-basic"', r_home.text)
                    self.assertNotIn('id="btn-save-adv"', r_home.text)

                    r_logo = client.get("/static/logo.svg")
                    self.assertEqual(r_logo.status_code, 200)

                    r_status = client.get("/api/status")
                    self.assertEqual(r_status.status_code, 200)
                    self.assertEqual(r_status.json()["state"], "paused")
                    self.assertFalse(r_status.json()["auth_enabled"])

            # 2. Protected by Basic Auth when VOLUNDR_WEB_USER + VOLUNDR_WEB_PASS are set
            auth_env = _clean_volundr_env(VOLUNDR_WEB_USER="admin", VOLUNDR_WEB_PASS="s3cret!")
            with mock.patch.dict(os.environ, auth_env, clear=True):
                app = create_app(cfg_path, auto_watch=False)
                with TestClient(app) as client:
                    # Healthcheck remains accessible for Docker HEALTHCHECK
                    self.assertEqual(client.get("/api/health").status_code, 200)
                    # Protected endpoints require credentials
                    self.assertEqual(client.get("/api/status").status_code, 401)
                    bad_hdr = {"Authorization": "Basic " + base64.b64encode(b"admin:wrong").decode()}
                    self.assertEqual(client.get("/api/status", headers=bad_hdr).status_code, 401)

                    good_hdr = {"Authorization": "Basic " + base64.b64encode(b"admin:s3cret!").decode()}
                    ok_res = client.get("/api/status", headers=good_hdr)
                    self.assertEqual(ok_res.status_code, 200)
                    self.assertTrue(ok_res.json()["auth_enabled"])

    def test_upload_keys_settings_env_lock_and_library_browser(self) -> None:
        from fastapi.testclient import TestClient
        from src.web import create_app

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path, watch, lib = _make_temp_config(root)
            (lib / "gba").mkdir()
            (lib / "gba" / "Demo.gba").write_bytes(b"DEMO")

            env = _clean_volundr_env(VOLUNDR_POST_PROCESS_ACTION="delete")
            with mock.patch.dict(os.environ, env, clear=True):
                app = create_app(cfg_path, auto_watch=False)
                with TestClient(app) as client:
                    # 1. ROM upload with auto_forge=false writes atomically into watch_dir & strips traversal
                    up = client.post(
                        "/api/upload?auto_forge=false",
                        files=[("files", ("../../sneaky.gba", b"ROMDATA", "application/octet-stream"))],
                    )
                    self.assertEqual(up.status_code, 200)
                    self.assertFalse(up.json()["forging_started"])
                    self.assertTrue((watch / "sneaky.gba").is_file())
                    self.assertEqual((watch / "sneaky.gba").read_bytes(), b"ROMDATA")

                    # 1b. Default ROM upload (auto_forge=true) forges immediately even while Auto Forge is paused
                    import time
                    valid_gba = bytearray(0xC0)
                    valid_gba[0xB2] = 0x96
                    chk = 0
                    for b in valid_gba[0xA0:0xBD]:
                        chk = (chk - b) & 0xFF
                    valid_gba[0xBD] = (chk - 0x19) & 0xFF
                    up2 = client.post(
                        "/api/upload",
                        files=[("files", ("AutoTest.gba", bytes(valid_gba), "application/octet-stream"))],
                    )
                    self.assertEqual(up2.status_code, 200)
                    self.assertTrue(up2.json()["forging_started"])
                    deadline = time.time() + 5.0
                    forged_gba = lib / "gba" / "AutoTest.gba"
                    while time.time() < deadline and not forged_gba.is_file():
                        time.sleep(0.05)
                    self.assertTrue(forged_gba.is_file())

                    # 2. Key upload installs Switch prod.keys + auto-syncs keys.txt
                    fake_keys = (
                        b"header_key = " + b"0" * 64 + b"\n"
                        b"master_key_00 = " + b"1" * 32 + b"\n"
                    )
                    ku = client.post(
                        "/api/keys/upload",
                        files=[("files", ("prod.keys", fake_keys, "text/plain"))],
                    )
                    self.assertEqual(ku.status_code, 200)
                    self.assertEqual(len(ku.json()["imported"]), 1)
                    self.assertTrue((root / "tools" / "nscb" / "ztools" / "prod.keys").is_file())
                    self.assertTrue((root / "tools" / "nscb" / "ztools" / "keys.txt").is_file())

                    # 3. Doctor returns checks & 4 key slots
                    doc = client.get("/api/doctor")
                    self.assertEqual(doc.status_code, 200)
                    self.assertEqual(len(doc.json()["key_slots"]), 5)
                    self.assertTrue(any(c["item"] == "Python 3.11+" for c in doc.json()["checks"]))

                    # 4. Settings reports env_locked and persists advanced updates
                    st = client.get("/api/settings")
                    self.assertEqual(st.status_code, 200)
                    self.assertEqual(
                        st.json()["env_locked"].get("general.post_process_action"),
                        "VOLUNDR_POST_PROCESS_ACTION",
                    )

                    adv = client.post(
                        "/api/settings/advanced",
                        json={"general": {"stability_checks_required": 4}, "conversion": {"strip_pce_header": True}},
                    )
                    self.assertEqual(adv.status_code, 200)
                    self.assertEqual(adv.json()["general"]["stability_checks_required"], 4)
                    self.assertTrue(adv.json()["conversion"]["strip_pce_header"])

                    # 4b. Unified POST /api/settings persists both basic & advanced fields in one request
                    unified = client.post(
                        "/api/settings",
                        json={
                            "watch_dir": str(watch),
                            "library_root": str(lib),
                            "post_process_action": "move",
                            "general": {"stability_checks_required": 5},
                            "conversion": {"strip_pce_header": False},
                        },
                    )
                    self.assertEqual(unified.status_code, 200)
                    self.assertEqual(unified.json()["general"]["stability_checks_required"], 5)
                    self.assertFalse(unified.json()["conversion"]["strip_pce_header"])

                    # 4c. Direct streaming upload (/api/upload/stream + /api/upload/forge) writes straight to watch_dir
                    up_stream = client.post(
                        "/api/upload/stream?filename=../../StreamedTest.gba&auto_forge=false",
                        content=bytes(valid_gba),
                        headers={"Content-Type": "application/octet-stream"},
                    )
                    self.assertEqual(up_stream.status_code, 200)
                    self.assertEqual(up_stream.json()["filename"], "StreamedTest.gba")
                    self.assertFalse(up_stream.json()["forging_started"])
                    self.assertTrue((watch / "StreamedTest.gba").is_file())

                    forge_batch = client.post(
                        "/api/upload/forge",
                        json={"filenames": ["StreamedTest.gba"]},
                    )
                    self.assertEqual(forge_batch.status_code, 200)
                    self.assertTrue(forge_batch.json()["forging_started"])
                    deadline2 = time.time() + 5.0
                    forged_stream = lib / "gba" / "StreamedTest.gba"
                    while time.time() < deadline2 and not forged_stream.is_file():
                        time.sleep(0.05)
                    self.assertTrue(forged_stream.is_file())

                    # 5. Library browser lists files & blocks traversal
                    b_ok = client.get("/api/library/browse?subpath=gba")
                    self.assertEqual(b_ok.status_code, 200)
                    self.assertEqual(
                        [e["name"] for e in b_ok.json()["entries"]],
                        ["AutoTest.gba", "Demo.gba", "StreamedTest.gba"],
                    )

                    b_bad = client.get("/api/library/browse?subpath=../../etc")
                    self.assertEqual(b_bad.status_code, 400)

                    # 6. Mod presets endpoint returns switch & 3ds presets
                    mp = client.get("/api/mods/presets")
                    self.assertEqual(mp.status_code, 200)
                    self.assertIn("switch", mp.json()["presets"])
                    self.assertIn("3ds", mp.json()["presets"])

    def test_patch_inspect_endpoint(self) -> None:
        from fastapi.testclient import TestClient
        from src.web import create_app

        # Minimal valid IPS patch: PATCH + offset(0x000000) + size(1) + byte(0x42) + EOF
        tiny_ips = b"PATCH\x00\x00\x00\x00\x01\x42EOF"
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path, _watch, _lib = _make_temp_config(Path(tmp))
            with mock.patch.dict(os.environ, _clean_volundr_env(), clear=True):
                app = create_app(cfg_path, auto_watch=False)
                with TestClient(app) as client:
                    res = client.post(
                        "/api/patch/inspect",
                        files={"patch_file": ("fix.ips", tiny_ips, "application/octet-stream")},
                    )
                    self.assertEqual(res.status_code, 200)
                    self.assertEqual(res.json()["format"], "IPS")
                    self.assertFalse(res.json()["is_archive"])

    def test_web_assets_cache_busting_and_dom_id_integrity(self) -> None:
        import re
        from fastapi.testclient import TestClient
        from src import __version__
        from src.web import create_app

        # 1. Every $("...") ID referenced by app.js must exist in index.html
        static_dir = PROJECT_ROOT / "src" / "web" / "static"
        html_src = (static_dir / "index.html").read_text(encoding="utf-8")
        js_src = (static_dir / "app.js").read_text(encoding="utf-8")
        html_ids = set(re.findall(r'id="([^"]+)"', html_src))
        js_ids = set(re.findall(r'\$\("([^"]+)"\)', js_src))
        self.assertEqual(sorted(js_ids - html_ids), [])

        # 2. Root HTML disables caching and injects version+hash `?v=` onto CSS & JS assets
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path, _watch, _lib = _make_temp_config(Path(tmp))
            with mock.patch.dict(os.environ, _clean_volundr_env(), clear=True):
                app = create_app(cfg_path, auto_watch=False)
                with TestClient(app) as client:
                    root_resp = client.get("/")
                    self.assertEqual(root_resp.status_code, 200)
                    self.assertIn("no-cache", root_resp.headers.get("cache-control", ""))
                    self.assertRegex(root_resp.text, rf'/static/style\.css\?v={re.escape(__version__)}-[0-9a-f]{{8}}')
                    self.assertRegex(root_resp.text, rf'/static/app\.js\?v={re.escape(__version__)}-[0-9a-f]{{8}}')

                    # Unversioned static fetch returns no-cache; versioned fetch returns immutable
                    bare_js = client.get("/static/app.js")
                    self.assertEqual(bare_js.status_code, 200)
                    self.assertIn("no-cache", bare_js.headers.get("cache-control", ""))

                    ver_js = client.get(f"/static/app.js?v={__version__}-test")
                    self.assertEqual(ver_js.status_code, 200)
                    self.assertIn("immutable", ver_js.headers.get("cache-control", ""))

    def test_custom_forge_api_delete_guard_and_409_lockout(self) -> None:
        import time
        from fastapi.testclient import TestClient
        from src.web import create_app

        # Minimal valid interleaved Sega Genesis .smd (512-byte header + 16 KiB block)
        hdr = bytearray(512)
        hdr[8], hdr[9], hdr[10] = 0xAA, 0xBB, 0x06
        lin = bytearray(16384)
        lin[0x100:0x110] = b"SEGA GENESIS    "
        smd_bytes = bytes(hdr) + bytes(lin[1::2]) + bytes(lin[0::2])

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path, _watch, lib_dir = _make_temp_config(Path(tmp))
            gen_dir = lib_dir / "genesis"
            gen_dir.mkdir(parents=True, exist_ok=True)
            (gen_dir / "Sonic.smd").write_bytes(smd_bytes)

            with mock.patch.dict(os.environ, _clean_volundr_env(), clear=True):
                app = create_app(cfg_path, auto_watch=False)
                with TestClient(app) as client:
                    # 1. Browse & scan library
                    br = client.get("/api/custom-forge/browse")
                    self.assertEqual(br.status_code, 200)
                    self.assertTrue(any(d["name"] == "genesis" for d in br.json()["dirs"]))

                    sc = client.post("/api/custom-forge/scan", json={"target_dir": str(lib_dir)})
                    self.assertEqual(sc.status_code, 200)
                    deadline = time.time() + 10.0
                    snap = {}
                    while time.time() < deadline:
                        snap = client.get("/api/custom-forge/status").json()
                        if snap.get("phase") == "idle" and snap.get("scan") is not None:
                            break
                        time.sleep(0.05)
                    self.assertIsNotNone(snap.get("scan"))
                    act_items = [i for i in snap["scan"]["items"] if i["status"] == "actionable"]
                    self.assertEqual(len(act_items), 1)
                    item_id = act_items[0]["item_id"]

                    # 2. Delete policy without confirm_delete=True must be rejected (HTTP 400)
                    bad_del = client.post(
                        "/api/custom-forge/start",
                        json={
                            "item_ids": [item_id],
                            "options": {"original_policy": "delete"},
                            "confirm_delete": False,
                        },
                    )
                    self.assertEqual(bad_del.status_code, 400)

                    # 3. Execute Custom Forge (backup policy) and verify persisted last_result summary
                    run_r = client.post(
                        "/api/custom-forge/start",
                        json={
                            "item_ids": [item_id],
                            "options": {"original_policy": "backup"},
                        },
                    )
                    self.assertEqual(run_r.status_code, 200)
                    deadline = time.time() + 10.0
                    while time.time() < deadline:
                        st = client.get("/api/custom-forge/status").json()
                        if st.get("phase") == "idle" and st.get("last_result") is not None:
                            break
                        time.sleep(0.05)
                    self.assertEqual(st["last_result"]["forged_count"], 1)
                    self.assertTrue((gen_dir / "Sonic.md").is_file())

                    # 4. Session summary reset endpoint works
                    rst = client.post("/api/summary/reset")
                    self.assertEqual(rst.status_code, 200)
                    self.assertEqual(rst.json()["session_summary"]["forged_count"], 0)

                    # 5. HTTP 409 Conflict lockout when Custom Forge is active
                    app.state.runtime._custom_forge_active = True
                    try:
                        self.assertEqual(client.post("/api/watch/start").status_code, 409)
                        self.assertEqual(client.post("/api/scan").status_code, 409)
                    finally:
                        app.state.runtime._custom_forge_active = False


if __name__ == "__main__":
    unittest.main()
