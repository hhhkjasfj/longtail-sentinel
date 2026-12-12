import copy
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import sentinel as S

JUP = "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN"
WIF = "EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm"


def mock_snap(address=JUP):
    return S.collect(S.CoinGeckoClient(mock=True), address)


class TestScoring(unittest.TestCase):
    def test_weights_sum_100(self):
        snap = mock_snap()
        self.assertEqual(sum(f["weight"] for f in snap["score"]["factors"]), 100)

    def test_healthy_token_scores_high(self):
        snap = mock_snap()
        self.assertGreaterEqual(snap["score"]["total"], 55)
        self.assertIn(snap["score"]["band"], ("Strong", "Watch"))

    def test_every_factor_cites_source(self):
        snap = mock_snap()
        for f in snap["score"]["factors"]:
            self.assertIn(f["source"], snap["sources"])
            self.assertIn("GET /onchain", snap["sources"]["token"])

    def test_live_authority_scores_zero(self):
        snap = mock_snap()
        snap["mint_authority"] = "SomeLiveAuthority1111111111111111111111111"
        sc = S.score(snap)
        factor = [f for f in sc["factors"] if "Mint authority" in f["name"]][0]
        self.assertEqual(factor["points"], 0.0)

    def test_missing_data_excluded_not_fabricated(self):
        snap = mock_snap()
        snap["top10_pct"] = None
        snap["gt_score"] = None
        sc = S.score(snap)
        self.assertEqual(sc["coverage_pct"], 75)  # 100 - 15 - 10
        missing = [f for f in sc["factors"] if f["points"] is None]
        self.assertTrue(all(f["raw"] == S.NA for f in missing))
        self.assertIsNotNone(sc["total"])

    def test_thin_liquidity_penalised(self):
        rich, poor = mock_snap(), mock_snap()
        poor["liquidity_usd"] = 5_000
        self.assertLess(S.score(poor)["total"], S.score(rich)["total"])

    def test_band_boundaries(self):
        self.assertEqual(S.band(75), "Strong")
        self.assertEqual(S.band(55), "Watch")
        self.assertEqual(S.band(35), "Risky")
        self.assertEqual(S.band(10), "Critical")
        self.assertEqual(S.band(None), "Unknown")


class TestDiff(unittest.TestCase):
    def test_no_prev_no_alerts(self):
        self.assertEqual(S.diff_snapshots(None, mock_snap()), [])

    def test_liquidity_drain_alert(self):
        cur = mock_snap()
        prev = copy.deepcopy(cur)
        prev["liquidity_usd"] = cur["liquidity_usd"] * 1.5
        kinds = [a["kind"] for a in S.diff_snapshots(prev, cur)]
        self.assertIn("liquidity", kinds)

    def test_small_move_no_alert(self):
        cur = mock_snap()
        prev = copy.deepcopy(cur)
        prev["liquidity_usd"] = cur["liquidity_usd"] * 1.05
        cur["change24_pct"] = 1.0
        self.assertEqual(S.diff_snapshots(prev, cur), [])

    def test_concentration_spike_alert(self):
        cur = mock_snap()
        prev = copy.deepcopy(cur)
        prev["top10_pct"] = cur["top10_pct"] - 6
        kinds = [a["kind"] for a in S.diff_snapshots(prev, cur)]
        self.assertIn("concentration", kinds)

    def test_authority_flip_is_critical(self):
        cur = mock_snap()
        prev = copy.deepcopy(cur)
        cur["freeze_authority"] = "NewFreezeAuthority111111111111111111111111"
        alerts = S.diff_snapshots(prev, cur)
        auth = [a for a in alerts if a["kind"] == "authority"]
        self.assertTrue(auth and auth[0]["severity"] == "critical")

    def test_unknown_authority_no_false_alert(self):
        cur = mock_snap()
        prev = copy.deepcopy(cur)
        prev["mint_authority"] = "unknown"
        kinds = [a["kind"] for a in S.diff_snapshots(prev, cur)]
        self.assertNotIn("authority", kinds)

    def test_price_crash_alert(self):
        cur = mock_snap(WIF)  # fixture: -23.5% 24h
        prev = copy.deepcopy(cur)
        prev["change24_pct"] = 0
        kinds = [a["kind"] for a in S.diff_snapshots(prev, cur)]
        self.assertIn("price24", kinds)


class TestExtraction(unittest.TestCase):
    def test_mock_collect_fields(self):
        snap = mock_snap()
        self.assertEqual(snap["symbol"], "JUP")
        self.assertIsNotNone(snap["price_usd"])
        self.assertIsNotNone(snap["top10_pct"])
        self.assertIsNone(snap["mint_authority"])  # revoked in fixture
        self.assertTrue(snap["mock"])

    def test_unknown_address_mock_degrades(self):
        snap = S.collect(S.CoinGeckoClient(mock=True), "UnknownMint111")
        self.assertIsNone(snap["price_usd"])
        self.assertTrue(snap["errors"])  # gaps reported, no crash

    def test_memo_labels_mock_and_cites(self):
        text = S.memo_markdown(mock_snap())
        self.assertIn("MOCK DATA", text)
        self.assertIn("Data provided by [CoinGecko]", text)
        self.assertIn("/onchain/networks/solana/tokens/", text)


class TestRedFlags(unittest.TestCase):
    def test_live_authority_is_critical_flag(self):
        snap = mock_snap()
        snap["mint_authority"] = "SomeLiveAuthority1111111111111111111111111"
        flags = S.red_flags(snap)
        self.assertEqual(flags[0]["severity"], "critical")
        self.assertIn("LIVE", flags[0]["text"])
        self.assertIn("critical red flag", S.verdict_line(snap))

    def test_concentration_and_thin_ratio_flagged(self):
        snap = mock_snap()
        snap["top10_pct"] = 64.7          # like live JUP 2026-12-12
        snap["liquidity_usd"] = 3_060_000
        snap["fdv_usd"] = 1_340_000_000   # 0.23% of FDV
        texts = " ".join(f["text"] for f in S.red_flags(snap))
        self.assertIn("64.7%", texts)
        self.assertIn("0.23% of FDV", texts)

    def test_healthy_snapshot_few_flags_and_greens(self):
        snap = mock_snap()
        snap.update(top10_pct=12.0, liquidity_usd=50_000_000,
                    fdv_usd=200_000_000, volume24_usd=5_000_000,
                    oldest_pool_days=900, gt_score=92.0)
        snap["score"] = S.score(snap)
        self.assertEqual(S.red_flags(snap), [])
        self.assertTrue(any("revoked" in g for g in S.green_flags(snap)))
        self.assertIn("no red flags", S.verdict_line(snap))

    def test_memo_has_verdict_section(self):
        text = S.memo_markdown(mock_snap())
        self.assertIn("## Verdict & red flags", text)


class TestAlertHygiene(unittest.TestCase):
    def test_dedupe_and_severity_sort(self):
        alerts = [
            {"symbol": "JUP", "kind": "price24", "detail": "x", "severity": "medium"},
            {"symbol": "JUP", "kind": "price24", "detail": "x", "severity": "medium"},
            {"symbol": "JUP", "kind": "authority", "detail": "y", "severity": "critical"},
            {"symbol": "SOL", "kind": "liquidity", "detail": "z", "severity": "info"},
        ]
        out = S.dedupe_alerts(alerts)
        self.assertEqual(len(out), 3)
        self.assertEqual([a["severity"] for a in out],
                         ["critical", "medium", "info"])

    def test_score_delta(self):
        cur = mock_snap()
        prev = copy.deepcopy(cur)
        prev["score"] = dict(prev["score"], total=cur["score"]["total"] - 4.2)
        d, arrow = S.score_delta(prev, cur)
        self.assertEqual((d, arrow), (4.2, "▲"))
        self.assertEqual(S.score_delta(None, cur), (None, "—"))


class _FakeResp:
    def __init__(self, body=b'{"ok": true}'):
        self._body = body
    def read(self):
        return self._body
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False


class TestRetry(unittest.TestCase):
    def _client(self, opener):
        c = S.CoinGeckoClient.__new__(S.CoinGeckoClient)
        c.mock, c._opener, c._sleep = False, opener, lambda s: None
        c.base, c.header = "https://example.invalid", ("x-test", "k")
        return c

    def test_429_then_success_retries(self):
        import urllib.error
        calls = []
        def opener(req, timeout=None):
            calls.append(1)
            if len(calls) < 3:
                raise urllib.error.HTTPError(req.full_url, 429, "slow down",
                                             {"Retry-After": "1"}, None)
            return _FakeResp()
        data, err = self._client(opener)._request_json(
            S.urllib.request.Request("https://example.invalid/x"))
        self.assertEqual((data, err), ({"ok": True}, None))
        self.assertEqual(len(calls), 3)

    def test_401_fails_fast_with_hint(self):
        import urllib.error
        calls = []
        def opener(req, timeout=None):
            calls.append(1)
            raise urllib.error.HTTPError(req.full_url, 401, "no", {}, None)
        data, err = self._client(opener)._request_json(
            S.urllib.request.Request("https://example.invalid/x"))
        self.assertIsNone(data)
        self.assertIn("check the API key", err)
        self.assertEqual(len(calls), 1)  # no retry on auth errors

    def test_persistent_5xx_gives_up_cleanly(self):
        import urllib.error
        def opener(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 503, "down", {}, None)
        data, err = self._client(opener)._request_json(
            S.urllib.request.Request("https://example.invalid/x"))
        self.assertIsNone(data)
        self.assertIn("gave up after 3 attempts", err)


if __name__ == "__main__":
    unittest.main()
