"""Local Qwen4 weekly-summary configuration, generation and week grouping."""

import contextlib
import ipaddress
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import click

from cli_logging import default_log_file
from zd_store import to_money, week_label, week_key

LOCAL_SUMMARY_BASE_URL = os.environ.get("ZD_SUMMARY_BASE_URL", "http://127.0.0.1:8086")
QWEN4_MODEL_ALIAS = "qwen4-35b"
_CONFIGURED_SUMMARY_MODEL = os.environ.get("ZD_SUMMARY_MODEL", QWEN4_MODEL_ALIAS)
LOCAL_SUMMARY_MODEL = (
    QWEN4_MODEL_ALIAS
    if "gemma" in _CONFIGURED_SUMMARY_MODEL.casefold()
    else _CONFIGURED_SUMMARY_MODEL
)
QWEN4_REPO = "models--ggml-org--Qwen4-35B-A3B-GGUF"
QWEN4_FIRST_SHARD = "Qwen4-35B-A3B-Q8_0-00001-of-00003.gguf"


def _huggingface_hub_cache():
    """Return the active Hugging Face Hub cache without importing its package."""
    cache = (
        os.environ.get("HF_HUB_CACHE")
        or os.environ.get("HUGGINGFACE_HUB_CACHE")
    )
    if cache:
        return Path(cache).expanduser()
    return Path(os.environ.get("HF_HOME", Path.home() / ".cache/huggingface")).expanduser() / "hub"


def _default_qwen_model_path(cache_root=None):
    """Resolve Qwen4's first GGUF shard from the current cached main snapshot.

    The revision is read from Hugging Face's local `refs/main`; no network
    request or model download is performed.
    """
    repo = (
        Path(cache_root)
        if cache_root is not None
        else _huggingface_hub_cache() / QWEN4_REPO
    )
    try:
        revision = (repo / "refs" / "main").read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return None
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        return None
    snapshot = repo / "snapshots" / revision
    return str(snapshot / QWEN4_FIRST_SHARD)

QWEN4_MODEL_PATH = _default_qwen_model_path()
_CONFIGURED_SUMMARY_MODEL_PATH = os.environ.get(
    "ZD_SUMMARY_MODEL_PATH", QWEN4_MODEL_PATH
)
LOCAL_SUMMARY_MODEL_PATH = (
    QWEN4_MODEL_PATH
    if _CONFIGURED_SUMMARY_MODEL_PATH
    and "gemma" in _CONFIGURED_SUMMARY_MODEL_PATH.casefold()
    else _CONFIGURED_SUMMARY_MODEL_PATH
)
LOCAL_SUMMARY_SERVER_PATH = os.environ.get(
    "ZD_SUMMARY_SERVER_BIN",
    str(Path.home() / "Documents/Projects/LLM/.build/llama.cpp/build/bin/llama-server"),
)
LOCAL_SUMMARY_LOG = os.environ.get("ZD_SUMMARY_LOG", default_log_file("zd-summary-server"))
LOCAL_SUMMARY_TIMEOUT = 30.0
LOCAL_SUMMARY_STARTUP_TIMEOUT = 60.0

class WeekSummaryError(Exception):
    """Raised when weekly summary generation cannot produce usable text."""


class SummaryServerError(Exception):
    """Raised when the local llama-server cannot be brought up for summaries."""


def _clean_week_summary(text):
    """Normalize local LLM output into a short invoice-safe phrase."""
    summary = " ".join(str(text or "").strip().split())
    if not summary:
        raise WeekSummaryError("empty summary")
    summary = summary.strip("\"'` ")
    if summary.endswith("."):
        summary = summary[:-1]
    if len(summary) > 140:
        summary = summary[:137].rstrip() + "..."
    return summary


def _notes_for_summary(sessions):
    """Build compact dated notes text for a weekly summary prompt."""
    lines = []
    for s in sessions:
        notes = (s["notes"] or "").strip()
        if notes:
            lines.append(f"- {s['work_date']}: {notes}")
    return "\n".join(lines)


def _summary_timeout(value, default=LOCAL_SUMMARY_TIMEOUT):
    """Return a positive timeout value, falling back for invalid config/env input."""
    try:
        timeout = float(value)
    except (TypeError, ValueError):
        return default
    if timeout <= 0:
        return default
    return timeout


def _weekly_summary_config(config):
    """Return normalized weekly summary settings from invoice config.

    Adds `model_path` (path to the GGUF weights) and `log_path` (where
    llama-server's stdout/stderr go when we spawn it), and the compatible
    local server executable so startup does not select an incompatible binary."""
    summary_config = (
        config.get("zd", {})
        .get("weekly_summaries", {})
    )
    default_timeout = _summary_timeout(os.environ.get("ZD_SUMMARY_TIMEOUT"))
    model = summary_config.get("model") or LOCAL_SUMMARY_MODEL
    model_path = summary_config.get("model_path") or LOCAL_SUMMARY_MODEL_PATH
    # Configs created by the shipped Gemma defaults are migrated at read time.
    # Keep non-Gemma custom aliases and paths unchanged.
    if "gemma" in str(model).casefold():
        model = QWEN4_MODEL_ALIAS
    if model_path and "gemma" in str(model_path).casefold():
        model_path = QWEN4_MODEL_PATH
    return {
        "enabled": bool(summary_config.get("enabled", False)),
        "base_url": summary_config.get("base_url") or LOCAL_SUMMARY_BASE_URL,
        "model": model,
        "model_path": model_path,
        "server_path": summary_config.get("server_path") or LOCAL_SUMMARY_SERVER_PATH,
        "log_path": summary_config.get("log_path") or LOCAL_SUMMARY_LOG,
        "timeout_seconds": _summary_timeout(summary_config.get("timeout_seconds"), default_timeout),
    }


def _parse_host_port(base_url, default_port=8086):
    parsed = urllib.parse.urlparse(base_url)
    return parsed.hostname or "127.0.0.1", str(parsed.port or default_port)


def _is_loopback_host(host):
    """True if `host` refers to the local machine (INV-1: client session
    notes must not silently leave the machine for summarization).

    Recognizes IPv4/IPv6 loopback addresses and "localhost". Other hostnames
    and addresses are treated as non-loopback."""
    host = (host or "").strip().lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _is_loopback_url(base_url):
    """Reject non-HTTP, credential-bearing, and non-loopback server URLs."""
    parsed = urllib.parse.urlparse(str(base_url))
    return (
        parsed.scheme == "http"
        and parsed.hostname is not None
        and parsed.username is None
        and parsed.password is None
        and _is_loopback_host(parsed.hostname)
    )


def _urlopen_loopback(url_or_request, timeout):
    """Open a loopback URL directly, bypassing configured HTTP proxies."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return opener.open(url_or_request, timeout=timeout)


def summarize_week_with_local_qwen(
    label,
    sessions,
    *,
    base_url=LOCAL_SUMMARY_BASE_URL,
    model=LOCAL_SUMMARY_MODEL,
    timeout=LOCAL_SUMMARY_TIMEOUT,
):
    """Generate a structured one-line weekly invoice summary with local Qwen4."""
    if not _is_loopback_url(base_url):
        raise WeekSummaryError("summary server URL must be unauthenticated loopback HTTP")
    notes = _notes_for_summary(sessions)
    if not notes:
        raise WeekSummaryError("no notes to summarize")

    payload = {
        "model": model,
        "messages": [
            {
                "role": "system",
                "content": (
                    "You write concise professional invoice line item summaries. "
                    "Return exactly one plain-text sentence fragment, no markdown, no quotes, no bullets."
                ),
            },
            {
                "role": "user",
                "content": (
                    f"Summarize this consulting work for {label} in 12 words or fewer. "
                    "Do not mention hours, dates, rates, invoices, or the client name.\n\n"
                    f"{notes}"
                ),
            },
        ],
        "temperature": 0.7,
        "top_p": 0.8,
        "top_k": 20,
        "min_p": 0.0,
        "presence_penalty": 1.5,
        "repeat_penalty": 1.0,
        "chat_template_kwargs": {"enable_thinking": False},
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name": "weekly_invoice_summary",
                "strict": True,
                "schema": {
                    "type": "object",
                    "properties": {"summary": {"type": "string", "maxLength": 140}},
                    "required": ["summary"],
                    "additionalProperties": False,
                },
            },
        },
        "max_tokens": 128,
    }
    request = urllib.request.Request(
        f"{base_url.rstrip('/')}/v1/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with _urlopen_loopback(request, timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
    except (OSError, urllib.error.URLError, json.JSONDecodeError) as exc:
        raise WeekSummaryError(str(exc)) from exc

    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise WeekSummaryError("local summary response missing content") from exc
    try:
        result = json.loads(content)
        summary = result["summary"]
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        raise WeekSummaryError("local summary response was not valid structured JSON") from exc
    if not isinstance(summary, str) or len(summary.split()) > 12:
        raise WeekSummaryError("local summary must be a string of 12 words or fewer")
    return _clean_week_summary(summary)


def summarize_week_with_local_gemma(
    label,
    sessions,
    *,
    base_url=LOCAL_SUMMARY_BASE_URL,
    model=LOCAL_SUMMARY_MODEL,
    timeout=LOCAL_SUMMARY_TIMEOUT,
):
    """Compatibility wrapper preserving the former Gemma caller signature."""
    if "gemma" in str(model).casefold():
        model = QWEN4_MODEL_ALIAS
    return summarize_week_with_local_qwen(
        label, sessions, base_url=base_url, model=model, timeout=timeout
    )


def group_sessions_by_week(sessions, summary_provider=None):
    """
    Group a list of session rows by calendar week.

    Grouped by the Monday's full ISO date (week_key), which is year-inclusive,
    so two sessions whose weeks share a month/day Monday but fall in
    different years are never merged into one line item (a silent billing
    merge across years). The human-facing `label`/description is derived from
    the group's actual session dates (week_label), so it never shows a date
    outside the billed period. Returns list of dicts:
    {description, hours, rate, amount}, sorted chronologically by the Monday
    ISO key.
    """
    weeks = {}
    for s in sessions:
        key = week_key(s["work_date"])
        if key not in weeks:
            weeks[key] = {
                "sessions": [],
                "hours": 0.0,
                "rate": s["rate"],
            }
        weeks[key]["sessions"].append(s)
        weeks[key]["hours"] += s["hours"]

    result = []
    for key in sorted(weeks.keys()):
        data = weeks[key]
        # Label from the dates actually worked, not the enclosing Mon-Sun
        # week, so an invoice scoped to a month never displays a prior-month
        # Monday.
        label = week_label([x["work_date"] for x in data["sessions"]])
        rate = data["rate"]
        # Use the raw accumulated hours — to_money already quantizes the
        # amount to cents (Decimal/ROUND_HALF_UP). A pre-round of hours here
        # is an extra rounding step that only adds skew (INV-4).
        hours = data["hours"]
        amount = float(to_money(hours * rate))
        description = label
        if summary_provider is not None:
            try:
                summary = summary_provider(label, data["sessions"])
                if summary:
                    description = f"{label} - {_clean_week_summary(summary)}"
            except (WeekSummaryError, SummaryServerError) as exc:
                click.echo(f"  ⚠  Weekly summary unavailable for {label}: {exc}")
        result.append({
            "description": description,
            "hours": hours,
            "rate": rate,
            "amount": amount,
        })
    return result


def _server_alive(base_url, timeout=2.0):
    """Return True if a local summary server responds 200 on /health."""
    try:
        with _urlopen_loopback(
            f"{base_url.rstrip('/')}/health", timeout=timeout
        ) as response:
            return response.status == 200
    except Exception:
        return False


def _spawn_summary_server(model_path, base_url, alias, log_path, server_path=None):
    """Spawn the Qwen4-compatible local llama-server and return its process."""
    binary = Path(server_path or LOCAL_SUMMARY_SERVER_PATH).expanduser()
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise SummaryServerError(
            "Qwen4-compatible llama-server not found or not executable at "
            f"{binary}; set zd.weekly_summaries.server_path or "
            "ZD_SUMMARY_SERVER_BIN."
        )
    if not _is_loopback_url(base_url):
        raise SummaryServerError(
            "summary server URL must be unauthenticated loopback HTTP"
        )
    if not model_path:
        raise SummaryServerError(
            "Qwen4 35B-A3B Q8_0 is not present in the Hugging Face cache; "
            "no model download was attempted."
        )
    model_file = Path(model_path).expanduser()
    if not model_file.is_file():
        raise SummaryServerError(
            f"summary model GGUF not found at {model_file}. "
            "Set zd.weekly_summaries.model_path in ~/.invoice_config.json "
            "or ZD_SUMMARY_MODEL_PATH env var."
        )
    if model_file.name == QWEN4_FIRST_SHARD:
        for index in (2, 3):
            shard = model_file.with_name(
                f"Qwen4-35B-A3B-Q8_0-0000{index}-of-00003.gguf"
            )
            if not shard.is_file():
                raise SummaryServerError(
                    f"Qwen4 split model is incomplete; missing shard {index}."
                )
    host, port = _parse_host_port(base_url)
    log_file_path = Path(log_path).expanduser()
    log_file_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # This log may contain client notes (INV-1), so create and retain it as 0600.
    fd = os.open(log_file_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    log_file = os.fdopen(fd, "ab", buffering=0)
    try:
        os.chmod(log_file_path, 0o600)
    except OSError:
        pass
    try:
        return subprocess.Popen(
            [
                str(binary),
                "-m", str(model_file),
                "--alias", alias,
                "--jinja",
                "--chat-template-kwargs", '{"enable_thinking":false}',
                "-ngl", "99",
                "-c", "8192",
                "--host", host,
                "--port", port,
            ],
            stdout=log_file,
            stderr=log_file,
            start_new_session=True,
        )
    finally:
        log_file.close()


def _wait_for_summary_server(
    base_url,
    timeout=LOCAL_SUMMARY_STARTUP_TIMEOUT,
    poll_interval=0.25,
    progress_interval=15.0,
):
    """Wait for /health while reporting progress until the existing timeout."""
    deadline = time.monotonic() + timeout
    next_progress = time.monotonic() + progress_interval
    while time.monotonic() < deadline:
        if _server_alive(base_url, timeout=1.0):
            return
        now = time.monotonic()
        if now >= next_progress:
            elapsed = int(timeout - max(0, deadline - now))
            click.echo(f"  Still waiting for local Qwen4 to load ({elapsed}s)...")
            next_progress = now + progress_interval
        time.sleep(poll_interval)
    raise SummaryServerError(
        f"llama-server at {base_url} did not become ready within {timeout:.0f}s"
    )


def _shutdown_summary_server(proc, timeout=10.0):
    """Terminate a spawned server. SIGTERM first, then SIGKILL if it lingers."""
    try:
        proc.terminate()
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.wait(timeout=5.0)
        except Exception:
            pass
    except Exception:
        pass


@contextlib.contextmanager
def _summary_server_context(summary_settings):
    """Use an existing local server or manage one for the block's duration."""
    base_url = summary_settings["base_url"]
    if not _is_loopback_url(base_url):
        raise SummaryServerError(
            "summary server URL must be unauthenticated loopback HTTP"
        )
    we_started = False
    proc = None
    if not _server_alive(base_url):
        click.echo("  Starting local llama-server for summaries (cold start)...")
        proc = _spawn_summary_server(
            model_path=summary_settings["model_path"],
            base_url=base_url,
            alias=summary_settings["model"],
            log_path=summary_settings["log_path"],
            server_path=summary_settings.get("server_path"),
        )
        we_started = True
        try:
            _wait_for_summary_server(base_url)
        except SummaryServerError:
            _shutdown_summary_server(proc)
            raise
    try:
        yield
    finally:
        if we_started and proc is not None:
            click.echo("  Stopping local llama-server.")
            _shutdown_summary_server(proc)
