# 🛰 Longtail Sentinel

**An autonomous watchlist sentinel for Solana tokens.** It re-scores the
tokens you hold or watch on a schedule and reports **what changed** —
liquidity drains, holder-concentration spikes, mint/freeze authority
flips, score-band moves — instead of making you re-read a dashboard.
On demand, it produces a deep-dive due-diligence memo for any mint.

Built for the **Superteam × CoinGecko "Long Tail" hackathon**
(AI Agents track). The agent acts reliably on its own (cron-friendly,
SQLite history, threshold alerts) and every answer is grounded in data:
**every figure cites its source endpoint and fetch timestamp.** Missing
data renders as `not available from source` and is excluded from scoring —
never guessed, never fabricated.

Python 3 **stdlib only** (`urllib`, `json`, `sqlite3`). No pip installs,
runs anywhere.

## Quickstart (mock mode — no API key needed)

```bash
git clone https://github.com/hhhkjasfj/longtail-sentinel
cd longtail-sentinel

# 1. Deep-dive memo for one token (bundled fixture data, clearly labelled MOCK)
python3 sentinel.py check JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN --mock

# 2. Snapshot the watchlist, diff vs previous run, print change alerts
python3 sentinel.py watch --mock

# 3. Static HTML dashboard (scores, factor breakdown, alert feed, sparklines)
python3 sentinel.py dashboard --mock
open dashboard.html        # or xdg-open / start
```

Mock mode uses realistic fixtures in `fixtures/mock.json` shaped exactly
like the live API responses. Every mock output is banner-labelled
**MOCK DATA**. On the first mock `watch`, a perturbed "previous" snapshot
is seeded (also labelled) so you can see the alert machinery fire.

## Quickstart (live mode)

```bash
cp .env.example .env        # then export the variables, or:
export COINGECKO_API_KEY=your-analyst-or-pro-key
# …or, with a free Demo key instead:
export COINGECKO_DEMO_KEY=your-demo-key

python3 sentinel.py check <solana-token-address>
python3 sentinel.py watch
python3 sentinel.py dashboard
```

Run it on a schedule to make it autonomous, e.g. hourly:

```cron
0 * * * * cd /path/to/longtail-sentinel && COINGECKO_API_KEY=… python3 sentinel.py watch >> sentinel.log 2>&1
```

Edit `watchlist.json` to track your own mints (ships with wSOL, JUP, BONK,
WIF, JTO, PYTH). Snapshots and alerts accumulate in `history.db` (SQLite);
memos and alert briefs are saved under `reports/`.

## Live run (real data, 2026-12-12)

Verified against the live CoinGecko Analyst API + Solana mainnet RPC on
2026-12-12 (scores move with the market — re-run to refresh):

| Token | Score | Band | Notes from the memo |
|---|---|---|---|
| SOL (wSOL) | 82.3 | Strong | $15.66B DEX liquidity |
| WIF | 73.5 | Watch | |
| BONK | 68.7 | Watch | |
| JUP | 65.3 | Watch | $646M mcap but only $3.11M DEX liquidity (0.23% of FDV) and 64.7% top-10 share — both flagged; authorities revoked, GT Score 89.6 |
| PYTH | 64.0 | Watch | |
| JTO | 62.6 | Watch | |

Factor coverage was 100% for every token. JUP is the instructive case:
a large, legitimate token still lands in Watch because the sentinel
measures *exit safety on DEX pools*, not project quality — and the memo
says exactly which sourced numbers pulled it down.

## How the score works

Deterministic, transparent rules — no black box, no LLM-invented numbers.
Score 0–100, higher = safer. Bands: **Strong ≥75 · Watch ≥55 · Risky ≥35 ·
Critical <35**.

| Factor | Weight | Signal |
|---|---|---|
| DEX liquidity | 20 | Total reserve across pools (log scale) |
| Liquidity / FDV | 15 | How much of the valuation is backed by real pool liquidity |
| Volume / liquidity (24h) | 10 | Dead pool vs healthy turnover vs wash-churn |
| Top-10 holder concentration | 15 | Dump / coordination risk |
| Mint authority revoked | 10 | Live mint authority = standing rug lever |
| Freeze authority revoked | 10 | Live freeze authority can trap holders |
| Oldest pool age | 5 | Survival time |
| 24h price stability | 5 | Absolute 24h move on the top pool |
| GT Score | 10 | CoinGecko/GeckoTerminal trust score |

A factor whose input is unavailable is **excluded** and the total is
renormalised over the remaining weight; coverage % is always reported.

**Change alerts** fire on: liquidity ±25%, top-10 concentration +5 pts,
any authority change (critical), score-band change, |24h price| ≥ 20%.
Alerts are deduplicated (a standing condition doesn't re-page every cron
run), sorted critical-first, and the watch brief shows each token's score
delta vs the previous snapshot.

**Red flags** — every memo opens with a one-line verdict plus a
worst-first red-flag list (live mint/freeze authority, honeypot flag,
top-10 ≥ 50%, liquidity < $50k or < 1% of FDV, wash/dormant volume,
pool < 7 days old, low GT Score, developer holdings, thin data
coverage) and the counterweights, so a human sees *why* in five seconds
before the sourced tables. Flags are triage heuristics on the same cited
data; they never change the score.

## How CoinGecko API is used

CoinGecko onchain data drives the product — price, liquidity, pools,
holders and trust score all come from it:

| Endpoint | Used for |
|---|---|
| `GET /onchain/networks/solana/tokens/{address}?include=top_pools` | Price, FDV, market cap, total DEX reserve (`total_reserve_in_usd`), 24h volume |
| `GET /onchain/networks/solana/tokens/{address}/pools` | Per-pool reserve, pool age (`pool_created_at`), 24h price change & volume |
| `GET /onchain/networks/solana/tokens/{address}/info` | GT Score, holder count, top-10 distribution (`holders.distribution_percentage.top_10`), honeypot flag, categories |
| `GET /coins/markets?vs_currency=usd&ids=…` | Coin-level market context / comparables in the memo |

Auth: `COINGECKO_API_KEY` → `https://pro-api.coingecko.com/api/v3` with
`x-cg-pro-api-key`; `COINGECKO_DEMO_KEY` → `https://api.coingecko.com/api/v3`
with `x-cg-demo-api-key`. Keys are read from the environment only and are
never written to disk, logs, or reports.

Data provided by [CoinGecko](https://www.coingecko.com).

## How Solana is used

Authority status is **not** trusted from any aggregator: the sentinel
reads the mint account directly from Solana mainnet via JSON-RPC
`getAccountInfo` (`jsonParsed`, default `https://api.mainnet-beta.solana.com`,
override with `SOLANA_RPC_URL`) and checks `mintAuthority` /
`freezeAuthority`. A null authority is revoked forever; a live one scores
zero and any change between runs raises a critical alert. All market data
is likewise Solana-native: CoinGecko's onchain endpoints are queried on
network `solana`, i.e. real DEX pools (Raydium, Orca, Meteora, …) for the
exact mint.

## Architecture

```
watchlist.json ──► collect() ──► CoinGecko onchain (token / pools / info)
                       │         CoinGecko /coins/markets (comparables)
                       │         Solana RPC getAccountInfo (authorities)
                       ▼
                 score()  deterministic 9-factor engine, sourced factors
                       ▼
        ┌──────────────┼──────────────────┐
     check          watch             dashboard
   memo (.md)   SQLite snapshot +    dashboard.html
                diff vs previous     (table, factors,
                → alert brief        alert feed, sparklines)
```

Single file (`sentinel.py`), stdlib only, defensive parsing throughout:
any missing/renamed API field degrades to "not available from source"
instead of crashing. Transient failures (HTTP 429/5xx, network timeouts)
retry with backoff honouring `Retry-After`; auth errors fail fast with an
actionable message; a dead endpoint excludes its factors and is reported
under "Data gaps" rather than aborting the run.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

26 tests cover scoring weights/bands, live-authority zeroing, missing-data
exclusion, every diff/alert threshold, red-flag derivation, alert
dedupe/severity ordering, score deltas, and retry/backoff behaviour
(429-then-success, 401 fail-fast, persistent 5xx), all against the
fixtures — no network, no key needed.

## Screenshots

Live-data captures from 2026-12-12 (real CoinGecko + Solana RPC data,
not mock):

![Dashboard — ranked watchlist with score bars, bands, liquidity, top-10 share and red-flag counts](docs/dashboard.png)

![JUP deep-dive memo — verdict, red flags and the 9-factor score breakdown](docs/memo.png)

Generate your own with `python3 sentinel.py dashboard` (live key) or
`--mock` (fixture data, banner-labelled) and open `dashboard.html`.

## Roadmap

- Telegram / Discord / webhook alert delivery
- `top_holders` endpoint integration (Analyst+) for exact holder lists
- Pool-level LP concentration and lock/burn checks
- Trending/new-pool discovery mode: auto-add fresh Solana pools to a
  quarantine watchlist and alert on early liquidity pulls
- Backtest alert thresholds against historical snapshots

## Disclaimer

Not financial advice. A score is a triage signal, not a verdict — always
verify the mint address and do your own research.
