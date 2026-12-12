#!/usr/bin/env python3
"""
Longtail Sentinel — an autonomous watchlist sentinel for Solana tokens.

It re-scores Solana tokens on a schedule and reports what CHANGED
(liquidity drain, holder-concentration spikes, authority flips,
score-band moves), plus on-demand deep-dive memos.

Data: CoinGecko API (onchain / GeckoTerminal endpoints + /coins/markets)
      + Solana mainnet JSON-RPC (mint/freeze authority, read directly
      from chain — never trusted from a third party alone).

Every figure in every output cites its source endpoint + fetch timestamp.
Missing fields render as "not available from source" — never fabricated.

Python 3 stdlib only. No pip installs.

Usage:
  python3 sentinel.py check <solana-token-address> [--mock]
  python3 sentinel.py watch [--mock]
  python3 sentinel.py dashboard [--mock]

Live mode keys (environment):
  COINGECKO_API_KEY   -> Pro base  https://pro-api.coingecko.com/api/v3
                         header    x-cg-pro-api-key
  COINGECKO_DEMO_KEY  -> Demo base https://api.coingecko.com/api/v3
                         header    x-cg-demo-api-key
"""
import argparse
import html
import json
import math
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.abspath(__file__))
NETWORK = "solana"
SOLANA_RPC = os.environ.get("SOLANA_RPC_URL", "https://api.mainnet-beta.solana.com")
NA = "not available from source"

# ---------------------------------------------------------------- utilities

def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

def fnum(v):
    """Coerce API string/number to float, else None. Never raises."""
    if v is None or isinstance(v, bool):
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None

def fmt_usd(v):
    if v is None:
        return NA
    if abs(v) >= 1e9:
        return f"${v/1e9:,.2f}B"
    if abs(v) >= 1e6:
        return f"${v/1e6:,.2f}M"
    if abs(v) >= 1e3:
        return f"${v/1e3:,.1f}K"
    return f"${v:,.2f}"

def fmt_price(v):
    if v is None:
        return NA
    if v >= 1:
        return f"${v:,.4f}"
    return f"${v:.8f}".rstrip("0").rstrip(".")

def fmt_pct(v, digits=2):
    return NA if v is None else f"{v:+.{digits}f}%"

def parse_ts(s):
    if not s:
        return None
    try:
        return datetime.strptime(str(s).replace("Z", "+0000"),
                                 "%Y-%m-%dT%H:%M:%S%z")
    except ValueError:
        return None

def clamp(x, lo, hi):
    return max(lo, min(hi, x))

# ---------------------------------------------------------------- data layer

class Source:
    """One fetched payload + where it came from."""
    def __init__(self, endpoint, data, fetched_at=None, error=None):
        self.endpoint = endpoint
        self.data = data
        self.fetched_at = fetched_at or now_iso()
        self.error = error

    def cite(self):
        return f"`{self.endpoint}` @ {self.fetched_at}"

class CoinGeckoClient:
    MAX_ATTEMPTS = 3          # 1 try + 2 retries on transient failures
    RETRYABLE_HTTP = {429, 500, 502, 503, 504}

    def __init__(self, mock=False, opener=None, sleep=time.sleep):
        self.mock = mock
        self._opener = opener or urllib.request.urlopen
        self._sleep = sleep
        self._fixtures = None
        if mock:
            path = os.path.join(ROOT, "fixtures", "mock.json")
            with open(path, encoding="utf-8") as fh:
                self._fixtures = json.load(fh)
            self.base, self.header = "MOCK-FIXTURE", None
        elif os.environ.get("COINGECKO_API_KEY"):
            self.base = "https://pro-api.coingecko.com/api/v3"
            self.header = ("x-cg-pro-api-key", os.environ["COINGECKO_API_KEY"])
        elif os.environ.get("COINGECKO_DEMO_KEY"):
            self.base = "https://api.coingecko.com/api/v3"
            self.header = ("x-cg-demo-api-key", os.environ["COINGECKO_DEMO_KEY"])
        else:
            raise SystemExit(
                "No CoinGecko key found. Set COINGECKO_API_KEY (Pro/Analyst) "
                "or COINGECKO_DEMO_KEY (Demo), or run with --mock.")

    def _request_json(self, req):
        """GET/POST JSON with retry+backoff on transient failures.

        Retries HTTP 429/5xx and network timeouts (honouring Retry-After,
        capped at 30s); auth/other 4xx fail fast with an actionable message.
        Returns (data, error) — exactly one is not None. Never raises, so a
        single dead endpoint degrades one factor instead of the whole run.
        """
        last = None
        for attempt in range(self.MAX_ATTEMPTS):
            try:
                with self._opener(req, timeout=30) as resp:
                    return json.loads(resp.read().decode()), None
            except urllib.error.HTTPError as e:
                if e.code in (401, 403):
                    return None, (f"HTTP {e.code} auth/permission — check the API key "
                                  "and plan access for this endpoint")
                if e.code == 404:
                    return None, "HTTP 404 — token/endpoint not found on this network"
                last = (f"HTTP {e.code} rate-limited" if e.code == 429
                        else f"HTTP {e.code} server error")
                if e.code not in self.RETRYABLE_HTTP:
                    return None, last
                wait = min(fnum(e.headers.get("Retry-After")) or 2 ** attempt, 30)
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                last = f"network error ({type(e).__name__}: {e})"
                wait = 2 ** attempt
            except ValueError as e:  # malformed JSON body
                return None, f"unparseable JSON response ({e})"
            if attempt < self.MAX_ATTEMPTS - 1:
                self._sleep(wait)
        return None, f"{last} — gave up after {self.MAX_ATTEMPTS} attempts"

    def _get(self, path, params=None):
        endpoint = "GET " + path
        if params:
            endpoint += "?" + urllib.parse.urlencode(params)
        if self.mock:
            return Source(endpoint + " [MOCK fixture]", None)
        url = self.base + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={
            self.header[0]: self.header[1],
            "accept": "application/json",
            "user-agent": "longtail-sentinel/1.0",
        })
        data, error = self._request_json(req)
        return Source(endpoint, data, error=error)

    def _mock_lookup(self, kind, address):
        tok = (self._fixtures.get("tokens") or {}).get(address) or {}
        return tok.get(kind)

    def token_data(self, address):
        """GET /onchain/networks/solana/tokens/{address}?include=top_pools"""
        path = f"/onchain/networks/{NETWORK}/tokens/{address}"
        src = self._get(path, {"include": "top_pools"})
        if self.mock:
            src.data = self._mock_lookup("token", address)
            if src.data is None:
                src.error = "no MOCK fixture for this address"
        return src

    def token_pools(self, address):
        """GET /onchain/networks/solana/tokens/{address}/pools"""
        path = f"/onchain/networks/{NETWORK}/tokens/{address}/pools"
        src = self._get(path, {"page": 1})
        if self.mock:
            src.data = self._mock_lookup("pools", address)
            if src.data is None:
                src.error = "no MOCK fixture for this address"
        return src

    def token_info(self, address):
        """GET /onchain/networks/solana/tokens/{address}/info"""
        path = f"/onchain/networks/{NETWORK}/tokens/{address}/info"
        src = self._get(path)
        if self.mock:
            src.data = self._mock_lookup("info", address)
            if src.data is None:
                src.error = "no MOCK fixture for this address"
        return src

    def coin_markets(self, coin_id=None, category=None, per_page=10):
        """GET /coins/markets — comparables / category context."""
        params = {"vs_currency": "usd", "order": "market_cap_desc",
                  "per_page": per_page, "page": 1,
                  "price_change_percentage": "24h"}
        if coin_id:
            params["ids"] = coin_id
        if category:
            params["category"] = category
        src = self._get("/coins/markets", params)
        if self.mock:
            src.data = (self._fixtures.get("markets") or [])
        return src

    def solana_mint(self, address):
        """Solana JSON-RPC getAccountInfo (jsonParsed) on the mint account."""
        endpoint = f"POST {SOLANA_RPC} getAccountInfo(jsonParsed)"
        if self.mock:
            data = self._mock_lookup("rpc_mint", address)
            return Source(endpoint + " [MOCK fixture]", data,
                          error=None if data else "no MOCK fixture for this address")
        payload = json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "getAccountInfo",
            "params": [address, {"encoding": "jsonParsed"}],
        }).encode()
        req = urllib.request.Request(SOLANA_RPC, data=payload, headers={
            "content-type": "application/json",
            "user-agent": "longtail-sentinel/1.0",
        })
        data, error = self._request_json(req)
        if error is None and isinstance(data, dict) and data.get("error"):
            rpc_err = data["error"]
            msg = rpc_err.get("message") if isinstance(rpc_err, dict) else rpc_err
            return Source(endpoint, None, error=f"Solana RPC error: {msg}")
        return Source(endpoint, data, error=error)

# ---------------------------------------------------------------- extraction

def attrs(payload):
    """data.attributes of a JSON:API-style CoinGecko onchain payload."""
    if not isinstance(payload, dict):
        return {}
    data = payload.get("data")
    if isinstance(data, dict) and isinstance(data.get("attributes"), dict):
        return data["attributes"]
    return {}

def pool_list(pools_src, token_src):
    """Pool attribute dicts, preferring the pools endpoint, falling back
    to top_pools included in the token payload."""
    out = []
    data = (pools_src.data or {}).get("data") if isinstance(pools_src.data, dict) else None
    if isinstance(data, list):
        out = [p.get("attributes", {}) for p in data if isinstance(p, dict)]
    if not out and isinstance(token_src.data, dict):
        inc = token_src.data.get("included") or []
        out = [p.get("attributes", {}) for p in inc
               if isinstance(p, dict) and p.get("type") == "pool"]
    return [p for p in out if isinstance(p, dict)]

def mint_authorities(rpc_src):
    """(mint_authority, freeze_authority, decimals, supply) from RPC.
    Authority None = revoked/disabled. Returns (..., error) style dict."""
    res = {"mint_authority": "unknown", "freeze_authority": "unknown",
           "decimals": None, "supply": None}
    try:
        info = (rpc_src.data["result"]["value"]["data"]["parsed"]["info"])
    except (TypeError, KeyError):
        return res
    if not isinstance(info, dict):
        return res
    res["mint_authority"] = info.get("mintAuthority")  # None = revoked
    res["freeze_authority"] = info.get("freezeAuthority")
    res["decimals"] = info.get("decimals")
    res["supply"] = info.get("supply")
    return res

def collect(client, address):
    """Fetch everything for one token and normalise into a snapshot dict.
    Every raw value keeps its source citation alongside it."""
    tok = client.token_data(address)
    pools_src = client.token_pools(address)
    info_src = client.token_info(address)
    rpc_src = client.solana_mint(address)

    ta, ia = attrs(tok.data), attrs(info_src.data)
    pools = pool_list(pools_src, tok)

    price = fnum(ta.get("price_usd"))
    fdv = fnum(ta.get("fdv_usd"))
    mcap = fnum(ta.get("market_cap_usd"))
    liquidity = fnum(ta.get("total_reserve_in_usd"))
    volume24 = fnum((ta.get("volume_usd") or {}).get("h24")) \
        if isinstance(ta.get("volume_usd"), dict) else None

    # 24h price change: from the most liquid pool (token payload has none)
    change24, oldest_pool_days, pool_rows = None, None, []
    now = datetime.now(timezone.utc)
    for p in pools:
        created = parse_ts(p.get("pool_created_at"))
        age_days = (now - created).days if created else None
        if age_days is not None:
            oldest_pool_days = max(oldest_pool_days or 0, age_days)
        pool_rows.append({
            "name": p.get("name"), "address": p.get("address"),
            "reserve_usd": fnum(p.get("reserve_in_usd")),
            "volume24_usd": fnum((p.get("volume_usd") or {}).get("h24"))
                if isinstance(p.get("volume_usd"), dict) else None,
            "change24_pct": fnum((p.get("price_change_percentage") or {}).get("h24"))
                if isinstance(p.get("price_change_percentage"), dict) else None,
            "created_at": p.get("pool_created_at"), "age_days": age_days,
        })
    pool_rows.sort(key=lambda r: r["reserve_usd"] or 0, reverse=True)
    if pool_rows:
        change24 = pool_rows[0]["change24_pct"]

    holders = ia.get("holders") if isinstance(ia.get("holders"), dict) else {}
    dist = holders.get("distribution_percentage") \
        if isinstance(holders.get("distribution_percentage"), dict) else {}
    auth = mint_authorities(rpc_src)

    snap = {
        "address": address,
        "fetched_at": now_iso(),
        "mock": client.mock,
        "name": ta.get("name") or ia.get("name"),
        "symbol": ta.get("symbol") or ia.get("symbol"),
        "coingecko_coin_id": ta.get("coingecko_coin_id") or ia.get("coingecko_coin_id"),
        "price_usd": price, "fdv_usd": fdv, "market_cap_usd": mcap,
        "liquidity_usd": liquidity, "volume24_usd": volume24,
        "change24_pct": change24,
        "top10_pct": fnum(dist.get("top_10")),
        "holder_count": holders.get("count"),
        "gt_score": fnum(ia.get("gt_score")),
        "gt_verified": ia.get("gt_verified"),
        "is_honeypot": ia.get("is_honeypot"),
        "developer_holding_pct": fnum(ia.get("developer_holding_percentage")),
        "categories": ia.get("categories") or [],
        "mint_authority": auth["mint_authority"],
        "freeze_authority": auth["freeze_authority"],
        "decimals": auth["decimals"],
        "oldest_pool_days": oldest_pool_days,
        "pools": pool_rows[:5],
        "sources": {
            "token": tok.cite(), "pools": pools_src.cite(),
            "info": info_src.cite(), "rpc": rpc_src.cite(),
        },
        "errors": {k: s.error for k, s in
                   [("token", tok), ("pools", pools_src),
                    ("info", info_src), ("rpc", rpc_src)] if s.error},
    }
    snap["score"] = score(snap)
    return snap

# ---------------------------------------------------------------- risk engine
# Transparent rules. Weights sum to 100. Higher score = safer.
# A factor with missing input scores None and is excluded; the total is
# renormalised over the available weight and coverage is reported.

def _factor(name, weight, points, raw, source_key, explanation):
    return {"name": name, "weight": weight, "points": points,
            "raw": raw, "source": source_key, "explanation": explanation}

def score(s):
    factors = []
    liq, fdv, vol = s.get("liquidity_usd"), s.get("fdv_usd"), s.get("volume24_usd")

    # 1. Total DEX liquidity (20) — log scale: $10k→~4, $100k→8, $1M→12, $10M→16, $100M+→20
    if liq is None:
        factors.append(_factor("DEX liquidity", 20, None, NA, "token",
                               "Total reserve across pools; deeper = harder to drain."))
    else:
        pts = clamp((math.log10(max(liq, 1)) - 3) / 5, 0, 1) * 20
        factors.append(_factor("DEX liquidity", 20, round(pts, 1), fmt_usd(liq), "token",
                               "Total reserve across pools (log scale, $100M+ = full marks)."))

    # 2. Liquidity / FDV (15) — 1%→3, 5%→7.5, 10%→11, 20%+→15
    if liq is None or not fdv:
        factors.append(_factor("Liquidity / FDV", 15, None, NA, "token",
                               "Share of fully-diluted value actually backed by pool liquidity."))
    else:
        ratio = liq / fdv
        pts = clamp(math.log10(max(ratio, 1e-4) / 1e-3) / math.log10(200), 0, 1) * 15
        factors.append(_factor("Liquidity / FDV", 15, round(pts, 1),
                               f"{ratio*100:.2f}%", "token",
                               "Thin ratio = price rests on very little real liquidity."))

    # 3. 24h volume / liquidity (10) — sweet spot 0.05–1.0; dead or churned both lose points
    if vol is None or not liq:
        factors.append(_factor("Volume / liquidity (24h)", 10, None, NA, "token",
                               "Turnover of the pool; near-zero = dead, extreme = churn/wash risk."))
    else:
        r = vol / liq
        if r < 0.01:
            pts = 2.0
        elif r <= 1.0:
            pts = 6 + 4 * (math.log10(r / 0.01) / 2)
        elif r <= 3.0:
            pts = 10 - 3 * (r - 1) / 2
        else:
            pts = max(2.0, 7 - (r - 3))
        factors.append(_factor("Volume / liquidity (24h)", 10, round(clamp(pts, 0, 10), 1),
                               f"{r:.3f}x", "token",
                               "Turnover of the pool; near-zero = dead, extreme = churn/wash risk."))

    # 4. Top-10 holder concentration (15) — ≤15% full, ≥60% zero
    top10 = s.get("top10_pct")
    if top10 is None:
        factors.append(_factor("Top-10 holder concentration", 15, None, NA, "info",
                               "Share of supply in the 10 largest wallets (incl. CEX/treasury)."))
    else:
        pts = clamp((60 - top10) / 45, 0, 1) * 15
        factors.append(_factor("Top-10 holder concentration", 15, round(pts, 1),
                               f"{top10:.2f}%", "info",
                               "Concentrated supply can be dumped or coordinated against the pool."))

    # 5/6. Authorities (10 each) — revoked = full, live = zero, unknown = excluded
    for label, key in [("Mint authority revoked", "mint_authority"),
                       ("Freeze authority revoked", "freeze_authority")]:
        v = s.get(key, "unknown")
        if v == "unknown":
            factors.append(_factor(label, 10, None, NA, "rpc",
                                   "Read directly from the mint account via Solana RPC."))
        elif v is None:
            factors.append(_factor(label, 10, 10.0, "revoked (null)", "rpc",
                                   "Authority is null on-chain — cannot be re-enabled."))
        else:
            factors.append(_factor(label, 10, 0.0, f"LIVE: {v}", "rpc",
                                   "A live authority can mint/freeze — a standing rug lever."))

    # 7. Oldest pool age (5) — 180d+ full
    age = s.get("oldest_pool_days")
    if age is None:
        factors.append(_factor("Oldest pool age", 5, None, NA, "pools",
                               "Survival time of the oldest DEX pool."))
    else:
        pts = clamp(age / 180, 0, 1) * 5
        factors.append(_factor("Oldest pool age", 5, round(pts, 1), f"{age} days", "pools",
                               "Survival time of the oldest DEX pool."))

    # 8. 24h volatility (5) — |change| ≤2% full, ≥50% zero
    chg = s.get("change24_pct")
    if chg is None:
        factors.append(_factor("24h price stability", 5, None, NA, "pools",
                               "Absolute 24h price change on the most liquid pool."))
    else:
        pts = clamp((50 - abs(chg)) / 48, 0, 1) * 5
        factors.append(_factor("24h price stability", 5, round(pts, 1),
                               fmt_pct(chg), "pools",
                               "Absolute 24h price change on the most liquid pool."))

    # 9. GT Score (10) — CoinGecko/GeckoTerminal trust score, scaled
    gt = s.get("gt_score")
    if gt is None:
        factors.append(_factor("GT Score (CoinGecko)", 10, None, NA, "info",
                               "GeckoTerminal trust score: pool, transactions, creation, info, holders."))
    else:
        factors.append(_factor("GT Score (CoinGecko)", 10, round(clamp(gt, 0, 100) / 10, 1),
                               f"{gt:.1f} / 100", "info",
                               "GeckoTerminal trust score: pool, transactions, creation, info, holders."))

    avail = sum(f["weight"] for f in factors if f["points"] is not None)
    earned = sum(f["points"] for f in factors if f["points"] is not None)
    total = round(earned / avail * 100, 1) if avail else None
    return {"total": total, "band": band(total), "coverage_pct": avail,
            "factors": factors}

def band(total):
    if total is None:
        return "Unknown"
    if total >= 75:
        return "Strong"
    if total >= 55:
        return "Watch"
    if total >= 35:
        return "Risky"
    return "Critical"

SEVERITY_RANK = {"critical": 0, "high": 1, "medium": 2, "info": 3}

def red_flags(s):
    """One-glance risk summary derived from the same sourced snapshot.

    Returns [{severity, text}] sorted worst-first. These are triage
    heuristics layered on top of the score — they never change it, and
    every claim is a value already cited in the memo tables below.
    """
    flags = []
    def add(sev, text):
        flags.append({"severity": sev, "text": text})
    for key, label in [("mint_authority", "Mint"), ("freeze_authority", "Freeze")]:
        v = s.get(key, "unknown")
        if v not in (None, "unknown"):
            add("critical", f"{label} authority is LIVE ({v}) — supply can be "
                            "minted/frozen by one key")
        elif v == "unknown":
            add("medium", f"{label} authority unverified (RPC unavailable)")
    if s.get("is_honeypot") is True:
        add("critical", "CoinGecko flags this token as a honeypot")
    top10 = s.get("top10_pct")
    if top10 is not None:
        if top10 >= 50:
            add("high", f"Top-10 wallets hold {top10:.1f}% of supply — exit "
                        "liquidity can be overwhelmed by one seller "
                        "(may include CEX/treasury wallets)")
        elif top10 >= 35:
            add("medium", f"Top-10 wallets hold {top10:.1f}% of supply")
    liq, fdv, vol = s.get("liquidity_usd"), s.get("fdv_usd"), s.get("volume24_usd")
    if liq is not None and liq < 50_000:
        add("high", f"DEX liquidity is only {fmt_usd(liq)} — thin exit, "
                    "large slippage/manipulation risk")
    if liq is not None and fdv:
        ratio = liq / fdv * 100
        if ratio < 1:
            add("high", f"Liquidity is {ratio:.2f}% of FDV — valuation rests "
                        "on very little real pool depth")
        elif ratio < 5:
            add("medium", f"Liquidity is {ratio:.2f}% of FDV")
    if vol is not None and liq:
        r = vol / liq
        if r > 3:
            add("medium", f"24h volume is {r:.1f}x liquidity — churn/wash pattern")
        elif r < 0.01:
            add("medium", "24h volume under 1% of liquidity — pool looks dormant")
    age = s.get("oldest_pool_days")
    if age is not None and age < 7:
        add("high", f"Oldest pool is only {age} day(s) old — unproven, "
                    "classic rug window")
    elif age is not None and age < 30:
        add("medium", f"Oldest pool is {age} days old")
    gt = s.get("gt_score")
    if gt is not None and gt < 50:
        add("medium", f"GT Score is low ({gt:.1f}/100)")
    dev = s.get("developer_holding_pct")
    if dev is not None and dev >= 10:
        add("high", f"Developer wallets hold {dev:.1f}% of supply")
    cov = s.get("score", {}).get("coverage_pct", 100)
    if cov < 80:
        add("medium", f"Only {cov}% of scoring weight had data — treat the "
                      "score as provisional")
    flags.sort(key=lambda f: SEVERITY_RANK[f["severity"]])
    return flags

def green_flags(s):
    """Counterweights, so the memo reads balanced rather than alarmist."""
    out = []
    if s.get("mint_authority") is None and s.get("freeze_authority") is None:
        out.append("Mint + freeze authorities both revoked on-chain (verified via RPC)")
    if (s.get("gt_score") or 0) >= 80:
        out.append(f"GT Score {s['gt_score']:.1f}/100")
    if (s.get("liquidity_usd") or 0) >= 1_000_000:
        out.append(f"DEX liquidity {fmt_usd(s['liquidity_usd'])}")
    if (s.get("oldest_pool_days") or 0) >= 365:
        out.append(f"Oldest pool survived {s['oldest_pool_days']} days")
    if (s.get("holder_count") or 0) >= 50_000:
        out.append(f"{s['holder_count']:,} holders")
    return out

def verdict_line(s):
    sc = s["score"]
    flags = red_flags(s)
    worst = flags[0]["severity"] if flags else None
    if sc["total"] is None:
        return "Insufficient data to score — see data gaps below."
    if worst == "critical":
        return (f"{sc['band']} ({sc['total']}/100) but a critical red flag is "
                "present — read it before anything else.")
    if not flags:
        return f"{sc['band']} ({sc['total']}/100), no red flags tripped."
    return (f"{sc['band']} ({sc['total']}/100) with {len(flags)} red flag(s) "
            f"(worst: {worst}) — details below.")

# ---------------------------------------------------------------- diff / alerts

THRESHOLDS = {"liquidity_pct": 25.0, "concentration_pts": 5.0,
              "price24_pct": 20.0}

def diff_snapshots(prev, cur):
    """Return list of alert dicts for changes beyond thresholds."""
    alerts = []
    if not prev:
        return alerts
    sym = cur.get("symbol") or cur["address"][:8]

    def pct_change(a, b):
        if a is None or b is None or a == 0:
            return None
        return (b - a) / abs(a) * 100

    d = pct_change(prev.get("liquidity_usd"), cur.get("liquidity_usd"))
    if d is not None and abs(d) >= THRESHOLDS["liquidity_pct"]:
        alerts.append({"symbol": sym, "kind": "liquidity",
            "detail": f"DEX liquidity {fmt_usd(prev['liquidity_usd'])} → "
                      f"{fmt_usd(cur['liquidity_usd'])} ({d:+.1f}%)",
            "severity": "high" if d < 0 else "info"})
    a, b = prev.get("top10_pct"), cur.get("top10_pct")
    if a is not None and b is not None and (b - a) >= THRESHOLDS["concentration_pts"]:
        alerts.append({"symbol": sym, "kind": "concentration",
            "detail": f"Top-10 holder share {a:.2f}% → {b:.2f}% (+{b-a:.2f} pts)",
            "severity": "high"})
    for key, label in [("mint_authority", "Mint authority"),
                       ("freeze_authority", "Freeze authority")]:
        if prev.get(key, "unknown") != cur.get(key, "unknown") \
                and "unknown" not in (prev.get(key), cur.get(key)):
            alerts.append({"symbol": sym, "kind": "authority",
                "detail": f"{label} changed: {prev.get(key) or 'revoked'} → "
                          f"{cur.get(key) or 'revoked'}",
                "severity": "critical"})
    pb, cb = prev.get("score", {}).get("band"), cur.get("score", {}).get("band")
    if pb and cb and pb != cb and "Unknown" not in (pb, cb):
        alerts.append({"symbol": sym, "kind": "score_band",
            "detail": f"Score band {pb} ({prev['score']['total']}) → "
                      f"{cb} ({cur['score']['total']})",
            "severity": "high"})
    chg = cur.get("change24_pct")
    if chg is not None and abs(chg) >= THRESHOLDS["price24_pct"]:
        alerts.append({"symbol": sym, "kind": "price24",
            "detail": f"24h price change {chg:+.1f}% (now {fmt_price(cur.get('price_usd'))})",
            "severity": "medium"})
    return alerts

def dedupe_alerts(alerts):
    """Collapse repeats (same token+kind, e.g. re-fired every cron run)
    keeping the worst severity, then sort critical → info so the brief
    leads with what matters. Order within a severity is stable."""
    best = {}
    for a in alerts:
        key = (a["symbol"], a["kind"], a["detail"])
        if key not in best or SEVERITY_RANK[a["severity"]] < SEVERITY_RANK[best[key]["severity"]]:
            best[key] = a
    return sorted(best.values(), key=lambda a: SEVERITY_RANK[a["severity"]])

def score_delta(prev, cur):
    """(delta, arrow) vs previous snapshot, or (None, '—') without history."""
    if not prev:
        return None, "—"
    a, b = prev.get("score", {}).get("total"), cur.get("score", {}).get("total")
    if a is None or b is None:
        return None, "—"
    d = round(b - a, 1)
    return d, ("▲" if d > 0 else "▼" if d < 0 else "■")

# ---------------------------------------------------------------- storage

DB_PATH = os.path.join(ROOT, "history.db")

def db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""CREATE TABLE IF NOT EXISTS snapshots(
        id INTEGER PRIMARY KEY, address TEXT, symbol TEXT, fetched_at TEXT,
        score REAL, band TEXT, price_usd REAL, liquidity_usd REAL,
        top10_pct REAL, payload TEXT)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS alerts(
        id INTEGER PRIMARY KEY, address TEXT, symbol TEXT, fetched_at TEXT,
        kind TEXT, severity TEXT, detail TEXT)""")
    return conn

def save_snapshot(conn, snap):
    conn.execute(
        "INSERT INTO snapshots(address,symbol,fetched_at,score,band,price_usd,"
        "liquidity_usd,top10_pct,payload) VALUES(?,?,?,?,?,?,?,?,?)",
        (snap["address"], snap.get("symbol"), snap["fetched_at"],
         snap["score"]["total"], snap["score"]["band"], snap.get("price_usd"),
         snap.get("liquidity_usd"), snap.get("top10_pct"),
         json.dumps(snap)))
    conn.commit()

def last_snapshot(conn, address):
    row = conn.execute(
        "SELECT payload FROM snapshots WHERE address=? ORDER BY id DESC LIMIT 1",
        (address,)).fetchone()
    return json.loads(row[0]) if row else None

def save_alerts(conn, snap, alerts):
    for a in alerts:
        conn.execute(
            "INSERT INTO alerts(address,symbol,fetched_at,kind,severity,detail)"
            " VALUES(?,?,?,?,?,?)",
            (snap["address"], a["symbol"], snap["fetched_at"],
             a["kind"], a["severity"], a["detail"]))
    conn.commit()

def history(conn, address, limit=30):
    rows = conn.execute(
        "SELECT fetched_at,score,price_usd,liquidity_usd FROM snapshots"
        " WHERE address=? ORDER BY id DESC LIMIT ?", (address, limit)).fetchall()
    return list(reversed(rows))

def already_alerted(conn, address, alert):
    """True if this exact alert was recorded before — a standing condition
    (e.g. price still -25%) should not re-page on every cron run."""
    row = conn.execute(
        "SELECT 1 FROM alerts WHERE address=? AND kind=? AND detail=? LIMIT 1",
        (address, alert["kind"], alert["detail"])).fetchone()
    return row is not None

def recent_alerts(conn, limit=30):
    return conn.execute(
        "SELECT fetched_at,symbol,kind,severity,detail FROM alerts"
        " ORDER BY id DESC LIMIT ?", (limit,)).fetchall()

# ---------------------------------------------------------------- rendering

def memo_markdown(snap, comparables=None):
    sc = snap["score"]
    lines = []
    tag = " **[MOCK DATA — fixture, not live]**" if snap["mock"] else ""
    lines.append(f"# {snap.get('name') or 'Unknown token'} "
                 f"({snap.get('symbol') or '?'}) — Sentinel memo{tag}")
    lines.append("")
    lines.append(f"- Mint: `{snap['address']}`")
    lines.append(f"- Generated: {snap['fetched_at']} (UTC)")
    lines.append(f"- **Sentinel score: {sc['total'] if sc['total'] is not None else NA}"
                 f" / 100 — {sc['band']}** "
                 f"(factor coverage {sc['coverage_pct']}% of weight)")
    lines.append("")
    lines.append("## Verdict & red flags")
    lines.append("")
    lines.append(f"**{verdict_line(snap)}**")
    lines.append("")
    flags = red_flags(snap)
    if flags:
        for f in flags:
            lines.append(f"- 🔴 **[{f['severity']}]** {f['text']}")
    else:
        lines.append("- ✅ No red flags tripped (authorities, concentration, "
                     "liquidity depth, pool age, GT Score all within bounds).")
    greens = green_flags(snap)
    if greens:
        lines.append("")
        lines.append("Counterweights: " + "; ".join(greens) + ".")
    lines.append("")
    lines.append("## Market snapshot (every figure sourced)")
    lines.append("")
    lines.append("| Metric | Value | Source |")
    lines.append("|---|---|---|")
    rows = [
        ("Price", fmt_price(snap["price_usd"]), "token"),
        ("Market cap", fmt_usd(snap["market_cap_usd"]), "token"),
        ("FDV", fmt_usd(snap["fdv_usd"]), "token"),
        ("Total DEX liquidity", fmt_usd(snap["liquidity_usd"]), "token"),
        ("24h volume", fmt_usd(snap["volume24_usd"]), "token"),
        ("24h price change (top pool)", fmt_pct(snap["change24_pct"]), "pools"),
        ("Holder count", snap["holder_count"] if snap["holder_count"] is not None else NA, "info"),
        ("Top-10 holder share",
         f"{snap['top10_pct']:.2f}%" if snap["top10_pct"] is not None else NA, "info"),
        ("GT Score", f"{snap['gt_score']:.1f} / 100" if snap["gt_score"] is not None else NA, "info"),
        ("Honeypot flag",
         str(snap["is_honeypot"]) if snap["is_honeypot"] is not None else NA, "info"),
        ("Mint authority",
         snap["mint_authority"] or "revoked (null)"
         if snap["mint_authority"] != "unknown" else NA, "rpc"),
        ("Freeze authority",
         snap["freeze_authority"] or "revoked (null)"
         if snap["freeze_authority"] != "unknown" else NA, "rpc"),
    ]
    for label, value, key in rows:
        lines.append(f"| {label} | {value} | {snap['sources'][key]} |")
    lines.append("")
    lines.append("## Score breakdown (deterministic rules, higher = safer)")
    lines.append("")
    lines.append("| Factor | Points | Raw value | Why it matters | Source |")
    lines.append("|---|---|---|---|---|")
    for f in sc["factors"]:
        pts = NA if f["points"] is None else f"{f['points']} / {f['weight']}"
        lines.append(f"| {f['name']} | {pts} | {f['raw']} | {f['explanation']}"
                     f" | {snap['sources'][f['source']]} |")
    lines.append("")
    if snap["pools"]:
        lines.append("## Top pools")
        lines.append("")
        lines.append("| Pool | Reserve | 24h volume | 24h change | Created |")
        lines.append("|---|---|---|---|---|")
        for p in snap["pools"]:
            lines.append(f"| {p['name'] or NA} | {fmt_usd(p['reserve_usd'])}"
                         f" | {fmt_usd(p['volume24_usd'])}"
                         f" | {fmt_pct(p['change24_pct'])}"
                         f" | {p['created_at'] or NA} |")
        lines.append(f"\nSource: {snap['sources']['pools']}")
        lines.append("")
    if comparables:
        lines.append("## Comparables (CoinGecko /coins/markets)")
        lines.append("")
        lines.append("| Coin | Market cap | 24h change |")
        lines.append("|---|---|---|")
        for c in comparables[:8]:
            lines.append(f"| {c.get('name')} ({str(c.get('symbol','')).upper()})"
                         f" | {fmt_usd(fnum(c.get('market_cap')))}"
                         f" | {fmt_pct(fnum(c.get('price_change_percentage_24h')))} |")
        lines.append("")
    if snap["errors"]:
        lines.append("## Data gaps")
        for k, v in snap["errors"].items():
            lines.append(f"- {k}: {v} — affected factors excluded, not guessed.")
        lines.append("")
    lines.append("---")
    lines.append("Data provided by [CoinGecko](https://www.coingecko.com) "
                 "(onchain endpoints) and Solana mainnet JSON-RPC. "
                 "Not financial advice; a score is a triage signal, not a verdict.")
    return "\n".join(lines) + "\n"

def alert_brief(snaps, all_alerts, mock, prevs=None):
    prevs = prevs or {}
    tag = " **[MOCK DATA — fixture, not live]**" if mock else ""
    lines = [f"# Sentinel watch brief — {now_iso()}{tag}", ""]
    lines.append("| Token | Score | Δ vs prev | Band | Price | Liquidity | Top-10 | Flags |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for s in snaps:
        top10 = f"{s['top10_pct']:.1f}%" if s['top10_pct'] is not None else NA
        d, arrow = score_delta(prevs.get(s["address"]), s)
        delta = "—" if d is None else f"{arrow} {d:+.1f}"
        nflags = len(red_flags(s))
        lines.append(f"| {s.get('symbol') or s['address'][:8]}"
                     f" | {s['score']['total']} | {delta} | {s['score']['band']}"
                     f" | {fmt_price(s['price_usd'])}"
                     f" | {fmt_usd(s['liquidity_usd'])}"
                     f" | {top10} | {nflags} |")
    lines.append("")
    if all_alerts:
        lines.append(f"## ⚠ {len(all_alerts)} change alert(s) since last snapshot")
        lines.append("")
        for a in all_alerts:
            lines.append(f"- **[{a['severity']}] {a['symbol']}** ({a['kind']}): {a['detail']}")
    else:
        lines.append("## No threshold breaches since last snapshot.")
    lines.append("")
    lines.append("Thresholds: liquidity ±25%, top-10 concentration +5 pts, "
                 "authority change, score-band change, |24h price| ≥20%.")
    lines.append("Data provided by [CoinGecko](https://www.coingecko.com) "
                 "and Solana mainnet JSON-RPC.")
    return "\n".join(lines) + "\n"

def sparkline(values, w=120, h=28):
    vals = [v for v in values if v is not None]
    if len(vals) < 2:
        return '<span class="muted">—</span>'
    lo, hi = min(vals), max(vals)
    span = (hi - lo) or 1
    pts = " ".join(f"{i*(w-4)/(len(vals)-1)+2:.1f},"
                   f"{h-3-(v-lo)/span*(h-6):.1f}" for i, v in enumerate(vals))
    return (f'<svg width="{w}" height="{h}" viewBox="0 0 {w} {h}">'
            f'<polyline points="{pts}" fill="none" stroke="#4ade80"'
            f' stroke-width="1.6"/></svg>')

def _bar(pct, cls=""):
    pct = clamp(pct or 0, 0, 100)
    return (f"<div class='bar'><div class='fill {cls}' "
            f"style='width:{pct:.0f}%'></div></div>")

def dashboard_html(snaps, conn, mock, prevs=None):
    esc = html.escape
    prevs = prevs or {}
    tag = ' <span class="mock">MOCK DATA — fixture, not live</span>' if mock else ""
    rows, cards = [], []
    for s in sorted(snaps, key=lambda x: x["score"]["total"] or -1, reverse=True):
        hist = history(conn, s["address"])
        sc = s["score"]
        top10 = f"{s['top10_pct']:.1f}%" if s['top10_pct'] is not None else NA
        d, arrow = score_delta(prevs.get(s["address"]), s)
        delta = "<span class='muted'>—</span>" if d is None else (
            f"<span class='{'up' if d > 0 else 'down' if d < 0 else 'muted'}'>"
            f"{arrow} {d:+.1f}</span>")
        flags = red_flags(s)
        worst = flags[0]["severity"] if flags else None
        flag_cell = (f"<span class='chip sev-{worst}'>{len(flags)} ⚑</span>"
                     if flags else "<span class='chip ok'>0 ⚑</span>")
        rows.append(
            f"<tr><td><b>{esc(str(s.get('symbol') or '?'))}</b>"
            f"<div class='muted'>{esc(str(s.get('name') or ''))}</div></td>"
            f"<td class='score band-{sc['band']}'>{sc['total']}"
            f"{_bar(sc['total'], 'band-bg-' + sc['band'])}</td>"
            f"<td>{delta}</td><td>{sc['band']}</td>"
            f"<td>{fmt_price(s['price_usd'])}</td>"
            f"<td>{fmt_usd(s['liquidity_usd'])}</td>"
            f"<td>{top10}</td><td>{flag_cell}</td>"
            f"<td>{sparkline([r[1] for r in hist])}</td></tr>")
        fr = "".join(
            f"<tr><td>{esc(f['name'])}</td>"
            f"<td>{NA if f['points'] is None else str(f['points'])+' / '+str(f['weight'])}"
            f"{'' if f['points'] is None else _bar(f['points'] / f['weight'] * 100)}</td>"
            f"<td>{esc(str(f['raw']))}</td></tr>" for f in sc["factors"])
        flag_html = "".join(
            f"<li><span class='sev-{f['severity']}'>[{f['severity']}]</span> "
            f"{esc(f['text'])}</li>" for f in flags) or \
            "<li class='muted'>No red flags tripped.</li>"
        greens = green_flags(s)
        green_html = ("<p class='muted'>Counterweights: "
                      + esc("; ".join(greens)) + ".</p>") if greens else ""
        cards.append(
            f"<section class='card'><h3>{esc(str(s.get('symbol') or '?'))}"
            f" — {sc['total']} / 100 ({sc['band']}, coverage {sc['coverage_pct']}%)</h3>"
            f"<p><b>{esc(verdict_line(s))}</b></p>"
            f"<div class='muted mono'>{esc(s['address'])}</div>"
            f"<ul class='flags'>{flag_html}</ul>{green_html}"
            f"<table>{fr}</table></section>")
    alerts = recent_alerts(conn)
    feed = "".join(f"<li><span class='sev-{esc(a[3])}'>[{esc(a[3])}]</span> "
                   f"<b>{esc(a[1] or '')}</b> {esc(a[4])}"
                   f" <span class='muted'>{esc(a[0])}</span></li>"
                   for a in alerts) or "<li class='muted'>No alerts recorded yet.</li>"
    totals = [s["score"]["total"] for s in snaps if s["score"]["total"] is not None]
    avg = f"{sum(totals)/len(totals):.1f}" if totals else NA
    n_flags = sum(len(red_flags(s)) for s in snaps)
    stats = (f"<div class='stats'>"
             f"<div class='stat'><b>{len(snaps)}</b><span>tokens watched</span></div>"
             f"<div class='stat'><b>{avg}</b><span>average score</span></div>"
             f"<div class='stat'><b>{n_flags}</b><span>red flags</span></div>"
             f"<div class='stat'><b>{len(alerts)}</b><span>alerts on record</span></div>"
             f"</div>")
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Longtail Sentinel</title><style>
body{{background:#0b0f14;color:#e5e7eb;font-family:system-ui,-apple-system,sans-serif;margin:2rem auto;max-width:1080px;padding:0 1rem;line-height:1.45}}
h1{{margin-bottom:.2rem}}h2{{margin-top:2rem;border-bottom:1px solid #1f2937;padding-bottom:.3rem}}
table{{border-collapse:collapse;width:100%;margin:.6rem 0}}td,th{{border-bottom:1px solid #1f2937;padding:.45rem .6rem;text-align:left;vertical-align:top}}
.muted{{color:#9ca3af;font-size:.85em}}.mono{{font-family:ui-monospace,monospace;font-size:.8em;word-break:break-all}}
.mock{{background:#b45309;color:#fff;padding:.15rem .5rem;border-radius:.4rem;font-size:.75em;vertical-align:middle}}
.score{{font-size:1.25em;font-weight:700;min-width:5.5rem}}
.band-Strong{{color:#4ade80}}.band-Watch{{color:#facc15}}.band-Risky{{color:#fb923c}}.band-Critical{{color:#f87171}}
.band-bg-Strong{{background:#4ade80}}.band-bg-Watch{{background:#facc15}}.band-bg-Risky{{background:#fb923c}}.band-bg-Critical{{background:#f87171}}
.bar{{background:#1f2937;border-radius:.3rem;height:.35rem;margin-top:.3rem;min-width:4rem}}
.bar .fill{{background:#60a5fa;border-radius:.3rem;height:100%}}
.stats{{display:flex;gap:.8rem;flex-wrap:wrap;margin:1rem 0}}
.stat{{background:#111827;border:1px solid #1f2937;border-radius:.7rem;padding:.7rem 1.1rem;display:flex;flex-direction:column}}
.stat b{{font-size:1.5em}}.stat span{{color:#9ca3af;font-size:.8em}}
.card{{background:#111827;border:1px solid #1f2937;border-radius:.7rem;padding:1rem 1.2rem;margin:1rem 0}}
.chip{{border:1px solid #374151;border-radius:1rem;padding:.05rem .55rem;font-size:.85em;white-space:nowrap}}
.chip.ok{{color:#4ade80}}
.sev-critical,.sev-high{{color:#f87171}}.sev-medium{{color:#facc15}}.sev-info{{color:#60a5fa}}
.up{{color:#4ade80}}.down{{color:#f87171}}
ul.flags{{margin:.5rem 0;padding-left:1.2rem}}
a{{color:#60a5fa}}footer{{margin-top:2.5rem;border-top:1px solid #1f2937;padding-top:.8rem}}
@media(max-width:640px){{body{{margin:1rem auto}}td,th{{padding:.35rem .4rem}}}}
</style></head><body>
<h1>🛰 Longtail Sentinel{tag}</h1>
<p class="muted">Autonomous Solana watchlist sentinel — re-scores tokens and reports
what changed. Generated {now_iso()} UTC. Higher score = safer (deterministic,
fully sourced rules; red flags are triage heuristics on the same data).</p>
{stats}
<h2>Watchlist (ranked)</h2>
<table><tr><th>Token</th><th>Score</th><th>Δ prev</th><th>Band</th><th>Price</th>
<th>Liquidity</th><th>Top-10</th><th>Flags</th><th>Score history</th></tr>{''.join(rows)}</table>
<h2>Alert feed</h2><ul>{feed}</ul>
<h2>Token cards — verdict, red flags, factor breakdown</h2>{''.join(cards)}
<footer class="muted">Data provided by <a href="https://www.coingecko.com">CoinGecko</a>
(onchain endpoints) and Solana mainnet JSON-RPC (mint/freeze authority read
directly from chain). Every figure in the underlying memos cites its source
endpoint + timestamp. Not financial advice.</footer>
</body></html>"""

# ---------------------------------------------------------------- commands

def load_watchlist():
    with open(os.path.join(ROOT, "watchlist.json"), encoding="utf-8") as fh:
        return json.load(fh)["tokens"]

def save_report(name, text):
    os.makedirs(os.path.join(ROOT, "reports"), exist_ok=True)
    path = os.path.join(ROOT, "reports", name)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    return path

def cmd_check(client, address):
    snap = collect(client, address)
    comparables = None
    if snap.get("coingecko_coin_id"):
        src = client.coin_markets(coin_id=snap["coingecko_coin_id"])
        if isinstance(src.data, list) and src.data:
            comparables = src.data
    text = memo_markdown(snap, comparables)
    print(text)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = save_report(f"{snap.get('symbol') or address[:8]}-{stamp}.md", text)
    print(f"[saved] {path}", file=sys.stderr)
    return 0

def seed_mock_previous(conn, snaps):
    """MOCK ONLY: seed a perturbed 'previous' snapshot so the first demo
    watch run shows the diff/alert machinery. Clearly labelled MOCK."""
    import copy
    for s in snaps:
        prev = copy.deepcopy(s)
        if prev.get("liquidity_usd"):
            prev["liquidity_usd"] = prev["liquidity_usd"] * 1.45  # → drain alert
        if prev.get("top10_pct") is not None:
            prev["top10_pct"] = max(0.0, prev["top10_pct"] - 7)   # → concentration alert
        prev["fetched_at"] = "MOCK-SEED (previous run)"
        prev["score"] = score(prev)
        save_snapshot(conn, prev)

def run_watch(client):
    conn = db()
    snaps = [collect(client, t["address"]) for t in load_watchlist()]
    if client.mock and not any(last_snapshot(conn, s["address"]) for s in snaps):
        seed_mock_previous(conn, snaps)
    all_alerts, prevs = [], {}
    for s in snaps:
        prev = last_snapshot(conn, s["address"])
        prevs[s["address"]] = prev
        alerts = [a for a in diff_snapshots(prev, s)
                  if not already_alerted(conn, s["address"], a)]
        all_alerts.extend(alerts)
        save_snapshot(conn, s)
        save_alerts(conn, s, alerts)
    return snaps, dedupe_alerts(all_alerts), conn, prevs

def cmd_watch(client):
    snaps, alerts, _, prevs = run_watch(client)
    text = alert_brief(snaps, alerts, client.mock, prevs)
    print(text)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = save_report(f"alerts-{stamp}.md", text)
    print(f"[saved] {path}", file=sys.stderr)
    return 0

def cmd_dashboard(client):
    snaps, _, conn, prevs = run_watch(client)
    out = os.path.join(ROOT, "dashboard.html")
    with open(out, "w", encoding="utf-8") as fh:
        fh.write(dashboard_html(snaps, conn, client.mock, prevs))
    print(f"[saved] {out}" + (" [MOCK DATA]" if client.mock else ""))
    return 0

def main(argv=None):
    p = argparse.ArgumentParser(prog="sentinel.py",
                                description="Longtail Sentinel — Solana watchlist sentinel")
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check", help="deep-dive memo for one token")
    c.add_argument("address")
    c.add_argument("--mock", action="store_true")
    for name in ("watch", "dashboard"):
        sp = sub.add_parser(name)
        sp.add_argument("--mock", action="store_true")
    args = p.parse_args(argv)
    client = CoinGeckoClient(mock=args.mock)
    if args.cmd == "check":
        return cmd_check(client, args.address)
    if args.cmd == "watch":
        return cmd_watch(client)
    return cmd_dashboard(client)

if __name__ == "__main__":
    sys.exit(main())
