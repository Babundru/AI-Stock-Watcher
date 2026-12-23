"""
Cloud AI providers for CloudAnalyzer (see cloud_analyzer.py).

CloudAnalyzer only ever talks to BaseCloudProvider.complete() - it has no
idea which vendor it's calling. That's what makes this pluggable: to wire up
a new provider (Google Gemini, Mistral, Cohere, a local server, anything
with a Python SDK or an HTTP endpoint) -

  1. Subclass BaseCloudProvider below and implement complete().
  2. Add it to the PROVIDERS registry at the bottom of this file.
  3. Set CLOUD_AI_PROVIDER to that key (in Settings, or data/settings.json).

No other file needs to change. Every provider is constructed with the same
three settings (api_key, model, base_url) even if it ignores base_url, and
must never raise out of complete() - on failure it logs and returns None so
one bad call doesn't take down the scan loop.
"""

import contextlib
import threading
import time


class _CallGate:
    """One model request in flight at a time, across the whole process. The
    scan loop, the agent panel and the weekly reviewer each run on their own
    thread but share one API key, and Routera caps how many requests a key
    may have open at once: with the panel mid-alert, the scan's request came
    back "429 Concurrency limit exceeded" - and the SDK's own retries of that
    made one article cost minutes. Waiting here for the other call to finish
    is cheaper than being refused.

    Unlike a plain Lock, a wait here is bounded (by the caller's budget, see
    `budget`), and background work - the panel - gives way: while a
    foreground caller (the scan loop) waits, a background call does not take
    the slot, so the panel delays an article by one call at most, not by its
    whole run (#6).
    """

    def __init__(self):
        self._cond = threading.Condition()
        self._busy = False
        self._urgent = 0  # foreground callers waiting

    def acquire(self, timeout=None, background=False):
        """True once the slot is ours; False if `timeout` ran out first."""
        with self._cond:
            if not background:
                self._urgent += 1
            try:
                if not self._cond.wait_for(
                        lambda: not self._busy and (not background or self._urgent == 0),
                        timeout=timeout):
                    return False
                self._busy = True
                return True
            finally:
                if not background:
                    self._urgent -= 1
                    # A background caller may have been waiting on us.
                    self._cond.notify_all()

    def release(self):
        with self._cond:
            self._busy = False
            self._cond.notify_all()


_CALL_LOCK = _CallGate()

# The calling thread's time budget and priority (see `budget`). Thread-local,
# so a deadline set by the scan loop never applies to the panel's thread.
_context = threading.local()

# A call is not started with less than this left of its budget: it could
# only time out.
MIN_CALL_SECONDS = 10


@contextlib.contextmanager
def budget(seconds=None, background=None):
    """Bound every model call this thread makes inside the block - the waits
    for the call slot and the requests themselves - to `seconds` in total,
    and/or mark them as background work that yields to the scan loop.
    Nested budgets keep the tighter deadline."""
    prev = (getattr(_context, 'deadline', None), getattr(_context, 'background', False))
    if seconds is not None:
        deadline = time.monotonic() + seconds
        _context.deadline = deadline if prev[0] is None else min(prev[0], deadline)
    if background is not None:
        _context.background = background
    try:
        yield
    finally:
        _context.deadline, _context.background = prev


def time_left():
    """Seconds left of this thread's budget, or None when it has none."""
    deadline = getattr(_context, 'deadline', None)
    return None if deadline is None else deadline - time.monotonic()


def _is_background():
    return getattr(_context, 'background', False)


# Cloud AI errors also go to stdout - journald on the VM - so an outage
# shows in the journal, not only in the dashboard's log. At most once per
# model and kind of error per this many seconds: an outage fails every
# article, and the disk has little write capacity to spare.
ERROR_PRINT_INTERVAL = 600
_printed = {}
_printed_lock = threading.Lock()


def _print_error(key, msg):
    now = time.monotonic()
    with _printed_lock:
        last = _printed.get(key)
        if last is not None and now - last < ERROR_PRINT_INTERVAL:
            return
        if len(_printed) > 64:
            _printed.clear()
        _printed[key] = now
    print(msg[:300], flush=True)


class _OutOfTime(Exception):
    """The calling thread's budget ran out before the request could go."""


# Seconds to wait for one completion. Generous for a long article, but far
# below the SDKs' 10-minute defaults, which would freeze the scan loop on a
# single stuck connection.
REQUEST_TIMEOUT = 120

# The SDKs retry a failed request twice by default, each try up to
# REQUEST_TIMEOUT: with a hung provider one call could cost six minutes. The
# fallback model list (and CloudAnalyzer.MODEL_ATTEMPTS) is the retry; the
# panel and the weekly review retry through complete_retrying() below.
MAX_RETRIES = 0

# complete_retrying(): one more call to the same model after a transient
# failure (a timeout, a dropped connection, a rate limit, a 5xx), RETRY_PAUSE
# seconds later - never after a refused key or a 4xx, which would only fail
# again, and never past the thread's budget (see `budget`), so a retry
# can't hold up the scan loop any longer than the caller's deadline allows.
SAME_MODEL_RETRIES = 1
RETRY_PAUSE = 2
_TRANSIENT_KINDS = ('rate', 'timeout', 'connection')
_TRANSIENT_STATUSES = (408, 409, 429)


def _note_failure(kind):
    """Remember, for this thread, why its last call failed."""
    _context.last_error = kind


def _is_transient(kind):
    if kind in _TRANSIENT_KINDS:
        return True
    if isinstance(kind, str) and kind.startswith('status '):
        try:
            code = int(kind.split()[1])
        except (IndexError, ValueError):
            return False
        return code >= 500 or code in _TRANSIENT_STATUSES
    return False


# How long a model the provider says it doesn't have (a 404 model_not_found: a
# mistyped name, or one withdrawn) is left out for. Until strategy v12 it was
# called again, and failed again, for every article. Kept on the provider
# object, so in memory only: a restart or a saved setting tries it afresh.
MISSING_MODEL_SECONDS = 24 * 3600


def _says_model_missing(status, message):
    """Whether an API error means "no such model" - and not some other 404,
    like a wrong base URL."""
    if status != 404:
        return False
    text = str(message or '').lower()
    return 'model_not_found' in text or (
        'model' in text and any(s in text for s in ('not found', 'not_found', 'does not exist')))


def missing_since(provider):
    """BaseCloudProvider.missing_since, or None for an object without one."""
    check = getattr(provider, 'missing_since', None)
    since = check() if callable(check) else None
    return since if isinstance(since, (int, float)) else None


def usable(providers):
    """The (model, provider) pairs worth calling: all but the models the
    provider said it doesn't have (MISSING_MODEL_SECONDS). When that leaves
    none, the one that went missing last is kept, so there is always a model
    to ask."""
    providers = list(providers or [])
    alive = [p for p in providers if missing_since(p[1]) is None]
    return alive or sorted(providers, key=lambda p: missing_since(p[1]))[-1:]


def complete_retrying(provider, prompt, system=None, retries=None, log=None):
    """provider.complete(), tried once more (SAME_MODEL_RETRIES) when it
    failed transiently and the thread's budget leaves room for another
    call. The panel and the weekly review use it; CloudAnalyzer has its
    own MODEL_ATTEMPTS. Returns the text, or None."""
    retries = SAME_MODEL_RETRIES if retries is None else retries
    for attempt in range(retries + 1):
        _context.last_error = None
        text = (provider.complete(prompt) if system is None
                else provider.complete(prompt, system=system))
        if text is not None:
            return text
        kind = getattr(_context, 'last_error', None)
        if attempt >= retries or not _is_transient(kind):
            return None
        left = time_left()
        if left is not None and left < RETRY_PAUSE + MIN_CALL_SECONDS:
            return None
        if log:
            log(f"   ↪ {getattr(provider, 'model', 'model')} failed ({kind}) - retrying it once")
        time.sleep(RETRY_PAUSE)
    return None

# Most tokens one reply may use. The prompt asks for step-by-step reasoning
# before the verdict, and on a reasoning model the hidden reasoning counts
# against this budget too: at 1024 a reply could run out before its JSON was
# closed, and that came back as "no usable reply" - an engine outage, as far
# as the scan loop could tell. Only the tokens actually used are billed.
MAX_TOKENS = 4096


class BaseCloudProvider:
    """Common constructor + logging for every provider.

    __init__ is where an SDK client should be built - do it there rather
    than lazily in complete(), so a missing package or a malformed base_url
    surfaces immediately (CloudAnalyzer treats ImportError from here as
    "provider unavailable" and logs it once, instead of per-article).
    """

    def __init__(self, api_key, model, base_url=None, log_callback=None):
        self.api_key = api_key
        self.model = model
        self.base_url = base_url or None
        self.log_callback = log_callback
        self._missing_since = None

    def missing_since(self):
        """When (time.monotonic) the provider last said it has no such model,
        or None - never, or longer ago than MISSING_MODEL_SECONDS."""
        since = self._missing_since
        if since is None or time.monotonic() - since >= MISSING_MODEL_SECONDS:
            return None
        return since

    def _status_error(self, status, message, detail=None):
        """An API error response. "No such model" also takes the model out
        of use (see `usable`), said once on stdout rather than per article."""
        text = f"Cloud AI Error ({status}): {message}"
        if _says_model_missing(status, f"{message} {detail or ''}") and self.missing_since() is None:
            self._missing_since = time.monotonic()
            _note_failure(f"status {status}")
            note = (f"Cloud AI: the provider has no model {self.model!r} (404) - it is skipped for "
                    f"{MISSING_MODEL_SECONDS // 3600} hours while another model is configured")
            if self.log_callback:
                self._log(text)
                self._log(note)
            print(note, flush=True)
            return
        self._error(f"status {status}", text)

    def _log(self, msg):
        # Only print when nobody else is collecting this. Under server.py the
        # callback is the dashboard's own log buffer, and printing as well
        # sent every prompt preview and response to stdout -> journald ->
        # disk, on a box whose disk has ~45 write IOPS to spare. The desktop
        # GUI passes a callback too; a bare script with none still gets the
        # output on stdout.
        if self.log_callback:
            self.log_callback(msg)
        else:
            print(msg)

    def _error(self, kind, msg):
        """A failed call: to the log as usual, and to stdout (journald) too,
        rate-limited - only the error, never a prompt or a response."""
        _note_failure(kind)
        self._log(msg)
        if self.log_callback:
            _print_error((self.model, kind), f"{msg} [{self.model}]")

    def _call(self, send):
        """`send(timeout)` - the SDK request - run holding the call slot and
        within this thread's budget (see `budget`). Raises _OutOfTime when
        the budget runs out before the request can go."""
        left = time_left()
        if left is not None and left < MIN_CALL_SECONDS:
            raise _OutOfTime("no time left for this request")
        if not _CALL_LOCK.acquire(timeout=left, background=_is_background()):
            raise _OutOfTime(f"waited {left:.0f}s for another model request to finish")
        try:
            timeout = REQUEST_TIMEOUT
            left = time_left()
            if left is not None:
                # The wait used part of the budget.
                if left < MIN_CALL_SECONDS:
                    raise _OutOfTime("no time left for this request")
                timeout = min(timeout, left)
            return send(timeout)
        finally:
            _CALL_LOCK.release()

    def complete(self, prompt, system=None):
        """Send `prompt` (with an optional `system` instruction) and return
        the model's text response, or None on failure. Must not raise."""
        raise NotImplementedError


class AnthropicProvider(BaseCloudProvider):
    """Anthropic Claude, via the official `anthropic` SDK."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        try:
            import anthropic
        except ImportError:
            raise ImportError("The 'anthropic' package is not installed. Run: pip install anthropic")
        self._sdk = anthropic
        # The SDK default timeout is 10 minutes; one hung request would
        # stall the whole scan loop for that long.
        self._client = anthropic.Anthropic(api_key=self.api_key, base_url=self.base_url,
                                           timeout=REQUEST_TIMEOUT, max_retries=MAX_RETRIES)

    def complete(self, prompt, system=None):
        anthropic = self._sdk
        preview = prompt[:500] + "..." if len(prompt) > 500 else prompt
        self._log(f"--> SENT TO {self.model}:\n{preview}")
        try:
            kwargs = {
                "model": self.model,
                "max_tokens": MAX_TOKENS,
                "messages": [{"role": "user", "content": prompt}],
            }
            if system:
                kwargs["system"] = system
            response = self._call(lambda t: self._client.messages.create(**kwargs, timeout=t))
            text = next((b.text for b in response.content if b.type == "text"), "")
            if getattr(response, "stop_reason", None) == "max_tokens":
                self._log(f"Cloud AI warning: {self.model} ran out of tokens ({MAX_TOKENS}) "
                          f"- the reply is cut off")
            self._log(f"<-- RESPONSE:\n{text}")
            return text
        except _OutOfTime as e:
            self._error("budget", f"Cloud AI Error: out of time ({e}).")
        except anthropic.AuthenticationError:
            self._error("auth", "Cloud AI Error: invalid API key.")
        except anthropic.RateLimitError as e:
            self._error("rate", f"Cloud AI Error: rate limited ({e}).")
        except anthropic.APIStatusError as e:
            self._status_error(e.status_code, e.message, getattr(e, 'body', None))
        except anthropic.APITimeoutError:
            self._error("timeout", "Cloud AI Error: the request timed out.")
        except anthropic.APIConnectionError as e:
            self._error("connection", f"Cloud AI Error: connection failed ({e}).")
        except Exception as e:
            # The contract is "never raise": anything else (a malformed
            # response, an SDK bug) must not take the scan loop down.
            self._error(type(e).__name__, f"Cloud AI Error: {type(e).__name__}: {e}")
        return None


class OpenAIProvider(BaseCloudProvider):
    """OpenAI, and any OpenAI-compatible third-party API - Groq, Together,
    DeepSeek, Fireworks, OpenRouter, a local vLLM/llama.cpp server, etc. -
    by pointing `base_url` at that provider's endpoint. The wire format
    (chat.completions) is the same either way; only the key and host differ.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        try:
            import openai
        except ImportError:
            raise ImportError("The 'openai' package is not installed. Run: pip install openai")
        self._sdk = openai
        self._client = openai.OpenAI(api_key=self.api_key, base_url=self.base_url,
                                     timeout=REQUEST_TIMEOUT, max_retries=MAX_RETRIES)

    def complete(self, prompt, system=None):
        openai = self._sdk
        preview = prompt[:500] + "..." if len(prompt) > 500 else prompt
        self._log(f"--> SENT TO {self.model}:\n{preview}")
        messages = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        try:
            response = self._call(lambda t: self._client.chat.completions.create(
                model=self.model, max_tokens=MAX_TOKENS, messages=messages, timeout=t,
            ))
            choice = response.choices[0]
            text = choice.message.content or ""
            if getattr(choice, "finish_reason", None) == "length":
                self._log(f"Cloud AI warning: {self.model} ran out of tokens ({MAX_TOKENS}) "
                          f"- the reply is cut off")
            self._log(f"<-- RESPONSE:\n{text}")
            return text
        except _OutOfTime as e:
            self._error("budget", f"Cloud AI Error: out of time ({e}).")
        except openai.AuthenticationError:
            self._error("auth", "Cloud AI Error: invalid API key.")
        except openai.RateLimitError as e:
            self._error("rate", f"Cloud AI Error: rate limited ({e}).")
        except openai.APIStatusError as e:
            self._status_error(e.status_code, e.message, getattr(e, 'body', None))
        except openai.APITimeoutError:
            self._error("timeout", "Cloud AI Error: the request timed out.")
        except openai.APIConnectionError as e:
            self._error("connection", f"Cloud AI Error: connection failed ({e}).")
        except Exception as e:
            self._error(type(e).__name__, f"Cloud AI Error: {type(e).__name__}: {e}")
        return None


class OpenRouterProvider(OpenAIProvider):
    """OpenRouter - one API key routing to many hosted models (Anthropic,
    OpenAI, Google, Meta, ...) behind an OpenAI-compatible endpoint. This is
    exactly OpenAIProvider with the endpoint defaulted, so a base_url
    doesn't need to be typed in Settings; an explicit CLOUD_AI_BASE_URL
    still overrides it. Model names are provider-namespaced, e.g.
    "anthropic/claude-opus-5" or "openai/gpt-4o".
    """

    DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"

    def __init__(self, *args, **kwargs):
        kwargs["base_url"] = kwargs.get("base_url") or self.DEFAULT_BASE_URL
        super().__init__(*args, **kwargs)


class RouteraProvider(BaseCloudProvider):
    """Routera (https://www.routera.one) - a one-key-many-models router,
    key prefix "rta_...". Model names are provider-namespaced, e.g.
    "anthropic/claude-opus-5" or "openai/gpt-5.5" - but unlike OpenRouter,
    Routera exposes two different wire formats depending on that prefix:
    OpenAI-style chat.completions at "https://api.routera.one/v1" for
    everything else, and Anthropic's native Messages format at
    "https://api.routera.one" (root - the Anthropic SDK appends
    /v1/messages itself) for "anthropic/..." models. Sending an
    Anthropic-prefixed model to the OpenAI-style endpoint fails with
    "400 anthropic_requires_messages", so this dispatches to whichever
    underlying provider matches the model prefix instead of always using
    one SDK.
    """

    OPENAI_BASE_URL = "https://api.routera.one/v1"
    ANTHROPIC_BASE_URL = "https://api.routera.one"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._delegate = None

    def missing_since(self):
        # The delegate makes the calls, so it is the one that is told.
        return self._delegate.missing_since() if self._delegate else None

    def _build_delegate(self):
        if self.model.startswith("anthropic/"):
            return AnthropicProvider(
                api_key=self.api_key, model=self.model,
                base_url=self.ANTHROPIC_BASE_URL, log_callback=self.log_callback,
            )
        return OpenAIProvider(
            api_key=self.api_key, model=self.model,
            base_url=self.base_url or self.OPENAI_BASE_URL, log_callback=self.log_callback,
        )

    def complete(self, prompt, system=None):
        # Built lazily (not in __init__) so a missing SDK for whichever
        # branch this model doesn't need is never imported at all.
        if self._delegate is None:
            try:
                self._delegate = self._build_delegate()
            except ImportError as e:
                # complete() must not raise. With a model list mixing
                # "anthropic/..." and other vendors, one branch's SDK being
                # missing should fail just that model, not the whole scan.
                self._error("import", f"Cloud AI Error: {e}")
                return None
        return self._delegate.complete(prompt, system=system)


# Registry consulted by CloudAnalyzer. Add new providers here.
PROVIDERS = {
    "anthropic": AnthropicProvider,
    "openai": OpenAIProvider,
    "openrouter": OpenRouterProvider,
    "routera": RouteraProvider,
}
