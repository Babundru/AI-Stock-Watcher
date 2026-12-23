import random

import config
import cloud_providers
import triage_log
from cloud_providers import PROVIDERS
from llm_prompts import (PROMPT_VERSION, TRIAGE_VERSION, AnalysisUnavailable, build_market_prompt,
                         build_triage_prompt, parse_json_response)
from reddit_source import is_reddit_article

# Ollama gets a JSON-mode flag to force this; hosted chat APIs don't have an
# equivalent, so the constraint is stated in a system prompt instead.
JSON_ONLY_SYSTEM_PROMPT = (
    "Respond with a single JSON object only - no prose, no markdown code "
    "fences, no text before or after it."
)

# Calls a model gets before the request moves on to the next model. Hosted
# APIs fail transiently - a 500, a dropped connection, a momentary rate
# limit - and a second attempt usually goes through, which is cheaper than
# handing every article to a pricier fallback. Only a failed call is worth
# repeating: a call that returned something is never sent twice.
MODEL_ATTEMPTS = 2

# Seconds one article may spend on the models in total - every attempt and
# fallback, and the waits for the call slot the panel shares - before it is
# given up for this pass (and retried at a later one, like any failure).
# Without it a hung provider cost an article up to models x attempts x the
# request timeout, and the scan loop, which shows progress only between
# articles, passed the watchdog's limit (#6).
ARTICLE_DEADLINE = 300


class CloudAnalyzer:
    """Analyzes articles via a hosted AI API instead of a local model.

    Same prompt and JSON contract as the local (Ollama) analyzer - only the
    backend that executes it differs - so switching engines in Settings
    doesn't change what "relevant" or "CRITICAL" means. Which vendor
    actually runs the prompt is decided by CLOUD_AI_PROVIDER; see
    cloud_providers.py to add one beyond Anthropic/OpenAI.

    CLOUD_AI_MODEL may list several models, most preferred first: each
    request goes to the first one that gives a usable reply (see
    _ask_models). On by default, a short headline triage on the first
    model comes before that (see _triage).
    """

    def __init__(self, ai_log_callback=None):
        self.ai_log_callback = ai_log_callback
        # (model, provider) pairs, most preferred first.
        self.providers = []
        # Called with (article, audit) for every article the headline
        # triage turns away - audit None, or what the full analysis said
        # (see _triaged_out). Set by the backend.
        self.on_triaged_out = None

        # Read at construction (not import) so a settings change followed
        # by StockAppBackend.apply_settings() builds a fresh, current client.
        if not config.CLOUD_AI_API_KEY:
            print("Warning: Cloud AI is selected but no API key is configured. "
                  "Set one in Settings.")
            return

        provider_cls = PROVIDERS.get(config.CLOUD_AI_PROVIDER)
        if not provider_cls:
            print(f"Warning: unknown Cloud AI provider '{config.CLOUD_AI_PROVIDER}'. "
                  f"Available: {', '.join(PROVIDERS)}")
            return

        models = config.cloud_models()
        try:
            self.providers = [
                (model, provider_cls(
                    api_key=config.CLOUD_AI_API_KEY,
                    model=model,
                    base_url=config.CLOUD_AI_BASE_URL,
                    log_callback=ai_log_callback,
                ))
                for model in models
            ]
            print(f"Analyzer initialized in CLOUD MODE using {config.CLOUD_AI_PROVIDER}: "
                  f"{' -> '.join(models)}")
        except ImportError as e:
            print(f"Warning: {e}")

    def _log(self, msg):
        (self.ai_log_callback or print)(msg)

    def _ask_models(self, prompt):
        """(model, parsed JSON reply) from the first model, in priority
        order, that gives one - or (None, None) if none did.

        No model is taken out of the queue for a passing error: every
        request starts again at the preferred model, so one never pushes a
        whole scan onto a pricier fallback. Only a model the provider says it
        doesn't have (404 model_not_found) is left out, for a day
        (cloud_providers.usable). A model whose call fails outright (the provider has
        logged why) is simply retried, up to MODEL_ATTEMPTS calls, before
        the request moves on. A call that came back - even with a reply
        that wasn't JSON - is already paid for, so it is not repeated;
        that model just yields this one request to the next.

        All of it within ARTICLE_DEADLINE, which analyze_article sets: once
        that has run out no further call is made, and the article fails
        like any other.
        """
        providers = cloud_providers.usable(self.providers)
        for i, (model, provider) in enumerate(providers):
            if self._out_of_time():
                return None, None
            for attempt in range(1, MODEL_ATTEMPTS + 1):
                text = provider.complete(prompt, system=JSON_ONLY_SYSTEM_PROMPT)
                if text is not None:
                    break
                if self._out_of_time():
                    return None, None
                if cloud_providers.missing_since(provider) is not None:
                    break  # no such model: a second call would only say so again
                if attempt < MODEL_ATTEMPTS:
                    self._log(f"   ↪ {model} failed - retrying it "
                              f"(attempt {attempt + 1} of {MODEL_ATTEMPTS})")
            data = parse_json_response(text)
            if data:
                return model, data
            if i + 1 < len(providers):
                nxt = providers[i + 1][0]
                reason = ("failed every attempt" if text is None
                          else "gave no usable reply")
                self._log(f"   ↪ {model} {reason} - trying {nxt}")
        return None, None

    def _out_of_time(self):
        left = cloud_providers.time_left()
        if left is None or left >= cloud_providers.MIN_CALL_SECONDS:
            return False
        self._log(f"   ↪ no reply within {ARTICLE_DEADLINE // 60} min - skipping the article "
                  f"for this pass")
        return True

    def analyze_article(self, company, article, open_markets, portfolio_tickers=None):
        """The analysis dict, or None if the article isn't relevant (or has
        no text to judge). Raises AnalysisUnavailable when no model gave an
        answer at all, so the article is retried rather than written off."""
        if not self.providers:
            raise AnalysisUnavailable("cloud AI is not set up - check the API key and provider")

        prompt = build_market_prompt(company, article, open_markets, portfolio_tickers)
        if not prompt:
            return None

        audited = False
        with cloud_providers.budget(ARTICLE_DEADLINE):
            triaged = self._uses_triage(article)
            if triaged and self._triage(article, portfolio_tickers) is False:
                if not self._audit_this_one():
                    self._triaged_out(article, None)
                    return None
                # A check on the triage (CLOUD_TRIAGE_AUDIT_PCT): this one
                # gets the full analysis anyway, and what it says is recorded.
                audited = True
                self._log("   ↪ triage audit: analysing it in full anyway")
            model, data = self._ask_models(prompt)
        if not data:
            tried = f" (tried {len(self.providers)} models)" if len(self.providers) > 1 else ""
            raise AnalysisUnavailable(f"no usable reply from cloud AI{tried}")
        if audited:
            self._triaged_out(article, triage_log.audit_from(data))
        if not data.get('is_relevant', False):
            return None

        # Which model of the fallback list judged it, and against which
        # prompt - recorded on the trade, so results from different models
        # aren't pooled. An audited article (one the triage turned away)
        # ends in "a".
        data['model'] = model
        version = PROMPT_VERSION
        if triaged:
            version = f"{PROMPT_VERSION}+{TRIAGE_VERSION}{'a' if audited else ''}"
        data['prompt_version'] = version
        return data

    @staticmethod
    def _audit_this_one():
        pct = float(getattr(config, 'CLOUD_TRIAGE_AUDIT_PCT', 0) or 0)
        return pct > 0 and random.random() < pct

    def _triaged_out(self, article, audit):
        """Tell on_triaged_out (set by the backend, which records it in
        triage_log) about an article the triage turned away."""
        callback = getattr(self, 'on_triaged_out', None)
        if callback:
            try:
                callback(article, audit)
            except Exception as e:
                self._log(f"   (triage record failed: {e})")

    @staticmethod
    def _uses_triage(article):
        """Whether `article` gets the headline triage first. Not a Reddit
        post: its title is often a question or a joke, and what the post
        is worth is in its text and comments."""
        return bool(getattr(config, 'CLOUD_HEADLINE_TRIAGE', True)) and not is_reddit_article(article)

    def _triage(self, article, portfolio_tickers):
        """The first model's answer to the headline triage: False for a
        clear "not worth analysing", True for "worth it", None when there was
        no usable answer - which, like True, sends the article on to the full
        prompt. One call, on the first model only, not retried: a failed
        triage costs nothing but the full analysis the article would have
        had anyway."""
        prompt = build_triage_prompt(article, portfolio_tickers)
        if not prompt or not self.providers or self._out_of_time():
            return None
        model, provider = cloud_providers.usable(self.providers)[0]
        data = parse_json_response(provider.complete(prompt, system=JSON_ONLY_SYSTEM_PROMPT))
        verdict = data.get('relevant') if isinstance(data, dict) else None
        if verdict is False:
            self._log("   ⊘ Headline triage: not a stock-moving event - skipped")
            return False
        return True if verdict is True else None
