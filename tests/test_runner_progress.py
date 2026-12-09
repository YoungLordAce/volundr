"""Unit tests for unified streaming progress parsing and thread-local capture in `src/runner.py`."""

from __future__ import annotations

import threading
import unittest

from src.runner import (
    ToolProgressUpdate,
    _parse_tool_percent,
    capture_stream_progress,
    emit_stream_progress,
)


class TestRunnerProgress(unittest.TestCase):
    def test_parse_tool_percent_common_tools(self) -> None:
        self.assertAlmostEqual(_parse_tool_percent("Compressing, 42.3% complete..."), 42.3)
        self.assertAlmostEqual(_parse_tool_percent("DolphinTool: 75%"), 75.0)
        self.assertAlmostEqual(_parse_tool_percent("  100% 123 - Game.iso"), 100.0)
        self.assertAlmostEqual(_parse_tool_percent("PSXPackager: 0.5 % done"), 0.5)
        self.assertAlmostEqual(_parse_tool_percent("PS3Decrypt (python): 85% complete"), 85.0)
        self.assertIsNone(_parse_tool_percent("Compressing, nan% complete..."))
        self.assertIsNone(_parse_tool_percent("Compressing, -nan% complete..."))
        self.assertIsNone(_parse_tool_percent("No percentage here"))
        self.assertIsNone(_parse_tool_percent("Invalid 150% value"))

    def test_capture_stream_progress_thread_isolation_and_cleanup(self) -> None:
        main_updates: list[ToolProgressUpdate] = []
        worker_updates: list[ToolProgressUpdate] = []

        def _worker() -> None:
            with capture_stream_progress(worker_updates.append):
                emit_stream_progress("chdman", "Compressing, 50% complete...")

        with capture_stream_progress(main_updates.append):
            emit_stream_progress("DolphinTool", "25% done")
            t = threading.Thread(target=_worker)
            t.start()
            t.join(timeout=5.0)
            emit_stream_progress("7z", "100%")

        # Outside context manager, emissions must be no-ops
        emit_stream_progress("chdman", "10%")

        self.assertEqual([u.tool_label for u in main_updates], ["DolphinTool", "7z"])
        self.assertEqual([u.percent for u in main_updates], [25.0, 100.0])
        self.assertEqual(len(worker_updates), 1)
        self.assertEqual(worker_updates[0].tool_label, "chdman")
        self.assertAlmostEqual(worker_updates[0].percent, 50.0)


if __name__ == "__main__":
    unittest.main()
