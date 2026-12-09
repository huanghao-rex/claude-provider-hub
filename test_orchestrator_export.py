"""Regression tests for `clhub export` (zero-modification Multica & Orca integration)."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from clhub_bridge import orchestrator


class TestOrchestratorExport(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.home = Path(self._td.name)
        (self.home / ".config" / "clhub" / "keys").mkdir(parents=True)
        (self.home / ".claude-agy").mkdir(parents=True)
        (self.home / ".claude-agy" / "bridge_token").write_text("local_test_val_123456\n", encoding="utf-8")
        (self.home / ".config" / "clhub" / "keys" / "deepseek").write_text("ds_test_val_9999\n", encoding="utf-8")
        (self.home / ".config" / "clhub" / "keys" / "qwen").write_text("qw_test_val_8888\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_redacts_secrets_by_default_and_reveals_on_opt_in(self) -> None:
        redacted = orchestrator.build_export_spec("deepseek", home_dir=self.home, environ={})
        self.assertTrue(redacted["ready"])
        self.assertFalse(redacted["secrets_revealed"])
        self.assertIn("REDACTED", redacted["env"]["ANTHROPIC_AUTH_TOKEN"])
        self.assertNotIn("ds_test_val_9999", redacted["env"]["ANTHROPIC_AUTH_TOKEN"])

        revealed = orchestrator.build_export_spec("deepseek", reveal_secrets=True, home_dir=self.home, environ={})
        self.assertTrue(revealed["secrets_revealed"])
        self.assertEqual(revealed["env"]["ANTHROPIC_AUTH_TOKEN"], "ds_test_val_9999")

    def test_agy_and_openai_chat_routes_and_compact_window_floor(self) -> None:
        agy = orchestrator.build_export_spec("clagy", reveal_secrets=True, home_dir=self.home, environ={})
        self.assertTrue(agy["requires_bridge"])
        self.assertEqual(agy["env"]["ANTHROPIC_BASE_URL"], "http://127.0.0.1:58488")
        self.assertEqual(agy["env"]["ANTHROPIC_AUTH_TOKEN"], "local_test_val_123456")
        # AGY context is 52000 -> 3/4 is 39000 < 100000 floor, so auto-compact window must be omitted
        self.assertNotIn("CLAUDE_CODE_AUTO_COMPACT_WINDOW", agy["env"])

        qwen = orchestrator.build_export_spec(
            "qwen",
            task_id="ACM-142",
            model_override="qwen-plus",
            reveal_secrets=True,
            home_dir=self.home,
            environ={},
        )
        self.assertTrue(qwen["requires_bridge"])
        self.assertEqual(qwen["env"]["ANTHROPIC_BASE_URL"], "http://127.0.0.1:58488/providers/qwen")
        self.assertEqual(qwen["env"]["CLAUDE_CODE_AUTO_COMPACT_WINDOW"], "750000")
        self.assertEqual(qwen["env"]["ANTHROPIC_MODEL"], "qwen-plus")
        self.assertEqual(qwen["env"]["CLHUB_TASK_ID"], "ACM-142")

    def test_env_shell_output_has_no_hash_comments_for_macos_zsh(self) -> None:
        spec = orchestrator.build_export_spec("agy", reveal_secrets=True, home_dir=self.home, environ={})
        shell_out = orchestrator.format_env_shell(spec)
        for line in shell_out.splitlines():
            self.assertFalse(line.lstrip().startswith("#"), f"Unexpected comment line: {line}")
        self.assertTrue(shell_out.startswith("unset "))
        self.assertIn("export CLAUDE_CONFIG_DIR=", shell_out)
        self.assertIn("export ANTHROPIC_BASE_URL=http://127.0.0.1:58488", shell_out)

    def test_multica_and_orca_formatters_and_cli_main(self) -> None:
        spec = orchestrator.build_export_spec("qwen", home_dir=self.home, environ={})
        m_txt = orchestrator.format_multica(spec)
        self.assertIn("MULTICA ZERO-MODIFICATION CONFIG", m_txt)
        self.assertIn("clhub bridge start --port 58488", m_txt)
        self.assertIn("ANTHROPIC_BASE_URL=http://127.0.0.1:58488/providers/qwen", m_txt)

        o_txt = orchestrator.format_orca(spec)
        self.assertIn("ORCA ZERO-MODIFICATION CONFIG", o_txt)
        self.assertIn("Command : clqw", o_txt)
        self.assertIn("orca worktree create", o_txt)

        buf = io.StringIO()
        with mock.patch("pathlib.Path.home", return_value=self.home), mock.patch.dict(os.environ, {}, clear=True):
            with mock.patch("sys.stdout", buf):
                rc = orchestrator.main(["deepseek", "--target", "json", "--task-id", "MUL-101"])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["provider"], "deepseek")
        self.assertEqual(data["multica"]["runtime_cli"], "claude")
        self.assertEqual(data["env"]["CLHUB_TASK_ID"], "MUL-101")
        self.assertFalse(data["secrets_revealed"])

        err_buf = io.StringIO()
        with mock.patch("sys.stdout", err_buf):
            rc_err = orchestrator.main(["nonexistent-provider", "--json"])
        self.assertEqual(rc_err, 1)
        err_data = json.loads(err_buf.getvalue())
        self.assertFalse(err_data["ok"])


if __name__ == "__main__":
    unittest.main()
