# Proposed changes

From a review on 2026-10-24 of the code and of the live data on the VM
(`paper_trades.json`, `shadow_trades.json`, `settings.json`, the journal).
Finished items have been removed; what is left is still open.

Status: **proposed** / **in progress** / **done** / **rejected** (with the reason).

> The sample is small: 49 closed paper trades (Sep 17 - Oct 20) and 65 closed
> skipped trades, pooled across strategy v3-v7. Below ~30 trades per group the
> numbers are noise. Treat every finding as a lead to verify, not a result.

---

## What the data says so far

| Group | Trades | Avg net / trade | Win rate |
|---|---|---|---|
| All | 49 | +2.16% | 45% |
| All except the 4 biggest winners | 45 | -1.58% | - |
| M&A / takeover headlines | 14 | +12.1% | - |
| Headline already reports the move ("jumps 30%") | 28 | -1.60% | 39% |
| Headline does not report a move | 21 | +7.17% | 52% |
| Longs | 29 | +5.0% | 45% |
| Shorts | 20 | -2.0% | 45% |
| HIGH impact | 42 | +4.1% | 48% |
| CRITICAL impact | 7 | -9.7% | 29% |
| Confidence 60-69 | 19 | +7.7% | 58% |
| Confidence 80+ | 8 | -10.4% | 13% |
| Exit: stop loss | 19 | -8.6% (-163% total) | 0% |
| Exit: trailing stop | 15 | +8.95% | 80% |
| Exit: horizon expired | 14 | +6.1% | 64% |
| Horizon: INTRADAY | 6 | -0.4% | 33% |

Skipped trades (`shadow_trades.py`), by the rule that refused them:

| Rule | Trades | Avg net / trade |
|---|---|---|
| `capped` | 7 | **+9.0%** |
| `reward_risk` | 11 | +6.0% |
| `exhausted` | 11 | +2.8% |
| `cash` | 7 | +0.7% |
| `stale` | 27 | +0.2% |
| `against` | 2 | -11.0% |

Takeaways:

- **All of the profit comes from 4 trades** (BMBL +58%, LFCR +50%, AT.L +42%,
  SECZ +28%), three of them takeovers.
- **Self-reported confidence is inversely related to results.** It currently
  gates trades (`MIN_CONFIDENCE`) without predicting anything.
- **CRITICAL impact and "already moved" headlines lose.** By the time an RSS
  headline says "surges 22%", the move is done (QURE short -55%, NUAI -10%,
  ACN -6%).
- **Trades give back most of their gains.** Average best point (MFE) +8.6%,
  average close +2.2%. 5 stop-outs happened within 6 hours, on news day.
- **The `capped` rule refuses a winning category** - cash takeover targets
  that then got a raised or rival bid.

---

## C9. Replace self-reported confidence - partly done - waiting for data

> **Partly done - waiting for data** (branch `change-md-strategy-review`): Every alert is tagged with `event_type` (prompt p2) and results split by it; confidence no longer sizes positions. Sizing by category expectancy needs ~30 trades per type first.

`main.py: _alert_skip_reasons`, `paper_trader.py`

Tag every alert with an event type (M&A, earnings, FDA, guidance, offering,
lawsuit, management change, ...) and score it by that category's actual
results instead of the model's confidence. Once there is enough data, size
positions by category expectancy rather than a flat `PAPER_RISK_PCT`.

## C10. Cheap screener before the full prompt - in progress - shadow mode

> **In progress - shadow mode** (branch `change-md-strategy-review`): The keyword engine runs as a screener in `SCREENER_MODE` `shadow`: verdicts counted in `stats.json` and recorded per trade, nothing skipped. On past headlines alone it would have dropped 38 of 52 trades, so `on` needs its shadow record first. A small-model screener is not built.

`main.py: _process_article`, `cloud_analyzer.py`

33,969 articles scanned produced 244 alerts (0.7%), each costing a full LLM
call. Put a cheap first pass (a small model asked only "is this a company
event?", or the keyword scorer) in front of the full analysis.

## C12. Multi-agent analysis panel - in progress - stage 1 (shadow mode)

> **In progress - stage 1 (shadow mode)** (branch `change-md-strategy-review`): `panel.py`: catalyst, skeptic (with price context, can veto), event specialist, historian (ledger base rates), devil's advocate, each on its own model; rule 3-of-4 with no veto. Runs in the background on every alert that reaches the price check, writes `data/panel_votes.json`, decides nothing; `paper_report.py` scores each agent (step 2). `weekly_review.py` is the weekly reviewer (writes `data/reviews/`, never applies). Verified live (~70s an alert). Steps 2-3 need closed trades.

`llm_prompts.py`, `cloud_analyzer.py`, `main.py`, a new `panel.py`

Personas alone won't help: several personalities on the **same model** make
the **same mistakes** in different words. What helps is agents with different
**information**, a different **job**, or a different **model**.

### Stage 1 - screener

The cheap pass from C10. Drops ~95% of articles.

### Stage 2 - panel, for the ~1% that pass

Each agent on a different model where possible (Routera already offers GPT,
Grok and Claude on one key):

| Agent | Input | Job |
|---|---|---|
| Catalyst analyst | The article | What changed, and how big it is relative to the company's size |
| "Priced-in" skeptic | Article + price context (move so far, gap, ATR, volume, pre-market) | Argue the move is already done |
| Event specialist | Article + an event-type prompt | M&A: premium, chance of a higher bid, regulatory risk. Biotech: binary readout risk. Earnings: guidance vs. the headline beat |
| Historian | Similar past trades and skipped trades from the ledger | Base rates: "the last 6 'jumps X% on earnings' trades lost on average" |
| Devil's advocate | The other agents' views, one round only | Strongest case against the trade |

### Stage 3 - a decision rule, not an LLM judge

E.g. trade only if at least 3 of 4 agree and the skeptic doesn't veto; size by
how strongly they agree. Disagreement is itself a signal. A fixed rule can be
measured and tuned; an LLM judge can't.

### Rollout

1. Run the panel in **shadow mode** beside the current single prompt. Record
   every agent's vote on every alert; the panel decides nothing yet.
2. After 30-50 trades, measure which agents' votes predict results. Weight
   them by that (a simple logistic regression is enough) and drop the rest.
3. Switch the panel live only once it beats the current pipeline's
   expectancy.

Cost: about 4-5 calls on roughly 250 alerts a month - small next to the ~34k
screening calls.

### Weekly reviewer agent

Reads the closed trades and skipped trades once a week and proposes rule
changes for a human to approve - the analysis at the top of this file, done
automatically.

---

## Still open

- A $1,000 paper budget makes the $1 fixed fee 1.6% of a typical trade -
  consider a budget closer to what would really be traded.
- The pooled edge is not significant (t = 1.4, bootstrap 90% interval
  -0.1% to +5.0% a trade). Nothing here should go live before v10 has ~30
  closed trades with a positive median.
