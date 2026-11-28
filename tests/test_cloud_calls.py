"""Tests for the bounded Cloud AI calls behind issue #6 (the scan loop
stalling while the provider hangs): no SDK retries, a total deadline per
article, a call slot the panel can't hog, and errors that reach stdout.
No network: the SDK clients are replaced by stand-ins.

Run from the project root:  python -m pytest tests -q
"""

import io
import os
import sys
import threading
import time
import types
import unittest
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import cloud_analyzer  # noqa: E402
import cloud_providers  # noqa: E402
from llm_prompts import AnalysisUnavailable  # noqa: E402


def fake_sdk(name, client_class):
    """A stand-in for the openai / anthropic package - the provider's
    exception classes and a client that records how it was built - so these
    tests neither need the SDKs installed nor depend on their versions."""
    class APIConnectionError(Exception):
        pass

    class APITimeoutError(APIConnectionError):
        pass

    class APIStatusError(Exception):
        def __init__(self, message="", status_code=500):
            super().__init__(message)
            self.message, self.status_code = message, status_code

    class RateLimitError(APIStatusError):
        pass

    class AuthenticationError(APIStatusError):
        pass

    class Client:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.max_retries = kwargs.get("max_retries", 2)

    return types.SimpleNamespace(
        __name__=name, APIConnectionError=APIConnectionError, APITimeoutError=APITimeoutError,
        APIStatusError=APIStatusError, RateLimitError=RateLimitError,
        AuthenticationError=AuthenticationError, **{client_class: Client})


class FakeSdkMixin:
    """Every test here runs against the stand-in SDKs."""

    def setUp(self):
        patcher = mock.patch.dict(sys.modules, {"openai": fake_sdk("openai", "OpenAI"),
                                                "anthropic": fake_sdk("anthropic", "Anthropic")})
        patcher.start()
        self.addCleanup(patcher.stop)
        super().setUp()


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def fake_openai_client(create):
    return types.SimpleNamespace(chat=types.SimpleNamespace(
        completions=types.SimpleNamespace(create=create)))


def reply(text):
    return types.SimpleNamespace(choices=[types.SimpleNamespace(
        message=types.SimpleNamespace(content=text), finish_reason="stop")])


class NoSdkRetriesTest(FakeSdkMixin, unittest.TestCase):

    def test_openai_client(self):
        p = cloud_providers.OpenAIProvider(api_key="k", model="m")
        self.assertEqual(p._client.kwargs["max_retries"], 0)
        self.assertEqual(p._client.kwargs["timeout"], cloud_providers.REQUEST_TIMEOUT)

    def test_anthropic_client(self):
        p = cloud_providers.AnthropicProvider(api_key="k", model="m")
        self.assertEqual(p._client.kwargs["max_retries"], 0)
        self.assertEqual(p._client.kwargs["timeout"], cloud_providers.REQUEST_TIMEOUT)


class ArticleDeadlineTest(FakeSdkMixin, unittest.TestCase):

    def setUp(self):
        super().setUp()
        self.clock = FakeClock()
        patcher = mock.patch.object(cloud_providers.time, "monotonic", self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)

    def analyzer(self, providers):
        a = cloud_analyzer.CloudAnalyzer.__new__(cloud_analyzer.CloudAnalyzer)
        a.ai_log_callback = lambda m: None
        a.providers = providers
        return a

    def test_a_hung_provider_costs_one_deadline_not_the_whole_list(self):
        calls = []

        class Hung:
            def complete(inner, prompt, system=None):
                calls.append(cloud_providers.time_left())
                self.clock.now += cloud_providers.REQUEST_TIMEOUT
                return None

        a = self.analyzer([(f"m{i}", Hung()) for i in range(4)])
        with mock.patch.object(cloud_analyzer, "build_market_prompt", return_value="p"):
            with self.assertRaises(AnalysisUnavailable):
                a.analyze_article("X", {"title": "t"}, [])
        # 4 models x 2 attempts = 8 calls without it; 300s allow 3.
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0], cloud_analyzer.ARTICLE_DEADLINE)
        # The budget ends with the article.
        self.assertIsNone(cloud_providers.time_left())

    def test_an_answer_within_the_deadline_is_used(self):
        class Ok:
            def complete(self, prompt, system=None):
                return '{"is_relevant": true}'

        a = self.analyzer([("m", Ok())])
        with mock.patch.object(cloud_analyzer, "build_market_prompt", return_value="p"):
            data = a.analyze_article("X", {"title": "t"}, [])
        self.assertEqual(data["model"], "m")

    def test_the_request_timeout_is_cut_to_the_budget_left(self):
        timeouts = []

        def create(**kwargs):
            timeouts.append(kwargs["timeout"])
            return reply("hi")

        p = cloud_providers.OpenAIProvider(api_key="k", model="m", log_callback=lambda m: None)
        p._client = fake_openai_client(create)
        with cloud_providers.budget(50):
            self.assertEqual(p.complete("q"), "hi")
        self.assertEqual(p.complete("q"), "hi")
        self.assertEqual(timeouts, [50, cloud_providers.REQUEST_TIMEOUT])

    def test_no_call_with_too_little_budget_left(self):
        create = mock.Mock()
        p = cloud_providers.OpenAIProvider(api_key="k", model="m", log_callback=lambda m: None)
        p._client = fake_openai_client(create)
        with redirect_stdout(io.StringIO()), cloud_providers.budget(5):
            self.assertIsNone(p.complete("q"))
        create.assert_not_called()

    def test_nested_budgets_keep_the_tighter_deadline(self):
        with cloud_providers.budget(100):
            with cloud_providers.budget(300):
                self.assertEqual(cloud_providers.time_left(), 100)
            with cloud_providers.budget(20, background=True):
                self.assertEqual(cloud_providers.time_left(), 20)
                self.assertTrue(cloud_providers._is_background())
            self.assertFalse(cloud_providers._is_background())
        self.assertIsNone(cloud_providers.time_left())


class CallGateTest(FakeSdkMixin, unittest.TestCase):

    def test_a_wait_is_bounded(self):
        gate = cloud_providers._CallGate()
        self.assertTrue(gate.acquire())
        start = time.monotonic()
        self.assertFalse(gate.acquire(timeout=0.05))
        self.assertLess(time.monotonic() - start, 2)
        gate.release()
        self.assertTrue(gate.acquire(timeout=0.05))
        gate.release()

    def test_background_work_gives_way_to_the_scan(self):
        gate = cloud_providers._CallGate()
        order = []
        self.assertTrue(gate.acquire())  # a call in flight

        def caller(name, background):
            if gate.acquire(timeout=5, background=background):
                order.append(name)
                gate.release()

        scan = threading.Thread(target=caller, args=("scan", False))
        panel = threading.Thread(target=caller, args=("panel", True))
        panel.start()
        time.sleep(0.05)
        scan.start()
        # Both waiting: the scan must get the slot first.
        deadline = time.monotonic() + 2
        while gate._urgent == 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        gate.release()
        scan.join(5)
        panel.join(5)
        self.assertEqual(order, ["scan", "panel"])

    def test_a_scan_call_out_of_time_waiting_for_the_slot_fails_cleanly(self):
        create = mock.Mock(return_value=reply("hi"))
        p = cloud_providers.OpenAIProvider(api_key="k", model="m", log_callback=lambda m: None)
        p._client = fake_openai_client(create)
        self.assertTrue(cloud_providers._CALL_LOCK.acquire())
        try:
            with mock.patch.object(cloud_providers, "MIN_CALL_SECONDS", 0.01), \
                    redirect_stdout(io.StringIO()), cloud_providers.budget(0.1):
                self.assertIsNone(p.complete("q"))
        finally:
            cloud_providers._CALL_LOCK.release()
        create.assert_not_called()
        # Not left held.
        self.assertTrue(cloud_providers._CALL_LOCK.acquire(timeout=1))
        cloud_providers._CALL_LOCK.release()


class ErrorsReachStdoutTest(FakeSdkMixin, unittest.TestCase):

    def setUp(self):
        super().setUp()
        cloud_providers._printed.clear()
        self.addCleanup(cloud_providers._printed.clear)

    def provider(self, logged):
        def create(**kwargs):
            raise RuntimeError("boom")

        p = cloud_providers.OpenAIProvider(api_key="k", model="m1", log_callback=logged.append)
        p._client = fake_openai_client(create)
        return p

    def test_printed_once_and_without_the_prompt(self):
        logged = []
        p = self.provider(logged)
        out = io.StringIO()
        with redirect_stdout(out):
            p.complete("SECRET PROMPT")
            p.complete("SECRET PROMPT")
        printed = out.getvalue()
        self.assertEqual(printed.count("Cloud AI Error: RuntimeError: boom"), 1)
        self.assertIn("[m1]", printed)
        self.assertNotIn("SECRET PROMPT", printed)
        # The dashboard log still gets every one.
        self.assertEqual(sum("Cloud AI Error" in m for m in logged), 2)

    def test_printed_again_after_the_interval(self):
        p = self.provider([])
        out = io.StringIO()
        clock = FakeClock()
        with mock.patch.object(cloud_providers.time, "monotonic", clock), redirect_stdout(out):
            p.complete("q")
            clock.now += cloud_providers.ERROR_PRINT_INTERVAL + 1
            p.complete("q")
        self.assertEqual(out.getvalue().count("boom"), 2)


class SameModelRetryTest(FakeSdkMixin, unittest.TestCase):
    """The panel and the weekly review try a model once more after a
    transient failure - but never past their deadline (#6)."""

    def setUp(self):
        super().setUp()
        self.clock = FakeClock()
        for patcher in (mock.patch.object(cloud_providers.time, "monotonic", self.clock),
                        mock.patch.object(cloud_providers.time, "sleep"),
                        redirect_stdout(io.StringIO())):
            patcher.__enter__()
            self.addCleanup(patcher.__exit__, None, None, None)
        cloud_providers._printed.clear()
        self.addCleanup(cloud_providers._printed.clear)

    def provider(self, *outcomes, model="m1", seconds=1):
        """An OpenAIProvider whose requests raise or answer in turn, each
        taking `seconds`."""
        sdk = sys.modules["openai"]
        queue = list(outcomes)
        calls = []

        def create(**kwargs):
            calls.append(kwargs["timeout"])
            self.clock.now += seconds
            outcome = queue.pop(0) if queue else "timeout"
            if outcome == "timeout":
                raise sdk.APITimeoutError("timed out")
            if outcome == "auth":
                raise sdk.AuthenticationError("bad key", status_code=401)
            if outcome == "400":
                raise sdk.APIStatusError("bad request", status_code=400)
            if outcome == "503":
                raise sdk.APIStatusError("unavailable", status_code=503)
            return reply(outcome)

        p = cloud_providers.OpenAIProvider(api_key="k", model=model, log_callback=lambda m: None)
        p._client = fake_openai_client(create)
        return p, calls

    def test_a_transient_failure_is_retried_once(self):
        for first in ("timeout", "503"):
            with self.subTest(first=first):
                p, calls = self.provider(first, "hi")
                self.assertEqual(cloud_providers.complete_retrying(p, "q"), "hi")
                self.assertEqual(len(calls), 2)
        p, calls = self.provider("timeout", "timeout", "hi")
        self.assertIsNone(cloud_providers.complete_retrying(p, "q"))
        self.assertEqual(len(calls), 2)

    def test_a_refusal_is_not_retried(self):
        for first in ("auth", "400"):
            with self.subTest(first=first):
                p, calls = self.provider(first, "hi")
                self.assertIsNone(cloud_providers.complete_retrying(p, "q"))
                self.assertEqual(len(calls), 1)

    def test_no_retry_past_the_budget(self):
        p, calls = self.provider("timeout", "hi", seconds=cloud_providers.REQUEST_TIMEOUT)
        with cloud_providers.budget(cloud_providers.REQUEST_TIMEOUT + 5):
            self.assertIsNone(cloud_providers.complete_retrying(p, "q"))
        self.assertEqual(len(calls), 1)

    def test_the_panel_retries_within_its_deadline(self):
        import panel
        ok, ok_calls = self.provider("timeout", '{"vote": "TRADE", "conviction": 7, "reason": "r"}')
        p = panel.Panel([("m1", ok)], log=lambda m: None)
        with cloud_providers.budget(panel.PANEL_DEADLINE, background=True):
            model, data = p._ask(0, "q")
        self.assertEqual((model, data["vote"]), ("m1", "TRADE"))
        self.assertEqual(len(ok_calls), 2)
        # A hung provider: each call takes the whole request timeout, and the
        # panel's deadline still holds - two calls of 120s in 240s, not
        # MODELS_PER_AGENT x 2 of them.
        hung = [self.provider(model=f"h{i}", seconds=cloud_providers.REQUEST_TIMEOUT)
                for i in range(2)]
        p = panel.Panel([(f"h{i}", prov) for i, (prov, _) in enumerate(hung)], log=lambda m: None)
        with cloud_providers.budget(panel.PANEL_DEADLINE, background=True):
            self.assertEqual(p._ask(0, "q"), (None, None))
        self.assertEqual(sum(len(calls) for _, calls in hung), 2)

    def test_the_weekly_review_retries_within_its_deadline(self):
        import tempfile
        import weekly_review
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        backgrounds = []
        p, calls = self.provider("timeout", "## Review")
        real_complete = p.complete

        def complete(prompt, system=None):
            backgrounds.append((cloud_providers._is_background(), cloud_providers.time_left()))
            return real_complete(prompt, system=system)

        p.complete = complete
        with mock.patch.object(weekly_review, "REVIEW_DIR", tmp.name), \
                mock.patch.object(weekly_review, "build_prompt", return_value="q"):
            path = weekly_review.write_review([("m1", p)], None, None, {}, log=lambda m: None)
        self.assertTrue(path)
        self.assertEqual(len(calls), 2)
        # Background work, within REVIEW_DEADLINE.
        self.assertTrue(all(bg for bg, _ in backgrounds))
        self.assertEqual(backgrounds[0][1], weekly_review.REVIEW_DEADLINE)
        self.assertIsNone(cloud_providers.time_left())


if __name__ == "__main__":
    unittest.main()
