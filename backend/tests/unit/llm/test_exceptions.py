from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from typing import Any

import httpx2
import openai
import pytest

from app.llm.exceptions import LLMCallError, LLMErrorKind, classify_exception

URL = "https://api.example.test/v1/chat/completions"


def _request() -> httpx2.Request:
    return httpx2.Request("POST", URL)


def _status_error(
    cls: type[openai.APIStatusError],
    status: int,
    *,
    message: str = "Error",
    body: object | None = None,
    headers: dict[str, str] | None = None,
) -> openai.APIStatusError:
    response = httpx2.Response(status, headers=headers, request=_request())
    return cls(message, response=response, body=body)


def _classify(exc: Exception) -> LLMCallError:
    return classify_exception(exc, model="some/model", provider="google")


# --- SDK exception classes ---


@pytest.mark.parametrize(
    ("exc", "kind"),
    [
        (_status_error(openai.RateLimitError, 429), LLMErrorKind.RATE_LIMIT),
        (openai.APITimeoutError(request=_request()), LLMErrorKind.TRANSIENT),
        (openai.APIConnectionError(request=_request()), LLMErrorKind.TRANSIENT),
        (_status_error(openai.AuthenticationError, 401), LLMErrorKind.AUTH),
        (_status_error(openai.PermissionDeniedError, 403), LLMErrorKind.AUTH),
        (_status_error(openai.NotFoundError, 404), LLMErrorKind.MODEL_GONE),
        (_status_error(openai.BadRequestError, 400, message="max_tokens is too large"), LLMErrorKind.BAD_REQUEST),
        (_status_error(openai.InternalServerError, 500), LLMErrorKind.TRANSIENT),
        (_status_error(openai.ConflictError, 409), LLMErrorKind.BAD_REQUEST),
        (_status_error(openai.UnprocessableEntityError, 422), LLMErrorKind.BAD_REQUEST),
    ],
    ids=lambda v: type(v).__name__ if isinstance(v, Exception) else str(v),
)
def test_sdk_exception_classes(exc: Exception, kind: LLMErrorKind) -> None:
    error = _classify(exc)

    assert error.kind is kind
    assert error.original_error is exc
    assert error.model == "some/model"
    assert error.retry_after_seconds is None


# --- Other APIStatusError, by status code ---


@pytest.mark.parametrize(
    ("status", "kind"),
    [
        (400, LLMErrorKind.BAD_REQUEST),
        (401, LLMErrorKind.AUTH),
        (403, LLMErrorKind.AUTH),
        (404, LLMErrorKind.MODEL_GONE),
        (408, LLMErrorKind.TRANSIENT),
        (410, LLMErrorKind.MODEL_GONE),
        (413, LLMErrorKind.BAD_REQUEST),
        (422, LLMErrorKind.BAD_REQUEST),
        (429, LLMErrorKind.RATE_LIMIT),
        (500, LLMErrorKind.TRANSIENT),
        (502, LLMErrorKind.TRANSIENT),
        (503, LLMErrorKind.TRANSIENT),
        (504, LLMErrorKind.TRANSIENT),
        (529, LLMErrorKind.TRANSIENT),
    ],
)
def test_generic_status_error_by_code(status: int, kind: LLMErrorKind) -> None:
    assert _classify(_status_error(openai.APIStatusError, status)).kind is kind


# --- 400 that says the model is unknown ---


@pytest.mark.parametrize(
    ("message", "body"),
    [
        ("Error code: 400 - The model `old/model` has been decommissioned", None),
        ("Error code: 400 - The model `x` does not exist or you do not have access to it.", None),
        ("Error code: 400 - models/gemini-old is not found for API version v1beta", None),
        ("Error code: 400 - Invalid model: some/model", None),
        ("Error code: 400 - unknown model 'some/model'", None),
        ("Error code: 400", {"code": "model_not_found", "message": "nope"}),
        ("Error code: 400", {"code": "model_decommissioned", "message": "nope"}),
    ],
)
def test_bad_request_saying_the_model_is_unknown_is_model_gone(message: str, body: Any) -> None:
    exc = _status_error(openai.BadRequestError, 400, message=message, body=body)

    assert _classify(exc).kind is LLMErrorKind.MODEL_GONE


@pytest.mark.parametrize(
    "message",
    [
        "Error code: 400 - max_tokens exceeds the maximum allowed for this model",
        "Error code: 400 - response_format is not supported by this model",
        "Error code: 400 - Request too large for model in organization on tokens per minute",
        "Error code: 400 - invalid value for 'temperature'",
    ],
)
def test_other_bad_requests_stay_bad_request(message: str) -> None:
    exc = _status_error(openai.BadRequestError, 400, message=message)

    assert _classify(exc).kind is LLMErrorKind.BAD_REQUEST


def test_model_unknown_wording_only_matters_on_400() -> None:
    exc = _status_error(openai.APIStatusError, 422, message="unknown model 'x'")

    assert _classify(exc).kind is LLMErrorKind.BAD_REQUEST


# --- Retry-After ---


@pytest.mark.parametrize(
    ("cls", "status"),
    [(openai.RateLimitError, 429), (openai.InternalServerError, 503), (openai.APIStatusError, 503)],
)
def test_retry_after_seconds_on_429_and_503(cls: type[openai.APIStatusError], status: int) -> None:
    exc = _status_error(cls, status, headers={"Retry-After": "17"})

    assert _classify(exc).retry_after_seconds == 17.0


def test_retry_after_accepts_fractional_seconds() -> None:
    exc = _status_error(openai.RateLimitError, 429, headers={"retry-after": "1.5"})

    assert _classify(exc).retry_after_seconds == 1.5


def test_retry_after_http_date() -> None:
    when = datetime.now(UTC) + timedelta(seconds=120)
    exc = _status_error(openai.RateLimitError, 429, headers={"Retry-After": format_datetime(when, usegmt=True)})

    retry_after = _classify(exc).retry_after_seconds

    assert retry_after is not None
    assert 115 <= retry_after <= 120


def test_retry_after_in_the_past_is_zero() -> None:
    exc = _status_error(openai.RateLimitError, 429, headers={"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"})

    assert _classify(exc).retry_after_seconds == 0.0


def test_negative_retry_after_is_zero() -> None:
    exc = _status_error(openai.RateLimitError, 429, headers={"Retry-After": "-5"})

    assert _classify(exc).retry_after_seconds == 0.0


@pytest.mark.parametrize("value", ["soon", "", "Wed, 99 Foo 2015"])
def test_unparsable_retry_after_is_none(value: str) -> None:
    exc = _status_error(openai.RateLimitError, 429, headers={"Retry-After": value})

    error = _classify(exc)

    assert error.kind is LLMErrorKind.RATE_LIMIT
    assert error.retry_after_seconds is None


def test_missing_retry_after_is_none() -> None:
    assert _classify(_status_error(openai.RateLimitError, 429)).retry_after_seconds is None


@pytest.mark.parametrize("status", [500, 502, 504])
def test_retry_after_is_ignored_on_other_statuses(status: int) -> None:
    exc = _status_error(openai.APIStatusError, status, headers={"Retry-After": "30"})

    assert _classify(exc).retry_after_seconds is None


# --- Everything else ---


def test_response_validation_error_is_bad_output() -> None:
    response = httpx2.Response(200, request=_request())
    exc = openai.APIResponseValidationError(response=response, body={"unexpected": True})

    assert _classify(exc).kind is LLMErrorKind.BAD_OUTPUT


def test_non_sdk_exception_is_bad_request() -> None:
    exc = RuntimeError("something odd")

    error = _classify(exc)

    assert error.kind is LLMErrorKind.BAD_REQUEST
    assert error.original_error is exc


def test_an_llm_call_error_passes_through_unchanged() -> None:
    original = LLMCallError("no key", kind=LLMErrorKind.CONFIG)

    assert classify_exception(original) is original


def test_message_names_provider_model_kind_and_cause() -> None:
    error = _classify(_status_error(openai.RateLimitError, 429, message="Error code: 429 - slow down"))

    assert str(error) == (
        "google API error (rate_limit) during some/model call: RateLimitError: Error code: 429 - slow down"
    )


def test_kind_values_are_stable_strings() -> None:
    assert {k.value for k in LLMErrorKind} == {
        "rate_limit", "transient", "model_gone", "auth", "bad_request", "bad_output", "config",
    }
