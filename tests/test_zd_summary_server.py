"""Focused invoice health tests."""
import tests  # noqa: F401 - HOME/log isolation guard
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
import zd
import zd_summary as summary_impl
from tests.zd_invoice_fixture import ZdInvoiceFixtureMixin

class ZdSummaryServerTests(ZdInvoiceFixtureMixin, unittest.TestCase):

    def test_summary_server_context_uses_existing_server_without_spawning(self):
        """If /health already responds, we use the existing server as-is
        and do NOT terminate it on exit (it belongs to someone else)."""
        settings = {
            "base_url": "http://127.0.0.1:8086",
            "model": "qwen4-35b",
            "model_path": "/dev/null",  # never read because server is "up"
            "log_path": "/tmp/zd-summary-server.log",
            "timeout_seconds": 30,
        }
        with patch.object(summary_impl, "_server_alive", return_value=True) as alive, \
             patch.object(summary_impl, "_spawn_summary_server") as spawn, \
             patch.object(summary_impl, "_shutdown_summary_server") as shutdown:
            with zd._summary_server_context(settings):
                pass
        alive.assert_called()
        spawn.assert_not_called()
        shutdown.assert_not_called()

    def test_summary_server_context_spawns_and_tears_down_when_absent(self):
        """If /health is down on entry, we spawn llama-server, wait for
        readiness, run the block, and terminate the server on exit."""
        settings = {
            "base_url": "http://127.0.0.1:8086",
            "model": "qwen4-35b",
            "model_path": "/dev/null",
            "log_path": "/tmp/zd-summary-server.log",
            "timeout_seconds": 30,
        }
        fake_proc = Mock()
        with patch.object(summary_impl, "_server_alive", return_value=False), \
             patch.object(summary_impl, "_spawn_summary_server", return_value=fake_proc) as spawn, \
             patch.object(summary_impl, "_wait_for_summary_server") as wait, \
             patch.object(summary_impl, "_shutdown_summary_server") as shutdown:
            with zd._summary_server_context(settings):
                pass
        spawn.assert_called_once()
        wait.assert_called_once_with("http://127.0.0.1:8086")
        shutdown.assert_called_once_with(fake_proc)

    def test_summary_server_context_shuts_down_on_readiness_timeout(self):
        """If llama-server never reports /health ready, the spawned
        process is killed before the SummaryServerError propagates."""
        settings = {
            "base_url": "http://127.0.0.1:8086",
            "model": "qwen4-35b",
            "model_path": "/dev/null",
            "log_path": "/tmp/zd-summary-server.log",
            "timeout_seconds": 30,
        }
        fake_proc = Mock()
        with patch.object(summary_impl, "_server_alive", return_value=False), \
             patch.object(summary_impl, "_spawn_summary_server", return_value=fake_proc), \
             patch.object(summary_impl, "_wait_for_summary_server",
                          side_effect=zd.SummaryServerError("timeout")), \
             patch.object(summary_impl, "_shutdown_summary_server") as shutdown:
            with self.assertRaises(zd.SummaryServerError):
                with zd._summary_server_context(settings):
                    self.fail("body must not run when startup fails")
        shutdown.assert_called_once_with(fake_proc)

    def test_spawn_summary_server_creates_log_file_with_owner_only_perms(self):
        """The summary-server log can carry client session notes (INV-1), so
        it must be created 0600 regardless of the process umask. Drive the
        real _spawn_summary_server with synthetic paths and Popen
        patched so no real llama-server is required."""
        with tempfile.TemporaryDirectory() as tmpdir:
            log_path = Path(tmpdir) / "logs" / "summary.log"
            server_path = Path(tmpdir) / "llama-server"
            server_path.write_text("synthetic executable placeholder", encoding="utf-8")
            server_path.chmod(0o700)
            model_path = Path(tmpdir) / zd.QWEN4_FIRST_SHARD
            for index in (1, 2, 3):
                shard = Path(tmpdir) / (
                    f"Qwen4-35B-A3B-Q8_0-0000{index}-of-00003.gguf"
                )
                shard.write_text("synthetic model placeholder", encoding="utf-8")
            fake_proc = Mock()

            old_umask = os.umask(0o022)
            try:
                with patch("subprocess.Popen", return_value=fake_proc) as popen:
                    proc = zd._spawn_summary_server(
                        model_path=str(model_path),
                        base_url="http://127.0.0.1:8086",
                        alias="qwen4-35b",
                        log_path=str(log_path),
                        server_path=str(server_path),
                    )
            finally:
                os.umask(old_umask)

            self.assertIs(proc, fake_proc)
            self.assertTrue(log_path.exists())
            mode = log_path.stat().st_mode & 0o777
            self.assertEqual(mode, 0o600, f"expected 0o600, got {oct(mode)}")
            argv = popen.call_args.args[0]
            self.assertEqual(argv[0], str(server_path))
            self.assertIn("-m", argv)
            self.assertIn(str(model_path), argv)
            self.assertIn('{"enable_thinking":false}', argv)
            self.assertIn("--host", argv)
            self.assertEqual(argv[argv.index("--host") + 1], "127.0.0.1")

    def test_spawn_summary_server_tightens_perms_on_preexisting_looser_log(self):
        """os.open's mode only applies at CREATION time, so a log file that
        already exists with looser permissions (e.g. from before this
        hardening, or an odd umask) must still end up 0600 via the
        best-effort os.chmod."""
        with tempfile.TemporaryDirectory() as tmpdir:
            log_path = Path(tmpdir) / "summary.log"
            log_path.write_text("old content\n", encoding="utf-8")
            os.chmod(log_path, 0o644)
            server_path = Path(tmpdir) / "llama-server"
            server_path.write_text("synthetic executable placeholder", encoding="utf-8")
            server_path.chmod(0o700)
            model_path = Path(tmpdir) / "model.gguf"
            model_path.write_text("synthetic model placeholder", encoding="utf-8")
            fake_proc = Mock()

            with patch("subprocess.Popen", return_value=fake_proc):
                zd._spawn_summary_server(
                    model_path=str(model_path),
                    base_url="http://127.0.0.1:8086",
                    alias="qwen4-35b",
                    log_path=str(log_path),
                    server_path=str(server_path),
                )

            mode = log_path.stat().st_mode & 0o777
            self.assertEqual(mode, 0o600, f"expected 0o600, got {oct(mode)}")

    def test_spawn_summary_server_refuses_non_loopback_bind_before_start(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            server_path = Path(tmpdir) / "llama-server"
            server_path.write_text("synthetic executable placeholder", encoding="utf-8")
            server_path.chmod(0o700)
            model_path = Path(tmpdir) / "model.gguf"
            model_path.write_text("synthetic model placeholder", encoding="utf-8")
            with patch("subprocess.Popen") as popen:
                with self.assertRaises(zd.SummaryServerError):
                    zd._spawn_summary_server(
                        model_path=str(model_path),
                        base_url="http://192.168.1.50:8086",
                        alias="qwen4-35b",
                        log_path=str(Path(tmpdir) / "summary.log"),
                        server_path=str(server_path),
                    )
            popen.assert_not_called()
