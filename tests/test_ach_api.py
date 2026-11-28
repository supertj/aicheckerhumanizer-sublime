import json
import unittest
import uuid
from email.utils import formatdate
from http.client import IncompleteRead
from io import BytesIO
from unittest.mock import patch
from urllib.error import HTTPError

from ach_api import (
    BASE_URL, KEY_URL, NETWORK_MESSAGE, POLL_TIMEOUT_MESSAGE, ApiClient, ApiError,
    NoRedirects, Response, format_balance, format_detection, format_humanize,
    rewrite_output, should_replace, urllib_transport, utf16_points,
)


FAKE_KEY = "ach_live_" + "x" * 32
TASK_ID = "00000000-0000-4000-8000-000000000001"
SELECTION = "  A selected paragraph.\n"
KEY_REJECTED = (
    "Your API key didn't work. It may be mistyped or revoked. Enter it again, "
    "or create a new key at " + KEY_URL
)
SERVICE_BUSY = "The service is busy right now. No credits were used. Try again in a minute."
CHECKS_BUSY = (
    "Too many checks are running on your account. Wait for one to finish, "
    "then try again. No credits were used."
)
REWRITE_EXPIRED = (
    "This rewrite expired before we could collect it. It may have used credits, "
    "so check your balance before running Humanize selection again."
)
NOT_HUMANIZED = (
    "No rewrite came back with a likely human-written rating from our detector, so your text "
    "is unchanged. No credits were used. Try again, or choose a different rewrite mode."
)


def response(status, body, headers=None):
    return Response(status, headers or {}, json.dumps(body).encode("utf-8"))


class ScriptedTransport:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.requests = []
        self.sleeps = []
        self.elapsed = 0
        self.client = ApiClient(FAKE_KEY, self.request, self.sleep, self.clock)

    def request(self, method, url, headers, data, timeout):
        self.requests.append((method, url, dict(headers), data, timeout))
        result = next(self.responses)
        if isinstance(result, Exception):
            raise result
        return result

    def clock(self):
        return self.elapsed

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.elapsed += seconds


class RequestTests(unittest.TestCase):
    def test_methods_payload_and_timeouts(self):
        transport = ScriptedTransport(
            response(200, {"verdict": None}),
            response(202, {"taskId": TASK_ID, "status": "queued"}),
            response(200, {"status": "unchanged"}),
            response(200, {"creditsRemaining": 50}),
        )
        client = transport.client
        self.assertEqual(client.detect(SELECTION), {"verdict": None})
        self.assertEqual(client.startHumanize(SELECTION, "academic", "heavy")["taskId"], TASK_ID)
        self.assertEqual(client.getHumanizeTask(TASK_ID), {"status": "unchanged"})
        self.assertEqual(client.getBalance(), {"creditsRemaining": 50})

        expected = [
            ("POST", "/detect", {"text": SELECTION}, 70),
            ("POST", "/humanize", {"text": SELECTION, "mode": "academic", "strength": "heavy"}, 30),
            ("GET", "/humanize/" + TASK_ID, None, 30),
            ("GET", "/balance", None, 30),
        ]
        ids = set()
        for request, (method, path, body, timeout) in zip(transport.requests, expected):
            verb, url, headers, data, limit = request
            self.assertEqual((verb, url, limit), (method, BASE_URL + path, timeout))
            self.assertEqual(headers["Authorization"], "Bearer " + FAKE_KEY)
            self.assertNotIn(FAKE_KEY, url)
            if method == "POST":
                self.assertEqual(headers["Content-Type"], "application/json")
                self.assertEqual(json.loads(data), body)
                self.assertEqual(uuid.UUID(headers["Idempotency-Key"]).version, 4)
                ids.add(headers["Idempotency-Key"])
            else:
                self.assertEqual(set(headers), {"Authorization"})
                self.assertIsNone(data)
        self.assertEqual(len(ids), 2)

    def test_transport_returns_http_errors_without_following_redirects(self):
        url = BASE_URL + "/balance"
        with patch("ach_api.build_opener") as build:
            opener = build.return_value
            opener.open.side_effect = HTTPError(
                url, 302, "Found", {"Location": "/elsewhere"}, BytesIO(b"")
            )
            actual = urllib_transport("GET", url, {"Authorization": "Bearer " + FAKE_KEY}, None, 30)
        handler = build.call_args.args[0]
        self.assertIsInstance(handler, NoRedirects)
        self.assertIsNone(handler.redirect_request(None, None, 302, "", {}, url))
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, url)
        self.assertEqual(request.get_header("Authorization"), "Bearer " + FAKE_KEY)
        self.assertEqual(actual, Response(302, {"Location": "/elsewhere"}, b""))


class ErrorTests(unittest.TestCase):
    def assert_error(self, transport, method, message, action=None, calls=1):
        with self.assertRaises(ApiError) as raised:
            method(transport.client)
        self.assertEqual(str(raised.exception), message)
        self.assertEqual(raised.exception.action, action)
        self.assertEqual(len(transport.requests), calls)

    def test_401_overrides_the_server_message(self):
        self.assert_error(
            ScriptedTransport(response(401, {"message": "Unauthorized."})),
            lambda client: client.getBalance(),
            KEY_REJECTED, "settings",
        )

    def test_insufficient_credits_includes_counts_and_buy_action(self):
        fallback = "Not enough API credits for this request. No credits were used."
        for counts, expected in [
            ({"creditsNeeded": 4100, "creditsRemaining": 1200},
             "Not enough API credits: this needs 4,100 and you have 1,200. No credits were used."),
            ({"creditsNeeded": 220, "creditsRemaining": 0},
             "Not enough API credits: this needs 220 and you have 0. No credits were used."),
            ({"creditsNeeded": 220}, fallback),
            ({"creditsRemaining": 0}, fallback),
            ({}, fallback),
        ]:
            with self.subTest(counts=counts):
                self.assert_error(
                    ScriptedTransport(response(402, {
                        "error": "insufficient_credits", "message": "More credits needed.", **counts,
                    })),
                    lambda client: client.detect(SELECTION),
                    expected, "buy",
                )

    def test_other_http_errors_keep_server_copy_and_do_not_retry(self):
        cases = [
            (400, "bad_request"), (404, "not_found"), (410, "result_expired"),
            (422, "idempotency_conflict"), (429, "future_code"), (500, "server_error"),
        ]
        for status, code in cases:
            with self.subTest(status=status, code=code):
                self.assert_error(
                    ScriptedTransport(response(status, {
                        "error": code, "message": "  Server text.\n", "retryAfter": 1,
                    })),
                    lambda client: client.detect(SELECTION), "  Server text.\n",
                )

    def test_known_http_errors_use_plugin_copy_and_actions(self):
        cases = [
            (402, "trial_paused", {},
             "Your trial credits are paused until midnight UTC. Paid credits still work. "
             "No credits were used.", "buy"),
            (409, "busy", {}, "Another rewrite on your account is still running. "
             "Wait for it to finish, then try again.", None),
            (413, "too_long", {"maxWords": 4000},
             "The selection is too long. A rewrite takes up to 4,000 words. "
             "Select less text and try again.", None),
            (413, "too_long", {}, "The selection is too long. Select less text and try again.", None),
            (413, "too_many_units", {"maxUnits": 175},
             "This selection splits into too many chunks to rewrite at once (the limit is 175). "
             "Select fewer paragraphs, or part of a long one.", None),
            (413, "too_many_units", {},
             "This selection splits into too many chunks to rewrite at once. "
             "Select fewer paragraphs, or part of a long one.", None),
            (422, "language_unsupported", {}, "This text isn't in a language we support. "
             "We work with English, Spanish, Portuguese and French.", None),
            (422, "mode_unavailable", {}, "The Academic mode isn't available for this language. "
             "Choose another rewrite mode in settings.", None),
            (422, "nothing_to_rewrite", {},
             "There's nothing we can rewrite in this selection. Select at least one full sentence.", None),
            (429, "api_paused", {}, "Too many checks or rewrites today ended without a result, "
             "so new ones are paused until midnight UTC. No credits were used.", None),
        ]
        for status, code, fields, message, action in cases:
            with self.subTest(code=code, fields=fields):
                self.assert_error(
                    ScriptedTransport(response(status, {
                        "error": code, "message": "Server text.", **fields,
                    })),
                    lambda client: client.startHumanize(SELECTION, "academic", "medium"),
                    message, action,
                )
        self.assert_error(
            ScriptedTransport(response(413, {"error": "too_long", "maxWords": 1000})),
            lambda client: client.detect(SELECTION),
            "The selection is too long. A check takes up to 1,000 words. Select less text and try again.",
        )

    def test_rate_limited_formats_seconds_rounded_minutes_and_missing_wait(self):
        cases = [
            (1, {}, "1 second"),
            (59, {}, "59 seconds"),
            (60, {}, "about 1 minute"),
            (61, {}, "about 2 minutes"),
            (60000, {}, "about 1,000 minutes"),
            (None, {"Retry-After": "121"}, "about 3 minutes"),
            (None, {}, "a few minutes"),
        ]
        for delay, headers, wait in cases:
            with self.subTest(delay=delay, headers=headers):
                self.assert_error(
                    ScriptedTransport(response(429, {
                        "error": "rate_limited", "message": "Server text.", "retryAfter": delay,
                    }, headers)),
                    lambda client: client.detect(SELECTION),
                    "You've reached the hourly limit for your API key. No credits were used. "
                    f"Try again in {wait}.",
                )

    def test_non_json_and_bodies_without_messages_use_fallback(self):
        for reply in [
            Response(500, {}, b"<html>"),
            Response(500, {}, b"\xff"),
            response(500, ["not an object"]),
            response(500, {"error": "unknown"}),
            response(500, {"message": ""}),
        ]:
            with self.subTest(body=reply.body):
                self.assert_error(
                    ScriptedTransport(reply), lambda client: client.getBalance(),
                    "Something went wrong (error 500). Try again.",
                )

    def test_expired_poll_overrides_the_server_message(self):
        self.assert_error(
            ScriptedTransport(response(410, {"message": "Expired."})),
            lambda client: client.getHumanizeTask(TASK_ID),
            REWRITE_EXPIRED,
        )

    def test_api_messages_cannot_echo_the_api_key(self):
        self.assert_error(
            ScriptedTransport(response(400, {"message": "Rejected " + FAKE_KEY})),
            lambda client: client.detect(SELECTION), "Rejected [redacted]",
        )
        failed = {
            "taskId": TASK_ID, "status": "failed", "reason": "not_humanized",
            "message": "Rejected " + FAKE_KEY,
        }
        transport = ScriptedTransport(response(200, failed), response(202, failed))
        polled = transport.client.getHumanizeTask(TASK_ID)
        replayed = transport.client.startHumanize(SELECTION, "standard", "medium")
        for task in (polled, replayed):
            self.assertEqual(task["message"], "Rejected [redacted]")
            self.assertEqual(format_humanize(task, 0), NOT_HUMANIZED)

    def test_network_failure_for_detect_retries_with_the_same_key(self):
        post = ScriptedTransport(TimeoutError(FAKE_KEY), IncompleteRead(b""), OSError(FAKE_KEY))
        self.assert_error(post, lambda client: client.detect(SELECTION), NETWORK_MESSAGE, calls=3)
        self.assertEqual(len({request[2]["Idempotency-Key"] for request in post.requests}), 1)
        self.assertEqual(post.sleeps, [1, 1])

    def test_network_failure_for_balance_is_reported_immediately(self):
        transport = ScriptedTransport(TimeoutError(FAKE_KEY))
        self.assert_error(transport, lambda client: client.getBalance(), NETWORK_MESSAGE)
        self.assertEqual(transport.sleeps, [])

    def test_in_progress_and_503_use_plugin_copy_after_retries(self):
        cases = [
            (409, "in_progress", "This check is still running. Wait a moment, then check your credit "
             "balance before running it again."),
            (503, "capacity", SERVICE_BUSY),
            (503, "unknown", SERVICE_BUSY),
        ]
        for status, code, message in cases:
            with self.subTest(code=code):
                reply = response(status, {"error": code, "message": "Server text.", "retryAfter": 2})
                transport = ScriptedTransport(reply, reply, reply)
                self.assert_error(transport, lambda client: client.detect(SELECTION), message, calls=3)
                self.assertEqual(transport.sleeps, [2, 2])

    def test_detect_concurrency_limit_uses_dedicated_copy_after_two_retries(self):
        retry = response(429, {
            "error": "rate_limited", "reason": "too_many_concurrent", "retryAfter": 2,
        })
        transport = ScriptedTransport(retry, retry, retry)
        self.assert_error(transport, lambda client: client.detect(SELECTION), CHECKS_BUSY, calls=3)
        self.assertEqual(transport.sleeps, [2, 2])
        self.assertEqual(transport.requests, [transport.requests[0]] * 3)

    def test_detect_concurrency_limit_over_thirty_seconds_does_not_retry(self):
        transport = ScriptedTransport(response(429, {
            "error": "rate_limited", "reason": "too_many_concurrent", "retryAfter": 31,
        }))
        self.assert_error(transport, lambda client: client.detect(SELECTION), CHECKS_BUSY)
        self.assertEqual(transport.sleeps, [])


class RetryTests(unittest.TestCase):
    def test_detect_retries_network_and_in_progress_with_one_key_per_action(self):
        retry = response(409, {"error": "in_progress", "retryAfter": 4}, {"Retry-After": "28"})
        transport = ScriptedTransport(TimeoutError(), retry, response(200, {}), response(200, {}))
        client = transport.client
        client.detect(SELECTION)
        client.detect(SELECTION)
        self.assertEqual(transport.sleeps, [1, 4])
        first, second, third, fresh = transport.requests
        self.assertEqual(first, second)
        self.assertEqual(first, third)
        self.assertNotEqual(first[2]["Idempotency-Key"], fresh[2]["Idempotency-Key"])

    def test_detect_can_succeed_after_waiting_for_concurrency_limit(self):
        retry = response(429, {
            "error": "rate_limited", "reason": "too_many_concurrent", "retryAfter": 30,
        })
        result = {"score": 53}
        transport = ScriptedTransport(retry, response(200, result))
        self.assertEqual(transport.client.detect(SELECTION), result)
        self.assertEqual(transport.sleeps, [30])
        self.assertEqual(transport.requests[0], transport.requests[1])

    def test_503_is_retried_for_post_humanize_and_get_balance(self):
        retry = response(503, {"message": "Unavailable."}, {"retry-after": "2"})
        transport = ScriptedTransport(
            retry, response(202, {"taskId": TASK_ID}), retry, response(200, {"creditsRemaining": 1})
        )
        transport.client.startHumanize(SELECTION, "standard", "medium")
        self.assertEqual(transport.client.getBalance(), {"creditsRemaining": 1})
        self.assertEqual(transport.sleeps, [2, 2])
        self.assertEqual(transport.requests[0], transport.requests[1])
        self.assertEqual(transport.requests[2], transport.requests[3])

    def test_balance_429_and_humanize_post_409_are_not_retried(self):
        cases = [
            (response(429, {"message": "Limited.", "retryAfter": 1}),
             lambda client: client.getBalance(), r"^Limited\.$"),
            (response(409, {"error": "in_progress", "message": "Limited.", "retryAfter": 1}),
             lambda client: client.startHumanize(SELECTION, "standard", "medium"),
             r"^Limited\.$"),
        ]
        for reply, call, expected in cases:
            with self.subTest(status=reply.status):
                transport = ScriptedTransport(reply)
                with self.assertRaisesRegex(ApiError, expected):
                    call(transport.client)
                self.assertEqual(transport.sleeps, [])
                self.assertEqual(len(transport.requests), 1)

    def test_retry_after_over_thirty_or_invalid_stops_retries(self):
        for body_delay, header_delay in [(31, "1"), (None, "31"), (None, "invalid"), (-2, None)]:
            with self.subTest(body_delay=body_delay, header_delay=header_delay):
                transport = ScriptedTransport(response(
                    503, {"message": "Unavailable.", "retryAfter": body_delay},
                    {"Retry-After": header_delay},
                ))
                with self.assertRaises(ApiError) as raised:
                    transport.client.detect(SELECTION)
                self.assertEqual(str(raised.exception), SERVICE_BUSY)
                self.assertEqual(transport.sleeps, [])
                self.assertEqual(len(transport.requests), 1)

    def test_retry_after_supports_http_dates(self):
        transport = ScriptedTransport(
            response(503, {}, {"Retry-After": formatdate(0, usegmt=True)}),
            response(200, {"creditsRemaining": 1}),
        )
        transport.client.getBalance()
        self.assertEqual(transport.sleeps, [0])


class PollTests(unittest.TestCase):
    def test_polls_every_three_seconds_until_each_terminal_state(self):
        for status in ("completed", "partial", "unchanged", "failed", "cancelled"):
            with self.subTest(status=status):
                start = {"status": "queued", "taskId": TASK_ID, "skippedWords": 1234}
                result = {"status": status}
                transport = ScriptedTransport(
                    response(200, {"status": "queued"}),
                    response(200, {"status": "running"}),
                    response(200, result),
                )
                self.assertEqual(transport.client.pollHumanize(start), (result, 1234))
                self.assertEqual(transport.sleeps, [3, 3, 3])
                self.assertEqual(len(transport.requests), 3)
                self.assertTrue(all(
                    request[:2] == ("GET", BASE_URL + "/humanize/" + TASK_ID)
                    for request in transport.requests
                ))

    def test_already_terminal_task_does_not_poll(self):
        transport = ScriptedTransport()
        task = {"status": "completed", "taskId": TASK_ID, "output": "Text"}
        self.assertEqual(transport.client.pollHumanize(task), (task, 0))
        self.assertEqual(transport.requests, [])

    def test_polls_replayed_and_unknown_statuses_until_a_terminal_result(self):
        replay = {"taskId": TASK_ID, "replayed": True}
        result = {"status": "completed", "output": "Rewrite."}
        for start in (replay, {**replay, "status": "future_status"}):
            with self.subTest(start=start):
                transport = ScriptedTransport(
                    TimeoutError(), response(202, start), response(200, {}),
                    response(200, {"status": "future_status"}), response(200, result),
                )
                client = transport.client
                task = client.startHumanize(SELECTION, "standard", "medium")
                self.assertEqual(client.pollHumanize(task), (result, 0))
                self.assertEqual(transport.sleeps, [1, 3, 3, 3])
                self.assertEqual(transport.requests[0], transport.requests[1])

    def test_polling_recovers_from_network_http_and_malformed_responses(self):
        result = {"status": "completed", "output": "Rewrite."}
        transport = ScriptedTransport(
            TimeoutError(), OSError(), IncompleteRead(b""),
            response(429, {"retryAfter": 30}, {"Retry-After": "8"}),
            response(429, {"retryAfter": 31}), response(429, {}),
            response(500, {}), response(502, {}, {"retry-after": "2"}),
            response(503, {"retryAfter": "invalid"}), response(504, {}),
            response(400, {}), Response(200, {}, b"bad json"), response(200, result),
        )
        client = transport.client
        self.assertEqual(client.pollHumanize({"taskId": TASK_ID}), (result, 0))
        self.assertEqual(transport.sleeps, [3, 3, 3, 3, 30, 3, 3, 3, 2, 3, 3, 3, 3])
        self.assertTrue(all(
            request[:2] == ("GET", BASE_URL + "/humanize/" + TASK_ID)
            for request in transport.requests
        ))

    def test_only_terminal_http_errors_end_polling_early(self):
        for status, message, action in [
            (401, KEY_REJECTED, "settings"),
            (404, "We couldn't find this rewrite anymore. Check your credit balance before "
             "running Humanize selection again.", None),
            (410, REWRITE_EXPIRED, None),
        ]:
            with self.subTest(status=status):
                transport = ScriptedTransport(response(status, {"message": "Task not found."}))
                with self.assertRaises(ApiError) as raised:
                    transport.client.pollHumanize({"taskId": TASK_ID})
                self.assertEqual(str(raised.exception), message)
                self.assertEqual(raised.exception.action, action)
                self.assertEqual(transport.sleeps, [3])
                self.assertEqual(len(transport.requests), 1)

    def test_polling_stops_at_ten_minutes_and_caps_request_timeout(self):
        pending = response(200, {"status": "running"})
        transport = ScriptedTransport(*([pending] * 199))
        with self.assertRaises(ApiError) as raised:
            transport.client.pollHumanize({"status": "queued", "taskId": TASK_ID})
        self.assertEqual(str(raised.exception), (
            "We stopped waiting for the rewrite after 10 minutes. It may still finish and use credits. "
            "Check your balance before trying again."
        ))
        self.assertEqual(transport.elapsed, 600)
        self.assertEqual(transport.requests[-1][-1], 3)

    def test_retry_wait_counts_toward_poll_deadline(self):
        retry = response(429, {"message": "Limited.", "retryAfter": 30})
        replies = [response(200, {"status": "running"})] * 190 + [retry]
        transport = ScriptedTransport(*replies)
        with self.assertRaises(ApiError) as raised:
            transport.client.pollHumanize({"status": "queued", "taskId": TASK_ID})
        self.assertEqual(str(raised.exception), POLL_TIMEOUT_MESSAGE)
        self.assertEqual(transport.elapsed, 600)
        self.assertEqual(transport.sleeps[-1], 27)
        self.assertEqual(transport.requests[-1][-1], 27)

    def test_connection_can_remain_down_until_the_poll_deadline(self):
        transport = ScriptedTransport(*([TimeoutError()] * 199))
        with self.assertRaises(ApiError) as raised:
            transport.client.pollHumanize({"taskId": TASK_ID})
        self.assertEqual(str(raised.exception), POLL_TIMEOUT_MESSAGE)
        self.assertEqual(transport.elapsed, 600)
        self.assertEqual(len(transport.requests), 199)


class MessageTests(unittest.TestCase):
    def test_dominant_detection_labels_and_sentence_counts(self):
        for label, expected in [
            ("likely_ai", "Likely AI-written"), ("mixed", "Mixed"),
            ("likely_human", "Likely human-written"),
        ]:
            with self.subTest(label=label):
                message = format_detection({
                    "score": 53, "verdict": {"basis": "dominant_language", "label": label},
                    "creditsCharged": 1234, "creditsRemaining": 12000,
                    "sentences": [{"color": color} for color in
                                  ("ai", "suspicious", "human", "unscored", "unsupported", None)],
                })
                self.assertEqual(
                    message,
                    f"AI score 53/100: {expected}.\n"
                    "1,234 credits used, 12,000 left.\n"
                    "The detector scored 3 sentences and flagged 2 as AI-written or suspicious.",
                )

    def test_per_language_detection_formats_known_and_unknown_language_names(self):
        message = format_detection({
            "score": 54, "verdict": {
                "basis": "per_language",
                "parts": [
                    {"language": language, "words": words, "label": "mixed"}
                    for language, words in (("en", 2400), ("es", 2400), ("pt", 2400),
                                            ("fr", 2400), ("de", 1))
                ],
            }, "creditsRemaining": 0,
            "sentences": [{"color": None}, {"color": "ai"}, {"color": "human"}],
        })
        self.assertEqual(
            message,
            "Overall AI score 54/100.\nEnglish (2,400 words): Mixed.\nSpanish (2,400 words): Mixed.\n"
            "Portuguese (2,400 words): Mixed.\nFrench (2,400 words): Mixed.\n"
            "DE (1 word): Mixed.\n0 left.\n"
            "The detector scored 2 sentences and flagged 1 as AI-written or suspicious.",
        )

    def test_only_spanish_and_french_verdicts_explain_missing_highlights(self):
        note = (
            "Spanish and French get a verdict for the whole text, so no sentences are highlighted."
        )
        for language in ("es", "fr", "en", "pt", None):
            with self.subTest(language=language):
                message = format_detection({
                    "score": 53,
                    "verdict": {"basis": "dominant_language", "language": language, "label": "mixed"},
                    "creditsCharged": 1, "creditsRemaining": 9,
                    "sentences": [{"color": None}, {"color": "unsupported"}],
                })
                expected = "AI score 53/100: Mixed.\n1 credit used, 9 left."
                if language in ("es", "fr"):
                    expected += "\n" + note
                self.assertEqual(message, expected)

        for languages, expected in [
            (("es", "fr"), "Overall AI score 53/100.\nSpanish (200 words): Mixed.\n"
             "French (200 words): Mixed.\n" + note),
            (("es", "en"), "Overall AI score 53/100.\nSpanish (200 words): Mixed.\n"
             "English (200 words): Mixed."),
            ((), "Overall AI score 53/100."),
        ]:
            with self.subTest(languages=languages):
                message = format_detection({
                    "score": 53,
                    "verdict": {
                        "basis": "per_language",
                        "parts": [
                            {"language": language, "words": 200, "label": "mixed"}
                            for language in languages
                        ],
                    },
                    "sentences": [{"color": None}],
                })
                self.assertEqual(message, expected)

    def test_no_verdict_reasons_and_missing_credit_numbers(self):
        cases = [
            ("too_short", "Not enough text for a verdict. Select at least 150 words of English, "
             "or 200 words of Spanish, Portuguese or French. No credits were used."),
            ("no_language_long_enough", "Your selection mixes languages and none of them has enough "
             "words for a verdict (150 in English, 200 in Spanish, Portuguese or French). Select "
             "a longer passage in one language. No credits were used."),
            ("too_many_unscored", "We couldn't analyze enough of this text for a verdict. "
             "No credits were used. Try again in a minute."),
            (None, "No verdict for this text. No credits were used."),
            ("future_reason", "No verdict for this text. No credits were used."),
        ]
        for reason, expected in cases:
            with self.subTest(reason=reason):
                self.assertEqual(format_detection({"verdict": None, "reason": reason}), expected)
                self.assertEqual(
                    format_detection({
                        "verdict": None, "reason": reason, "creditsCharged": 0, "creditsRemaining": 12,
                    }),
                    expected,
                )
        self.assertTrue(format_detection({
            "verdict": None, "sentences": [{"color": "human"}],
        }).endswith("The detector scored 1 sentence and flagged 0 as AI-written or suspicious."))

    def test_humanize_completion_partial_and_skipped_words(self):
        task = {
            "status": "completed", "output": " Rewrite.\n",
            "creditsCharged": 1000, "creditsRemaining": 8250,
        }
        self.assertEqual(rewrite_output(task), " Rewrite.\n")
        self.assertEqual(format_humanize(task, 0), "Humanized. 1,000 credits used, 8,250 left.")
        self.assertEqual(
            format_humanize({**task, "creditsCharged": 1}, 1),
            "Humanized. 1 credit used, 8,250 left. "
            "1 word was skipped because its language or the selected mode isn't supported.",
        )
        task["status"] = "partial"
        self.assertEqual(
            format_humanize(task, 1250),
            "Humanized. 1,000 credits used, 8,250 left. "
            "Some passages couldn't be rewritten and were left unchanged. You weren't charged for them. "
            "1,250 words were skipped because their language or the selected mode isn't supported.",
        )

    def test_other_humanize_terminal_messages(self):
        stopped = "This rewrite was stopped. No credits were used."
        busy = "The rewriter is busy right now. No credits were used. Try again in a minute."
        failed = "The rewrite failed. No credits were used. Try again in a minute."
        cases = [
            ({"status": "unchanged"}, "The rewrite left your text as it was. No credits were used."),
            ({"status": "failed", "reason": "not_humanized", "message": "Server text."}, NOT_HUMANIZED),
            ({"status": "failed", "reason": "not_humanized"}, NOT_HUMANIZED),
            ({"status": "failed", "reason": "queue_timeout"}, busy),
            ({"status": "failed", "reason": "unavailable"}, busy),
            ({"status": "failed", "reason": "unknown"}, failed),
            ({"status": "failed"}, failed),
            ({"status": "cancelled"}, stopped),
        ]
        for task, expected in cases:
            with self.subTest(task=task):
                self.assertEqual(format_humanize(task, 0), expected)

    def test_empty_completed_and_partial_rewrites_are_not_applied(self):
        for status in ("completed", "partial"):
            for output in ("", " \t\n", None):
                for charged, detail in [
                    (0, " No credits were used. Try again."),
                    (5000, " 5,000 credits were used. Contact support@aicheckerhumanizer.com "
                     "and we'll sort it out."),
                    (None, ""),
                ]:
                    with self.subTest(status=status, output=output, charged=charged):
                        task = {"status": status, "output": output, "creditsCharged": charged}
                        expected = "The rewrite came back empty, so your text wasn't changed." + detail
                        self.assertIsNone(rewrite_output(task))
                        self.assertEqual(format_humanize(task, 0), expected)

    def test_balance_shows_earliest_batch_with_remaining_credits(self):
        self.assertEqual(format_balance({"creditsRemaining": 0}), "You have 0 API credits.")
        self.assertEqual(format_balance({
            "creditsRemaining": 1245000,
            "batches": [
                {"remaining": 1243000, "expiresAt": "2027-12-18T10:00:00Z"},
                {"remaining": 0, "expiresAt": "2026-11-18T10:00:00Z"},
                {"remaining": 2000, "expiresAt": "2027-11-18T10:00:00Z"},
                {"remaining": 250, "expiresAt": "2027-11-18T11:00:00Z"},
            ],
        }), "You have 1,245,000 API credits. 2,000 of them expire on 2027-11-18.")

    def test_balance_parses_only_the_date_for_each_timestamp_format(self):
        for suffix in (".12+00:00", ".12345+00:00", "Z"):
            with self.subTest(suffix=suffix):
                self.assertEqual(format_balance({
                    "creditsRemaining": 1000,
                    "batches": [
                        {"remaining": 5, "expiresAt": "2027-1-01T10:00:00Z"},
                        {"remaining": 10, "expiresAt": "2027-02-30T10:00:00Z"},
                        {"remaining": 1000, "expiresAt": "2027-11-18T10:00:00" + suffix},
                    ],
                }), "You have 1,000 API credits. They expire on 2027-11-18.")


class SelectionTests(unittest.TestCase):
    def test_utf16_boundaries_for_bmp_and_astral_characters(self):
        self.assertEqual(utf16_points(""), {0: 0})
        self.assertEqual(utf16_points("aé\n"), {0: 0, 1: 1, 2: 2, 3: 3})
        self.assertEqual(
            utf16_points("a😀𝄞é"), {0: 0, 1: 1, 3: 2, 5: 3, 6: 4}
        )

    def test_rewrite_requires_original_text_at_tracked_region(self):
        self.assertTrue(should_replace(SELECTION, SELECTION))
        self.assertFalse(should_replace(SELECTION, SELECTION.strip()))
        self.assertFalse(should_replace(SELECTION, "Some edit."))
        self.assertFalse(should_replace(SELECTION, None))


if __name__ == "__main__":
    unittest.main()
