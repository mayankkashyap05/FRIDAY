"""Thread-safe Gemini credential selection and bounded request failover.

Gemini API keys are read in the legacy priority order: the configured primary,
then environment keys, then the configured list. Authentication failures are
isolated to the affected key. Quota relationships are unknown by default, so
429 responses never rotate credentials unless the operator explicitly maps keys
to independently authorized quota domains, enables that policy, and the provider
returns structured project/model quota metadata. Daily/account restrictions and
unclassified 429 responses remain shared and never switch domains.

Optional JSON fields are ``gemini_api_key_quota_domains`` (API key to exact
Google Cloud project ID) and ``gemini_allow_independent_quota_failover`` (true
only when policy permits using separately authorized projects). Project IDs are
hashed in manager state and diagnostics. A quota switch additionally requires a
standard ``google.rpc.QuotaFailure`` naming the same project and a project-scoped
limit; arbitrary quota metadata, unknown scopes, and mismatched projects stay
shared. The configuration remains an operator assertion about authorization.
The generic Google RPC schema does not establish Gemini-specific quota semantics
or guarantee that the Developer API returns these fields, so this optional path
is not provider-contract validated and must remain disabled until it is.

The module intentionally creates one short-lived SDK client per request attempt.
When google-genai exposes ``HttpRetryOptions``, it requests one transport attempt
so this module owns retries. Older SDK versions without that option may retain
their SDK-defined retry behavior.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import random
import re
import sys
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Mapping

from config.models import MODEL_FLASH, MODEL_FLASH_LITE


def get_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent


CONFIG_PATH = get_base_dir() / "config" / "api_keys.json"
STATE_PATH = get_base_dir() / "config" / "api_key_state.json"

# Compatibility name for callers/tests that use the previous quota cooldown.
RESET_COOLDOWN = 8 * 3600
DEFAULT_REQUEST_TIMEOUT_MS = 30_000
DEFAULT_TOTAL_TIMEOUT_MS = 65_000
AUTH_FAILURE_COOLDOWN = 15 * 60
RATE_LIMIT_COOLDOWN = 30
PROVIDER_COOLDOWN_BASE = 5
PROVIDER_COOLDOWN_MAX = 60
TRANSIENT_BACKOFF_BASE = 0.5
TRANSIENT_BACKOFF_MAX = 5.0
MAX_TRANSIENT_RETRIES = 1

_QUOTA_DOMAIN = "gemini:unknown-project"
_QUOTA_GATE = "gemini:unknown-relationship"
_PROVIDER_DOMAIN = "gemini:provider"
_MAX_STRUCTURED_OBJECTS = 2048
_MAX_STRUCTURED_CHILDREN = 50
_MAX_STRUCTURED_DEPTH = 8
_STRUCTURED_DATA_TRUNCATED = object()

_lock = threading.RLock()
_key_health: dict[str, "_Health"] = {}
_domain_health: dict[str, "_Health"] = {}
_loaded_state_path: Path | None = None
_pos = 0


@dataclass(frozen=True)
class _CircuitToken:
    """Opaque generation captured for one circuit at lease selection time."""

    name: str = field(repr=False)
    generation: int
    probe: bool = False


@dataclass(frozen=True)
class ApiKeyLease:
    """A selected key plus opaque generations for race-safe health updates."""

    key: str = field(repr=False)
    fingerprint: str = field(repr=False)
    generation: int = 0
    quota_generation: int = 0
    provider_generation: int = 0
    key_probe: bool = False
    quota_probe: bool = False
    provider_probe: bool = False
    quota_domain: str = field(default=_QUOTA_DOMAIN, repr=False)
    quota_model_scope: str | None = field(default=None, repr=False)
    quota_gate_model_scope: str | None = field(default=None, repr=False)
    provider_model_scope: str | None = field(default=None, repr=False)
    model: str | None = field(default=None, repr=False)
    allow_quota_failover: bool = False
    circuits: tuple[_CircuitToken, ...] = field(default=(), repr=False)


@dataclass(frozen=True)
class FailureInfo:
    """Sanitized, structured failure details; never retains the provider error."""

    category: str
    status_code: int | None = None
    provider_status: str | None = None
    provider_reason: str | None = None
    retry_after_s: float | None = None
    retry_at: float | None = None
    retryable: bool = False
    credential_specific: bool = False
    quota_scope: str = "unknown"  # unknown | project | model | daily
    quota_project_scope: str | None = field(default=None, repr=False)
    quota_model: str | None = field(default=None, repr=False)

    @property
    def summary(self) -> str:
        parts = [self.category.replace("_", " ")]
        if self.status_code is not None:
            parts.append(f"HTTP {self.status_code}")
        if self.provider_reason:
            parts.append(self.provider_reason.lower().replace("_", " "))
        return "Gemini request failed (" + ", ".join(parts) + ")."


class GeminiRequestError(RuntimeError):
    """Safe replacement for provider exceptions that might contain secrets."""

    def __init__(
        self,
        category: str,
        *,
        status_code: int | None = None,
        provider_status: str | None = None,
        provider_reason: str | None = None,
        retry_at: float | None = None,
        retry_after_s: float | None = None,
    ) -> None:
        self.category = category
        self.status_code = status_code
        self.provider_status = provider_status
        self.provider_reason = provider_reason
        self.retry_at = retry_at
        self.retry_after = retry_after_s
        super().__init__(FailureInfo(
            category=category,
            status_code=status_code,
            provider_status=provider_status,
            provider_reason=provider_reason,
        ).summary)


class FailoverUnavailableError(GeminiRequestError):
    """No key or shared quota domain is currently eligible for a request."""

    def __init__(self, *, retry_at: float | None = None, retry_after_s: float | None = None):
        super().__init__(
            "credentials_unavailable",
            retry_at=retry_at,
            retry_after_s=retry_after_s,
        )
        self.args = ("Gemini credentials or the shared quota domain are temporarily unavailable.",)


@dataclass(frozen=True)
class _AttemptResult:
    response: Any = None
    failure: FailureInfo | None = None


@dataclass
class _Health:
    mode: str = "healthy"  # healthy | cooldown | half_open
    reason: str = ""
    until_monotonic: float = 0.0
    until_wall: float = 0.0
    failures: int = 0
    generation: int = 0
    probe_in_flight: bool = False
    probe_owner_fingerprint: str | None = None
    probe_owner_quota_scope: str | None = None


def _monotonic() -> float:
    return time.monotonic()


def _wall_time() -> float:
    return time.time()


def _sleep(seconds: float) -> None:
    if seconds > 0:
        time.sleep(seconds)


async def _async_sleep(seconds: float) -> None:
    if seconds > 0:
        await asyncio.sleep(seconds)


def _uniform(low: float, high: float) -> float:
    return random.uniform(low, high)


def _hash(key: str) -> str:
    # This value is used only as an opaque local state key, never as an ID in logs.
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]


def _scope_hash(*parts: str) -> str:
    material = "\0".join(parts).encode("utf-8")
    return hashlib.sha256(material).hexdigest()[:16]


def _quota_project_scope(project_id: str) -> str:
    # Keep the original hash namespace for schema-v2 cooldown compatibility.
    return f"gemini:quota-project:{_scope_hash('domain', project_id)}"


def _model_quota_scope(domain_scope: str, model: str | None) -> str | None:
    if not model:
        return None
    return f"gemini:quota-model:{_scope_hash(domain_scope, model)}"


def _ambiguous_model_quota_scope(model: str | None) -> str | None:
    if not model:
        return None
    return f"gemini:quota-ambiguous-model:{_scope_hash(model)}"


def _provider_model_scope(model: str | None) -> str | None:
    if not model:
        return None
    return f"gemini:provider-model:{_scope_hash(model)}"


def _valid_domain_state_key(name: Any) -> bool:
    return isinstance(name, str) and (
        name in {_QUOTA_DOMAIN, _QUOTA_GATE, _PROVIDER_DOMAIN}
        or re.fullmatch(
            r"gemini:(?:quota-project|quota-model|quota-ambiguous-model|provider-model):[0-9a-f]{16}",
            name,
        ) is not None
    )


def _reset_runtime_state() -> None:
    """Reset in-memory state for deterministic tests and explicit reinitialization."""
    global _loaded_state_path, _pos
    with _lock:
        _key_health.clear()
        _domain_health.clear()
        _loaded_state_path = None
        _pos = 0


def _restore_health(
    value: Any,
    now_wall: float,
    now_mono: float,
    *,
    preserve_expired: bool = False,
) -> _Health | None:
    if not isinstance(value, dict):
        return None
    try:
        until_wall = float(value.get("until", 0.0))
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(until_wall) or (until_wall <= now_wall and not preserve_expired):
        return None
    remaining = max(0.0, until_wall - now_wall)
    try:
        failures = max(0, int(value.get("failures", 0)))
        generation = max(0, int(value.get("generation", 0)))
    except (TypeError, ValueError, OverflowError):
        failures, generation = 0, 0
    owner_fingerprint = value.get("probe_owner_fingerprint")
    owner_quota_scope = value.get("probe_owner_quota_scope")
    if (not isinstance(owner_fingerprint, str)
            or re.fullmatch(r"[0-9a-f]{16}", owner_fingerprint) is None
            or not _valid_domain_state_key(owner_quota_scope)):
        owner_fingerprint = owner_quota_scope = None
    return _Health(
        mode="cooldown",
        reason=str(value.get("reason", "cooldown"))[:40],
        until_monotonic=now_mono + remaining,
        until_wall=until_wall,
        failures=failures,
        generation=generation,
        probe_owner_fingerprint=owner_fingerprint,
        probe_owner_quota_scope=owner_quota_scope,
    )


def _load_state_locked() -> None:
    """Load sanitized, hash-keyed health state once per configured state path."""
    global _loaded_state_path
    path = Path(STATE_PATH)
    if _loaded_state_path == path:
        return

    _key_health.clear()
    _domain_health.clear()
    _loaded_state_path = path
    now_wall, now_mono = _wall_time(), _monotonic()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return
    if not isinstance(data, dict):
        return

    if isinstance(data.get("keys"), dict) or isinstance(data.get("domains"), dict):
        stored_keys = data.get("keys", {})
        stored_domains = data.get("domains", {})
        if isinstance(stored_keys, dict):
            for fingerprint, value in stored_keys.items():
                if isinstance(fingerprint, str) and re.fullmatch(r"[0-9a-f]{16}", fingerprint):
                    restored = _restore_health(value, now_wall, now_mono)
                    if restored is not None:
                        _key_health[fingerprint] = restored
        if isinstance(stored_domains, dict):
            for name, value in stored_domains.items():
                if not _valid_domain_state_key(name):
                    continue
                restored = _restore_health(
                    value,
                    now_wall,
                    now_mono,
                    preserve_expired=(
                        name in {_QUOTA_GATE, _QUOTA_DOMAIN}
                        or name.startswith("gemini:quota-ambiguous-model:")
                    ),
                )
                if restored is not None:
                    _domain_health[name] = restored
        try:
            schema = int(data.get("schema", 0))
        except (TypeError, ValueError, OverflowError):
            schema = 0
        # Previous manager state treated the old quota key as a global gate.
        # Preserve that behavior during migration rather than silently enabling
        # cross-project selection after an upgrade.
        if schema < 2 and _QUOTA_DOMAIN in _domain_health:
            _domain_health[_QUOTA_GATE] = replace(_domain_health[_QUOTA_DOMAIN])
        return

    # Older FRIDAY state files stored only {key_hash: {"until": unix_time}}.
    # Those entries were created by 429 handling, so migrate conservatively to
    # one global quota gate rather than allowing other credentials to bypass it.
    legacy_until = 0.0
    for fingerprint, value in data.items():
        if not isinstance(fingerprint, str) or not re.fullmatch(r"[0-9a-f]{16}", fingerprint):
            continue
        if not isinstance(value, dict):
            continue
        try:
            legacy_until = max(legacy_until, float(value.get("until", 0.0)))
        except (TypeError, ValueError, OverflowError):
            continue
    if math.isfinite(legacy_until) and legacy_until > now_wall:
        restored = _restore_health({"until": legacy_until, "reason": "legacy_quota"}, now_wall, now_mono)
        if restored is not None:
            _domain_health[_QUOTA_GATE] = restored


def _save_state_locked() -> None:
    path = Path(STATE_PATH)
    data: dict[str, Any] = {"schema": 2, "keys": {}, "domains": {}}
    for fingerprint, health in _key_health.items():
        if health.mode != "healthy" and health.until_wall > 0:
            data["keys"][fingerprint] = {
                "mode": "cooldown",
                "reason": health.reason,
                "until": health.until_wall,
                "failures": health.failures,
                "generation": health.generation,
            }
    for name, health in _domain_health.items():
        if health.mode != "healthy" and health.until_wall > 0:
            data["domains"][name] = {
                "mode": "cooldown",
                "reason": health.reason,
                "until": health.until_wall,
                "failures": health.failures,
                "generation": health.generation,
            }
            if health.probe_owner_fingerprint and health.probe_owner_quota_scope:
                data["domains"][name]["probe_owner_fingerprint"] = health.probe_owner_fingerprint
                data["domains"][name]["probe_owner_quota_scope"] = health.probe_owner_quota_scope
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, path)
    except Exception:
        # Failover remains available in memory if local state is unwritable.
        pass


def _read_key_configuration() -> tuple[list[str], dict[str, str], bool]:
    """Read legacy keys plus optional, explicit quota-domain relationships.

    Domain values are exact Google Cloud project IDs used only to compare with
    structured quota-error metadata; only their hashes are stored. Unmapped keys
    remain in one unknown scope.
    """
    keys: list[str] = []
    env_key = os.environ.get("FRIDAY_GEMINI_API_KEY", "").strip()
    env_keys = os.environ.get("FRIDAY_GEMINI_API_KEYS", "").strip()
    if env_key:
        keys.append(env_key)
    if env_keys:
        keys.extend(part.strip() for part in env_keys.split(",") if part.strip())

    try:
        cfg = json.loads(Path(CONFIG_PATH).read_text(encoding="utf-8"))
    except Exception:
        cfg = {}
    if not isinstance(cfg, dict):
        cfg = {}
    configured_list = cfg.get("gemini_api_keys")
    if isinstance(configured_list, list):
        keys.extend(value.strip() for value in configured_list
                    if isinstance(value, str) and value.strip())
    primary = cfg.get("gemini_api_key")
    if isinstance(primary, str) and primary.strip():
        keys.insert(0, primary.strip())

    ordered: list[str] = []
    seen: set[str] = set()
    for key in keys:
        normalized = key.strip()
        if normalized and normalized not in seen:
            seen.add(normalized)
            ordered.append(normalized)

    raw_domains = cfg.get("gemini_api_key_quota_domains")
    quota_domains: dict[str, str] = {}
    if isinstance(raw_domains, dict):
        for raw_key, raw_label in raw_domains.items():
            if not isinstance(raw_key, str) or not isinstance(raw_label, str):
                continue
            normalized_key = raw_key.strip()
            project_id = raw_label.strip()
            if (normalized_key in seen and project_id and len(project_id) <= 128
                    and "\n" not in project_id and "\r" not in project_id):
                quota_domains[normalized_key] = _quota_project_scope(project_id)

    allow_independent = cfg.get("gemini_allow_independent_quota_failover") is True
    return ordered, quota_domains, allow_independent


def get_all_keys() -> list[str]:
    """Read and de-duplicate the supported environment and JSON formats."""
    return _read_key_configuration()[0]


def _earliest_retry_locked(now_mono: float) -> float | None:
    retry_times = [health.until_wall for health in _key_health.values()
                   if health.mode == "cooldown" and health.until_monotonic > now_mono]
    retry_times.extend(health.until_wall for health in _domain_health.values()
                       if health.mode == "cooldown" and health.until_monotonic > now_mono)
    if any(health.probe_in_flight for health in _key_health.values()) or any(
        health.probe_in_flight for health in _domain_health.values()
    ):
        retry_times.append(_wall_time() + 1.0)
    return min(retry_times) if retry_times else None


def _unavailable_locked(now_mono: float) -> FailoverUnavailableError:
    retry_at = _earliest_retry_locked(now_mono)
    retry_after = max(0.0, retry_at - _wall_time()) if retry_at is not None else None
    return FailoverUnavailableError(retry_at=retry_at, retry_after_s=retry_after)


def _circuit_status_locked(name: str, now_mono: float):
    health = _domain_health.setdefault(name, _Health())
    recovering = (
        health.mode == "cooldown" and health.until_monotonic <= now_mono
    ) or (health.mode == "half_open" and not health.probe_in_flight)
    blocked = (
        health.mode == "cooldown" and not recovering
    ) or (health.mode == "half_open" and health.probe_in_flight)
    return health, recovering, blocked


def _key_status_locked(health: _Health, now_mono: float):
    recovering = (
        health.mode == "cooldown" and health.until_monotonic <= now_mono
    ) or (health.mode == "half_open" and not health.probe_in_flight)
    blocked = (
        health.mode == "cooldown" and not recovering
    ) or (health.mode == "half_open" and health.probe_in_flight)
    return recovering, blocked


def _select_key(
    keys: list[str],
    *,
    quota_domains: Mapping[str, str] | None = None,
    allow_quota_failover: bool = False,
    model: str | None = None,
    exclude: set[str] | None = None,
    rotate: bool = False,
    reserve_probe: bool = True,
) -> ApiKeyLease:
    global _pos
    if not keys:
        raise KeyError("No Gemini API keys configured — add one in config/api_keys.json")
    excluded = exclude or set()
    quota_domains = quota_domains or {}
    model = model.strip() if isinstance(model, str) and model.strip() else None
    now_mono = _monotonic()
    now_wall = _wall_time()

    with _lock:
        _load_state_locked()
        fingerprints = {_hash(key) for key in keys}
        stale = [fingerprint for fingerprint in _key_health if fingerprint not in fingerprints]
        for fingerprint in stale:
            _key_health.pop(fingerprint, None)
        if stale:
            _save_state_locked()

        ordered = list(keys)
        if rotate:
            start = _pos % len(ordered)
            ordered = ordered[start:] + ordered[:start]

        global_scopes = [_QUOTA_GATE, _PROVIDER_DOMAIN]
        global_quota_model_scope = _ambiguous_model_quota_scope(model)
        provider_model_scope = _provider_model_scope(model)
        if global_quota_model_scope:
            global_scopes.append(global_quota_model_scope)
        if provider_model_scope:
            global_scopes.append(provider_model_scope)

        global_recovering: set[str] = set()
        global_quota_recovering: set[str] = set()
        global_blockers: list[_Health] = []
        for name in global_scopes:
            health, recovering, blocked = _circuit_status_locked(name, now_mono)
            if blocked:
                global_blockers.append(health)
            elif recovering:
                if name == _QUOTA_GATE or name == global_quota_model_scope:
                    global_quota_recovering.add(name)
                else:
                    global_recovering.add(name)
        if global_blockers:
            retry_at = max(
                health.until_wall if health.mode == "cooldown" else now_wall + 1.0
                for health in global_blockers
            )
            raise FailoverUnavailableError(
                retry_at=retry_at,
                retry_after_s=max(0.0, retry_at - now_wall),
            )

        # Evaluate each credential with its own project and optional model quota
        # circuit. Explicitly independent projects remain eligible when another
        # known project is cooling; unmapped credentials remain in one shared
        # unknown group and are not treated as independent.
        candidates = []
        candidate_retry_at: list[float] = []
        for key in ordered:
            fingerprint = _hash(key)
            if fingerprint in excluded:
                continue
            key_health = _key_health.setdefault(fingerprint, _Health())
            key_recovering, key_blocked = _key_status_locked(key_health, now_mono)
            blockers: list[_Health] = [key_health] if key_blocked else []
            recovering_scopes: set[str] = set()
            if key_recovering:
                recovering_scopes.add(f"key:{fingerprint}")

            quota_scope = quota_domains.get(key, _QUOTA_DOMAIN)
            quota_model_scope = _model_quota_scope(quota_scope, model)
            quota_owner_mismatch = False
            for name in (quota_scope, quota_model_scope):
                if not name:
                    continue
                health, recovering, blocked = _circuit_status_locked(name, now_mono)
                if blocked:
                    blockers.append(health)
                elif recovering:
                    recovering_scopes.add(name)

            # A global/shared quota gate can only be probed by the exact
            # credential and configured quota scope that opened it. Success on
            # another project must never clear an unknown/shared restriction.
            for name in global_quota_recovering:
                health = _domain_health[name]
                if (health.probe_owner_fingerprint == fingerprint
                        and health.probe_owner_quota_scope == quota_scope):
                    recovering_scopes.add(name)
                else:
                    quota_owner_mismatch = True

            if blockers:
                retry_times = [
                    health.until_wall if health.mode == "cooldown" else now_wall + 1.0
                    for health in blockers
                ]
                if quota_owner_mismatch:
                    retry_times.append(now_wall + 1.0)
                candidate_retry_at.append(max(retry_times))
                continue
            if quota_owner_mismatch:
                candidate_retry_at.append(now_wall + 1.0)
                continue
            candidates.append((
                key, fingerprint, key_health, key_recovering,
                quota_scope, quota_model_scope, recovering_scopes,
            ))

        if not candidates:
            retry_at = min(candidate_retry_at) if candidate_retry_at else None
            if retry_at is None:
                error = _unavailable_locked(now_mono)
                retry_at = error.retry_at
            raise FailoverUnavailableError(
                retry_at=retry_at,
                retry_after_s=max(0.0, retry_at - now_wall) if retry_at is not None else None,
            )

        key, fingerprint, key_health, key_recovering, quota_scope, quota_model_scope, recovering_scopes = candidates[0]
        quota_names = {quota_scope}
        if quota_model_scope:
            quota_names.add(quota_model_scope)
        mirror_scope = (
            _model_quota_scope(_QUOTA_DOMAIN, model)
            if quota_model_scope else _QUOTA_DOMAIN
        )
        used_scopes = list(dict.fromkeys(
            global_scopes + list(quota_names) + [mirror_scope]
        ))
        probe_names: set[str] = set()

        for name in global_recovering:
            health = _domain_health[name]
            if reserve_probe:
                health.mode = "half_open"
                health.probe_in_flight = True
                probe_names.add(name)
            else:
                _clear_health_locked(health)
        for name in recovering_scopes:
            if name.startswith("key:"):
                health = key_health
                if reserve_probe:
                    health.mode = "half_open"
                    health.probe_in_flight = True
                else:
                    _clear_health_locked(health)
                continue
            health = _domain_health[name]
            if reserve_probe:
                health.mode = "half_open"
                health.probe_in_flight = True
                probe_names.add(name)
            elif not (
                name in {_QUOTA_GATE, _QUOTA_DOMAIN}
                or name.startswith("gemini:quota-")
            ):
                # Legacy next_key() cannot return a lease for a success/failure
                # update, so it may not clear a quota circuit just by selecting.
                _clear_health_locked(health)

        circuits = tuple(
            _CircuitToken(
                name=name,
                generation=_domain_health.setdefault(name, _Health()).generation,
                probe=name in probe_names,
            )
            for name in used_scopes
        )
        key_probe = key_recovering and reserve_probe
        if rotate:
            _pos = (_pos + 1) % len(keys)
        if probe_names or key_recovering or global_recovering:
            _save_state_locked()
        return ApiKeyLease(
            key=key,
            fingerprint=fingerprint,
            generation=key_health.generation,
            quota_generation=_domain_health[quota_scope].generation,
            provider_generation=_domain_health[_PROVIDER_DOMAIN].generation,
            key_probe=key_probe,
            quota_probe=any(
                name in probe_names
                for name in (quota_names | {_QUOTA_GATE} | ({global_quota_model_scope} if global_quota_model_scope else set()))
            ),
            provider_probe=(
                _PROVIDER_DOMAIN in probe_names
                or bool(provider_model_scope and provider_model_scope in probe_names)
            ),
            quota_domain=quota_scope,
            quota_model_scope=quota_model_scope,
            quota_gate_model_scope=global_quota_model_scope,
            provider_model_scope=provider_model_scope,
            model=model,
            allow_quota_failover=allow_quota_failover,
            circuits=circuits,
        )


def acquire_key(*, model: str | None = None) -> ApiKeyLease:
    """Select the highest-priority eligible key with one recovery probe."""
    keys, quota_domains, allow_failover = _read_key_configuration()
    return _select_key(
        keys,
        quota_domains=quota_domains,
        allow_quota_failover=allow_failover,
        model=model,
    )


def next_key() -> str:
    """Return the next eligible key, preserving the legacy round-robin helper."""
    keys, quota_domains, allow_failover = _read_key_configuration()
    return _select_key(
        keys,
        quota_domains=quota_domains,
        allow_quota_failover=allow_failover,
        rotate=True,
        reserve_probe=False,
    ).key


def _mark_cooldown_locked(health: _Health, *, reason: str, delay: float) -> float:
    now_mono, now_wall = _monotonic(), _wall_time()
    delay = max(0.0, float(delay))
    until_mono, until_wall = now_mono + delay, now_wall + delay
    if health.mode == "cooldown" and health.until_monotonic > until_mono:
        until_mono, until_wall = health.until_monotonic, health.until_wall
    health.mode = "cooldown"
    health.reason = reason
    health.until_monotonic = until_mono
    health.until_wall = until_wall
    health.failures += 1
    health.generation += 1
    health.probe_in_flight = False
    return until_wall


def mark_exhausted(key: str, cooldown: float = RESET_COOLDOWN) -> None:
    """Compatibility helper for explicitly cooling one credential by opaque hash."""
    if not key:
        return
    try:
        delay = max(0.0, float(cooldown))
    except (TypeError, ValueError, OverflowError):
        delay = RESET_COOLDOWN
    with _lock:
        _load_state_locked()
        health = _key_health.setdefault(_hash(key), _Health())
        _mark_cooldown_locked(health, reason="manual_cooldown", delay=delay)
        _save_state_locked()


def _structured_objects(error: BaseException) -> list[Any]:
    objects: list[Any] = []
    stack: list[tuple[Any, int]] = []
    for attr in ("response_json", "details", "error"):
        value = getattr(error, attr, None)
        if isinstance(value, (dict, list, tuple)):
            stack.append((value, 0))
    seen: set[int] = set()
    while stack:
        if len(objects) >= _MAX_STRUCTURED_OBJECTS:
            objects.append(_STRUCTURED_DATA_TRUNCATED)
            break
        value, depth = stack.pop()
        if id(value) in seen:
            continue
        seen.add(id(value))
        if depth > _MAX_STRUCTURED_DEPTH:
            objects.append(_STRUCTURED_DATA_TRUNCATED)
            continue
        objects.append(value)
        children: list[tuple[Any, int]] = []
        if isinstance(value, Mapping):
            iterator = iter(value.values())
            for index, child in enumerate(iterator):
                if index >= _MAX_STRUCTURED_CHILDREN:
                    objects.append(_STRUCTURED_DATA_TRUNCATED)
                    break
                if isinstance(child, (dict, list, tuple)):
                    children.append((child, depth + 1))
        elif isinstance(value, (list, tuple)):
            for index, child in enumerate(value):
                if index >= _MAX_STRUCTURED_CHILDREN:
                    objects.append(_STRUCTURED_DATA_TRUNCATED)
                    break
                if isinstance(child, (dict, list, tuple)):
                    children.append((child, depth + 1))
        stack.extend(children)
    return objects


_SAFE_REASONS = frozenset({
    "API_KEY_INVALID", "API_KEY_EXPIRED", "API_KEY_REVOKED", "API_KEY_SERVICE_BLOCKED",
    "API_KEY_IP_ADDRESS_BLOCKED", "API_KEY_HTTP_REFERRER_BLOCKED", "UNAUTHENTICATED",
    "AUTHENTICATION", "AUTHENTICATION_ERROR", "PERMISSION_DENIED", "SERVICE_DISABLED",
    "CONSUMER_INVALID", "RESOURCE_EXHAUSTED", "RATE_LIMIT_EXCEEDED", "QUOTA_EXCEEDED",
    "DAILY_QUOTA_EXCEEDED", "REQUESTS_PER_DAY_EXCEEDED", "TOKENS_PER_DAY_EXCEEDED",
    "BILLING_DISABLED", "PAYMENT_REQUIRED", "FAILED_PRECONDITION", "INVALID_ARGUMENT",
    "INVALID_REQUEST", "MODEL_NOT_FOUND", "NOT_FOUND", "UNAVAILABLE", "INTERNAL",
    "DEADLINE_EXCEEDED", "SAFETY", "CONTENT_BLOCKED", "PROHIBITED_CONTENT",
    "RECITATION", "CANCELLED", "CANCELED", "ABORTED", "TOO_MANY_REQUESTS",
    "MODEL_OVERLOADED", "MODEL_CAPACITY_EXHAUSTED", "BILLING_DISABLED",
})
_KEY_FAILURE_REASONS = frozenset({
    "API_KEY_INVALID", "API_KEY_EXPIRED", "API_KEY_REVOKED",
})
_QUOTA_FAILURE_REASONS = frozenset({
    "RESOURCE_EXHAUSTED", "RATE_LIMIT_EXCEEDED", "QUOTA_EXCEEDED",
    "DAILY_QUOTA_EXCEEDED", "REQUESTS_PER_DAY_EXCEEDED", "TOKENS_PER_DAY_EXCEEDED",
    "TOO_MANY_REQUESTS",
})
_POLICY_RESTRICTION_REASONS = frozenset({
    "PERMISSION_DENIED", "SERVICE_DISABLED", "CONSUMER_INVALID", "FAILED_PRECONDITION",
    "API_KEY_SERVICE_BLOCKED", "API_KEY_IP_ADDRESS_BLOCKED", "API_KEY_HTTP_REFERRER_BLOCKED",
    "BILLING_DISABLED", "PAYMENT_REQUIRED",
})


def _normalize_reason(value: Any) -> str | None:
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        return None
    normalized = re.sub(r"[^A-Z0-9_]+", "_", str(value).strip().upper()).strip("_")
    return normalized if normalized in _SAFE_REASONS else None


def _status_code(error: BaseException) -> int | None:
    for attr in ("status_code", "code", "status"):
        value = getattr(error, attr, None)
        if isinstance(value, bool):
            continue
        if isinstance(value, int) and 100 <= value <= 599:
            return value
        if isinstance(value, str):
            match = re.search(r"\b([1-5][0-9]{2})\b", value)
            if match:
                return int(match.group(1))
    return None


def _provider_status(error: BaseException, objects: list[Any]) -> str | None:
    candidates = [getattr(error, "status", None)]
    for value in objects:
        if isinstance(value, Mapping):
            candidates.extend(value.get(name) for name in ("status", "code"))
    for value in candidates:
        if isinstance(value, str):
            normalized = re.sub(r"[^A-Z0-9_]+", "_", value.strip().upper()).strip("_")
            if normalized in _SAFE_REASONS:
                return normalized
    return None


def _provider_reason(objects: list[Any]) -> str | None:
    for value in objects:
        if not isinstance(value, Mapping):
            continue
        for name in ("reason", "error_code", "errorCode"):
            reason = _normalize_reason(value.get(name))
            if reason:
                return reason
    return None


def _retry_delay_value(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            result = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return result if math.isfinite(result) and result >= 0 else None
    if isinstance(value, Mapping):
        seconds = value.get("seconds", 0)
        nanos = value.get("nanos", 0)
        try:
            result = float(seconds) + float(nanos) / 1_000_000_000
        except (TypeError, ValueError, OverflowError):
            return None
        return result if math.isfinite(result) and result >= 0 else None
    if not isinstance(value, str):
        return None
    raw = value.strip()
    match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)\s*(s|sec|seconds?|ms|milliseconds?)?", raw, re.IGNORECASE)
    if not match:
        return None
    amount = float(match.group(1))
    unit = (match.group(2) or "s").lower()
    delay = amount / 1000 if unit in {"ms", "millisecond", "milliseconds"} else amount
    return delay if math.isfinite(delay) and delay >= 0 else None


def _retry_after(error: BaseException, objects: list[Any]) -> float | None:
    candidates: list[Any] = []
    for attr in ("retry_after", "retry_after_seconds", "retryAfter"):
        value = getattr(error, attr, None)
        if value is not None:
            candidates.append(value)
    for attr in ("headers",):
        headers = getattr(error, attr, None)
        if isinstance(headers, Mapping):
            for name, value in headers.items():
                if str(name).lower() == "retry-after":
                    candidates.append(value)
    response = getattr(error, "response", None)
    headers = getattr(response, "headers", None)
    if isinstance(headers, Mapping):
        for name, value in headers.items():
            if str(name).lower() == "retry-after":
                candidates.append(value)
    for value in candidates:
        delay = _retry_delay_value(value)
        if delay is not None:
            return delay
        if isinstance(value, str):
            try:
                deadline = parsedate_to_datetime(value)
                if deadline.tzinfo is None:
                    deadline = deadline.replace(tzinfo=timezone.utc)
                delay = (deadline.timestamp() - _wall_time())
                return max(0.0, delay) if math.isfinite(delay) else None
            except (TypeError, ValueError, OverflowError, OSError):
                pass
    # Google RPC retry metadata uses RetryInfo.retryDelay (for example "2.5s").
    for value in objects:
        if not isinstance(value, Mapping):
            continue
        for name in ("retryDelay", "retry_delay", "retryAfter", "retry_after"):
            if name in value:
                delay = _retry_delay_value(value[name])
                if delay is not None:
                    return delay
    return None


def _quota_tokens(value: str) -> tuple[str, ...]:
    """Tokenize a provider quota ID without inferring from arbitrary prose."""
    value = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", value)
    return tuple(re.findall(r"[a-z0-9]+", value.lower()))


def _has_token_pair(tokens: tuple[str, ...], first: str, second: str) -> bool:
    return any(tokens[index:index + 2] == (first, second)
               for index in range(max(0, len(tokens) - 1)))


def _consistent_quota_alias(value: Mapping[str, Any], primary: str, alternate: str):
    if primary in value and alternate in value and value[primary] != value[alternate]:
        return False, None
    return True, value.get(primary, value.get(alternate))


def _quota_metadata(
    objects: list[Any],
) -> tuple[bool, str, str | None, str | None]:
    """Read only typed Google RPC quota violations with explicit project scope.

    ``QuotaFailure`` fields describe the subject, quota limit, metric, and any
    dimensions. A bare ``quotaMetric``/``quotaLimit`` string is not enough to
    infer whether keys share a project or whether the limit is model-specific.
    The generic Google RPC schema defines these fields but does not guarantee
    that every Gemini Developer API response includes them; absent or differently
    shaped provider metadata remains unknown and fails closed. See
    ``googleapis/googleapis/google/rpc/error_details.proto``.
    """
    quota_failures = [
        value for value in objects
        if isinstance(value, Mapping)
        and value.get("@type") == "type.googleapis.com/google.rpc.QuotaFailure"
    ]
    if not quota_failures:
        return False, "unknown", None, None
    if any(value is _STRUCTURED_DATA_TRUNCATED for value in objects):
        return True, "unknown", None, None

    parsed: list[tuple[str, str | None, str | None]] = []
    for quota_failure in quota_failures:
        violations = quota_failure.get("violations")
        if not isinstance(violations, (list, tuple)):
            parsed.append(("unknown", None, None))
            continue
        if not violations or len(violations) > _MAX_STRUCTURED_CHILDREN:
            # A bounded parser must not ignore trailing violations; one could
            # describe a shared, daily, or otherwise non-failover quota.
            parsed.append(("unknown", None, None))
            continue
        for violation in violations:
            if not isinstance(violation, Mapping):
                parsed.append(("unknown", None, None))
                continue
            description = violation.get("description")
            if isinstance(description, str) and any(token in description.lower() for token in (
                "daily quota", "daily limit", "quota per day", "requests per day", "tokens per day",
            )):
                parsed.append(("daily", None, None))
                continue
            subject = violation.get("subject")
            metric_consistent, quota_metric = _consistent_quota_alias(
                violation, "quotaMetric", "quota_metric",
            )
            id_consistent, quota_id = _consistent_quota_alias(
                violation, "quotaId", "quota_id",
            )
            if (not metric_consistent or not id_consistent
                    or not isinstance(subject, str) or not isinstance(quota_metric, str)
                    or not quota_metric.strip() or not isinstance(quota_id, str)
                    or not quota_id.strip()):
                parsed.append(("unknown", None, None))
                continue

            project_match = re.fullmatch(r"project:([a-z0-9][a-z0-9-]{0,127})", subject.strip())
            if project_match is None:
                parsed.append(("unknown", None, None))
                continue
            project_scope = _quota_project_scope(project_match.group(1))
            tokens = _quota_tokens(quota_id)
            if "daily" in tokens or _has_token_pair(tokens, "per", "day"):
                parsed.append(("daily", None, None))
                continue

            project_limited = _has_token_pair(tokens, "per", "project")
            dimensions_consistent, dimensions = _consistent_quota_alias(
                violation, "quotaDimensions", "quota_dimensions",
            )
            dimensions_present = (
                "quotaDimensions" in violation or "quota_dimensions" in violation
            )
            model_dimension = None
            invalid_dimensions = not dimensions_consistent
            model_dimension_present = False
            if dimensions_present and not isinstance(dimensions, Mapping):
                invalid_dimensions = True
            if isinstance(dimensions, Mapping):
                for name, value in dimensions.items():
                    if (not isinstance(name, str) or not name.strip()
                            or not isinstance(value, str) or not value.strip()):
                        invalid_dimensions = True
                        break
                    if name.strip().lower() == "model":
                        if model_dimension_present:
                            invalid_dimensions = True
                            break
                        model_dimension_present = True
                        model_dimension = value.strip()
            if invalid_dimensions:
                parsed.append(("unknown", None, None))
                continue
            model_limited = _has_token_pair(tokens, "per", "model") or model_dimension_present
            if not project_limited:
                parsed.append(("unknown", None, None))
            elif model_limited:
                parsed.append(("model", project_scope, model_dimension))
            else:
                parsed.append(("project", project_scope, None))

    # Multiple violations are only actionable when every explicit limit
    # identifies the same project and the same scope. Mixed/unknown dimensions
    # remain global so one quota cannot be bypassed by another credential.
    if any(scope == "daily" for scope, _project, _model in parsed):
        return True, "daily", None, None
    if not parsed or any(scope not in {"project", "model"} for scope, _project, _model in parsed):
        return True, "unknown", None, None
    scopes = {(scope, project, model) for scope, project, model in parsed}
    if len(scopes) != 1:
        return True, "unknown", None, None
    scope, project_scope, model = next(iter(scopes))
    return True, scope, project_scope, model


def _quota_failure_descriptions(objects: list[Any]) -> tuple[str, ...]:
    descriptions: list[str] = []
    for value in objects:
        if (not isinstance(value, Mapping)
                or value.get("@type") != "type.googleapis.com/google.rpc.QuotaFailure"):
            continue
        violations = value.get("violations")
        if not isinstance(violations, (list, tuple)):
            continue
        for violation in violations[:50]:
            if isinstance(violation, Mapping):
                description = violation.get("description")
                if isinstance(description, str):
                    descriptions.append(description.lower())
    return tuple(descriptions)


def _is_daily_quota(error: BaseException, objects: list[Any], reason: str | None) -> bool:
    if reason in {"DAILY_QUOTA_EXCEEDED", "REQUESTS_PER_DAY_EXCEEDED", "TOKENS_PER_DAY_EXCEEDED"}:
        return True
    _, structured_scope, _, _ = _quota_metadata(objects)
    if structured_scope == "daily":
        return True
    # Message text is a fallback only; it is never included in diagnostics.
    message = str(error).lower()
    if any(token in message for token in ("daily quota", "quota per day", "requests per day", "tokens per day")):
        return True
    return re.search(r"\b(?:rpd|tpd)\b", message) is not None


def _classify_one(error: BaseException) -> FailureInfo:
    objects = _structured_objects(error)
    code = _status_code(error)
    provider_status = _provider_status(error, objects)
    reason = _provider_reason(objects) or (provider_status if provider_status in _SAFE_REASONS else None)
    retry_after = _retry_after(error, objects)
    key_reason = reason in _KEY_FAILURE_REASONS

    fallback_message = str(error).lower()
    policy_message = " ".join((fallback_message, *_quota_failure_descriptions(objects)))
    fallback_key_failure = any(token in fallback_message for token in (
        "api key not valid", "invalid api key", "api_key_invalid",
    ))
    if code == 402 or reason in {"BILLING_DISABLED", "PAYMENT_REQUIRED"}:
        return FailureInfo("billing", code, provider_status, reason, retryable=False)
    if reason in {"SAFETY", "CONTENT_BLOCKED", "PROHIBITED_CONTENT", "RECITATION"}:
        return FailureInfo("safety_rejection", code, provider_status, reason, retryable=False)
    if reason in _POLICY_RESTRICTION_REASONS:
        # Explicit API-key/service/IP/referrer restrictions must not be bypassed
        # by switching credentials, regardless of the HTTP status code.
        return FailureInfo("project_permission", code, provider_status, reason, retryable=False)
    if any(token in policy_message for token in (
        "billing disabled", "billing account", "payment required", "prepay credit",
    )):
        return FailureInfo("billing", code, provider_status, reason, retryable=False)
    if any(token in policy_message for token in (
        "permission denied", "service disabled", "service not enabled", "project restricted",
        "account restricted", "account suspended", "account disabled", "consumer invalid",
        "failed precondition", "terms of service",
    )):
        return FailureInfo("project_permission", code, provider_status, reason, retryable=False)
    if any(token in policy_message for token in (
        "safety", "content blocked", "prohibited content", "recitation",
    )):
        return FailureInfo("safety_rejection", code, provider_status, reason, retryable=False)
    if (reason in {"UNAUTHENTICATED", "AUTHENTICATION", "AUTHENTICATION_ERROR"}
            or key_reason
            or (code in {400, 401, 403} and reason is None and fallback_key_failure)):
        return FailureInfo("authentication", code, provider_status, reason, retry_after,
                           retryable=False, credential_specific=True)
    if code == 401:
        # A bare 401 has no verified key-specific cause; do not switch around an
        # unknown authentication or access restriction.
        return FailureInfo("authentication", code, provider_status, reason, retryable=False)
    if code == 403:
        # Unclassified 403 responses remain project-level restrictions.
        return FailureInfo("project_permission", code, provider_status, reason,
                           retryable=False, credential_specific=False)
    if code == 429 or reason in {
        "RESOURCE_EXHAUSTED", "RATE_LIMIT_EXCEEDED", "QUOTA_EXCEEDED",
        "DAILY_QUOTA_EXCEEDED", "REQUESTS_PER_DAY_EXCEEDED", "TOKENS_PER_DAY_EXCEEDED",
        "TOO_MANY_REQUESTS",
    }:
        category = "daily_quota" if _is_daily_quota(error, objects, reason) else "rate_limited"
        _, quota_scope, quota_project_scope, quota_model = _quota_metadata(objects)
        if category == "daily_quota":
            quota_scope = "daily" if quota_scope == "daily" else "unknown"
            quota_project_scope = quota_model = None
        return FailureInfo(
            category, code or 429, provider_status, reason, retry_after,
            retryable=True, credential_specific=False, quota_scope=quota_scope,
            quota_project_scope=quota_project_scope, quota_model=quota_model,
        )
    if reason in {"MODEL_NOT_FOUND"} or (code == 404 and "model" in str(error).lower()):
        return FailureInfo("model_not_found", code, provider_status, reason, retryable=False)
    if code == 404 or reason == "NOT_FOUND":
        return FailureInfo("not_found", code, provider_status, reason, retryable=False)
    model_overload_text = any(token in fallback_message for token in (
        "model is overloaded", "model overloaded", "model capacity exhausted",
    ))
    if ((code in {500, 502, 503, 504} or code is None)
            and (reason in {"MODEL_OVERLOADED", "MODEL_CAPACITY_EXHAUSTED"}
                 or model_overload_text)):
        return FailureInfo("model_overloaded", code, provider_status, reason, retry_after,
                           retryable=True)
    if code in {500, 502, 503, 504} or reason in {"UNAVAILABLE", "INTERNAL"}:
        return FailureInfo("provider_unavailable", code, provider_status, reason, retry_after,
                           retryable=True)
    if code == 408 or reason == "DEADLINE_EXCEEDED":
        return FailureInfo("request_timeout", code or 504, provider_status, reason, retry_after,
                           retryable=True)
    if code == 499 or reason in {"CANCELLED", "CANCELED"}:
        return FailureInfo("cancelled", code, provider_status, reason, retryable=False)
    if code in {400, 416} or reason in {"INVALID_ARGUMENT", "INVALID_REQUEST", "FAILED_PRECONDITION"}:
        return FailureInfo("invalid_request", code, provider_status, reason, retryable=False)

    name = type(error).__name__.lower()
    if isinstance(error, (TimeoutError, ConnectionError)) or name in {
        "timeoutexception", "connecterror", "connecttimeout", "readtimeout", "writetimeout",
        "pooltimeout", "networkerror", "remoteprotocolerror", "connectionclosed",
        "connectionclosederror", "websocketexception", "connectionreseterror",
    }:
        category = "request_timeout" if "time" in name or isinstance(error, TimeoutError) else "network_error"
        return FailureInfo(category, code, provider_status, reason, retry_after, retryable=True)

    # Message matching is a last-resort classifier when structured metadata is
    # absent. It guides local recovery only; raw text is never returned or logged.
    message = str(error).lower()
    if any(token in message for token in ("api key not valid", "invalid api key", "api_key_invalid", "unauthenticated")):
        return FailureInfo("authentication", code, provider_status, reason, retry_after,
                           retryable=False, credential_specific=True)
    if any(token in message for token in ("daily quota", "quota per day", "requests per day", "rpd", "tokens per day", "tpd")):
        return FailureInfo("daily_quota", code or 429, provider_status, reason, retry_after,
                           retryable=False)
    if any(token in message for token in ("resource_exhausted", "rate limit", "rate_limit", "quota", "429")):
        return FailureInfo("rate_limited", code or 429, provider_status, reason, retry_after,
                           retryable=True)
    if any(token in message for token in ("safety", "content blocked", "prohibited_content", "recitation")):
        return FailureInfo("safety_rejection", code, provider_status, reason, retryable=False)
    if any(token in message for token in ("model not found", "model_not_found", "unknown model")):
        return FailureInfo("model_not_found", code or 404, provider_status, reason, retryable=False)
    if any(token in message for token in ("permission_denied", "permission denied", "service_disabled", "project restricted")):
        return FailureInfo("project_permission", code or 403, provider_status, reason, retryable=False)
    if any(token in message for token in ("billing disabled", "payment required", "billing", "prepay credit")):
        return FailureInfo("billing", code or 402, provider_status, reason, retryable=False)
    if any(token in message for token in ("timeout", "timed out", "connection reset", "connection refused", "network is unreachable", "socket error")):
        category = "request_timeout" if "timeout" in message or "timed out" in message else "network_error"
        return FailureInfo(category, code, provider_status, reason, retry_after, retryable=True)
    if any(token in message for token in ("500", "502", "503", "504", "unavailable", "overloaded", "server error")):
        return FailureInfo("provider_unavailable", code, provider_status, reason, retry_after,
                           retryable=True)
    if any(token in message for token in ("invalid argument", "invalid request", "bad request")):
        return FailureInfo("invalid_request", code or 400, provider_status, reason, retryable=False)
    return FailureInfo("unknown", code, provider_status, reason, retryable=False)


def classify_error(error: BaseException) -> FailureInfo:
    """Classify provider/transport failures from SDK types and structured data.

    Exception text is consulted only as a fallback when status/reason metadata
    is unavailable. No original error string or response payload is retained.
    """
    if isinstance(error, BaseExceptionGroup):
        leaves: list[FailureInfo] = []
        for child in error.exceptions:
            leaves.append(classify_error(child))
        priority = {
            "authentication": 0, "rate_limited": 1, "daily_quota": 1,
            "project_permission": 2, "billing": 2, "invalid_request": 3,
            "model_not_found": 3, "provider_unavailable": 4, "request_timeout": 4,
            "network_error": 4, "safety_rejection": 5, "unknown": 9,
        }
        return min(leaves, key=lambda item: priority.get(item.category, 8)) if leaves else FailureInfo("unknown")
    return _classify_one(error)


def _is_quota_error(error: BaseException) -> bool:
    return classify_error(error).category in {"rate_limited", "daily_quota"}


def _is_transient_error(error: BaseException) -> bool:
    return classify_error(error).category in {
        "provider_unavailable", "model_overloaded", "request_timeout", "network_error",
    }


def _key_lease_for(key: str | ApiKeyLease | None) -> ApiKeyLease | None:
    if isinstance(key, ApiKeyLease):
        return key
    if not isinstance(key, str) or not key:
        return None
    _, quota_domains, allow_failover = _read_key_configuration()
    fingerprint = _hash(key)
    quota_domain = quota_domains.get(key, _QUOTA_DOMAIN)
    with _lock:
        _load_state_locked()
        health = _key_health.setdefault(fingerprint, _Health())
        names = list(dict.fromkeys((
            _QUOTA_GATE, _PROVIDER_DOMAIN, quota_domain, _QUOTA_DOMAIN,
        )))
        circuits = tuple(
            _CircuitToken(name, _domain_health.setdefault(name, _Health()).generation)
            for name in names
        )
        quota = _domain_health[quota_domain]
        provider = _domain_health[_PROVIDER_DOMAIN]
        return ApiKeyLease(
            key=key,
            fingerprint=fingerprint,
            generation=health.generation,
            quota_generation=quota.generation,
            provider_generation=provider.generation,
            quota_domain=quota_domain,
            allow_quota_failover=allow_failover,
            circuits=circuits,
        )


def _clear_health_locked(health: _Health) -> None:
    """Close a recovered circuit and invalidate leases from its prior epoch."""
    health.mode = "healthy"
    health.reason = ""
    health.until_monotonic = health.until_wall = 0.0
    health.failures = 0
    health.probe_in_flight = False
    health.probe_owner_fingerprint = None
    health.probe_owner_quota_scope = None
    health.generation += 1


def _reopen_interrupted_probe_locked(
    health: _Health,
    *,
    now_mono: float,
    now_wall: float,
    delay: float = 1.0,
) -> None:
    """Release a cancelled half-open probe without counting it as a failure."""
    health.mode = "cooldown"
    health.until_monotonic = now_mono + delay
    health.until_wall = now_wall + delay
    health.probe_in_flight = False
    health.generation += 1


def _lease_token(lease: ApiKeyLease, name: str) -> _CircuitToken | None:
    return next((token for token in lease.circuits if token.name == name), None)


def _quota_failure_matches_lease(
    lease: ApiKeyLease | None,
    info: FailureInfo,
) -> bool:
    return bool(
        lease is not None
        and lease.allow_quota_failover
        and lease.quota_domain != _QUOTA_DOMAIN
        and info.category == "rate_limited"
        and info.provider_reason in _QUOTA_FAILURE_REASONS
        and info.quota_scope in {"project", "model"}
        and info.quota_project_scope == lease.quota_domain
        and (info.quota_model is None or info.quota_model == lease.model)
    )


def _record_failure(lease: ApiKeyLease | str | None, info: FailureInfo) -> float | None:
    resolved = _key_lease_for(lease)
    retry_at: float | None = None
    changed = False
    with _lock:
        _load_state_locked()
        active_scopes: set[str] = set()

        def mark_scope(name: str, reason: str, delay: float) -> float | None:
            nonlocal changed
            health = _domain_health.setdefault(name, _Health())
            token = _lease_token(resolved, name) if resolved is not None else None
            if token is None or token.generation == health.generation:
                active_scopes.add(name)
                owner_already_active = (
                    health.mode == "half_open" and health.probe_in_flight
                ) or (
                    health.mode == "cooldown" and health.until_monotonic > _monotonic()
                )
                result = _mark_cooldown_locked(health, reason=reason, delay=delay)
                if (
                    (name == _QUOTA_GATE or name.startswith("gemini:quota-ambiguous-model:"))
                    and not owner_already_active
                    and health.probe_owner_fingerprint is None
                ):
                    health.probe_owner_fingerprint = resolved.fingerprint if resolved else None
                    health.probe_owner_quota_scope = resolved.quota_domain if resolved else None
                changed = True
                return result
            if health.mode == "cooldown":
                return health.until_wall
            if health.mode == "half_open" and health.probe_in_flight:
                return _wall_time() + 1.0
            return None

        if info.credential_specific and resolved is not None:
            health = _key_health.setdefault(resolved.fingerprint, _Health())
            if health.generation == resolved.generation:
                retry_at = _mark_cooldown_locked(
                    health, reason="authentication", delay=AUTH_FAILURE_COOLDOWN,
                )
                changed = True
            elif health.mode == "cooldown":
                retry_at = health.until_wall
        elif info.category in {"rate_limited", "daily_quota"}:
            delay = info.retry_after_s
            if delay is None:
                delay = RESET_COOLDOWN if info.category == "daily_quota" else RATE_LIMIT_COOLDOWN
            cross_domain_allowed = _quota_failure_matches_lease(resolved, info)
            if cross_domain_allowed:
                primary_scope = (
                    resolved.quota_model_scope
                    if info.quota_scope == "model" else resolved.quota_domain
                )
                if primary_scope is None:
                    primary_scope = _QUOTA_GATE
                retry_at = mark_scope(primary_scope, info.category, delay)
                unknown_scope = (
                    _model_quota_scope(_QUOTA_DOMAIN, resolved.model)
                    if info.quota_scope == "model" else _QUOTA_DOMAIN
                )
                if unknown_scope:
                    mark_scope(unknown_scope, info.category, delay)
            else:
                gate_scope = (
                    resolved.quota_gate_model_scope
                    if resolved is not None and info.quota_scope == "model"
                    else _QUOTA_GATE
                )
                if gate_scope is None:
                    gate_scope = _QUOTA_GATE
                retry_at = mark_scope(gate_scope, info.category, delay)
        elif info.category in {
            "provider_unavailable", "request_timeout", "network_error", "model_overloaded",
        }:
            model_specific = info.category == "model_overloaded"
            provider_scope = (
                resolved.provider_model_scope
                if model_specific and resolved is not None
                else _PROVIDER_DOMAIN
            )
            if provider_scope is None:
                provider_scope = _PROVIDER_DOMAIN
            if info.retry_after_s is not None:
                delay = info.retry_after_s
            elif model_specific:
                delay = _uniform(PROVIDER_COOLDOWN_BASE * 0.8, PROVIDER_COOLDOWN_BASE * 1.2)
            else:
                health = _domain_health.setdefault(provider_scope, _Health())
                exponent = min(max(health.failures, 0), 4)
                base = min(PROVIDER_COOLDOWN_BASE * (2 ** exponent), PROVIDER_COOLDOWN_MAX)
                delay = _uniform(base * 0.8, min(PROVIDER_COOLDOWN_MAX, base * 1.2))
            retry_at = mark_scope(provider_scope, info.category, delay)

        # A failure resolves half-open reservations captured by this lease.
        # Non-quota circuits may clear when another response proves reachability;
        # quota circuits reopen instead because a non-quota error cannot prove
        # their shared quota has recovered. Only successful generation clears a
        # quota probe.
        if resolved is not None:
            key_health = _key_health.get(resolved.fingerprint)
            if (resolved.key_probe and key_health is not None
                    and key_health.generation == resolved.generation
                    and key_health.mode == "half_open" and key_health.probe_in_flight
                    and not info.credential_specific):
                _clear_health_locked(key_health)
                changed = True
            for token in resolved.circuits:
                health = _domain_health.get(token.name)
                if (token.probe and health is not None
                        and health.generation == token.generation
                        and health.mode == "half_open" and health.probe_in_flight
                        and token.name not in active_scopes):
                    if (token.name in {_QUOTA_GATE, _QUOTA_DOMAIN}
                            or token.name.startswith("gemini:quota-")):
                        # A non-quota failure does not prove a quota recovered.
                        # Reopen it for a short retry, retaining its owner scope.
                        _reopen_interrupted_probe_locked(
                            health, now_mono=_monotonic(), now_wall=_wall_time(),
                        )
                    else:
                        _clear_health_locked(health)
                    changed = True
        if changed:
            _save_state_locked()
    return retry_at


def release_lease(lease: ApiKeyLease | None) -> None:
    """Release half-open reservations when an attempt is cancelled or abandoned.

    Cancellation is not reported as an API failure. A short cooldown permits a
    later caller to take a fresh single-flight probe without leaving the circuit
    permanently blocked or pretending the probe succeeded.
    """
    if not isinstance(lease, ApiKeyLease):
        return
    now_mono, now_wall = _monotonic(), _wall_time()
    with _lock:
        _load_state_locked()
        changed = False
        key_health = _key_health.get(lease.fingerprint)
        if (lease.key_probe and key_health is not None
                and key_health.generation == lease.generation
                and key_health.mode == "half_open" and key_health.probe_in_flight):
            _reopen_interrupted_probe_locked(
                key_health, now_mono=now_mono, now_wall=now_wall,
            )
            changed = True
        for token in lease.circuits:
            health = _domain_health.get(token.name)
            if (token.probe and health is not None
                    and health.generation == token.generation
                    and health.mode == "half_open" and health.probe_in_flight):
                _reopen_interrupted_probe_locked(
                    health, now_mono=now_mono, now_wall=now_wall,
                )
                changed = True
        if changed:
            _save_state_locked()


def _apply_failure_info(lease: ApiKeyLease | str | None, info: FailureInfo) -> FailureInfo:
    retry_at = _record_failure(lease, info)
    retry_after = max(0.0, retry_at - _wall_time()) if retry_at is not None else info.retry_after_s
    return replace(info, retry_at=retry_at, retry_after_s=retry_after)


def report_api_failure(lease: ApiKeyLease | str | None, error: BaseException) -> FailureInfo:
    """Apply structured health changes and return only sanitized diagnostics."""
    return _apply_failure_info(lease, classify_error(error))


def report_api_success(lease: ApiKeyLease | str | None) -> None:
    """Close only half-open circuits associated with this exact lease generation."""
    resolved = _key_lease_for(lease)
    if resolved is None:
        return
    with _lock:
        _load_state_locked()
        changed = False
        key_health = _key_health.get(resolved.fingerprint)
        if (resolved.key_probe and key_health is not None
                and key_health.generation == resolved.generation
                and key_health.mode == "half_open" and key_health.probe_in_flight):
            _clear_health_locked(key_health)
            changed = True
        for token in resolved.circuits:
            health = _domain_health.get(token.name)
            if (token.probe and health is not None
                    and health.generation == token.generation
                    and health.mode == "half_open" and health.probe_in_flight):
                _clear_health_locked(health)
                changed = True
        if changed:
            _save_state_locked()


def health_snapshot() -> dict[str, Any]:
    """Return non-sensitive counts and retry timestamps, never key IDs or values."""
    keys = get_all_keys()
    now_mono = _monotonic()
    with _lock:
        _load_state_locked()
        key_states = [_key_health.get(_hash(key), _Health()) for key in keys]
        quota_retries = [
            state.until_wall for name, state in _domain_health.items()
            if name != _PROVIDER_DOMAIN and name.startswith("gemini:")
            and state.mode != "healthy" and state.until_monotonic > now_mono
        ]
        provider_retries = [
            state.until_wall for name, state in _domain_health.items()
            if (name == _PROVIDER_DOMAIN or name.startswith("gemini:provider-model:"))
            and state.mode != "healthy" and state.until_monotonic > now_mono
        ]
        return {
            "configured_credentials": len(keys),
            "cooling_credentials": sum(state.mode != "healthy" for state in key_states),
            "quota_retry_at": min(quota_retries) if quota_retries else None,
            "provider_retry_at": min(provider_retries) if provider_retries else None,
            "as_of_monotonic": now_mono,
        }


def _timeout_value(timeout_ms: int | None) -> int:
    if timeout_ms is None:
        raw = os.environ.get("FRIDAY_GEMINI_TIMEOUT_MS", str(DEFAULT_REQUEST_TIMEOUT_MS))
        try:
            timeout_ms = int(raw)
        except (TypeError, ValueError, OverflowError):
            raise ValueError("Gemini timeout_ms must be a positive integer") from None
    if isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int) or timeout_ms <= 0:
        raise ValueError("Gemini timeout_ms must be a positive integer")
    return timeout_ms


def _http_options(api_version: str | None, timeout_ms: int | None):
    from google.genai import types

    timeout_ms = _timeout_value(timeout_ms)
    kwargs: dict[str, Any] = {"timeout": timeout_ms}
    # google-genai 1.75.0 supports HttpRetryOptions; attempts=1 means one SDK
    # attempt, leaving retry ownership with the bounded application policy.
    if hasattr(types, "HttpRetryOptions"):
        kwargs["retry_options"] = types.HttpRetryOptions(attempts=1)
    if api_version:
        kwargs["api_version"] = api_version
    return types.HttpOptions(**kwargs)


def create_client(
    api_key: str,
    *,
    api_version: str | None = None,
    timeout_ms: int | None = None,
):
    """Create a Gemini SDK client with FRIDAY's explicit timeout/retry policy."""
    from google import genai
    return genai.Client(
        api_key=api_key,
        http_options=_http_options(api_version, timeout_ms),
    )


def close_sync_client(client: Any) -> None:
    """Dispose the SDK's synchronous transport without masking request errors."""
    if client is None:
        return
    close = getattr(client, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


async def close_async_client(client: Any) -> None:
    """Dispose an async google-genai transport using its documented aclose API."""
    if client is None:
        return
    async_client = getattr(client, "aio", None)
    close = getattr(async_client, "aclose", None)
    if callable(close):
        try:
            await close()
        except Exception:
            pass


def _new_public_error(info: FailureInfo) -> GeminiRequestError:
    return GeminiRequestError(
        info.category,
        status_code=info.status_code,
        provider_status=info.provider_status,
        provider_reason=info.provider_reason,
        retry_at=info.retry_at,
        retry_after_s=info.retry_after_s,
    )


def safe_error_message(error: BaseException) -> str:
    """Return a generic sanitized message suitable for logs and user surfaces."""
    if isinstance(error, GeminiRequestError):
        return str(error)
    return classify_error(error).summary


def _remaining(deadline: float) -> float:
    return max(0.0, deadline - _monotonic())


def _effective_timeout_ms(timeout_ms: int, deadline: float) -> int:
    remaining_ms = max(1, int(_remaining(deadline) * 1000))
    return min(timeout_ms, remaining_ms)


def _backoff_delay(retry_index: int) -> float:
    ceiling = min(TRANSIENT_BACKOFF_BASE * (2 ** max(0, retry_index)), TRANSIENT_BACKOFF_MAX)
    return _uniform(ceiling * 0.5, ceiling)


def _retry_fits(delay: float, deadline: float) -> bool:
    return delay <= _remaining(deadline)


def _can_quota_domain_failover(lease: ApiKeyLease, info: FailureInfo) -> bool:
    return _quota_failure_matches_lease(lease, info)


def _can_use_model_fallback(
    model: str,
    fallback_model: str | None,
    contents: Any,
    config: Any,
) -> bool:
    # Model changes are opt-in, limited to FRIDAY's centrally registered
    # Flash -> Flash Lite pair, and only for plain text with no mode-specific
    # generation config. Images, audio, structured output and tool modes cannot
    # silently lose required capabilities.
    return bool(
        model == MODEL_FLASH
        and fallback_model == MODEL_FLASH_LITE
        and isinstance(contents, str)
        and config is None
    )


async def _select_key_async(*args, **kwargs) -> ApiKeyLease:
    """Perform filesystem/state-lock selection off the event loop.

    If cancellation wins while a single-flight probe is being reserved, the
    completion callback releases that lease rather than stranding the circuit.
    """
    task = asyncio.create_task(asyncio.to_thread(_select_key, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        def release_completed(selection_task):
            try:
                lease = selection_task.result()
            except BaseException:
                return
            release_lease(lease)

        task.add_done_callback(release_completed)
        raise


def _generate_sync_attempt(
    lease: ApiKeyLease,
    *,
    model: str,
    contents: Any,
    config: Any,
    api_version: str | None,
    timeout_ms: int,
    deadline: float,
) -> _AttemptResult:
    client = None
    result: _AttemptResult
    try:
        client = create_client(lease.key, api_version=api_version, timeout_ms=timeout_ms)
        if _remaining(deadline) <= 0:
            result = _AttemptResult(failure=FailureInfo("deadline_exceeded"))
        else:
            response = client.models.generate_content(
                model=model, contents=contents, config=config,
            )
            if _remaining(deadline) <= 0:
                # A synchronous SDK call cannot be preempted safely. Do not
                # return a late result or allow it to start another attempt.
                result = _AttemptResult(
                    response=response,
                    failure=FailureInfo("deadline_exceeded"),
                )
            else:
                result = _AttemptResult(response=response)
    except Exception as error:
        # Return only the structured/sanitized classification so the SDK
        # exception is not retained as an exception context or traceback.
        result = _AttemptResult(failure=classify_error(error))
    finally:
        close_sync_client(client)

    # Client disposal is synchronous too. It cannot be preempted, but a late
    # successful result is discarded once cleanup finally returns.
    if result.failure is None and _remaining(deadline) <= 0:
        return _AttemptResult(
            response=result.response,
            failure=FailureInfo("deadline_exceeded"),
        )
    return result


async def _generate_async_attempt(
    lease: ApiKeyLease,
    *,
    model: str,
    contents: Any,
    config: Any,
    api_version: str | None,
    timeout_ms: int,
    deadline: float,
) -> _AttemptResult:
    client = None
    try:
        try:
            client = create_client(lease.key, api_version=api_version, timeout_ms=timeout_ms)
            if _remaining(deadline) <= 0:
                return _AttemptResult(failure=FailureInfo("deadline_exceeded"))
            # Client construction is synchronous in google-genai. Yield once so
            # queued cancellation/shutdown is observed before starting I/O.
            await asyncio.sleep(0)
            if _remaining(deadline) <= 0:
                return _AttemptResult(failure=FailureInfo("deadline_exceeded"))
            response = await client.aio.models.generate_content(
                model=model, contents=contents, config=config,
            )
            if _remaining(deadline) <= 0:
                return _AttemptResult(
                    response=response,
                    failure=FailureInfo("deadline_exceeded"),
                )
            return _AttemptResult(response=response)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            return _AttemptResult(failure=classify_error(error))
    finally:
        await close_async_client(client)


async def _async_retry_sleep(delay: float, lease: ApiKeyLease) -> None:
    try:
        await _async_sleep(delay)
    except asyncio.CancelledError:
        release_lease(lease)
        raise


def _deadline_error(last_info: FailureInfo | None) -> GeminiRequestError:
    return GeminiRequestError(
        "deadline_exceeded",
        status_code=last_info.status_code if last_info else None,
        provider_status=last_info.provider_status if last_info else None,
        provider_reason=last_info.provider_reason if last_info else None,
        retry_at=last_info.retry_at if last_info else None,
        retry_after_s=last_info.retry_after_s if last_info else None,
    )


def generate_with_retry(
    model,
    contents,
    config=None,
    api_version=None,
    timeout_ms=None,
    fallback_model=None,
    *,
    max_attempts: int | None = None,
    total_timeout_ms: int | None = None,
):
    """Run one safe generation operation with bounded retries and failover.

    Only verified key-specific authentication failures select another key by
    default. Project/model quota failover additionally requires structured
    provider quota metadata, explicit per-key domain mappings, and the operator
    opt-in flag. Gemini-specific provider-contract semantics remain unverified;
    do not enable this path without that evidence. Unknown/daily quota, safety,
    request-validation, billing, and account restrictions never switch
    credentials. Model fallback is explicit and restricted to plain-text
    Flash -> configured Flash Lite after model-specific overload, never for
    images, audio, tools, or custom configs.
    """
    request_timeout = _timeout_value(timeout_ms)
    budget_ms = DEFAULT_TOTAL_TIMEOUT_MS if total_timeout_ms is None else total_timeout_ms
    if isinstance(budget_ms, bool) or not isinstance(budget_ms, int) or budget_ms <= 0:
        raise ValueError("total_timeout_ms must be a positive integer")
    if max_attempts is not None and (
        isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or max_attempts <= 0
    ):
        raise ValueError("max_attempts must be a positive integer")

    deadline = _monotonic() + budget_ms / 1000.0
    keys, quota_domains, allow_quota_failover = _read_key_configuration()
    if not keys:
        raise KeyError("No Gemini API keys configured — add one in config/api_keys.json")
    if _remaining(deadline) <= 0:
        raise _deadline_error(None)
    attempt_limit = len(keys) + MAX_TRANSIENT_RETRIES + 1 if max_attempts is None else max_attempts

    attempted_keys: set[str] = set()
    attempts = 0
    transient_retries = 0
    quota_retries = 0
    fallback_used = False
    current_model = model
    last_info: FailureInfo | None = None

    while attempts < attempt_limit:
        if _remaining(deadline) <= 0:
            raise _deadline_error(last_info)
        try:
            lease = _select_key(
                keys,
                quota_domains=quota_domains,
                allow_quota_failover=allow_quota_failover,
                model=current_model,
                exclude=attempted_keys,
            )
        except FailoverUnavailableError:
            if last_info is not None and last_info.category in {"rate_limited", "daily_quota"}:
                raise _new_public_error(last_info) from None
            raise

        while attempts < attempt_limit:
            if _remaining(deadline) <= 0:
                release_lease(lease)
                raise _deadline_error(last_info)
            attempts += 1
            result = _generate_sync_attempt(
                lease,
                model=current_model,
                contents=contents,
                config=config,
                api_version=api_version,
                timeout_ms=_effective_timeout_ms(request_timeout, deadline),
                deadline=deadline,
            )
            if result.failure is None:
                report_api_success(lease)
                return result.response

            info = result.failure
            last_info = info
            if info.category == "deadline_exceeded":
                if result.response is not None:
                    report_api_success(lease)
                else:
                    release_lease(lease)
                raise _deadline_error(info)
            if _remaining(deadline) <= 0:
                last_info = _apply_failure_info(lease, info)
                raise _deadline_error(last_info)

            if info.credential_specific:
                last_info = _apply_failure_info(lease, info)
                attempted_keys.add(lease.fingerprint)
                break

            if info.category in {"rate_limited", "daily_quota"}:
                last_info = _apply_failure_info(lease, info)
                if _can_quota_domain_failover(lease, info):
                    # Honor a server Retry-After before issuing any follow-up,
                    # even when the next explicitly configured domain is distinct.
                    if info.retry_after_s is not None:
                        if not _retry_fits(info.retry_after_s, deadline):
                            raise _new_public_error(last_info)
                        _sleep(info.retry_after_s)
                    attempted_keys.add(lease.fingerprint)
                    break
                if (info.category == "rate_limited" and info.retry_after_s is not None
                        and quota_retries < 1 and _retry_fits(info.retry_after_s, deadline)
                        and attempts < attempt_limit):
                    quota_retries += 1
                    _sleep(info.retry_after_s)
                    break
                raise _new_public_error(last_info)

            if info.retryable:
                if info.retry_after_s is not None:
                    delay = info.retry_after_s
                    if (transient_retries < MAX_TRANSIENT_RETRIES and attempts < attempt_limit
                            and _retry_fits(delay, deadline)):
                        transient_retries += 1
                        _sleep(delay)
                        continue
                    last_info = _apply_failure_info(lease, info)
                    raise _new_public_error(last_info)
                if transient_retries < MAX_TRANSIENT_RETRIES and attempts < attempt_limit:
                    delay = _backoff_delay(transient_retries)
                    if _retry_fits(delay, deadline):
                        transient_retries += 1
                        _sleep(delay)
                        continue
                last_info = _apply_failure_info(lease, info)
                if (info.category == "model_overloaded" and not fallback_used
                        and _can_use_model_fallback(model, fallback_model, contents, config)
                        and attempts < attempt_limit):
                    current_model = fallback_model
                    fallback_used = True
                    break
                raise _new_public_error(last_info)

            last_info = _apply_failure_info(lease, info)
            raise _new_public_error(last_info)

    if last_info is not None:
        raise _new_public_error(last_info)
    raise FailoverUnavailableError()


async def aio_generate(
    model,
    contents,
    config=None,
    api_version=None,
    timeout_ms=None,
    *,
    max_attempts: int | None = None,
    total_timeout_ms: int | None = None,
):
    """Async counterpart with non-blocking selection/backoff and cancellation."""
    request_timeout = _timeout_value(timeout_ms)
    budget_ms = DEFAULT_TOTAL_TIMEOUT_MS if total_timeout_ms is None else total_timeout_ms
    if isinstance(budget_ms, bool) or not isinstance(budget_ms, int) or budget_ms <= 0:
        raise ValueError("total_timeout_ms must be a positive integer")
    if max_attempts is not None and (
        isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or max_attempts <= 0
    ):
        raise ValueError("max_attempts must be a positive integer")

    deadline = _monotonic() + budget_ms / 1000.0
    keys, quota_domains, allow_quota_failover = await asyncio.to_thread(_read_key_configuration)
    if not keys:
        raise KeyError("No Gemini API keys configured — add one in config/api_keys.json")
    if _remaining(deadline) <= 0:
        raise _deadline_error(None)
    attempt_limit = len(keys) + MAX_TRANSIENT_RETRIES + 1 if max_attempts is None else max_attempts

    attempted_keys: set[str] = set()
    attempts = 0
    transient_retries = 0
    quota_retries = 0
    last_info: FailureInfo | None = None

    while attempts < attempt_limit:
        if _remaining(deadline) <= 0:
            raise _deadline_error(last_info)
        try:
            lease = await _select_key_async(
                keys,
                quota_domains=quota_domains,
                allow_quota_failover=allow_quota_failover,
                model=model,
                exclude=attempted_keys,
            )
        except FailoverUnavailableError:
            if last_info is not None and last_info.category in {"rate_limited", "daily_quota"}:
                raise _new_public_error(last_info) from None
            raise
        if _remaining(deadline) <= 0:
            release_lease(lease)
            raise _deadline_error(last_info)

        while attempts < attempt_limit:
            remaining = _remaining(deadline)
            if remaining <= 0:
                raise _deadline_error(last_info)
            attempts += 1
            try:
                async with asyncio.timeout(remaining):
                    result = await _generate_async_attempt(
                        lease,
                        model=model,
                        contents=contents,
                        config=config,
                        api_version=api_version,
                        timeout_ms=_effective_timeout_ms(request_timeout, deadline),
                        deadline=deadline,
                    )
            except asyncio.CancelledError:
                release_lease(lease)
                raise
            except TimeoutError:
                timeout_info = FailureInfo("request_timeout", retryable=True)
                last_info = _apply_failure_info(lease, timeout_info)
                raise _deadline_error(last_info) from None

            if result.failure is None:
                report_api_success(lease)
                return result.response

            info = result.failure
            last_info = info
            if info.category == "deadline_exceeded":
                if result.response is not None:
                    report_api_success(lease)
                else:
                    release_lease(lease)
                raise _deadline_error(info)
            if _remaining(deadline) <= 0:
                last_info = _apply_failure_info(lease, info)
                raise _deadline_error(last_info)

            if info.credential_specific:
                last_info = _apply_failure_info(lease, info)
                attempted_keys.add(lease.fingerprint)
                break

            if info.category in {"rate_limited", "daily_quota"}:
                last_info = _apply_failure_info(lease, info)
                if _can_quota_domain_failover(lease, info):
                    if info.retry_after_s is not None:
                        if not _retry_fits(info.retry_after_s, deadline):
                            raise _new_public_error(last_info)
                        await _async_retry_sleep(info.retry_after_s, lease)
                    attempted_keys.add(lease.fingerprint)
                    break
                if (info.category == "rate_limited" and info.retry_after_s is not None
                        and quota_retries < 1 and _retry_fits(info.retry_after_s, deadline)
                        and attempts < attempt_limit):
                    quota_retries += 1
                    await _async_retry_sleep(info.retry_after_s, lease)
                    break
                raise _new_public_error(last_info)

            if info.retryable:
                if info.retry_after_s is not None:
                    delay = info.retry_after_s
                    if (transient_retries < MAX_TRANSIENT_RETRIES and attempts < attempt_limit
                            and _retry_fits(delay, deadline)):
                        transient_retries += 1
                        await _async_retry_sleep(delay, lease)
                        continue
                    last_info = _apply_failure_info(lease, info)
                    raise _new_public_error(last_info)
                if transient_retries < MAX_TRANSIENT_RETRIES and attempts < attempt_limit:
                    delay = _backoff_delay(transient_retries)
                    if _retry_fits(delay, deadline):
                        transient_retries += 1
                        await _async_retry_sleep(delay, lease)
                        continue
                last_info = _apply_failure_info(lease, info)
                raise _new_public_error(last_info)

            last_info = _apply_failure_info(lease, info)
            raise _new_public_error(last_info)

    if last_info is not None:
        raise _new_public_error(last_info)
    raise FailoverUnavailableError()


def add_key(key: str) -> int:
    key = (key or "").strip()
    if not key:
        raise ValueError("Empty API key.")
    if not key.startswith("AIza"):
        raise ValueError("That doesn't look like a Gemini API key (should start with 'AIza').")
    with _lock:
        try:
            cfg = json.loads(Path(CONFIG_PATH).read_text(encoding="utf-8"))
        except FileNotFoundError:
            cfg = {}
        except Exception:
            cfg = {}
        if not isinstance(cfg, dict):
            cfg = {}
        keys = cfg.get("gemini_api_keys")
        if not isinstance(keys, list):
            keys = []
        normalized = [value.strip() for value in keys if isinstance(value, str) and value.strip()]
        if key not in normalized:
            normalized.append(key)
        cfg["gemini_api_keys"] = normalized
        primary = cfg.get("gemini_api_key")
        if not isinstance(primary, str) or not primary.strip():
            cfg["gemini_api_key"] = key
        path = Path(CONFIG_PATH)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temporary, path)
    return len(normalized)
