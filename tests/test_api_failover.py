"""Deterministic, offline regression coverage for Gemini failover and recovery."""
from __future__ import annotations

import asyncio
import concurrent.futures
import json
import threading
from collections import OrderedDict, deque
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import api_keys


PRIMARY = "AIzaSYNTHETIC_PRIMARY_000000000000000000000000"
SECONDARY = "AIzaSYNTHETIC_SECONDARY_00000000000000000000000"
THIRD = "AIzaSYNTHETIC_THIRD_00000000000000000000000000"
class FakeAPIError(RuntimeError):
    def __init__(self, code=None, *, status=None, reason=None, details=None,
                 message="synthetic provider failure", response=None, retry_after=None):
        super().__init__(message)
        self.code = code
        self.status = status
        if reason is not None:
            detail = {"reason": reason}
            if details is None:
                details = {"error": {"details": [detail]}}
            elif isinstance(details, dict):
                details = {**details, "details": [detail]}
        self.details = details
        self.response = response
        self.retry_after = retry_after


def write_keys(
    keys: list[str],
    *,
    primary: str | None = None,
    quota_domains: dict[str, str] | None = None,
    allow_independent: bool = False,
) -> None:
    config = {"gemini_api_keys": list(keys)}
    if primary is not None:
        config["gemini_api_key"] = primary
    if quota_domains is not None:
        config["gemini_api_key_quota_domains"] = quota_domains
    if allow_independent:
        config["gemini_allow_independent_quota_failover"] = True
    Path(api_keys.CONFIG_PATH).write_text(json.dumps(config), encoding="utf-8")


@pytest.fixture(autouse=True)
def isolated_key_manager(tmp_path, monkeypatch):
    monkeypatch.setattr(api_keys, "CONFIG_PATH", tmp_path / "api_keys.json")
    monkeypatch.setattr(api_keys, "STATE_PATH", tmp_path / "api_key_state.json")
    monkeypatch.delenv("FRIDAY_GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("FRIDAY_GEMINI_API_KEYS", raising=False)
    monkeypatch.delenv("FRIDAY_GEMINI_TIMEOUT_MS", raising=False)
    api_keys._reset_runtime_state()
    yield
    api_keys._reset_runtime_state()


class FakeClock:
    def __init__(self, monotonic: float = 100.0, wall: float = 1_800_000_000.0):
        self.mono = monotonic
        self.wall = wall
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.mono

    def wall_time(self) -> float:
        return self.wall

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.mono += seconds
        self.wall += seconds

    async def async_sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.mono += seconds
        self.wall += seconds
        await asyncio.sleep(0)


def use_fake_clock(monkeypatch) -> FakeClock:
    clock = FakeClock()
    monkeypatch.setattr(api_keys, "_monotonic", clock.monotonic)
    monkeypatch.setattr(api_keys, "_wall_time", clock.wall_time)
    monkeypatch.setattr(api_keys, "_sleep", clock.sleep)
    monkeypatch.setattr(api_keys, "_async_sleep", clock.async_sleep)
    monkeypatch.setattr(api_keys, "_uniform", lambda low, high: (low + high) / 2)
    return clock


class FakeSyncClient:
    def __init__(self, key, handler, calls, disposed, timeout_ms):
        self.key = key
        self.handler = handler
        self.calls = calls
        self.disposed = disposed
        self.timeout_ms = timeout_ms
        self.models = SimpleNamespace(generate_content=self.generate_content)
        self.closed = False

    def generate_content(self, **kwargs):
        self.calls.append((self.key, kwargs["model"], self.timeout_ms, kwargs))
        result = self.handler(self.key, kwargs)
        if isinstance(result, BaseException):
            raise result
        return result

    def close(self):
        if not self.closed:
            self.closed = True
            self.disposed.append(self.key)


class FakeAsyncClient:
    def __init__(self, key, handler, calls, disposed, timeout_ms):
        self.key = key
        self.handler = handler
        self.calls = calls
        self.disposed = disposed
        self.timeout_ms = timeout_ms
        self.aio = SimpleNamespace(
            models=SimpleNamespace(generate_content=self.generate_content),
            aclose=self.aclose,
        )
        self.closed = False

    async def generate_content(self, **kwargs):
        self.calls.append((self.key, kwargs["model"], self.timeout_ms, kwargs))
        result = self.handler(self.key, kwargs)
        if asyncio.iscoroutine(result):
            result = await result
        if isinstance(result, BaseException):
            raise result
        return result

    async def aclose(self):
        if not self.closed:
            self.closed = True
            self.disposed.append(self.key)


def install_sync_clients(monkeypatch, handler):
    calls: list[tuple] = []
    clients: list[FakeSyncClient] = []
    disposed: list[str] = []

    def factory(key, *, api_version=None, timeout_ms=None):
        client = FakeSyncClient(key, handler, calls, disposed, timeout_ms)
        client.api_version = api_version
        clients.append(client)
        return client

    monkeypatch.setattr(api_keys, "create_client", factory)
    monkeypatch.setattr(api_keys, "_http_options", lambda *args, **kwargs: object())
    return calls, clients, disposed


def install_async_clients(monkeypatch, handler):
    calls: list[tuple] = []
    clients: list[FakeAsyncClient] = []
    disposed: list[str] = []

    def factory(key, *, api_version=None, timeout_ms=None):
        client = FakeAsyncClient(key, handler, calls, disposed, timeout_ms)
        client.api_version = api_version
        clients.append(client)
        return client

    monkeypatch.setattr(api_keys, "create_client", factory)
    monkeypatch.setattr(api_keys, "_http_options", lambda *args, **kwargs: object())
    return calls, clients, disposed


def response(text="ok"):
    return SimpleNamespace(text=text)


def quota_error(
    scope="project",
    *,
    project_id="authorized-project-a",
    model="model",
    retry_after=None,
):
    quota_ids = {
        "project": "GenerateRequestsPerMinutePerProject",
        "model": "GenerateRequestsPerMinutePerProjectPerModel",
        "daily": "GenerateRequestsPerDayPerProjectPerModel",
    }
    violation = {
        "subject": f"project:{project_id}",
        "quotaMetric": "generativelanguage.googleapis.com/generate_content_requests",
        "quotaId": quota_ids[scope],
    }
    if scope == "model":
        violation["quotaDimensions"] = {"model": model}
    return FakeAPIError(
        429,
        status="RESOURCE_EXHAUSTED",
        details={"error": {"details": [{
            "@type": "type.googleapis.com/google.rpc.QuotaFailure",
            "violations": [violation],
        }]}},
        response=(SimpleNamespace(headers={"Retry-After": str(retry_after)})
                  if retry_after is not None else None),
    )


# Credential loading and public compatibility ---------------------------------


def test_missing_credentials_is_distinct_and_never_builds_a_client(monkeypatch):
    write_keys([])
    calls, _, _ = install_sync_clients(monkeypatch, lambda *_: response())
    with pytest.raises(KeyError, match="No Gemini API keys configured"):
        api_keys.generate_with_retry("model", "prompt")
    with pytest.raises(KeyError, match="No Gemini API keys configured"):
        api_keys.next_key()
    assert calls == []


def test_supported_environment_and_json_ordering_trimming_and_dedup(monkeypatch):
    write_keys(["  " + SECONDARY + "  ", PRIMARY, "  "], primary=f" {PRIMARY} ")
    monkeypatch.setenv("FRIDAY_GEMINI_API_KEY", THIRD)
    monkeypatch.setenv("FRIDAY_GEMINI_API_KEYS", f"{SECONDARY}, {THIRD}")
    assert api_keys.get_all_keys() == [PRIMARY, THIRD, SECONDARY]


def test_optional_quota_domain_metadata_preserves_key_order_and_hides_labels():
    write_keys(
        [SECONDARY, PRIMARY],
        primary=PRIMARY,
        quota_domains={PRIMARY: "operator-project-alpha", SECONDARY: "operator-project-beta"},
        allow_independent=True,
    )
    keys, domains, allowed = api_keys._read_key_configuration()
    assert keys == [PRIMARY, SECONDARY]
    assert domains == {
        PRIMARY: api_keys._quota_project_scope("operator-project-alpha"),
        SECONDARY: api_keys._quota_project_scope("operator-project-beta"),
    }
    assert allowed is True
    assert "operator-project-alpha" not in json.dumps(api_keys.health_snapshot())


def test_single_and_multiple_key_selection_keeps_existing_round_robin_helper():
    write_keys([PRIMARY, SECONDARY, THIRD], primary=PRIMARY)
    first = api_keys.next_key()
    assert api_keys.next_key() != first

    write_keys([PRIMARY], primary=PRIMARY)
    assert api_keys.next_key() == PRIMARY


def test_round_robin_skips_manually_cooled_credentials():
    write_keys([PRIMARY, SECONDARY, THIRD], primary=PRIMARY)
    api_keys.mark_exhausted(PRIMARY)
    api_keys.mark_exhausted(SECONDARY)
    assert api_keys.next_key() == THIRD


def test_add_key_preserves_legacy_primary_and_deduplicates():
    write_keys([SECONDARY], primary=PRIMARY)
    count = api_keys.add_key(SECONDARY)
    assert count == 1
    assert api_keys.get_all_keys() == [PRIMARY, SECONDARY]


def test_add_key_rejects_empty_or_non_gemini_prefix_without_echoing_input():
    with pytest.raises(ValueError, match="Empty API key"):
        api_keys.add_key("  ")
    with pytest.raises(ValueError) as raised:
        api_keys.add_key("SYNTHETIC_INVALID_SECRET")
    assert "SYNTHETIC_INVALID_SECRET" not in str(raised.value)


# Error classification ----------------------------------------------------------


@pytest.mark.parametrize(
    "error,category,credential_specific,retryable",
    [
        (FakeAPIError(401, status="UNAUTHENTICATED"), "authentication", True, False),
        (FakeAPIError(403, status="PERMISSION_DENIED"), "project_permission", False, False),
        (FakeAPIError(403, reason="API_KEY_INVALID"), "authentication", True, False),
        (FakeAPIError(402, status="PAYMENT_REQUIRED"), "billing", False, False),
        (FakeAPIError(400, status="INVALID_ARGUMENT"), "invalid_request", False, False),
        (FakeAPIError(404, status="NOT_FOUND", message="model not found"), "model_not_found", False, False),
        (FakeAPIError(429, status="RESOURCE_EXHAUSTED"), "rate_limited", False, True),
        (FakeAPIError(500), "provider_unavailable", False, True),
        (FakeAPIError(502), "provider_unavailable", False, True),
        (FakeAPIError(503, status="UNAVAILABLE"), "provider_unavailable", False, True),
        (FakeAPIError(504), "provider_unavailable", False, True),
        (FakeAPIError(408), "request_timeout", False, True),
        (ConnectionResetError("synthetic reset"), "network_error", False, True),
        (TimeoutError("synthetic timeout"), "request_timeout", False, True),
        (FakeAPIError(400, reason="SAFETY"), "safety_rejection", False, False),
        (RuntimeError("unclassified synthetic failure"), "unknown", False, False),
    ],
)
def test_structured_provider_and_transport_classification(error, category, credential_specific, retryable):
    info = api_keys.classify_error(error)
    assert info.category == category
    assert info.credential_specific is credential_specific
    assert info.retryable is retryable


def test_typed_daily_quota_id_is_global_not_project_failover():
    info = api_keys.classify_error(quota_error("daily"))
    assert info.category == "daily_quota"
    assert info.quota_scope == "daily"
    assert info.quota_project_scope is None


def test_structured_quota_scope_distinguishes_project_model_and_unknown():
    project_info = api_keys.classify_error(quota_error("project"))
    model_info = api_keys.classify_error(quota_error("model"))
    assert project_info.quota_scope == "project"
    assert project_info.quota_project_scope == api_keys._quota_project_scope("authorized-project-a")
    assert model_info.quota_scope == "model"
    assert model_info.quota_model == "model"
    assert "authorized-project-a" not in repr(project_info)
    assert api_keys.classify_error(FakeAPIError(429, status="RESOURCE_EXHAUSTED")).quota_scope == "unknown"


def test_untyped_quota_metric_and_limit_never_infer_project_scope():
    error = FakeAPIError(429, status="RESOURCE_EXHAUSTED", details={"error": {"details": [{
        "reason": "RESOURCE_EXHAUSTED",
        "metadata": {
            "quota_metric": "requests_per_minute_per_project",
            "quota_limit": "RequestsPerMinutePerProject",
        },
    }]}})
    info = api_keys.classify_error(error)
    assert info.category == "rate_limited"
    assert info.quota_scope == "unknown"
    assert info.quota_project_scope is None


@pytest.mark.parametrize(
    "reason,message,category",
    [
        ("SERVICE_DISABLED", "", "project_permission"),
        ("FAILED_PRECONDITION", "", "project_permission"),
        (None, "billing account is disabled", "billing"),
        (None, "project restricted", "project_permission"),
        (None, "content blocked by safety policy", "safety_rejection"),
    ],
)
def test_account_billing_and_safety_restrictions_never_classify_as_failover_quota(
    reason, message, category,
):
    error = FakeAPIError(
        429,
        status="RESOURCE_EXHAUSTED",
        reason=reason,
        message=message or "synthetic provider failure",
        details={"error": {"details": [{
            "@type": "type.googleapis.com/google.rpc.QuotaFailure",
            "violations": [{
                "subject": "project:authorized-project-a",
                "quotaMetric": "service/requests",
                "quotaId": "RequestsPerMinutePerProject",
            }],
        }]}},
    )
    assert api_keys.classify_error(error).category == category


def test_structured_quota_descriptions_can_only_make_classification_more_conservative():
    disabled = FakeAPIError(429, status="RESOURCE_EXHAUSTED", details={"error": {"details": [{
        "@type": "type.googleapis.com/google.rpc.QuotaFailure",
        "violations": [{
            "subject": "project:authorized-project-a",
            "quotaMetric": "service/requests",
            "quotaId": "RequestsPerMinutePerProject",
            "description": "Service disabled",
        }],
    }]}})
    daily = FakeAPIError(429, status="RESOURCE_EXHAUSTED", details={"error": {"details": [{
        "@type": "type.googleapis.com/google.rpc.QuotaFailure",
        "violations": [{
            "subject": "project:authorized-project-a",
            "quotaMetric": "service/requests",
            "quotaId": "RequestsPerMinutePerProject",
            "description": "Daily limit for requests exceeded",
        }],
    }]}})
    assert api_keys.classify_error(disabled).category == "project_permission"
    assert api_keys.classify_error(daily).category == "daily_quota"


def test_structured_restriction_description_overrides_invalid_key_signal(monkeypatch):
    write_keys([PRIMARY, SECONDARY], primary=PRIMARY)
    error = FakeAPIError(
        403,
        reason="API_KEY_INVALID",
        message="API key not valid; service disabled",
        details={"error": {"details": [{
            "@type": "type.googleapis.com/google.rpc.QuotaFailure",
            "violations": [{
                "subject": "project:authorized-project-a",
                "quotaMetric": "service/requests",
                "quotaId": "RequestsPerMinutePerProject",
                "description": "Service disabled",
            }],
        }]}},
    )
    assert api_keys.classify_error(error).category == "project_permission"
    calls, _, _ = install_sync_clients(monkeypatch, lambda *_: error)
    with pytest.raises(api_keys.GeminiRequestError) as raised:
        api_keys.generate_with_retry("model", "prompt")
    assert raised.value.category == "project_permission"
    assert [item[0] for item in calls] == [PRIMARY]


@pytest.mark.parametrize("overflow_location", ["violations", "details"])
def test_oversized_structured_quota_metadata_fails_closed(monkeypatch, overflow_location):
    write_keys(
        [PRIMARY, SECONDARY], primary=PRIMARY,
        quota_domains={PRIMARY: "authorized-project-a", SECONDARY: "authorized-project-b"},
        allow_independent=True,
    )
    project_violation = {
        "subject": "project:authorized-project-a",
        "quotaMetric": "generativelanguage.googleapis.com/generate_content_requests",
        "quotaId": "GenerateRequestsPerMinutePerProject",
    }
    unknown_violation = {
        "subject": "consumer:unrecognized-scope",
        "quotaMetric": "generativelanguage.googleapis.com/generate_content_requests",
        "quotaId": "GenerateRequestsPerMinute",
    }
    quota_failure = {
        "@type": "type.googleapis.com/google.rpc.QuotaFailure",
        "violations": [project_violation],
    }
    if overflow_location == "violations":
        quota_failure["violations"] = [project_violation] * 50 + [unknown_violation]
        structured_details = [quota_failure]
    else:
        unknown_failure = {
            "@type": "type.googleapis.com/google.rpc.QuotaFailure",
            "violations": [unknown_violation],
        }
        structured_details = [quota_failure] * 50 + [unknown_failure]
    error = FakeAPIError(
        429,
        status="RESOURCE_EXHAUSTED",
        details={"error": {"details": structured_details}},
    )
    info = api_keys.classify_error(error)
    assert info.category == "rate_limited"
    assert info.quota_scope == "unknown"

    calls, _, _ = install_sync_clients(monkeypatch, lambda *_: error)
    with pytest.raises(api_keys.GeminiRequestError):
        api_keys.generate_with_retry("model", "prompt")
    assert [item[0] for item in calls] == [PRIMARY]


@pytest.mark.parametrize(
    "updates",
    [
        {"quotaDimensions": None},
        {"quotaDimensions": []},
        {"quotaDimensions": {"location": 123}},
        {"quotaDimensions": {"model": None}},
        {"quotaDimensions": {"model": "model-a", "Model": "model-b"}},
        {"quotaId": "GenerateRequestsPerMinutePerProject",
         "quota_id": "GenerateRequestsPerDayPerProject"},
        {"quotaMetric": "service-a/requests", "quota_metric": "service-b/requests"},
        {"quotaDimensions": {"location": "us"},
         "quota_dimensions": {"location": "eu"}},
    ],
)
def test_malformed_or_conflicting_quota_metadata_stays_unknown(monkeypatch, updates):
    write_keys(
        [PRIMARY, SECONDARY], primary=PRIMARY,
        quota_domains={PRIMARY: "authorized-project-a", SECONDARY: "authorized-project-b"},
        allow_independent=True,
    )
    violation = {
        "subject": "project:authorized-project-a",
        "quotaMetric": "generativelanguage.googleapis.com/generate_content_requests",
        "quotaId": "GenerateRequestsPerMinutePerProject",
        **updates,
    }
    error = FakeAPIError(429, status="RESOURCE_EXHAUSTED", details={"error": {"details": [{
        "@type": "type.googleapis.com/google.rpc.QuotaFailure",
        "violations": [violation],
    }]}})
    info = api_keys.classify_error(error)
    assert info.category == "rate_limited"
    assert info.quota_scope == "unknown"
    calls, _, _ = install_sync_clients(monkeypatch, lambda *_: error)
    with pytest.raises(api_keys.GeminiRequestError):
        api_keys.generate_with_retry("model", "prompt")
    assert [item[0] for item in calls] == [PRIMARY]


def test_quota_failure_without_matching_project_subject_stays_unknown():
    error = FakeAPIError(429, status="RESOURCE_EXHAUSTED", details={"error": {"details": [{
        "@type": "type.googleapis.com/google.rpc.QuotaFailure",
        "violations": [{
            "subject": "user:synthetic-user",
            "quotaMetric": "generativelanguage.googleapis.com/generate_content_requests",
            "quotaId": "GenerateRequestsPerMinutePerProject",
        }],
    }]}})
    assert api_keys.classify_error(error).quota_scope == "unknown"


def test_message_fallback_is_narrow_and_never_echoed():
    invalid_key = RuntimeError("API key not valid: SYNTHETIC_SECRET_SENTINEL")
    assert api_keys.classify_error(invalid_key).credential_specific
    assert "SYNTHETIC_SECRET_SENTINEL" not in api_keys.safe_error_message(invalid_key)
    unknown = RuntimeError("opaque payload SYNTHETIC_SECRET_SENTINEL")
    assert api_keys.classify_error(unknown).category == "unknown"
    assert "SYNTHETIC_SECRET_SENTINEL" not in api_keys.safe_error_message(unknown)


def test_google_genai_structured_exception_classification():
    from google.genai import errors

    error = errors.ClientError(401, {
        "error": {"code": 401, "message": "synthetic", "status": "UNAUTHENTICATED"}
    })
    info = api_keys.classify_error(error)
    assert info.category == "authentication"
    assert info.status_code == 401
    assert info.credential_specific


def test_exception_group_uses_structured_child_without_leaking_group_payload():
    grouped = ExceptionGroup(
        "synthetic group",
        [RuntimeError("outer opaque"), FakeAPIError(401, status="UNAUTHENTICATED")],
    )
    info = api_keys.classify_error(grouped)
    assert info.category == "authentication"
    assert "outer opaque" not in info.summary


# Switching, quota scope, and bounded retries ----------------------------------


def test_healthy_primary_succeeds_without_switching_or_sdk_retries(monkeypatch):
    write_keys([PRIMARY, SECONDARY], primary=PRIMARY)
    calls, clients, disposed = install_sync_clients(monkeypatch, lambda *_: response("primary"))
    result = api_keys.generate_with_retry("model", "safe prompt")
    assert result.text == "primary"
    assert [item[0] for item in calls] == [PRIMARY]
    assert len(clients) == 1 and disposed == [PRIMARY]


def test_credential_specific_auth_failure_uses_fallback_and_closes_both_clients(monkeypatch):
    write_keys([PRIMARY, SECONDARY], primary=PRIMARY)

    def handler(key, _kwargs):
        if key == PRIMARY:
            return FakeAPIError(401, status="UNAUTHENTICATED")
        return response("fallback")

    calls, clients, disposed = install_sync_clients(monkeypatch, handler)
    result = api_keys.generate_with_retry("model", "safe prompt")
    assert result.text == "fallback"
    assert [item[0] for item in calls] == [PRIMARY, SECONDARY]
    assert disposed == [PRIMARY, SECONDARY]
    assert all(client.closed for client in clients)


def test_multiple_invalid_credentials_are_attempted_once_then_cool_down(monkeypatch):
    write_keys([PRIMARY, SECONDARY, THIRD], primary=PRIMARY)
    calls, _, disposed = install_sync_clients(
        monkeypatch,
        lambda *_: FakeAPIError(401, status="UNAUTHENTICATED"),
    )
    with pytest.raises(api_keys.FailoverUnavailableError) as raised:
        api_keys.generate_with_retry("model", "safe prompt")
    assert [item[0] for item in calls] == [PRIMARY, SECONDARY, THIRD]
    assert len(disposed) == 3
    assert raised.value.retry_at is not None
    assert "AIza" not in str(raised.value)
    # Further callers fail fast while the cooldown is active.
    with pytest.raises(api_keys.FailoverUnavailableError):
        api_keys.generate_with_retry("model", "another safe prompt")
    assert len(calls) == 3


def test_project_permission_failure_does_not_rotate(monkeypatch):
    write_keys([PRIMARY, SECONDARY], primary=PRIMARY)
    calls, _, _ = install_sync_clients(
        monkeypatch,
        lambda *_: FakeAPIError(403, status="PERMISSION_DENIED"),
    )
    with pytest.raises(api_keys.GeminiRequestError) as raised:
        api_keys.generate_with_retry("model", "prompt")
    assert raised.value.category == "project_permission"
    assert [item[0] for item in calls] == [PRIMARY]


@pytest.mark.parametrize(
    "code,reason",
    [
        (401, "API_KEY_SERVICE_BLOCKED"),
        (403, "API_KEY_SERVICE_BLOCKED"),
        (429, "API_KEY_SERVICE_BLOCKED"),
        (403, "API_KEY_IP_ADDRESS_BLOCKED"),
        (403, "API_KEY_HTTP_REFERRER_BLOCKED"),
    ],
)
def test_explicit_api_key_restrictions_do_not_rotate_credentials(monkeypatch, code, reason):
    write_keys([PRIMARY, SECONDARY], primary=PRIMARY)

    def handler(key, _kwargs):
        if key == PRIMARY:
            return FakeAPIError(code, reason=reason)
        return response("must not bypass the restriction")

    calls, _, _ = install_sync_clients(monkeypatch, handler)
    with pytest.raises(api_keys.GeminiRequestError) as raised:
        api_keys.generate_with_retry("model", "prompt")
    assert raised.value.category == "project_permission"
    assert [item[0] for item in calls] == [PRIMARY]


def test_bare_401_without_key_specific_reason_does_not_rotate(monkeypatch):
    write_keys([PRIMARY, SECONDARY], primary=PRIMARY)
    calls, _, _ = install_sync_clients(
        monkeypatch, lambda *_: FakeAPIError(401, message="unauthorized"),
    )
    with pytest.raises(api_keys.GeminiRequestError) as raised:
        api_keys.generate_with_retry("model", "prompt")
    assert raised.value.category == "authentication"
    assert [item[0] for item in calls] == [PRIMARY]


def test_explicit_invalid_key_reason_may_fail_over(monkeypatch):
    write_keys([PRIMARY, SECONDARY], primary=PRIMARY)

    def handler(key, _kwargs):
        if key == PRIMARY:
            return FakeAPIError(403, reason="API_KEY_INVALID")
        return response("valid fallback")

    calls, _, _ = install_sync_clients(monkeypatch, handler)
    assert api_keys.generate_with_retry("model", "prompt").text == "valid fallback"
    assert [item[0] for item in calls] == [PRIMARY, SECONDARY]


def test_429_does_not_rotate_unknown_shared_project_quota(monkeypatch):
    write_keys([PRIMARY, SECONDARY], primary=PRIMARY)
    calls, _, _ = install_sync_clients(
        monkeypatch,
        lambda *_: FakeAPIError(429, status="RESOURCE_EXHAUSTED"),
    )
    with pytest.raises(api_keys.GeminiRequestError) as raised:
        api_keys.generate_with_retry("model", "prompt")
    assert raised.value.category == "rate_limited"
    assert [item[0] for item in calls] == [PRIMARY]
    with pytest.raises(api_keys.FailoverUnavailableError):
        api_keys.generate_with_retry("model", "next prompt")
    assert len(calls) == 1


def test_known_shared_domain_quota_cools_every_key_in_that_domain(monkeypatch):
    write_keys(
        [PRIMARY, SECONDARY], primary=PRIMARY,
        quota_domains={PRIMARY: "same-project", SECONDARY: "same-project"},
        allow_independent=True,
    )
    calls, _, _ = install_sync_clients(
        monkeypatch, lambda *_: quota_error("project", project_id="same-project"),
    )
    with pytest.raises(api_keys.GeminiRequestError) as raised:
        api_keys.generate_with_retry("model", "prompt")
    assert raised.value.category == "rate_limited"
    assert [item[0] for item in calls] == [PRIMARY]
    with pytest.raises(api_keys.FailoverUnavailableError):
        api_keys.generate_with_retry("model", "another prompt")
    assert len(calls) == 1


def test_independent_authorized_domains_allow_structured_project_quota_failover(monkeypatch):
    write_keys(
        [PRIMARY, SECONDARY], primary=PRIMARY,
        quota_domains={PRIMARY: "authorized-project-a", SECONDARY: "authorized-project-b"},
        allow_independent=True,
    )

    def handler(key, _kwargs):
        if key == PRIMARY:
            return quota_error("project")
        return response("independent domain result")

    calls, _, _ = install_sync_clients(monkeypatch, handler)
    result = api_keys.generate_with_retry("model", "prompt")
    assert result.text == "independent domain result"
    assert [item[0] for item in calls] == [PRIMARY, SECONDARY]


@pytest.mark.parametrize(
    "keys,quota_domains,expected_calls,should_succeed",
    [
        (
            [PRIMARY, SECONDARY, THIRD],
            {PRIMARY: "authorized-project-a", THIRD: "authorized-project-b"},
            [PRIMARY, THIRD],
            True,
        ),
        (
            [PRIMARY, SECONDARY],
            {PRIMARY: "authorized-project-a"},
            [PRIMARY],
            False,
        ),
    ],
)
def test_mapped_project_quota_skips_unmapped_credentials(
    monkeypatch, keys, quota_domains, expected_calls, should_succeed,
):
    """An unmapped key is never treated as independent from a mapped quota."""
    write_keys(
        keys, primary=PRIMARY, quota_domains=quota_domains, allow_independent=True,
    )

    def handler(key, _kwargs):
        if key == PRIMARY:
            return quota_error("project", project_id="authorized-project-a")
        return response("mapped fallback only")

    calls, _, _ = install_sync_clients(monkeypatch, handler)
    if should_succeed:
        assert api_keys.generate_with_retry("model", "prompt").text == "mapped fallback only"
    else:
        with pytest.raises(api_keys.GeminiRequestError) as raised:
            api_keys.generate_with_retry("model", "prompt")
        assert raised.value.category == "rate_limited"
    assert [item[0] for item in calls] == expected_calls


def test_unmapped_origin_quota_cannot_fail_over_to_a_mapped_key(monkeypatch):
    write_keys(
        [PRIMARY, SECONDARY], primary=PRIMARY,
        quota_domains={SECONDARY: "authorized-project-b"},
        allow_independent=True,
    )
    calls, _, _ = install_sync_clients(
        monkeypatch,
        lambda *_: quota_error("project", project_id="authorized-project-a"),
    )
    with pytest.raises(api_keys.GeminiRequestError) as raised:
        api_keys.generate_with_retry("model", "prompt")
    assert raised.value.category == "rate_limited"
    assert [item[0] for item in calls] == [PRIMARY]
    with pytest.raises(api_keys.FailoverUnavailableError):
        api_keys.generate_with_retry("model", "again")
    assert len(calls) == 1


def test_unmapped_key_stays_blocked_after_each_mapped_domain_exhausts(monkeypatch):
    write_keys(
        [PRIMARY, SECONDARY, THIRD], primary=PRIMARY,
        quota_domains={PRIMARY: "authorized-project-a", SECONDARY: "authorized-project-b"},
        allow_independent=True,
    )

    def handler(key, _kwargs):
        if key == PRIMARY:
            return quota_error("project", project_id="authorized-project-a")
        if key == SECONDARY:
            return quota_error("project", project_id="authorized-project-b")
        return response("unmapped key must not be attempted")

    calls, _, _ = install_sync_clients(monkeypatch, handler)
    with pytest.raises(api_keys.GeminiRequestError) as raised:
        api_keys.generate_with_retry("model", "prompt")
    assert raised.value.category == "rate_limited"
    assert [item[0] for item in calls] == [PRIMARY, SECONDARY]


def test_async_project_quota_failover_skips_unmapped_key(monkeypatch):
    write_keys(
        [PRIMARY, SECONDARY, THIRD], primary=PRIMARY,
        quota_domains={PRIMARY: "authorized-project-a", THIRD: "authorized-project-b"},
        allow_independent=True,
    )

    async def handler(key, _kwargs):
        if key == PRIMARY:
            return quota_error("project", project_id="authorized-project-a")
        return response("async mapped fallback")

    calls, _, _ = install_async_clients(monkeypatch, handler)
    result = asyncio.run(api_keys.aio_generate("model", "prompt"))
    assert result.text == "async mapped fallback"
    assert [item[0] for item in calls] == [PRIMARY, THIRD]


def test_explicit_domains_do_not_fail_over_without_policy_opt_in(monkeypatch):
    write_keys(
        [PRIMARY, SECONDARY], primary=PRIMARY,
        quota_domains={PRIMARY: "authorized-project-a", SECONDARY: "authorized-project-b"},
    )
    calls, _, _ = install_sync_clients(monkeypatch, lambda *_: quota_error("project"))
    with pytest.raises(api_keys.GeminiRequestError) as raised:
        api_keys.generate_with_retry("model", "prompt")
    assert raised.value.category == "rate_limited"
    assert [item[0] for item in calls] == [PRIMARY]
    with pytest.raises(api_keys.FailoverUnavailableError):
        api_keys.generate_with_retry("model", "again")
    assert len(calls) == 1


def test_unstructured_429_stays_global_even_when_domains_are_configured(monkeypatch):
    write_keys(
        [PRIMARY, SECONDARY], primary=PRIMARY,
        quota_domains={PRIMARY: "authorized-project-a", SECONDARY: "authorized-project-b"},
        allow_independent=True,
    )
    calls, _, _ = install_sync_clients(
        monkeypatch, lambda *_: FakeAPIError(429, status="RESOURCE_EXHAUSTED"),
    )
    with pytest.raises(api_keys.GeminiRequestError):
        api_keys.generate_with_retry("model", "prompt")
    assert [item[0] for item in calls] == [PRIMARY]


def test_quota_project_mismatch_never_uses_configured_domain_failover(monkeypatch):
    write_keys(
        [PRIMARY, SECONDARY], primary=PRIMARY,
        quota_domains={PRIMARY: "authorized-project-a", SECONDARY: "authorized-project-b"},
        allow_independent=True,
    )
    calls, _, _ = install_sync_clients(
        monkeypatch,
        lambda *_: quota_error("project", project_id="different-provider-project"),
    )
    with pytest.raises(api_keys.GeminiRequestError) as raised:
        api_keys.generate_with_retry("model", "prompt")
    assert raised.value.category == "rate_limited"
    assert [item[0] for item in calls] == [PRIMARY]
    with pytest.raises(api_keys.FailoverUnavailableError):
        api_keys.generate_with_retry("model", "again")
    assert len(calls) == 1


def test_conflicting_quota_violations_remain_unknown_and_global(monkeypatch):
    write_keys(
        [PRIMARY, SECONDARY], primary=PRIMARY,
        quota_domains={PRIMARY: "authorized-project-a", SECONDARY: "authorized-project-b"},
        allow_independent=True,
    )
    error = FakeAPIError(429, status="RESOURCE_EXHAUSTED", details={"error": {"details": [{
        "@type": "type.googleapis.com/google.rpc.QuotaFailure",
        "violations": [
            {
                "subject": "project:authorized-project-a",
                "quotaMetric": "service/requests",
                "quotaId": "RequestsPerMinutePerProject",
            },
            {
                "subject": "project:authorized-project-a",
                "quotaMetric": "service/requests",
                "quotaId": "RequestsPerDayPerProject",
            },
        ],
    }]}})
    assert api_keys.classify_error(error).quota_scope == "daily"
    calls, _, _ = install_sync_clients(monkeypatch, lambda *_: error)
    with pytest.raises(api_keys.GeminiRequestError):
        api_keys.generate_with_retry("model", "prompt")
    assert [item[0] for item in calls] == [PRIMARY]


def test_model_quota_dimension_mismatch_never_switches_projects(monkeypatch):
    from config.models import MODEL_FLASH

    write_keys(
        [PRIMARY, SECONDARY], primary=PRIMARY,
        quota_domains={PRIMARY: "authorized-project-a", SECONDARY: "authorized-project-b"},
        allow_independent=True,
    )
    calls, _, _ = install_sync_clients(
        monkeypatch,
        lambda *_: quota_error(
            "model", project_id="authorized-project-a", model="different-model",
        ),
    )
    with pytest.raises(api_keys.GeminiRequestError):
        api_keys.generate_with_retry(MODEL_FLASH, "prompt")
    assert [item[0] for item in calls] == [PRIMARY]


def test_cross_domain_failover_honors_retry_after_before_follow_up(monkeypatch):
    clock = use_fake_clock(monkeypatch)
    write_keys(
        [PRIMARY, SECONDARY], primary=PRIMARY,
        quota_domains={PRIMARY: "authorized-project-a", SECONDARY: "authorized-project-b"},
        allow_independent=True,
    )
    outcomes = deque([quota_error("project", retry_after=2), response("after wait")])
    calls, _, _ = install_sync_clients(monkeypatch, lambda *_: outcomes.popleft())
    assert api_keys.generate_with_retry("model", "prompt").text == "after wait"
    assert [item[0] for item in calls] == [PRIMARY, SECONDARY]
    assert clock.sleeps == [2.0]


def test_daily_quota_never_uses_independent_domain_failover(monkeypatch):
    write_keys(
        [PRIMARY, SECONDARY], primary=PRIMARY,
        quota_domains={PRIMARY: "authorized-project-a", SECONDARY: "authorized-project-b"},
        allow_independent=True,
    )
    calls, _, _ = install_sync_clients(monkeypatch, lambda *_: quota_error("daily"))
    with pytest.raises(api_keys.GeminiRequestError) as raised:
        api_keys.generate_with_retry("model", "prompt")
    assert raised.value.category == "daily_quota"
    assert [item[0] for item in calls] == [PRIMARY]


def test_model_quota_circuit_is_model_specific_within_a_known_project(monkeypatch):
    from config.models import MODEL_FLASH, MODEL_FLASH_LITE

    write_keys(
        [PRIMARY, SECONDARY], primary=PRIMARY,
        quota_domains={PRIMARY: "same-project", SECONDARY: "same-project"},
        allow_independent=True,
    )

    def handler(_key, kwargs):
        if kwargs["model"] == MODEL_FLASH:
            return quota_error(
                "model", project_id="same-project", model=MODEL_FLASH,
            )
        return response("other model remains available")

    calls, _, _ = install_sync_clients(monkeypatch, handler)
    with pytest.raises(api_keys.GeminiRequestError) as raised:
        api_keys.generate_with_retry(MODEL_FLASH, "prompt")
    assert raised.value.category == "rate_limited"
    assert [item[1] for item in calls] == [MODEL_FLASH]
    assert api_keys.generate_with_retry(MODEL_FLASH_LITE, "prompt").text == "other model remains available"
    assert [item[1] for item in calls] == [MODEL_FLASH, MODEL_FLASH_LITE]
    with pytest.raises(api_keys.FailoverUnavailableError):
        api_keys.acquire_key(model=MODEL_FLASH)


def test_daily_quota_uses_long_shared_cooldown_without_key_rotation(monkeypatch):
    clock = use_fake_clock(monkeypatch)
    write_keys([PRIMARY, SECONDARY], primary=PRIMARY)
    error = FakeAPIError(429, message="Daily quota exhausted", status="RESOURCE_EXHAUSTED")
    calls, _, _ = install_sync_clients(monkeypatch, lambda *_: error)
    with pytest.raises(api_keys.GeminiRequestError) as raised:
        api_keys.generate_with_retry("model", "prompt")
    assert raised.value.category == "daily_quota"
    assert len(calls) == 1 and calls[0][0] == PRIMARY
    assert raised.value.retry_after >= api_keys.RESET_COOLDOWN - 0.01
    assert clock.sleeps == []


def test_retry_after_delta_is_respected_and_retries_only_same_quota_domain(monkeypatch):
    clock = use_fake_clock(monkeypatch)
    write_keys([PRIMARY, SECONDARY], primary=PRIMARY)
    outcomes = deque([
        FakeAPIError(429, status="RESOURCE_EXHAUSTED",
                     response=SimpleNamespace(headers={"Retry-After": "2"})),
        response("after provider delay"),
    ])
    calls, _, _ = install_sync_clients(monkeypatch, lambda *_: outcomes.popleft())
    result = api_keys.generate_with_retry("model", "prompt")
    assert result.text == "after provider delay"
    assert [item[0] for item in calls] == [PRIMARY, PRIMARY]
    assert clock.sleeps == [2.0]


def test_retry_after_absolute_http_date_uses_wall_clock_correctly(monkeypatch):
    clock = use_fake_clock(monkeypatch)
    write_keys([PRIMARY], primary=PRIMARY)
    retry_date = format_datetime(
        datetime.fromtimestamp(clock.wall + 4, tz=timezone.utc), usegmt=True,
    )
    outcomes = deque([
        FakeAPIError(429, status="RESOURCE_EXHAUSTED",
                     response=SimpleNamespace(headers={"Retry-After": retry_date})),
        response("recovered"),
    ])
    calls, _, _ = install_sync_clients(monkeypatch, lambda *_: outcomes.popleft())
    assert api_keys.generate_with_retry("model", "prompt").text == "recovered"
    assert len(calls) == 2
    assert clock.sleeps == [4.0]


def test_structured_google_retry_info_is_honored_for_server_error(monkeypatch):
    clock = use_fake_clock(monkeypatch)
    write_keys([PRIMARY], primary=PRIMARY)
    outcomes = deque([
        FakeAPIError(503, status="UNAVAILABLE", details={
            "error": {"details": [{
                "@type": "type.googleapis.com/google.rpc.RetryInfo",
                "retryDelay": "3.5s",
            }]}
        }),
        response("recovered"),
    ])
    calls, _, _ = install_sync_clients(monkeypatch, lambda *_: outcomes.popleft())
    assert api_keys.generate_with_retry("model", "prompt").text == "recovered"
    assert clock.sleeps == [3.5]
    assert [item[0] for item in calls] == [PRIMARY, PRIMARY]


def test_invalid_retry_after_is_not_treated_as_a_zero_delay(monkeypatch):
    clock = use_fake_clock(monkeypatch)
    write_keys([PRIMARY, SECONDARY], primary=PRIMARY)
    calls, _, _ = install_sync_clients(
        monkeypatch,
        lambda *_: FakeAPIError(429, status="RESOURCE_EXHAUSTED",
                               response=SimpleNamespace(headers={"Retry-After": "tomorrow-ish"})),
    )
    with pytest.raises(api_keys.GeminiRequestError):
        api_keys.generate_with_retry("model", "prompt")
    assert len(calls) == 1
    assert clock.sleeps == []


def test_transient_exponential_backoff_and_jitter_bounds(monkeypatch):
    clock = use_fake_clock(monkeypatch)
    write_keys([PRIMARY], primary=PRIMARY)
    outcomes = deque([FakeAPIError(503), response("ok")])
    calls, _, _ = install_sync_clients(monkeypatch, lambda *_: outcomes.popleft())
    assert api_keys.generate_with_retry("model", "prompt").text == "ok"
    assert len(calls) == 2
    assert 0.25 <= clock.sleeps[0] <= 0.5
    bounds = []
    monkeypatch.setattr(api_keys, "_uniform", lambda low, high: bounds.append((low, high)) or low)
    assert api_keys._backoff_delay(1) == 0.5
    assert bounds == [(0.5, 1.0)]


def test_primary_model_overload_fallback_is_bounded_and_same_key(monkeypatch):
    from config.models import MODEL_FLASH, MODEL_FLASH_LITE

    clock = use_fake_clock(monkeypatch)
    write_keys([PRIMARY], primary=PRIMARY)
    outcomes = deque([
        FakeAPIError(503, status="UNAVAILABLE", message="model is overloaded"),
        FakeAPIError(503, status="UNAVAILABLE", message="model is overloaded"),
        response("lite response"),
    ])
    calls, _, disposed = install_sync_clients(monkeypatch, lambda *_: outcomes.popleft())
    result = api_keys.generate_with_retry(
        MODEL_FLASH, "safe prompt", fallback_model=MODEL_FLASH_LITE,
    )
    assert result.text == "lite response"
    assert [item[1] for item in calls] == [MODEL_FLASH, MODEL_FLASH, MODEL_FLASH_LITE]
    assert [item[0] for item in calls] == [PRIMARY, PRIMARY, PRIMARY]
    assert len(disposed) == 3
    assert clock.sleeps == [0.375]


def test_model_fallback_is_disabled_by_default_even_for_model_overload(monkeypatch):
    from config.models import MODEL_FLASH

    write_keys([PRIMARY], primary=PRIMARY)
    calls, _, _ = install_sync_clients(
        monkeypatch,
        lambda *_: FakeAPIError(503, status="UNAVAILABLE", message="model overloaded"),
    )
    with pytest.raises(api_keys.GeminiRequestError) as raised:
        api_keys.generate_with_retry(MODEL_FLASH, "plain text")
    assert raised.value.category == "model_overloaded"
    assert len(calls) == 2
    assert [item[1] for item in calls] == [MODEL_FLASH, MODEL_FLASH]


def test_provider_wide_overload_does_not_trigger_model_or_key_switch(monkeypatch):
    from config.models import MODEL_FLASH, MODEL_FLASH_LITE

    write_keys([PRIMARY, SECONDARY], primary=PRIMARY)
    calls, _, _ = install_sync_clients(
        monkeypatch, lambda *_: FakeAPIError(503, status="UNAVAILABLE"),
    )
    with pytest.raises(api_keys.GeminiRequestError) as raised:
        api_keys.generate_with_retry(
            MODEL_FLASH, "plain text", fallback_model=MODEL_FLASH_LITE,
        )
    assert raised.value.category == "provider_unavailable"
    assert len(calls) == 2
    assert [item[0] for item in calls] == [PRIMARY, PRIMARY]
    assert [item[1] for item in calls] == [MODEL_FLASH, MODEL_FLASH]


@pytest.mark.parametrize(
    "contents,config",
    [([object(), "image"], None), ("plain text", {"response_mime_type": "application/json"})],
)
def test_model_fallback_is_rejected_for_modal_or_configured_requests(monkeypatch, contents, config):
    from config.models import MODEL_FLASH, MODEL_FLASH_LITE

    write_keys([PRIMARY], primary=PRIMARY)
    calls, _, _ = install_sync_clients(
        monkeypatch,
        lambda *_: FakeAPIError(503, status="UNAVAILABLE", message="model overloaded"),
    )
    with pytest.raises(api_keys.GeminiRequestError) as raised:
        api_keys.generate_with_retry(
            MODEL_FLASH, contents, config=config, fallback_model=MODEL_FLASH_LITE,
        )
    assert raised.value.category == "model_overloaded"
    assert len(calls) == 2
    assert [item[1] for item in calls] == [MODEL_FLASH, MODEL_FLASH]


def test_explicit_max_attempts_caps_application_retries(monkeypatch):
    clock = use_fake_clock(monkeypatch)
    write_keys([PRIMARY, SECONDARY], primary=PRIMARY)
    calls, _, _ = install_sync_clients(monkeypatch, lambda *_: FakeAPIError(503))
    with pytest.raises(api_keys.GeminiRequestError) as raised:
        api_keys.generate_with_retry("model", "prompt", max_attempts=1)
    assert raised.value.category == "provider_unavailable"
    assert len(calls) == 1
    assert clock.sleeps == []


def test_total_elapsed_budget_bounds_timeout_and_backoff(monkeypatch):
    clock = use_fake_clock(monkeypatch)
    write_keys([PRIMARY], primary=PRIMARY)
    calls, clients, _ = install_sync_clients(monkeypatch, lambda *_: FakeAPIError(503))
    with pytest.raises(api_keys.GeminiRequestError) as raised:
        api_keys.generate_with_retry("model", "prompt", timeout_ms=9000, total_timeout_ms=200)
    assert raised.value.category == "provider_unavailable"
    assert len(calls) == 1
    assert clients[0].timeout_ms == 200
    assert clock.sleeps == []


def test_total_deadline_includes_synchronous_client_creation(monkeypatch):
    clock = use_fake_clock(monkeypatch)
    write_keys([PRIMARY], primary=PRIMARY)
    calls, clients, disposed = install_sync_clients(monkeypatch, lambda *_: response())
    original_factory = api_keys.create_client

    def slow_factory(*args, **kwargs):
        client = original_factory(*args, **kwargs)
        clock.mono += 0.11
        clock.wall += 0.11
        return client

    monkeypatch.setattr(api_keys, "create_client", slow_factory)
    with pytest.raises(api_keys.GeminiRequestError) as raised:
        api_keys.generate_with_retry("model", "prompt", total_timeout_ms=100)
    assert raised.value.category == "deadline_exceeded"
    assert calls == []
    assert len(clients) == 1 and disposed == [PRIMARY]


def test_total_deadline_includes_synchronous_client_cleanup(monkeypatch):
    clock = use_fake_clock(monkeypatch)
    write_keys([PRIMARY], primary=PRIMARY)
    _, _, _ = install_sync_clients(monkeypatch, lambda *_: response())
    closed = []

    def slow_close(client):
        closed.append(client.key)
        clock.mono += 0.11
        clock.wall += 0.11

    monkeypatch.setattr(api_keys, "close_sync_client", slow_close)
    with pytest.raises(api_keys.GeminiRequestError) as raised:
        api_keys.generate_with_retry("model", "prompt", total_timeout_ms=100)
    assert raised.value.category == "deadline_exceeded"
    assert closed == [PRIMARY]


def test_async_deadline_includes_synchronous_client_creation(monkeypatch):
    clock = use_fake_clock(monkeypatch)
    write_keys([PRIMARY], primary=PRIMARY)
    calls, clients, disposed = install_async_clients(monkeypatch, lambda *_: response())
    original_factory = api_keys.create_client

    def slow_factory(*args, **kwargs):
        client = original_factory(*args, **kwargs)
        clock.mono += 0.11
        clock.wall += 0.11
        return client

    monkeypatch.setattr(api_keys, "create_client", slow_factory)
    with pytest.raises(api_keys.GeminiRequestError) as raised:
        asyncio.run(api_keys.aio_generate("model", "prompt", total_timeout_ms=100))
    assert raised.value.category == "deadline_exceeded"
    assert calls == []
    assert len(clients) == 1 and disposed == [PRIMARY]


def test_total_deadline_includes_credential_selection_and_releases_probe(monkeypatch):
    clock = use_fake_clock(monkeypatch)
    write_keys([PRIMARY], primary=PRIMARY)
    lease = api_keys.acquire_key()
    api_keys.report_api_failure(lease, FakeAPIError(401, status="UNAUTHENTICATED"))
    clock.mono += api_keys.AUTH_FAILURE_COOLDOWN + 0.1
    clock.wall += api_keys.AUTH_FAILURE_COOLDOWN + 0.1
    calls, _, _ = install_sync_clients(monkeypatch, lambda *_: response())
    original_select = api_keys._select_key

    def slow_select(*args, **kwargs):
        selected = original_select(*args, **kwargs)
        clock.mono += 0.11
        clock.wall += 0.11
        return selected

    monkeypatch.setattr(api_keys, "_select_key", slow_select)
    with pytest.raises(api_keys.GeminiRequestError) as raised:
        api_keys.generate_with_retry("model", "prompt", total_timeout_ms=100)
    assert raised.value.category == "deadline_exceeded"
    assert calls == []
    with pytest.raises(api_keys.FailoverUnavailableError):
        api_keys.acquire_key()
    clock.mono += 1.1
    clock.wall += 1.1
    assert api_keys.acquire_key().key_probe


def test_late_synchronous_success_is_discarded_after_deadline(monkeypatch):
    clock = use_fake_clock(monkeypatch)
    write_keys([PRIMARY], primary=PRIMARY)

    def late_response(_key, _kwargs):
        clock.mono += 0.2
        clock.wall += 0.2
        return response("late")

    calls, _, disposed = install_sync_clients(monkeypatch, late_response)
    with pytest.raises(api_keys.GeminiRequestError) as raised:
        api_keys.generate_with_retry("model", "prompt", total_timeout_ms=100)
    assert raised.value.category == "deadline_exceeded"
    assert len(calls) == 1
    assert disposed == [PRIMARY]


def test_retry_after_longer_than_remaining_budget_is_not_violated(monkeypatch):
    clock = use_fake_clock(monkeypatch)
    write_keys([PRIMARY, SECONDARY], primary=PRIMARY)
    calls, _, _ = install_sync_clients(
        monkeypatch,
        lambda *_: FakeAPIError(429, status="RESOURCE_EXHAUSTED",
                               response=SimpleNamespace(headers={"Retry-After": "20"})),
    )
    with pytest.raises(api_keys.GeminiRequestError) as raised:
        api_keys.generate_with_retry("model", "prompt", total_timeout_ms=1000)
    assert raised.value.category == "rate_limited"
    assert len(calls) == 1
    assert clock.sleeps == []
    assert raised.value.retry_after >= 20


def test_500_502_503_504_are_provider_errors_and_5xx_never_rotate_keys():
    write_keys([PRIMARY, SECONDARY], primary=PRIMARY)
    for status in (500, 502, 503, 504):
        info = api_keys.classify_error(FakeAPIError(status))
        assert info.category == "provider_unavailable"
        assert info.retryable


def test_network_reset_and_timeout_retry_same_key_only(monkeypatch):
    clock = use_fake_clock(monkeypatch)
    write_keys([PRIMARY, SECONDARY], primary=PRIMARY)
    outcomes = deque([ConnectionResetError("synthetic reset"), response("ok")])
    calls, _, _ = install_sync_clients(monkeypatch, lambda *_: outcomes.popleft())
    assert api_keys.generate_with_retry("model", "prompt").text == "ok"
    assert [item[0] for item in calls] == [PRIMARY, PRIMARY]
    assert len(clock.sleeps) == 1


def test_invalid_model_safety_and_unknown_errors_do_not_rotate_or_fallback(monkeypatch):
    from config.models import MODEL_FLASH

    cases = [
        FakeAPIError(404, status="NOT_FOUND", message="model not found"),
        FakeAPIError(400, reason="SAFETY"),
        RuntimeError("opaque synthetic failure"),
    ]
    current = {"error": cases[0]}
    write_keys([PRIMARY, SECONDARY], primary=PRIMARY)
    calls, _, _ = install_sync_clients(monkeypatch, lambda *_: current["error"])
    for error in cases:
        current["error"] = error
        with pytest.raises(api_keys.GeminiRequestError):
            api_keys.generate_with_retry(MODEL_FLASH, "prompt")
    assert [item[0] for item in calls] == [PRIMARY, PRIMARY, PRIMARY]


def test_unknown_and_terminal_errors_are_not_key_health_failures():
    for error, category in (
        (FakeAPIError(402, status="PAYMENT_REQUIRED"), "billing"),
        (FakeAPIError(400, status="INVALID_ARGUMENT"), "invalid_request"),
        (FakeAPIError(403, status="PERMISSION_DENIED"), "project_permission"),
        (RuntimeError("opaque"), "unknown"),
    ):
        info = api_keys.classify_error(error)
        assert info.category == category
        assert not info.credential_specific


# Health recovery, stale events, and state persistence -------------------------


def test_auth_cooldown_uses_monotonic_time_and_recovers_with_one_probe(monkeypatch):
    clock = use_fake_clock(monkeypatch)
    write_keys([PRIMARY], primary=PRIMARY)
    first = api_keys.acquire_key()
    api_keys.report_api_failure(first, FakeAPIError(401, status="UNAUTHENTICATED"))
    with pytest.raises(api_keys.FailoverUnavailableError):
        api_keys.acquire_key()
    clock.mono += api_keys.AUTH_FAILURE_COOLDOWN
    clock.wall += api_keys.AUTH_FAILURE_COOLDOWN
    probe = api_keys.acquire_key()
    assert probe.key == PRIMARY and probe.key_probe
    with pytest.raises(api_keys.FailoverUnavailableError):
        api_keys.acquire_key()
    api_keys.report_api_success(probe)
    recovered = api_keys.acquire_key()
    assert recovered.key == PRIMARY and not recovered.key_probe


def test_stale_success_cannot_reset_a_newer_authentication_failure(monkeypatch):
    write_keys([PRIMARY], primary=PRIMARY)
    stale = api_keys.acquire_key()
    api_keys.report_api_failure(stale, FakeAPIError(401, status="UNAUTHENTICATED"))
    api_keys.report_api_success(stale)
    with pytest.raises(api_keys.FailoverUnavailableError):
        api_keys.acquire_key()


def test_half_open_probe_is_single_flight_across_threads(monkeypatch):
    clock = use_fake_clock(monkeypatch)
    write_keys([PRIMARY], primary=PRIMARY)
    lease = api_keys.acquire_key()
    api_keys.report_api_failure(lease, FakeAPIError(401, status="UNAUTHENTICATED"))
    clock.mono += api_keys.AUTH_FAILURE_COOLDOWN
    clock.wall += api_keys.AUTH_FAILURE_COOLDOWN
    probe = api_keys.acquire_key()
    errors = []

    def select():
        try:
            return api_keys.acquire_key()
        except api_keys.FailoverUnavailableError as error:
            errors.append(error)
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: select(), range(4)))
    assert results == [None] * 4
    assert len(errors) == 4
    api_keys.report_api_success(probe)
    assert api_keys.acquire_key().key == PRIMARY


def test_terminal_response_releases_expired_auth_probe(monkeypatch):
    clock = use_fake_clock(monkeypatch)
    write_keys([PRIMARY], primary=PRIMARY)
    lease = api_keys.acquire_key()
    api_keys.report_api_failure(lease, FakeAPIError(401, status="UNAUTHENTICATED"))
    clock.mono += api_keys.AUTH_FAILURE_COOLDOWN + 0.1
    clock.wall += api_keys.AUTH_FAILURE_COOLDOWN + 0.1
    probe = api_keys.acquire_key()
    assert probe.key_probe

    api_keys.report_api_failure(
        probe, FakeAPIError(400, status="INVALID_ARGUMENT"),
    )
    recovered = api_keys.acquire_key()
    assert recovered.key == PRIMARY
    assert not recovered.key_probe


def test_terminal_response_releases_expired_provider_probe(monkeypatch):
    clock = use_fake_clock(monkeypatch)
    write_keys([PRIMARY], primary=PRIMARY)
    lease = api_keys.acquire_key()
    failure = api_keys.report_api_failure(lease, FakeAPIError(503, status="UNAVAILABLE"))
    delay = failure.retry_after_s
    assert delay is not None
    clock.mono += delay + 0.1
    clock.wall += delay + 0.1
    probe = api_keys.acquire_key()
    assert probe.provider_probe

    api_keys.report_api_failure(
        probe, FakeAPIError(400, status="INVALID_ARGUMENT"),
    )
    recovered = api_keys.acquire_key()
    assert recovered.key == PRIMARY
    assert not recovered.provider_probe


def test_auth_failure_during_quota_probe_keeps_shared_gate_and_does_not_rotate(monkeypatch):
    clock = use_fake_clock(monkeypatch)
    write_keys(
        [PRIMARY, SECONDARY], primary=PRIMARY,
        quota_domains={PRIMARY: "authorized-project-a", SECONDARY: "authorized-project-b"},
        allow_independent=True,
    )
    lease = api_keys.acquire_key()
    failure = api_keys.report_api_failure(
        lease, FakeAPIError(429, status="RESOURCE_EXHAUSTED"),
    )
    delay = failure.retry_after_s
    assert delay is not None
    clock.mono += delay + 0.1
    clock.wall += delay + 0.1
    probe = api_keys.acquire_key()
    assert probe.key == PRIMARY and probe.quota_probe

    api_keys.report_api_failure(
        probe, FakeAPIError(401, status="UNAUTHENTICATED"),
    )
    with pytest.raises(api_keys.FailoverUnavailableError):
        api_keys.acquire_key()


def test_shared_quota_gate_owner_persists_as_hashed_identity_only(monkeypatch):
    clock = use_fake_clock(monkeypatch)
    write_keys(
        [PRIMARY, SECONDARY], primary=PRIMARY,
        quota_domains={PRIMARY: "authorized-project-a", SECONDARY: "authorized-project-b"},
        allow_independent=True,
    )
    lease = api_keys.acquire_key()
    api_keys.report_api_failure(lease, FakeAPIError(429, status="RESOURCE_EXHAUSTED"))
    state = Path(api_keys.STATE_PATH).read_text(encoding="utf-8")
    assert PRIMARY not in state
    assert "authorized-project-a" not in state
    assert api_keys._hash(PRIMARY) in state

    api_keys._reset_runtime_state()
    clock.mono += api_keys.RATE_LIMIT_COOLDOWN + 0.1
    clock.wall += api_keys.RATE_LIMIT_COOLDOWN + 0.1
    keys, domains, allow = api_keys._read_key_configuration()
    with pytest.raises(api_keys.FailoverUnavailableError):
        api_keys._select_key(
            keys, quota_domains=domains, allow_quota_failover=allow,
            exclude={api_keys._hash(PRIMARY)},
        )
    probe = api_keys.acquire_key()
    assert probe.key == PRIMARY and probe.quota_probe


def test_non_quota_failure_does_not_clear_half_open_shared_quota_gate(monkeypatch):
    clock = use_fake_clock(monkeypatch)
    write_keys([PRIMARY, SECONDARY], primary=PRIMARY)
    lease = api_keys.acquire_key()
    failure = api_keys.report_api_failure(
        lease, FakeAPIError(429, status="RESOURCE_EXHAUSTED"),
    )
    clock.mono += failure.retry_after_s + 0.1
    clock.wall += failure.retry_after_s + 0.1
    probe = api_keys.acquire_key()
    assert probe.quota_probe

    api_keys.report_api_failure(probe, FakeAPIError(400, status="INVALID_ARGUMENT"))
    with pytest.raises(api_keys.FailoverUnavailableError):
        api_keys.acquire_key()
    clock.mono += 1.1
    clock.wall += 1.1
    next_probe = api_keys.acquire_key()
    assert next_probe.key == PRIMARY and next_probe.quota_probe


def test_expired_unknown_quota_gate_probe_is_bound_to_origin_and_domain(monkeypatch):
    clock = use_fake_clock(monkeypatch)
    write_keys(
        [PRIMARY, SECONDARY], primary=PRIMARY,
        quota_domains={PRIMARY: "authorized-project-a", SECONDARY: "authorized-project-b"},
        allow_independent=True,
    )
    lease = api_keys.acquire_key()
    api_keys.report_api_failure(lease, FakeAPIError(429, status="RESOURCE_EXHAUSTED"))
    clock.mono += api_keys.RATE_LIMIT_COOLDOWN + 0.1
    clock.wall += api_keys.RATE_LIMIT_COOLDOWN + 0.1

    probe = api_keys.acquire_key()
    assert probe.key == PRIMARY and probe.quota_probe
    with pytest.raises(api_keys.FailoverUnavailableError):
        api_keys.acquire_key()
    api_keys.report_api_success(probe)
    assert api_keys.acquire_key().key == PRIMARY


def test_cancelled_half_open_lease_reopens_after_short_delay(monkeypatch):
    clock = use_fake_clock(monkeypatch)
    write_keys([PRIMARY], primary=PRIMARY)
    lease = api_keys.acquire_key()
    api_keys.report_api_failure(lease, FakeAPIError(401, status="UNAUTHENTICATED"))
    clock.mono += api_keys.AUTH_FAILURE_COOLDOWN + 0.1
    clock.wall += api_keys.AUTH_FAILURE_COOLDOWN + 0.1
    probe = api_keys.acquire_key()
    assert probe.key_probe

    api_keys.release_lease(probe)
    with pytest.raises(api_keys.FailoverUnavailableError):
        api_keys.acquire_key()
    clock.mono += 1.1
    clock.wall += 1.1
    assert api_keys.acquire_key().key_probe


def test_replaced_credential_is_eligible_without_restart():
    write_keys([PRIMARY], primary=PRIMARY)
    lease = api_keys.acquire_key()
    api_keys.report_api_failure(lease, FakeAPIError(401, status="UNAUTHENTICATED"))
    write_keys([SECONDARY], primary=SECONDARY)
    assert api_keys.acquire_key().key == SECONDARY


def test_legacy_quota_state_migrates_conservatively_to_shared_cooldown(monkeypatch):
    clock = use_fake_clock(monkeypatch)
    write_keys([PRIMARY, SECONDARY], primary=PRIMARY)
    legacy_until = clock.wall + 120
    Path(api_keys.STATE_PATH).write_text(json.dumps({
        api_keys._hash(PRIMARY): {"until": legacy_until},
    }), encoding="utf-8")
    api_keys._reset_runtime_state()
    with pytest.raises(api_keys.FailoverUnavailableError) as raised:
        api_keys.acquire_key()
    assert raised.value.retry_at == legacy_until


def test_health_state_and_diagnostics_never_contain_key_values():
    write_keys([PRIMARY], primary=PRIMARY)
    lease = api_keys.acquire_key()
    api_keys.report_api_failure(lease, FakeAPIError(401, status="UNAUTHENTICATED"))
    state = Path(api_keys.STATE_PATH).read_text(encoding="utf-8")
    diagnostic = json.dumps(api_keys.health_snapshot())
    assert PRIMARY not in state
    assert PRIMARY not in diagnostic
    assert api_keys._hash(PRIMARY) in state
    assert api_keys.health_snapshot()["configured_credentials"] == 1


def test_lease_repr_and_sanitized_exception_do_not_expose_credentials(monkeypatch):
    write_keys([PRIMARY, SECONDARY], primary=PRIMARY)
    lease = api_keys.acquire_key()
    assert PRIMARY not in repr(lease)
    calls, _, _ = install_sync_clients(
        monkeypatch,
        lambda *_: FakeAPIError(400, message=f"request contained key={PRIMARY}"),
    )
    with pytest.raises(api_keys.GeminiRequestError) as raised:
        api_keys.generate_with_retry("model", "prompt")
    assert len(calls) == 1
    assert PRIMARY not in str(raised.value)
    assert PRIMARY not in repr(raised.value)
    assert raised.value.__context__ is None
    assert raised.value.__cause__ is None


def test_health_snapshot_has_no_fingerprints_or_secret_fields():
    write_keys([PRIMARY, SECONDARY], primary=PRIMARY)
    snapshot = api_keys.health_snapshot()
    assert set(snapshot) == {
        "configured_credentials", "cooling_credentials", "quota_retry_at",
        "provider_retry_at", "as_of_monotonic",
    }
    assert PRIMARY not in json.dumps(snapshot)
    assert api_keys._hash(PRIMARY) not in json.dumps(snapshot)


# Concurrency, async cancellation, and lifecycle --------------------------------


def test_concurrent_healthy_requests_are_thread_safe_and_clients_close(monkeypatch):
    write_keys([PRIMARY, SECONDARY], primary=PRIMARY)
    worker_count = 12
    barrier = threading.Barrier(worker_count)

    def handler(_key, _kwargs):
        barrier.wait(timeout=3)
        return response("ok")

    calls, clients, disposed = install_sync_clients(monkeypatch, handler)
    with concurrent.futures.ThreadPoolExecutor(max_workers=worker_count) as pool:
        futures = [pool.submit(api_keys.generate_with_retry, "model", f"prompt-{i}")
                   for i in range(worker_count)]
        results = [future.result(timeout=5) for future in futures]
    assert len(results) == worker_count
    assert len(calls) == worker_count
    assert all(item[0] == PRIMARY for item in calls)
    assert len(clients) == worker_count
    assert len(disposed) == worker_count


def test_concurrent_primary_auth_failures_fall_back_without_deadlock(monkeypatch):
    write_keys([PRIMARY, SECONDARY], primary=PRIMARY)
    worker_count = 8
    primary_barrier = threading.Barrier(worker_count)

    def handler(key, _kwargs):
        if key == PRIMARY:
            primary_barrier.wait(timeout=3)
            return FakeAPIError(401, status="UNAUTHENTICATED")
        return response("fallback")

    calls, _, disposed = install_sync_clients(monkeypatch, handler)
    with concurrent.futures.ThreadPoolExecutor(max_workers=worker_count) as pool:
        futures = [pool.submit(api_keys.generate_with_retry, "model", "prompt")
                   for _ in range(worker_count)]
        results = [future.result(timeout=5) for future in futures]
    assert all(item.text == "fallback" for item in results)
    assert sum(1 for item in calls if item[0] == PRIMARY) == worker_count
    assert sum(1 for item in calls if item[0] == SECONDARY) == worker_count
    assert len(disposed) == worker_count * 2


def test_global_state_lock_is_not_held_during_network_calls(monkeypatch):
    write_keys([PRIMARY], primary=PRIMARY)
    started = threading.Event()
    release = threading.Event()

    def handler(_key, _kwargs):
        started.set()
        assert release.wait(timeout=3)
        return response("done")

    install_sync_clients(monkeypatch, handler)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(api_keys.generate_with_retry, "model", "prompt")
        assert started.wait(timeout=2)
        # This touches manager state while the mocked network call is blocked.
        assert api_keys.health_snapshot()["configured_credentials"] == 1
        release.set()
        assert future.result(timeout=3).text == "done"


def test_async_cancellation_during_selection_releases_completed_probe(monkeypatch):
    clock = use_fake_clock(monkeypatch)
    write_keys([PRIMARY], primary=PRIMARY)
    first = api_keys.acquire_key()
    api_keys.report_api_failure(first, FakeAPIError(401, status="UNAUTHENTICATED"))
    clock.mono += api_keys.AUTH_FAILURE_COOLDOWN + 0.1
    clock.wall += api_keys.AUTH_FAILURE_COOLDOWN + 0.1
    original_select = api_keys._select_key
    entered = threading.Event()
    release = threading.Event()

    def blocked_select(*args, **kwargs):
        lease = original_select(*args, **kwargs)
        entered.set()
        assert release.wait(timeout=3)
        return lease

    monkeypatch.setattr(api_keys, "_select_key", blocked_select)
    calls, _, _ = install_async_clients(monkeypatch, lambda *_: response())

    async def scenario():
        task = asyncio.create_task(api_keys.aio_generate("model", "prompt"))
        assert await asyncio.to_thread(entered.wait, 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()
        # The completion callback runs on the event loop after selection
        # finishes; yield until the lease is released (bounded, deterministic).
        for _ in range(100):
            if not api_keys._key_health[api_keys._hash(PRIMARY)].probe_in_flight:
                break
            await asyncio.sleep(0.01)

    asyncio.run(scenario())
    assert calls == []
    key_health = api_keys._key_health[api_keys._hash(PRIMARY)]
    assert key_health.mode == "cooldown"
    assert not key_health.probe_in_flight
    clock.mono += 1.1
    clock.wall += 1.1
    assert api_keys.acquire_key().key_probe


def test_async_generation_uses_nonblocking_retry_and_closes_client(monkeypatch):
    clock = use_fake_clock(monkeypatch)
    write_keys([PRIMARY], primary=PRIMARY)
    outcomes = deque([FakeAPIError(503), response("async recovered")])
    calls, clients, disposed = install_async_clients(monkeypatch, lambda *_: outcomes.popleft())
    result = asyncio.run(api_keys.aio_generate("model", "prompt"))
    assert result.text == "async recovered"
    assert len(calls) == 2
    assert len(clients) == 2 and len(disposed) == 2
    assert clock.sleeps == [0.375]


def test_async_cancellation_during_backoff_propagates_without_rotation(monkeypatch):
    write_keys([PRIMARY, SECONDARY], primary=PRIMARY)
    calls, _, disposed = install_async_clients(monkeypatch, lambda *_: FakeAPIError(503))

    async def scenario():
        entered = asyncio.Event()

        async def wait_for_cancel(_delay):
            entered.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(api_keys, "_async_sleep", wait_for_cancel)
        task = asyncio.create_task(api_keys.aio_generate("model", "prompt"))
        await asyncio.wait_for(entered.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert len(calls) == 1
    assert disposed == [PRIMARY]
    assert api_keys.acquire_key().key == PRIMARY


def test_async_cancellation_during_operation_closes_client_and_releases_probe(monkeypatch):
    clock = use_fake_clock(monkeypatch)
    write_keys([PRIMARY], primary=PRIMARY)
    failed = api_keys.acquire_key()
    api_keys.report_api_failure(failed, FakeAPIError(401, status="UNAUTHENTICATED"))
    clock.mono += api_keys.AUTH_FAILURE_COOLDOWN + 0.1
    clock.wall += api_keys.AUTH_FAILURE_COOLDOWN + 0.1
    started = None

    async def block(_key, _kwargs):
        started.set()
        await asyncio.Event().wait()

    calls, _, disposed = install_async_clients(monkeypatch, block)

    async def scenario():
        nonlocal started
        started = asyncio.Event()
        task = asyncio.create_task(api_keys.aio_generate("model", "prompt"))
        await asyncio.wait_for(started.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert len(calls) == 1
    assert disposed == [PRIMARY]
    with pytest.raises(api_keys.FailoverUnavailableError):
        api_keys.acquire_key()
    clock.mono += 1.1
    clock.wall += 1.1
    assert api_keys.acquire_key().key_probe


def test_async_cancellation_during_probe_backoff_releases_provider_gate(monkeypatch):
    clock = use_fake_clock(monkeypatch)
    write_keys([PRIMARY], primary=PRIMARY)
    first = api_keys.acquire_key()
    opened = api_keys.report_api_failure(first, FakeAPIError(503, status="UNAVAILABLE"))
    assert opened.retry_after_s is not None
    clock.mono += opened.retry_after_s + 0.1
    clock.wall += opened.retry_after_s + 0.1
    calls, _, disposed = install_async_clients(
        monkeypatch,
        lambda *_: FakeAPIError(503, status="UNAVAILABLE"),
    )

    async def scenario():
        entered = asyncio.Event()

        async def blocked_sleep(_delay):
            entered.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(api_keys, "_async_sleep", blocked_sleep)
        task = asyncio.create_task(api_keys.aio_generate("model", "prompt"))
        await asyncio.wait_for(entered.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert len(calls) == 1
    assert disposed == [PRIMARY]
    with pytest.raises(api_keys.FailoverUnavailableError):
        api_keys.acquire_key()
    clock.mono += 1.1
    clock.wall += 1.1
    assert api_keys.acquire_key().provider_probe


def test_aio_cancelled_error_is_not_classified_as_key_failure():
    info = api_keys.classify_error(asyncio.CancelledError())
    assert info.category == "unknown"
    assert not info.credential_specific


def test_sdk_http_options_disable_internal_retries_when_supported():
    from google.genai import types

    options = api_keys._http_options("v1beta", 1234)
    assert options.timeout == 1234
    assert options.api_version == "v1beta"
    assert hasattr(types, "HttpRetryOptions")
    assert options.retry_options.attempts == 1


# Direct consumers and live-session integration --------------------------------


def test_memory_generation_uses_shared_failover_manager(monkeypatch):
    from config.models import MODEL_FLASH_LITE
    from memory import memory_manager

    seen = []
    monkeypatch.setattr(api_keys, "generate_with_retry", lambda **kwargs: (
        seen.append(kwargs) or response("YES")
    ))
    assert memory_manager.should_extract_memory("remember this fact", "acknowledged", PRIMARY)
    assert seen[0]["model"] == MODEL_FLASH_LITE
    assert "contents" in seen[0]
    assert PRIMARY not in str(seen[0])


def test_memory_extraction_uses_shared_failover_manager(monkeypatch):
    from config.models import MODEL_FLASH_LITE
    from memory import memory_manager

    seen = []
    monkeypatch.setattr(api_keys, "generate_with_retry", lambda **kwargs: (
        seen.append(kwargs) or response('{"notes":{"synthetic":{"value":"fact"}}}')
    ))
    result = memory_manager.extract_memory("synthetic input", "synthetic output", PRIMARY)
    assert result["notes"]["synthetic"]["value"] == "fact"
    assert seen[0]["model"] == MODEL_FLASH_LITE


def test_multimodal_vision_routes_image_request_through_shared_manager(monkeypatch):
    import importlib.util
    import sys

    module_path = Path(__file__).resolve().parents[1] / "vision" / "multimodal.py"
    spec = importlib.util.spec_from_file_location("friday_multimodal_under_test", module_path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)

    cv2_stub = SimpleNamespace(
        IMWRITE_JPEG_QUALITY=1,
        imencode=lambda *_args: (True, SimpleNamespace(tobytes=lambda: b"synthetic-jpeg")),
    )
    monkeypatch.setitem(sys.modules, "cv2", cv2_stub)
    captured = []
    monkeypatch.setattr(api_keys, "generate_with_retry", lambda **kwargs: (
        captured.append(kwargs) or response("synthetic caption")
    ))
    result = module.MultimodalVision().ask(object(), "What is visible?")
    assert result == "synthetic caption"
    assert captured[0]["model"] == module.MODEL_FLASH
    assert captured[0]["contents"][1] == "What is visible?"


def _fake_live_instance(main_module):
    live = main_module.FridayLive.__new__(main_module.FridayLive)
    live.ui = MagicMock()
    live.session = None
    live._session_generation = 0
    live._seen_tool_call_ids = OrderedDict()
    live.audio_in_queue = None
    live.out_queue = None
    live._loop = None
    live._send_lock = None
    live._ready = False
    live._background_tasks = set()
    live._barge_lock = threading.Lock()
    live._echo_guard = main_module._EchoGuard(live._barge_lock)
    live._barge_preroll = deque(maxlen=main_module.BARGE_IN_PREROLL_FRAMES)
    # Interruption lifecycle fields owned by __init__; run()'s teardown
    # resets them, so the bare instance must carry them too.
    live._pending_background_tools = {}
    live._intake_quarantined = False
    live._interrupted_turn_pending = False
    live._wake_mode_active = False
    live._awake = True
    live._maybe_autostart_wake_word = lambda: None
    live._build_config = lambda: object()
    live._persona_info = lambda: ("Friday", "neutral", "voice")
    live._note_activity = lambda: None
    live._sync_ui_state = lambda: None
    live.set_speaking = lambda _value: None
    return live


def test_live_reconnect_reselects_fallback_after_auth_failure(monkeypatch):
    import main

    write_keys([PRIMARY, SECONDARY], primary=PRIMARY)
    connect_attempts = []
    closed = []

    class ConnectContext:
        def __init__(self, key):
            self.key = key

        async def __aenter__(self):
            connect_attempts.append(self.key)
            if self.key == PRIMARY:
                raise FakeAPIError(401, status="UNAUTHENTICATED")
            return SimpleNamespace()

        async def __aexit__(self, *_args):
            return False

    class LiveClient:
        def __init__(self, key):
            self.key = key
            self.aio = SimpleNamespace(
                live=SimpleNamespace(connect=lambda **_kwargs: ConnectContext(key)),
                aclose=self.aclose,
            )

        async def aclose(self):
            closed.append(self.key)

    monkeypatch.setattr(api_keys, "create_client", lambda key, **_kwargs: LiveClient(key))
    monkeypatch.setattr(api_keys, "_http_options", lambda *args, **kwargs: object())
    live = _fake_live_instance(main)
    run_task = None

    async def wait_forever():
        await asyncio.Event().wait()

    async def cancel_run():
        await asyncio.sleep(0)
        run_task.cancel()
        await asyncio.Event().wait()

    live._send_realtime = cancel_run
    live._listen_audio = wait_forever
    live._receive_audio = wait_forever
    live._play_audio = wait_forever
    live._watch_speaking = wait_forever
    live._watch_wake_idle = wait_forever
    live._scheduler_loop = wait_forever
    live._monitor_loop = wait_forever

    async def exercise():
        nonlocal run_task
        original_sleep = asyncio.sleep

        async def fast_sleep(_seconds):
            await original_sleep(0)

        monkeypatch.setattr(main.asyncio, "sleep", fast_sleep)
        monkeypatch.setattr(main.random, "uniform", lambda low, _high: low)
        run_task = asyncio.create_task(live.run())
        try:
            await asyncio.wait_for(run_task, timeout=3)
        except asyncio.CancelledError:
            pass

    asyncio.run(exercise())
    assert connect_attempts == [PRIMARY, SECONDARY]
    assert closed == [PRIMARY, SECONDARY]
    assert live.session is None and not live._ready


def test_live_cancelled_connect_releases_half_open_credential_probe(monkeypatch):
    import main

    clock = use_fake_clock(monkeypatch)
    write_keys([PRIMARY], primary=PRIMARY)
    failed = api_keys.acquire_key()
    api_keys.report_api_failure(failed, FakeAPIError(401, status="UNAUTHENTICATED"))
    clock.mono += api_keys.AUTH_FAILURE_COOLDOWN + 0.1
    clock.wall += api_keys.AUTH_FAILURE_COOLDOWN + 0.1
    entered = None
    closed = []

    class ConnectContext:
        async def __aenter__(self):
            entered.set()
            await asyncio.Event().wait()

        async def __aexit__(self, *_args):
            return False

    class LiveClient:
        def __init__(self):
            self.aio = SimpleNamespace(
                live=SimpleNamespace(connect=lambda **_kwargs: ConnectContext()),
                aclose=self.aclose,
            )

        async def aclose(self):
            closed.append(True)

    monkeypatch.setattr(api_keys, "create_client", lambda *_args, **_kwargs: LiveClient())
    monkeypatch.setattr(api_keys, "_http_options", lambda *args, **kwargs: object())
    live = _fake_live_instance(main)

    async def scenario():
        nonlocal entered
        entered = asyncio.Event()
        task = asyncio.create_task(live.run())
        await asyncio.wait_for(entered.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert closed == [True]
    with pytest.raises(api_keys.FailoverUnavailableError):
        api_keys.acquire_key()
    clock.mono += 1.1
    clock.wall += 1.1
    assert api_keys.acquire_key().key_probe


def test_live_tool_call_ids_suppress_duplicate_side_effects_across_reconnects():
    import main

    live = _fake_live_instance(main)
    first = SimpleNamespace(id="call-safe-1", name="wake_word", args={})
    duplicate = SimpleNamespace(id="call-safe-1", name="wake_word", args={})
    distinct = SimpleNamespace(id="call-safe-2", name="wake_word", args={})

    assert live._claim_live_tool_call(first)
    assert live._seen_tool_call_ids["call-safe-1"] == 0
    assert not live._claim_live_tool_call(duplicate)
    assert live._duplicate_live_tool_response(duplicate, 0) is None
    live._session_generation += 1
    prior_generation = live._seen_tool_call_ids.get(duplicate.id)
    assert not live._claim_live_tool_call(duplicate)
    duplicate_response = live._duplicate_live_tool_response(duplicate, prior_generation)
    assert duplicate_response.id == duplicate.id
    assert "was not replayed" in duplicate_response.response["result"]
    assert live._seen_tool_call_ids["call-safe-1"] == 0
    assert live._claim_live_tool_call(distinct)


def test_live_receive_loop_acknowledges_cross_session_duplicate_without_replay():
    import main

    live = _fake_live_instance(main)
    live._session_generation = 1
    side_effects = []

    async def dispatch_once(fc):
        side_effects.append(fc.id)
        return SimpleNamespace(id=fc.id, name=fc.name, response={"result": "executed"})

    live._execute_tool = dispatch_once

    class FakeSession:
        def __init__(self, call):
            self.call = call
            self.responses = []

        async def receive(self):
            yield SimpleNamespace(
                data=None,
                server_content=None,
                tool_call=SimpleNamespace(function_calls=[self.call]),
            )
            raise asyncio.CancelledError()

        async def send_tool_response(self, *, function_responses):
            self.responses.extend(function_responses)

    call = SimpleNamespace(id="call-once", name="side_effecting_tool", args={})

    async def scenario():
        first_session = FakeSession(call)
        live.session = first_session
        with pytest.raises(asyncio.CancelledError):
            await live._receive_audio()
        assert side_effects == ["call-once"]
        assert first_session.responses[0].response["result"] == "executed"

        live._session_generation = 2
        replacement_session = FakeSession(call)
        live.session = replacement_session
        with pytest.raises(asyncio.CancelledError):
            await live._receive_audio()
        assert side_effects == ["call-once"]
        assert len(replacement_session.responses) == 1
        assert "was not replayed" in replacement_session.responses[0].response["result"]

    asyncio.run(scenario())


def test_live_tool_call_id_cache_is_bounded_and_missing_ids_fail_open():
    import main

    live = _fake_live_instance(main)
    for index in range(513):
        assert live._claim_live_tool_call(SimpleNamespace(id=f"call-{index}"))
    assert len(live._seen_tool_call_ids) == 512
    assert live._claim_live_tool_call(SimpleNamespace(id=None))


def test_obsolete_live_background_tool_is_discarded_before_execution():
    import main

    live = _fake_live_instance(main)
    old_session, new_session = object(), object()
    live.session = new_session
    live._session_generation = 2
    live._ready = True
    calls = []
    live._execute_tool = lambda _fc: calls.append("executed")
    fc = SimpleNamespace(name="wake_word")

    asyncio.run(live._execute_tool_in_background(fc, old_session, 1))
    assert calls == []


def test_running_live_background_tool_executes_once_and_drops_stale_result():
    import main

    live = _fake_live_instance(main)
    old_session, new_session = object(), object()
    live.session = old_session
    live._session_generation = 1
    live._send_lock = asyncio.Lock()
    live._ready = True
    executed = []
    started = None
    release = None

    async def execute(_fc):
        executed.append("one execution")
        started.set()
        await release.wait()
        return "tool response"

    live._execute_tool = execute
    fc = SimpleNamespace(name="wake_word")

    async def scenario():
        nonlocal started, release
        started, release = asyncio.Event(), asyncio.Event()
        task = asyncio.create_task(live._execute_tool_in_background(fc, old_session, 1))
        await asyncio.wait_for(started.wait(), timeout=2)
        live.session = new_session
        live._session_generation = 2
        release.set()
        await asyncio.wait_for(task, timeout=2)

    asyncio.run(scenario())
    assert executed == ["one execution"]


def test_live_config_uses_fresh_session_without_cross_key_resumption():
    import ast

    source = Path(main_path()).read_text(encoding="utf-8")
    tree = ast.parse(source)
    friday = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "FridayLive")
    build_config = next(node for node in friday.body if isinstance(node, ast.FunctionDef) and node.name == "_build_config")
    text = ast.get_source_segment(source, build_config)
    assert "session_resumption=None" in text
    assert "fresh session" in text


def main_path() -> str:
    import main
    return main.__file__
