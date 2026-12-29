#!/usr/bin/env python3
"""
monid_client — the single place this repo talks to the Monid CLI.

Monid (https://monid.ai) fronts hundreds of priced data endpoints behind one
binary. Every paid call in this pipeline goes through :func:`call` here, for
four reasons the design doc (docs/design/monid-automations.md) makes binding:

1. **Testability.** Network/subprocess access is isolated in one injectable
   ``runner``, exactly as ``niche_research.youtube_suggest`` isolates its own.
   Everything else in this module is pure and unit-tested.
2. **Optionality.** A paid API must never be able to break a render. A missing
   binary, a missing key, a non-zero exit, a non-``COMPLETED`` status or
   ``MONID_DISABLED=1`` all raise :class:`MonidError`, which callers catch and
   degrade from.
3. **Cost visibility.** Every completed run appends its real billed cost to
   ``channels/<slug>/state/monid_spend.jsonl`` so spend is auditable here rather
   than being a surprise on the balance page.
4. **Cost control.** Responses are cached by a hash of their parameters, with a
   per-call TTL. A Google Trends series is good for days; re-fetching it nightly
   is the single easiest way to waste the balance.

Environment:
    MONID_DISABLED=1   disable every call (raises MonidError immediately)
    MONID_BIN          path to the CLI (default: ``monid`` on PATH)
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import subprocess
from pathlib import Path

# The CLI emits ANSI colour by default, which corrupts parsed output; -j alone
# is not enough. The skill documents NO_COLOR=1 for scripted use.
_ENV_OVERRIDES = {"NO_COLOR": "1"}

DEFAULT_WAIT_S = 60
DEFAULT_TTL_S = 24 * 3600


class MonidError(RuntimeError):
    """Any reason a Monid call did not produce a usable result.

    Callers are expected to catch this and fall back to non-Monid behaviour.
    """


# ---------------------------------------------------------------------------
# Availability
# ---------------------------------------------------------------------------


def is_disabled(env: dict | None = None) -> bool:
    """True when MONID_DISABLED is set to anything other than an explicit off value."""
    env = os.environ if env is None else env
    raw = (env.get("MONID_DISABLED") or "").strip().lower()
    return raw not in ("", "0", "false", "no")


def binary(env: dict | None = None) -> str:
    """The CLI to invoke — ``$MONID_BIN`` if set, else ``monid`` on PATH."""
    env = os.environ if env is None else env
    return (env.get("MONID_BIN") or "").strip() or "monid"


# ---------------------------------------------------------------------------
# Argv construction (pure)
# ---------------------------------------------------------------------------


def build_argv(provider: str, endpoint: str, *, query: dict | None = None,
               body: dict | None = None, path: dict | None = None,
               wait_s: int = DEFAULT_WAIT_S, env: dict | None = None) -> list[str]:
    """Build the ``monid run`` argv for one endpoint call.

    Maps the shape ``monid inspect`` reports onto the CLI's flags:
    ``body`` -> ``-i``, ``queryParams`` -> ``--query``, ``pathParams`` -> ``--path``.

    ``wait_s`` is always passed explicitly. A bare ``--wait`` can block far past
    a stage's budget — the comments endpoint alone has a 32s p95 — so an
    unbounded wait is never allowed to reach ``pipeline.py``.
    """
    argv = [binary(env), "run", "-p", provider, "-e", endpoint]
    if body is not None:
        argv += ["-i", json.dumps(body, sort_keys=True)]
    if query is not None:
        argv += ["--query", json.dumps(query, sort_keys=True)]
    if path is not None:
        argv += ["--path", json.dumps(path, sort_keys=True)]
    argv += ["-w", str(int(wait_s)), "-j"]
    return argv


def _subprocess_runner(argv: list[str], timeout: float) -> tuple[int, str, str]:
    """Execute ``argv``; return ``(returncode, stdout, stderr)``. The only I/O here."""
    env = {**os.environ, **_ENV_OVERRIDES}
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=env)
    except FileNotFoundError as exc:                      # CLI not installed
        raise MonidError(f"monid CLI not found: {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise MonidError(f"monid call timed out after {timeout}s") from exc
    return p.returncode, p.stdout, p.stderr


# ---------------------------------------------------------------------------
# Result parsing (pure)
# ---------------------------------------------------------------------------


def provider_error(envelope: dict) -> str | None:
    """The upstream provider's complaint, if the provider rejected the call.

    ``status: "COMPLETED"`` describes Monid's own run, NOT the provider's answer.
    A run can complete while the provider returned 401, 429 or 500 — observed on
    ``openai /v1/image/gpt-image-2``, which came back ``COMPLETED`` carrying
    ``providerResponse.httpStatus: 401`` and an ``invalid_api_key`` body, with a
    null output and zero cost.

    That matters far beyond one endpoint: without this check a provider outage
    is indistinguishable from an empty result, so every module here would report
    "no competitors found" or "no comments" during someone else's incident.
    """
    response = envelope.get("providerResponse")
    if not isinstance(response, dict):
        return None
    try:
        http_status = int(response.get("httpStatus") or 0)
    except (TypeError, ValueError):
        return None
    if http_status < 400:
        return None
    detail = response.get("error")
    # Providers nest their message at varying depths; take the first string
    # under a "message" key rather than guessing one shape.
    message = _find_message(detail) or json.dumps(detail)[:200] if detail else ""
    return f"provider returned HTTP {http_status}{': ' + message if message else ''}"


def _find_message(node, depth: int = 0):
    """First ``message`` string anywhere in a nested provider error body."""
    if depth > 4 or not isinstance(node, dict):
        return None
    value = node.get("message")
    if isinstance(value, str) and value.strip():
        return value.strip()
    for child in node.values():
        found = _find_message(child, depth + 1)
        if found:
            return found
    return None


def parse_result(returncode: int, stdout: str, stderr: str) -> dict:
    """Validate one ``monid run -j`` result and return the full envelope.

    Three separate things must all be true for a result to be usable: the CLI
    exited cleanly, Monid's own run reached ``COMPLETED``, and the *provider*
    did not reject the request. The third is not implied by the second — see
    :func:`provider_error`.
    """
    if returncode != 0:
        detail = (stderr or stdout or "").strip().splitlines()
        raise MonidError(f"monid exited {returncode}: {detail[-1] if detail else 'no output'}")
    try:
        env = json.loads(stdout)
    except (json.JSONDecodeError, TypeError) as exc:
        raise MonidError(f"monid returned non-JSON output: {exc}") from exc
    if not isinstance(env, dict):
        raise MonidError(f"monid returned a {type(env).__name__}, expected an object")
    status = env.get("status")
    if status != "COMPLETED":
        raise MonidError(f"monid run status {status!r} (expected COMPLETED)")
    upstream = provider_error(env)
    if upstream:
        raise MonidError(upstream)
    if env.get("output") is None:
        # Present-but-null counts as absent: a null output reached callers as
        # "no data" rather than as the failure it is.
        raise MonidError("monid result carried no output")
    return env


def result_cost(envelope: dict) -> float:
    """Billed USD for a run, from ``cost`` or reconstructed from ``price``.

    ``cost`` is null on some completed, genuinely billed runs — observed on
    ``api.kadec0.xyz /v1/trend``, which returned ``cost: null`` alongside
    ``billedUnits: 1`` and ``price.amount.value: 0.055``, and did move the
    account balance. Trusting ``cost`` alone silently under-reports the spend
    ledger to zero for exactly the endpoints that cost the most, so fall back to
    ``price x billedUnits`` whenever ``cost`` is missing.
    """
    cost = envelope.get("cost")
    if isinstance(cost, dict):
        try:
            value = float(cost.get("value") or 0.0)
        except (TypeError, ValueError):
            value = 0.0
        if value:
            return value
    price = envelope.get("price")
    if not isinstance(price, dict) or not isinstance(price.get("amount"), dict):
        return 0.0
    try:
        unit = float(price["amount"].get("value") or 0.0)
        units = float(envelope.get("billedUnits") or 0)
    except (TypeError, ValueError):
        return 0.0
    return unit * units


# ---------------------------------------------------------------------------
# Cache (content-addressed, TTL'd)
# ---------------------------------------------------------------------------


def cache_key(provider: str, endpoint: str, params: dict) -> str:
    """Stable hash of everything that identifies a call's result."""
    blob = json.dumps([provider, endpoint, params], sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


def cache_read(cache_dir: Path, key: str, ttl_s: int, now: dt.datetime) -> dict | None:
    """Cached ``output`` for ``key`` if it exists and is younger than ``ttl_s``.

    A missing, unreadable, corrupt or expired entry is a miss, never an error —
    the cache is an optimisation and must not be able to fail a call.
    """
    if ttl_s <= 0:
        return None
    entry_path = Path(cache_dir) / f"{key}.json"
    try:
        entry = json.loads(entry_path.read_text())
        cached_at = dt.datetime.fromisoformat(entry["cached_at"])
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        return None
    if (now - cached_at).total_seconds() > ttl_s:
        return None
    return entry.get("output")


def cache_write(cache_dir: Path, key: str, output, now: dt.datetime) -> None:
    """Store ``output`` under ``key``. Write failures are swallowed by design."""
    entry_path = Path(cache_dir) / f"{key}.json"
    try:
        entry_path.parent.mkdir(parents=True, exist_ok=True)
        entry_path.write_text(json.dumps(
            {"cached_at": now.isoformat(), "output": output}, ensure_ascii=False))
    except (OSError, TypeError, ValueError):
        pass


# ---------------------------------------------------------------------------
# Spend ledger
# ---------------------------------------------------------------------------


def record_spend(ledger_path: Path, envelope: dict, now: dt.datetime) -> None:
    """Append one run's real billed cost to the per-channel JSONL ledger."""
    row = {
        "at": now.isoformat(timespec="seconds"),
        "provider": envelope.get("provider"),
        "endpoint": envelope.get("endpoint"),
        "run_id": envelope.get("runId"),
        "results": envelope.get("resultCount"),
        "cost_usd": result_cost(envelope),
    }
    try:
        ledger_path = Path(ledger_path)
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        with ledger_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass


def total_spend(ledger_path: Path) -> float:
    """Sum of every cost recorded in a ledger; 0.0 if it does not exist yet."""
    total = 0.0
    try:
        lines = Path(ledger_path).read_text().splitlines()
    except OSError:
        return 0.0
    for line in lines:
        try:
            total += float(json.loads(line).get("cost_usd") or 0.0)
        except (json.JSONDecodeError, AttributeError, TypeError, ValueError):
            continue
    return total


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def call(provider: str, endpoint: str, *, query: dict | None = None,
         body: dict | None = None, path: dict | None = None,
         wait_s: int = DEFAULT_WAIT_S, cache_dir: Path | None = None,
         ttl_s: int = DEFAULT_TTL_S, ledger_path: Path | None = None,
         now: dt.datetime | None = None, runner=_subprocess_runner,
         env: dict | None = None):
    """Run one Monid endpoint and return its ``output``.

    Checks the cache first, records spend on a real (uncached) call, and raises
    :class:`MonidError` for every failure mode so callers can degrade.
    """
    if is_disabled(env):
        raise MonidError("Monid calls are disabled (MONID_DISABLED)")
    now = now or dt.datetime.now()
    params = {"query": query, "body": body, "path": path}
    key = cache_key(provider, endpoint, params)

    if cache_dir is not None:
        hit = cache_read(Path(cache_dir), key, ttl_s, now)
        if hit is not None:
            return hit

    argv = build_argv(provider, endpoint, query=query, body=body, path=path,
                      wait_s=wait_s, env=env)
    # Give the subprocess headroom over the server-side wait so a slow endpoint
    # surfaces as a Monid status error, not as an opaque local timeout.
    returncode, stdout, stderr = runner(argv, wait_s + 30)
    envelope = parse_result(returncode, stdout, stderr)

    if ledger_path is not None:
        record_spend(Path(ledger_path), envelope, now)
    output = envelope["output"]
    if cache_dir is not None:
        cache_write(Path(cache_dir), key, output, now)
    return output
