"""AI Checker Humanizer REST client and editor-independent result handling."""

import json
import math
import re
import time
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from itertools import count
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, Request, build_opener


BASE_URL = "https://aicheckerhumanizer.com/api/v1"
KEY_URL = "https://aicheckerhumanizer.com/account#api"
CREDITS_URL = "https://aicheckerhumanizer.com/pricing#api"

NETWORK_MESSAGE = (
    "Couldn't reach AI Checker Humanizer. Check your connection, then check your "
    "credit balance before trying again."
)
POLL_TIMEOUT_MESSAGE = (
    "We stopped waiting for the rewrite after 10 minutes. It may still finish and use credits. "
    "Check your balance before trying again."
)
OUTPUT_STATES = ("completed", "partial")
TERMINAL_STATES = OUTPUT_STATES + ("unchanged", "failed", "cancelled")
POLL_STOP_CODES = (401, 404, 410)
POLL_INTERVAL = 3
POLL_TIMEOUT = 600

LABELS = {
    "likely_ai": "Likely AI-written",
    "mixed": "Mixed",
    "likely_human": "Likely human-written",
}
LANGUAGES = {"en": "English", "es": "Spanish", "pt": "Portuguese", "fr": "French"}


@dataclass
class Response:
    status: int
    headers: dict
    body: bytes


class ApiError(Exception):
    def __init__(self, message, action=None):
        super().__init__(message)
        self.action = action


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # urllib normally copies the Authorization header when it follows a redirect.
        return None


def urllib_transport(method, url, headers, body, timeout):
    request = Request(url, data=body, headers=headers, method=method)
    try:
        response = build_opener(NoRedirects()).open(request, timeout=timeout)
    except HTTPError as error:
        response = error

    with response:
        return Response(response.code, dict(response.headers.items()), response.read())


def _json_object(raw):
    try:
        body = json.loads(raw)
    except (UnicodeError, ValueError):
        return None
    return body if isinstance(body, dict) else None


def _quantity(number, unit):
    return f"{number:,} {unit}" + ("" if number == 1 else "s")


def _is_detect_concurrency_limit(status, body, path):
    return (
        path == "/detect"
        and status == 429
        and body.get("error") == "rate_limited"
        and body.get("reason") == "too_many_concurrent"
    )


def _format_http_error(status, body, path="", retry_after=None, mode="standard"):
    code = body.get("error")
    if status == 401:
        return ApiError(
            "Your API key didn't work. It may be mistyped or revoked. Enter it again, "
            "or create a new key at "
            + KEY_URL,
            action="settings",
        )
    if status == 404 and path.startswith("/humanize/"):
        return ApiError(
            "We couldn't find this rewrite anymore. Check your credit balance before "
            "running Humanize selection again."
        )
    if status == 410 and path.startswith("/humanize/"):
        return ApiError(
            "This rewrite expired before we could collect it. It may have used credits, "
            "so check your balance before running Humanize selection again."
        )
    if status == 402 and code == "insufficient_credits":
        needed = body.get("creditsNeeded")
        remaining = body.get("creditsRemaining")
        if needed is None or remaining is None:
            message = "Not enough API credits for this request. No credits were used."
        else:
            message = (
                f"Not enough API credits: this needs {needed:,} and you have {remaining:,}. "
                "No credits were used."
            )
        return ApiError(message, action="buy")
    if status == 402 and code == "trial_paused":
        return ApiError(
            "Your trial credits are paused until midnight UTC. Paid credits still work. "
            "No credits were used.",
            action="buy",
        )
    if _is_detect_concurrency_limit(status, body, path):
        return ApiError(
            "Too many checks are running on your account. Wait for one to finish, "
            "then try again. No credits were used."
        )
    if status == 429 and code == "rate_limited":
        if retry_after is None:
            wait = "a few minutes"
        elif retry_after < 60:
            wait = _quantity(math.ceil(retry_after), "second")
        else:
            wait = "about " + _quantity(math.ceil(retry_after / 60), "minute")
        return ApiError(
            "You've reached the hourly limit for your API key. No credits were used. "
            f"Try again in {wait}."
        )
    if status == 429 and code == "api_paused":
        return ApiError(
            "Too many checks or rewrites today ended without a result, so new ones are "
            "paused until midnight UTC. No credits were used."
        )
    if status == 409 and code == "busy":
        return ApiError(
            "Another rewrite on your account is still running. Wait for it to finish, then try again."
        )
    if status == 409 and code == "in_progress" and path == "/detect":
        return ApiError(
            "This check is still running. Wait a moment, then check your credit balance "
            "before running it again."
        )
    if status == 503:
        # The API docs' Errors section says a 503 is temporary and incurs no charge.
        return ApiError("The service is busy right now. No credits were used. Try again in a minute.")
    if status == 413 and code == "too_long":
        max_words = body.get("maxWords")
        if max_words is None:
            return ApiError("The selection is too long. Select less text and try again.")
        operation = "rewrite" if path == "/humanize" else "check"
        return ApiError(
            f"The selection is too long. A {operation} takes up to {_quantity(max_words, 'word')}. "
            "Select less text and try again."
        )
    if status == 413 and code == "too_many_units":
        max_units = body.get("maxUnits")
        message = "This selection splits into too many chunks to rewrite at once"
        if max_units is not None:
            message += f" (the limit is {max_units})"
        return ApiError(message + ". Select fewer paragraphs, or part of a long one.")
    if status == 422 and code == "language_unsupported":
        return ApiError(
            "This text isn't in a language we support. We work with English, Spanish, "
            "Portuguese and French."
        )
    if status == 422 and code == "mode_unavailable":
        return ApiError(
            f"The {mode.capitalize()} mode isn't available for this language. "
            "Choose another rewrite mode in settings."
        )
    if status == 422 and code == "nothing_to_rewrite":
        return ApiError(
            "There's nothing we can rewrite in this selection. Select at least one full sentence."
        )

    message = body.get("message")
    if not isinstance(message, str) or not message:
        message = f"Something went wrong (error {status}). Try again."
    return ApiError(message)


def _retry_after(body, headers, default=None):
    value = body.get("retryAfter")
    if value is None:
        value = next(
            (value for name, value in headers.items() if name.lower() == "retry-after"),
            None,
        )
        if value is None:
            return default

    try:
        delay = float(value)
    except (TypeError, ValueError, OverflowError):
        try:
            retry_at = parsedate_to_datetime(value)
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=timezone.utc)
            delay = max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError, AttributeError, OverflowError):
            return None
    return delay if delay >= 0 and math.isfinite(delay) else None


class ApiClient:
    def __init__(
        self, api_key, transport=urllib_transport, sleep=time.sleep, clock=time.monotonic
    ):
        self._api_key = api_key
        self._transport = transport
        self._sleep = sleep
        self._clock = clock

    def detect(self, text):
        return self._request("POST", "/detect", {"text": text})

    def startHumanize(self, text, mode, strength):
        result = self._request(
            "POST", "/humanize", {"text": text, "mode": mode, "strength": strength}
        )
        task_id = result.get("taskId")
        if not isinstance(task_id, str) or task_id in ("", ".", ".."):
            raise _format_http_error(202, {})
        return result

    def getHumanizeTask(self, task_id, deadline=None):
        if deadline is None:
            deadline = self._clock() + POLL_TIMEOUT
        return self._request(
            "GET", "/humanize/" + quote(task_id, safe=""), deadline=deadline
        )

    def getBalance(self):
        return self._request("GET", "/balance")

    def pollHumanize(self, task):
        deadline = self._clock() + POLL_TIMEOUT
        task_id = task["taskId"]
        skipped_words = task.get("skippedWords", 0)
        while task.get("status") not in TERMINAL_STATES:
            self._wait_for_poll(POLL_INTERVAL, deadline)
            task = self.getHumanizeTask(task_id, deadline)
        return task, skipped_words

    def _wait_for_poll(self, seconds, deadline):
        self._sleep(min(seconds, max(0, deadline - self._clock())))

    def _request(self, method, path, payload=None, deadline=None):
        if not self._api_key.startswith("ach_live_") or not (
            self._api_key.isascii() and self._api_key.isprintable()
        ):
            raise _format_http_error(401, {})

        headers = {"Authorization": "Bearer " + self._api_key}
        data = None
        if method == "POST":
            headers["Content-Type"] = "application/json"
            headers["Idempotency-Key"] = str(uuid.uuid4())
            data = json.dumps(payload).encode("utf-8")

        timeout = 70 if path == "/detect" else 30
        for attempt in count():
            request_timeout = timeout
            if deadline is not None:
                request_timeout = min(timeout, deadline - self._clock())
                if request_timeout <= 0:
                    raise ApiError(POLL_TIMEOUT_MESSAGE)

            try:
                response = self._transport(
                    method, BASE_URL + path, headers, data, request_timeout
                )
            except (OSError, HTTPException):
                if deadline is not None:
                    self._wait_for_poll(POLL_INTERVAL, deadline)
                    continue
                if method != "POST" or attempt == 2:
                    raise ApiError(NETWORK_MESSAGE) from None
                self._sleep(1)
                continue

            if deadline is not None and self._clock() >= deadline:
                raise ApiError(POLL_TIMEOUT_MESSAGE)
            body = _json_object(response.body)
            status = response.status
            if 200 <= status < 300 and body is not None:
                if isinstance(body.get("message"), str):
                    body["message"] = body["message"].replace(self._api_key, "[redacted]")
                return body

            error_body = body or {}
            if deadline is not None and status not in POLL_STOP_CODES:
                delay = _retry_after(error_body, response.headers)
                if delay is None or delay > 30:
                    delay = POLL_INTERVAL
                self._wait_for_poll(delay, deadline)
                continue

            retryable = (
                status == 503
                or _is_detect_concurrency_limit(status, error_body, path)
                or (status == 409 and path == "/detect"
                    and error_body.get("error") == "in_progress")
            )
            if retryable and attempt < 2:
                delay = _retry_after(error_body, response.headers, default=1)
                if delay is not None and delay <= 30:
                    self._sleep(delay)
                    continue
            error = _format_http_error(
                status, error_body, path,
                retry_after=_retry_after(error_body, response.headers) if status == 429 else None,
                mode=(payload or {}).get("mode", "standard"),
            )
            raise ApiError(str(error).replace(self._api_key, "[redacted]"), error.action)


def _credits(result):
    parts = []
    if result.get("creditsCharged") is not None:
        parts.append(_quantity(result["creditsCharged"], "credit") + " used")
    if result.get("creditsRemaining") is not None:
        parts.append(f"{result['creditsRemaining']:,} left")
    return ", ".join(parts) + "." if parts else ""


def format_detection(result):
    verdict = result.get("verdict")
    languages = []
    if verdict is None:
        # The API docs' Detect section says requests without a verdict incur no charge.
        no_verdict_messages = {
            "too_short": (
                "Not enough text for a verdict. Select at least 150 words of English, "
                "or 200 words of Spanish, Portuguese or French. No credits were used."
            ),
            "no_language_long_enough": (
                "Your selection mixes languages and none of them has enough words for a "
                "verdict (150 in English, 200 in Spanish, Portuguese or French). Select "
                "a longer passage in one language. No credits were used."
            ),
            "too_many_unscored": (
                "We couldn't analyze enough of this text for a verdict. No credits were used. "
                "Try again in a minute."
            ),
        }
        lines = [no_verdict_messages.get(
            result.get("reason"), "No verdict for this text. No credits were used."
        )]
    else:
        score = f"AI score {result['score']:,}/100"
        if verdict["basis"] == "dominant_language":
            lines = [f"{score}: {LABELS[verdict['label']]}."]
            languages.append(verdict.get("language"))
        else:
            lines = [f"Overall {score}."]
            for part in verdict["parts"]:
                language = part["language"]
                languages.append(language)
                name = LANGUAGES.get(language, language.upper())
                words = _quantity(part["words"], "word")
                lines.append(f"{name} ({words}): {LABELS[part['label']]}.")

        credits = _credits(result)
        if credits:
            lines.append(credits)
    colors = [sentence.get("color") for sentence in result.get("sentences", [])]
    flagged = colors.count("ai") + colors.count("suspicious")
    scored = flagged + colors.count("human")
    if scored:
        lines.append(
            f"The detector scored {_quantity(scored, 'sentence')} and flagged {flagged:,} "
            "as AI-written or suspicious."
        )
    elif languages and all(language in ("es", "fr") for language in languages):
        lines.append(
            "Spanish and French get a verdict for the whole text, so no sentences are highlighted."
        )
    return "\n".join(lines)


def rewrite_output(task):
    output = task.get("output")
    if task.get("status") in OUTPUT_STATES and isinstance(output, str) and output.strip():
        return output
    return None


def format_humanize(task, skipped_words):
    status = task.get("status")
    if status in OUTPUT_STATES:
        if rewrite_output(task) is None:
            message = "The rewrite came back empty, so your text wasn't changed."
            charged = task.get("creditsCharged")
            if charged == 0:
                message += " No credits were used. Try again."
            elif charged is not None and charged > 0:
                message += (
                    f" {charged:,} credits were used. Contact support@aicheckerhumanizer.com "
                    "and we'll sort it out."
                )
            return message
        message = "Humanized."
        credits = _credits(task)
        if credits:
            message += " " + credits
        if status == "partial":
            message += (
                " Some passages couldn't be rewritten and were left unchanged. "
                "You weren't charged for them."
            )
        if skipped_words == 1:
            message += " 1 word was skipped because its language or the selected mode isn't supported."
        elif skipped_words > 1:
            message += (
                f" {skipped_words:,} words were skipped because their language or the selected "
                "mode isn't supported."
            )
        return message

    # The API docs' Task statuses table lists zero charges for unchanged, failed and cancelled.
    if status == "unchanged":
        return "The rewrite left your text as it was. No credits were used."
    if status == "failed":
        reason = task.get("reason")
        if reason == "not_humanized":
            return (
                "No rewrite came back with a likely human-written rating from our detector, so "
                "your text is unchanged. No credits were used. Try again, or choose a different "
                "rewrite mode."
            )
        if reason in ("queue_timeout", "unavailable"):
            return "The rewriter is busy right now. No credits were used. Try again in a minute."
        return "The rewrite failed. No credits were used. Try again in a minute."
    return "This rewrite was stopped. No credits were used."


def format_balance(result):
    total = result["creditsRemaining"]
    message = f"You have {total:,} API credits."
    if total == 0:
        return message
    batches = []
    for batch in result.get("batches", []):
        remaining = batch["remaining"]
        expires_at = batch.get("expiresAt")
        if remaining <= 0 or not isinstance(expires_at, str):
            continue
        expiry = expires_at[:10]
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", expiry):
            continue
        try:
            expiry_date = date.fromisoformat(expiry)
        except ValueError:
            continue
        batches.append((expiry_date, remaining))
    if batches:
        # The API already orders batches expiring on the same date by time.
        expiry, remaining = min(batches, key=lambda batch: batch[0])
        expiring = "They" if remaining == total else f"{remaining:,} of them"
        message += f" {expiring} expire on {expiry.isoformat()}."
    return message


def utf16_points(text):
    """Map UTF-16 boundaries to Python/Sublime code-point positions."""
    offset = 0
    points = {0: 0}
    for point, character in enumerate(text, 1):
        offset += 2 if ord(character) > 0xFFFF else 1
        points[offset] = point
    return points


def should_replace(original, current_text):
    return current_text == original
