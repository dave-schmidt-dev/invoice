# Changelog

All notable changes to this project are documented here.
The format follows [Keep a Changelog 1.1.0](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning 2.0.0](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Security

- Updated dependencies with moderate or low advisories found by the 2026-12-01 OSV scan: fpdf2.

### Added

- The pre-commit hook also runs `ruff check --select F401` on staged Python files so unused imports and stale re-exports cannot regrow (skipped with a notice when ruff is not installed).

### Changed

- Weekly invoice summaries now use cached Qwen4 Q8_0 with strict JSON-schema output and thinking disabled. Existing Gemma model/path values are mapped to the Qwen defaults at config read time; custom model aliases, paths, server settings and timeouts remain intact.
- The summary server now uses the Qwen4-compatible local llama.cpp build and rejects non-loopback or credential-bearing endpoints before sending session notes. Loopback calls bypass configured HTTP proxies.

- `invoice.py` and `zd.py` declare their dependencies in a PEP 723 header, so `uv run --script` runs them without the project venv or packages in the default `python3`.

- The PII block list is split in two. The tracked `hooks/pii-patterns.txt` now holds only generic patterns; real identifiers live in the gitignored `hooks/pii-patterns.local.txt`, which the pre-commit hook and `scripts/scan-pii.sh` load when present. Staging or tracking the local file is blocked.
- Ledger CSV row patches (`invoice.py status`, `zd paid`, `zd reconcile --fix`, `zd invoice --regenerate`) now share one helper, `invoice_ledger.update_ledger_rows`, so the lock, backup and atomic-write sequence lives in one place. Behavior is unchanged.
- The four copies of the fresh-load-invoice.py snippet in zd now share `zd._load_invoice()`. Behavior is unchanged.
- `zd.py` and `invoice.py` share one file-logger bootstrap, `cli_logging.configure_file_logger`. Behavior is unchanged.

### Removed

- Unused re-exports and imports left behind by the module split in `invoice.py` and `zd.py`; `invoice.py` is back under 800 lines. No behavior change. No behavior change.

### Fixed

- The pre-push hook clears inherited git environment variables before running tests, so throwaway test repos no longer act on this repository.
- Invoice generation and regeneration share explicit DB/PDF/CSV write outcomes. A failed regeneration DB commit preserves the previous PDF, and CSV failures no longer report a successful ledger update.
- The local summary server's log (`--summarize-weeks`) now defaults to `.logs/zd-summary-server.log` in the project instead of `/tmp`; `ZD_SUMMARY_LOG` and `weekly_summaries.log_path` still override it.
- `zd` closes its SQLite connections when each command's `with` block ends instead of leaving them to garbage collection (no more unclosed-database ResourceWarnings).
- `zd` and `invoice.py` now log to the project's gitignored `.logs/zd.log` and `.logs/invoice.log` instead of `/tmp`; `ZD_LOG_FILE` / `INVOICE_LOG_FILE` still override the path.
- The legacy-ledger `invoice.py status` test pins its zd database path, so a `~/.zd.db` in the test HOME can no longer change its result.
- A ledger CSV rewrite that fails while writing rows (for example a row with a column the ledger lacks) no longer leaves a stray temp file next to the ledger.
- The test suite redirects HOME and its log files under `python -m unittest discover -s tests` too, not only under bare `discover`, so no runner can point the tests at the real `~/.zd.db`, config or ledger.
- One `zd` run no longer backs up the ledger CSV twice (for example when auto-convergence appends a missing row and `zd paid` then patches it), so it stops using up the last-20 backup window. `_backup_file`, its constants and the config path are now defined once in `invoice_ledger.py`.
- `invoice.py status` no longer changes the status of an invoice that is tracked in the
  authoritative zd database. It now exits non-zero without writing anything and tells you to
  use `zd paid <N>`, so the CSV ledger and `zd status` can no longer disagree. CSV-only
  (legacy) invoices and machines without a zd database behave as before. If the zd database
  exists but cannot be read, the command fails closed.
