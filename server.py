"""
Headless entry point.

Runs StockAppBackend the same way gui.py does, but with no Tkinter window,
and serves a small web dashboard (status/alerts/logs/portfolio/sources/
keywords) over HTTP so the app can be checked from any device - a phone
browser, another PC, wherever - instead of only from whatever machine has
the desktop GUI installed.

This is meant to run on a server (a VM, not your desktop) with the port
reachable only over a private network like Tailscale (see DEPLOY.md) - the
whole dashboard also sits behind an HTTP Basic Auth login (set
DASHBOARD_USERNAME / DASHBOARD_PASSWORD in data/settings.json) as a second
layer, but that alone is not safe to expose to the raw public internet:
Basic Auth sends the password in a trivially-decodable form on every
request unless the connection is already encrypted, and Tailscale is what
provides that here.

Run with:  python server.py
"""
import collections
import datetime
import hmac
import os
import signal
import socket
import sys
import threading
import time

# Every data file is addressed as "data/..." relative to the working
# directory. Pin it to this file's folder so the service behaves the same
# whether systemd set WorkingDirectory or someone ran it from elsewhere.
os.chdir(os.path.dirname(os.path.abspath(__file__)))

from flask import Flask, jsonify, request, send_from_directory

import alert_history
import config
import paper_account
from broker import is_paper_account
import strategy
from cloud_providers import PROVIDERS
from costs import APPROX_USD_PER_UNIT
from local_time import now_local
from main import SellRefused, StockAppBackend
from portfolio_manager import PortfolioManager
from portfolio_history import compute_history
from price_lookup import fetch_history, fetch_prices
from source_manager import SourceManager, source_trust
import reddit_source
from keyword_manager import KeywordManager

MAX_LOG_LINES = 2000
MAX_ALERTS = 500
HOST = "0.0.0.0"
PORT = 8000

WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")


class DashboardState:
    """Thread-safe holder for everything the web dashboard polls.

    gui.py keeps the equivalent of this in Tkinter queues drained on the
    main thread. A Flask app handles each request on its own thread, so
    this uses a plain lock instead.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self.logs = collections.deque(maxlen=MAX_LOG_LINES)
        self.log_seq = 0
        # Seeded from disk so the Alerts panel shows recent history right
        # after a restart instead of sitting empty until the next alert -
        # only the newest MAX_HISTORY were ever persisted, well under
        # MAX_ALERTS, so this never truncates anything.
        self.alerts = collections.deque(alert_history.load(), maxlen=MAX_ALERTS)
        self.activity = "Idle"
        self.stats = {'scanned': 0, 'alerts': 0, 'skipped': 0}

    def add_log(self, message):
        with self._lock:
            self.log_seq += 1
            self.logs.append({
                'seq': self.log_seq,
                'text': message,
                'time': now_local().strftime('%H:%M:%S'),
            })

    def add_alert(self, alert):
        with self._lock:
            entry = dict(alert)
            ts = entry.get('time')
            entry['time'] = ts.isoformat() if isinstance(ts, datetime.datetime) else ts
            self.alerts.appendleft(entry)
            alert_history.save(self.alerts)

    def set_status(self, activity, stats):
        with self._lock:
            self.activity = activity
            self.stats = dict(stats)

    def clear_alerts(self):
        with self._lock:
            self.alerts.clear()
            alert_history.clear()

    def snapshot(self, since_log_seq=0):
        with self._lock:
            return {
                'activity': self.activity,
                'stats': dict(self.stats),
                'logs': [l for l in self.logs if l['seq'] > since_log_seq],
                'alerts': list(self.alerts),
            }


state = DashboardState()
# The dashboard and the scan loop share one instance of each manager, so a
# holding or source added here is seen by the running scan immediately -
# separate instances used to write the file but leave the backend's
# in-memory copy stale until a restart.
portfolio_mgr = PortfolioManager()
source_mgr = SourceManager()
keyword_mgr = KeywordManager()
backend = StockAppBackend(
    log_callback=state.add_log,
    alert_callback=state.add_alert,
    status_callback=state.set_status,
    portfolio_mgr=portfolio_mgr,
    source_mgr=source_mgr,
)
# Show the persisted counters straight away rather than zeros until the
# first status callback.
state.set_status("Idle", backend.stats)

app = Flask(__name__)


def _digest_eq(a, b):
    # compare_digest refuses str operands containing non-ASCII characters
    # (TypeError), which would turn a password with an accent into a 500.
    return hmac.compare_digest((a or "").encode("utf-8"), (b or "").encode("utf-8"))


def _login_required():
    if not config.DASHBOARD_PASSWORD:
        return False
    auth = request.authorization
    if auth is None:
        return True
    user_ok = _digest_eq(auth.username, config.DASHBOARD_USERNAME)
    pass_ok = _digest_eq(auth.password, config.DASHBOARD_PASSWORD)
    return not (user_ok and pass_ok)


@app.before_request
def require_login():
    if _login_required():
        return (
            "Login required",
            401,
            {"WWW-Authenticate": 'Basic realm="Stocks AI"'},
        )


def _reload_analyzer_keywords():
    if backend and hasattr(backend.analyzer, "reload_keywords"):
        backend.analyzer.reload_keywords()


@app.route("/")
def index():
    return send_from_directory(WEB_DIR, "index.html")


@app.route("/api/engine")
def api_engine():
    return jsonify({
        "engine": backend.engine_description(),
        # The Keywords tab only drives scoring when neither AI engine is on.
        "ai_active": bool(config.USE_CLOUD_AI or config.USE_LOCAL_LLM),
    })


# Settings the dashboard may read and write. Secrets are never echoed back:
# the API key and dashboard password come out as "is one set" flags only,
# and a blank value on save means "leave it as it is".
_SETTINGS_PUBLIC = (
    "NTFY_TOPIC", "NOTIFY_OWNERSHIP", "SCAN_EUROPE",
    "USE_CLOUD_AI", "CLOUD_AI_PROVIDER", "CLOUD_AI_MODEL", "CLOUD_AI_BASE_URL",
    "USE_LOCAL_LLM", "LOCAL_MODEL_NAME", "OLLAMA_NUM_THREADS", "OLLAMA_URL",
    "PAPER_COST_PCT", "PAPER_BUDGET", "PAPER_RISK_PCT", "PAPER_MAX_POSITION_PCT",
    "PAPER_FEE_PER_ORDER", "PAPER_FX_FEE_PCT",
    "PAPER_MAX_RISK_PCT", "PAPER_HOME_CURRENCY", "PAPER_ACCOUNT_SINCE",
    "DASHBOARD_USERNAME",
    "ALLOW_SHORTS", "NOTIFY_SHORTS", "SHORT_MIN_IMPACT", "SHORT_MIN_PRICE_USD",
    "MIN_CONFIDENCE", "LET_WINNERS_RUN",
    "MAX_OPEN_POSITIONS", "STOP_ATR_MULT",
    "REDDIT_ENABLED", "REDDIT_COMMENTS_PER_POST", "REDDIT_COMMENT_DELAY_MIN", "REDDIT_CAN_TRADE",
    "IBKR_ENABLED", "IBKR_HOST", "IBKR_PORT", "IBKR_CLIENT_ID", "IBKR_ACCOUNT",
)
_SETTINGS_SECRET = ("CLOUD_AI_API_KEY", "DASHBOARD_PASSWORD")


def _settings_payload():
    out = {key: getattr(config, key) for key in _SETTINGS_PUBLIC}
    key = config.CLOUD_AI_API_KEY or ""
    out["cloud_api_key_set"] = bool(key)
    out["cloud_api_key_hint"] = ("…" + key[-4:]) if len(key) >= 8 else ""
    out["dashboard_password_set"] = bool(config.DASHBOARD_PASSWORD)
    out["providers"] = list(PROVIDERS)
    out["engine"] = backend.engine_description()
    out["ai_active"] = bool(config.USE_CLOUD_AI or config.USE_LOCAL_LLM)
    out["ibkr_status"] = backend.broker_status()
    return out


@app.route("/api/settings", methods=["GET", "POST"])
def api_settings():
    """The Settings dialog, for a backend that only exists as a service on
    a VM. POST any subset of the public keys (plus CLOUD_AI_API_KEY /
    DASHBOARD_PASSWORD to replace them, or clear_api_key: true to drop the
    key). Persists to data/settings.json and applies live: the engine is
    rebuilt, the notifier re-reads its topic, no restart.
    """
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        updates = {k: body[k] for k in _SETTINGS_PUBLIC if k in body}
        for secret in _SETTINGS_SECRET:
            value = body.get(secret)
            if isinstance(value, str) and value.strip():
                updates[secret] = value.strip()
        if body.get("clear_api_key"):
            updates["CLOUD_AI_API_KEY"] = ""

        provider = updates.get("CLOUD_AI_PROVIDER")
        if provider is not None and provider not in PROVIDERS:
            return jsonify({"error": f"provider must be one of {list(PROVIDERS)}"}), 400
        try:
            if "OLLAMA_NUM_THREADS" in updates and int(updates["OLLAMA_NUM_THREADS"]) < 1:
                return jsonify({"error": "OLLAMA_NUM_THREADS must be at least 1"}), 400
            if "PAPER_COST_PCT" in updates and not (0 <= float(updates["PAPER_COST_PCT"]) < 1):
                return jsonify({"error": "PAPER_COST_PCT must be a fraction between 0 and 1"}), 400
            if "PAPER_FEE_PER_ORDER" in updates and not (0 <= float(updates["PAPER_FEE_PER_ORDER"]) <= 50):
                return jsonify({"error": "PAPER_FEE_PER_ORDER must be between 0 and 50"}), 400
            if "PAPER_FX_FEE_PCT" in updates and not (0 <= float(updates["PAPER_FX_FEE_PCT"]) <= 0.05):
                return jsonify({"error": "PAPER_FX_FEE_PCT must be between 0% and 5%"}), 400
            if "PAPER_BUDGET" in updates and not (50 <= float(updates["PAPER_BUDGET"]) <= 10_000_000):
                return jsonify({"error": "PAPER_BUDGET must be between 50 and 10,000,000"}), 400
            if "PAPER_RISK_PCT" in updates and not (0.001 <= float(updates["PAPER_RISK_PCT"]) <= 0.05):
                return jsonify({"error": "PAPER_RISK_PCT must be between 0.1% and 5%"}), 400
            if "PAPER_MAX_POSITION_PCT" in updates and not (0.01 <= float(updates["PAPER_MAX_POSITION_PCT"]) <= 1):
                return jsonify({"error": "PAPER_MAX_POSITION_PCT must be between 1% and 100%"}), 400
            if "PAPER_MAX_RISK_PCT" in updates and not (0 <= float(updates["PAPER_MAX_RISK_PCT"]) <= 0.25):
                return jsonify({"error": "PAPER_MAX_RISK_PCT must be between 0% and 25%"}), 400
            if "PAPER_HOME_CURRENCY" in updates:
                currency = str(updates["PAPER_HOME_CURRENCY"] or "").strip().upper()
                if currency not in APPROX_USD_PER_UNIT:
                    return jsonify({"error": f"PAPER_HOME_CURRENCY must be one of "
                                             f"{', '.join(APPROX_USD_PER_UNIT)}"}), 400
            if updates.get("PAPER_ACCOUNT_SINCE"):
                try:
                    since = paper_account.start_time(updates["PAPER_ACCOUNT_SINCE"])
                except ValueError:
                    return jsonify({"error": "PAPER_ACCOUNT_SINCE must be a date like 2026-12-23, "
                                             "or empty"}), 400
                # Until it came no trade would count, or use any cash.
                if since > time.time():
                    return jsonify({"error": "PAPER_ACCOUNT_SINCE can't be in the future"}), 400
            if "SHORT_MIN_PRICE_USD" in updates and not (0 <= float(updates["SHORT_MIN_PRICE_USD"]) <= 1000):
                return jsonify({"error": "SHORT_MIN_PRICE_USD must be between 0 and 1000"}), 400
            if "MIN_CONFIDENCE" in updates and not (0 <= int(updates["MIN_CONFIDENCE"]) <= 100):
                return jsonify({"error": "MIN_CONFIDENCE must be between 0 and 100"}), 400
            # Capped for the 1GB VM: every open position is priced on every
            # watch check.
            if "MAX_OPEN_POSITIONS" in updates and not (1 <= int(updates["MAX_OPEN_POSITIONS"]) <= 50):
                return jsonify({"error": "MAX_OPEN_POSITIONS must be between 1 and 50"}), 400
            if "STOP_ATR_MULT" in updates and not (0 <= float(updates["STOP_ATR_MULT"]) <= 10):
                return jsonify({"error": "STOP_ATR_MULT must be between 0 and 10"}), 400
            if "SHORT_MIN_IMPACT" in updates and str(updates["SHORT_MIN_IMPACT"]).upper() not in config.IMPACT_LEVELS:
                return jsonify({"error": f"SHORT_MIN_IMPACT must be one of {config.IMPACT_LEVELS}"}), 400
            if "REDDIT_COMMENTS_PER_POST" in updates and not (0 <= int(updates["REDDIT_COMMENTS_PER_POST"]) <= 25):
                return jsonify({"error": "REDDIT_COMMENTS_PER_POST must be between 0 and 25"}), 400
            if "REDDIT_COMMENT_DELAY_MIN" in updates and not (0 <= int(updates["REDDIT_COMMENT_DELAY_MIN"]) <= 240):
                return jsonify({"error": "REDDIT_COMMENT_DELAY_MIN must be between 0 and 240"}), 400
            if "IBKR_PORT" in updates and not (1 <= int(updates["IBKR_PORT"]) <= 65535):
                return jsonify({"error": "IBKR_PORT must be between 1 and 65535"}), 400
            if "IBKR_CLIENT_ID" in updates and not (0 <= int(updates["IBKR_CLIENT_ID"]) <= 999999):
                return jsonify({"error": "IBKR_CLIENT_ID must be between 0 and 999999"}), 400
            # broker.py refuses a live account at connect; refusing it here
            # too says so before anything is saved.
            account = str(updates.get("IBKR_ACCOUNT") or "").strip().upper()
            if account and not is_paper_account(account):
                return jsonify({"error": "IBKR_ACCOUNT must be a paper account (DU...)"}), 400
            if "IBKR_ACCOUNT" in updates:
                updates["IBKR_ACCOUNT"] = account
            config.save_settings(updates)
        except (KeyError, TypeError, ValueError) as e:
            return jsonify({"error": f"invalid setting: {e}"}), 400
        except OSError as e:
            return jsonify({"error": f"could not write settings: {e}"}), 500
        backend.apply_settings()
    return jsonify(_settings_payload())


@app.route("/api/reload", methods=["POST"])
def api_reload():
    """Re-read every JSON file under data/ - for edits made by hand (over
    SSH, say) while the service is running. The desktop app's "Reload
    config" button, for the web."""
    config.reload_from_disk(verbose=False)
    portfolio_mgr.reload()
    source_mgr.reload()
    keyword_mgr.reload()
    backend.apply_settings()
    _reload_analyzer_keywords()
    return jsonify(_settings_payload())


@app.route("/api/alerts", methods=["DELETE"])
def api_alerts_clear():
    state.clear_alerts()
    return jsonify({"cleared": True})


@app.route("/api/state")
def api_state():
    since = request.args.get("since", 0, type=int)
    data = state.snapshot(since_log_seq=since)
    data['running'] = backend.running
    # Seconds left rather than a time of day, so the dashboard's countdown
    # doesn't depend on the phone's clock agreeing with this machine's.
    countdown = backend.next_scan_countdown()
    data['next_scan'] = {'in': round(countdown[0]), 'of': countdown[1]} if countdown else None
    return jsonify(data)


@app.route("/api/sensitivity", methods=["GET", "POST"])
def api_sensitivity():
    """Weakest impact rating that raises an alert. POST {"level": "HIGH"}.

    Applies live - main.py and notifier.py both read config.MIN_IMPACT at
    the moment they filter, so a running watcher picks this up on its next
    article without a restart - and persists to data/settings.json.
    """
    if request.method == "POST":
        level = ((request.get_json(silent=True) or {}).get("level") or "").upper()
        if level not in config.IMPACT_LEVELS:
            return jsonify({"error": f"level must be one of {config.IMPACT_LEVELS}"}), 400
        config.save_setting("MIN_IMPACT", level)
    return jsonify({"level": config.MIN_IMPACT, "levels": config.IMPACT_LEVELS})


@app.route("/api/stop-loss", methods=["GET", "POST"])
def api_stop_loss():
    """Maximum stop distance, as a percent (8 means 8%). POST {"pct": 8}.

    Each position's stop is sized to the stock's volatility (see
    strategy.stop_pct_for) and capped at this; it is also the stop used when
    no volatility data is available. 0 means the built-in default
    (config.DEFAULT_STOP_LOSS_PCT) - stops can't be turned off.
    `effective_pct` is the cap actually in force.

    Applies to watches opened from here on (captured per-watch at open
    time); persists to data/settings.json like the other live settings.
    """
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        try:
            pct = float(body.get("pct"))
        except (TypeError, ValueError):
            return jsonify({"error": "pct must be a number"}), 400
        if pct < 0:
            return jsonify({"error": "pct must be >= 0"}), 400
        if pct >= 100:
            return jsonify({"error": "pct must be below 100"}), 400
        config.save_setting("STOP_LOSS_PCT", pct / 100.0)
    return jsonify({"pct": config.STOP_LOSS_PCT * 100.0,
                    "effective_pct": strategy.max_stop_pct() * 100.0})


@app.route("/api/notifications", methods=["GET", "POST"])
def api_notifications():
    """Master mute for phone alerts. POST {"enabled": bool} to change it.

    Takes effect immediately on the running notifier and is persisted to
    data/settings.json, so it survives a restart. Muting stops only the push
    to ntfy.sh - scanning, analysis, watches and the paper record continue.
    """
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        if "enabled" not in body:
            return jsonify({"error": "missing 'enabled'"}), 400
        backend.notifier.set_enabled(bool(body["enabled"]))
    return jsonify({
        "enabled": backend.notifier.enabled,
        "has_topic": bool(backend.notifier.ntfy_topic),
    })


@app.route("/api/test-notification", methods=["POST"])
def api_test_notification():
    sent = backend.notifier.notify_system(
        "Test Notification",
        f"This is a test alert from your Stocks AI dashboard, sent at {now_local().strftime('%H:%M:%S')}.",
    )
    if not sent:
        # Name the actual cause - "it failed" sends people debugging their
        # phone when the real answer is a switch on this page.
        if not backend.notifier.enabled:
            error = "Phone alerts are muted. Turn the Alerts toggle back on."
        elif not backend.notifier.ntfy_topic:
            error = "No NTFY_TOPIC configured - set one in data/settings.json."
        else:
            error = "ntfy.sh rejected the request. Check the topic and connection."
        return jsonify({"sent": False, "error": error}), 400
    return jsonify({"sent": True})


@app.route("/api/control", methods=["POST"])
def api_control():
    action = (request.get_json(silent=True) or {}).get("action")
    if action == "start" and not backend.running:
        backend.start()
    elif action == "stop" and backend.running:
        backend.stop()
    elif action not in ("start", "stop"):
        return jsonify({"error": "invalid action"}), 400
    return jsonify({"running": backend.running})


@app.route("/api/portfolio", methods=["GET", "POST"])
def api_portfolio():
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        if not portfolio_mgr.add_stock(
            body.get("ticker", ""), body.get("buy_price", 0.0),
            body.get("shares", 0.0), body.get("buy_date"),
        ):
            return jsonify({"error": "invalid ticker"}), 400
    return jsonify(portfolio_mgr.get_portfolio())


@app.route("/api/portfolio", methods=["DELETE"])
def api_portfolio_clear():
    portfolio_mgr.reset_portfolio()
    return jsonify(portfolio_mgr.get_portfolio())


@app.route("/api/portfolio/<ticker>", methods=["DELETE"])
def api_portfolio_delete(ticker):
    portfolio_mgr.remove_stock(ticker)
    return jsonify(portfolio_mgr.get_portfolio())


@app.route("/api/portfolio/summary")
def api_portfolio_summary():
    """Live price and profit per holding plus the totals - a cheap batched
    quote call, safe to poll often (unlike /api/portfolio/history, which
    fetches per-ticker daily history and is much heavier).

    Every holding is priced, including ones entered with just a buy price
    and no share count (the desktop app's way), so the table can show a
    per-share P/L for those; the value/cost totals only cover holdings with
    shares, since a value needs a quantity.
    """
    portfolio = portfolio_mgr.get_portfolio()
    prices = fetch_prices(list(portfolio)) if portfolio else {}

    holdings = []
    total_value = 0.0
    total_cost = 0.0
    for ticker, data in portfolio.items():
        shares = data.get("shares", 0.0) or 0.0
        buy_price = data.get("buy_price", 0.0) or 0.0
        price = prices.get(ticker)
        pl_pct = ((price - buy_price) / buy_price * 100) if (price and buy_price > 0) else None
        cost = buy_price * shares if shares > 0 else None
        value = (price * shares) if (price and shares > 0) else None
        holdings.append({
            "ticker": ticker, "shares": shares, "buy_price": buy_price,
            "buy_date": data.get("buy_date"), "price": price, "pl_pct": pl_pct,
            "gain_per_share": (price - buy_price) if (price and buy_price > 0) else None,
            "cost_basis": cost, "value": value,
        })
        if cost is not None:
            total_cost += cost
        if value is not None:
            total_value += value

    total_profit = total_value - total_cost
    profit_pct = (total_profit / total_cost * 100) if total_cost > 0 else 0.0
    return jsonify({
        "holdings": holdings,
        "total_value": round(total_value, 2),
        "total_cost_basis": round(total_cost, 2),
        "total_profit": round(total_profit, 2),
        "profit_pct": round(profit_pct, 2),
    })


@app.route("/api/portfolio/history")
def api_portfolio_history():
    return jsonify(compute_history(portfolio_mgr.get_portfolio()))


@app.route("/api/paper")
def api_paper():
    """The paper-trading record: closed trades, open positions marked to
    market, and the totals. Shown in the Portfolio view alongside real
    holdings, but kept entirely separate from them - these are simulated
    positions the app opened from its own alerts, not stock anyone owns.

    Two speeds, so the graph never waits on Yahoo: a plain request values
    the open positions at the last watch check's marks (no price call), and
    ?live=1 at live prices (_live_paper_prices, cached a minute). The page
    asks for the first, draws it, then asks for the second.
    """
    if not backend.paper:
        return jsonify({"enabled": False})
    paper = backend.paper
    live = request.args.get("live") == "1"
    prices = _live_paper_prices(paper) if live else paper.marked_prices()
    # The accounts (one per risk level, paper_account.py) are replayed from
    # the ledger here, on request - nothing about them is kept in memory.
    data = paper.overview(prices)
    # Signals the entry rules turned down, followed as if traded - shown
    # beside the record, never mixed into it (shadow_trades.py). Marked at
    # the last watch check's prices, so this costs no extra price call.
    data["skipped"] = backend.shadows.overview() if backend.shadows else None
    # The live stop against a tighter one on the same positions (tight_stop.py).
    tight = getattr(backend, 'tight_stops', None)
    data["tight_stop"] = tight.summary(
        exclude={t.get('watch_id') for t in paper.trades if t.get('excluded')}) if tight else None
    data["live"] = live
    return jsonify(data)


# Live prices for the open paper positions, kept a minute: the page asks for
# them on every visit and refresh, and each fetch is a Yahoo download of
# seconds - on a VM that is also running the scans.
PAPER_PRICES_TTL = 60
_paper_prices = {"at": 0.0, "tickers": (), "prices": {}}


def _live_paper_prices(paper):
    tickers = tuple(sorted(paper.tickers_open()))
    if not tickers:
        return {}
    hit = _paper_prices
    if hit["tickers"] == tickers and time.monotonic() - hit["at"] < PAPER_PRICES_TTL:
        return dict(hit["prices"])
    prices = fetch_prices(list(tickers))
    # A ticker the download missed keeps its last mark rather than showing
    # as unpriced.
    for ticker, price in paper.marked_prices().items():
        if not prices.get(ticker):
            prices[ticker] = price
    _paper_prices.update(at=time.monotonic(), tickers=tickers, prices=prices)
    return dict(prices)


@app.route("/api/benchmark")
def api_benchmark():
    """The S&P 500 (config.PAPER_BENCHMARK) over the paper chart's range, for
    the line drawn behind the account's. ?from=&to= are epoch milliseconds,
    the chart's own window; the bar size follows its span
    (price_lookup.fetch_history)."""
    try:
        start = float(request.args["from"]) / 1000
        end = float(request.args.get("to") or 0) / 1000 or None
    except (KeyError, ValueError):
        return jsonify({"error": "from (epoch ms) is required"}), 400
    if end is not None and end <= start:
        return jsonify({"error": "to must be after from"}), 400
    data = fetch_history(config.PAPER_BENCHMARK, start, end)
    data.update(ticker=config.PAPER_BENCHMARK, name="S&P 500")
    return jsonify(data)


@app.route("/api/watches")
def api_watches():
    return jsonify(backend.watch_mgr.get_all())


@app.route("/api/watches/<watch_id>", methods=["DELETE"])
def api_watches_delete(watch_id):
    if backend.watch_mgr.remove_watch(watch_id) and backend.paper:
        # No exit signal will ever fire for this one, so its open paper
        # position would otherwise sit in the ledger forever.
        backend.paper.discard_trade(watch_id)
    return jsonify(backend.watch_mgr.get_all())


@app.route("/api/paper/trades/<watch_id>", methods=["DELETE"])
def api_paper_trade_delete(watch_id):
    """Leave a closed trade out of the paper record, so it no longer counts
    towards any figure or graph (PaperTrader.exclude_trade - it stays in the
    ledger, flagged, and listed). Only closed trades; an open one is sold or
    left to its exits."""
    if not backend.paper:
        return jsonify({"error": "Paper trading is off."}), 404
    if not backend.paper.exclude_trade(watch_id):
        return jsonify({"error": "That trade isn't in the closed record any more."}), 404
    return jsonify({"excluded": True})


@app.route("/api/paper/trades/<watch_id>/restore", methods=["POST"])
def api_paper_trade_restore(watch_id):
    """Count an excluded trade again."""
    if not backend.paper:
        return jsonify({"error": "Paper trading is off."}), 404
    if not backend.paper.exclude_trade(watch_id, excluded=False):
        return jsonify({"error": "That trade isn't in the closed record any more."}), 404
    return jsonify({"excluded": False})


@app.route("/api/watches/<watch_id>/sell", methods=["POST"])
def api_watches_sell(watch_id):
    """Manually close an open paper position at the current market price -
    the Sell button on the Paper trading tab, for not wanting to wait for
    the strategy's own exit rules. Unlike the DELETE above, this records a
    real closed trade (reason 'manual') instead of discarding it. Refused,
    with nothing sold, when the market is shut or there's no current price;
    the error says why, for the page to show."""
    try:
        price = backend.close_watch_manually(watch_id)
    except SellRefused as e:
        return jsonify({"error": str(e)}), 409
    except Exception as e:
        print(f"Manual sell of {watch_id} failed: {e}")
        return jsonify({"error": f"Sell failed: {e}"}), 500
    return jsonify({"closed": True, "exit_price": price})


def _sources_payload():
    """The sources, each Reddit one with how many of its posts are waiting
    for their comments before being analysed."""
    waiting = backend.collector.reddit.pending_counts()
    out = []
    for source in source_mgr.get_sources():
        source = dict(source)
        source["trust"] = source_trust(source)
        if source.get("type") == "reddit":
            subreddit = reddit_source.parse_subreddit(source.get("url"), bare_ok=True) or ""
            source["waiting"] = waiting.get(subreddit.lower(), 0)
        out.append(source)
    return out


@app.route("/api/sources", methods=["GET", "POST"])
def api_sources():
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        try:
            source_mgr.add_source(body.get("name", ""), body.get("url", ""), body.get("type", "webpage"),
                                  body.get("trust") or None)
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
    return jsonify(_sources_payload())


@app.route("/api/sources/<source_id>/trust", methods=["POST"])
def api_sources_trust(source_id):
    """Mark a source as news reporting or opinion. POST {"trust": "opinion"}.

    A story from an opinion source only trades once the price has confirmed
    it (strategy.plan_trade). The collector shares this manager, so the
    change applies from the next scan.
    """
    trust = (request.get_json(silent=True) or {}).get("trust")
    try:
        if not source_mgr.set_trust(source_id, trust):
            return jsonify({"error": "no such source"}), 404
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(_sources_payload())


@app.route("/api/sources/reset", methods=["POST"])
def api_sources_reset():
    source_mgr.reset_to_defaults()
    return jsonify(source_mgr.get_sources())


@app.route("/api/sources/<source_id>/toggle", methods=["POST"])
def api_sources_toggle(source_id):
    return jsonify({"enabled": source_mgr.toggle_source(source_id)})


@app.route("/api/sources/<source_id>", methods=["DELETE"])
def api_sources_delete(source_id):
    source_mgr.remove_source(source_id)
    return jsonify(source_mgr.get_sources())


@app.route("/api/keywords", methods=["GET", "POST"])
def api_keywords():
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        keyword = body.get("keyword", "")
        try:
            weight = int(body.get("weight", 0))
        except (TypeError, ValueError):
            return jsonify({"error": "weight must be a number"}), 400
        if not keyword_mgr.add_keyword(keyword, weight, body.get("type", "positive")):
            return jsonify({"error": "invalid keyword"}), 400
        _reload_analyzer_keywords()
    return jsonify(keyword_mgr.get_all_keywords())


@app.route("/api/keywords/reset", methods=["POST"])
def api_keywords_reset():
    keyword_mgr.reset_to_defaults()
    _reload_analyzer_keywords()
    return jsonify(keyword_mgr.get_all_keywords())


@app.route("/api/keywords/<path:keyword>", methods=["DELETE"])
def api_keywords_delete(keyword):
    kind = request.args.get("type")
    keyword_mgr.remove_keyword(keyword, kind if kind in ("positive", "negative") else None)
    _reload_analyzer_keywords()
    return jsonify(keyword_mgr.get_all_keywords())


# How long the scan loop may show no progress before systemd is left to restart
# the service (WatchdogSec, DEPLOY.md section 6). Generous: one article takes
# minutes at worst, so half an hour with no beat is a stall, not a slow pass.
LOOP_STALL_LIMIT = 30 * 60
WATCHDOG_PING_SECONDS = 60


def _watchdog_loop(address):
    """Tell systemd the app is alive for as long as its scan loop is.

    systemd sees a frozen process as `active`, and in October 2026 the app sat
    frozen for a day at a time like that (handoff/incidents.md). If the whole
    process stalls this thread stalls with it; if only the scan loop does, the
    check below stops the pings. Either way WatchdogSec then restarts it.
    """
    if address.startswith("@"):
        address = "\0" + address[1:]  # abstract socket
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        while True:
            if backend.loop_stalled(LOOP_STALL_LIMIT):
                print("Scan loop stalled: no longer pinging the systemd watchdog", flush=True)
            else:
                try:
                    sock.sendto(b"WATCHDOG=1", address)
                except OSError as e:
                    print(f"Watchdog ping failed: {e}", flush=True)
            time.sleep(WATCHDOG_PING_SECONDS)


if __name__ == "__main__":
    if not config.DASHBOARD_PASSWORD:
        print("WARNING: DASHBOARD_USERNAME/DASHBOARD_PASSWORD are not set "
              "(data/settings.json) - the dashboard has no login. Set them "
              "before running this anywhere but localhost.")

    # systemd stops the service with SIGTERM - on `systemctl restart` and on
    # the planned restart RuntimeMaxSec makes (DEPLOY.md section 6). Python's
    # default is to die on the spot, losing the processed URLs and counters
    # saved since the last periodic save, so a restart re-analysed and
    # re-alerted the last few articles.
    def _shutdown(signum, frame):
        backend.stop()
        sys.exit(0)

    signal.signal(signal.SIGTERM, _shutdown)
    backend.start()
    # Set by systemd only when the unit has WatchdogSec.
    if os.environ.get("WATCHDOG_USEC") and os.environ.get("NOTIFY_SOCKET"):
        threading.Thread(target=_watchdog_loop, args=(os.environ["NOTIFY_SOCKET"],),
                         name="watchdog", daemon=True).start()
    try:
        from waitress import serve
        print(f"Serving dashboard on http://{HOST}:{PORT} (waitress)")
        serve(app, host=HOST, port=PORT)
    except ImportError:
        print(f"Serving dashboard on http://{HOST}:{PORT} (Flask dev server - "
              f"'pip install waitress' for a sturdier one on a 24/7 server)")
        app.run(host=HOST, port=PORT, threaded=True)
