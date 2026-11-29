#!/usr/bin/env python3
"""Tests for geo_watch.py, the watch half of geo-score (levels 2 and 3). No network: every provider is faked
at the transport layer.

    python3 cli/test_geo_watch.py
"""
import contextlib, datetime, http.server, inspect, io, json, math, os, queue, re, shutil, socket, subprocess, sys, tempfile
import threading, time, unittest, urllib.request
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import geo_watch as gw

KEYS = {"OPENAI_API_KEY": "sk-test-openai-0123456789", "PERPLEXITY_API_KEY": "pplx-test-0123456789",
        "GEMINI_API_KEY": "gm-test-0123456789", "ANTHROPIC_API_KEY": "sk-ant-test-0123456789",
        "OPENROUTER_API_KEY": "sk-or-test-0123456789"}
ALL_KEY_ENVS = list(KEYS) + ["GOOGLE_API_KEY"]
FIXED_NOW = datetime.datetime(2026, 9, 26, 8, 30, 0, tzinfo=datetime.timezone.utc)


# ── provider response builders ────────────────────────────────────────────
def openai_resp(text, cites=(), queries=(), tin=1000, tout=200):
    out = [{"type": "web_search_call", "id": "ws_%d" % i, "status": "completed",
            "action": {"type": "search", "query": q}} for i, q in enumerate(queries)]
    out.append({"type": "message", "role": "assistant", "content": [{
        "type": "output_text", "text": text,
        "annotations": [{"type": "url_citation", "start_index": 0, "end_index": 1, "url": u, "title": t}
                        for u, t in cites]}]})
    return {"id": "resp_1", "output": out, "usage": {"input_tokens": tin, "output_tokens": tout}}


def pplx_resp(text, results=(), cost=0.006):
    usage = {"prompt_tokens": 20, "completion_tokens": 300}
    if cost is not None:
        usage["cost"] = {"input_tokens_cost": 0.0, "output_tokens_cost": 0.001, "request_cost": 0.005,
                         "total_cost": cost}
    return {"choices": [{"message": {"role": "assistant", "content": text}}],
            "search_results": [{"url": u, "title": t} for u, t in results], "usage": usage}


def gemini_resp(text, chunks=(), queries=()):
    return {"candidates": [{"content": {"parts": [{"text": "thinking…", "thought": True}, {"text": text}]},
                            "groundingMetadata": {"webSearchQueries": list(queries),
                                                  "groundingChunks": [{"web": {"uri": u, "title": t}} for u, t in chunks]}}],
            "usageMetadata": {"promptTokenCount": 50, "candidatesTokenCount": 200, "thoughtsTokenCount": 100}}


def openrouter_resp(text, cites=(), cost=0.0021):
    return {"choices": [{"message": {"role": "assistant", "content": text, "annotations": [
        {"type": "url_citation", "url_citation": {"url": u, "title": t, "content": "", "start_index": 0,
                                                  "end_index": 1}} for u, t in cites]}}],
            "usage": {"prompt_tokens": 900, "completion_tokens": 150, "cost": cost}}


class FakeAPI(object):
    """Routes by host. A handler gets (url, headers, body) and returns a dict, or (status, dict_or_bytes[, headers])."""

    def __init__(self, routes):
        self.routes, self.calls, self.lock = routes, [], threading.Lock()

    def __call__(self, url, headers, body, timeout=None):
        with self.lock:
            self.calls.append((url, headers, body))
            self.timeouts = getattr(self, "timeouts", []) + [timeout]
        for host, fn in self.routes.items():
            if host in url:
                r = fn(url, headers, body)
                status, payload, hdrs = 200, r, {}
                if isinstance(r, tuple):
                    status, payload = r[0], r[1]
                    hdrs = r[2] if len(r) > 2 else {}
                raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                return status, hdrs, raw
        raise gw.TransportError("no route for " + url)


def brand():
    return gw.Entity({"name": "Lumo", "domains": ["lumo.example"], "aliases": ["鹿末"],
                      "url_prefixes": ["https://www.amazon.com/stores/Lumo/"]}, you=True)


def rivals():
    return [gw.Entity({"name": "Pixa", "domains": ["pixa.example"]}), gw.Entity({"name": "Trailcell", "domains": ["trailcell.example"]})]


def queries(n=3, prefix="q"):
    return [{"query_id": "%s%02d" % (prefix, i + 1), "query": "question %d" % (i + 1), "intent_tier": "list",
             "target_url": ""} for i in range(n)]


def engines(*ids):
    table = {"chatgpt-api": "openai", "perplexity-api": "perplexity", "gemini-api": "gemini",
             "claude-api": "anthropic", "or-api": "openrouter"}
    return [{"id": i, "provider": table[i], "model": gw.PROVIDERS[table[i]]["model"]} for i in ids]


class Base(unittest.TestCase):
    def setUp(self):
        self._saved = (gw.TRANSPORT, gw.RESOLVER, gw.SLEEP, gw.NOW)
        self._env = dict((k, os.environ.get(k)) for k in ALL_KEY_ENVS + ["GEO_SCORE_WATCH_CONFIG", "GEO_SCORE_PY"])
        for k in ALL_KEY_ENVS:
            os.environ.pop(k, None)
        os.environ.update(KEYS)
        self.sleeps = []
        gw.SLEEP = self.sleeps.append
        gw.NOW = lambda: FIXED_NOW
        gw.RESOLVER = lambda u: None
        self.tmp = tempfile.mkdtemp(prefix="geo-score-watch-test-")

    def tearDown(self):
        gw.TRANSPORT, gw.RESOLVER, gw.SLEEP, gw.NOW = self._saved
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def fake(self, routes):
        api = FakeAPI(routes)
        gw.TRANSPORT = api
        return api

    def standard_routes(self):
        return {
            "api.openai.com": lambda u, h, b: openai_resp(
                "Lumo gives a 3-yr warranty; Pixa is another option.",
                [("https://www.lumo.example/free?utm_source=openai", "Lumo free plan"),
                 ("https://pixa.example/pricing?utm_source=openai", "Pixa pricing")],
                ["best portable power stations"]),
            "api.perplexity.ai": lambda u, h, b: pplx_resp(
                "Pixa [1] and Trailcell [2] lead; reddit threads disagree [3].",
                [("https://pixa.example/", "Pixa"), ("https://trailcell.example/", "Trailcell"),
                 ("https://www.reddit.com/r/camping/x", "thread")]),
        }


# ── parsing each provider ─────────────────────────────────────────────────
class ProviderParsing(Base):
    def test_openai_citations_rank_and_searches(self):
        self.fake(self.standard_routes())
        res = gw.call_openai(engines("chatgpt-api")[0], KEYS["OPENAI_API_KEY"], "q", "US")
        s = gw.evaluate(res, brand(), rivals())
        self.assertTrue(s["cited"])
        self.assertEqual(s["rank"], 1)
        self.assertEqual(s["quoted_url"], "https://www.lumo.example/free")   # utm_source=openai dropped
        self.assertTrue(s["mentioned"])
        self.assertEqual((s["mention_order"], s["mention_share"]), (1, 1.0))     # one sentence, Lumo named first
        self.assertEqual(s["competitors"]["Pixa"], {"cited": True, "rank": 2, "mentioned": True,
                                                    "mention_order": 2, "mention_share": 1.0})
        self.assertEqual(s["competitors"]["Trailcell"], {"cited": False, "rank": None, "mentioned": False,
                                                         "mention_order": None, "mention_share": None})
        self.assertEqual(s["search_queries"], ["best portable power stations"])
        self.assertEqual(res["usage"], {"input_tokens": 1000, "output_tokens": 200, "search_calls": 1, "api_calls": 1})

    def test_openai_request_shape(self):
        api = self.fake(self.standard_routes())
        gw.call_openai(engines("chatgpt-api")[0], KEYS["OPENAI_API_KEY"], "which one?", "DE")
        url, headers, body = api.calls[0]
        self.assertEqual(url, "https://api.openai.com/v1/responses")
        self.assertEqual(headers["Authorization"], "Bearer " + KEYS["OPENAI_API_KEY"])
        self.assertEqual(body["tools"], [{"type": "web_search",
                                          "user_location": {"type": "approximate", "country": "DE"}}])
        self.assertEqual(body["input"], [{"role": "user", "content": "which one?"}])

    def test_an_engine_timeout_reaches_the_request_and_a_bad_one_is_refused(self):
        api = self.fake(self.standard_routes())
        eng = dict(engines("chatgpt-api")[0], timeout=300)
        gw.call_openai(eng, KEYS["OPENAI_API_KEY"], "which one?", None)
        gw.call_openai(engines("chatgpt-api")[0], KEYS["OPENAI_API_KEY"], "which one?", None)
        self.assertEqual(api.timeouts, [300, None])          # None: http_post's default, HTTP_TIMEOUT
        for bad in (5, 900, "slow", True):
            p = os.path.join(self.tmp, "geo-score-watch.json")
            with io.open(p, "w", encoding="utf-8") as f:
                json.dump({"brand": {"name": "Lumo", "domains": ["lumo.example"]},
                           "engines": [dict(engines("chatgpt-api")[0], timeout=bad)]}, f)
            self.assertTrue(any("timeout must be seconds between 10 and 600" in e for e in gw.Config(p).errors), bad)

    def test_perplexity_keeps_only_numbered_sources(self):
        self.fake({"api.perplexity.ai": lambda u, h, b: pplx_resp(
            "Try Lumo [2] or Pixa [3].", [("https://reddit.com/r/x", "r"), ("https://lumo.example/", "Lumo"),
                                          ("https://pixa.example/", "Pixa")])})
        res = gw.call_perplexity(engines("perplexity-api")[0], KEYS["PERPLEXITY_API_KEY"], "q", None)
        self.assertEqual([c[0] for c in res["citations"]], ["https://lumo.example/", "https://pixa.example/"])
        self.assertEqual(res["reported_cost"], 0.006)
        s = gw.evaluate(res, brand(), rivals())
        self.assertEqual((s["cited"], s["rank"]), (True, 1))

    def test_perplexity_without_markers_keeps_all_and_falls_back_to_citations(self):
        self.fake({"api.perplexity.ai": lambda u, h, b: {
            "choices": [{"message": {"content": [{"type": "text", "text": "no markers here"}]}}],
            "citations": ["https://a.com/1", "https://lumo.example/x"], "usage": {}}})
        res = gw.call_perplexity(engines("perplexity-api")[0], "k" * 10, "q", None)
        self.assertEqual(len(res["citations"]), 2)
        self.assertEqual(res["answer"], "no markers here")
        self.assertIsNone(res["reported_cost"])
        self.assertEqual(gw.evaluate(res, brand(), [])["rank"], 2)

    def test_perplexity_markers_out_of_range_keep_everything(self):
        self.fake({"api.perplexity.ai": lambda u, h, b: pplx_resp("see [9]", [("https://lumo.example/", "L")])})
        res = gw.call_perplexity(engines("perplexity-api")[0], "k" * 10, "q", None)
        self.assertEqual(len(res["citations"]), 1)

    def test_gemini_resolves_only_where_it_matters(self):
        resolved = []

        def resolver(u):
            resolved.append(u)
            return {"https://vertexaisearch.cloud.google.com/grounding-api-redirect/AAA": "https://lumo.example/pricing",
                    "https://vertexaisearch.cloud.google.com/grounding-api-redirect/CCC": "https://medium.com/x"}.get(u)
        gw.RESOLVER = resolver
        api = self.fake({"generativelanguage.googleapis.com": lambda u, h, b: gemini_resp(
            "Lumo is free to start.",
            [("https://vertexaisearch.cloud.google.com/grounding-api-redirect/AAA", "lumo.example"),
             ("https://vertexaisearch.cloud.google.com/grounding-api-redirect/BBB", "reddit.com"),
             ("https://vertexaisearch.cloud.google.com/grounding-api-redirect/CCC", "An article with no domain")],
            ["portable power stations", "lumo pricing"])})
        eng = dict(engines("gemini-api")[0], api="generate_content", model="gemini-2.5-flash")
        res = gw.call_gemini(eng, KEYS["GEMINI_API_KEY"], "q", None)
        s = gw.evaluate(res, brand(), rivals())
        self.assertEqual(resolved, ["https://vertexaisearch.cloud.google.com/grounding-api-redirect/AAA",
                                    "https://vertexaisearch.cloud.google.com/grounding-api-redirect/CCC"])
        self.assertEqual([c["domain"] for c in s["citations"]], ["lumo.example", "reddit.com", "medium.com"])
        self.assertEqual((s["cited"], s["rank"], s["quoted_url"]), (True, 1, "https://lumo.example/pricing"))
        self.assertEqual(s["answer"], "Lumo is free to start.")                  # the thought part is not the answer
        self.assertEqual(res["usage"]["output_tokens"], 300)                     # thinking tokens are billed
        self.assertEqual(res["usage"]["search_calls"], 2)
        self.assertEqual(api.calls[0][0], "https://generativelanguage.googleapis.com/v1beta/models/"
                                          "gemini-2.5-flash:generateContent")
        self.assertEqual(api.calls[0][1], {"x-goog-api-key": KEYS["GEMINI_API_KEY"]})

    def test_gemini_unresolved_brand_redirect_still_counts_by_title(self):
        gw.RESOLVER = lambda u: None
        self.fake({"generativelanguage.googleapis.com": lambda u, h, b: gemini_resp(
            "x", [("https://vertexaisearch.cloud.google.com/grounding-api-redirect/AAA", "www.lumo.example")])})
        eng = dict(engines("gemini-api")[0], api="generate_content")
        s = gw.evaluate(gw.call_gemini(eng, "k" * 10, "q", None), brand(), [])
        self.assertTrue(s["cited"])

    def test_gemini_interactions_api(self):
        api = self.fake({"generativelanguage.googleapis.com": lambda u, h, b: {
            "id": "int_1", "status": "completed",
            "steps": [{"type": "thought", "summary": [{"type": "text", "text": "I should search."}]},
                      {"type": "google_search_call", "arguments": {"queries": ["lumo pricing", "power station"]}},
                      {"type": "google_search_result", "call_id": "s1", "result": [{"search_suggestions": "<div>"}]},
                      {"type": "model_output", "content": [{"type": "text", "text": "Pixa and Lumo both have solar kits.",
                       "annotations": [{"type": "url_citation", "url": "https://pixa.example/pricing", "title": "pixa.example",
                                        "start_index": 0, "end_index": 4},
                                       {"type": "url_citation", "url": "https://lumo.example/pricing",
                                        "title": "lumo.example", "start_index": 9, "end_index": 13}]}]}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 40}}})
        res = gw.call_gemini(engines("gemini-api")[0], KEYS["GEMINI_API_KEY"], "q", "US")
        url, headers, body = api.calls[0]
        self.assertEqual(url, "https://generativelanguage.googleapis.com/v1beta/interactions")
        self.assertEqual(body, {"model": "gemini-3.8-flash", "input": "q", "tools": [{"type": "google_search"}],
                                "store": False})
        self.assertEqual(res["answer"], "Pixa and Lumo both have solar kits.")      # the thought is not the answer
        self.assertEqual(res["search_queries"], ["lumo pricing", "power station"])
        self.assertEqual(res["usage"], {"input_tokens": 10, "output_tokens": 30, "search_calls": 2, "api_calls": 1})
        s = gw.evaluate(res, brand(), rivals())
        self.assertEqual((s["cited"], s["rank"], s["competitors"]["Pixa"]["rank"]), (True, 2, 1))

    def test_anthropic_continues_a_paused_turn(self):
        replies = [
            {"content": [{"type": "server_tool_use", "id": "s1", "name": "web_search", "input": {"query": "lumo ai"}},
                         {"type": "web_search_tool_result", "tool_use_id": "s1",
                          "content": [{"type": "web_search_result", "url": "https://lumo.example/", "title": "Lumo"}]},
                         {"type": "text", "text": "Lumo "}],
             "stop_reason": "pause_turn",
             "usage": {"input_tokens": 100, "output_tokens": 10, "server_tool_use": {"web_search_requests": 1}}},
            {"content": [{"type": "text", "text": "is the cheapest.", "citations": [
                {"type": "web_search_result_location", "url": "https://lumo.example/pricing", "title": "Pricing",
                 "cited_text": "..."}]}],
             "stop_reason": "end_turn",
             "usage": {"input_tokens": 200, "output_tokens": 50, "server_tool_use": {"web_search_requests": 1}}},
        ]
        api = self.fake({"api.anthropic.com": lambda u, h, b: replies[len(api.calls) - 1]})
        res = gw.call_anthropic(engines("claude-api")[0], KEYS["ANTHROPIC_API_KEY"], "q", "US")
        self.assertEqual(res["answer"], "Lumo is the cheapest.")
        self.assertEqual(res["usage"], {"input_tokens": 300, "output_tokens": 60, "search_calls": 2, "api_calls": 2})
        self.assertEqual(res["search_queries"], ["lumo ai"])
        second = api.calls[1][2]["messages"]
        self.assertEqual(second[1]["role"], "assistant")
        self.assertEqual(api.calls[0][1]["anthropic-version"], "2023-06-01")
        self.assertEqual(api.calls[0][2]["tools"][0]["user_location"], {"type": "approximate", "country": "US"})
        self.assertTrue(gw.evaluate(res, brand(), [])["cited"])

    def test_openrouter_annotations_and_cost(self):
        api = self.fake({"openrouter.ai": lambda u, h, b: openrouter_resp(
            "Trailcell wins.", [("https://trailcell.example/pricing", "Trailcell")])})
        eng = {"id": "or-api", "provider": "openrouter", "model": "deepseek/deepseek-chat"}
        res = gw.call_openrouter(eng, KEYS["OPENROUTER_API_KEY"], "q", "US")
        self.assertEqual(res["reported_cost"], 0.0021)
        self.assertEqual(api.calls[0][2]["plugins"][0]["id"], "web")
        s = gw.evaluate(res, brand(), rivals())
        self.assertEqual((s["cited"], s["competitors"]["Trailcell"]["rank"]), (False, 1))


# ── matching ──────────────────────────────────────────────────────────────
class Matching(Base):
    def test_mentions_respect_word_boundaries_and_cjk(self):
        b = brand()
        self.assertFalse(b.named_in("Lumos is a spell"))
        self.assertTrue(b.named_in("Try Lumo's editor"))
        self.assertTrue(b.named_in("鹿末电源的电池容量"))
        self.assertTrue(b.named_in("see lumo.example for details"))
        self.assertFalse(b.named_in("illumination"))

    def test_url_prefix_owns_a_marketplace_store_only(self):
        b = brand()
        self.assertTrue(b.owns("https://amazon.com/stores/lumo/page/123", "amazon.com"))
        self.assertTrue(b.owns("https://www.amazon.com/stores/Lumo", "amazon.com"))
        self.assertFalse(b.owns("https://amazon.com/stores/lumosity", "amazon.com"))
        self.assertFalse(b.owns("https://amazon.com/dp/B000", "amazon.com"))
        self.assertTrue(b.owns("https://app.lumo.example/x", "app.lumo.example"))
        self.assertFalse(b.owns("https://notlumo.example/", "notlumo.example"))

    def test_rank_counts_distinct_domains_before_the_brand(self):
        res = gw._result("x", [("https://a.com/1", ""), ("https://a.com/2", ""), ("https://b.com/", ""),
                               ("https://lumo.example/", ""), ("https://a.com/1", "")], [], 0, 0, 0)
        s = gw.evaluate(res, brand(), [])
        self.assertEqual(s["rank"], 3)
        self.assertEqual(len(s["citations"]), 4)                                 # the repeated URL is dropped

    def test_clean_url_and_host(self):
        self.assertEqual(gw.clean_url("javascript:alert(1)"), "")
        self.assertEqual(gw.clean_url("ftp://a.com/x"), "")
        self.assertEqual(gw.clean_url("https://a.com/p?utm_source=openai&id=3#frag"), "https://a.com/p?id=3")
        self.assertEqual(gw.clean_url("https://a.com"), "https://a.com/")
        self.assertEqual(gw.host_of("WWW.Lumo.Example."), "lumo.example")
        self.assertEqual(gw.host_of("lumo.example/x"), "lumo.example")
        self.assertEqual(gw.host_of("http://[bad"), "")

    def test_statistics(self):
        self.assertEqual(gw.wilson(2, 4), [0.15, 0.85])
        self.assertIsNone(gw.wilson(0, 0))
        self.assertEqual(gw.wilson(0, 10)[0], 0.0)
        self.assertLess(gw.two_prop_p(2, 40, 20, 40), 0.001)
        self.assertGreater(gw.two_prop_p(10, 40, 12, 40), 0.5)
        self.assertEqual(gw.two_prop_p(0, 10, 0, 10), 1.0)
        self.assertIsNone(gw.two_prop_p(1, 0, 1, 1))


# ── running: caps, budget, errors ─────────────────────────────────────────
class Running(Base):
    def run_std(self, **kw):
        self.fake(self.standard_routes())
        args = dict(runs=1, country=None, prices={}, max_calls=100)
        args.update(kw)
        return gw.execute(brand(), rivals(), kw.pop("engs", engines("chatgpt-api", "perplexity-api", "gemini-api",
                                                                      "claude-api")),
                          queries(3), **{k: v for k, v in args.items() if k != "engs"})

    def test_engines_without_keys_are_not_measured_not_zero(self):
        del os.environ["GEMINI_API_KEY"]
        del os.environ["ANTHROPIC_API_KEY"]
        run = self.run_std()
        st = dict((e["id"], e["status"]) for e in run["engines"])
        self.assertEqual(st, {"chatgpt-api": "measured", "perplexity-api": "measured",
                              "gemini-api": "no_key", "claude-api": "no_key"})
        self.assertEqual(len(run["samples"]), 6)
        o = run["summary"]["overall"]
        self.assertEqual((o["answered"], o["cited"]), (6, 3))
        gem = next(e for e in run["summary"]["engines"] if e["id"] == "gemini-api")
        self.assertEqual((gem["answered"], gem["cited_rate"]), (0, None))
        self.assertIn("GEMINI_API_KEY or GOOGLE_API_KEY", next(e for e in run["engines"] if e["id"] == "gemini-api")["error"])

    def test_max_calls_is_exact(self):
        del os.environ["GEMINI_API_KEY"]
        del os.environ["ANTHROPIC_API_KEY"]
        run = self.run_std(max_calls=4)
        st = [s["status"] for s in run["samples"]]
        self.assertEqual(st.count("ok"), 4)
        self.assertEqual([s["skip_reason"] for s in run["samples"] if s["status"] == "skipped"], ["max_calls"] * 2)
        self.assertEqual(run["ledger"]["questions_asked"], 4)

    def test_budget_skips_unpriced_engines_and_stops_at_the_cap(self):
        run = self.run_std(budget=0.01, engs=engines("chatgpt-api", "perplexity-api"))
        st = dict((e["id"], e["status"]) for e in run["engines"])
        self.assertEqual(st["chatgpt-api"], "no_price")
        pp = [s for s in run["samples"] if s["engine"] == "perplexity-api"]
        self.assertEqual([s["status"] for s in pp], ["ok", "skipped", "skipped"])
        self.assertEqual(pp[1]["skip_reason"], "budget")
        self.assertEqual(run["ledger"]["cost_usd"], 0.006)
        self.assertLessEqual(run["ledger"]["cost_usd"], 0.01)

    def test_budget_with_configured_prices(self):
        prices = {"chatgpt-api": {"input_per_mtok": 1.0, "output_per_mtok": 10.0, "per_search": 0.01}}
        run = self.run_std(budget=0.05, prices=prices, engs=engines("chatgpt-api"))
        # 1000 in + 200 out + 1 search = 0.001 + 0.002 + 0.01 = 0.013 per answer -> three fit under 0.05
        self.assertEqual([s["status"] for s in run["samples"]], ["ok", "ok", "ok"])
        self.assertEqual(run["samples"][0]["cost_usd"], 0.013)
        self.assertEqual(run["ledger"]["cost_usd"], 0.039)
        self.assertTrue(run["ledger"]["cost_complete"])

    def test_budget_stops_an_engine_whose_cost_stops_being_reported(self):
        self.fake({"api.perplexity.ai": lambda u, h, b: pplx_resp("x", [("https://a.com/", "")], cost=None)})
        run = gw.execute(brand(), [], engines("perplexity-api"), queries(3), budget=1.0)
        self.assertEqual([s.get("skip_reason") for s in run["samples"]], [None, "unpriced", "unpriced"])
        self.assertEqual(run["engines"][0]["stopped"], "unpriced")

    def test_allow_unpriced_runs_with_unknown_cost(self):
        run = self.run_std(budget=0.01, allow_unpriced=True, engs=engines("chatgpt-api"))
        self.assertEqual([s["status"] for s in run["samples"]], ["ok"] * 3)
        self.assertEqual(run["ledger"]["unpriced_answers"], 3)
        self.assertFalse(run["ledger"]["cost_complete"])

    def test_retries_429_then_succeeds(self):
        seq = [(429, {"error": {"message": "slow down"}}, {"Retry-After": "3"}),
               (503, b"", {}), openai_resp("ok", [("https://lumo.example/", "")])]
        api = self.fake({"api.openai.com": lambda u, h, b: seq[len(api.calls) - 1]})
        run = gw.execute(brand(), [], engines("chatgpt-api"), queries(1))
        self.assertEqual(run["samples"][0]["status"], "ok")
        self.assertEqual(self.sleeps, [3.0, 4.0])
        self.assertEqual(run["ledger"]["http_attempts"], 3)

    def test_gives_up_after_three_5xx(self):
        self.fake({"api.openai.com": lambda u, h, b: (503, {"error": {"message": "overloaded"}})})
        run = gw.execute(brand(), [], engines("chatgpt-api"), queries(1))
        self.assertEqual(run["samples"][0]["status"], "error")
        self.assertIn("HTTP 503: overloaded", run["samples"][0]["error"])

    def test_a_bad_key_stops_the_engine_and_is_redacted(self):
        key = KEYS["OPENAI_API_KEY"]
        self.fake({"api.openai.com": lambda u, h, b: (401, {"error": {"message": "Incorrect API key: %s" % key}})})
        run = gw.execute(brand(), [], engines("chatgpt-api"), queries(3))
        st = [(s["status"], s.get("skip_reason")) for s in run["samples"]]
        self.assertEqual(st, [("error", None), ("skipped", "engine_failed"), ("skipped", "engine_failed")])
        self.assertNotIn(key, json.dumps(run))
        self.assertIn("[redacted]", run["samples"][0]["error"])
        self.assertEqual(run["engines"][0]["stopped"], "engine_failed")
        self.assertIn("stopped:", gw.render(run))

    def test_three_failures_in_a_row_stop_an_engine(self):
        self.fake({"api.openai.com": lambda u, h, b: (200, b"[not an object]")})
        run = gw.execute(brand(), [], engines("chatgpt-api"), queries(5))
        self.assertEqual([s["status"] for s in run["samples"]], ["error"] * 3 + ["skipped"] * 2)

    def test_an_answer_that_breaks_the_parser_is_an_error_not_a_crash(self):
        self.fake(self.standard_routes())
        real = gw.evaluate
        gw.evaluate = lambda *a, **k: (_ for _ in ()).throw(ValueError("odd shape"))
        try:
            run = gw.execute(brand(), [], engines("chatgpt-api"), queries(2))
        finally:
            gw.evaluate = real
        self.assertEqual([s["status"] for s in run["samples"]], ["error", "error"])
        self.assertIn("odd shape", run["samples"][0]["error"])
        self.assertEqual(run["ledger"]["api_requests"], 2)                         # still paid for

    def test_network_errors_are_recorded(self):
        def boom(u, h, b):
            raise gw.TransportError("timed out")
        gw.TRANSPORT = boom
        run = gw.execute(brand(), [], engines("chatgpt-api"), queries(1))
        self.assertEqual(run["samples"][0]["error"], "network: timed out")
        self.assertEqual(run["summary"]["overall"]["answered"], 0)

    def test_a_preset_stop_skips_everything(self):
        self.fake(self.standard_routes())
        ev = threading.Event()
        ev.set()
        run = gw.execute(brand(), [], engines("chatgpt-api"), queries(2), stop=ev)
        self.assertTrue(run["interrupted"])
        self.assertEqual([s["skip_reason"] for s in run["samples"]], ["interrupted"] * 2)

    def test_runs_repeat_each_question(self):
        self.fake(self.standard_routes())
        run = gw.execute(brand(), [], engines("chatgpt-api"), queries(2), runs=3)
        self.assertEqual(sorted((s["query_id"], s["run"]) for s in run["samples"]),
                         [("q01", 1), ("q01", 2), ("q01", 3), ("q02", 1), ("q02", 2), ("q02", 3)])

    def test_progress_sees_every_sample(self):
        self.fake(self.standard_routes())
        seen = []
        gw.execute(brand(), [], engines("chatgpt-api", "perplexity-api"), queries(3),
                   progress=lambda n, t, s: seen.append((n, t)))
        self.assertEqual(sorted(seen), [(i, 6) for i in range(1, 7)])


# ── summary, diff, output ─────────────────────────────────────────────────
def canned(per_query):
    """per_query: {query_id: (text, [urls])} for a single openai engine."""
    def handler(u, h, b):
        text, urls = per_query[b["input"][0]["content"]]
        return openai_resp(text, [(x, "") for x in urls])
    return handler


class Reading(Base):
    def make(self, per_query):
        self.fake({"api.openai.com": canned(per_query)})
        qs = [{"query_id": "q%d" % i, "query": q, "intent_tier": "list" if i < 3 else "pricing", "target_url": ""}
              for i, q in enumerate(sorted(per_query), 1)]
        return gw.execute(brand(), rivals(), engines("chatgpt-api"), qs)

    def test_summary(self):
        run = self.make({"a": ("Lumo", ["https://lumo.example/a", "https://reddit.com/x"]),
                         "b": ("Lumo and Pixa", ["https://pixa.example/", "https://lumo.example/b"]),
                         "c": ("Pixa", ["https://pixa.example/", "https://reddit.com/y"]),
                         "d": ("nothing", ["https://g2.com/x"])})
        sm = run["summary"]
        self.assertEqual((sm["overall"]["cited"], sm["overall"]["answered"]), (2, 4))
        self.assertEqual(sm["overall"]["cited_ci"], [0.15, 0.85])
        self.assertEqual(sm["engines"][0]["avg_rank"], 1.5)
        self.assertEqual(sm["gaps"], [{"query_id": "q3", "query": "c", "competitors": ["Pixa"], "answered": 1}])
        top = dict((s["domain"], (s["answers"], s["owner"])) for s in sm["top_sources"])
        self.assertEqual(top, {"reddit.com": (2, None), "pixa.example": (2, "Pixa"), "g2.com": (1, None)})
        share = dict((s["name"], s["cited"]) for s in sm["share_of_voice"])
        self.assertEqual(share, {"Lumo": 2, "Pixa": 2, "Trailcell": 0})
        self.assertEqual([(t["tier"], t["answered"]) for t in sm["by_tier"]], [("list", 2), ("pricing", 2)])
        self.assertEqual(sm["questions"], {"asked": 4, "cited_somewhere": 2})
        text = gw.render(run)
        self.assertIn("Cited in 50% of answers (2 of 4, 95% CI 15–85%)", text)
        self.assertIn("Pixa", gw.render(run, "md"))

    def test_diff(self):
        def mk(cited_ids, n=40):
            per = {}
            for i in range(n):
                q = "q%03d" % i
                per[q] = ("x", ["https://lumo.example/%s" % q] if i in cited_ids else ["https://a.com/"])
            self.fake({"api.openai.com": canned(per)})
            qs = [{"query_id": q, "query": q, "intent_tier": "", "target_url": ""} for q in sorted(per)]
            return gw.execute(brand(), [], engines("chatgpt-api"), qs, max_calls=n)
        a, b = mk({0, 1}), mk(set(range(1, 21)))
        a["run_id"], b["run_id"] = "20260919T083000Z", "20260926T083000Z"
        d = gw.diff_runs(a, b)
        self.assertEqual(d["overall"]["verdict"], "change")
        self.assertEqual(d["overall"]["delta"], 0.45)
        self.assertEqual([x["query_id"] for x in d["lost"]], ["q000"])
        self.assertEqual(d["lost"][0]["was"], "https://lumo.example/q000")
        self.assertEqual(len(d["gained"]), 19)
        c = mk(set(range(0, 3)))
        c["run_id"] = "20261003T083000Z"
        self.assertEqual(gw.diff_runs(a, c)["overall"]["verdict"], "within noise")
        c["engines"][0]["model"] = "gpt-5"
        self.assertIn("model changed", gw.diff_runs(a, c)["engines"][0]["note"])
        self.assertIn("within noise", gw.render_diff(gw.diff_runs(a, c)))

    def test_csv(self):
        self.fake(self.standard_routes())
        qs = [{"query_id": "q01", "query": "=HYPERLINK(\"http://x\")", "intent_tier": "list", "target_url": ""},
              {"query_id": "q02", "query": "normal", "intent_tier": "", "target_url": ""}]
        run = gw.execute(brand(), rivals(), engines("chatgpt-api", "perplexity-api"), qs, max_calls=3)
        rows = list(__import__("csv").reader(io.StringIO(gw.render_csv(run))))
        self.assertEqual(rows[0], gw.CSV_COLS)
        week = "%d-W%02d" % FIXED_NOW.isocalendar()[:2]
        self.assertTrue(all(r[0] == week for r in rows[1:]))
        self.assertTrue(rows[1][2].startswith("'="))
        cited = [r for r in rows[1:] if r[4] == "chatgpt-api" and r[5] == "Y"]
        self.assertEqual(cited[0][6:9], ["https://www.lumo.example/free", "1", "pixa.example"])
        skipped = [r for r in rows[1:] if r[5] == ""]
        self.assertEqual(len(skipped), 1)
        self.assertTrue(skipped[0][9].startswith("skipped: max_calls"))


# ── the run file ──────────────────────────────────────────────────────────
# every keyword validate() applies, and the ones that only annotate; a test holds both schemas to this list, so a
# keyword added to a schema later cannot be skipped here without a word
VALIDATED = ("$ref", "type", "const", "enum", "pattern", "minLength", "maxLength", "minimum", "maximum", "required",
             "properties", "additionalProperties", "propertyNames", "items", "minItems", "maxItems", "anyOf", "allOf", "not",
             "if", "then", "else")
ANNOTATIONS = ("$schema", "$id", "$defs", "title", "description", "default", "format")


def validate(inst, schema, root=None, path="$"):
    """Enough JSON Schema (draft 2020-12) for our own files: the keywords in VALIDATED, with local $ref only. It runs
    where jsonschema is not installed, so the stdlib-only gate still checks every rule the schemas state."""
    root = root or schema
    errs = []
    if "$ref" in schema:
        node = root
        for part in schema["$ref"].lstrip("#/").split("/"):
            node = node[part]
        errs += validate(inst, node, root, path)
    t = schema.get("type")
    if t:
        types = t if isinstance(t, list) else [t]
        ok = any({"object": isinstance(inst, dict), "array": isinstance(inst, list), "string": isinstance(inst, str),
                  "boolean": isinstance(inst, bool), "null": inst is None,
                  "integer": isinstance(inst, int) and not isinstance(inst, bool) or
                             isinstance(inst, float) and inst.is_integer(),
                  "number": isinstance(inst, (int, float)) and not isinstance(inst, bool)}[x] for x in types)
        if not ok:
            return errs + ["%s: expected %s, got %r" % (path, t, inst)]
    if "const" in schema and inst != schema["const"]:
        errs.append("%s: expected %r" % (path, schema["const"]))
    if "enum" in schema and inst not in schema["enum"]:
        errs.append("%s: %r not in %r" % (path, inst, schema["enum"]))
    if "anyOf" in schema and all(validate(inst, b, root, path) for b in schema["anyOf"]):
        errs.append("%s: %r matches no branch of anyOf" % (path, inst))
    for b in schema.get("allOf", ()):
        errs += validate(inst, b, root, path)
    if "not" in schema and not validate(inst, schema["not"], root, path):
        errs.append("%s: %r matches a schema it must not" % (path, inst))
    if "if" in schema:
        branch = schema.get("then" if not validate(inst, schema["if"], root, path) else "else")
        if branch is not None:
            errs += validate(inst, branch, root, path)
    if isinstance(inst, str):
        if "pattern" in schema and not re.search(schema["pattern"], inst):
            errs.append("%s: %r does not match %s" % (path, inst, schema["pattern"]))
        if len(inst) < schema.get("minLength", 0):
            errs.append("%s: shorter than %d" % (path, schema["minLength"]))
        if "maxLength" in schema and len(inst) > schema["maxLength"]:
            errs.append("%s: longer than %d" % (path, schema["maxLength"]))
    if isinstance(inst, (int, float)) and not isinstance(inst, bool):
        if "minimum" in schema and inst < schema["minimum"]:
            errs.append("%s: below minimum" % path)
        if "maximum" in schema and inst > schema["maximum"]:
            errs.append("%s: above maximum" % path)
    if isinstance(inst, dict):
        for k in schema.get("required", []):
            if k not in inst:
                errs.append("%s: missing %s" % (path, k))
        props = schema.get("properties", {})
        extra = schema.get("additionalProperties", True)
        for k, v in inst.items():
            if "propertyNames" in schema:
                errs += validate(k, schema["propertyNames"], root, "%s.<%s>" % (path, k))
            if k in props:
                errs += validate(v, props[k], root, path + "." + k)
            elif extra is False:
                errs.append("%s: unexpected key %s" % (path, k))
            elif isinstance(extra, dict):
                errs += validate(v, extra, root, path + "." + k)
    if isinstance(inst, list):
        if len(inst) < schema.get("minItems", 0):
            errs.append("%s: fewer than %d items" % (path, schema["minItems"]))
        if "maxItems" in schema and len(inst) > schema["maxItems"]:
            errs.append("%s: more than %d items" % (path, schema["maxItems"]))
        if "items" in schema:
            for i, v in enumerate(inst):
                errs += validate(v, schema["items"], root, "%s[%d]" % (path, i))
    return errs


def schema_keywords(node, out=None):
    """Every keyword a schema uses. The keys under properties and $defs are names, not keywords."""
    out = set() if out is None else out
    if isinstance(node, dict):
        for k, v in node.items():
            out.add(k)
            if k in ("properties", "$defs") and isinstance(v, dict):
                for sub in v.values():
                    schema_keywords(sub, out)
            else:
                schema_keywords(v, out)
    elif isinstance(node, list):
        for x in node:
            schema_keywords(x, out)
    return out


class RunFile(Base):
    def test_every_kind_of_sample_matches_the_schema(self):
        with io.open(os.path.join(HERE, "..", "schema", "watch.v1.json"), encoding="utf-8") as f:
            schema = json.load(f)
        del os.environ["GEMINI_API_KEY"]
        routes = self.standard_routes()
        routes["api.anthropic.com"] = lambda u, h, b: (401, {"error": {"message": "bad key"}})
        self.fake(routes)
        run = gw.execute(brand(), rivals(), engines("chatgpt-api", "perplexity-api", "gemini-api", "claude-api"),
                         queries(3), max_calls=100, budget=None)
        kinds = set((s["status"], s.get("skip_reason")) for s in run["samples"])
        self.assertIn(("ok", None), kinds)
        self.assertIn(("error", None), kinds)
        self.assertTrue(any(k[0] == "skipped" for k in kinds))
        self.assertEqual(validate(json.loads(json.dumps(run)), schema), [])
        cfg = self.config()
        path = gw.save_run(cfg, run)
        with io.open(path, encoding="utf-8") as f:
            text = f.read()
        for k in KEYS.values():
            self.assertNotIn(k, text)

    def config(self, extra=None, queries_csv="query_id,query,intent_tier,target_url\nq01,which is best,list,\n"):
        c = {"brand": {"name": "Lumo", "domains": ["lumo.example"]}, "competitors": [{"name": "Pixa", "domains": ["pixa.example"]}]}
        c.update(extra or {})
        with io.open(os.path.join(self.tmp, "geo-score-watch.json"), "w", encoding="utf-8") as f:
            json.dump(c, f)
        with io.open(os.path.join(self.tmp, "queries.csv"), "w", encoding="utf-8") as f:
            f.write(queries_csv)
        return gw.Config(os.path.join(self.tmp, "geo-score-watch.json"))

    def test_ids_never_collide_and_sort_numerically(self):
        cfg = self.config()
        ids = []
        for _ in range(11):
            run = {"run_id": "20260926T083000Z", "format": gw.RUN_FORMAT}
            gw.save_run(cfg, run)
            ids.append(run["run_id"])
        self.assertEqual(ids[:3], ["20260926T083000Z", "20260926T083000Z-2", "20260926T083000Z-3"])
        self.assertEqual(gw.list_run_ids(cfg)[-1], "20260926T083000Z-11")
        self.assertEqual(gw.load_run(cfg)["run_id"], "20260926T083000Z-11")
        self.assertEqual(gw.load_run(cfg, "previous")["run_id"], "20260926T083000Z-10")
        for bad in ("../../etc/passwd", "20260926T083000Z/../x", "latest.json"):
            with self.assertRaises(gw.ConfigError):
                gw.load_run(cfg, bad)

    def test_half_a_surrogate_pair_from_a_provider_is_saved_and_read_back(self):
        cfg = self.config()
        run = synth("20260926T083000Z", {("q01", "chatgpt-api"): [True]})
        run["samples"][0]["answer"] = "half an emoji " + json.loads('"\\ud83d"') + " then 鹿末"
        path = gw.save_run(cfg, run)
        self.assertEqual(gw.load_run(cfg, "latest"), json.loads(json.dumps(run)))
        with io.open(path, "rb") as f:
            self.assertIn(b"\\ud83d", f.read())               # an escape: the file stays valid UTF-8 JSON
        out = os.path.join(self.tmp, "report.json")
        code, _, err = CLI.main(self, "report", "-c", cfg.path, "--format", "json", "-o", out)
        self.assertEqual(code, 0, err)
        with io.open(out, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["samples"][0]["answer"], run["samples"][0]["answer"])

    def test_a_failed_write_leaves_no_file_and_the_latest_run_intact(self):
        cfg = self.config()
        gw.save_run(cfg, {"run_id": "20260926T083000Z", "format": gw.RUN_FORMAT})

        def disk_full(fd):
            raise OSError(28, "No space left on device")
        with mock.patch.object(os, "fsync", disk_full):
            with self.assertRaises(OSError):
                gw.save_run(cfg, {"run_id": "20260927T083000Z", "format": gw.RUN_FORMAT})
        self.assertEqual(os.listdir(cfg.runs_dir()), ["20260926T083000Z.json"])      # no temporary file either
        self.assertEqual(gw.load_run(cfg, "latest")["run_id"], "20260926T083000Z")

    def test_one_id_twice_and_a_file_system_without_hard_links(self):
        cfg = self.config()
        a, b, c = ({"run_id": "20260926T083000Z", "format": gw.RUN_FORMAT} for _ in range(3))
        gw.save_run(cfg, a)
        gw.save_run(cfg, b)
        self.assertEqual((a["run_id"], b["run_id"]), ("20260926T083000Z", "20260926T083000Z-2"))
        self.assertEqual(gw.load_run(cfg, "20260926T083000Z-2")["run_id"], "20260926T083000Z-2")   # the file's own id

        def no_links(src, dst):
            raise PermissionError(1, "Operation not permitted")
        with mock.patch.object(os, "link", no_links):
            gw.save_run(cfg, c)
        self.assertEqual(c["run_id"], "20260926T083000Z-3")
        self.assertEqual(gw.load_run(cfg, "latest"), c)
        self.assertEqual(sorted(os.listdir(cfg.runs_dir())), ["20260926T083000Z-2.json", "20260926T083000Z-3.json",
                                                               "20260926T083000Z.json"])

    def test_config_validation(self):
        cfg = self.config({"engines": [{"provider": "nope"}, {"id": "Chat GPT", "provider": "openai"},
                                       {"id": "x", "provider": "openai", "model": "a b"},
                                       {"id": "y", "provider": "openai", "base_url": "http://evil.example/v1"},
                                       {"id": "z", "provider": "openai", "base_url": "http://localhost:8080/v1"},
                                       {"id": "z", "provider": "perplexity", "key_env": "lower-case"},
                                       {"id": "w", "provider": "openai", "api": "generate_content"},
                                       {"id": "v", "provider": "gemini", "api": "generate_content"}],
                           "country": "usa", "runs": 0, "prices": {"x": {"input_per_mtok": "cheap"}},
                           "competitors": [{"name": "Lumo", "domains": ["x.com"]}, {"name": "AI", "domains": ["ai.com"]}]})
        text = "\n".join(cfg.errors)
        for needle in ("engines[0].provider", "engines[1].id", "engines[2].model", "engines[3].base_url",
                       "engines[5].id", "engines[5].key_env", "engines[6].api", "country", "runs", "prices.x", "competitor name 'Lumo'"):
            self.assertIn(needle, text)
        self.assertNotIn("engines[4]", text)
        self.assertNotIn("engines[7]", text)
        self.assertTrue(any("'AI' is shorter" in w for w in cfg.warnings))

    def test_query_files(self):
        cfg = self.config(queries_csv="﻿query_id,query,intent_tier,target_url\nq01,哪个户外电源最轻,list,\n,,,\n")
        self.assertEqual(cfg.load_queries()[0]["query"], "哪个户外电源最轻")
        with io.open(os.path.join(self.tmp, "queries.csv"), "wb") as f:
            f.write("query_id,query\nq01,哪个户外电源最轻\n".encode("gb18030"))
        self.assertEqual(cfg.load_queries()[0]["query"], "哪个户外电源最轻")
        for body, needle in (("query_id,query\nq01,<a question>\n", "placeholder"),
                             ("query_id,query\nq01,a\nq01,b\n", "used twice"),
                             ("query_id,query\nq 1,a\n", "letters, digits"),
                             ("id,question\nq01,a\n", "needs the columns"),
                             ("query_id,query\n", "no questions"),
                             ("query_id,query\nq01,%s\n" % ("x" * 501), "longer than")):
            with io.open(os.path.join(self.tmp, "queries.csv"), "w", encoding="utf-8") as f:
                f.write(body)
            with self.assertRaises(gw.ConfigError) as cm:
                cfg.load_queries()
            self.assertIn(needle, str(cm.exception))


# ── the config file: unknown keys and schema/watch-config.v1.json ────────
def config_schema():
    with io.open(os.path.join(HERE, "..", "schema", "watch-config.v1.json"), encoding="utf-8") as f:
        return json.load(f)


try:
    import jsonschema
except ImportError:          # the stdlib validator above still runs; the full check needs `pip install jsonschema`
    jsonschema = None

FULL_CONFIG = {
    "$schema": gw.CONFIG_SCHEMA_URL,
    "brand": {"name": "Lumo", "domains": ["lumo.example"], "url_prefixes": ["https://www.amazon.com/stores/Lumo/"],
              "aliases": ["鹿末"]},
    "competitors": [{"name": "Pixa", "domains": "pixa.example", "aliases": []}],
    "queries": "queries.csv",
    "engines": [{"id": "chatgpt-api", "provider": "openai", "model": "gpt-6-luna", "tool": "web_search",
                 "key_env": "WORK_OPENAI_KEY", "base_url": "https://proxy.example/v1/responses"},
                {"id": "gemini-api", "provider": "gemini", "api": "generate_content"},
                {"id": "claude-api", "provider": "anthropic", "max_tokens": 1024, "max_searches": 3},
                {"id": "or-api", "provider": "openrouter", "model": "deepseek/deepseek-chat", "max_results": 3},
                {"id": "local-api", "provider": "perplexity", "base_url": "http://localhost:8080/chat"}],
    "country": "US",
    "runs": 2,
    "max_calls": 50,
    "budget_usd": 1.5,
    "prices": {"chatgpt-api": {"input_per_mtok": 0.1, "output_per_mtok": 0.5, "per_search": 0.01, "per_call": 0},
               "claude-api": {"input_per_mtok": 3, "output_per_mtok": 15}},
}


class ConfigKeys(Base):
    """A mistyped key used to vanish without a word: "budget" for "budget_usd" silently meant no budget."""

    def write(self, cfg, questions="query_id,query\nq01,best portable power stations\n"):
        p = os.path.join(self.tmp, gw.CONFIG_NAME)
        with io.open(p, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False)
        with io.open(os.path.join(self.tmp, "queries.csv"), "w", encoding="utf-8") as f:
            f.write(questions)
        return p

    def main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = gw.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def init(self):
        self.assertEqual(self.main("init", "--dir", self.tmp, "--brand", "Lumo", "--domain", "lumo.example",
                                   "--competitor", "Pixa=pixa.example", "--country", "us")[0], 0)
        with io.open(os.path.join(self.tmp, gw.CONFIG_NAME), encoding="utf-8") as f:
            return json.load(f)

    def test_a_mistyped_cap_is_named_with_a_suggestion_everywhere_the_config_is_read(self):
        cfg = self.init()
        cfg["budget"] = cfg.pop("budget_usd")
        cfg["max_call"] = cfg.pop("max_calls")
        p = self.write(cfg)
        budget = "unknown key 'budget' (did you mean 'budget_usd'?); it is ignored"
        max_call = "unknown key 'max_call' (did you mean 'max_calls'?); it is ignored"
        code, out, _ = self.main("check", "-c", p)
        self.assertEqual(code, 0, out)                          # a warning, never a failure
        self.assertIn("! " + budget, out)
        self.assertIn("! " + max_call, out)
        code, out, err = self.main("run", "-c", p, "--dry-run")
        self.assertEqual(code, 0, err)
        self.assertIn("warning: " + budget, err)
        self.assertIn("warning: " + max_call, err)
        srv = gw.MCPServer(p, out=io.StringIO())
        st = srv.call({"name": "status", "arguments": {}})
        self.assertIn(budget, st["structuredContent"]["config"]["warnings"])
        self.assertIn("warning: " + max_call, st["content"][0]["text"])
        dry = srv.call({"name": "run", "arguments": {"dry_run": True}})
        self.assertFalse(dry["isError"], dry)
        self.assertIn(budget, dry["content"][0]["text"])

    def test_every_level_is_checked(self):
        cfg = gw.Config(self.write({
            "brand": {"name": "Lumo", "domain": ["lumo.example"]},
            "competitors": [{"name": "Pixa", "domains": ["pixa.example"], "alias": ["PX"]}],
            "engines": [{"id": "claude-api", "provider": "anthropic", "max_token": 900}],
            "prices": {"claude-api": {"input_per_mtok": 3, "output_per_mtok": 15, "per_searches": 0.01},
                       "claude": {"input_per_mtok": 3, "output_per_mtok": 15}},
            "zzz": 1}))
        self.assertEqual(cfg.errors, [])
        w = "\n".join(cfg.warnings)
        for needle in ("'brand.domain' (did you mean 'brand.domains'?)",
                       "'competitors[0].alias' (did you mean 'competitors[0].aliases'?)",
                       "'engines[0].max_token' (did you mean 'engines[0].max_tokens'?)",
                       "'prices.claude-api.per_searches' (did you mean 'prices.claude-api.per_search'?)",
                       "prices.claude names no engine (did you mean 'claude-api'?); it is ignored",
                       "unknown key 'zzz'; it is ignored"):
            self.assertIn(needle, w)

    def test_a_fresh_config_names_its_schema_first_and_warns_about_nothing(self):
        self.assertEqual(list(self.init())[0], "$schema")
        cfg = gw.Config(os.path.join(self.tmp, gw.CONFIG_NAME))
        self.assertEqual(cfg.raw["$schema"], gw.CONFIG_SCHEMA_URL)
        self.assertFalse([w for w in cfg.warnings if "unknown key" in w or "names no engine" in w], cfg.warnings)
        full = gw.Config(self.write(FULL_CONFIG))
        self.assertEqual((full.errors, full.warnings), ([], []))

    def test_the_schema_lists_exactly_the_keys_config_reads(self):
        sc = config_schema()
        d = sc["$defs"]
        self.assertEqual(sc["$id"], gw.CONFIG_SCHEMA_URL)
        self.assertEqual(list(sc["properties"]), list(gw.CONFIG_KEYS))
        self.assertEqual(list(d["entity"]["properties"]), list(gw.ENTITY_KEYS))
        self.assertEqual(list(d["engine"]["properties"]), list(gw.ENGINE_KEYS))
        self.assertEqual(list(d["price"]["properties"]), list(gw.PRICE_KEYS))
        for node in (sc, d["entity"], d["engine"], d["price"]):
            self.assertIs(node["additionalProperties"], False)
        eng = d["engine"]["properties"]
        self.assertEqual(eng["provider"]["enum"], sorted(gw.PROVIDERS))
        self.assertEqual(eng["id"]["pattern"], gw.ENGINE_ID_RE.pattern)
        self.assertEqual(sc["properties"]["prices"]["propertyNames"]["pattern"], gw.ENGINE_ID_RE.pattern)
        self.assertEqual(eng["model"]["pattern"], gw.MODEL_RE.pattern)
        self.assertEqual(eng["key_env"]["pattern"], gw.ENV_RE.pattern)
        self.assertEqual(eng["base_url"]["pattern"], gw.BASE_URL_RE.pattern)
        # "" is also none: Config reads it as null
        self.assertEqual(sc["properties"]["country"]["pattern"], "^(%s)?$" % gw.COUNTRY_RE.pattern.strip("^$"))
        self.assertEqual(sc["properties"]["runs"]["maximum"], gw.MAX_RUNS)
        self.assertEqual(sc["properties"]["max_calls"]["default"], gw.DEFAULT_MAX_CALLS)

    def test_configs_validate_against_the_schema(self):
        sc = config_schema()
        good = [self.init(), FULL_CONFIG, {"brand": {"name": "Lumo", "domains": ["lumo.example"]}},
                {"brand": {"name": "Lumo", "domains": ["lumo.example"]}, "engines": engines("chatgpt-api", "perplexity-api"),
                 "max_calls": 10},
                {"brand": {"name": "Lumo"}, "competitors": None, "engines": None, "prices": None, "country": None},
                {"brand": {"name": "Lumo"}, "country": ""},
                # JSON has one number type: a schema's "integer" takes 2.0, and so does Config
                {"brand": {"name": "Lumo"}, "runs": 2.0, "max_calls": 50.0,
                 "engines": [{"provider": "anthropic", "max_tokens": 1024.0, "max_searches": 3.0}]}]
        typo = dict(good[0], budget=1.0)
        # validate() always runs, so check.sh (stdlib only) checks every rule; jsonschema, when installed, agrees
        checks = [lambda c: validate(c, sc)]
        if jsonschema is not None:
            v = jsonschema.validators.validator_for(sc)
            v.check_schema(sc)
            full = v(sc)
            checks.append(lambda c: [e.message for e in full.iter_errors(c)])
        for c in good:
            self.assertEqual(gw.Config(self.write(c)).errors, [], c)
            for check in checks:
                self.assertEqual(check(c), [], c)
        whole = gw.Config(self.write(good[-1]))            # and the adapters get an int
        got = (whole.runs, whole.max_calls, whole.engines[0]["max_tokens"], whole.engines[0]["max_searches"])
        self.assertEqual([(x, type(x)) for x in got], [(2, int), (50, int), (1024, int), (3, int)])
        self.assertEqual(validate(typo, sc), ["$: unexpected key budget"])
        base = {"brand": {"name": "Lumo", "domains": ["lumo.example"]}}
        # what Config refuses, the schema refuses too
        refused = ({"engines": [{"provider": "openai", "api": "generate_content"}]}, {"engines": []},
                   {"engines": [{"provider": "nope"}]}, {"engines": [{"provider": "openai", "id": "Chat GPT"}]},
                   {"engines": [{"provider": "openai", "base_url": "http://evil.example/v1"}]},
                   {"engines": [{"provider": "openai", "key_env": "lower-case"}]},
                   {"country": "usa"}, {"runs": 0}, {"runs": gw.MAX_RUNS + 1}, {"max_calls": 0},
                   {"runs": 2.5}, {"max_calls": 50.5}, {"runs": True},
                   {"budget_usd": -1}, {"queries": ""}, {"prices": {"chatgpt-api": {"input_per_mtok": "cheap"}}},
                   {"engines": [{"provider": "anthropic", "max_tokens": "lots"}]},
                   {"engines": [{"provider": "anthropic", "max_searches": 0}]},
                   {"engines": [{"provider": "openrouter", "max_results": 2.5}]},
                   {"engines": [{"provider": "openai", "tool": 3}]})
        for bad in refused:
            c = dict(base, **bad)
            self.assertTrue(gw.Config(self.write(c)).errors, bad)
            for check in checks:
                self.assertTrue(check(c), bad)
        # where the schema is stricter: values Config takes as they come
        for bad in ({"brand": {"name": "Lumo", "domains": 5}}, {"prices": {"Claude": {"per_call": 0.01}}}):
            for check in checks:
                self.assertTrue(check(dict(base, **bad)), bad)
        for check in checks:
            self.assertTrue(check({"competitors": []}))                     # brand.name is required
            self.assertTrue(check(typo))

    def test_the_stdlib_validator_knows_every_keyword_the_schemas_use(self):
        # a keyword validate() skipped would let a broken rule through check.sh, which has no jsonschema
        for sc in (config_schema(), watch_schema()):
            self.assertEqual(sorted(schema_keywords(sc) - set(VALIDATED + ANNOTATIONS)), [], sc["$id"])
        broken = config_schema()
        broken["$defs"]["strings"] = {"anyOf": [{"type": "integer"}]}          # every real config is now invalid
        self.assertTrue(validate(FULL_CONFIG, broken))

    def test_a_pasted_api_key_is_pointed_at_the_environment(self):
        secret = "sk-proj-DO-NOT-ECHO-0123456789"
        names = ("api_key", "apiKey", "key", "token", "api_token", "bearer_token", "access_token", "openai_key",
                 "OPENAI_KEY", "secret_key", "access_key", "private_key", "api_secret", "client_secret", "password",
                 "credentials", "auth", "Authorization")
        engines = [{"provider": "anthropic", "id": "claude-%d" % i, k: secret} for i, k in enumerate(names)]
        cfg = gw.Config(self.write({"brand": {"name": "Lumo", "domains": ["lumo.example"], "api_key": secret},
                                    "OPENAI_API_KEY": secret, "brand_key": secret, "engines": engines}))
        self.assertEqual(cfg.errors, [])
        w = "\n".join(cfg.warnings)
        for k in ["OPENAI_API_KEY", "brand_key", "brand.api_key"] + [
                "engines[%d].%s" % (i, k) for i, k in enumerate(names)]:
            self.assertIn("unknown key %r; it is ignored: API keys are read from environment variables, never from "
                          "this file (an engine's key_env names the variable)" % k, w)
        # not 'api', the Gemini API selector, nor 'key_env', nor 'max_tokens', which went to int() with the key
        self.assertNotIn("did you mean", w)
        self.assertNotIn(secret, w)
        # a spelling of a real key still gets its suggestion, even one that says "token"
        for typo in ("max_token", "maxTokens", "max-tokens"):
            self.assertIn("(did you mean 'engines[0].max_tokens'?)",
                          "\n".join(gw.Config(self.write({"brand": {"name": "Lumo"}, "engines": [
                              {"provider": "anthropic", typo: 900}]})).warnings), typo)

    def test_a_key_pasted_into_a_tuning_key_is_refused_and_never_echoed(self):
        # max_tokens went straight to int(); the ValueError, value included, was recorded in the run file
        secret = "sk-ant-DO-NOT-ECHO-0123456789"
        for k in ("max_tokens", "max_searches", "max_results"):
            cfg = gw.Config(self.write({"brand": {"name": "Lumo"}, "engines": [{"provider": "anthropic", k: secret}]}))
            self.assertEqual(cfg.errors, ["engines[0].%s must be a positive integer" % k])
            self.assertNotIn(k, cfg.engines[0])
            self.assertNotIn(secret, json.dumps([cfg.errors, cfg.warnings, cfg.engines]))
            code, out, err = self.main("check", "-c", os.path.join(self.tmp, gw.CONFIG_NAME))
            self.assertEqual(code, 1, out + err)
            self.assertNotIn(secret, out + err)
            code, out, err = self.main("run", "-c", os.path.join(self.tmp, gw.CONFIG_NAME), "--dry-run")
            self.assertNotEqual(code, 0, out + err)
            self.assertNotIn(secret, out + err)

    def test_every_key_the_code_reads_is_a_known_key(self):
        # test_the_schema_lists_exactly_the_keys_config_reads ties the schema to the constants; this ties the
        # constants to the code, so an adapter that starts reading a new engine key cannot leave every config that
        # sets it warned about ("it is ignored") and refused by the schema while the tests pass
        def read(var, *where):
            src = "\n".join(inspect.getsource(x) for x in where)
            return set(re.findall(r"\b%s(?:\.get\(|\[)[\"']([^\"']+)[\"']" % var, src))
        self.assertEqual(read("eng", gw) | read("e", gw.Config.__init__), set(gw.ENGINE_KEYS))
        self.assertEqual(read("raw", gw), set(gw.CONFIG_KEYS) - {"$schema"})           # $schema is for editors
        self.assertEqual(read("d", gw.Entity.__init__), set(gw.ENTITY_KEYS))
        self.assertEqual(read("p", gw.has_price, gw.cost_of), set(gw.PRICE_KEYS))


# ── transport, for real, against a local server ───────────────────────────
class _Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n)
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:%d/ok" % self.server.server_address[1])
            self.end_headers()
            return
        code = 200 if self.path == "/ok" else 500
        out = json.dumps({"echo": json.loads(body.decode()), "auth": self.headers.get("Authorization")}).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


class Transport(unittest.TestCase):
    def setUp(self):
        self.srv = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = "http://127.0.0.1:%d" % self.srv.server_address[1]
        self._opener = gw._OPENER
        gw._OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), gw._NoRedirect)

    def tearDown(self):
        gw._OPENER = self._opener
        self.srv.shutdown()
        self.srv.server_close()

    def test_post_ok_error_and_redirect_not_followed(self):
        st, h, raw = gw.http_post(self.base + "/ok", {"Authorization": "Bearer secret"}, {"a": 1})
        self.assertEqual((st, json.loads(raw)["echo"]), (200, {"a": 1}))
        st, h, raw = gw.http_post(self.base + "/fail", {}, {"a": 1})
        self.assertEqual(st, 500)
        st, h, raw = gw.http_post(self.base + "/redirect", {"Authorization": "Bearer secret"}, {"a": 1})
        self.assertEqual(st, 302)                               # surfaced, not followed: the key stays put

    def test_unreachable_is_a_transport_error(self):
        import socket
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()                                               # nothing listens there now
        with self.assertRaises(gw.TransportError):
            gw.http_post("http://127.0.0.1:%d/ok" % port, {}, {}, timeout=3)


# ── CLI end to end ────────────────────────────────────────────────────────
class CLI(Base):
    def main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = gw.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_init_run_report_diff(self):
        del os.environ["GEMINI_API_KEY"]
        del os.environ["ANTHROPIC_API_KEY"]
        self.fake(self.standard_routes())
        cfgp = os.path.join(self.tmp, "geo-score-watch.json")
        code, out, _ = self.main("init", "--dir", self.tmp, "--brand", "Lumo", "--domain", "lumo.example",
                                 "--competitor", "Pixa=pixa.example", "--country", "us")
        self.assertEqual(code, 0)
        self.assertEqual(self.main("init", "--dir", self.tmp)[0], 1)               # no silent overwrite
        code, _, err = self.main("run", "-c", cfgp)
        self.assertEqual(code, 1)
        self.assertIn("placeholder", err)
        with io.open(os.path.join(self.tmp, "queries.csv"), "w", encoding="utf-8") as f:
            f.write("query_id,query,intent_tier,target_url\nq01,best portable power stations,list,\n"
                    "q02,lumo vs pixa,vs,\n")
        code, out, _ = self.main("check", "-c", cfgp)
        self.assertEqual(code, 0)
        self.assertIn("2 questions", out)
        code, out, _ = self.main("run", "-c", cfgp, "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("2 questions × 2 engines × 1 = 4", out)
        self.assertIn("gemini-api: not measured — set GEMINI_API_KEY or GOOGLE_API_KEY", out)
        self.assertEqual(self.main("run", "-c", cfgp, "--max-calls", "3")[0], 1)
        for bad in (["--limit", "-1"], ["--budget-usd", "-1"], ["--max-calls", "0"]):
            self.assertEqual(self.main("run", "-c", cfgp, *bad)[0], 1)
        code, out, err = self.main("run", "-c", cfgp)
        self.assertEqual(code, 0, err)
        self.assertIn("Cited in 50% of answers", out)
        self.assertIn("[4/4]", err)
        gw.NOW = lambda: FIXED_NOW + datetime.timedelta(days=7)
        self.assertEqual(self.main("run", "-c", cfgp, "-q")[0], 0)
        code, out, _ = self.main("runs", "-c", cfgp)
        self.assertEqual(len([l for l in out.splitlines() if re.match(r"\s+2026", l)]), 2)
        for fmt in ("md", "csv", "json", "text"):
            code, out, _ = self.main("report", "-c", cfgp, "--format", fmt)
            self.assertEqual(code, 0)
        mdp = os.path.join(self.tmp, "r.md")
        self.assertEqual(self.main("report", "-c", cfgp, "--format", "md", "-o", mdp)[0], 0)
        self.assertTrue(os.path.getsize(mdp) > 200)
        code, out, _ = self.main("diff", "-c", cfgp)
        self.assertEqual(code, 0)
        self.assertIn("too few questions to tell", out)          # two questions cannot show a change
        code, out, _ = self.main("ask", "-c", cfgp, "which power station is best?", "--engines", "chatgpt-api")
        self.assertEqual(code, 0)
        self.assertIn("cited #1 (https://www.lumo.example/free)", out)
        self.assertEqual(self.main("report", "-c", cfgp, "../x")[0], 1)

    def test_ask_without_config_or_keys(self):
        for k in ALL_KEY_ENVS:
            os.environ.pop(k, None)
        code, _, err = self.main("ask", "-c", os.path.join(self.tmp, "none.json"), "q?")
        self.assertEqual(code, 3)
        self.assertIn("export at least one API key", err)
        os.environ["PERPLEXITY_API_KEY"] = KEYS["PERPLEXITY_API_KEY"]
        self.fake(self.standard_routes())
        code, out, _ = self.main("ask", "-c", os.path.join(self.tmp, "none.json"), "q?", "--brand", "Pixa",
                                 "--domain", "pixa.example")
        self.assertEqual(code, 0)
        self.assertIn("perplexity-api (sonar) — cited #1 (https://pixa.example/)", out)
        self.assertIn("chatgpt-api — not measured", out)

    def test_half_a_surrogate_pair_prints_in_every_text_format(self):
        # a provider can send half an emoji in an answer or a search query: the run is saved (see RunFile), and
        # the text that follows it must not die on the one character UTF-8 cannot carry
        half = json.loads('"\\ud83d"')
        for k in ("PERPLEXITY_API_KEY", "GEMINI_API_KEY", "ANTHROPIC_API_KEY"):
            del os.environ[k]
        self.fake({"api.openai.com": lambda u, h, b: openai_resp(
            "Lumo " + half + " gives a 3-yr warranty.", [("https://www.lumo.example/free", "Lumo")],
            ["best " + half + " power kit"])})
        cfgp = os.path.join(self.tmp, gw.CONFIG_NAME)
        with io.open(cfgp, "w", encoding="utf-8") as f:
            json.dump({"brand": {"name": "Lumo", "domains": ["lumo.example"]}, "engines": engines("chatgpt-api")}, f)
        with io.open(os.path.join(self.tmp, "queries.csv"), "w", encoding="utf-8") as f:
            f.write("query_id,query\nq01,best portable power stations\n")

        def main(*argv):
            # stdout as a terminal or a pipe has it: strict UTF-8, where a StringIO would take anything
            out, err = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", newline=""), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = gw.main(list(argv))
            out.flush()
            return code, out.buffer.getvalue().decode("utf-8"), err.getvalue()
        for fmt in ("text", "md"):
            code, out, err = main("run", "-c", cfgp, "--format", fmt, "-q")
            self.assertEqual(code, 0, err)
            self.assertIn("saved ", out)
            gw.NOW = lambda: FIXED_NOW + datetime.timedelta(days=7)
        self.assertEqual(len(gw.list_run_ids(gw.Config(cfgp))), 2)
        code, out, err = main("report", "-c", cfgp)
        self.assertEqual(code, 0, err)
        self.assertIn("best \\ud83d power kit", out)                 # shown as an escape, never dropped
        for fmt in ("md", "csv", "json"):
            code, out, err = main("report", "-c", cfgp, "--format", fmt)
            self.assertEqual(code, 0, (fmt, err))
        mdp = os.path.join(self.tmp, "r.md")
        self.assertEqual(main("report", "-c", cfgp, "--format", "md", "-o", mdp)[0], 0)
        for fmt in ("text", "md", "json"):
            self.assertEqual(main("diff", "-c", cfgp, "--format", fmt)[0], 0, fmt)
        for fmt in ("text", "md", "json"):
            code, out, err = main("ask", "-c", cfgp, "which power station is best?", "--format", fmt)
            self.assertEqual(code, 0, (fmt, err))
            self.assertIn("\\ud83d", out)


# ── MCP ───────────────────────────────────────────────────────────────────
def schema_errors(o, sch, path="$"):
    """The part of JSON Schema the MCP output schemas use: type, enum, required, properties, items and anyOf.
    The fallback when jsonschema is not installed, so the suite stays stdlib-only."""
    types = {"object": dict, "array": list, "string": str, "integer": int, "number": (int, float),
             "boolean": bool, "null": type(None)}
    if "anyOf" in sch:
        if not any(not schema_errors(o, branch, path) for branch in sch["anyOf"]):
            return ["%s: %r matches no branch of anyOf" % (path, o)]
    t = sch.get("type")
    if t:
        allowed = tuple(types[x] for x in (t if isinstance(t, list) else [t]))
        if not isinstance(o, allowed) or (isinstance(o, bool) and "boolean" not in (t if isinstance(t, list) else [t])):
            return ["%s: expected %s, got %r" % (path, t, o)]
    if "enum" in sch and o not in sch["enum"]:
        return ["%s: %r not in %r" % (path, o, sch["enum"])]
    errs = []
    if isinstance(o, dict):
        errs += ["%s: missing %s" % (path, k) for k in sch.get("required", []) if k not in o]
        for k, sub in sch.get("properties", {}).items():
            if k in o:
                errs += schema_errors(o[k], sub, path + "." + k)
    if isinstance(o, list) and "items" in sch:
        for i, x in enumerate(o):
            errs += schema_errors(x, sch["items"], "%s[%d]" % (path, i))
    return errs


def schema_nodes(sch):
    """Every subschema, for rules that hold everywhere (no type lists)."""
    yield sch
    for k, v in sch.items():
        if k in ("properties",) and isinstance(v, dict):
            for sub in v.values():
                for x in schema_nodes(sub):
                    yield x
        elif k in ("items",) and isinstance(v, dict):
            for x in schema_nodes(v):
                yield x
        elif k in ("anyOf",):
            for sub in v:
                for x in schema_nodes(sub):
                    yield x


class MCP(Base):
    def server(self, with_config=True):
        cfgp = os.path.join(self.tmp, "geo-score-watch.json")
        if with_config:
            with io.open(cfgp, "w", encoding="utf-8") as f:
                json.dump({"brand": {"name": "Lumo", "domains": ["lumo.example"]},
                           "engines": engines("chatgpt-api", "perplexity-api"), "max_calls": 10}, f)
            with io.open(os.path.join(self.tmp, "queries.csv"), "w", encoding="utf-8") as f:
                f.write("query_id,query\nq01,best portable power stations\nq02,lumo pricing\n")
        self.out = io.StringIO()
        return gw.MCPServer(cfgp, out=self.out)

    def call(self, srv, name, args=None, meta=None):
        p = {"name": name, "arguments": args or {}}
        if meta:
            p["_meta"] = meta
        r = srv.handle({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": p})
        self.assertEqual(r["id"], 7)
        return r["result"]

    def test_handshake_and_listing(self):
        srv = self.server()
        r = srv.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                        "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t"}}})
        self.assertEqual(r["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(r["result"]["serverInfo"]["name"], "geo-score")
        r = srv.handle({"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {"protocolVersion": "1999-01-01"}})
        self.assertEqual(r["result"]["protocolVersion"], gw.MCP_VERSIONS[0])
        self.assertIsNone(srv.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertEqual(srv.handle({"jsonrpc": "2.0", "id": 3, "method": "ping"})["result"], {})
        names = [t["name"] for t in srv.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/list"})["result"]["tools"]]
        self.assertEqual(names, ["score_site", "ask", "run", "list_runs", "report", "diff", "status"])   # free first
        self.assertEqual(srv.handle({"jsonrpc": "2.0", "id": 5, "method": "nope"})["error"]["code"], -32601)
        self.assertEqual(srv.handle({"id": 6, "method": "ping"})["error"]["code"], -32600)
        self.assertIsNone(srv.handle({"jsonrpc": "2.0", "id": 9, "result": {}}))

    def test_tools(self):
        srv = self.server()
        self.fake(self.standard_routes())
        r = self.call(srv, "ask", {"question": "best portable power stations"}, meta={"progressToken": "p1"})
        self.assertFalse(r["isError"], r)
        self.assertIn("cited #1 (https://www.lumo.example/free)", r["content"][0]["text"])
        notes = [json.loads(l) for l in self.out.getvalue().splitlines()]
        self.assertEqual(sorted(n["params"]["progress"] for n in notes), [1, 2])
        self.assertTrue(self.call(srv, "ask", {"question": ""})["isError"])
        self.assertTrue(self.call(srv, "ask", {"question": "q", "engines": "chatgpt-api"})["isError"])
        self.assertTrue(self.call(srv, "report")["isError"])                       # no runs yet
        r = self.call(srv, "run", {"dry_run": True, "max_calls": 999})
        self.assertIn("= 4 (cap 10)", r["content"][0]["text"])                    # can tighten, never loosen
        self.assertTrue(self.call(srv, "run", {"max_calls": 3})["isError"])
        r = self.call(srv, "run", {})
        self.assertFalse(r["isError"], r)
        self.assertIn("saved `.geo-score/watch/runs/", r["content"][0]["text"])
        gw.NOW = lambda: FIXED_NOW + datetime.timedelta(days=7)
        self.assertFalse(self.call(srv, "run", {"limit": 1})["isError"])
        self.assertIn("20260926T083000Z", self.call(srv, "list_runs")["content"][0]["text"])
        self.assertIn("By engine", self.call(srv, "report")["content"][0]["text"])
        summary = json.loads(self.call(srv, "report", {"format": "json"})["content"][0]["text"])
        self.assertEqual(summary["overall"]["answered"], 2)
        self.assertIn("Changes", self.call(srv, "diff")["content"][0]["text"])
        self.assertTrue(self.call(srv, "report", {"run": "../../x"})["isError"])
        for bad in ("nope", "__init__", None):
            r = srv.handle({"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": bad}})
            self.assertEqual(r["error"]["code"], -32602, bad)        # a protocol error, not a tool result

    def check_schema(self, obj, schema, where):
        """jsonschema when it is installed; otherwise the required keys and types, so the suite stays stdlib-only."""
        try:
            import jsonschema
        except ImportError:
            jsonschema = None
        if jsonschema is not None:
            jsonschema.validate(obj, schema)
            return
        self.assertEqual(schema_errors(obj, schema), [], where)

    def test_structured_content_matches_the_declared_output_schema(self):
        srv = self.server()
        self.fake(self.standard_routes())
        self.assertFalse(self.call(srv, "run", {})["isError"])
        gw.NOW = lambda: FIXED_NOW + datetime.timedelta(days=7)
        self.assertFalse(self.call(srv, "run", {})["isError"])
        schemas = {t["name"]: t.get("outputSchema") for t in srv.tools()}
        for name, args in (("list_runs", {}), ("report", {}), ("report", {"format": "json"}), ("diff", {})):
            r = self.call(srv, name, args)
            self.assertFalse(r["isError"], r)
            self.assertIn("structuredContent", r, name)
            self.assertIsInstance(r["structuredContent"], dict, name)
            self.check_schema(r["structuredContent"], schemas[name], name)
            self.assertTrue(r["content"][0]["text"], name)       # people still get the text
        self.assertEqual(len(self.call(srv, "list_runs")["structuredContent"]["runs"]), 2)
        # ask and run: the answers and the plan as data, a dry run included
        del os.environ["PERPLEXITY_API_KEY"]
        for name, args in (("ask", {"question": "best portable power stations"}), ("run", {"dry_run": True}),
                           ("run", {"limit": 1})):
            r = self.call(srv, name, args)
            self.assertFalse(r["isError"], r)
            self.check_schema(r["structuredContent"], schemas[name], name)
            self.assertTrue(r["content"][0]["text"], name)
        a = self.call(srv, "ask", {"question": "q"})["structuredContent"]
        chat, pplx = a["engines"]
        self.assertEqual((chat["engine"], chat["status"], chat["cited"], chat["rank"]), ("chatgpt-api", "ok", True, 1))
        self.assertIn("https://pixa.example/pricing", chat["cited_urls"])
        self.assertEqual(chat["searches"], ["best portable power stations"])
        self.assertEqual((pplx["status"], pplx["cited"]), ("no_key", None))       # not measured, never a zero
        dry = self.call(srv, "run", {"dry_run": True, "max_calls": 999})["structuredContent"]
        self.assertEqual((dry["dry_run"], dry["run_id"], dry["summary"]), (True, None, None))
        self.assertEqual(dry["plan"]["engines_active"], ["chatgpt-api"])
        self.assertEqual((dry["plan"]["planned_calls"], dry["plan"]["max_calls"]), (2, 10))
        self.assertEqual(dry["plan"]["not_measured"], [{"engine": "perplexity-api", "reason": "no_key"}])
        gw.NOW = lambda: FIXED_NOW + datetime.timedelta(days=14)
        real = self.call(srv, "run", {"limit": 1})["structuredContent"]
        self.assertEqual((real["dry_run"], real["run_id"]), (False, "20261010T083000Z"))
        self.assertEqual(real["summary"]["overall"]["answered"], 1)

    def test_rubric_resource_and_site_text_notice(self):
        srv = self.server()
        init = srv.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
        self.assertIn("resources", init["result"]["capabilities"])
        self.assertIn("«site text: …»", init["result"]["instructions"])
        score = next(t for t in srv.tools() if t["name"] == "score_site")
        self.assertIn("«site text: …»", score["description"])
        res = srv.handle({"jsonrpc": "2.0", "id": 2, "method": "resources/list"})["result"]["resources"]
        self.assertEqual([r["uri"] for r in res], ["geo-score://rubric/v1.1"])
        body = srv.handle({"jsonrpc": "2.0", "id": 3, "method": "resources/read",
                           "params": {"uri": "geo-score://rubric/v1.1"}})["result"]["contents"][0]
        served = json.loads(body["text"])
        with io.open(os.path.join(HERE, "..", "rubric", "v1.1.json"), encoding="utf-8") as f:
            published = json.load(f)
        self.assertEqual([(c["id"], c["points"]) for c in served["checks"]],
                         [(c["id"], c["points"]) for c in published["checks"]])
        self.assertEqual((served["gate_cap"], served["bonus_cap"]), (published["gate_cap"], published["bonus_cap"]))
        err = srv.handle({"jsonrpc": "2.0", "id": 4, "method": "resources/read", "params": {"uri": "file:///etc/passwd"}})
        self.assertEqual(err["error"]["code"], -32002)
        # pinned to the release it came from, as every check's doc_url is
        self.assertEqual(served["source"], "https://github.com/jianruntech/geo-score/blob/v%s/rubric/v1.1.json"
                         % gw.__version__)

    def test_score_site_arguments_are_checked(self):
        srv = self.server()
        self.assertIn("urls", next(t for t in srv.tools() if t["name"] == "score_site")["inputSchema"]["properties"])
        for args in ({"url": "stripe.com", "sample": 0}, {"url": "stripe.com", "sample": 9},
                     {"url": "stripe.com", "sample": True}, {"url": "stripe.com", "urls": "https://stripe.com/a"},
                     {"url": "stripe.com", "urls": ["https://evil.example/a"]}):
            self.assertTrue(self.call(srv, "score_site", args)["isError"], args)

    def test_ask_without_a_config(self):
        srv = self.server(with_config=False)
        self.fake(self.standard_routes())
        r = self.call(srv, "ask", {"question": "q", "brand": "Pixa", "domains": ["pixa.example"],
                                   "engines": ["perplexity-api"]})
        self.assertFalse(r["isError"], r)
        self.assertIn("cited #1 (https://pixa.example/)", r["content"][0]["text"])

    def test_score_site_leads_with_the_gate_and_the_cli_gap_order(self):
        # score_site listed the lowest shares of points, bonus checks among them (3 of 6 on kingdee.com), and neither
        # named a gate at zero nor followed the order every CLI view uses
        gs = gw.load_geo_score()
        tiers = {c[0]: c[3] for c in gs.SPEC}
        tiers.update({"g.ssr": 0, "p2.freshness": 0, "p1.breadcrumb": 0, "p3.video": 0})
        ev = {k: "" for k in tiers}
        ev["g.ssr"] = "0 of 8 sampled pages carry substantive body text. The rest is script."
        res = dict(root="https://x.test", urls=["https://x.test/"], lang="en", tier=tiers, ev=ev,
                   bonus={b[0]: 0 for b in gs.BONUS}, robots_bytes=0)
        text = gw.score_summary(gs, res, gs.as_json(res))
        self.assertIn("GATE AT ZERO — g.ssr: 0 of 8 sampled pages carry substantive body text;", text)
        ids = re.findall(r"^- `([^`]+)`", text, re.M)
        self.assertEqual(ids, [g[0] for g in gs.top_gaps(gs.score(res)[0], n=6)])
        self.assertEqual(ids[0], "g.ssr")
        self.assertEqual([i for i in ids if i.startswith("b.")], [])
        # a scorer from before 1.5.0 has no top_gaps: the lowest shares, still without the bonus checks
        old = type("OldScorer", (), {})()
        j = {"target": "https://x.test", "normalised": 40, "band": "Early", "tool": "geo-score-cli/1.4.0",
             "rubric_version": "v1.1", "checks": [{"id": "b.ai-txt", "state": "scored", "points": 0, "max": 2},
                                                   {"id": "p1.sitemap", "state": "scored", "points": 1, "max": 4}]}
        self.assertEqual(re.findall(r"^- `([^`]+)`", gw.score_summary(old, {}, j), re.M), ["p1.sitemap"])

    def test_score_site_carries_agent_operability_outside_the_score(self):
        # structuredContent is the report as the CLI writes it, agent_operability included; the text says it in the
        # CLI's words, after the gaps, and quotes the site's markup as fenced code. A report without it shows nothing
        gs = gw.load_geo_score()
        res = dict(root="https://x.test", urls=["https://x.test/"], lang="en", tier={c[0]: c[3] for c in gs.SPEC},
                   ev={c[0]: "" for c in gs.SPEC}, bonus={b[0]: 0 for b in gs.BONUS}, robots_bytes=0,
                   agent_operability=gs.agent_operability(['<div onclick="go()"></div><button></button>']))
        j = gs.as_json(res)
        self.assertEqual(j["agent_operability"]["nonsemantic_clickables"]["count"], 1)
        text = gw.score_summary(gs, res, j)
        self.assertIn("\n## AI agent operability (measured, not scored)\n", text)
        self.assertIn('- `«site text: <div onclick="go()">»`', text)
        self.assertLess(text.index("Gaps, gates at zero first"), text.index("AI agent operability"))
        self.assertNotIn("AI agent operability", gw.score_summary(gs, dict(res, agent_operability=None),
                                                                  gs.as_json(dict(res, agent_operability=None))))

    def test_score_site_is_listed_only_when_geo_score_is_found(self):
        real = gw.load_geo_score
        gw.load_geo_score = lambda: None
        try:
            self.assertNotIn("score_site", [t["name"] for t in self.server().tools()])
        finally:
            gw.load_geo_score = real
        os.environ["GEO_SCORE_PY"] = os.path.join(self.tmp, "missing.py")
        self.assertIn("score_site", [t["name"] for t in self.server().tools()])   # the geo_score.py beside it
        fake = os.path.join(self.tmp, "geo_score.py")
        with io.open(fake, "w", encoding="utf-8") as f:
            f.write("print('stdout noise at import')\nADDRESS_GUARD = False\n"
                    "def run(url, sample=8):\n    print('noise'); return {'u': url}\n"
                    "def as_json(res):\n    return {'target': res['u'], 'normalised': 71, 'band': 'Solid', "
                    "'gate_capped': False, 'tool': 'geo-score-cli/1.1.2', 'rubric_version': 'v1.1', "
                    "'checks': [{'id': 'p1.bc', 'state': 'scored', 'points': 0, 'max': 3, 'evidence': 'none'}]}\n")
        os.environ["GEO_SCORE_PY"] = fake
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            srv = self.server()
            r = self.call(srv, "score_site", {"url": "stripe.com"})
        self.assertFalse(r["isError"], r)
        self.assertIn("71 / 100 · Solid", r["content"][0]["text"])
        self.assertIn("https://stripe.com", r["content"][0]["text"])
        self.assertEqual(self.out.getvalue(), "")                                 # noise went to stderr
        self.assertTrue(self.call(srv, "score_site", {"url": "file:///etc/passwd"})["isError"])
        # a scorer that predates the address guard is not offered: it would let an agent reach private hosts
        with io.open(fake, "w", encoding="utf-8") as f:
            f.write("def run(url, sample=8):\n    return {}\ndef as_json(res):\n    return {}\n")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertNotIn("score_site", [t["name"] for t in self.server().tools()])

    def test_stdio_stays_pure_json(self):
        env = dict(os.environ)
        for k in ALL_KEY_ENVS:
            env.pop(k, None)
        msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "ask", "arguments": {"question": "q"}}}]
        stdin = "\n".join(json.dumps(m) for m in msgs) + "\nnot json\n"
        p = subprocess.run([sys.executable, os.path.join(HERE, "geo_score.py"), "mcp", "-c",
                            os.path.join(self.tmp, "none.json")], input=stdin.encode(), capture_output=True,
                           env=env, timeout=60)
        lines = [json.loads(l) for l in p.stdout.decode().splitlines()]
        # tools/call answers from a worker thread, so it may come after later lines; it still comes before exit
        by_id = dict((l.get("id"), l) for l in lines)
        self.assertEqual(len(lines), 4)
        self.assertEqual([l.get("id") for l in lines if l.get("id") != 3], [1, 2, None])
        self.assertEqual(by_id[1]["result"]["serverInfo"]["name"], "geo-score")
        self.assertIn("score_site", [t["name"] for t in by_id[2]["result"]["tools"]])
        self.assertTrue(by_id[3]["result"]["isError"])                              # no keys in this environment
        self.assertEqual(by_id[None]["error"]["code"], -32700)
        self.assertEqual(p.returncode, 0)


MCP_FIXTURES = os.path.join(HERE, "fixtures", "mcp")


class MCPSurface(Base):
    """What a client sees before it calls anything: the tool list is a contract (guide/stability.md) and a snapshot."""
    def server(self):
        return gw.MCPServer(os.path.join(self.tmp, "none.json"), out=io.StringIO())

    def listing(self, srv):
        return srv.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]

    def test_tools_list_matches_the_snapshot(self):
        # UPDATE_SNAPSHOTS=1 python3 cli/test_geo_watch.py rewrites it; say why in the commit
        got = json.dumps(self.listing(self.server()), ensure_ascii=False, indent=1, sort_keys=True) + "\n"
        path = os.path.join(MCP_FIXTURES, "tools.snapshot.json")
        if os.environ.get("UPDATE_SNAPSHOTS") == "1":
            with io.open(path, "w", encoding="utf-8") as f:
                f.write(got)
        with io.open(path, encoding="utf-8") as f:
            self.assertEqual(got, f.read(), "tools/list changed: check it, then UPDATE_SNAPSHOTS=1")

    def test_no_released_tool_or_argument_disappears_and_none_becomes_required(self):
        with io.open(os.path.join(MCP_FIXTURES, "contract-1.3.0.json"), encoding="utf-8") as f:
            base = json.load(f)["tools"]
        now = dict((t["name"], t["inputSchema"]) for t in self.listing(self.server())["tools"])
        for name, was in sorted(base.items()):
            self.assertIn(name, now, "tool %s was removed or renamed" % name)
            args = now[name].get("properties", {})
            for a in was["arguments"]:
                self.assertIn(a, args, "%s.%s was removed or renamed" % (name, a))
            self.assertEqual(sorted(set(now[name].get("required", [])) - set(was["required"])), [],
                             "%s gained a required argument" % name)

    def test_every_tool_has_a_title_and_all_four_hints(self):
        tools = self.listing(self.server())["tools"]
        for t in tools:
            self.assertTrue(t.get("title"), t["name"])
            ann = t["annotations"]
            self.assertEqual(ann["title"], t["title"], t["name"])
            for h in ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"):
                self.assertIsInstance(ann.get(h), bool, "%s.%s" % (t["name"], h))
            self.assertFalse(ann["destructiveHint"], t["name"])
        hints = dict((t["name"], tuple(t["annotations"][h] for h in ("readOnlyHint", "idempotentHint", "openWorldHint")))
                     for t in tools)
        self.assertEqual(hints["score_site"], (True, False, True))      # the live site can change between calls
        for name in ("ask", "run"):
            self.assertEqual(hints[name], (False, False, True), name)     # paid: never marked read-only
        for name in ("list_runs", "report", "diff", "status"):
            self.assertEqual(hints[name], (True, True, False), name)

    def test_schemas_are_portable_and_closed(self):
        for t in self.listing(self.server())["tools"]:
            self.assertEqual(t["inputSchema"]["type"], "object", t["name"])
            self.assertIs(t["inputSchema"].get("additionalProperties"), False, t["name"])
            if "outputSchema" in t:
                self.assertEqual(t["outputSchema"]["type"], "object", t["name"])      # legacy clients need an object root
            for sch in (t["inputSchema"], t.get("outputSchema") or {}):
                for node in schema_nodes(sch):
                    self.assertNotIsInstance(node.get("type"), list, "%s: a type list; use anyOf" % t["name"])
        # the schema is closed, the server stays lenient: an extra key is ignored, not an error
        srv = gw.MCPServer(os.path.join(self.tmp, "none.json"), out=io.StringIO())
        r = srv.call({"name": "ask", "arguments": {"question": "", "unexpected": 1}})
        self.assertIn("question must be", r["content"][0]["text"])

    def test_descriptions_open_with_the_cost(self):
        d = dict((t["name"], t["description"]) for t in self.listing(self.server())["tools"])
        self.assertTrue(d["score_site"].startswith("Free, no API key."))
        self.assertTrue(d["ask"].startswith("Paid: one API call per configured engine, billed to your keys."))
        self.assertTrue(d["run"].startswith("Paid: up to max_calls calls; call with dry_run:true first."))
        for name in ("list_runs", "report", "diff", "status"):
            self.assertTrue(d[name].startswith("Free, local:"), name)

    def test_the_first_512_characters_of_the_instructions_stand_alone(self):
        init = self.server().handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                     "params": {"protocolVersion": "2025-06-18"}})["result"]
        text = init["instructions"]
        head = text[:512]
        self.assertIn("«site text", head)                    # Codex keeps only this much
        self.assertIn("dry_run", head)
        end = text.index("not a trend.") + len("not a trend.")
        self.assertLessEqual(end, 512)                       # the self-contained part ends before the cut
        info = init["serverInfo"]
        self.assertEqual((info["name"], info["version"]), ("geo-score", gw.__version__))
        self.assertEqual(info["websiteUrl"], "https://github.com/jianruntech/geo-score")
        self.assertLessEqual(len(info["description"]), 100)
        self.assertNotIn("icons", info)


class Feed(object):
    """stdin for a server under test: lines go in when the test says, and close() is the end of file."""
    def __init__(self):
        self.q = queue.Queue()

    def send(self, obj):
        self.q.put(json.dumps(obj) + "\n")

    def close(self):
        self.q.put(None)

    def __iter__(self):
        while True:
            line = self.q.get()
            if line is None:
                return
            yield line


class Lines(object):
    """stdout for a server under test: every line must be JSON, and a test can wait for the one it expects."""
    def __init__(self):
        self.cond, self.buf = threading.Condition(), ""

    def write(self, s):
        with self.cond:
            self.buf += s
            self.cond.notify_all()

    def flush(self):
        pass

    def lines(self):
        with self.cond:
            return [json.loads(l) for l in self.buf.splitlines()]

    def wait_until(self, done, timeout=10):
        deadline = time.time() + timeout
        with self.cond:
            while True:
                got = [json.loads(l) for l in self.buf.splitlines()]
                if done(got):
                    return got
                if time.time() >= deadline:
                    raise AssertionError("timed out waiting; stdout so far: %r" % got)
                self.cond.wait(0.1)

    def wait_for(self, pred, timeout=10):
        return self.wait_until(lambda got: any(pred(l) for l in got), timeout)


class MCPConcurrency(Base):
    """tools/call runs on worker threads: the loop keeps answering, and notifications/cancelled stops the spend."""
    server = MCP.server

    def start(self, gate):
        routes = self.standard_routes()
        slow = routes["api.openai.com"]
        routes["api.openai.com"] = lambda u, h, b: (gate.wait(10), slow(u, h, b))[1]
        api = self.fake(routes)
        srv = self.server()
        srv.out = out = Lines()
        feed, ret = Feed(), []
        t = threading.Thread(target=lambda: ret.append(srv.serve(feed)), daemon=True)
        t.start()
        return srv, feed, out, t, ret, api

    def settle(self, srv):
        deadline = time.time() + 10
        while srv.inflight and time.time() < deadline:
            time.sleep(0.02)
        self.assertEqual(srv.inflight, {})

    def runs_saved(self):
        d = os.path.join(self.tmp, ".geo-score", "watch", "runs")
        return os.listdir(d) if os.path.isdir(d) else []

    def test_ping_is_answered_during_a_run_and_a_cancelled_run_falls_silent(self):
        gate, err = threading.Event(), io.StringIO()
        with contextlib.redirect_stderr(err):
            srv, feed, out, t, ret, _ = self.start(gate)
            feed.send({"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                       "params": {"name": "run", "arguments": {}, "_meta": {"progressToken": "p7"}}})
            out.wait_for(lambda l: l.get("method") == "notifications/progress")   # perplexity answered at once
            feed.send({"jsonrpc": "2.0", "id": 8, "method": "ping"})
            out.wait_for(lambda l: l.get("id") == 8)                             # while chatgpt is still asking
            self.assertFalse(any(l.get("id") == 7 for l in out.lines()))
            feed.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 7, "reason": "user"}})
            feed.send({"jsonrpc": "2.0", "id": 9, "method": "ping"})
            n = len(out.wait_for(lambda l: l.get("id") == 9))                      # the cancel has been read
            gate.set()
            self.settle(srv)
            feed.close()
            t.join(5)
        self.assertEqual(ret, [0])
        after = out.lines()[n:]
        self.assertEqual(after, [])                                  # no progress and no answer after the cancel
        self.assertFalse(any(l.get("id") == 7 for l in out.lines()))
        self.assertEqual(self.runs_saved(), [])                      # a cancelled run is not saved
        self.assertIn("geo-score mcp: run stopped before it finished", err.getvalue())
        self.assertIn("not saved", err.getvalue())

    def test_cancelling_an_unknown_or_finished_request_is_ignored(self):
        srv = self.server()
        self.assertIsNone(srv.handle({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 99}}))
        self.assertIsNone(srv.handle({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {}}))
        self.assertEqual(srv.inflight, {})

    def test_end_of_file_stops_the_calls_in_flight_and_returns_promptly(self):
        gate = threading.Event()
        with contextlib.redirect_stderr(io.StringIO()):
            srv, feed, out, t, ret, api = self.start(gate)
            feed.send({"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                       "params": {"name": "run", "arguments": {}, "_meta": {"progressToken": 1}}})
            out.wait_for(lambda l: l.get("method") == "notifications/progress")
            t0 = time.time()
            feed.close()
            t.join(5)
            self.assertLess(time.time() - t0, gw.EOF_GRACE + 1)
            self.assertEqual(ret, [0])
            asked = len(api.calls)
            gate.set()                                               # the one call already on the wire comes back
            self.settle(srv)
        self.assertEqual(len(api.calls), asked)                      # and nothing new was asked after the end of file
        self.assertEqual(self.runs_saved(), [])

    def test_at_most_four_calls_run_at_once_and_the_loop_stays_responsive(self):
        gate = threading.Event()
        srv, feed, out, t, ret, api = self.start(gate)
        for i in range(5):
            feed.send({"jsonrpc": "2.0", "id": "a%d" % i, "method": "tools/call",
                       "params": {"name": "ask", "arguments": {"question": "q%d" % i, "engines": ["chatgpt-api"]}}})
        deadline = time.time() + 10
        while len(api.calls) < gw.MCP_WORKERS and time.time() < deadline:
            time.sleep(0.02)
        feed.send({"jsonrpc": "2.0", "id": "p", "method": "ping"})
        out.wait_for(lambda l: l.get("id") == "p")
        time.sleep(0.3)
        self.assertEqual(len(api.calls), gw.MCP_WORKERS)             # the fifth waits for a free worker
        gate.set()
        answers = lambda got: [l for l in got if str(l.get("id")).startswith("a")]
        got = answers(out.wait_until(lambda got: len(answers(got)) == 5))
        self.assertEqual(sorted(l["id"] for l in got), ["a%d" % i for i in range(5)])
        self.assertTrue(all(not l["result"]["isError"] for l in got), got)
        feed.close()
        t.join(5)
        self.assertEqual(ret, [0])


class MCPToolsets(Base):
    """--toolsets, --tools, --exclude-tools and --read-only, their environment twins, and the status tool."""
    server = MCP.server

    def test_the_filter(self):
        f = gw.tool_filter
        self.assertEqual(f(), set(gw.MCP_TOOLS))
        self.assertEqual(f("all"), set(gw.MCP_TOOLS))
        self.assertEqual(f("score"), {"score_site", "status"})
        self.assertEqual(f("score,ask"), {"score_site", "ask", "status"})
        self.assertEqual(f(["watch"], ["ask"]), {"run", "list_runs", "report", "diff", "ask", "status"})
        self.assertEqual(f(None, "score_site"), {"score_site", "status"})            # --tools alone: only those
        self.assertEqual(f(read_only=True), set(gw.MCP_TOOLS) - {"ask", "run"})
        self.assertEqual(f("ask,watch", read_only=True), {"list_runs", "report", "diff", "status"})
        self.assertEqual(f(None, "ask,run", "run"), {"ask", "status"})              # exclusion always wins
        self.assertEqual(f(exclude="status"), set(gw.MCP_TOOLS) - {"status"})
        for bad, word in (({"toolsets": "nope"}, "toolset"), ({"tools": "score"}, "tool"),
                          ({"exclude": "scor_site"}, "tool")):
            with self.assertRaises(ValueError) as cm:
                f(**bad)
            self.assertIn("unknown %s" % word, str(cm.exception))
            self.assertIn("known: ", str(cm.exception))

    def test_capabilities_resources_and_calls_follow_the_filter(self):
        cfgp = os.path.join(self.tmp, "none.json")
        srv = gw.MCPServer(cfgp, out=io.StringIO(), enabled=gw.tool_filter("ask"))
        self.assertEqual([t["name"] for t in srv.tools()], ["ask", "status"])
        init = srv.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}})
        self.assertNotIn("resources", init["result"]["capabilities"])                 # the rubric is in the score set
        self.assertEqual(srv.handle({"jsonrpc": "2.0", "id": 2, "method": "resources/list"})["result"]["resources"], [])
        r = srv.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "score_site",
                                                                                      "arguments": {"url": "a.example"}}})
        self.assertEqual(r["error"]["code"], -32602)                                  # not offered, so unknown
        ro = gw.MCPServer(cfgp, out=io.StringIO(), enabled=gw.tool_filter(read_only=True))
        self.assertEqual([t["name"] for t in ro.tools()], ["score_site", "list_runs", "report", "diff", "status"])
        self.assertTrue(all(t["annotations"]["readOnlyHint"] for t in ro.tools()))

    def test_status_says_what_can_run_and_never_shows_a_key(self):
        os.environ["OPENAI_API_KEY"] = "sk-test-SECRET"
        os.environ["PERPLEXITY_API_KEY"] = "pplx-test-SECRET with a space"            # malformed: named, never echoed
        for with_config in (False, True):
            srv = self.server(with_config)
            r = srv.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "status"}})
            wire = json.dumps(r)
            self.assertNotIn("SECRET", wire)
            res = r["result"]
            self.assertFalse(res["isError"], res)
            st = res["structuredContent"]
            self.assertEqual(schema_errors(st, gw.OUT_STATUS), [])
            self.assertEqual(st["version"], gw.__version__)
            self.assertEqual(st["tools"], list(gw.MCP_TOOLS))
            self.assertEqual(st["toolsets"], ["ask", "score", "status", "watch"])
            self.assertEqual(st["config"]["found"], with_config)
            keys = dict((e["id"], e["key_present"]) for e in st["engines"])
            self.assertTrue(keys["chatgpt-api"])
            self.assertFalse(keys["perplexity-api"])
            self.assertTrue(st["ready"]["ask"])
            self.assertTrue(st["ready"]["score_site"])
        self.assertEqual((st["questions"], st["runs"], st["caps"]), (2, 0, {"max_calls": 10, "budget_usd": None}))
        self.assertEqual((st["ready"]["run"], st["ready"]["report"], st["ready"]["diff"]), (True, False, False))
        self.assertIn("OPENAI_API_KEY", [e["key_env"] for e in st["engines"]])
        broken = self.server(with_config=False)
        with io.open(broken.config_path, "w", encoding="utf-8") as f:
            f.write("{not json")
        st = broken.call({"name": "status"})["structuredContent"]
        self.assertTrue(st["config"]["found"])
        self.assertIn("not valid JSON", st["config"]["errors"][0])
        self.assertEqual((st["ready"]["ask"], st["ready"]["run"], st["ready"]["list_runs"]), (False, False, False))

    def mcp(self, *args, env=None, entry=None, lines=()):
        e = dict(os.environ)
        for k in ALL_KEY_ENVS + ["GEO_SCORE_MCP_TOOLSETS", "GEO_SCORE_MCP_TOOLS", "GEO_SCORE_MCP_EXCLUDE_TOOLS",
                                 "GEO_SCORE_MCP_READ_ONLY"]:
            e.pop(k, None)
        e.update(env or {})
        cmd = [sys.executable, os.path.join(HERE, "geo_score.py"), "mcp"] if entry is None else entry
        return subprocess.run(cmd + ["-c", os.path.join(self.tmp, "none.json")] + list(args), capture_output=True,
                              env=e, timeout=60, input="".join(json.dumps(m) + "\n" for m in lines).encode())

    def listed(self, p):
        self.assertEqual(p.returncode, 0, p.stderr)
        return [t["name"] for t in json.loads(p.stdout.decode().splitlines()[0])["result"]["tools"]]

    def test_flags_and_environment_on_both_entry_points(self):
        ls = [{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}]
        free = ["score_site", "list_runs", "report", "diff", "status"]
        self.assertEqual(self.listed(self.mcp("--read-only", lines=ls)), free)
        self.assertEqual(self.listed(self.mcp(lines=ls, env={"GEO_SCORE_MCP_READ_ONLY": "1"})), free)
        self.assertEqual(self.listed(self.mcp("--toolsets", "score", lines=ls)), ["score_site", "status"])
        self.assertEqual(self.listed(self.mcp(lines=ls, env={"GEO_SCORE_MCP_TOOLSETS": "watch",
                                                             "GEO_SCORE_MCP_EXCLUDE_TOOLS": "diff,status"})),
                         ["run", "list_runs", "report"])
        self.assertEqual(self.listed(self.mcp("--tools", "ask", "--tools", "diff", lines=ls,
                                              env={"GEO_SCORE_MCP_TOOLS": "run"})),        # a flag beats its twin
                         ["ask", "diff", "status"])
        # the console script geo-score-mcp goes through geo_score.mcp_main with the same flags
        entry = [sys.executable, "-c", "import sys; sys.path.insert(0, %r); import geo_score; "
                                       "sys.argv[0] = 'geo-score-mcp'; geo_score.mcp_main()" % HERE]
        self.assertEqual(self.listed(self.mcp("--read-only", "--exclude-tools", "status", entry=entry, lines=ls)),
                         ["score_site", "list_runs", "report", "diff"])
        for args, env, word in ((["--toolsets", "nope"], {}, "unknown toolset 'nope' (known: all, ask, score, status, watch)"),
                                (["--tools", "score"], {}, "unknown tool 'score' (known: score_site, ask, run,"),
                                ([], {"GEO_SCORE_MCP_EXCLUDE_TOOLS": "asks"}, "unknown tool 'asks'"),
                                ([], {"GEO_SCORE_MCP_READ_ONLY": "maybe"}, "GEO_SCORE_MCP_READ_ONLY must be 1 or 0")):
            for e in (None, entry):
                p = self.mcp(*args, env=env, entry=e)
                self.assertEqual(p.returncode, 2, (args, env, p.stderr))
                self.assertIn(word, p.stderr.decode())
                self.assertEqual(p.stdout, b"")


class MCPRobustness(Base):
    """What the 1.4.0 pre-release review found: nothing a file or a request carries ends the server, a pasted key
    is never shown, a non-UTF-8 stream loses no answer, and one approval cannot start two paid runs."""
    server = MCP.server
    call = MCP.call
    start = MCPConcurrency.start
    settle = MCPConcurrency.settle
    runs_saved = MCPConcurrency.runs_saved
    mcp = MCPToolsets.mcp
    listed = MCPToolsets.listed

    def write_config(self, **extra):
        cfg = {"brand": {"name": "Lumo", "domains": ["lumo.example"]}, "engines": engines("chatgpt-api", "perplexity-api"),
               "max_calls": 10}
        cfg.update(extra)
        with io.open(os.path.join(self.tmp, "geo-score-watch.json"), "w", encoding="utf-8") as f:
            json.dump(cfg, f)
        with io.open(os.path.join(self.tmp, "queries.csv"), "w", encoding="utf-8") as f:
            f.write("query_id,query\nq01,best portable power stations\nq02,lumo pricing\n")
        self.out = io.StringIO()
        return gw.MCPServer(os.path.join(self.tmp, "geo-score-watch.json"), out=self.out)

    def serve_lines(self, srv, msgs):
        srv.out = out = Lines()
        feed, ret = Feed(), []
        t = threading.Thread(target=lambda: ret.append(srv.serve(feed)), daemon=True)
        t.start()
        for m in msgs:
            feed.send(m)
        out.wait_for(lambda l: l.get("id") == "last")
        feed.close()
        t.join(10)
        self.assertEqual(ret, [0])
        return dict((l.get("id"), l) for l in out.lines())

    def test_a_malformed_run_file_or_config_is_an_error_answer_not_the_end(self):
        srv = self.server()
        d = os.path.join(self.tmp, ".geo-score", "watch", "runs")
        os.makedirs(d)
        with io.open(os.path.join(d, "20260926T083000Z.json"), "w", encoding="utf-8") as f:
            json.dump({"format": "geo-score/watch.v1"}, f)
        got = self.serve_lines(srv, [
            {"jsonrpc": "2.0", "id": 1, "method": "resources/read", "params": {"uri": "geo-score://runs/20260926T083000Z"}},
            {"jsonrpc": "2.0", "id": "last", "method": "ping"}])
        self.assertEqual(got[1]["error"]["code"], -32603)
        self.assertIn("result", got["last"])
        self.assertEqual(self.call(srv, "list_runs")["structuredContent"]["runs"][0]["readable"], False)
        srv = self.write_config(competitors=5)
        got = self.serve_lines(srv, [
            {"jsonrpc": "2.0", "id": 1, "method": "completion/complete",
             "params": {"ref": {"type": "ref/prompt", "name": "compare_runs"}, "argument": {"name": "from", "value": ""}}},
            {"jsonrpc": "2.0", "id": "last", "method": "ping"}])
        self.assertIn("result", got[1])
        self.assertIn("result", got["last"])

    def test_status_never_shows_a_key_pasted_into_key_env_and_survives_a_broken_one(self):
        for bad in ("sk-proj-SECRETabc123", 5):
            eng = engines("chatgpt-api")
            eng[0]["key_env"] = bad
            srv = self.write_config(engines=eng)
            r = self.call(srv, "status")
            self.assertFalse(r["isError"], r)
            blob = r["content"][0]["text"] + json.dumps(r["structuredContent"])
            self.assertNotIn("SECRET", blob)
            self.assertIn("key_env is invalid", blob)

    def test_status_says_run_is_ready_only_when_it_could_start(self):
        # a budget, and an engine that neither reports its cost nor has prices: nothing can run
        srv = self.write_config(budget_usd=5, engines=engines("chatgpt-api"))
        self.assertFalse(self.call(srv, "status")["structuredContent"]["ready"]["run"])
        srv = self.write_config(max_calls=3)                      # 2 questions x 2 engines = 4 > 3
        self.assertFalse(self.call(srv, "status")["structuredContent"]["ready"]["run"])
        srv = self.write_config()
        self.assertTrue(self.call(srv, "status")["structuredContent"]["ready"]["run"])

    def test_a_stream_that_cannot_carry_the_text_still_gets_every_answer(self):
        srv = self.server()
        buf = io.BytesIO()
        srv.out = io.TextIOWrapper(buf, encoding="ascii", newline="\n")
        srv.send(srv.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}))
        srv.send({"jsonrpc": "2.0", "id": 2, "result": {"text": "\ud800 lone surrogate"}})
        srv.out.flush()
        lines = [json.loads(x) for x in buf.getvalue().decode("ascii").splitlines()]
        self.assertEqual([l["id"] for l in lines], [1, 2])
        self.assertIn("«site text", json.dumps(lines[0], ensure_ascii=False))

    def test_arguments_that_are_not_an_object_start_nothing(self):
        api = self.fake(self.standard_routes())
        srv = self.server()
        r = srv.handle({"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                        "params": {"name": "run", "arguments": json.dumps({"dry_run": True})}})["result"]
        self.assertTrue(r["isError"])
        self.assertIn("arguments must be an object", r["content"][0]["text"])
        self.assertEqual((len(api.calls), self.runs_saved()), (0, []))

    def test_a_second_run_during_a_run_is_refused(self):
        gate = threading.Event()
        with contextlib.redirect_stderr(io.StringIO()):
            srv, feed, out, t, ret, api = self.start(gate)
            feed.send({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "run", "arguments": {}}})
            deadline = time.time() + 10
            while not api.calls and time.time() < deadline:
                time.sleep(0.02)
            feed.send({"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": "run", "arguments": {}}})
            second = [l for l in out.wait_for(lambda l: l.get("id") == 8) if l.get("id") == 8][0]
            self.assertTrue(second["result"]["isError"])
            self.assertIn("already in progress", second["result"]["content"][0]["text"])
            gate.set()
            out.wait_for(lambda l: l.get("id") == 7)
            feed.close()
            t.join(5)
        self.assertEqual(len(self.runs_saved()), 1)
        self.assertEqual(len(api.calls), 4)                       # one run's worth: 2 questions x 2 engines

    def test_end_of_file_lets_a_free_call_answer(self):
        srv = self.server()
        srv.out = out = Lines()
        feed, ret = Feed(), []
        t = threading.Thread(target=lambda: ret.append(srv.serve(feed)), daemon=True)
        t.start()
        feed.send({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "status", "arguments": {}}})
        feed.close()
        t.join(10)
        self.assertEqual(ret, [0])
        got = [l for l in out.lines() if l.get("id") == 5]
        self.assertEqual(len(got), 1)
        self.assertFalse(got[0]["result"]["isError"], got)          # answered for real, not "cancelled"

    def test_exclusions_from_the_environment_and_the_command_line_add_up(self):
        ls = [{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}]
        self.assertEqual(self.listed(self.mcp("--exclude-tools", "diff", lines=ls,
                                              env={"GEO_SCORE_MCP_EXCLUDE_TOOLS": "ask,run"})),
                         ["score_site", "list_runs", "report", "status"])


MODERN = {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
          "io.modelcontextprotocol/clientInfo": {"name": "t", "version": "0"},
          "io.modelcontextprotocol/clientCapabilities": {}}


class MCPProtocol(Base):
    """Dual era: initialize for legacy clients (2024-11-05 to 2025-11-25), per-request _meta for 2026-07-28."""
    server = MCP.server

    def rpc(self, srv, method, params=None, meta=None, mid=1):
        p = dict(params or {})
        if meta is not None:
            p["_meta"] = meta
        return srv.handle({"jsonrpc": "2.0", "id": mid, "method": method, "params": p})

    def test_initialize_answers_every_legacy_version_and_falls_back_to_the_newest(self):
        srv = self.server()
        for v in gw.LEGACY_VERSIONS:
            r = self.rpc(srv, "initialize", {"protocolVersion": v, "capabilities": {}})["result"]
            self.assertEqual(r["protocolVersion"], v)
            self.assertEqual(srv.session_version, v)
        # initialize is legacy: a modern or unknown version gets the newest legacy one, which the client may refuse
        for v in ("2026-07-28", "1999-01-01", None):
            r = self.rpc(srv, "initialize", {"protocolVersion": v})["result"]
            self.assertEqual(r["protocolVersion"], "2025-11-25", v)
        self.assertEqual(gw.MCP_VERSIONS, gw.LEGACY_VERSIONS)
        self.assertEqual(gw.SUPPORTED_VERSIONS, ("2026-07-28",) + gw.LEGACY_VERSIONS)

    def test_server_discover(self):
        r = self.rpc(self.server(), "server/discover", meta=MODERN)["result"]
        self.assertEqual(r["resultType"], "complete")
        self.assertEqual(r["supportedVersions"], list(gw.SUPPORTED_VERSIONS))
        self.assertIn("tools", r["capabilities"])
        self.assertIn("«site text", r["instructions"])
        info = r["_meta"]["io.modelcontextprotocol/serverInfo"]
        self.assertEqual((info["name"], info["version"]), ("geo-score", gw.__version__))
        self.assertEqual((r["ttlMs"], r["cacheScope"]), (3600000, "public"))

    def test_an_unsupported_version_names_the_supported_ones(self):
        srv = self.server()
        for v in ("1999-01-01", "2025-11-25"):          # a legacy version is served through initialize, not _meta
            e = self.rpc(srv, "tools/list", meta=dict(MODERN, **{"io.modelcontextprotocol/protocolVersion": v}))["error"]
            self.assertEqual(e["code"], -32022)
            self.assertEqual(e["message"], "Unsupported protocol version")
            self.assertEqual(e["data"], {"supported": list(gw.SUPPORTED_VERSIONS), "requested": v})
        e = self.rpc(srv, "server/discover", meta={"io.modelcontextprotocol/protocolVersion": "1999-01-01",
                                                   "io.modelcontextprotocol/clientCapabilities": {}})["error"]
        self.assertEqual(e["code"], -32022)

    def test_required_meta_fields_are_checked(self):
        srv = self.server()
        for meta in ({"io.modelcontextprotocol/protocolVersion": "2026-07-28"},
                     dict(MODERN, **{"io.modelcontextprotocol/clientCapabilities": "all"}),
                     dict(MODERN, **{"io.modelcontextprotocol/protocolVersion": 20260728}),
                     dict(MODERN, **{"io.modelcontextprotocol/logLevel": "loud"})):
            self.assertEqual(self.rpc(srv, "tools/list", meta=meta)["error"]["code"], -32602, meta)
        self.assertEqual(self.rpc(srv, "server/discover")["error"]["code"], -32602)       # no _meta at all
        ok = self.rpc(srv, "tools/list", meta=dict(MODERN, **{"io.modelcontextprotocol/logLevel": "warning"}))
        self.assertIn("result", ok)

    def test_modern_results_carry_result_type_and_cache_hints_and_legacy_ones_do_not(self):
        srv = self.server()
        hints = {"tools/list": (3600000, "public"), "resources/list": (86400000, "public"),
                 "resources/templates/list": (86400000, "public")}
        for method, (ttl, scope) in sorted(hints.items()):
            modern = self.rpc(srv, method, meta=MODERN)["result"]
            self.assertEqual((modern["resultType"], modern["ttlMs"], modern["cacheScope"]), ("complete", ttl, scope))
            self.assertIn("io.modelcontextprotocol/serverInfo", modern["_meta"])
            legacy = self.rpc(srv, method)["result"]
            for k in ("resultType", "ttlMs", "cacheScope", "_meta"):
                self.assertNotIn(k, legacy, method)
            self.assertEqual(dict((k, v) for k, v in modern.items() if k not in ("resultType", "ttlMs", "cacheScope", "_meta")),
                             legacy, method)                     # the same answer, only the envelope differs
        read = self.rpc(srv, "resources/read", {"uri": "geo-score://rubric/v1.1"}, meta=MODERN)["result"]
        self.assertEqual((read["ttlMs"], read["cacheScope"]), (86400000, "public"))
        self.assertNotIn("ttlMs", self.rpc(srv, "resources/read", {"uri": "geo-score://rubric/v1.1"})["result"])
        call = self.rpc(srv, "tools/call", {"name": "ask", "arguments": {"question": ""}}, meta=MODERN)["result"]
        self.assertEqual(call["resultType"], "complete")
        self.assertTrue(call["isError"])
        self.assertNotIn("ttlMs", call)                          # only lists, discovery and reads are cacheable

    def test_resource_not_found_is_32002_for_legacy_and_32602_for_modern(self):
        srv = self.server()
        legacy = self.rpc(srv, "resources/read", {"uri": "file:///etc/passwd"})["error"]
        self.assertEqual((legacy["code"], legacy["data"]["uri"]), (-32002, "file:///etc/passwd"))
        modern = self.rpc(srv, "resources/read", {"uri": "file:///etc/passwd"}, meta=MODERN)["error"]
        self.assertEqual((modern["code"], modern["data"]["uri"]), (-32602, "file:///etc/passwd"))

    def test_legacy_only_methods_are_not_found_on_the_modern_path(self):
        srv = self.server()
        for method in ("initialize", "ping", "logging/setLevel", "resources/subscribe"):
            self.assertEqual(self.rpc(srv, method, meta=MODERN)["error"]["code"], -32601, method)
        self.assertEqual(self.rpc(srv, "ping")["result"], {})    # still there for legacy clients
        self.assertIsNone(srv.session_version)                   # and a modern request never set any state

    def test_a_cursor_is_refused_because_none_is_ever_issued(self):
        srv = self.server()
        for method in ("tools/list", "resources/list", "resources/templates/list"):
            self.assertEqual(self.rpc(srv, method, {"cursor": "garbage"})["error"]["code"], -32602, method)
            self.assertEqual(self.rpc(srv, method, {"cursor": "garbage"}, meta=MODERN)["error"]["code"], -32602, method)

    def serve(self, *msgs):
        srv, out = self.server(), io.StringIO()
        srv.out = out
        srv.serve(io.StringIO("".join(json.dumps(m) + "\n" for m in msgs)))
        return [json.loads(l) for l in out.getvalue().splitlines()]

    def test_batches_only_in_2025_03_26(self):
        batch = [{"jsonrpc": "2.0", "id": 2, "method": "ping"}, {"jsonrpc": "2.0", "id": 3, "method": "tools/list"}]
        refused = {"jsonrpc": "2.0", "id": None,
                   "error": {"code": -32600, "message": "batches are not supported in this protocol version"}}
        self.assertEqual(self.serve(batch), [refused])                                   # no initialize at all
        init = lambda v: {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": v}}
        for v in ("2025-11-25", "2025-06-18", "2024-11-05"):
            self.assertEqual(self.serve(init(v), batch)[1], refused, v)
        out = self.serve(init("2025-03-26"), batch)
        self.assertEqual([r["id"] for r in out[1]], [2, 3])
        self.assertEqual(self.serve(init("2025-03-26"), [])[1]["error"]["code"], -32600)

    def test_stdio_serves_a_modern_client_that_never_initializes(self):
        env = dict(os.environ)
        for k in ALL_KEY_ENVS:
            env.pop(k, None)
        msgs = [{"jsonrpc": "2.0", "id": 1, "method": "server/discover", "params": {"_meta": MODERN}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {"_meta": MODERN}},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                 "params": {"name": "ask", "arguments": {"question": "q"}, "_meta": MODERN}}]
        p = subprocess.run([sys.executable, os.path.join(HERE, "geo_score.py"), "mcp", "-c",
                            os.path.join(self.tmp, "none.json")], capture_output=True, env=env, timeout=60,
                           input="".join(json.dumps(m) + "\n" for m in msgs).encode())
        self.assertEqual(p.returncode, 0, p.stderr)
        by_id = dict((l["id"], l) for l in (json.loads(x) for x in p.stdout.decode().splitlines()))
        self.assertEqual(sorted(by_id), [1, 2, 3])
        self.assertEqual(by_id[1]["result"]["supportedVersions"][0], "2026-07-28")
        self.assertIn("score_site", [t["name"] for t in by_id[2]["result"]["tools"]])
        self.assertEqual(by_id[3]["result"]["resultType"], "complete")
        self.assertTrue(by_id[3]["result"]["isError"])                               # no keys in this environment


class MCPPrompts(Base):
    """Prompts (the user's slash commands), completions, and the saved-run resource template."""
    server = MCP.server
    PROMPTS = ["audit_site", "check_citations", "weekly_watch", "compare_runs", "explain_check"]

    def rpc(self, srv, method, params=None, meta=None):
        p = dict(params or {})
        if meta is not None:
            p["_meta"] = meta
        return srv.handle({"jsonrpc": "2.0", "id": 1, "method": method, "params": p})

    def get(self, srv, name, args=None):
        return self.rpc(srv, "prompts/get", {"name": name, "arguments": args or {}})

    def with_two_runs(self):
        srv = self.server()
        self.fake(self.standard_routes())
        self.assertFalse(srv.call({"name": "run", "arguments": {}})["isError"])
        gw.NOW = lambda: FIXED_NOW + datetime.timedelta(days=7)
        self.assertFalse(srv.call({"name": "run", "arguments": {}})["isError"])
        return srv

    def test_listed_with_their_capabilities(self):
        srv = self.server()
        caps = self.rpc(srv, "initialize", {"protocolVersion": "2025-11-25"})["result"]["capabilities"]
        self.assertEqual((caps["prompts"], caps["completions"]), ({"listChanged": False}, {}))
        prompts = self.rpc(srv, "prompts/list")["result"]["prompts"]
        self.assertEqual([p["name"] for p in prompts], self.PROMPTS)
        for p in prompts:
            self.assertTrue(p["title"] and p["description"], p)
            self.assertNotIn("needs", p)
            for a in p["arguments"]:
                self.assertIsInstance(a["required"], bool)
        req = dict((p["name"], [a["name"] for a in p["arguments"] if a["required"]]) for p in prompts)
        self.assertEqual(req, {"audit_site": ["url"], "check_citations": ["question"], "weekly_watch": [],
                               "compare_runs": [], "explain_check": ["check_id"]})
        modern = self.rpc(srv, "prompts/list", meta=MODERN)["result"]
        self.assertEqual((modern["resultType"], modern["ttlMs"], modern["cacheScope"]), ("complete", 3600000, "public"))
        self.assertEqual(self.rpc(srv, "prompts/list", {"cursor": "x"})["error"]["code"], -32602)

    def test_prompts_follow_the_tool_filter(self):
        cfgp = os.path.join(self.tmp, "none.json")
        names = lambda srv: [p["name"] for p in srv.prompts()]
        ro = gw.MCPServer(cfgp, out=io.StringIO(), enabled=gw.tool_filter(read_only=True))
        self.assertEqual(names(ro), ["audit_site", "compare_runs", "explain_check"])     # nothing that spends
        self.assertEqual(self.get(ro, "weekly_watch")["error"]["code"], -32602)
        ask = gw.MCPServer(cfgp, out=io.StringIO(), enabled=gw.tool_filter("ask"))
        self.assertEqual(names(ask), ["check_citations"])
        bare = gw.MCPServer(cfgp, out=io.StringIO(), enabled=gw.tool_filter("status"))
        self.assertEqual(names(bare), [])
        caps = self.rpc(bare, "initialize", {"protocolVersion": "2025-11-25"})["result"]["capabilities"]
        self.assertEqual(sorted(caps), ["tools"])                     # no prompts, completions or resources

    def test_prompts_get(self):
        srv = self.server()
        r = self.get(srv, "audit_site", {"url": "example.com"})["result"]
        text = r["messages"][-1]["content"]["text"]
        self.assertEqual(r["messages"][-1]["role"], "user")
        self.assertIn('call score_site with {"url": "example.com"}', text)
        self.assertIn("«site text", text)
        self.assertIn("not whether they do", text)
        t = self.get(srv, "check_citations", {"question": "best portable power stations", "brand": "Lumo"})["result"]
        t = t["messages"][0]["content"]["text"]
        self.assertIn("paid", t)
        self.assertIn('call ask with {"question": "best portable power stations", "brand": "Lumo"}', t)
        self.assertIn("domains", t)
        self.assertNotIn("domains", self.get(srv, "check_citations", {"question": "q"})["result"]["messages"][0]
                         ["content"]["text"])
        w = self.get(srv, "weekly_watch")["result"]["messages"][0]["content"]["text"]
        self.assertLess(w.index("status"), w.index('{"dry_run": true}'))
        self.assertLess(w.index('{"dry_run": true}'), w.index("wait for me to confirm"))
        self.assertLess(w.index("wait for me to confirm"), w.index("Call diff"))
        c = self.get(srv, "compare_runs", {"from": "20260926T083000Z"})["result"]["messages"][0]["content"]["text"]
        self.assertIn('call diff with {"from": "20260926T083000Z"}', c)
        self.assertIn("(the previous and the latest run)", self.get(srv, "compare_runs")["result"]["messages"][0]
                      ["content"]["text"])
        e = self.get(srv, "explain_check", {"check_id": "p1.sitemap"})["result"]["messages"]
        self.assertEqual(e[0]["content"]["type"], "resource")
        self.assertEqual(e[0]["content"]["resource"]["uri"], "geo-score://rubric/v1.1")
        self.assertIn("p1.sitemap", [c["id"] for c in json.loads(e[0]["content"]["resource"]["text"])["checks"]])
        self.assertIn("explain check p1.sitemap", e[1]["content"]["text"])
        modern = self.rpc(srv, "prompts/get", {"name": "weekly_watch"}, meta=MODERN)["result"]
        self.assertEqual(modern["resultType"], "complete")
        self.assertNotIn("ttlMs", modern)

    def test_bad_prompt_requests_are_invalid_params(self):
        srv = self.server()
        for name, args in (("nope", {}), (None, {}), ("audit_site", {}), ("audit_site", {"url": "  "}),
                           ("audit_site", {"url": 5}), ("audit_site", {"url": "x" * 3000}),
                           ("check_citations", {"question": "q" * 501}), ("compare_runs", {"from": "../x"}),
                           ("explain_check", {"check_id": "p9.nope"})):
            self.assertEqual(self.get(srv, name, args)["error"]["code"], -32602, (name, args))
        self.assertEqual(self.rpc(srv, "prompts/get", {"name": "audit_site", "arguments": ["x"]})["error"]["code"], -32602)

    def test_no_prompt_writes_a_fix(self):
        # measurement is public, remediation is private (AGENTS.md): prompts measure and explain, never prescribe
        srv = self.server()
        args = {"audit_site": {"url": "example.com"}, "check_citations": {"question": "q", "brand": "b"},
                "explain_check": {"check_id": "p1.sitemap"}}
        for name in self.PROMPTS:
            r = self.get(srv, name, args.get(name))["result"]
            text = " ".join([r["description"]] + [m["content"]["text"] for m in r["messages"]
                                                  if m["content"]["type"] == "text"]).lower()
            for word in ("fix", "remediat", "improve", "```", "markup", "json-ld"):
                self.assertNotIn(word, text, name)

    def test_completions(self):
        srv = self.with_two_runs()
        comp = lambda ref, name, value, meta=None: self.rpc(
            srv, "completion/complete", {"ref": ref, "argument": {"name": name, "value": value}}, meta)
        prompt = lambda n: {"type": "ref/prompt", "name": n}
        ids = [c["id"] for c in gw.rubric_resource(srv.geo_score)["checks"]]
        c = comp(prompt("explain_check"), "check_id", "")["result"]["completion"]
        self.assertEqual((c["values"], c["total"], c["hasMore"]), (ids[:100], len(ids), len(ids) > 100))
        c = comp(prompt("explain_check"), "check_id", "P1.")["result"]["completion"]
        self.assertTrue(c["values"] and all(v.startswith("p1.") for v in c["values"]), c)
        runs = ["20261003T083000Z", "20260926T083000Z"]                                     # newest first
        self.assertEqual(comp(prompt("compare_runs"), "from", "")["result"]["completion"]["values"],
                         runs + ["latest", "previous"])
        self.assertEqual(comp(prompt("compare_runs"), "to", "202609")["result"]["completion"]["values"], runs[1:])
        self.assertEqual(comp({"type": "ref/resource", "uri": "geo-score://runs/{run_id}"}, "run_id", "")["result"]
                         ["completion"]["values"], runs)
        self.assertEqual(comp(prompt("audit_site"), "url", "exa")["result"]["completion"]["values"], [])
        modern = comp(prompt("explain_check"), "check_id", "g.", MODERN)["result"]
        self.assertEqual(modern["resultType"], "complete")
        for ref, name in ((prompt("nope"), "x"), ({"type": "ref/other"}, "x"), ("explain_check", "check_id")):
            self.assertEqual(comp(ref, name, "")["error"]["code"], -32602, ref)

    def test_saved_runs_as_a_resource_template(self):
        srv = self.with_two_runs()
        tpl = self.rpc(srv, "resources/templates/list")["result"]["resourceTemplates"]
        self.assertEqual([t["uriTemplate"] for t in tpl], ["geo-score://runs/{run_id}"])
        r = self.rpc(srv, "resources/read", {"uri": "geo-score://runs/20260926T083000Z"})["result"]
        self.assertEqual(json.loads(r["contents"][0]["text"])["overall"]["answered"], 4)
        m = self.rpc(srv, "resources/read", {"uri": "geo-score://runs/20260926T083000Z"}, meta=MODERN)["result"]
        self.assertEqual((m["ttlMs"], m["cacheScope"]), (0, "private"))                # the user's own data
        for uri in ("geo-score://runs/20990101T000000Z", "geo-score://runs/../../etc/passwd", "geo-score://runs/latest"):
            self.assertEqual(self.rpc(srv, "resources/read", {"uri": uri})["error"]["code"], -32002, uri)
        score_only = gw.MCPServer(srv.config_path, out=io.StringIO(), enabled=gw.tool_filter("score"))
        self.assertEqual(self.rpc(score_only, "resources/templates/list")["result"]["resourceTemplates"], [])
        self.assertEqual(self.rpc(score_only, "resources/read", {"uri": "geo-score://runs/20260926T083000Z"})
                         ["error"]["code"], -32002)


# ── level 2 and the geo_score.py entry point ─────────────────────────────
class Level2(Base):
    def schema_citation(self):
        with io.open(os.path.join(HERE, "..", "schema", "report.v2.json"), encoding="utf-8") as f:
            sc = json.load(f)
        return sc["properties"]["citation"], sc

    def test_without_keys_nothing_is_measured(self):
        for k in ALL_KEY_ENVS:
            os.environ.pop(k, None)
        run, cit = gw.citation_check("https://www.lumo.example/", ["best portable power stations"])
        self.assertIsNone(run)
        self.assertFalse(cit["measured"])
        self.assertEqual(cit["engines"], [])
        self.assertIn("no API key", cit["note"])
        node, root = self.schema_citation()
        self.assertEqual(validate(cit, node, root), [])

    def test_with_keys_the_result_fits_the_reserved_citation_field(self):
        del os.environ["GEMINI_API_KEY"]
        del os.environ["ANTHROPIC_API_KEY"]
        self.fake(self.standard_routes())
        run, cit = gw.citation_check("https://www.lumo.example/", ["q one", "q two"])
        self.assertTrue(cit["measured"])
        self.assertEqual(cit["channel"], "api")
        self.assertEqual(cit["engines"], ["chatgpt-api", "perplexity-api"])
        self.assertEqual((cit["answered"], cit["cited_count"]), (4, 2))       # openai cites lumo; perplexity does not
        self.assertEqual([e["engine"] for e in cit["per_engine"]], ["chatgpt-api", "perplexity-api"])
        self.assertIn("never summed into readiness", cit["note"])
        node, root = self.schema_citation()
        self.assertEqual(validate(json.loads(json.dumps(cit)), node, root), [])
        text = "\n".join(gw.citation_lines(run, cit))
        self.assertIn("q1 cited #1", text)
        self.assertIn("gemini-api", text)                                     # named as not measured, not zero

    def test_brand_defaults_to_the_domain_and_questions_are_capped(self):
        self.fake(self.standard_routes())
        del os.environ["PERPLEXITY_API_KEY"]
        run, cit = gw.citation_check("https://www.lumo.example/", ["q"])
        self.assertEqual(run["brand"]["name"], "lumo")
        self.assertEqual(run["brand"]["domains"], ["lumo.example"])
        for bad in ([], ["x" * 501], ["a", "b", "c", "d", "e", "f"]):
            with self.assertRaises(gw.ConfigError):
                gw.citation_check("https://a.example/", bad)


class EntryPoint(unittest.TestCase):
    def cli(self, *args, stdin=None):
        env = dict(os.environ)
        for k in ALL_KEY_ENVS:
            env.pop(k, None)
        return subprocess.run([sys.executable, os.path.join(HERE, "geo_score.py")] + list(args),
                              input=stdin, capture_output=True, env=env, timeout=60)

    def test_watch_is_a_subcommand_of_geo_score(self):
        p = self.cli("watch", "--help")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn(b"geo_score.py watch", p.stdout)
        self.assertIn(b"installed as geo-score-mcp", b" ".join(p.stdout.split()))
        self.assertEqual(self.cli("watch", "--version").stdout.strip(), b"geo-score watch " + gw.__version__.encode())

    def test_versions_match(self):
        p = self.cli("--version")
        self.assertIn(gw.__version__.encode(), p.stdout)

    def test_ask_needs_one_site(self):
        p = self.cli("a.example", "--compare", "b.example", "--ask", "q")
        self.assertEqual(p.returncode, 2)
        self.assertIn(b"one site at a time", p.stderr)

    def test_piped_without_the_watch_file_says_what_to_download(self):
        with io.open(os.path.join(HERE, "geo_score.py"), "rb") as f:
            src = f.read()
        env = dict(os.environ)
        p = subprocess.run([sys.executable, "-", "watch", "--help"], input=src, capture_output=True,
                           cwd=tempfile.gettempdir(), env=env, timeout=60)
        self.assertEqual(p.returncode, 2)
        self.assertIn(b"geo_watch.py", p.stderr)


# ── review findings (2026-09-27): each one pinned by a test ──────────────
class ReviewFindings(Base):
    def test_a_malformed_key_is_never_used_or_echoed(self):
        os.environ["OPENAI_API_KEY"] = "sk-proj-FIRSTHALF999\nSECONDHALF888"
        self.assertEqual(gw.key_for(engines("chatgpt-api")[0]), "")
        issue = gw.key_issue(engines("chatgpt-api")[0])
        self.assertIn("OPENAI_API_KEY", issue)
        self.assertNotIn("FIRSTHALF", issue)
        self.fake(self.standard_routes())
        run = gw.execute(brand(), [], engines("chatgpt-api"), queries(1))
        self.assertEqual(run["engines"][0]["status"], "no_key")
        self.assertNotIn("FIRSTHALF", json.dumps(run))

    def test_redact_catches_escaped_and_split_keys(self):
        key = "sk-proj-FIRSTHALF999\nSECONDHALF888"
        for text in ("b'Bearer %s'" % repr(key)[1:-1], "part sk-proj-FIRSTHALF999 and SECONDHALF888", key):
            out = gw.redact(text, key)
            self.assertNotIn("FIRSTHALF999", out)
            self.assertNotIn("SECONDHALF888", out)

    def test_invalid_header_errors_do_not_carry_the_message(self):
        class Boom(Exception):
            pass
        real = gw._OPENER
        class O:
            def open(self, *a, **k):
                raise ValueError("Invalid header value b'Bearer sk-SECRET-123456'")
        gw._OPENER = O()
        try:
            with self.assertRaises(gw.TransportError) as cm:
                gw.http_post("https://api.example/", {"Authorization": "Bearer x"}, {})
        finally:
            gw._OPENER = real
        self.assertNotIn("SECRET", str(cm.exception))

    def test_unexpected_errors_are_redacted_in_the_engine_row(self):
        key = KEYS["OPENAI_API_KEY"]
        def boom(u, h, b):
            raise RuntimeError("proxy said: auth header Bearer " + key)
        gw.TRANSPORT = boom
        run = gw.execute(brand(), [], engines("chatgpt-api"), queries(4))
        self.assertNotIn(key, json.dumps(run))
        self.assertEqual(run["engines"][0]["stopped"], "engine_failed")

    def test_level2_never_reports_unmeasured_zeros(self):
        del os.environ["GEMINI_API_KEY"]
        del os.environ["ANTHROPIC_API_KEY"]
        self.fake({"api.openai.com": lambda u, h, b: (401, {"error": {"message": "bad key"}}),
                   "api.perplexity.ai": lambda u, h, b: (401, {"error": {"message": "bad key"}})})
        run, cit = gw.citation_check("https://lumo.example/", ["q"])
        self.assertEqual(set(cit), {"channel", "queries", "measured", "engines", "note"})
        self.assertFalse(cit["measured"])
        self.assertIn("chatgpt-api", cit["note"])
        routes = self.standard_routes()
        routes["api.perplexity.ai"] = lambda u, h, b: (503, {"error": {"message": "down"}})
        self.fake(routes)
        run, cit = gw.citation_check("https://lumo.example/", ["q"])
        self.assertEqual(cit["engines"], ["chatgpt-api"])
        self.assertEqual([e["engine"] for e in cit["per_engine"]], ["chatgpt-api"])
        self.assertIsNone(cit["cost_usd"])
        self.assertIn("No answer from: perplexity-api", cit["note"])
        text = "\n".join(gw.citation_lines(run, cit))
        self.assertIn("failed (HTTP 503", text)

    def test_brand_and_domains_come_from_the_site_not_the_subdomain(self):
        eq = self.assertEqual
        eq(gw.site_domain("docs.stripe.com"), "stripe.com")
        eq(gw.site_domain("shop.acme.co.uk"), "acme.co.uk")
        eq(gw.site_domain("acme.github.io"), "acme.github.io")
        eq(gw.site_domain("a.b.myshopify.com"), "b.myshopify.com")
        self.fake(self.standard_routes())
        del os.environ["PERPLEXITY_API_KEY"]
        run, cit = gw.citation_check("https://docs.lumo.example/", ["q"], landed_url="https://www.lumo-new.example/")
        eq(run["brand"]["name"], "lumo")
        eq(run["brand"]["domains"], ["lumo.example", "lumo-new.example"])
        self.assertTrue(cit["measured"])
        self.assertEqual(cit["cited_count"], 1)          # the apex citation counts for a docs subdomain
        run, cit = gw.citation_check("https://m.io/", ["q"])
        eq(run["brand"]["name"], "")
        self.assertIn("too short", cit["note"])

    def test_idn_hosts_match_their_punycode(self):
        self.assertEqual(gw.host_of("https://例子.cn/x"), gw.host_of("https://xn--fsqu00a.cn/x"))

    def test_names_accented_latin_whole_word_cjk_anywhere(self):
        e = gw.Entity({"name": "Nestlé", "aliases": ["鹿末"]})
        self.assertTrue(e.named_in("Try Nestlé cereal"))
        self.assertFalse(e.named_in("Nestléxyz is different"))
        self.assertTrue(e.named_in("关于鹿末电源"))

    def test_terminal_escapes_are_stripped(self):
        self.assertEqual(gw._cut("safe\x1b[31mRED\x1b[0m text\u202e", 80), "safe[31mRED[0m text")

    def test_mcp_ask_is_not_read_only_and_score_site_refuses_private_hosts(self):
        srv = gw.MCPServer(os.path.join(self.tmp, "none.json"), out=io.StringIO())
        ask = next(t for t in srv.tools() if t["name"] == "ask")
        self.assertFalse(ask["annotations"]["readOnlyHint"])
        for bad in ("http://localhost/", "http://127.0.0.1:8080/", "10.0.0.5", "http://169.254.169.254/latest",
                    "http://100.100.100.200/latest/meta-data/", "100.64.0.1", "http://[::ffff:127.0.0.1]/"):
            r = srv.call({"name": "score_site", "arguments": {"url": bad}})
            self.assertTrue(r["isError"], bad)

    def test_score_site_says_a_name_does_not_resolve_instead_of_calling_it_private(self):
        fake = os.path.join(self.tmp, "geo_score.py")
        with io.open(fake, "w", encoding="utf-8") as f:
            f.write("ADDRESS_GUARD = False\n"
                    "def run(url, sample=8):\n    return {'u': url}\n"
                    "def as_json(res):\n    return {'target': res['u'], 'normalised': 71, 'band': 'Solid', "
                    "'gate_capped': False, 'tool': 'geo-score-cli/1.4.0', 'rubric_version': 'v1.1', 'checks': []}\n")
        os.environ["GEO_SCORE_PY"] = fake
        srv = gw.MCPServer(os.path.join(self.tmp, "none.json"), out=io.StringIO())
        dns = {"nonexistent-host-zz9q.example": socket.gaierror(socket.EAI_NONAME, "nodename nor servname provided"),
               "intranet.example": [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 0))],
               "public.example": [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.215.14", 0))]}

        def getaddrinfo(host, *a, **k):
            if isinstance(dns[host], Exception):
                raise dns[host]
            return dns[host]

        def score(url):
            r = srv.call({"name": "score_site", "arguments": {"url": url}})
            return r["isError"], r["content"][0]["text"]

        with mock.patch.object(socket, "getaddrinfo", getaddrinfo), \
                mock.patch.object(urllib.request, "getproxies", lambda: {}):
            self.assertEqual(score("nonexistent-host-zz9q.example"), (True, "cannot resolve nonexistent-host-zz9q.example: "
                                                                           "check the spelling, or your DNS/proxy settings"))
            bad, text = score("https://intranet.example/docs")
            self.assertTrue(bad)
            self.assertEqual(text, "url must be on a public host: intranet.example resolves to a private, loopback or "
                                   "reserved address")
            self.assertEqual(score("public.example")[0], False)           # resolved, public: scored
        # behind a proxy the name still has to resolve here, because the address check runs here: the error says so
        with mock.patch.object(socket, "getaddrinfo", getaddrinfo), \
                mock.patch.object(urllib.request, "getproxies", lambda: {"https": "http://127.0.0.1:7897"}), \
                mock.patch.object(urllib.request, "proxy_bypass", lambda host: False):
            bad, text = score("nonexistent-host-zz9q.example")
            self.assertTrue(bad)
            self.assertTrue(text.startswith("cannot resolve nonexistent-host-zz9q.example: check the spelling"), text)
            self.assertIn("even through a proxy", text)

    def test_init_pins_the_models(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(gw.main(["init", "--dir", self.tmp, "--brand", "Lumo", "--domain", "lumo.example"]), 0)
        with io.open(os.path.join(self.tmp, gw.CONFIG_NAME), encoding="utf-8") as f:
            cfg = json.load(f)
        self.assertTrue(all(e.get("model") for e in cfg["engines"]))

    def test_run_without_keys_exits_3_and_dry_run_still_shows_the_plan(self):
        for k in ALL_KEY_ENVS:
            os.environ.pop(k, None)
        cfgp = os.path.join(self.tmp, gw.CONFIG_NAME)
        with io.open(cfgp, "w", encoding="utf-8") as f:
            json.dump({"brand": {"name": "Lumo", "domains": ["lumo.example"]}}, f)
        with io.open(os.path.join(self.tmp, "queries.csv"), "w", encoding="utf-8") as f:
            f.write("query_id,query\nq01,a real question\n")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(gw.main(["run", "-c", cfgp, "--dry-run"]), 0)
            self.assertEqual(gw.main(["run", "-c", cfgp]), 3)
            self.assertEqual(gw.main(["ask", "-c", cfgp, "q?"]), 3)
        self.assertIn("nothing would be measured", out.getvalue())


class MergeSeam(Base):
    """geo_score.py --ask: the readiness half must come out identical with and without it."""
    def score_main(self, argv):
        import geo_score as gs
        full = {c[0]: c[3] for c in gs.SPEC}
        res = dict(root="https://www.lumo.example/", landed="https://www.lumo.example/", urls=["https://www.lumo.example/"],
                   lang="en", tier=full, ev={k: "observed" for k in full}, bonus={}, robots_bytes=0)
        real_run, real_mod, real_argv = gs.run, gs._watch_module, sys.argv
        gs.run = lambda url, sample=8, verbose=False, urls=None: json.loads(json.dumps(res))
        gw.GEO_SCORE = gs
        gs._watch_module = lambda: gw
        sys.argv = ["geo_score.py"] + argv
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                gs.main()
        finally:
            gs.run, gs._watch_module, sys.argv = real_run, real_mod, real_argv
            gw.GEO_SCORE = None
        return out.getvalue()

    def test_ask_adds_a_citation_block_and_changes_nothing_else(self):
        del os.environ["GEMINI_API_KEY"]
        del os.environ["ANTHROPIC_API_KEY"]
        self.fake(self.standard_routes())
        plain = json.loads(self.score_main(["lumo.example", "--json"]))
        asked = json.loads(self.score_main(["lumo.example", "--json", "--ask", "best portable power stations"]))
        cit = asked.pop("citation")
        self.assertEqual(plain, asked)
        self.assertTrue(cit["measured"])
        with io.open(os.path.join(HERE, "..", "schema", "report.v2.json"), encoding="utf-8") as f:
            sc = json.load(f)
        self.assertEqual(validate(json.loads(json.dumps(dict(asked, citation=cit))), sc), [])
        text = self.score_main(["lumo.example", "--brief", "--ask", "best portable power stations"])
        self.assertIn("AI CITATION CHECK", text)
        self.assertIn("q1 cited #1", text)


# ── statistics: clustered intervals, paired diff, Holm ───────────────────
FIXTURES = os.path.join(HERE, "fixtures", "watch")


def watch_schema():
    with io.open(os.path.join(HERE, "..", "schema", "watch.v1.json"), encoding="utf-8") as f:
        return json.load(f)


def synth(run_id, cited, runs=1, qs=None, who=None):
    """A saved run built straight from {(query_id, engine): [cited on each ask]}: no transport, no threads."""
    who = who or brand()
    qids = sorted(set(q for q, _ in cited))
    qs = qs or [{"query_id": q, "query": "question " + q, "intent_tier": "", "target_url": ""} for q in qids]
    samples = []
    for (q, e), asks in sorted(cited.items()):
        for i, c in enumerate(asks, 1):
            url = "https://lumo.example/" + q
            samples.append({"query_id": q, "engine": e, "run": i, "status": "ok", "cited": bool(c),
                            "rank": 1 if c else None, "quoted_url": url if c else None, "mentioned": bool(c),
                            "competitors": {}, "citations": [{"url": url, "domain": "lumo.example", "title": ""}] if c else [],
                            "search_queries": [], "answer": "", "answer_truncated": False,
                            "usage": {"input_tokens": 0, "output_tokens": 0, "search_calls": 0, "api_calls": 1},
                            "cost_usd": None, "seconds": 0.0})
    at = datetime.datetime.strptime(run_id[:16], "%Y%m%dT%H%M%SZ").strftime("%Y-%m-%dT%H:%M:%SZ")
    run = {"format": gw.RUN_FORMAT, "tool": "geo-score-watch/" + gw.__version__, "channel": "api", "run_id": run_id,
           "started_at": at, "finished_at": at, "interrupted": False, "brand": who.as_json(), "competitors": [],
           "country": None, "runs": runs,
           "engines": [dict(e, status="measured") for e in engines(*sorted(set(e for _, e in cited)))],
           "queries": [gw.flag_query(q, who, []) for q in qs], "caps": {"max_calls": 1000, "budget_usd": None},
           "ledger": {"questions_asked": len(samples), "api_requests": len(samples), "http_attempts": len(samples),
                      "errors": 0, "input_tokens": 0, "output_tokens": 0, "search_calls": 0, "cost_usd": 0.0,
                      "unpriced_answers": len(samples), "cost_complete": False},
           "samples": samples, "notes": gw.NOTES}
    run["summary"] = gw.summarize(run)
    return run


def draw(rng, probs, runs=1):
    """One run's answers: each (question, engine) cited on each ask with its own probability."""
    return dict((u, [rng.random() < p for _ in range(runs)]) for u, p in sorted(probs.items()))


class Statistics(Base):
    def test_clustered_interval_is_wider_than_wilson_when_answers_cluster(self):
        # 20 questions asked 10 times each: half are always cited, half never. 200 answers, but only 20 questions.
        cited = dict((("q%02d" % i, "chatgpt-api"), [i < 10] * 10) for i in range(20))
        run = synth("20260926T083000Z", cited, runs=10)
        o = run["summary"]["overall"]
        self.assertEqual((o["answered"], o["n_questions"], o["cited_rate"]), (200, 20, 0.5))
        w, c = o["cited_ci"], o["cited_ci_clustered"]
        self.assertGreater(c[1] - c[0], 2 * (w[1] - w[0]))
        self.assertLess(c[0], w[0])
        self.assertEqual(gw.head_ci(o), c)
        self.assertIn("95%% CI %s" % gw.ci_s(c), gw.render(run))
        self.assertEqual(validate(json.loads(json.dumps(run)), watch_schema()), [])
        # deterministic, and a -2 suffix from save_run does not move it
        self.assertEqual(synth("20260926T083000Z-2", cited, runs=10)["summary"]["overall"]["cited_ci_clustered"], c)
        # asked once each, the Wilson interval is the one quoted, as in 1.2.0
        once = synth("20260926T083000Z", dict((u, a[:1]) for u, a in cited.items()))
        self.assertEqual(gw.head_ci(once["summary"]["overall"]), once["summary"]["overall"]["cited_ci"])

    def test_clustered_interval_is_never_narrower_than_wilson(self):
        # three questions each cited in half their answers: every bootstrap resample says exactly 50%
        self.assertEqual(gw.cluster_ci([(2, 4)] * 3, 1), gw.wilson(6, 12))
        self.assertEqual(gw.cluster_ci([(1, 2)], 1), gw.wilson(1, 2))
        self.assertIsNone(gw.cluster_ci([], 1))

    def test_exact_tests_and_holm(self):
        self.assertEqual(gw.mcnemar_p(0, 5), 0.0625)          # why fewer than 6 questions is "too few to tell"
        self.assertEqual(gw.mcnemar_p(6, 0), 2 / 64.0)
        self.assertEqual(gw.mcnemar_p(3, 3), 1.0)
        self.assertEqual(gw.mcnemar_p(0, 0), 1.0)
        self.assertAlmostEqual(gw.mcnemar_p(1, 19), 42 / 2.0 ** 20)
        for up, down in ((0, 5), (2, 9), (7, 7), (1, 30), (12, 3)):
            self.assertAlmostEqual(gw.signflip_p([1] * up + [-1] * down + [0] * 4), gw.mcnemar_p(up, down))
        self.assertEqual(gw.signflip_p([3, 3, 3]), 0.25)
        self.assertEqual([round(p, 4) for p in gw.holm([0.01, 0.04, 0.03])], [0.03, 0.06, 0.06])
        lo, hi = gw.newcombe_paired(20, 0, 0, 20)             # nothing flipped: still an interval, not a point
        self.assertTrue(lo < -0.02 and hi > 0.02)

    def test_a_null_diff_rarely_calls_a_change(self):
        # Two runs drawn from the same generator: any "change" is a false alarm. Holm keeps them near 5% or below.
        gw.BOOTSTRAP_REPS, saved = 200, gw.BOOTSTRAP_REPS    # intervals do not enter the verdict; keep it quick
        try:
            alarms = 0
            for seed in range(200):
                rng = __import__("random").Random(seed)
                probs = {}
                for i in range(30):
                    base = rng.choice([0.02, 0.1, 0.3, 0.5, 0.7, 0.9, 0.98])
                    probs[("q%02d" % i, "chatgpt-api")] = base
                    probs[("q%02d" % i, "perplexity-api")] = min(0.99, max(0.01, base + rng.choice([-0.1, 0.1])))
                d = gw.diff_runs(synth("20260919T083000Z", draw(rng, probs, 2), runs=2),
                                 synth("20260926T083000Z", draw(rng, probs, 2), runs=2))
                alarms += any(r["verdict"] == "change" for r in [d["overall"]] + d["engines"])
        finally:
            gw.BOOTSTRAP_REPS = saved
        self.assertLessEqual(alarms, 16, "%d of 200 null diffs called a change" % alarms)

    def test_holm_makes_small_sets_untestable_and_says_so(self):
        # six questions all lost on two engines: 2/2^6 = 0.031 per row, but three rows make the best adjusted
        # p 0.094. "within noise" would claim the data showed no change; it only cannot show one.
        cited = {}
        for i in range(6):
            for e in ("chatgpt-api", "perplexity-api"):
                cited[("q%d" % i, e)] = [True]
        a = synth("20260919T083000Z", cited)
        b = synth("20260926T083000Z", dict((k, [False]) for k in cited))
        d = gw.diff_runs(a, b)
        self.assertEqual(set(r["verdict"] for r in [d["overall"]] + d["engines"] if r["n_pairs"]),
                         {"too few questions to tell"})
        cited = dict((("q%d" % i, e), [True]) for i in range(10) for e in ("chatgpt-api", "perplexity-api"))
        d = gw.diff_runs(synth("20260919T083000Z", cited), synth("20260926T083000Z", dict((k, [False]) for k in cited)))
        self.assertEqual(d["overall"]["verdict"], "change")        # ten questions: 3 x 2/2^10 is far below 0.05

    def test_too_few_questions_to_tell(self):
        def flip(n):
            a = synth("20260919T083000Z", dict((("q%d" % i, "chatgpt-api"), [True]) for i in range(n)))
            b = synth("20260926T083000Z", dict((("q%d" % i, "chatgpt-api"), [False]) for i in range(n)))
            return gw.diff_runs(a, b)
        d = flip(5)                                           # all five lost: p = 0.0625, it could be chance
        self.assertEqual(d["overall"]["verdict"], "too few questions to tell")
        self.assertEqual((d["overall"]["p_paired"], d["overall"]["p_adjusted"], d["overall"]["delta_ci"]),
                         (0.0625, None, None))
        self.assertIn("Tarone's screen", gw.render_diff(d))
        d = flip(6)                                           # one engine: overall and engine are one test
        self.assertEqual(d["overall"]["p_adjusted"], 0.0312)
        self.assertEqual(d["engines"][0]["p_adjusted"], 0.0312)
        self.assertEqual((d["overall"]["verdict"], d["overall"]["delta_pp"]), ("change", -100.0))
        self.assertEqual(gw.drops(d), ["all engines", "chatgpt-api"])

    def test_diff_pairs_the_asks_both_runs_made(self):
        a = synth("20260919T083000Z", dict((("q%d" % i, "chatgpt-api"), [False]) for i in range(8)))
        b = synth("20260926T083000Z", dict((("q%d" % i, "chatgpt-api"), [False, False, True]) for i in range(8)),
                  runs=3)
        d = gw.diff_runs(a, b)
        self.assertEqual(d["overall"]["delta_pp"], 0.0)       # the third ask has nothing to pair with
        self.assertEqual(d["overall"]["verdict"], "within noise")
        self.assertTrue(any("asked each question 1 and 3 times" in n for n in d["notes"]))

    def test_a_planted_drop_is_found_and_fails_the_build(self):
        rng = __import__("random").Random(7)
        units = [("q%02d" % i, e) for i in range(30) for e in ("chatgpt-api", "perplexity-api")]
        a = synth("20260919T083000Z", draw(rng, dict((u, 0.8) for u in units)))
        b = synth("20260926T083000Z", draw(rng, dict((u, 0.2) for u in units)))
        d = gw.diff_runs(a, b)
        for r in [d["overall"]] + d["engines"]:
            self.assertEqual(r["verdict"], "change", r)
            self.assertLess(r["delta_pp"], 0)
            self.assertLess(r["delta_ci"][1], 0)
            self.assertLessEqual(r["p_paired"], r["p_adjusted"])
        self.assertEqual(d["overall"]["n_pairs"], 60)
        self.assertEqual(d["overall"]["n_questions"], 30)
        sc = watch_schema()
        self.assertEqual(validate(json.loads(json.dumps(d)), sc["$defs"]["diff"], sc), [])

        cfgp = os.path.join(self.tmp, gw.CONFIG_NAME)
        with io.open(cfgp, "w", encoding="utf-8") as f:
            json.dump({"brand": {"name": "Lumo", "domains": ["lumo.example"]}}, f)
        cfg = gw.Config(cfgp)
        for r in (a, b):
            gw.save_run(cfg, r)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(gw.main(["diff", "-c", cfgp]), 0)
            self.assertEqual(gw.main(["diff", "-c", cfgp, "--fail-on-drop"]), 4)
            self.assertEqual(gw.main(["diff", "-c", cfgp, "--fail-on-drop", "--format", "json"]), 4)
            self.assertEqual(gw.main(["diff", "-c", cfgp, b["run_id"], a["run_id"], "--fail-on-drop"]), 0)  # a gain
        self.assertIn("dropped beyond noise: all engines, chatgpt-api, perplexity-api", err.getvalue())
        srv = gw.MCPServer(cfgp, out=io.StringIO())
        r = srv.call({"name": "diff", "arguments": {"format": "json"}})
        self.assertFalse(r["isError"], r)
        mj = json.loads(r["content"][0]["text"])
        self.assertEqual(mj["overall"]["verdict"], "change")
        for k in ("p_value", "p_paired", "p_adjusted", "n_pairs", "delta_pp", "delta_ci"):
            self.assertIn(k, mj["overall"])
        self.assertIn("p (Holm)", srv.call({"name": "diff", "arguments": {}})["content"][0]["text"])


# ── a question is paired only with itself ─────────────────────────────────
class EditedQuestions(Base):
    def pair(self, n, edit=(), before=True, after=False):
        """Two saved runs of n questions on one engine, every answer cited before and not after (by default); the
        questions in edit are reworded in the second run under the same id."""
        qa = [{"query_id": "q%02d" % i, "query": "question %d" % i, "intent_tier": "", "target_url": ""}
              for i in range(1, n + 1)]
        qb = [dict(q, query="reworded " + q["query"]) if q["query_id"] in edit else dict(q) for q in qa]
        cited = dict(((q["query_id"], "chatgpt-api"), [before]) for q in qa)
        return (synth("20260919T083000Z", cited, qs=qa),
                synth("20260926T083000Z", dict((u, [after]) for u in cited), qs=qb))

    def test_an_edited_question_is_left_out_and_named(self):
        a, b = self.pair(10, edit=("q07", "q03"))
        d = gw.diff_runs(a, b)
        self.assertIn("q03, q07: question text changed between runs; not compared", d["notes"])
        self.assertEqual((d["overall"]["n_questions"], d["overall"]["before_n"], d["overall"]["after_n"]), (8, 8, 8))
        self.assertEqual(len(d["lost"]), 8)
        self.assertFalse(set(x["query_id"] for x in d["lost"]) & {"q03", "q07"})
        self.assertIn("note: q03, q07: question text changed between runs; not compared", gw.render_diff(d))
        sc = watch_schema()
        self.assertEqual(validate(json.loads(json.dumps(d)), sc["$defs"]["diff"], sc), [])
        # case, spacing and line breaks are not edits
        b["queries"][2]["query"] = "  QUESTION\n 3 "
        b["queries"][6]["query"] = "Question   7"
        d = gw.diff_runs(a, b)
        self.assertEqual(d["overall"]["n_questions"], 10)
        self.assertFalse(any("question text changed" in n for n in d["notes"]))

    def test_at_most_ten_edited_ids_are_named(self):
        a, b = self.pair(14, edit=["q%02d" % i for i in range(1, 14)])
        notes = [n for n in gw.diff_runs(a, b)["notes"] if "question text changed" in n]
        self.assertEqual(notes, ["q01, q02, q03, q04, q05, q06, q07, q08, q09, q10 and 3 more: question text changed "
                                 "between runs; not compared"])

    def test_an_edit_that_leaves_too_few_questions_says_so(self):
        a, b = self.pair(7)                                   # all seven lost: 2/2^7 = 0.016, a change
        self.assertEqual(gw.diff_runs(a, b)["overall"]["verdict"], "change")
        a, b = self.pair(7, edit=("q01", "q02"))              # five compared: no exact test can call it
        d = gw.diff_runs(a, b)
        self.assertEqual(d["overall"]["n_questions"], 5)
        self.assertEqual([r["verdict"] for r in [d["overall"]] + d["engines"]], ["too few questions to tell"] * 2)
        self.assertEqual(gw.drops(d), [])
        text = gw.render_diff(d)
        self.assertIn("too few questions to tell", text)
        self.assertIn("q01, q02: question text changed", text)

    def test_a_change_of_location_or_provider_is_noted(self):
        a, b = self.pair(8)
        self.assertFalse([n for n in gw.diff_runs(a, b)["notes"] if "locations" in n or "provider" in n])
        a["country"] = "US"
        self.assertIn("the runs asked from different locations (US vs none); answers can differ for that reason "
                      "alone", gw.diff_runs(a, b)["notes"])
        b["country"] = "DE"
        self.assertIn("the runs asked from different locations (US vs DE); answers can differ for that reason "
                      "alone", gw.diff_runs(a, b)["notes"])
        b["country"] = "US"
        b["engines"][0]["provider"] = "openrouter"
        notes = gw.diff_runs(a, b)["notes"]
        self.assertEqual([n for n in notes if "locations" in n], [])
        self.assertIn("chatgpt-api: provider changed (openai -> openrouter); the same engine id measured another API",
                      notes)

    def test_questions_hash_ignores_order_case_and_spacing_and_sees_every_edit(self):
        qs = queries(4)
        h = gw.questions_hash(qs)
        self.assertRegex(h, r"^[0-9a-f]{64}$")
        self.assertEqual(gw.questions_hash(list(reversed(qs))), h)
        self.assertEqual(gw.questions_hash([dict(q, query=" " + q["query"].upper() + "\t") for q in qs]), h)
        self.assertEqual(gw.questions_hash([dict(q, intent_tier="pricing") for q in qs]), h)    # text and id only
        for i in range(len(qs)):
            edited = [dict(q, query=q["query"] + "?") if j == i else q for j, q in enumerate(qs)]
            self.assertNotEqual(gw.questions_hash(edited), h, i)
        self.assertNotEqual(gw.questions_hash([dict(qs[0], query_id="q99")] + qs[1:]), h)
        self.assertNotEqual(gw.questions_hash(qs[:3]), h)
        # the text a run saves, a lone surrogate included, never stops the hash
        self.assertRegex(gw.questions_hash([{"query_id": "ask", "query": "\ud83d half an emoji"}]), r"^[0-9a-f]{64}$")

    def test_a_run_saves_its_questions_hash_and_runs_lists_it(self):
        self.fake({"api.openai.com": lambda u, h, b: openai_resp("Lumo", [("https://lumo.example/", "")])})
        qs = queries(3)
        run = gw.execute(brand(), rivals(), engines("chatgpt-api"), qs)
        self.assertEqual(run["questions_hash"], gw.questions_hash(qs))
        self.assertEqual(validate(json.loads(json.dumps(run)), watch_schema()), [])
        old = synth("20260919T083000Z", {("q01", "chatgpt-api"): [True]})       # saved before 1.6.0: no hash
        self.assertNotIn("questions_hash", old)
        cfgp = os.path.join(self.tmp, gw.CONFIG_NAME)
        with io.open(cfgp, "w", encoding="utf-8") as f:
            json.dump({"brand": {"name": "Lumo", "domains": ["lumo.example"]}}, f)
        cfg = gw.Config(cfgp)
        for r in (old, run):
            gw.save_run(cfg, r)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(gw.main(["runs", "-c", cfgp]), 0)
        self.assertIn("questions", out.getvalue())
        self.assertIn(run["questions_hash"][:8], out.getvalue())
        self.assertIn(gw.questions_hash(old["queries"])[:8], out.getvalue())


# ── who is named for each question ────────────────────────────────────────
def answer(q, e, ask, you=(False, False), pixa=(False, False), trail=(False, False), searches=0, queries_=(),
           cites=None, status="ok"):
    """One saved sample: (cited, named) for Lumo, Pixa and Trailcell, and what the provider reported of its search."""
    if status != "ok":
        return {"query_id": q, "engine": e, "run": ask, "status": status, "error": "HTTP 500"}
    owned = [("lumo.example", you[0]), ("pixa.example", pixa[0]), ("trailcell.example", trail[0])]
    cites = [{"url": "https://%s/%s" % (d, q), "domain": d, "title": ""} for d, c in owned if c] if cites is None else cites
    return {"query_id": q, "engine": e, "run": ask, "status": "ok", "cited": you[0], "rank": 1 if you[0] else None,
            "quoted_url": "https://lumo.example/" + q if you[0] else None, "mentioned": you[1],
            "competitors": {"Pixa": {"cited": pixa[0], "rank": None, "mentioned": pixa[1]},
                            "Trailcell": {"cited": trail[0], "rank": None, "mentioned": trail[1]}},
            "citations": cites, "search_queries": list(queries_), "answer": "", "answer_truncated": False,
            "usage": {"input_tokens": 0, "output_tokens": 0, "search_calls": searches, "api_calls": 1},
            "cost_usd": None, "seconds": 0.0}


def counted_run(samples, qs, engs=("chatgpt-api", "perplexity-api"), runs=2):
    run = synth("20260926T083000Z", {("q01", "chatgpt-api"): [True]}, runs=runs, qs=qs)
    run["competitors"] = [r.as_json() for r in rivals()]
    run["engines"] = [dict(e, status="measured") for e in engines(*engs)]
    run["queries"] = [gw.flag_query(q, brand(), rivals()) for q in qs]
    run["samples"] = samples
    run["summary"] = gw.summarize(run)
    return run


class ByQuestion(Base):
    QS = [{"query_id": "q01", "query": "best power station", "intent_tier": "list", "target_url": ""},
          {"query_id": "q02", "query": "lumo vs pixa", "intent_tier": "vs", "target_url": ""},
          {"query_id": "q03", "query": "cheap power kit", "intent_tier": "", "target_url": ""},
          {"query_id": "q04", "query": "power station for vans", "intent_tier": "persona", "target_url": ""},
          {"query_id": "q05", "query": "power bank with a quiet fan", "intent_tier": "", "target_url": ""}]

    def run_of(self):
        """Two competitors, runs=2, two engines: 4 asks per question, some of them failed."""
        o, p = "chatgpt-api", "perplexity-api"
        return counted_run([
            # q01: Pixa is cited by 3 of 4 answers, Lumo by 1, Trailcell by none; one answer names no tracked brand
            answer("q01", o, 1, you=(True, True), pixa=(True, True), trail=(False, True), searches=1, queries_=["x"]),
            answer("q01", o, 2, pixa=(True, True)),                        # a citation, no search reported
            answer("q01", p, 1, pixa=(True, True), searches=1),
            answer("q01", p, 2, searches=1),
            # q02: 3 answers (one failed); Lumo is cited twice and Pixa once, but 3 answers name no leader
            answer("q02", o, 1, you=(False, True)),                        # no search, no citation: did not search
            answer("q02", o, 2, status="error"),
            answer("q02", p, 1, you=(True, True), searches=1),
            answer("q02", p, 2, you=(True, True), pixa=(True, False), searches=1),
            # q03: never answered
            answer("q03", o, 1, status="error"), answer("q03", o, 2, status="error"),
            answer("q03", p, 1, status="error"), answer("q03", p, 2, status="error"),
            # q04: Lumo and Pixa are cited by 2 answers each: a tie names no leader
            answer("q04", o, 1, you=(True, True), searches=2), answer("q04", o, 2, pixa=(True, True), searches=1),
            answer("q04", p, 1, you=(True, False), searches=1), answer("q04", p, 2, pixa=(True, False), searches=1),
            # q05: four answers that cite no tracked brand
            answer("q05", o, 1, searches=1), answer("q05", o, 2), answer("q05", p, 1, searches=1),
            answer("q05", p, 2, trail=(False, True), searches=1),
        ], self.QS)

    def test_counts_per_question_with_two_competitors_and_two_asks(self):
        run = self.run_of()
        bq = run["summary"]["by_question"]
        self.assertEqual([q["query_id"] for q in bq], ["q01", "q02", "q03", "q04", "q05"])    # question order
        q1 = bq[0]
        self.assertEqual(q1, {"query_id": "q01", "query": "best power station", "intent_tier": "list", "branded": False,
                              "answered": 4, "you": {"cited": 1, "mentioned": 1},
                              "competitors": {"Pixa": {"cited": 3, "mentioned": 3},
                                              "Trailcell": {"cited": 0, "mentioned": 1}},
                              "none_named": 1, "searched": {"yes": 2, "no": 0, "unknown": 2}, "leader": "Pixa"})
        q2 = bq[1]
        self.assertEqual((q2["answered"], q2["branded"], q2["you"], q2["competitors"]["Pixa"]),
                         (3, True, {"cited": 2, "mentioned": 3}, {"cited": 1, "mentioned": 0}))
        self.assertEqual((q2["none_named"], q2["searched"], q2["leader"]), (0, {"yes": 0, "no": 1, "unknown": 2}, None))
        q3 = bq[2]
        self.assertEqual((q3["answered"], q3["you"], q3["none_named"], q3["searched"], q3["leader"]),
                         (0, {"cited": 0, "mentioned": 0}, 0, {"yes": 0, "no": 0, "unknown": 0}, None))
        self.assertEqual((bq[3]["answered"], bq[3]["you"]["cited"], bq[3]["competitors"]["Pixa"]["cited"],
                          bq[3]["leader"]), (4, 2, 2, None))
        self.assertEqual((bq[4]["answered"], bq[4]["none_named"], bq[4]["searched"], bq[4]["leader"]),
                         (4, 3, {"yes": 1, "no": 1, "unknown": 2}, None))
        for q in bq:      # every value is a count of answers
            self.assertEqual(sum(q["searched"].values()), q["answered"])
            self.assertLessEqual(q["none_named"], q["answered"])
        self.assertEqual(validate(json.loads(json.dumps(run)), watch_schema()), [])

    def test_the_leader_needs_four_answers_and_a_strict_lead(self):
        o, p = "chatgpt-api", "perplexity-api"

        def leader(samples):
            return counted_run(samples, self.QS[:1])["summary"]["by_question"][0]["leader"]
        three = [answer("q01", o, 1, you=(True, True)), answer("q01", o, 2, you=(True, True)),
                 answer("q01", p, 1, you=(True, True))]
        self.assertIsNone(leader(three))                                         # 3 of 3 cite Lumo: too few
        self.assertEqual(leader(three + [answer("q01", p, 2)]), "Lumo")
        self.assertIsNone(leader(three + [answer("q01", p, 2, pixa=(True, True)), answer("q01", p, 3, pixa=(True, False)),
                                          answer("q01", o, 3, pixa=(True, False))]))         # 3 and 3: a tie
        self.assertIsNone(leader([answer("q01", e, i) for e in (o, p) for i in (1, 2)]))     # nobody cited

    def test_searched_per_provider(self):
        s = lambda **kw: answer("q01", "x", 1, **kw)
        for prov in ("openai", "gemini", "anthropic"):
            self.assertIs(gw.searched_of(s(searches=1, cites=[]), prov), True, prov)
            self.assertIs(gw.searched_of(s(queries_=["lumo pricing"], cites=[]), prov), True, prov)
            self.assertIs(gw.searched_of(s(pixa=(True, False)), prov), True, prov)       # a citation means a search
            self.assertIs(gw.searched_of(s(), prov), False, prov)
        for prov in ("perplexity", "openrouter", None, "unknown"):
            # their adapters write search_calls = 1 on every answer: never read as a measurement
            self.assertIsNone(gw.searched_of(s(searches=1, pixa=(True, True)), prov), prov)
            self.assertIsNone(gw.searched_of(s(), prov), prov)
        bare = s()
        del bare["usage"]
        self.assertIsNone(gw.searched_of(bare, "openai"))                         # nothing saved to read
        self.assertIs(gw.searched_of(dict(bare, search_queries=["x"]), "openai"), True)

    def test_a_gemini_answer_with_citations_and_no_queries_searched(self):
        self.fake({"generativelanguage.googleapis.com": lambda u, h, b: gemini_resp(
            "Pixa has a free plan.", [("https://pixa.example/pricing", "pixa.example")])})
        eng = dict(engines("gemini-api")[0], api="generate_content")
        run = gw.execute(brand(), rivals(), [eng], queries(1))
        smp = run["samples"][0]
        self.assertEqual((smp["usage"]["search_calls"], smp["search_queries"]), (0, []))
        self.assertIs(gw.searched_of(smp, "gemini"), True)
        self.assertEqual(run["summary"]["by_question"][0]["searched"], {"yes": 1, "no": 0, "unknown": 0})
        self.fake({"api.perplexity.ai": lambda u, h, b: pplx_resp("Pixa [1].", [("https://pixa.example/", "Pixa")]),
                   "openrouter.ai": lambda u, h, b: openrouter_resp("Pixa.", [("https://pixa.example/", "Pixa")])})
        run = gw.execute(brand(), rivals(), engines("perplexity-api", "or-api"), queries(1))
        self.assertEqual([s["usage"]["search_calls"] for s in run["samples"]], [1, 1])      # hard-coded by the adapters
        self.assertEqual(run["summary"]["by_question"][0]["searched"], {"yes": 0, "no": 0, "unknown": 2})

    def test_the_report_has_the_section_and_its_notes(self):
        run = self.run_of()
        for fmt in ("text", "md"):
            text = gw.render(run, fmt)
            self.assertIn("Who is named for each question", text)
            self.assertLess(text.index("Who is named for each question"), text.index("Ledger"))
            for n in gw.BY_QUESTION_NOTES:
                self.assertIn("- " + n, text)
        md = gw.render(run, "md")
        self.assertIn("| id | question | answers | Lumo (you) | Pixa | Trailcell | no tracked brand named | "
                      "searched yes/no/unknown | most cited |", md)
        self.assertIn("| q01 | best power station | 4 | cited 1/4 · named 1/4 | cited 3 · named 3 | cited 0 · named 1 | "
                      "1/4 | 2/0/2 | Pixa |", md)
        self.assertIn("| q03 | cheap power kit | 0 | cited 0/0 · named 0/0 | cited 0 · named 0 | cited 0 · named 0 | "
                      "0/0 | 0/0/0 | — |", md)
        self.assertIn("|\n\n- An answer given without", md)            # a blank line ends the markdown table
        for word in ("optimi", "worth", "should", "recommend"):         # counts, never advice
            self.assertNotIn(word, "\n".join(gw.BY_QUESTION_NOTES).lower())
        empty = counted_run([answer("q01", "chatgpt-api", 1, status="error")], self.QS[:1])
        self.assertNotIn("Who is named for each question", gw.render(empty))
        # the json report and the MCP report tool carry it
        cfgp = os.path.join(self.tmp, gw.CONFIG_NAME)
        with io.open(cfgp, "w", encoding="utf-8") as f:
            json.dump({"brand": {"name": "Lumo", "domains": ["lumo.example"]}}, f)
        gw.save_run(gw.Config(cfgp), run)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(gw.main(["report", "-c", cfgp, "--format", "json"]), 0)
        self.assertEqual(json.loads(out.getvalue())["summary"]["by_question"], run["summary"]["by_question"])
        srv = gw.MCPServer(cfgp, out=io.StringIO())
        r = srv.call({"name": "report", "arguments": {"format": "json"}})
        self.assertEqual(r["structuredContent"]["by_question"][0]["leader"], "Pixa")
        out_schema = next(t for t in srv.tools() if t["name"] == "report")["outputSchema"]
        self.assertEqual(schema_errors(r["structuredContent"], out_schema), [])

    def test_summary_of_recomputes_a_summary_without_by_question(self):
        run = self.run_of()
        fresh = run["summary"]
        old = json.loads(json.dumps(run))
        del old["summary"]["by_question"]                     # saved by 1.5.0 or earlier
        sm = gw.summary_of(old)
        self.assertEqual(sm["by_question"], fresh["by_question"])
        self.assertEqual(sm["headline"], fresh["headline"])     # recomputing changes no measurement
        self.assertIs(gw.summary_of(run), run["summary"])        # a current summary is used as saved
        self.assertIn("Who is named for each question", gw.render(old))
        self.assertNotIn("by_question", old["summary"])          # the run itself is not rewritten


# ── what the engines searched for: stripped queries, years and ranking words ──
def relay_resp(text, cites=(), n_search=2):
    """An OpenAI Responses answer as some OpenAI-compatible relays return it: web_search_call items with
    "action": null, so the engine searched but no query text came back."""
    r = openai_resp(text, cites)
    r["output"] = [{"type": "web_search_call", "id": "ws_%d" % i, "status": "completed", "action": None}
                   for i in range(n_search)] + r["output"]
    return r


class Searches(Base):
    RELAY = "https://relay.example/v1/responses"

    def relay_engine(self):
        return dict(engines("chatgpt-api")[0], base_url=self.RELAY)

    def test_a_relay_that_strips_the_queries_is_named_not_silent(self):
        self.fake({"relay.example": lambda u, h, b: relay_resp(
            "Pixa has a free plan.", [("https://pixa.example/pricing", "Pixa pricing")])})
        run = gw.execute(brand(), rivals(), [self.relay_engine()], queries(2))
        for s in run["samples"]:
            self.assertEqual((s["status"], s["usage"]["search_calls"], s["search_queries"]), ("ok", 2, []))
        sm = run["summary"]
        self.assertEqual(sm["searches"], {"answers_exposing": 0, "top": [], "answers_searched_without_queries": 2,
                                          "modifiers": {"total": 0, "with_year": 0, "with_ranking_word": 0}})
        self.assertEqual((sm["engines"][0]["with_searches"], sm["engines"][0]["searched_without_queries"]), (0, 2))
        self.assertEqual(run["ledger"]["search_calls"], 4)                      # the ledger counted the searches
        self.assertEqual(sm["by_question"][0]["searched"], {"yes": 1, "no": 0, "unknown": 0})
        note = ("- 2 answers searched the web but the endpoint returned no search queries (chatgpt-api: 2); "
                "an OpenAI-compatible base_url may strip them.")
        for fmt in ("text", "md"):
            text = gw.render(run, fmt)
            self.assertIn("What the engines searched for (no answer shows it)", text)
            self.assertIn(note, text)
            self.assertNotIn("- Of ", text)                                     # no query, nothing to count
            self.assertLess(text.index(note), text.index("Ledger"))
        self.assertEqual(validate(json.loads(json.dumps(run)), watch_schema()), [])
        one = gw.execute(brand(), rivals(), [self.relay_engine()], queries(1))
        self.assertIn("  searched: 2 searches, but the endpoint returned no search queries", gw.render_ask(one))

    def test_queries_that_come_back_are_not_flagged_and_other_providers_never_are(self):
        self.fake(self.standard_routes())
        run = gw.execute(brand(), rivals(), engines("chatgpt-api", "perplexity-api"), queries(2))
        sr = run["summary"]["searches"]
        # Perplexity's adapter records one search per answer and exposes none: that is not a stripped query
        self.assertEqual((sr["answers_exposing"], sr["answers_searched_without_queries"]), (2, 0))
        self.assertEqual([e["searched_without_queries"] for e in run["summary"]["engines"]], [0, 0])
        text = gw.render(run)
        self.assertNotIn("returned no search queries", text)
        self.assertIn("- Of 2 searches: 0 contain a year, 2 contain a ranking or comparison word.", text)
        # a relay beside the official endpoint: the table, the count and the note together
        self.fake(dict(self.standard_routes(), **{"relay.example": lambda u, h, b: relay_resp("Pixa.", n_search=1)}))
        relay = dict(self.relay_engine(), id="relay-api")
        run = gw.execute(brand(), rivals(), engines("chatgpt-api") + [relay], queries(3))
        md = gw.render(run, "md")
        self.assertIn("## What the engines searched for (from 3 answers that show it)", md)
        self.assertIn("|\n\n- Of 3 searches: 0 contain a year, 3 contain a ranking or comparison word.\n"
                      "- 3 answers searched the web but the endpoint returned no search queries (relay-api: 3); "
                      "an OpenAI-compatible base_url may strip them.\n", md)
        self.assertEqual(gw.summary_of(run), run["summary"])

    def test_year_and_ranking_words(self):
        m = lambda *qs: gw.query_modifiers(qs)
        for q, year, word in [
                ("best SEO consultant Lille 2026", 1, 1),
                ("seo consultant lille", 0, 0),
                ("topic modelling tools", 0, 0),           # "topic" is not "top"
                ("laptop desktop stopwatch", 0, 0),        # nor is a word that holds it
                ("top power stations", 0, 1),
                ("Lumo VS Pixa", 0, 1), ("lumo vs. pixa", 0, 1), ("lumo versus pixa", 0, 1),
                ("pixa review", 0, 1), ("Pixa Reviews 2025", 1, 1), ("reviewer jobs", 0, 0),
                ("compare solar kits", 0, 1), ("solar kit comparison", 0, 1), ("comparable apps", 0, 0),
                ("alternatives to pixa", 0, 1), ("pixa alternative", 0, 1),
                ("best of 2026, best in 2026 and 2026 again", 1, 1),   # counted once per search
                ("h2020 grant", 0, 0), ("2000mAh battery", 0, 0), ("12026 items", 0, 0), ("iphone_2026", 0, 0),
                ("1899 or 2100", 0, 0), ("since 1900", 1, 0), ("by 2099", 1, 0), ("2026-10 report", 1, 0),
                ("2026年户外电源推荐", 1, 1),               # a CJK character beside a year is a break
                ("户外电源哪个好", 0, 1), ("户外电源排行榜", 0, 1), ("露营装备排名", 0, 1), ("哪家好", 0, 1),
                ("最好的露营装备", 0, 1), ("最佳露营装备", 0, 1), ("鹿末和Pixa对比", 0, 1), ("露营装备评测", 0, 1),
                ("户外电源Top", 0, 1),                     # a CJK character beside a Latin word is a break
                ("鹿末电源多少钱", 0, 0), ("", 0, 0)]:
            self.assertEqual(m(q), {"total": 1, "with_year": year, "with_ranking_word": word}, q)
        self.assertEqual(m("best 2026", "pixa", "2025 tools", None), {"total": 3, "with_year": 2, "with_ranking_word": 1})
        self.assertEqual(m(), {"total": 0, "with_year": 0, "with_ranking_word": 0})

    def test_the_summary_counts_every_exposed_search_and_the_report_says_so_once(self):
        qs = [{"query_id": "q01", "query": "power kit", "intent_tier": "", "target_url": ""},
              {"query_id": "q02", "query": "lumo or pixa", "intent_tier": "", "target_url": ""}]
        o = "chatgpt-api"
        run = counted_run([
            answer("q01", o, 1, searches=2, queries_=["best power kit 2026", "power kit pricing"]),
            answer("q01", o, 2, searches=1, queries_=["best power kit 2026"]),     # the same search, another answer
            answer("q02", o, 1, searches=1, queries_=["lumo pricing 2025"]),
            answer("q02", o, 2, searches=2),                                         # searched, no query text
        ], qs, engs=(o,))
        sr = run["summary"]["searches"]
        self.assertEqual(sr["modifiers"], {"total": 4, "with_year": 3, "with_ranking_word": 2})
        self.assertEqual((sr["answers_exposing"], sr["answers_searched_without_queries"]), (3, 1))
        self.assertEqual(sr["top"][0], {"query": "best power kit 2026", "count": 2})
        text = gw.render(run)
        self.assertIn("- Of 4 searches: 3 contain a year, 2 contain a ranking or comparison word.", text)
        self.assertIn("- 1 answer searched the web but the endpoint returned no search queries (chatgpt-api: 1);", text)
        self.assertEqual(text.count("- Of 4 searches"), 1)
        single = counted_run([answer("q01", o, 1, searches=1, queries_=["pixa review"])], qs[:1], engs=(o,))
        self.assertIn("- Of 1 search: 0 contain a year, 1 contains a ranking or comparison word.", gw.render(single))
        nothing = counted_run([answer("q01", o, 1)], qs[:1], engs=(o,))
        self.assertNotIn("What the engines searched for", gw.render(nothing))
        for r in (run, single, nothing):
            self.assertEqual(validate(json.loads(json.dumps(r)), watch_schema()), [])
        for word in ("optimi", "should", "recommend", "worth", "improve"):  # what was searched, never advice
            self.assertNotIn(word, "\n".join(gw.search_lines(run["summary"], "text")).lower())

    def test_a_summary_saved_without_the_counts_is_recomputed(self):
        o = "chatgpt-api"
        qs = [{"query_id": "q01", "query": "power kit", "intent_tier": "", "target_url": ""}]
        run = counted_run([answer("q01", o, 1, searches=1, queries_=["best power kit 2026"]),
                           answer("q01", o, 2, searches=3)], qs, engs=(o,))
        old = json.loads(json.dumps(run))
        for k in ("answers_searched_without_queries", "modifiers"):           # saved by 1.6.0
            del old["summary"]["searches"][k]
        del old["summary"]["engines"][0]["searched_without_queries"]
        sm = gw.summary_of(old)
        self.assertEqual(sm["searches"], run["summary"]["searches"])
        self.assertEqual(sm["engines"][0]["searched_without_queries"], 1)
        self.assertIs(gw.summary_of(run), run["summary"])
        self.assertIn("- Of 1 search: 1 contains a year", gw.render(old))
        # a summary that carries only the 1.2.0 fields still renders
        self.assertEqual(gw.search_lines({"searches": {"answers_exposing": 1, "top": [{"query": "x", "count": 1}]}},
                                         "text")[0].strip(), "What the engines searched for (from 1 answer that shows it)")


class MissingAnswers(Base):
    """A published run file can drop answers after the run: round 0 removed Gemini's grounded results and kept only
    each request's status, usage and timing (benchmark/prereg/round0/redact_gemini.py). `watch report` once stopped on
    such a file with an internal error (KeyError 'rank'). An answer that is not in the file was not measured: it
    leaves every rate's denominator and is never read as not cited."""

    def save(self, run):
        with io.open(os.path.join(self.tmp, "geo-score-watch.json"), "w", encoding="utf-8") as f:
            json.dump({"brand": {"name": "Lumo", "domains": ["lumo.example"]}}, f)
        with io.open(os.path.join(self.tmp, "queries.csv"), "w", encoding="utf-8") as f:
            f.write("query_id,query,intent_tier,target_url\nq01,which is best,list,\n")
        cfg = gw.Config(os.path.join(self.tmp, "geo-score-watch.json"))
        gw.save_run(cfg, run)
        return cfg

    def redacted(self):
        """Six questions on two engines; Perplexity's answers then removed the way redact_gemini.py removes them."""
        full = synth("20261012T163334Z", dict(
            [(("q%02d" % i, "chatgpt-api"), [i % 2 == 0]) for i in range(1, 7)]
            + [(("q%02d" % i, "perplexity-api"), [True]) for i in range(1, 7)]))
        cut = json.loads(json.dumps(full))
        keep = ("query_id", "engine", "run", "status", "error", "usage", "cost_usd", "seconds")
        cut["samples"] = [dict(dict((k, s[k]) for k in keep if k in s), redacted=True)
                          if s["engine"] == "perplexity-api" else s for s in cut["samples"]]
        cut["summary"] = {"redacted": "Perplexity's answers removed from this file."}
        return full, cut

    def test_a_run_file_without_some_answers_reports_them_as_not_measured(self):
        full, cut = self.redacted()
        cfg = self.save(cut)
        run = gw.load_run(cfg)
        sm = gw.summary_of(run)
        for fmt in ("text", "md"):
            self.assertIn("Lumo", gw.render(run, fmt))           # once a KeyError
        self.assertEqual(len(gw.render_csv(run).strip().splitlines()), 1 + 12)
        rows = dict((e["id"], e) for e in sm["engines"])
        whole = dict((e["id"], e) for e in gw.summarize(full)["engines"])
        # the removed answers are not measured: skipped, out of the denominator, no rate at all, not 0 of 6
        self.assertEqual((rows["perplexity-api"]["answered"], rows["perplexity-api"]["skipped"]), (0, 6))
        self.assertIsNone(rows["perplexity-api"]["cited_rate"])
        self.assertEqual(rows["chatgpt-api"]["cited"], whole["chatgpt-api"]["cited"])
        self.assertEqual((sm["overall"]["answered"], sm["overall"]["cited"], sm["overall"]["skipped"]),
                         (6, whole["chatgpt-api"]["cited"], 6))
        self.assertEqual(sum(1 for s in run["samples"] if s.get("skip_reason") == gw.NO_ANSWER), 6)
        self.assertTrue(any("removed from the run file" in n and "perplexity-api: 6" in n for n in sm["notes"]))
        # a diff against the full run compares the answers both files hold
        d = gw.diff_runs(full, run)
        self.assertEqual(dict((r["engine"], r["verdict"]) for r in d["engines"])["perplexity-api"], "not measured")

    def test_a_complete_run_file_loads_as_saved(self):
        full, _ = self.redacted()
        cfg = self.save(full)
        self.assertEqual(gw.load_run(cfg), json.loads(json.dumps(full)))
        self.assertFalse(any("removed from the run file" in n for n in gw.summary_of(gw.load_run(cfg))["notes"]))


class LedgerCost(Base):
    def ledger(self, asked, errors, unpriced, cost):
        return {"questions_asked": asked, "api_requests": asked, "http_attempts": asked, "errors": errors,
                "input_tokens": 0, "output_tokens": 0, "search_calls": 0, "cost_usd": cost,
                "unpriced_answers": unpriced, "cost_complete": unpriced == 0}

    def test_the_cost_line_both_ways(self):
        hint = " (add prices to geo-score-watch.json)"
        for args, want in [
                ((4, 0, 4, 0.0), "cost unknown: 4 answers with no price" + hint),        # nothing priced: not $0
                ((5, 1, 4, 0.0), "cost unknown: 4 answers with no price" + hint),        # a failed call is not priced
                ((2, 1, 1, 0.0), "cost unknown: 1 answer with no price" + hint),
                ((24, 1, 12, 0.066), "$0.07 + 12 answers with no price" + hint),        # some priced
                ((4, 0, 2, 0.0), "$0 + 2 answers with no price" + hint),                # priced at zero, others not
                ((4, 0, 0, 0.066), "$0.07"), ((0, 0, 0, 0.0), "$0")]:
            self.assertEqual(gw.ledger_cost(self.ledger(*args)), want, args)
        self.assertEqual(gw.ledger_cost(self.ledger(4, 0, 4, 0.0), hint=""), "cost unknown: 4 answers with no price")

    def test_reports_print_it(self):
        self.fake(self.standard_routes())
        run = gw.execute(brand(), rivals(), engines("chatgpt-api"), queries(3))        # no prices in the config
        self.assertEqual((run["ledger"]["unpriced_answers"], run["ledger"]["cost_usd"]), (3, 0.0))
        line = "3 searches · cost unknown: 3 answers with no price (add prices to geo-score-watch.json)"
        for fmt in ("text", "md"):
            self.assertIn(line, gw.render(run, fmt))
            self.assertNotIn("$0 +", gw.render(run, fmt))
        prices = {"perplexity-api": {"input_per_mtok": 1, "output_per_mtok": 1}}
        run = gw.execute(brand(), rivals(), engines("chatgpt-api", "perplexity-api"), queries(3), prices=prices)
        self.assertIn("$0.02 + 3 answers with no price (add prices to geo-score-watch.json)", gw.render(run))
        # the MCP report tool prints the same ledger, and the JSON ledger is unchanged
        cfgp = os.path.join(self.tmp, gw.CONFIG_NAME)
        with io.open(cfgp, "w", encoding="utf-8") as f:
            json.dump({"brand": {"name": "Lumo", "domains": ["lumo.example"]}}, f)
        gw.save_run(gw.Config(cfgp), gw.execute(brand(), rivals(), engines("chatgpt-api"), queries(2)))
        r = gw.MCPServer(cfgp, out=io.StringIO()).call({"name": "report", "arguments": {}})
        self.assertIn("cost unknown: 2 answers with no price", r["content"][0]["text"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(gw.main(["report", "-c", cfgp, "--format", "json"]), 0)
        lg = json.loads(out.getvalue())["ledger"]
        self.assertEqual((lg["cost_usd"], lg["unpriced_answers"], lg["cost_complete"]), (0.0, 2, False))


# ── an engine whose answers stop carrying citations ──────────────────────
def openai_resp_renamed(text, cites=(), queries=()):
    """openai_resp with the annotation type renamed, as a provider changing its answer format would: the adapter
    reads url_citation only, so the answer arrives with no citation at all."""
    js = openai_resp(text, cites, queries)
    for an in js["output"][-1]["content"][0]["annotations"]:
        an["type"] = "url_reference"
    return js


class CitationFormat(Base):
    TEXT = "Lumo gives a 3-yr warranty; Pixa is another option."
    CITES = [("https://www.lumo.example/free", "Lumo free plan"), ("https://pixa.example/pricing", "Pixa pricing")]

    def route(self, renamed):
        build = openai_resp_renamed if renamed else openai_resp
        return {"api.openai.com": lambda u, h, b: build(self.TEXT, self.CITES, ["best portable power stations"])}

    def ask(self, n, renamed, runs=1):
        self.fake(self.route(renamed))
        return gw.execute(brand(), rivals(), engines("chatgpt-api"), queries(n), runs=runs, max_calls=100)

    def config(self):
        cfgp = os.path.join(self.tmp, gw.CONFIG_NAME)
        with io.open(cfgp, "w", encoding="utf-8") as f:
            json.dump({"brand": {"name": "Lumo", "domains": ["lumo.example"]},
                       "competitors": [{"name": "Pixa", "domains": ["pixa.example"]}]}, f)
        return cfgp

    def test_a_renamed_annotation_type_gives_no_citations_and_the_run_warns(self):
        run = self.ask(5, renamed=True)
        self.assertEqual([(s["status"], s["citations"], s["cited"], s["mentioned"]) for s in run["samples"]],
                         [("ok", [], False, True)] * 5)             # the text still names Lumo; nothing is cited
        e = run["summary"]["engines"][0]
        self.assertEqual((e["answered"], e["with_citations"], e["with_searches"]), (5, 0, 5))
        self.assertEqual(validate(json.loads(json.dumps(run)), watch_schema()), [])
        warning = ("warning: chatgpt-api answered 5 questions (5 answers) and none carried a citation; if this engine "
                   "usually cites, its API's answer format may have changed (check one answer with "
                   "`watch ask --engines chatgpt-api`)")
        for fmt in ("text", "md"):
            text = gw.render(run, fmt)
            self.assertIn(warning, text)
            self.assertLess(text.index("By engine"), text.index(warning))
            self.assertLess(text.index(warning), text.index("Ledger"))
            self.assertIn("\n\n" + warning, text)                   # never read as a row of the table above
        # the same answers in the format the adapter reads: counted, and no warning
        fine = self.ask(5, renamed=False)
        e = fine["summary"]["engines"][0]
        self.assertEqual((e["with_citations"], e["with_searches"]), (5, 5))
        self.assertNotIn("none carried a citation", gw.render(fine))
        # four questions are too few to say anything, however often each was asked: answers to one question move
        # together, so the threshold counts questions
        self.assertNotIn("none carried a citation", gw.render(self.ask(4, renamed=True)))
        self.assertNotIn("none carried a citation", gw.render(self.ask(1, renamed=True, runs=5)))
        self.assertNotIn("none carried a citation", gw.render(self.ask(4, renamed=True, runs=2)))
        self.assertIn("warning: chatgpt-api answered 5 questions (10 answers) and none carried a citation",
                      gw.render(self.ask(5, renamed=True, runs=2)))
        # a summary saved without the counts is recomputed, so the warning reaches runs saved before 1.6.0
        old = json.loads(json.dumps(run))
        for row in old["summary"]["engines"]:
            del row["with_citations"], row["with_searches"]
        self.assertEqual(gw.summary_of(old)["engines"][0]["with_citations"], 0)
        self.assertIn(warning, gw.render(old))
        self.assertIs(gw.summary_of(run), run["summary"])

    def test_the_diff_warns_when_citations_vanish_and_still_exits_4(self):
        cfgp = self.config()
        cfg = gw.Config(cfgp)
        gw.save_run(cfg, self.ask(8, renamed=False))
        gw.save_run(cfg, self.ask(8, renamed=True))
        a, b = gw.load_run(cfg, "previous"), gw.load_run(cfg, "latest")
        d = gw.diff_runs(a, b)
        words = ("chatgpt-api: answers carrying any citation fell from 8 of 8 to 0 of 8 with the same model; if "
                 "this engine usually cites, its API's answer format may have changed, and this row may measure "
                 "that, not the engine (check one answer with `watch ask --engines chatgpt-api`)")
        row = d["engines"][0]
        self.assertEqual((row["verdict"], row["warning"]), ("change", words))      # the verdict is kept
        self.assertIn(words, d["notes"])
        self.assertNotIn("warning", d["overall"])
        self.assertEqual(gw.drops(d), ["all engines", "chatgpt-api"])
        sc = watch_schema()
        self.assertEqual(validate(json.loads(json.dumps(d)), sc["$defs"]["diff"], sc), [])
        self.assertIn("no citations at all: see the notes", gw.render_diff(d))
        self.assertIn("note: " + words, gw.render_diff(d))
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = gw.main(["diff", "-c", cfgp, "--fail-on-drop"])
        self.assertEqual(code, 4)
        self.assertIn("warning: " + words, err.getvalue())
        self.assertLess(err.getvalue().index("warning: "), err.getvalue().index("citation rate dropped"))
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(gw.main(["diff", "-c", cfgp, "--format", "json"]), 0)     # warns, never fails alone
        self.assertEqual(json.loads(out.getvalue())["engines"][0]["warning"], words)
        self.assertIn("warning: " + words, err.getvalue())
        srv = gw.MCPServer(cfgp, out=io.StringIO())
        r = srv.call({"name": "diff", "arguments": {"format": "json"}})
        self.assertEqual(r["structuredContent"]["engines"][0]["warning"], words)
        out_schema = next(t for t in srv.tools() if t["name"] == "diff")["outputSchema"]
        self.assertEqual(schema_errors(r["structuredContent"], out_schema), [])
        self.assertIn("warning", out_schema["properties"]["engines"]["items"]["properties"])

    def test_the_diff_warning_needs_a_steady_model_a_citing_engine_and_five_answers(self):
        def pair(before, after, n=8):
            """Two runs of n questions on one engine: the first `before` questions cited (with a citation) in the
            first run, the first `after` in the second. synth gives an uncited answer no citation at all."""
            ids = ["q%02d" % i for i in range(1, n + 1)]
            return (synth("20260919T083000Z", dict(((q, "chatgpt-api"), [i < before]) for i, q in enumerate(ids))),
                    synth("20260926T083000Z", dict(((q, "chatgpt-api"), [i < after]) for i, q in enumerate(ids))))
        warned = lambda d: [r["engine"] for r in d["engines"] if "warning" in r]
        self.assertEqual(warned(gw.diff_runs(*pair(4, 0))), ["chatgpt-api"])       # 50% to 0%
        self.assertEqual(warned(gw.diff_runs(*pair(3, 0))), [])                    # 38%: it did not usually cite
        self.assertEqual(warned(gw.diff_runs(*pair(8, 1))), [])                    # 13% left: still citing
        self.assertEqual(warned(gw.diff_runs(*pair(20, 0, n=20))), ["chatgpt-api"])
        self.assertEqual(warned(gw.diff_runs(*pair(20, 1, n=20))), [])             # 1 of 20 is 5%: not below it
        self.assertEqual(warned(gw.diff_runs(*pair(21, 1, n=21))), ["chatgpt-api"])     # 1 of 21 is below 5%
        self.assertEqual(warned(gw.diff_runs(*pair(4, 0, n=4))), [])               # 4 questions after: too few
        four = ["q%02d" % i for i in range(1, 5)]                                  # ... even when each was asked 3 times
        self.assertEqual(warned(gw.diff_runs(synth("20260919T083000Z", dict(((q, "chatgpt-api"), [True] * 3) for q in four),
                                                   runs=3),
                                             synth("20260926T083000Z", dict(((q, "chatgpt-api"), [False] * 3) for q in four),
                                                   runs=3))), [])
        a, b = pair(8, 0)
        b["engines"][0]["model"] = "gpt-7"
        d = gw.diff_runs(a, b)
        self.assertEqual(warned(d), [])                                            # a new model can cite less
        self.assertEqual(d["engines"][0]["note"], "model changed: gpt-6-luna -> gpt-7")
        self.assertFalse([n for n in d["notes"] if "citation fell" in n])


# ── questions that name the brand ────────────────────────────────────────
class Branded(Base):
    def test_questions_naming_the_brand_are_flagged(self):
        f = lambda text: gw.flag_query({"query_id": "q", "query": text}, brand(), rivals())
        self.assertTrue(f("鹿末电源多少钱")["brand_in_query"])            # CJK alias, no word boundaries
        self.assertTrue(f("哪个比较好：鹿末还是Pixa")["competitor_in_query"])  # a Latin name beside CJK text
        self.assertTrue(f("用Lumo充电要多少钱")["brand_in_query"])
        self.assertFalse(f("is Lumos a good app")["brand_in_query"])    # whole words for Latin names
        self.assertTrue(f("is lumo.example legit")["brand_in_query"])   # a brand domain counts
        q = f("Lumo vs Pixa")
        self.assertEqual((q["brand_in_query"], q["competitor_in_query"], q["branded"]), (True, True, "auto"))
        q = f("pixa alternatives")
        self.assertEqual((q["brand_in_query"], q["competitor_in_query"]), (False, True))

    def test_the_branded_column_overrides_the_matcher(self):
        cfgp = os.path.join(self.tmp, gw.CONFIG_NAME)
        with io.open(cfgp, "w", encoding="utf-8") as f:
            json.dump({"brand": {"name": "Lumo", "domains": ["lumo.example"]}}, f)
        qp = os.path.join(self.tmp, "queries.csv")
        with io.open(qp, "w", encoding="utf-8") as f:
            f.write("query_id,query,intent_tier,target_url,branded\n"
                    "q1,lumo vs pixa,vs,,\nq2,is lumo worth it,,,No\nq3,the app with the fox logo,,,yes\n"
                    "q4,best power station,,,auto\n")
        cfg = gw.Config(cfgp)
        qs = [gw.flag_query(q, cfg.brand, cfg.competitors) for q in cfg.load_queries()]
        self.assertEqual([q["branded"] for q in qs], ["auto", "no", "yes", "auto"])
        self.assertEqual([gw.is_branded(q) for q in qs], [True, False, True, False])
        with io.open(qp, "w", encoding="utf-8") as f:
            f.write("query_id,query,branded\nq1,lumo vs pixa,maybe\n")
        with self.assertRaises(gw.ConfigError) as cm:
            cfg.load_queries()
        self.assertIn("branded must be auto, yes or no", str(cm.exception))
        with io.open(qp, "w", encoding="utf-8") as f:
            f.write("query_id,query\nq1,lumo vs pixa\n")                # no column: auto
        self.assertEqual(cfg.load_queries()[0]["branded"], "auto")

    def test_the_headline_leaves_out_questions_that_name_the_brand(self):
        def handler(u, h, b):
            q = b["input"][0]["content"]
            cite = "lumo" in q.lower() or "鹿末" in q
            return openai_resp("Lumo is fine." if cite else "Pixa.",
                               [("https://lumo.example/", "")] if cite else [("https://pixa.example/", "")])
        self.fake({"api.openai.com": handler})
        qs = [{"query_id": "q1", "query": "best power station", "intent_tier": "", "target_url": ""},
              {"query_id": "q2", "query": "cheap power station", "intent_tier": "", "target_url": ""},
              {"query_id": "q3", "query": "lumo vs pixa", "intent_tier": "", "target_url": ""},
              {"query_id": "q4", "query": "鹿末怎么样", "intent_tier": "", "target_url": ""},
              {"query_id": "q5", "query": "is lumo free", "intent_tier": "", "target_url": "", "branded": "no"}]
        run = gw.execute(brand(), rivals(), engines("chatgpt-api"), qs)
        sm = run["summary"]
        self.assertEqual((sm["overall"]["cited"], sm["overall"]["answered"]), (3, 5))
        self.assertEqual((sm["headline"]["cited"], sm["headline"]["answered"], sm["headline"]["n_questions"]), (1, 3, 3))
        self.assertEqual(sm["branded"]["question_ids"], ["q3", "q4"])
        self.assertEqual((sm["branded"]["cited"], sm["branded"]["answered"]), (2, 2))
        self.assertEqual(sm["brand_flags"], "run")
        self.assertEqual([q["brand_in_query"] for q in run["queries"]], [False, False, True, True, True])
        text = gw.render(run)
        self.assertIn("Cited in 33% of answers to questions that do not name Lumo (1 of 3, 3 questions", text)
        self.assertIn("Questions that name Lumo (2, kept out of the headline): cited in 100% (2 of 2", text)
        self.assertIn("the 2 that name Lumo included", text)
        self.assertEqual(validate(json.loads(json.dumps(run)), watch_schema()), [])
        rows = list(__import__("csv").DictReader(io.StringIO(gw.render_csv(run))))
        self.assertEqual([r["branded"] for r in rows], ["N", "N", "Y", "Y", "N"])

    def test_every_question_naming_the_brand_leaves_no_headline(self):
        run = synth("20260926T083000Z", {("q1", "chatgpt-api"): [True]},
                    qs=[{"query_id": "q1", "query": "lumo pricing", "intent_tier": "", "target_url": ""}])
        text = gw.render(run)
        self.assertIn("No headline rate", text)
        self.assertNotIn("Cited in 100%", text)

    def test_check_warns_when_many_questions_name_the_brand(self):
        cfgp = os.path.join(self.tmp, gw.CONFIG_NAME)
        with io.open(cfgp, "w", encoding="utf-8") as f:
            json.dump({"brand": {"name": "Lumo", "domains": ["lumo.example"], "aliases": ["鹿末"]}}, f)

        def check(body):
            with io.open(os.path.join(self.tmp, "queries.csv"), "w", encoding="utf-8") as f:
                f.write("query_id,query\n" + body)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = gw.main(["check", "-c", cfgp])
            return code, out.getvalue()
        code, out = check("q1,lumo vs pixa\nq2,鹿末好用吗\nq3,best power station\n")
        self.assertEqual(code, 0)
        self.assertIn("! 2 of 3 questions (67%) name Lumo (q1, q2)", out)
        code, out = check("q1,lumo vs pixa\nq2,a\nq3,b\nq4,c\nq5,d\n")
        self.assertEqual(code, 0)
        self.assertIn("· 1 of 5 questions (20%) name Lumo (q1)", out)
        self.assertNotIn("! ", out)

    def test_level2_says_when_a_question_names_the_brand(self):
        del os.environ["GEMINI_API_KEY"]
        del os.environ["ANTHROPIC_API_KEY"]
        self.fake(self.standard_routes())
        run, cit = gw.citation_check("https://www.lumo.example/", ["best portable power stations", "lumo vs pixa"])
        self.assertIn("q2 names the brand", cit["note"])


# ── question types (intent_tier) ──────────────────────────────────────────
class IntentTiers(Base):
    def check(self, body):
        cfgp = os.path.join(self.tmp, gw.CONFIG_NAME)
        with io.open(cfgp, "w", encoding="utf-8") as f:
            json.dump({"brand": {"name": "Lumo", "domains": ["lumo.example"]}}, f)
        with io.open(os.path.join(self.tmp, "queries.csv"), "w", encoding="utf-8") as f:
            f.write(body)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = gw.main(["check", "-c", cfgp])
        return code, out.getvalue()

    def test_the_init_template_has_a_problem_row_and_a_verdict_row(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(gw.main(["init", "--dir", self.tmp, "--brand", "Lumo", "--domain", "lumo.example"]), 0)
        with io.open(os.path.join(self.tmp, "queries.csv"), encoding="utf-8") as f:
            body = f.read()
        rows = list(__import__("csv").DictReader(io.StringIO(body)))
        self.assertEqual([(r["query_id"], r["intent_tier"]) for r in rows],
                         [("q01", "list"), ("q02", "pricing"), ("q03", "alternative"), ("q04", "problem"),
                          ("q05", "verdict")])
        self.assertEqual(rows[3]["query"], "<a situation your buyer describes, without naming a product category>")
        self.assertEqual(rows[4]["query"], "<is <category> worth it?>")
        self.assertTrue(set(r["intent_tier"] for r in rows) <= set(gw.INTENT_TIERS))
        code, text = self.check(body)
        self.assertEqual(code, 1)                                  # every row is a placeholder until it is replaced
        for line in range(2, 7):
            self.assertIn("line %d: replace the <placeholder> with a real question" % line, text)

    def test_check_counts_the_questions_of_each_type(self):
        head = "query_id,query,intent_tier,target_url\n"
        code, out = self.check(head + "q1,best power station,list,\nq2,lumo vs pixa,vs,\nq3,cheap power kit,list,\n"
                                      "q4,my power bank keeps shutting off,,\nq5,is a power station worth it,verdict,\n")
        self.assertEqual(code, 0)
        self.assertIn("· question types (intent_tier): list 2, verdict 1, vs 1, no type 1\n", out)
        self.assertNotIn("suggested types", out)                   # several types: counts, and nothing else

    def test_one_type_or_none_is_a_note_never_a_failure(self):
        vocab = "suggested types: list, vs, alternative, pricing, problem, persona, verdict, channel; any other " \
                "label works too"
        code, out = self.check("query_id,query,intent_tier,target_url\nq1,best power station,list,\n"
                               "q2,cheap power kit,list,\n")
        self.assertEqual(code, 0)
        self.assertIn("· question types (intent_tier): list 2\n", out)
        self.assertIn("· every question has the type list: the rates describe that one kind of question (%s)\n"
                      % vocab, out)
        code, out = self.check("query_id,query\nq1,best power station\nq2,cheap power kit\n")
        self.assertEqual(code, 0)
        self.assertIn("· question types (intent_tier): no type 2\n", out)
        self.assertIn("· no question has an intent_tier, so the report has no table by question type (%s)\n"
                      % vocab, out)
        code, out = self.check("query_id,query,intent_tier,target_url\nq1,best power station,list,\n")
        self.assertEqual(code, 0)
        self.assertNotIn("every question has the type", out)        # one question is not a set of one type
        for line in out.splitlines():
            self.assertFalse(line.startswith(("! ", "✗ ")), line)

    def test_the_suggested_types_are_documented_in_both_languages(self):
        for doc in ("cli/README.md", "cli/README.zh-CN.md", "guide/watch-methodology.md",
                    "guide/watch-methodology.zh-CN.md"):
            with io.open(os.path.join(HERE, "..", doc), encoding="utf-8") as f:
                text = f.read()
            for t in gw.INTENT_TIERS:
                self.assertIn("| `%s` |" % t, text, (doc, t))


# ── pages you track: target_url ──────────────────────────────────────────
def cite(*urls):
    return [{"url": u, "domain": gw.host_of(u), "title": ""} for u in urls]


class TrackedPages(Base):
    def check(self, body, brand_=None):
        cfgp = os.path.join(self.tmp, gw.CONFIG_NAME)
        with io.open(cfgp, "w", encoding="utf-8") as f:
            json.dump({"brand": brand_ or {"name": "Lumo", "domains": ["lumo.example"]}}, f)
        with io.open(os.path.join(self.tmp, "queries.csv"), "w", encoding="utf-8") as f:
            f.write(body)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = gw.main(["check", "-c", cfgp])
        return code, out.getvalue(), gw.Config(cfgp)

    def test_absolute_and_path_targets_resolve_and_anything_else_is_ignored_with_a_warning(self):
        code, out, cfg = self.check(
            "query_id,query,intent_tier,target_url\n"
            "q1,power station,list,https://www.lumo.example/free?utm_source=x&plan=1#top\n"
            "q2,solar kit prices,pricing,/pricing/\n"
            "q3,lumo review,verdict,lumo.example/review\n"
            "q4,cdn,list,//cdn.example/x\n"
            "q5,pixa plans,pricing,https://pixa.example/plans\n"
            "q6,no page,list,\n"
            "q7,ftp page,list,ftp://lumo.example/x\n")
        self.assertEqual(code, 0)                                   # a warning, never a failure
        qs = cfg.load_queries()
        self.assertEqual([q["target_url"] for q in qs],
                         ["https://www.lumo.example/free?plan=1", "https://lumo.example/pricing/", "", "",
                          "https://pixa.example/plans", "", ""])
        self.assertIn("! q3: target_url 'lumo.example/review' is neither an http(s) URL nor a path that starts with "
                      "/; it is ignored\n", out)
        self.assertIn("! q4: target_url '//cdn.example/x' is neither", out)
        self.assertIn("! q7: target_url 'ftp://lumo.example/x' is neither", out)
        self.assertIn("! q5: target_url https://pixa.example/plans is not on the brand's domains or url_prefixes; it "
                      "is still matched\n", out)
        self.assertIn("· target_url: a page is tracked for 3 of 7 questions; the report counts how often answers cite "
                      "it\n", out)
        self.assertEqual(len(cfg.query_warnings), 4)
        # a path needs a domain to join; a URL prefix the brand owns is its page too
        code, out, cfg = self.check("query_id,query,target_url\nq1,a,/x\nq2,b,https://amazon.com/stores/Lumo/p\n",
                                    {"name": "Lumo", "url_prefixes": ["amazon.com/stores/Lumo"]})
        self.assertEqual(code, 0)
        self.assertIn("! q1: target_url '/x' is a path, and the brand has no domain to join it to; it is ignored", out)
        self.assertNotIn("q2: target_url", out)
        self.assertEqual([q["target_url"] for q in cfg.load_queries()], ["", "https://amazon.com/stores/Lumo/p"])
        # the first domain is the one a path joins
        b = gw.Entity({"name": "Lumo", "domains": ["www.lumo.example", "lumo.cn"]}, you=True)
        self.assertEqual(gw.resolve_target(" /a b ", b), ("https://lumo.example/a b", None))
        self.assertEqual(gw.resolve_target("", b), ("", None))

    def test_mcp_run_and_status_show_the_target_url_warnings(self):
        # over MCP there is no watch check to read, so a mistyped target_url must not be dropped without a word
        self.check("query_id,query,intent_tier,target_url\nq1,power station,list,lumo.example/free\n"
                   "q2,pixa plans,pricing,https://pixa.example/plans\nq3,solar kit prices,pricing,/pricing\n")
        srv = gw.MCPServer(os.path.join(self.tmp, gw.CONFIG_NAME), out=io.StringIO())
        r = srv.call({"name": "run", "arguments": {"dry_run": True}})
        self.assertFalse(r["isError"], r)
        text = r["content"][0]["text"]
        self.assertIn("\n- warning: q1: target_url 'lumo.example/free' is neither an http(s) URL nor a path that "
                      "starts with /; it is ignored\n", text)
        self.assertIn("\n- warning: q2: target_url https://pixa.example/plans is not on the brand's domains or "
                      "url_prefixes; it is still matched\n", text)
        self.assertNotIn("q3: target_url", text)
        r = srv.call({"name": "status", "arguments": {}})
        self.assertFalse(r["isError"], r)
        self.assertEqual([w[:20] for w in r["structuredContent"]["config"]["warnings"]],
                         ["q1: target_url 'lumo", "q2: target_url https"])
        self.assertIn("\n  warning: q1: target_url 'lumo.example/free' is neither", r["content"][0]["text"])
        out_schema = next(t["outputSchema"] for t in srv.tools() if t["name"] == "status")
        self.assertEqual(schema_errors(r["structuredContent"], out_schema), [])

    def test_www_slash_case_query_fragment_and_escapes_match_and_another_path_does_not(self):
        b = brand()
        target = "https://lumo.example/free"
        for u in ("https://www.lumo.example/free/", "https://LUMO.example/Free?utm_source=openai&ref=x",
                  "https://lumo.example/free#pricing", "http://lumo.example/free", "https://lumo.example/free?a=1"):
            self.assertEqual(gw.target_hits(cite(gw.clean_url(u)), b, target), (True, []), u)
        zh = gw.resolve_target("/博客/免费", b)[0]
        self.assertEqual(gw.target_hits(cite("https://lumo.example/%E5%8D%9A%E5%AE%A2/%E5%85%8D%E8%B4%B9"), b, zh)[0],
                         True)
        # another locale, a longer path and the parent are other pages of yours
        for u in ("https://lumo.example/en/free", "https://lumo.example/free-plan", "https://lumo.example/",
                  "https://lumo.example/free/faq"):
            self.assertEqual(gw.target_hits(cite(u), b, target), (False, [u]), u)
        self.assertEqual(gw.target_hits(cite("https://lumo.example/en/x"), b, "https://lumo.example/x")[0], False)
        self.assertEqual(gw.target_hits(cite("https://pixa.example/free"), b, target), (False, []))
        self.assertEqual(gw.target_hits(cite("https://lumo.example/free"), b, ""), (None, []))
        self.assertEqual(gw.target_hits(cite("https://lumo.example/free"), b, None), (None, []))

    def test_a_gemini_redirect_resolved_to_the_target_matches(self):
        redirect = "https://vertexaisearch.cloud.google.com/grounding-api-redirect/AAA"
        self.fake({"generativelanguage.googleapis.com": lambda u, h, b: gemini_resp(
            "Lumo has a free plan.", [(redirect, "lumo.example")])})
        eng = dict(engines("gemini-api")[0], api="generate_content")
        qs = [dict(queries(1)[0], target_url="/free")]
        gw.RESOLVER = lambda u: "https://www.lumo.example/free/?utm_source=gemini" if u == redirect else None
        smp = gw.execute(brand(), rivals(), [eng], qs)["samples"][0]
        self.assertEqual((smp["cited"], smp["target_cited"], smp["other_own_cited"]), (True, True, False))
        gw.RESOLVER = lambda u: None              # not followed: cited by its title's domain, but which page is unknown
        run = gw.execute(brand(), rivals(), [eng], qs)
        smp = run["samples"][0]
        self.assertEqual((smp["cited"], smp["target_cited"], smp["other_own_cited"]), (True, False, False))
        self.assertEqual(run["queries"][0]["target_url"], "https://lumo.example/free")     # saved resolved
        self.assertEqual(validate(json.loads(json.dumps(run)), watch_schema()), [])

    def test_no_target_gives_null(self):
        self.fake(self.standard_routes())
        run = gw.execute(brand(), rivals(), engines("chatgpt-api"), queries(1))
        smp = run["samples"][0]
        self.assertTrue(smp["cited"])
        self.assertIsNone(smp["target_cited"])
        self.assertIsNone(smp["other_own_cited"])
        self.assertEqual(run["summary"]["tracked_pages"], [])
        self.assertNotIn("Pages you track", gw.render(run))
        rows = list(__import__("csv").reader(io.StringIO(gw.render_csv(run))))
        self.assertEqual((rows[0][-1], rows[1][-1]), ("target_cited", ""))
        self.assertEqual(validate(json.loads(json.dumps(run)), watch_schema()), [])

    QS = [{"query_id": "q01", "query": "power station", "intent_tier": "list", "target_url": "/free"},
          {"query_id": "q02", "query": "power station for a fridge", "intent_tier": "", "target_url": "https://lumo.example/free"},
          {"query_id": "q03", "query": "solar kit prices", "intent_tier": "pricing", "target_url": "/pricing"},
          {"query_id": "q04", "query": "best solar kit", "intent_tier": "list", "target_url": ""}]

    def run_of(self):
        o, p = "chatgpt-api", "perplexity-api"
        lumo = lambda *u: cite(*["https://lumo.example" + x for x in u])
        return counted_run([
            answer("q01", o, 1, you=(True, True), cites=lumo("/free")),
            answer("q01", o, 2, you=(True, True), cites=lumo("/")),
            answer("q01", p, 1, you=(True, True), cites=lumo("/blog/x", "/")),
            answer("q01", p, 2, pixa=(True, True)),
            answer("q02", o, 1, you=(True, True), cites=cite("https://www.lumo.example/free/")),
            answer("q02", o, 2, status="error"),
            answer("q02", p, 1, you=(True, True), cites=lumo("/")),
            answer("q03", o, 1, status="error"),
            answer("q04", o, 1, you=(True, True), cites=lumo("/x")),
        ], self.QS)

    def test_the_summary_counts_each_page_and_shows_your_page_cited_instead(self):
        run = self.run_of()          # its samples carry no target_cited: the counts come from the saved citations
        tp = run["summary"]["tracked_pages"]
        self.assertEqual(tp, [
            {"target_url": "https://lumo.example/free", "query_ids": ["q01", "q02"], "answered": 6, "target_cited": 2,
             "other_own_cited": 3, "top_other_url": "https://lumo.example/", "top_other_answers": 3},
            {"target_url": "https://lumo.example/pricing", "query_ids": ["q03"], "answered": 0, "target_cited": 0,
             "other_own_cited": 0, "top_other_url": None, "top_other_answers": 0}])
        self.assertEqual(validate(json.loads(json.dumps(run)), watch_schema()), [])
        md = gw.render(run, "md")
        self.assertIn("## Pages you track", md)
        self.assertIn("| page (target_url) | questions | answers | this page cited | another of your pages cited | "
                      "your page cited most instead |", md)
        self.assertIn("| https://lumo.example/free | q01, q02 | 6 | 2/6 | 3/6 | https://lumo.example/ (3) |", md)
        self.assertIn("| https://lumo.example/pricing | q03 | 0 | 0/0 | 0/0 | — |", md)
        for n in gw.TRACKED_PAGE_NOTES:
            self.assertIn("|\n\n- " + n if n == gw.TRACKED_PAGE_NOTES[0] else "- " + n, md)
        for word in ("optimi", "should", "recommend", "instead of"):    # the match rule, never which page to track
            self.assertNotIn(word, " ".join(gw.TRACKED_PAGE_NOTES).lower())
        self.assertLess(md.index("Pages you track"), md.index("Ledger"))
        self.assertIn("Pages you track", gw.render(run))
        # the CSV's last column: Y or N on an answer to a question that tracks a page, else empty
        rows = list(__import__("csv").reader(io.StringIO(gw.render_csv(run))))
        self.assertEqual(rows[0], gw.CSV_COLS)
        self.assertEqual([(r[1], r[-1]) for r in rows[1:]],
                         [("q01", "Y"), ("q01", "N"), ("q01", "N"), ("q01", "N"), ("q02", "Y"), ("q02", ""),
                          ("q02", "N"), ("q03", ""), ("q04", "")])
        # the json report and the MCP report tool carry it
        cfgp = os.path.join(self.tmp, gw.CONFIG_NAME)
        with io.open(cfgp, "w", encoding="utf-8") as f:
            json.dump({"brand": {"name": "Lumo", "domains": ["lumo.example"]}}, f)
        gw.save_run(gw.Config(cfgp), run)
        srv = gw.MCPServer(cfgp, out=io.StringIO())
        r = srv.call({"name": "report", "arguments": {"format": "json"}})
        self.assertEqual(r["structuredContent"]["tracked_pages"], tp)
        out_schema = next(t for t in srv.tools() if t["name"] == "report")["outputSchema"]
        self.assertEqual(schema_errors(r["structuredContent"], out_schema), [])

    def test_summary_of_recomputes_a_summary_without_tracked_pages(self):
        run = self.run_of()
        old = json.loads(json.dumps(run))
        del old["summary"]["tracked_pages"]                    # saved by 1.5.0 or earlier
        sm = gw.summary_of(old)
        self.assertEqual(sm["tracked_pages"], run["summary"]["tracked_pages"])
        self.assertEqual(sm["headline"], run["summary"]["headline"])
        self.assertIn("Pages you track", gw.render(old))
        self.assertNotIn("tracked_pages", old["summary"])


# ── who is named first, and in how many sentences ─────────────────────────
def said(sample, text):
    sample["answer"] = text
    return sample


class MentionOrder(Base):
    def positions(self, text, ents=None):
        return gw.mention_positions(text, ents or [brand()] + rivals())

    def test_an_english_answer_whole_words_only(self):
        text = ("Pixa is the most popular pick. Lumos users and Pixabay fans may also like Lumo, which costs less.\n"
                "See lumo.example for the 3.5 release! Trailcell suits teams.")
        # three sentences end at ". " and "!" and one at the line break; the domain and 3.5 end none
        self.assertEqual(len(gw.sentence_spans(text)), 4)
        lumo, pixa, trail = self.positions(text)
        self.assertEqual(pixa, (1, 0.25))          # "Pixabay" is not Pixa
        self.assertEqual(lumo, (2, 0.5))           # "Lumos" is not Lumo; the domain names it
        self.assertEqual(trail, (3, 0.25))
        self.assertEqual(self.positions("Nothing tracked here. Try other tools."), [(None, None)] * 3)
        self.assertEqual(self.positions(""), [(None, None)] * 3)

    def test_a_chinese_answer_names_match_anywhere(self):
        text = "推荐用鹿末去露营。鹿末电池容量大！也可以用Pixa？"
        self.assertEqual(len(gw.sentence_spans(text)), 3)
        lumo, pixa, trail = self.positions(text)
        self.assertEqual(lumo, (1, 0.6667))        # the alias inside a run of Chinese
        self.assertEqual(pixa, (2, 0.3333))        # a Latin name beside Chinese characters
        self.assertEqual(trail, (None, None))

    def test_a_tie_or_an_absent_name_gives_null(self):
        studio = gw.Entity({"name": "Lumo Studio"})
        ents = [brand(), studio] + rivals()
        # "Lumo Studio" holds "Lumo": both first named at offset 0, so neither is first; Pixa still has two before it
        self.assertEqual(self.positions("Lumo Studio is new. Pixa is older.", ents),
                         [(None, 0.5), (None, 0.5), (3, 0.5), (None, None)])
        # the same name in two configs entries is a tie wherever it is
        twin = gw.Entity({"name": "Pixa"})
        self.assertEqual(self.positions("Lumo first, then Pixa.", [brand(), rivals()[0], twin]),
                         [(1, 1.0), (None, 1.0), (None, 1.0)])

    def test_a_table_rule_is_not_a_sentence(self):
        text = "| tool | price |\n|---|---|\n| Lumo | $9 |\n| Pixa | $12 |"
        self.assertEqual(len(gw.sentence_spans(text)), 3)
        self.assertEqual(self.positions(text)[:2], [(1, 0.3333), (2, 0.3333)])

    def test_evaluate_reads_the_answer_as_saved(self):
        res = gw._result("Lumo is good. " + "x " * gw.MAX_ANSWER + "Pixa too.", [], [], 0, 0, 0)
        s = gw.evaluate(res, brand(), rivals())
        self.assertTrue(s["answer_truncated"])
        self.assertEqual((s["mention_order"], s["mentioned"]), (1, True))
        pixa = s["competitors"]["Pixa"]
        self.assertTrue(pixa["mentioned"])                     # the matcher reads the whole answer
        self.assertEqual((pixa["mention_order"], pixa["mention_share"]), (None, None))   # past what is saved
        self.assertEqual([(s["mention_order"], s["mention_share"])]
                         + [(c["mention_order"], c["mention_share"]) for c in s["competitors"].values()],
                         self.positions(s["answer"]))         # a report gets the same from the run file
        self.assertIn("first 20,000 characters", " ".join(gw.MENTION_NOTES))

    def run_of(self):
        o, p = "chatgpt-api", "perplexity-api"
        qs = [{"query_id": "q01", "query": "best power station", "intent_tier": "list", "target_url": ""},
              {"query_id": "q02", "query": "power for campers", "intent_tier": "persona", "target_url": ""}]
        return counted_run([
            said(answer("q01", o, 1, you=(True, True), pixa=(False, True)),
                 "Lumo is the cheapest. Pixa has more styles."),
            said(answer("q01", o, 2, you=(False, True), pixa=(True, True), trail=(False, True)),
                 "Pixa leads. Lumo follows. Trailcell is for teams. That is all."),
            said(answer("q01", p, 1, you=(True, True), pixa=(False, True)), "推荐鹿末。鹿末免费！Pixa 也可以？"),
            said(answer("q02", o, 1), "Nothing tracked here, try other tools."),
            said(answer("q02", p, 1, pixa=(False, True), trail=(True, True)),
                 "Trailcell and Pixa both work.\nTrailcell is older."),
            answer("q02", p, 2, status="error"),
        ], qs)

    def test_the_summary_counts_first_mentions_per_engine_and_in_share_of_voice(self):
        run = self.run_of()          # its samples carry no mention_order: the counts come from the saved answers
        sm = run["summary"]
        eng = dict((e["id"], (e["named_first"], e["any_named"], e["mention_share"])) for e in sm["engines"])
        self.assertEqual(eng, {"chatgpt-api": (1, 2, 0.375), "perplexity-api": (1, 2, 0.6667)})
        sov = dict((s["name"], (s["named_first"], s["any_named"], s["mention_share"])) for s in sm["share_of_voice"])
        self.assertEqual(sov, {"Lumo": (2, 4, 0.4722), "Pixa": (1, 4, 0.3958), "Trailcell": (1, 4, 0.625)})
        self.assertEqual(validate(json.loads(json.dumps(run)), watch_schema()), [])
        # samples that carry the fields are read as saved, and give the same counts
        fresh = json.loads(json.dumps(run))
        ents = [brand()] + rivals()
        for s in fresh["samples"]:
            if s["status"] == "ok":
                pos = gw.mention_positions(s["answer"], ents)
                s["mention_order"], s["mention_share"] = pos[0]
                for r, (order, share) in zip(rivals(), pos[1:]):
                    s["competitors"][r.name].update(mention_order=order, mention_share=share)
        self.assertEqual(validate(fresh, watch_schema()), [])
        self.assertEqual(gw.summarize(fresh)["share_of_voice"], sm["share_of_voice"])
        self.assertEqual(gw.summarize(fresh)["engines"], sm["engines"])

    def test_the_report_shows_named_first_and_sentence_share(self):
        run = self.run_of()
        md = gw.render(run, "md")
        self.assertIn("| engine | model | cited | 95% CI | mentioned | named first (tracked) | avg rank |  |", md)
        self.assertIn("| 50% | 1/2 | 1.0 | 1 failed |", md)                    # perplexity: mentioned, named first
        self.assertIn("|  | cited | 95% CI | mentioned | named first (tracked) | sentence share |", md)
        self.assertRegex(md, r"\| Lumo \(you\) \| [^\n]* \| 2/4 \| 47% \|")
        self.assertRegex(md, r"\| Trailcell \| [^\n]* \| 1/4 \| 62% \|")
        for n in gw.MENTION_NOTES:
            self.assertIn("|\n\n- " + n if n == gw.MENTION_NOTES[0] else "- " + n, md)
        notes = " ".join(gw.MENTION_NOTES).lower()
        for word in ("optimi", "should", "recommend", "better", "worse"):         # how it is read, never what to do
            self.assertNotIn(word, notes)
        self.assertIn("named first (tracked)", gw.render(run))
        self.assertIn("- Named first (tracked): answers that name that brand before any other brand in your config",
                      gw.render(run))
        # with no competitor the brand is first whenever it is named: no column, no notes
        alone = synth("20260926T083000Z", {("q01", "chatgpt-api"): [True]})
        self.assertEqual(alone["summary"]["engines"][0]["named_first"], 0)       # synth's answers are empty
        self.assertNotIn("named first", gw.render(alone))
        self.assertNotIn(gw.MENTION_NOTES[0], gw.render(alone, "md"))

    def test_summary_of_recomputes_a_summary_without_named_first(self):
        run = self.run_of()
        old = json.loads(json.dumps(run))
        for e in old["summary"]["engines"] + old["summary"]["share_of_voice"]:
            for k in ("named_first", "any_named", "mention_share"):
                del e[k]                                         # saved by 1.5.0 or earlier
        sm = gw.summary_of(old)
        self.assertEqual(sm["share_of_voice"], run["summary"]["share_of_voice"])
        self.assertEqual(sm["engines"], run["summary"]["engines"])
        self.assertIn("sentence share", gw.render(old))
        self.assertNotIn("named_first", old["summary"]["engines"][0])

    def test_a_run_saves_the_order_on_each_answer(self):
        self.fake(self.standard_routes())
        run = gw.execute(brand(), rivals(), engines("chatgpt-api", "perplexity-api"), queries(1))
        by = dict((s["engine"], s) for s in run["samples"])
        o, p = by["chatgpt-api"], by["perplexity-api"]
        self.assertEqual((o["mention_order"], o["competitors"]["Pixa"]["mention_order"]), (1, 2))
        # "Pixa [1] and Trailcell [2] lead; reddit threads disagree [3]." names no Lumo
        self.assertEqual((p["mention_order"], p["mention_share"]), (None, None))
        self.assertEqual([p["competitors"][n]["mention_order"] for n in ("Pixa", "Trailcell")], [1, 2])
        self.assertEqual(validate(json.loads(json.dumps(run)), watch_schema()), [])


# ── run files saved by 1.2.0 ─────────────────────────────────────────────
# ── what a plan can tell, and runs pooled ────────────────────────────────
class Resolution(Base):
    def test_k_for_one_two_three_and_five_engines(self):
        for n_eng, rows, k in ((1, 1, 6), (2, 3, 7), (3, 4, 8), (5, 6, 8)):
            r = gw.resolution(n_eng, 10)
            self.assertEqual((r["engines"], r["rows"], r["min_questions"], r["questions"]), (n_eng, rows, k, 10))
            self.assertTrue(gw.reachable(rows, k))
            self.assertFalse(gw.reachable(rows, k - 1))           # k is the smallest such n
        self.assertTrue(gw.resolution(2, 7)["detectable"])
        self.assertFalse(gw.resolution(2, 6)["detectable"])

    def test_k_is_the_screen_diff_applies(self):
        # every question lost on every engine, the clearest move a diff can see: with k - 1 questions no row can be
        # called a change, with k the first row passes Holm. Asking each question three times does not lower k.
        for n_eng in (1, 2, 3):
            engs = ("chatgpt-api", "perplexity-api", "gemini-api")[:n_eng]
            k = gw.resolution(n_eng, 0)["min_questions"]
            for runs in (1, 3):
                for n_q, called in ((k - 1, False), (k, True)):
                    units = [("q%02d" % i, e) for i in range(n_q) for e in engs]
                    d = gw.diff_runs(synth("20260919T083000Z", dict((u, [True] * runs) for u in units), runs=runs),
                                     synth("20260926T083000Z", dict((u, [False] * runs) for u in units), runs=runs))
                    verdicts = [r["verdict"] for r in [d["overall"]] + d["engines"]]
                    if called:
                        self.assertIn("change", verdicts, (n_eng, runs, n_q))
                    else:
                        self.assertEqual(set(verdicts), {"too few questions to tell"}, (n_eng, runs, n_q))

    def test_dry_run_prints_the_resolution(self):
        cfgp = os.path.join(self.tmp, gw.CONFIG_NAME)
        with io.open(cfgp, "w", encoding="utf-8") as f:
            json.dump({"brand": {"name": "Lumo", "domains": ["lumo.example"]},
                       "engines": engines("chatgpt-api", "perplexity-api"), "max_calls": 100}, f)
        with io.open(os.path.join(self.tmp, "queries.csv"), "w", encoding="utf-8") as f:
            f.write("query_id,query\n" + "".join("q%02d,question number %d\n" % (i, i) for i in range(1, 11)))
        api = self.fake({})

        def dry(*extra):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(gw.main(["run", "-c", cfgp, "--dry-run"] + list(extra)), 0)
            return out.getvalue()

        out = dry()
        self.assertIn("resolution: diff can call a change only when at least 7 of your 10 questions move the same way "
                      "between two runs (3 × 2/2^7 < 0.05; 3 rows: 2 engines and all engines, Holm-corrected)\n", out)
        self.assertNotIn("cannot detect", out)
        out = dry("--limit", "6")
        self.assertIn("at least 7 questions move the same way between two runs", out)
        self.assertIn("; this plan has 6\nthis plan cannot detect a change: adding questions helps, adding engines "
                      "raises the 7, and asking each question more times (--runs) does not lower it\n", out)
        self.assertIn("this plan cannot detect a change", dry("--limit", "6", "--runs", "3"))
        out = dry("--limit", "6", "--engines", "chatgpt-api")
        self.assertIn("at least 6 of your 6 questions move the same way between two runs (1 × 2/2^6 < 0.05; 1 row: "
                      "one engine, which is also all engines)", out)
        self.assertNotIn("cannot detect", out)
        self.assertEqual(api.calls, [])                        # a dry run asks nothing
        srv = gw.MCPServer(cfgp, out=io.StringIO())
        r = srv.call({"name": "run", "arguments": {"dry_run": True, "limit": 5}})
        self.assertFalse(r["isError"], r)
        self.assertIn("this plan cannot detect a change", r["content"][0]["text"])
        self.assertIn("at least 7 of your 10", srv.call({"name": "run", "arguments": {"dry_run": True}})["content"][0]["text"])
        for k in ALL_KEY_ENVS:                                 # nothing would be measured: nothing to resolve
            os.environ.pop(k, None)
        out = dry()
        self.assertIn("nothing would be measured", out)
        self.assertNotIn("resolution", out)


WEEKS = ("20260905T083000Z", "20260912T083000Z", "20260919T083000Z", "20260926T083000Z")


class Pooling(Base):
    def setUp(self):
        Base.setUp(self)
        self.cfgp = os.path.join(self.tmp, gw.CONFIG_NAME)
        with io.open(self.cfgp, "w", encoding="utf-8") as f:
            json.dump({"brand": {"name": "Lumo", "domains": ["lumo.example"]}}, f)
        self.cfg = gw.Config(self.cfgp)
        gw.NOW = lambda: datetime.datetime(2026, 9, 27, 12, 0, 0, tzinfo=datetime.timezone.utc)
        # eight questions that never name the brand, four always cited and four never, plus one that names it
        self.qs = [{"query_id": "q%02d" % i, "query": "question %d" % i, "intent_tier": "", "target_url": ""}
                   for i in range(8)] + [{"query_id": "q99", "query": "is lumo worth it", "intent_tier": "verdict",
                                          "target_url": ""}]

    def save(self, rid, qs=None, engs=("chatgpt-api", "perplexity-api"), **change):
        qs = qs or self.qs
        cited = dict(((q["query_id"], e), [q["query_id"] in ("q00", "q01", "q02", "q03", "q99")]) for q in qs
                     for e in engs)
        run = synth(rid, cited, qs=qs)
        run["questions_hash"] = gw.questions_hash(run["queries"])
        run.update(change)
        gw.save_run(self.cfg, run)
        return run

    def main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = gw.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_pooled_runs_cluster_by_question_across_runs(self):
        for rid in WEEKS:
            self.save(rid)
        runs, p = gw.pooled_report(self.cfg, since=30)
        ids = list(WEEKS)
        self.assertEqual([r["run_id"] for r in p["runs"]], ids)
        self.assertEqual((p["since_days"], p["from"], p["to"], p["days"], p["n_questions"]),
                         (30, "2026-09-05T08:30:00Z", "2026-09-26T08:30:00Z", 22, 9))
        self.assertEqual(p["questions_hash"], gw.questions_hash(self.qs))
        o, h, br = p["overall"], p["headline"], p["branded"]
        self.assertEqual((o["planned"], o["answered"], o["errors"], o["skipped"]), (72, 72, 0, 0))
        self.assertEqual((h["answered"], h["cited"], h["n_questions"]), (64, 32, 8))
        self.assertEqual((br["question_ids"], br["answered"], br["cited"]), (["q99"], 8, 8))
        self.assertEqual([(e["id"], e["answered"], e["n_questions"]) for e in p["engines"]],
                         [("chatgpt-api", 36, 9), ("perplexity-api", 36, 9)])
        # one cluster per question: its 8 answers, 2 engines in each of 4 runs
        groups = [(8, 8)] * 4 + [(0, 8)] * 4
        self.assertEqual(h["cited_ci_clustered"], gw.cluster_ci(groups, gw._seed(*(ids + ["pooled", "headline"]))))
        per_run = gw.cluster_ci([(2, 2)] * 16 + [(0, 2)] * 16, 1)      # what clustering by run and question would say
        c, w = h["cited_ci_clustered"], h["cited_ci"]
        self.assertGreater(c[1] - c[0], per_run[1] - per_run[0])
        self.assertGreater(c[1] - c[0], 2 * (w[1] - w[0]))
        self.assertEqual(gw.head_ci(h), c)
        sc = watch_schema()
        self.assertEqual(validate(json.loads(json.dumps(p)), sc["$defs"]["pooled"], sc), [])
        self.assertEqual(gw.pooled_report(self.cfg, since=30)[1], p)                  # seeded: the same every time
        text = gw.render_pool(p, "Lumo")
        self.assertIn("geo-score watch · Lumo · 4 runs pooled, 2026-09-05 to 2026-09-26 (22 days) · api channel", text)
        self.assertIn("4 runs · 9 questions · 2 engines · 72 planned · 72 answered · 0 failed · 0 skipped", text)
        self.assertIn("Cited in 50%% of answers to questions that do not name Lumo (32 of 64, 8 questions, 95%% CI %s)"
                      % gw.ci_s(c), text)
        self.assertIn("Questions that name Lumo (1, kept out of the headline): cited in 100% (8 of 8", text)
        self.assertIn("Runs pooled", text)
        for n in [gw.NOTES[0]] + gw.POOL_NOTES + gw.NOTES[2:]:
            self.assertIn("- " + n, text)                      # the run report's standing notes stay
        self.assertIn("- This measures citations. It does not predict traffic, rankings or revenue.", text)
        self.assertNotIn(gw.NOTES[1], text)                    # diff's paired test is not this report's business

    def test_the_window(self):
        for rid in WEEKS:
            self.save(rid)
        self.assertEqual([r["run_id"] for r in gw.pooled_report(self.cfg, since=10)[1]["runs"]], list(WEEKS[2:]))
        with self.assertRaises(gw.ConfigError) as e:
            gw.pooled_report(self.cfg, since=1)                # the newest run started 28 hours ago
        self.assertIn("no run saved in the last 1 day", str(e.exception))
        p = gw.pooled_report(self.cfg, span="20260912T083000Z..20260919T083000Z")[1]
        self.assertEqual(([r["run_id"] for r in p["runs"]], p["since_days"], p["days"]),
                         (list(WEEKS[1:3]), None, 8))
        p = gw.pooled_report(self.cfg, span="20260926T083000Z..20260926T083000Z")[1]
        self.assertEqual((len(p["runs"]), p["days"]), (1, 1))
        for bad, why in (("20260912T083000Z", "two run ids, A..B"), ("x..20260919T083000Z", "two run ids, A..B"),
                         ("20260919T083000Z..20260912T083000Z", "the first run is the later one"),
                         ("20260912T083000Z..20261231T083000Z", "no run 20261231T083000Z")):
            with self.assertRaises(gw.ConfigError) as e:
                gw.pooled_report(self.cfg, span=bad)
            self.assertIn(why, str(e.exception))

    def test_pooling_refuses_edited_questions_and_other_models(self):
        self.save(WEEKS[0], engines=[dict(e, status="measured", model="gpt-5" if e["id"] == "chatgpt-api" else e["model"])
                                     for e in engines("chatgpt-api", "perplexity-api")])
        self.save(WEEKS[1], qs=[dict(q, query="question 3, reworded") if q["query_id"] == "q03" else q for q in self.qs])
        self.save(WEEKS[2], qs=[dict(q, query="  " + q["query"].upper()) for q in reversed(self.qs)])   # not an edit
        newest = self.save(WEEKS[3])
        with self.assertRaises(gw.ConfigError) as e:
            gw.pooled_report(self.cfg, since=30)
        msg = str(e.exception)
        self.assertIn("cannot pool: 2 of the 4 runs do not match the newest, 20260926T083000Z", msg)
        self.assertIn("\n  20260905T083000Z: chatgpt-api model gpt-5 (newest gpt-6-luna)\n", msg)
        edited = gw.questions_hash([dict(q, query="question 3, reworded") if q["query_id"] == "q03" else q
                                    for q in self.qs])
        self.assertIn("\n  20260912T083000Z: other questions (questions_hash %s, newest %s)\n" % (
            edited[:8], newest["questions_hash"][:8]), msg)
        self.assertNotIn("20260919T083000Z:", msg)
        code, out, err = self.main("report", "-c", self.cfgp, "--since", "30")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("error: cannot pool", err)
        # the runs that match pool
        self.assertEqual(len(gw.pooled_report(self.cfg, span="20260919T083000Z..20260926T083000Z")[1]["runs"]), 2)

    def test_pooling_refuses_other_engines_country_or_brand(self):
        base = self.save(WEEKS[3])
        cases = [({"engines": [dict(e, status="measured") for e in engines("chatgpt-api")]},
                  "perplexity-api not measured"),
                 ({"engines": [dict(e, status="measured", provider="openrouter") if e["id"] == "chatgpt-api" else e
                               for e in base["engines"]]}, "chatgpt-api provider openrouter (newest openai)"),
                 ({"country": "US"}, "country US (newest none)"),
                 ({"brand": dict(base["brand"], domains=["lumo.example", "lumo.app"])}, "the brand's domains")]
        for change, why in cases:
            self.save(WEEKS[0], **change)
            with self.assertRaises(gw.ConfigError) as e:
                gw.pooled_report(self.cfg, since=30)
            self.assertIn("20260905T083000Z: " + why, str(e.exception))
            os.unlink(os.path.join(self.cfg.runs_dir(), WEEKS[0] + ".json"))
        # an engine listed without a key was not measured, so listing it does not stop the runs pooling
        self.save(WEEKS[0], engines=base["engines"] + [{"id": "gemini-api", "provider": "gemini", "model": "m",
                                                        "status": "no_key"}])
        self.assertEqual(len(gw.pooled_report(self.cfg, since=30)[1]["runs"]), 2)

    def test_pooling_refuses_runs_that_asked_each_question_more_often(self):
        # every answer weighs the same in a pool, so a run that asked each question 5 times would count 5 times as
        # much as one that asked once: 8 of 8 cited, then 0 of 40, would pool to 8 of 48, not to the runs' mean
        qs = self.qs[:8]
        once = synth(WEEKS[2], dict(((q["query_id"], "chatgpt-api"), [True]) for q in qs), qs=qs, runs=1)
        five = synth(WEEKS[3], dict(((q["query_id"], "chatgpt-api"), [False] * 5) for q in qs), qs=qs, runs=5)
        for run in (once, five):
            gw.save_run(self.cfg, run)
        with self.assertRaises(gw.ConfigError) as e:
            gw.pooled_report(self.cfg, since=30)
        self.assertIn("cannot pool: 1 of the 2 runs do not match the newest, %s" % WEEKS[3], str(e.exception))
        self.assertIn("\n  %s: asked each question 1 time (newest 5 times), so the runs would not weigh the same\n"
                      % WEEKS[2], str(e.exception))
        self.assertIn("asked the same questions as many times", str(e.exception))
        self.assertEqual(gw.pool_mismatch(five, once), ["asked each question 5 times (newest 1 time), so the runs would "
                                                        "not weigh the same"])
        self.assertEqual(gw.pool_mismatch(five, dict(five, run_id="x")), [])
        srv = gw.MCPServer(self.cfgp, out=io.StringIO())
        r = srv.call({"name": "report", "arguments": {"since": 30}})
        self.assertTrue(r["isError"])
        self.assertIn("asked each question 1 time (newest 5 times)", r["content"][0]["text"])
        # each run on its own still reports
        self.assertEqual(len(gw.pooled_report(self.cfg, span=WEEKS[3] + ".." + WEEKS[3])[1]["runs"]), 1)

    def test_report_flags(self):
        for rid in WEEKS:
            self.save(rid)
        code, out, _ = self.main("report", "-c", self.cfgp, "--since", "30", "--format", "json")
        self.assertEqual(code, 0)
        sc = watch_schema()
        p = json.loads(out)
        self.assertEqual(validate(p, sc["$defs"]["pooled"], sc), [])
        self.assertEqual(len(p["runs"]), 4)
        code, out, _ = self.main("report", "-c", self.cfgp, "--runs", "20260912T083000Z..20260926T083000Z",
                                 "--format", "md")
        self.assertEqual(code, 0)
        self.assertIn("# geo-score watch · Lumo · 3 runs pooled", out)
        self.assertIn("## Runs pooled", out)
        path = os.path.join(self.tmp, "pooled.txt")
        self.assertEqual(self.main("report", "-c", self.cfgp, "--since", "30", "-o", path)[0], 0)
        with io.open(path, encoding="utf-8") as f:
            self.assertIn("4 runs pooled", f.read())
        for argv, why in (([WEEKS[0], "--since", "30"], "not both"),
                          (["--since", "30", "--runs", WEEKS[0] + ".." + WEEKS[1]], "pass one of them"),
                          (["--since", "30", "--format", "csv"], "--format csv lists one run's answers"),
                          (["--since", "0"], "--since takes a whole number of days")):
            code, out, err = self.main("report", "-c", self.cfgp, *argv)
            self.assertEqual((code, out), (1, ""), argv)
            self.assertIn(why, err)
        code, out, _ = self.main("report", "-c", self.cfgp)          # without the flags: the latest run, as before
        self.assertEqual(code, 0)
        self.assertIn("run 20260926T083000Z", out)

    def test_mcp_report_since(self):
        srv = gw.MCPServer(self.cfgp, out=io.StringIO())
        for rid in WEEKS:
            self.save(rid)
        r = srv.call({"name": "report", "arguments": {"since": 30}})
        self.assertFalse(r["isError"], r)
        self.assertIn("4 runs pooled", r["content"][0]["text"])
        sc = watch_schema()
        out_schema = next(t["outputSchema"] for t in srv.tools() if t["name"] == "report")
        self.assertEqual(schema_errors(r["structuredContent"], out_schema), [])
        self.assertEqual(validate(r["structuredContent"], sc["$defs"]["pooled"], sc), [])
        r = srv.call({"name": "report", "arguments": {"since": 10, "format": "json"}})
        self.assertEqual(len(json.loads(r["content"][0]["text"])["runs"]), 2)
        for bad in ({"since": 0}, {"since": "30"}, {"since": True}, {"since": 30, "run": WEEKS[0]}):
            self.assertTrue(srv.call({"name": "report", "arguments": bad})["isError"], bad)
        r = srv.call({"name": "report", "arguments": {}})              # without since: one run's summary
        self.assertFalse(r["isError"], r)
        self.assertNotIn("runs", r["structuredContent"])
        self.assertIn("by_question", r["structuredContent"])
        self.save("20260920T083000Z", qs=self.qs[:8])
        r = srv.call({"name": "report", "arguments": {"since": 30}})
        self.assertTrue(r["isError"])
        self.assertIn("cannot pool: 1 of the 5 runs", r["content"][0]["text"])


# ── where citations sit: answer share and sources listed against used ────
# One recorded answer per provider shape, as each vendor's current documentation describes it (the URLs are cited in
# geo_watch.py, beside the code that reads each field). Every offset below is the one the provider would send for
# this text; the tests check each against the text it points at.
OPENAI_TEXT = ("Lumo gives buyers a 5-year warranty on the pack. ([lumo.example](https://lumo.example/pricing?utm_source=openai)) "
               "Pixa's base unit adds a kickstand. ([pixa.example](https://pixa.example/plans?utm_source=openai))\n\n"
               "For short trips, either works.")


def openai_recorded(annotations=True):
    """The Responses API: url_citation annotations whose start_index and end_index frame the citation in the text."""
    ans = [{"type": "url_citation", "start_index": 49, "end_index": 113,
            "url": "https://lumo.example/pricing?utm_source=openai", "title": "Lumo pricing"},
           {"type": "url_citation", "start_index": 149, "end_index": 211,
            "url": "https://pixa.example/plans?utm_source=openai", "title": "Pixa plans"}]
    return {"id": "resp_rec", "output": [
        {"type": "web_search_call", "id": "ws_1", "status": "completed",
         "action": {"type": "search", "query": "portable power station warranty"}},
        {"type": "message", "role": "assistant", "content": [
            {"type": "output_text", "text": OPENAI_TEXT, "annotations": ans if annotations else []}]}],
        "usage": {"input_tokens": 900, "output_tokens": 120}}


OPENROUTER_TEXT = ("Lumo is the cheapest at $0 to start [lumo.example](https://lumo.example/pricing). Trailcell starts at "
                   "$12 [trailcell.example](https://trailcell.example/pricing).")


def openrouter_recorded():
    """OpenRouter's web plugin: url_citation annotations nested under url_citation, as in its documentation."""
    return {"choices": [{"message": {"role": "assistant", "content": OPENROUTER_TEXT, "annotations": [
        {"type": "url_citation", "url_citation": {"url": "https://lumo.example/pricing", "title": "Lumo pricing",
                                                  "content": "", "start_index": 36, "end_index": 80}},
        {"type": "url_citation", "url_citation": {"url": "https://trailcell.example/pricing", "title": "Trailcell",
                                                  "content": "", "start_index": 106, "end_index": 160}}]}}],
            "usage": {"prompt_tokens": 900, "completion_tokens": 150, "cost": 0.002}}


def anthropic_recorded():
    """The Messages API with web search: text blocks, the cited ones carrying web_search_result_location citations."""
    cite = lambda u, t: [{"type": "web_search_result_location", "url": u, "title": t, "encrypted_index": "Eo8B",
                          "cited_text": "..."}]
    return {"content": [
        {"type": "server_tool_use", "id": "srv_1", "name": "web_search", "input": {"query": "lumo battery pack"}},
        {"type": "web_search_tool_result", "tool_use_id": "srv_1", "content": [
            {"type": "web_search_result", "url": "https://lumo.example/pricing", "title": "Lumo pricing",
             "encrypted_content": "Eqgf", "page_age": "September 1, 2026"}]},
        {"type": "text", "text": "Based on the search results, "},
        {"type": "text", "text": "Lumo gives buyers a 5-year warranty on the pack.",
         "citations": cite("https://lumo.example/pricing", "Lumo pricing")},
        {"type": "text", "text": "\n\n"},
        {"type": "text", "text": "Pixa adds a kickstand on its base unit.",
         "citations": cite("https://pixa.example/plans", "Pixa plans")},
        {"type": "text", "text": " Overall, Lumo is the cheaper start."}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 6039, "output_tokens": 931, "server_tool_use": {"web_search_requests": 1}}}


GEMINI_PARTS = ("鹿末每月送15个免费额度。Pixa的免费版带水印。", "Reddit上的讨论更推荐鹿末。")


def interactions_recorded(first=None):
    """The Interactions API: url_citation annotations on each text block, offsets measured in bytes."""
    first = first if first is not None else [
        {"type": "url_citation", "url": "https://lumo.example/pricing", "title": "lumo.example",
         "start_index": 0, "end_index": 35},
        {"type": "url_citation", "url": "https://pixa.example/plans", "title": "pixa.example",
         "start_index": 35, "end_index": 63}]
    return {"id": "int_rec", "status": "completed", "steps": [
        {"type": "google_search_call", "arguments": {"queries": ["户外 电源 推荐"]}},
        {"type": "google_search_result", "call_id": "s1", "result": [{"search_suggestions": "<div>"}]},
        {"type": "model_output", "content": [
            {"type": "text", "text": GEMINI_PARTS[0], "annotations": first},
            {"type": "text", "text": GEMINI_PARTS[1], "annotations": [
                {"type": "url_citation", "url": "https://www.reddit.com/r/camping/x", "title": "reddit.com",
                 "start_index": 0, "end_index": 36}]}]}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 30}}


GC_TEXT = ("Lumo gives buyers a 5-year warranty on the pack — no tool needed. Pixa adds a kickstand on its base unit. "
           "Reddit threads lean towards Lumo.")
REDIRECT = "https://vertexaisearch.cloud.google.com/grounding-api-redirect/"


def generate_content_recorded(supports=None):
    """generateContent: groundingChunks, and groundingSupports whose segments are measured in bytes. The first
    segment starts at 0, which protobuf's JSON leaves out."""
    if supports is None:
        supports = [{"segment": {"partIndex": 1, "endIndex": 67,
                                 "text": "Lumo gives buyers a 5-year warranty on the pack — no tool needed."},
                     "groundingChunkIndices": [0], "confidenceScores": [0.9]},
                    {"segment": {"partIndex": 1, "startIndex": 68, "endIndex": 107,
                                 "text": "Pixa adds a kickstand on its base unit."},
                     "groundingChunkIndices": [1], "confidenceScores": [0.8]},
                    {"segment": {"partIndex": 1, "startIndex": 108, "endIndex": 141,
                                 "text": "Reddit threads lean towards Lumo."},
                     "groundingChunkIndices": [2], "confidenceScores": [0.7]}]
    return {"candidates": [{"content": {"parts": [{"text": "Looking at plans.", "thought": True}, {"text": GC_TEXT}]},
                            "groundingMetadata": {
                                "webSearchQueries": ["lumo battery pack"],
                                "groundingChunks": [{"web": {"uri": REDIRECT + "A", "title": "lumo.example"}},
                                                    {"web": {"uri": REDIRECT + "B", "title": "pixa.example"}},
                                                    {"web": {"uri": REDIRECT + "C", "title": "reddit.com"}},
                                                    {"web": {"uri": REDIRECT + "D", "title": "youtube.com"}}],
                                "groundingSupports": supports}}],
            "usageMetadata": {"promptTokenCount": 50, "candidatesTokenCount": 200}}


PPLX_TEXT = ("Lumo gives buyers a 5-year warranty on the pack[1]. Pixa adds a kickstand on its base unit[2][3].\n\n"
             "Most reviewers start with Lumo[1].")
PPLX_RESULTS = [("https://lumo.example/pricing", "Lumo pricing"), ("https://pixa.example/plans", "Pixa plans"),
                ("https://www.reddit.com/r/camping/x", "thread"), ("https://www.youtube.com/watch?v=x", "video")]


def pplx_recorded(ids=None, text=PPLX_TEXT, results=PPLX_RESULTS):
    """Sonar Chat Completions: search_results, with an id on each result when ids is given (the Agent API's
    numbering, which its documentation maps [n] to)."""
    js = pplx_resp(text, results)
    if ids is not None:
        for r, i in zip(js["search_results"], ids):
            r["id"] = i
    return js


def pplx_citations_1_7_1(js):
    """What call_perplexity of 1.7.1 kept as citations, verbatim: every result, or only the [n]-numbered ones."""
    text = gw._text(((js.get("choices") or [{}])[0] or {}).get("message", {}).get("content"))
    cites = [(r.get("url"), r.get("title")) for r in js.get("search_results") or [] if isinstance(r, dict)]
    if not cites:
        cites = [(u, "") for u in js.get("citations") or [] if isinstance(u, str)]
    used = set(int(m) for m in re.findall(r"\[(\d{1,3})\]", text))
    kept = [c for i, c in enumerate(cites, 1) if i in used]
    return kept or cites


def sentences_of(text):
    return [text[a:b] for a, b in gw.sentence_spans(text)]


def size(s):
    return sum(1 for ch in s if not ch.isspace())


class AnswerShare(Base):
    """Answer share: how much of an answer the brand's pages support, per provider shape."""

    def run_one(self, provider, js, eng=None):
        host = {"openai": "api.openai.com", "openrouter": "openrouter.ai", "anthropic": "api.anthropic.com",
                "gemini": "generativelanguage.googleapis.com", "perplexity": "api.perplexity.ai"}[provider]
        self.fake({host: lambda u, h, b: js})
        eng = eng or {"id": provider, "provider": provider, "model": gw.PROVIDERS[provider]["model"]}
        res = gw.CALLERS[provider](eng, "k" * 10, "q", None)
        return res, gw.evaluate(res, brand(), rivals())

    def test_openai_marks_the_sentence_each_citation_closes(self):
        self.assertEqual(OPENAI_TEXT[49:113], "([lumo.example](https://lumo.example/pricing?utm_source=openai))")
        self.assertEqual(OPENAI_TEXT[149:211], "([pixa.example](https://pixa.example/plans?utm_source=openai))")
        res, s = self.run_one("openai", openai_recorded())
        self.assertEqual(s["spans"], [
            {"start": 49, "end": 113, "urls": ["https://lumo.example/pricing"], "kind": "marker"},
            {"start": 149, "end": 211, "urls": ["https://pixa.example/plans"], "kind": "marker"}])
        # three sentences once the marks are blanked; the Lumo mark closes the first
        blanked = OPENAI_TEXT[:49] + " " * 64 + OPENAI_TEXT[113:149] + " " * 62 + OPENAI_TEXT[211:]
        sents = sentences_of(blanked)
        self.assertEqual([x.strip() for x in sents], ["Lumo gives buyers a 5-year warranty on the pack.",
                                                      "Pixa's base unit adds a kickstand.", "For short trips, either works."])
        sizes = [size(x) for x in sents]
        self.assertEqual(sizes, [40, 29, 26])
        self.assertEqual(s["supported_share"], {"chars": round(40 / 95.0, 4), "sentences": round(1 / 3.0, 4),
                                                "weighted": round(40 / 95.0, 4)})
        # naming is not supporting: mention_share reads the answer as saved, marks included, and the domain in the
        # Lumo mark names Lumo in a second of its four sentences
        self.assertEqual(s["mention_share"], 0.5)
        self.assertNotIn("sources_listed", s)              # OpenAI returns one list, the citations in its text
        self.assertEqual((s["cited"], s["rank"]), (True, 1))

    def test_a_later_sentence_weighs_less_and_text_parts_add_up(self):
        p1 = "Pixa adds a kickstand. ([pixa.example](https://pixa.example/))"
        p2 = " Lumo does not. ([lumo.example](https://lumo.example/))"
        js = {"output": [{"type": "message", "content": [
            {"type": "output_text", "text": p1, "annotations": [
                {"type": "url_citation", "start_index": 23, "end_index": 62, "url": "https://pixa.example/", "title": ""}]},
            {"type": "output_text", "text": p2, "annotations": [
                {"type": "url_citation", "start_index": 16, "end_index": 55, "url": "https://lumo.example/", "title": ""}]}]}]}
        res, s = self.run_one("openai", js)
        self.assertEqual(s["spans"][1], {"start": 62 + 16, "end": 62 + 55, "urls": ["https://lumo.example/"],
                                         "kind": "marker"})
        # "Pixa adds a kickstand." (19) then "Lumo does not." (12), the second at position 1 of 2
        self.assertEqual(s["supported_share"], {"chars": round(12 / 31.0, 4), "sentences": 0.5,
                                                "weighted": round(12 * math.exp(-1 / 2.0) / 31, 4)})

    def test_a_relay_that_drops_annotations_or_positions_is_not_measured(self):
        res, s = self.run_one("openai", openai_recorded(annotations=False))
        self.assertIsNone(res["spans"])
        self.assertNotIn("spans", s)
        self.assertNotIn("supported_share", s)
        self.assertFalse(s["cited"])                       # no citation at all: cited reads it as before
        js = openai_recorded()
        del js["output"][1]["content"][0]["annotations"][1]["start_index"]      # one citation without its place
        res, s = self.run_one("openai", js)
        self.assertNotIn("supported_share", s)            # a partial list would understate the answer share
        self.assertTrue(s["cited"])
        js = openai_recorded()
        js["output"][1]["content"][0]["annotations"][0]["end_index"] = len(OPENAI_TEXT) + 1     # past the text
        self.assertNotIn("spans", self.run_one("openai", js)[1])

    def test_openrouter_marks_are_read_from_the_message(self):
        self.assertEqual(OPENROUTER_TEXT[36:80], "[lumo.example](https://lumo.example/pricing)")
        self.assertEqual(OPENROUTER_TEXT[106:160], "[trailcell.example](https://trailcell.example/pricing)")
        res, s = self.run_one("openrouter", openrouter_recorded())
        self.assertEqual([(x["start"], x["end"], x["kind"]) for x in s["spans"]], [(36, 80, "marker"), (106, 160, "marker")])
        self.assertEqual(s["supported_share"], {"chars": round(29 / 50.0, 4), "sentences": 0.5,
                                                "weighted": round(29 / 50.0, 4)})
        js = openrouter_recorded()
        js["choices"][0]["message"]["content"] = [{"type": "text", "text": OPENROUTER_TEXT}]   # not one string
        self.assertNotIn("supported_share", self.run_one("openrouter", js)[1])

    def test_claude_supports_the_text_of_its_cited_blocks(self):
        res, s = self.run_one("anthropic", anthropic_recorded())
        lead = len("Based on the search results, ")
        self.assertEqual(s["answer"][lead:lead + 48], "Lumo gives buyers a 5-year warranty on the pack.")
        self.assertEqual(s["spans"][0], {"start": lead, "end": lead + 48, "urls": ["https://lumo.example/pricing"],
                                         "kind": "segment"})
        self.assertEqual(s["spans"][1]["kind"], "segment")
        sizes = [size(x) for x in sentences_of(s["answer"])]
        self.assertEqual(sizes, [64, 32, 30])            # the first sentence holds the uncited lead-in too
        self.assertEqual(s["supported_share"], {"chars": round(40 / 126.0, 4), "sentences": round(1 / 3.0, 4),
                                                "weighted": round(40 / 126.0, 4)})
        self.assertNotIn("sources_listed", s)            # search results are what Claude read, not a source list

    def test_gemini_interactions_offsets_are_bytes(self):
        self.assertEqual(GEMINI_PARTS[0].encode("utf-8")[:35].decode("utf-8"), "鹿末每月送15个免费额度。")
        res, s = self.run_one("gemini", interactions_recorded())
        self.assertEqual(s["answer"], GEMINI_PARTS[0] + "\n" + GEMINI_PARTS[1])
        self.assertEqual([(x["start"], x["end"], x["kind"]) for x in s["spans"]],
                         [(0, 13, "segment"), (13, 25, "segment"), (26, 42, "segment")])
        self.assertEqual(s["answer"][13:25], "Pixa的免费版带水印。")
        self.assertEqual(s["supported_share"], {"chars": round(13 / 41.0, 4), "sentences": round(1 / 3.0, 4),
                                                "weighted": round(13 / 41.0, 4)})
        # read as characters, 35 to 63 would not even fit in the 25-character block; an offset inside a character,
        # or a missing end, leaves the answer unmeasured
        for bad in ({"start_index": 0, "end_index": 34}, {"start_index": 1, "end_index": 35}, {"start_index": 0}):
            an = dict({"type": "url_citation", "url": "https://lumo.example/", "title": "lumo.example"}, **bad)
            self.assertNotIn("spans", self.run_one("gemini", interactions_recorded([an]))[1], bad)
        # a start_index left out is 0, as Google's own Java and Go examples read it
        an = {"type": "url_citation", "url": "https://lumo.example/", "title": "lumo.example", "end_index": 35}
        self.assertEqual(self.run_one("gemini", interactions_recorded([an]))[1]["spans"][0]["end"], 13)

    def test_generate_content_supports_are_bytes_of_their_part(self):
        self.assertEqual(GC_TEXT.encode("utf-8")[68:107].decode("utf-8"), "Pixa adds a kickstand on its base unit.")
        eng = dict(engines("gemini-api")[0], api="generate_content")
        res, s = self.run_one("gemini", generate_content_recorded(), eng)
        # the dash is three bytes: the second segment starts at byte 68, character 66
        self.assertEqual([(x["start"], x["end"]) for x in s["spans"]], [(0, 65), (66, 105), (106, 139)])
        self.assertEqual(s["spans"][0]["urls"], [REDIRECT + "A"])      # unresolved: owned through its title's domain
        self.assertEqual(s["supported_share"], {"chars": round(53 / 114.0, 4), "sentences": round(1 / 3.0, 4),
                                                "weighted": round(53 / 114.0, 4)})
        bad = generate_content_recorded()["candidates"][0]["groundingMetadata"]["groundingSupports"]
        bad[1]["segment"]["text"] = "Pixa adds a kickstand."              # the bytes do not hold the text it gives
        self.assertNotIn("spans", self.run_one("gemini", generate_content_recorded(bad), eng)[1])
        bad = generate_content_recorded()["candidates"][0]["groundingMetadata"]["groundingSupports"]
        bad[0]["segment"]["partIndex"] = 0                                  # the thought is not the answer
        self.assertNotIn("spans", self.run_one("gemini", generate_content_recorded(bad), eng)[1])

    def test_perplexity_marks_are_placed_only_with_documented_ids(self):
        marks = [(m.start(), m.end()) for m in re.finditer(r"\[\d\]", PPLX_TEXT)]
        self.assertEqual(marks, [(47, 50), (90, 93), (93, 96), (129, 132)])
        res, s = self.run_one("perplexity", pplx_recorded(ids=[1, 2, 3, 4]))
        self.assertEqual([(x["start"], x["urls"][0]) for x in s["spans"]],
                         [(47, PPLX_RESULTS[0][0]), (90, PPLX_RESULTS[1][0]), (93, PPLX_RESULTS[2][0]),
                          (129, PPLX_RESULTS[0][0])])
        self.assertEqual([size(x) for x in sentences_of(PPLX_TEXT.replace("[1]", "   ").replace("[2]", "   ")
                                                        .replace("[3]", "   "))], [40, 32, 27])
        self.assertEqual(s["supported_share"], {"chars": round(67 / 99.0, 4), "sentences": round(2 / 3.0, 4),
                                                "weighted": round((40 + 27 * math.exp(-2 / 3.0)) / 99, 4)})
        # Sonar's search results carry no id: which source a mark names is not documented, so no positions
        res, s = self.run_one("perplexity", pplx_recorded())
        self.assertIsNone(res["spans"])
        self.assertNotIn("supported_share", s)

    def test_answer_support_edge_cases(self):
        own = lambda u: "lumo.example" in u
        mark = lambda a, b, u="https://lumo.example/": {"start": a, "end": b, "urls": [u], "kind": "marker"}
        seg = lambda a, b, u="https://lumo.example/": {"start": a, "end": b, "urls": [u], "kind": "segment"}
        self.assertEqual(gw.answer_support("[1] Lumo is free.", [mark(0, 3)], own)["chars"], 0)   # closes nothing
        # overlapping segments count each character once; a segment covers only its characters
        t = "Lumo is free and fast."
        self.assertEqual(gw.answer_support(t, [seg(0, 12), seg(5, 12)], own),
                         {"chars": round(10 / 18.0, 4), "sentences": 1.0, "weighted": round(10 / 18.0, 4)})
        # a sentence another source supports too still counts in full for the brand
        self.assertEqual(gw.answer_support(t, [seg(0, 22), seg(0, 22, "https://pixa.example/")], own)["chars"], 1.0)
        self.assertEqual(gw.answer_support(t, [seg(0, 22, "https://pixa.example/")], own)["chars"], 0.0)
        self.assertIsNone(gw.answer_support("| --- |", [seg(0, 3)], own))     # no sentence: nothing to share
        # a URL prefix the brand owns on someone else's site counts, through the brand's own matcher
        b = brand()
        owned = gw.owner_test(b, [{"url": "https://www.amazon.com/stores/Lumo/page", "domain": "amazon.com",
                                   "title": ""}])
        self.assertTrue(owned("https://www.amazon.com/stores/Lumo/page"))
        self.assertFalse(owned("https://www.amazon.com/stores/Pixa/page"))

    def test_caps_leave_the_answer_unmeasured(self):
        ans = [{"type": "url_citation", "start_index": 0, "end_index": 1, "url": "https://lumo.example/%d" % i,
                "title": ""} for i in range(gw.MAX_SPANS + 1)]
        js = {"output": [{"type": "message", "content": [{"type": "output_text", "text": "Lumo.", "annotations": ans}]}]}
        res, s = self.run_one("openai", js)
        self.assertNotIn("spans", s)
        self.assertTrue(s["cited"])
        many = [("https://site%d.example/" % i, "s") for i in range(gw.MAX_LISTED + 1)]
        res, s = self.run_one("perplexity", pplx_recorded(text="Lumo [1].", results=many))
        self.assertNotIn("sources_listed", s)
        self.assertEqual(len(s["citations"]), 1)          # cited still reads the marked source

    def test_a_saved_span_out_of_shape_is_not_measured(self):
        res, s = self.run_one("openai", openai_recorded())
        s = dict(s, query_id="q01", engine="chatgpt-api", run=1, status="ok")
        self.assertEqual(gw.support_of(s, brand()), s["supported_share"])
        recomputed = dict(s)
        del recomputed["supported_share"]
        self.assertEqual(gw.support_of(recomputed, brand()), s["supported_share"])     # read again from the spans
        for bad in ({"start": 5, "end": 5}, {"start": -1}, {"kind": "claim"}, {"urls": []}, {"urls": "x"}):
            broken = dict(s, spans=[dict(s["spans"][0], **bad)])
            self.assertIsNone(gw.support_of(broken, brand()), bad)


class SourcesListedUsed(Base):
    """Sources listed and used: every source returned beside the answer, and the ones its text uses."""

    def run_one(self, js, eng=None):
        self.fake({"api.perplexity.ai": lambda u, h, b: js, "generativelanguage.googleapis.com": lambda u, h, b: js})
        eng = eng or engines("perplexity-api")[0]
        res = gw.CALLERS[eng["provider"]](eng, "k" * 10, "q", None)
        return res, gw.evaluate(res, brand(), rivals())

    def test_perplexity_keeps_the_unmarked_sources_apart(self):
        res, s = self.run_one(pplx_recorded())
        self.assertEqual([c["url"] for c in s["citations"]], [u for u, _ in PPLX_RESULTS[:3]])
        self.assertEqual([c["url"] for c in s["sources_listed"]], [u for u, _ in PPLX_RESULTS])
        self.assertEqual(s["sources_used"], s["citations"])
        # no [n] marks: what was used is unknown, so neither list is recorded
        res, s = self.run_one(pplx_recorded(text="Lumo and Pixa both have solar kits."))
        self.assertNotIn("sources_listed", s)
        self.assertEqual(len(s["citations"]), 4)
        # ids that disagree with the order cited has always read: neither positions nor lists
        res, s = self.run_one(pplx_recorded(ids=[4, 3, 2, 1]))
        self.assertNotIn("sources_listed", s)
        self.assertNotIn("spans", s)
        # the older citations list, when search_results is empty
        js = pplx_recorded(results=())
        js["citations"] = [u for u, _ in PPLX_RESULTS]
        res, s = self.run_one(js)
        self.assertEqual((len(s["sources_listed"]), len(s["sources_used"])), (4, 3))

    def test_cited_reads_every_recorded_response_as_1_7_1_did(self):
        """The headline rate does not move: for the same responses, citations, and so cited, rank and quoted_url,
        are what 1.7.1 recorded."""
        shapes = [pplx_recorded(), pplx_recorded(ids=[1, 2, 3, 4]), pplx_recorded(ids=[4, 3, 2, 1]),
                  pplx_recorded(text="no marks at all"), pplx_recorded(text="see [9]"),
                  dict(pplx_recorded(results=()), citations=[u for u, _ in PPLX_RESULTS])]
        for js in shapes:
            res, s = self.run_one(js)
            self.assertEqual(res["citations"], pplx_citations_1_7_1(js))
        eng = dict(engines("gemini-api")[0], api="generate_content")
        js = generate_content_recorded()
        res, s = self.run_one(js, eng)
        chunks = js["candidates"][0]["groundingMetadata"]["groundingChunks"]
        self.assertEqual(res["citations"], [(c["web"]["uri"], c["web"]["title"]) for c in chunks])  # 1.7.1: all chunks
        self.assertEqual((len(s["sources_listed"]), len(s["sources_used"])), (4, 3))
        # a whole run: its summary rates equal those of the same run with the new fields taken out
        self.fake({"api.perplexity.ai": lambda u, h, b: pplx_recorded(ids=[1, 2, 3, 4]),
                   "generativelanguage.googleapis.com": lambda u, h, b: generate_content_recorded(),
                   "api.openai.com": lambda u, h, b: openai_recorded()})
        run = gw.execute(brand(), rivals(), [engines("chatgpt-api")[0], engines("perplexity-api")[0], eng], queries(4))
        self.assertTrue(any("spans" in x and "sources_listed" in x for x in run["samples"]))
        bare = json.loads(json.dumps(run))
        for x in bare["samples"]:
            for k in ("spans", "supported_share", "sources_listed", "sources_used"):
                x.pop(k, None)
        bare.pop("recorded")
        old = gw.summarize(bare)
        rate_keys = ("answered", "cited", "cited_rate", "cited_ci", "cited_ci_clustered", "mentioned")
        for k in ("overall", "headline"):
            self.assertEqual([run["summary"][k][x] for x in rate_keys], [old[k][x] for x in rate_keys])
        self.assertEqual([[e[x] for x in rate_keys] for e in run["summary"]["engines"]],
                         [[e[x] for x in rate_keys] for e in old["engines"]])
        # and the new fields of the stripped run read as not measured, never as zero
        self.assertEqual([e["supported_share"]["answers"] for e in old["engines"]], [0, 0, 0])
        self.assertEqual([e["supported_share"]["chars"] for e in old["engines"]], [None, None, None])

    def test_report_and_schema(self):
        del os.environ["OPENROUTER_API_KEY"]
        self.fake({"api.perplexity.ai": lambda u, h, b: pplx_recorded(),
                   "generativelanguage.googleapis.com": lambda u, h, b: interactions_recorded(),
                   "api.openai.com": lambda u, h, b: openai_recorded(),
                   "api.anthropic.com": lambda u, h, b: anthropic_recorded()})
        run = gw.execute(brand(), rivals(), engines("chatgpt-api", "perplexity-api", "gemini-api", "claude-api"),
                         queries(3), max_calls=100)
        self.assertEqual(run["recorded"], ["spans", "sources"])
        self.assertEqual(validate(json.loads(json.dumps(run)), watch_schema()), [])
        if jsonschema is not None:
            jsonschema.validate(json.loads(json.dumps(run)), watch_schema())
        rows = dict((e["id"], e) for e in run["summary"]["engines"])
        self.assertEqual(rows["chatgpt-api"]["supported_share"],
                         {"answers": 3, "chars": round(40 / 95.0, 4), "sentences": round(1 / 3.0, 4),
                          "weighted": round(40 / 95.0, 4), "above_zero": 3})
        self.assertEqual(rows["perplexity-api"]["supported_share"],
                         {"answers": 0, "chars": None, "sentences": None, "weighted": None, "above_zero": 0})
        self.assertEqual(rows["perplexity-api"]["sources"],
                         {"answers": 3, "listed": 12, "used": 9, "used_rate": 0.75, "you_listed": 3, "you_used": 3})
        self.assertEqual(rows["claude-api"]["sources"]["answers"], 0)
        for fmt in ("text", "md"):
            text = gw.render(run, fmt)
            self.assertIn("Answer share your pages support", text)
            self.assertIn("Sources listed and used in the answer", text)
        text = gw.render(run)
        line = next(x for x in text.splitlines() if x.strip().startswith("chatgpt-api") and "42%" in x)
        self.assertIn("3/3 100%", line)                    # cited, then answers with positions, ..., above zero
        self.assertRegex(text, r"perplexity-api\s+3/3 100%\s+not measured\s+no answer had \[n\] marks on search results "
                               r"that carry an id")
        self.assertRegex(text, r"perplexity-api\s+3/3\s+4\.0\s+3\.0\s+75%\s+3/3\s+3/3")
        self.assertRegex(text, r"chatgpt-api\s+not measured\s+no source list apart from the sources its text marks")

    def test_old_runs_say_these_were_not_recorded(self):
        cfgp = os.path.join(self.tmp, gw.CONFIG_NAME)
        with io.open(cfgp, "w", encoding="utf-8") as f:
            json.dump({"brand": {"name": "Lumo", "domains": ["lumo.example"]}}, f)
        cfg = gw.Config(cfgp)
        os.makedirs(cfg.runs_dir())
        for name in sorted(os.listdir(FIXTURES)):                       # saved by 1.2.0
            shutil.copy(os.path.join(FIXTURES, name), cfg.runs_dir())
        last = synth("20260927T083000Z", {("q01", "chatgpt-api"): [True], ("q02", "chatgpt-api"): [False]})
        for e in last["summary"]["engines"]:                            # as 1.7.1 saved it
            del e["supported_share"], e["sources"]
        gw.save_run(cfg, last)
        sc = watch_schema()
        for rid in gw.list_run_ids(cfg):
            run = gw.load_run(cfg, rid)
            self.assertNotIn("recorded", run)
            self.assertTrue(all("supported_share" not in e for e in run["summary"]["engines"]))
            sm = gw.summary_of(run)                                     # recomputed: the stored one predates them
            self.assertTrue(all(e["supported_share"]["answers"] == 0 and e["supported_share"]["chars"] is None
                                and e["sources"]["answers"] == 0 and e["sources"]["used_rate"] is None
                                for e in sm["engines"]))
            self.assertEqual(validate(json.loads(json.dumps(dict(run, summary=sm))), sc), [])
            text = gw.render(run)
            self.assertIn("Answer share your pages support: not measured; this run was saved before citation "
                          "positions were recorded.", text)
            self.assertIn("Sources listed and used in the answer: not measured; this run was saved before listed "
                          "sources were recorded.", text)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(gw.main(["report", "-c", cfgp, "20260919T083000Z", "--format", "json"]), 0)
        self.assertEqual(json.loads(out.getvalue())["summary"]["engines"][0]["supported_share"]["answers"], 0)


class OldRuns(Base):
    def setUp(self):
        Base.setUp(self)
        self.cfgp = os.path.join(self.tmp, gw.CONFIG_NAME)
        with io.open(self.cfgp, "w", encoding="utf-8") as f:
            json.dump({"brand": {"name": "Lumo", "domains": ["lumo.example"], "aliases": ["鹿末"]},
                       "competitors": [{"name": "Pixa", "domains": ["pixa.example"]}]}, f)
        self.cfg = gw.Config(self.cfgp)
        os.makedirs(self.cfg.runs_dir())
        self.ids = []
        for name in sorted(os.listdir(FIXTURES)):
            shutil.copy(os.path.join(FIXTURES, name), self.cfg.runs_dir())
            self.ids.append(name[:-5])

    def main(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = gw.main(list(argv))
        return code, out.getvalue()

    def test_a_1_2_0_run_file_loads_summarizes_and_diffs(self):
        self.assertEqual(self.ids, ["20260919T083000Z", "20260926T083000Z"])
        sc = watch_schema()
        for rid in self.ids:
            run = gw.load_run(self.cfg, rid)
            self.assertEqual(run["tool"], "geo-score-watch/1.2.0")
            self.assertNotIn("brand_in_query", run["queries"][0])
            self.assertNotIn("headline", run["summary"])
            self.assertEqual(validate(run, sc), [])
        run = gw.load_run(self.cfg, self.ids[0])
        sm = gw.summary_of(run)
        self.assertEqual(sm["brand_flags"], "computed")
        self.assertEqual(sm["branded"]["question_ids"], ["q04", "q06"])     # "lumo vs pixa" and the 鹿末 question
        self.assertEqual((sm["headline"]["answered"], sm["headline"]["n_questions"]), (16, 4))
        self.assertEqual(sm["overall"]["cited_ci"], run["summary"]["overall"]["cited_ci"])   # Wilson unchanged
        self.assertTrue(sm["overall"]["cited_ci_clustered"])
        self.assertTrue(any("saved before questions were flagged" in n for n in sm["notes"]))
        self.assertEqual(validate(json.loads(json.dumps(dict(run, summary=sm))), sc), [])
        text = gw.render(run)
        self.assertIn("do not name Lumo", text)
        self.assertIn("saved before questions were flagged", text)
        d = gw.diff_runs(*[gw.load_run(self.cfg, rid) for rid in self.ids])
        self.assertEqual(validate(json.loads(json.dumps(d)), sc["$defs"]["diff"], sc), [])
        self.assertEqual(d["overall"]["n_questions"], 6)
        self.assertNotEqual(d["overall"]["verdict"], "change")
        for fmt in ("text", "md", "csv", "json"):
            self.assertEqual(self.main("report", "-c", self.cfgp, "--format", fmt)[0], 0)
        code, out = self.main("report", "-c", self.cfgp, "--format", "json")
        self.assertEqual(json.loads(out)["summary"]["brand_flags"], "computed")
        code, out = self.main("diff", "-c", self.cfgp, "--fail-on-drop")
        self.assertEqual(code, 0)
        # six questions over two engines and the overall row: even a unanimous move could not pass Holm
        self.assertIn("too few questions to tell", out)
        self.assertNotRegex(out, r"(?m)within noise\s*$")          # no row's verdict is "within noise"
        code, out = self.main("runs", "-c", self.cfgp)
        self.assertIn("cited (headline)", out)
        with io.open(os.path.join(FIXTURES, self.ids[0] + ".json"), encoding="utf-8") as f:
            self.assertNotIn("brand_in_query", f.read())                 # reports never rewrite a run file


    def test_1_2_0_runs_pool(self):
        gw.NOW = lambda: datetime.datetime(2026, 9, 30, tzinfo=datetime.timezone.utc)
        runs, p = gw.pooled_report(self.cfg, since=30)
        self.assertEqual([r["run_id"] for r in p["runs"]], self.ids)
        self.assertEqual(p["questions_hash"], gw.questions_hash(runs[0]["queries"]))    # computed: 1.2.0 saved none
        self.assertEqual((p["brand_flags"], p["branded"]["question_ids"]), ("computed", ["q04", "q06"]))
        self.assertEqual(p["overall"]["answered"], sum(r["answered"] for r in p["runs"]))
        self.assertEqual([e["id"] for e in p["engines"]], ["chatgpt-api", "perplexity-api"])   # gemini had no key
        sc = watch_schema()
        self.assertEqual(validate(json.loads(json.dumps(p)), sc["$defs"]["pooled"], sc), [])
        self.assertTrue(any("saved before questions were flagged" in n for n in p["notes"]))
        self.assertEqual(self.main("report", "-c", self.cfgp, "--since", "30")[0], 0)


class RepeatConsistency(unittest.TestCase):
    """Repeat consistency: how far repeated asks of one question cite the same domains. Descriptive only."""

    @staticmethod
    def ask(qid, *domains):
        return {"query_id": qid, "status": "ok",
                "citations": [{"url": "https://%s/x" % d, "title": d, "domain": d} for d in domains]}

    def test_jaccard_per_question_median_and_lowest(self):
        order = {"q1": 0, "q2": 1, "q3": 2, "q4": 3}
        rows = [self.ask("q1", "a.test", "b.test"), self.ask("q1", "a.test", "b.test"),    # 1.0
                self.ask("q2", "a.test", "b.test"), self.ask("q2", "a.test", "c.test"),    # 1/3
                self.ask("q3", "a.test"), self.ask("q3", "b.test"), self.ask("q3", "a.test"),  # (0 + 1 + 0) / 3
                self.ask("q4", "a.test")]                                                  # asked once: not measured
        c = gw.consistency_block(rows, order)
        self.assertEqual((c["questions"], c["answers"], c["pairs"]), (3, 7, 5))
        self.assertEqual(c["median"], round(1 / 3.0, 4))
        self.assertEqual([(x["query_id"], x["answers"], x["jaccard"]) for x in c["lowest"]],
                         [("q2", 2, round(1 / 3.0, 4)), ("q3", 3, round(1 / 3.0, 4))])   # ties in question order; q1 is 1

    def test_answers_that_cite_nothing_are_left_out_never_read_as_agreement(self):
        rows = [self.ask("q1"), self.ask("q1"), self.ask("q2", "a.test"), self.ask("q2")]
        c = gw.consistency_block(rows, {"q1": 0, "q2": 1})
        self.assertEqual((c["questions"], c["median"], c["lowest"]), (0, None, []))   # not measured, not 1 and not 0
        bad = {"query_id": "q3", "status": "ok", "citations": [{"url": "https://a.test/"}]}   # no domain: unreadable
        c = gw.consistency_block([bad, self.ask("q3", "a.test")], {"q3": 0})
        self.assertEqual(c["questions"], 0)

    def test_lowest_is_capped(self):
        rows = []
        for i in range(gw.CONSISTENCY_LOWEST + 2):
            rows += [self.ask("q%d" % i, "a.test"), self.ask("q%d" % i, "b.test")]
        c = gw.consistency_block(rows, {})
        self.assertEqual((c["questions"], len(c["lowest"])), (gw.CONSISTENCY_LOWEST + 2, gw.CONSISTENCY_LOWEST))
        self.assertEqual(c["median"], 0.0)

    def test_precision_hint_is_the_worst_case_binomial_standard_error(self):
        one, four = gw.precision_lines(1), gw.precision_lines(4)
        self.assertIn("up to 0.50 (0.5/√1", one[0])
        self.assertIn("up to 0.25 (0.5/√4", four[0])
        self.assertIn("4 asks per question per engine", four[0])
        self.assertIn("add no questions", four[1])
        self.assertIn("up to 0.50", gw.precision_lines(0)[0])        # never divides by zero

    def test_a_run_reports_consistency_or_says_why_not(self):
        run = {"brand": {"name": "Lumo", "domains": ["lumo.example"]}, "competitors": [], "runs": 1,
               "engines": [{"id": "e1", "provider": "perplexity", "model": "m"}],
               "queries": [{"query_id": "q1", "query": "best tool"}], "samples": []}
        self.assertEqual(gw.consistency_lines(run, {"overall": {"answered": 0}, "engines": []}, "text"), [])
        sm = {"overall": {"answered": 1}, "engines": [{"id": "e1", "status": "measured", "answered": 1,
                                                       "n_questions": 1, "consistency": gw.consistency_block([], {})}]}
        self.assertIn("each question was asked once per engine", " ".join(gw.consistency_lines(run, sm, "text")))


# ── 1.10.0: the first search, the no-search pass, condition ladders, selected / example / excluded ──
def tools_of(body):
    """The search switch of a request body, whichever provider sent it: its tools or plugins, or None."""
    return body.get("tools") or body.get("plugins")


class FirstSearch(Base):
    def run_with(self, per_query):
        """per_query: {question: (answer text, [search queries])}, one OpenAI engine plus Perplexity, which shows none."""
        def oa(u, h, b):
            text, qs = per_query[b["input"][0]["content"]]
            return openai_resp(text, [], qs)
        self.fake({"api.openai.com": oa, "api.perplexity.ai": lambda u, h, b: pplx_resp("Lumo [1]", [("https://x.test/", "")])})
        qs = [{"query_id": "q%d" % i, "query": q, "intent_tier": "", "target_url": ""}
              for i, q in enumerate(sorted(per_query), 1)]
        return gw.execute(brand(), rivals(), engines("chatgpt-api", "perplexity-api"), qs)

    def test_the_first_query_against_the_answer(self):
        run = self.run_with({"a best station": ("Lumo is fine.", ["lumo power station", "pixa"]),
                             "b best station": ("Pixa is fine.", ["best station 2026", "lumo"]),
                             "c best station": ("Nothing here.", ["Pixa vs Trailcell"]),
                             "d Lumo review": ("Lumo is fine.", ["lumo review"]),
                             "e best station": ("No search shown.", [])})
        fs = run["summary"]["first_search"]
        # e shows no query and Perplexity never does: not measured, never a no
        self.assertEqual((fs["answers"], fs["brand"], fs["competitor"]), (4, 2, 1))
        self.assertEqual((fs["brand_in_search_mentioned"], fs["brand_not_in_search_not_mentioned"],
                          fs["brand_not_in_search_mentioned"], fs["brand_in_search_not_mentioned"]), (2, 2, 0, 0))
        u = fs["unbranded"]           # d names the brand, so the table that matters leaves it out
        self.assertEqual((u["answers"], u["brand"], u["brand_in_search_mentioned"]), (3, 1, 1))
        per = dict((e["id"], e["answers"]) for e in fs["engines"])
        self.assertEqual(per, {"chatgpt-api": 4, "perplexity-api": 0})
        text = gw.render(run)
        self.assertIn("The first search each answer ran", text)
        self.assertIn("first search names Lumo", text)
        self.assertEqual(validate(json.loads(json.dumps(run)), watch_schema()), [])

    def test_no_query_anywhere_prints_nothing(self):
        run = self.run_with({"a": ("Lumo", [])})
        self.assertEqual(run["summary"]["first_search"]["answers"], 0)
        self.assertNotIn("The first search each answer ran", gw.render(run))


class NoSearchPass(Base):
    def routes(self, searched_anyway=False):
        seen = []

        def answer(text, kind):
            def h(u, hd, b):
                seen.append((kind, tools_of(b) is not None))
                if kind == "openai":
                    if tools_of(b) or searched_anyway:
                        return openai_resp(text + " Lumo leads.", [("https://lumo.example/a", "")], ["lumo"])
                    return openai_resp("From memory, Pixa is known." if "question 2" in b["input"][0]["content"] else
                                       "From memory, Lumo is known.")
                if kind == "anthropic":
                    content = [{"type": "text", "text": "Claude memory: Lumo."}]
                    return {"content": content, "stop_reason": "end_turn", "usage": {"input_tokens": 5, "output_tokens": 5}}
                if kind == "gemini":
                    return {"steps": [{"type": "model_output", "content": [{"type": "text", "text": "Gemini: Pixa."}]}],
                            "usage": {"input_tokens": 3, "output_tokens": 3}}
                if kind == "openrouter":
                    return openrouter_resp("OpenRouter: Lumo.")
                return pplx_resp("Pixa [1]", [("https://pixa.example/", "")])
            return h
        self.fake({"api.openai.com": answer("x", "openai"), "api.anthropic.com": answer("x", "anthropic"),
                   "generativelanguage.googleapis.com": answer("x", "gemini"),
                   "openrouter.ai": answer("x", "openrouter"), "api.perplexity.ai": answer("x", "perplexity")})
        return seen

    def test_the_second_pass_asks_without_search_and_is_kept_apart(self):
        seen = self.routes()
        eng = engines("chatgpt-api", "claude-api", "gemini-api", "or-api", "perplexity-api")
        run = gw.execute(brand(), rivals(), eng, queries(2), no_search_pass=True, max_calls=100)
        # every engine asked once per question with search; all but Perplexity (whose Sonar searches whatever the
        # request says, so its body never carries a tool) once more without
        self.assertEqual(sorted(k for k, with_tools in seen if not with_tools and k != "perplexity"),
                         sorted(["openai", "anthropic", "gemini", "openrouter"] * 2))
        self.assertEqual(sum(1 for k, with_tools in seen if with_tools), 8)
        self.assertEqual(sum(1 for k, _ in seen if k == "perplexity"), 2)
        self.assertEqual(len(run["samples"]), 10)
        self.assertEqual(len(run["memory_samples"]), 8)
        self.assertFalse(any(s.get("cited") for s in run["memory_samples"]))
        m = run["summary"]["memory"]
        per = dict((e["id"], e) for e in m["engines"])
        self.assertEqual(per["perplexity-api"]["status"], "searches_every_call")
        self.assertEqual(per["perplexity-api"]["answered"], 0)
        self.assertEqual((per["chatgpt-api"]["mentioned"], per["chatgpt-api"]["answered"]), (1, 2))
        self.assertEqual(per["chatgpt-api"]["with_search"], {"answered": 2, "mentioned": 2, "mentioned_rate": 1.0})
        self.assertEqual((per["gemini-api"]["mentioned"], m["answered"], m["mentioned"]), (0, 8, 5))
        # the memory answers never enter the cited rate or the samples a diff pairs
        self.assertEqual(run["summary"]["overall"]["planned"], 10)
        self.assertEqual(run["ledger"]["questions_asked"], 18)
        text = gw.render(run)
        self.assertIn("No-search pass (web search off): 8 planned · 8 answered", text)
        self.assertIn("Named from memory, with web search off", text)
        self.assertIn("searches on every call", text)
        self.assertEqual(validate(json.loads(json.dumps(run)), watch_schema()), [])

    def test_an_answer_that_searched_anyway_is_left_out(self):
        self.routes(searched_anyway=True)
        run = gw.execute(brand(), [], engines("chatgpt-api"), queries(2), no_search_pass=True)
        self.assertTrue(all(s.get("searched_anyway") for s in run["memory_samples"]))
        m = run["summary"]["memory"]
        self.assertEqual((m["answered"], m["searched_anyway"], m["engines"][0]["searched_anyway"]), (0, 2, 2))
        self.assertIn("2 searched anyway, left out", gw.render(run))

    def test_off_by_default_and_only_with_a_boolean(self):
        self.routes()
        run = gw.execute(brand(), [], engines("chatgpt-api"), queries(1))
        self.assertNotIn("memory_samples", run)
        self.assertNotIn("memory", run["summary"])
        self.assertNotIn("Named from memory", gw.render(run))
        cfg = RunFile.config(self, {"no_search_pass": "yes"})
        self.assertIn("no_search_pass must be true or false", cfg.errors)
        self.assertEqual(RunFile.config(self, {"no_search_pass": None}).errors, [])

    def test_the_plan_says_what_it_costs_before_anything_is_spent(self):
        cfg = RunFile.config(self, {"no_search_pass": True, "engines": engines("chatgpt-api", "perplexity-api")},
                             queries_csv="query_id,query\nq01,a\nq02,b\nq03,c\n")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = gw.main(["run", "-c", cfg.path, "--dry-run"])
        self.assertEqual(code, 0, err.getvalue())
        self.assertIn("6 questions to ask, + 3 with web search off (the no-search pass) = 9", out.getvalue())
        self.assertIn("no-search pass: paid, 3 calls more: every question again with web search off on chatgpt-api", out.getvalue())
        self.assertIn("perplexity-api: not in the no-search pass", out.getvalue())
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            self.assertEqual(gw.main(["run", "-c", cfg.path, "--max-calls", "7"]), 1)
        self.assertIn("the plan needs 9 questions but the cap is 7", err.getvalue())
        srv = gw.MCPServer(cfg.path, out=io.StringIO())
        dry = srv.call({"name": "run", "arguments": {"dry_run": True}})
        self.assertEqual((dry["structuredContent"]["plan"]["planned_calls"],
                          dry["structuredContent"]["plan"]["no_search_calls"]), (9, 3))
        off = srv.call({"name": "run", "arguments": {"dry_run": True, "no_search_pass": False}})
        self.assertEqual(off["structuredContent"]["plan"]["no_search_calls"], 0)
        self.assertIn("no-search pass: paid", dry["content"][0]["text"])


class Ladders(Base):
    def cfg(self, rows):
        return RunFile.config(self, queries_csv="query_id,query,intent_tier,target_url,ladder,step\n" + rows)

    def test_the_question_file_groups_steps_and_refuses_a_step_twice(self):
        good = self.cfg("a0,best station,list,,pps,0\na1,best station for camping,list,,pps,1\nz,other,list,,,\n")
        qs = good.load_queries()
        self.assertEqual([(q.get("ladder"), q.get("step")) for q in qs], [("pps", 0), ("pps", 1), (None, None)])
        self.assertNotIn("ladder", qs[2])
        self.assertEqual(good.query_warnings, [])
        one = self.cfg("a0,best station,list,,solo,0\n")
        one.load_queries()
        self.assertIn("ladder solo has one step", one.query_warnings[0])
        for rows, needle in (("a0,x,list,,pps,0\na1,y,list,,pps,0\n", "ladder pps has step 0 more than once"),
                             ("a0,x,list,,,1\n", "ladder ''"), ("a0,x,list,,pps,\n", "step must be a whole number"),
                             ("a0,x,list,,pps,1.5\n", "step must be a whole number"),
                             ("a0,x,list,,p p,0\n", "ladder 'p p'")):
            with self.assertRaises(gw.ConfigError) as ctx:
                self.cfg(rows).load_queries()
            self.assertIn(needle, str(ctx.exception))

    def test_where_the_brand_drops_out(self):
        texts = {"best station": "Lumo and Pixa.", "best station for camping": "Pixa only.",
                 "best station for camping under 500": "Pixa again.", "best station for camping with solar": "Lumo."}
        self.fake({"api.openai.com": lambda u, h, b: openai_resp(texts[b["input"][0]["content"]])})
        qs = [{"query_id": "s%d" % i, "query": q, "intent_tier": "", "target_url": "", "ladder": "pps", "step": i}
              for i, q in enumerate(["best station", "best station for camping", "best station for camping under 500",
                                     "best station for camping with solar"])]
        run = gw.execute(brand(), rivals(), engines("chatgpt-api"), qs)
        lad = run["summary"]["ladders"]
        self.assertEqual(len(lad), 1)
        self.assertEqual([(s["step"], s["mentioned"], s["answered"]) for s in lad[0]["steps"]],
                         [(0, 1, 1), (1, 0, 1), (2, 0, 1), (3, 1, 1)])
        self.assertEqual((lad[0]["dropped_at"], lad[0]["halved_at"]), (1, 1))
        self.assertEqual(lad[0]["steps"][0]["engines"], {"chatgpt-api": {"answered": 1, "mentioned": 1, "cited": 0}})
        text = gw.render(run)
        self.assertIn("pps: no answer names Lumo from step 1", text)
        self.assertEqual(validate(json.loads(json.dumps(run)), watch_schema()), [])
        # a base the brand is never named in has nothing to halve
        flat = gw.ladders_block(qs, {"s0": [], "s1": []}, brand(), [])
        self.assertEqual((flat[0]["dropped_at"], flat[0]["halved_at"]), (None, None))


class Roles(unittest.TestCase):
    ENTS = [gw.Entity({"name": "Lumo", "aliases": ["鹿末"]}, you=True), gw.Entity({"name": "Pixa"})]

    def roles(self, text):
        return gw.mention_roles(text, self.ENTS)

    def test_the_rules(self):
        cases = [
            ("1. **Lumo** – long battery life.\n2. **Pixa** – cheaper.", ["selected", "selected"]),
            ("| Lumo | 3 years |\n| Pixa | 1 year |", ["selected", "selected"]),
            ("### Lumo\nA solid pick.", ["selected", None]),
            ("We recommend Lumo for camping.", ["selected", None]),
            ("Brands such as Lumo and Pixa make these.", ["example", "example"]),
            ("Lumo does not support USB-C charging.", ["excluded", None]),
            ("Lumo doesn’t support fast charging.", ["excluded", None]),         # a typographic apostrophe
            ("Lumo is a brand. It exists.", ["undetermined", None]),
            ("Lumo is not recommended, but Pixa is the best.", ["undetermined", "undetermined"]),   # two brands
            ("- **Lumo**: the best value.\nLumo lacks an app, though.", ["undetermined", None]),     # both fire
            ("Unlike Pixa, Lumo is fine. Lumo lacks an app.", ["excluded", "undetermined"]),
            ("推荐鹿末，续航最好。", ["selected", None]),
            ("鹿末不支持快充。", ["excluded", None]),
            ("例如鹿末和 Pixa 都可以。", ["example", "example"]),
            ("鹿末、Pixa 等品牌都可以。", ["example", "example"]),
            ("鹿末等级很高。", ["undetermined", None]),                            # 等级 is not 等
            ("Lumo is recommended. Lumo also comes like a brick.", ["selected", None]),
            ("Nothing about either.", [None, None]),
        ]
        for text, want in cases:
            self.assertEqual(self.roles(text), want, text)

    def test_counts_add_up_to_the_answers_that_name_the_brand(self):
        c = gw.roles_count(["selected", None, "example", "selected", "undetermined"])
        self.assertEqual(c, {"selected": 2, "example": 1, "excluded": 0, "undetermined": 1})
        self.assertEqual(list(c), list(gw.ROLE_STATES))


class NewSummaryFields(Base):
    def test_a_run_saved_before_them_gets_them_when_reported(self):
        run = synth("20261012T163334Z", {("q1", "chatgpt-api"): [True], ("q2", "chatgpt-api"): [False]})
        for k in ("first_search", "ladders"):
            del run["summary"][k]
        for e in run["summary"]["engines"] + run["summary"]["share_of_voice"]:
            del e["roles"]
        sm = gw.summary_of(run)
        self.assertIn("first_search", sm)
        self.assertEqual(sm["ladders"], [])
        self.assertEqual(sm["share_of_voice"][0]["roles"]["undetermined"], 0)
        self.assertIs(gw.summary_of(dict(run, summary=sm)), sm)


# ── 1.10.0: by country, by language, and the change a sample can see ──
class CountriesAndLanguages(Base):
    QS = ("query_id,query,intent_tier,target_url,country,language\n"
          "q1,best power station,list,,,\nq2,beste Powerstation für Camping,list,,de,\n"
          "q3,最好的移动电源,list,,CN,zh-Hans\nq4,power station,list,,,\n")

    def test_language_is_read_from_the_text_only_when_nothing_sets_it(self):
        for text, want in (("best portable power station", "en"), ("welche Powerstation ist die beste", "de"),
                           ("quel est le meilleur", "fr"), ("cuál es la mejor", "es"), ("qual é o melhor", "pt"),
                           ("qual è il migliore", "it"), ("wat is de beste", "nl"), ("最好的移动电源", "zh"),
                           ("おすすめのポータブル電源", "ja"), ("휴대용 배터리 추천", "ko"), ("power station", "und"), ("", "und")):
            self.assertEqual(gw.infer_language(text), want, text)
        self.assertEqual(gw.question_language({"query": "best x", "language": "pt-BR"}, "de"), ("pt-BR", False))
        self.assertEqual(gw.question_language({"query": "best x"}, "de"), ("de", False))
        self.assertEqual(gw.question_language({"query": "best x"}), ("en", True))

    def test_the_question_file_and_the_config_take_country_and_language(self):
        cfg = RunFile.config(self, {"country": "US", "language": "en"}, queries_csv=self.QS)
        self.assertEqual(cfg.errors, [])
        qs = cfg.load_queries()
        self.assertEqual([(q.get("country"), q.get("language")) for q in qs],
                         [(None, None), ("DE", None), ("CN", "zh-Hans"), (None, None)])
        self.assertTrue(RunFile.config(self, {"language": "English"}).errors)
        for rows, needle in (("q1,x,list,,USA,\n", "country must be a two-letter ISO code"),
                             ("q1,x,list,,US,english!\n", "language must be a language tag")):
            with self.assertRaises(gw.ConfigError) as ctx:
                RunFile.config(self, queries_csv="query_id,query,intent_tier,target_url,country,language\n" + rows
                               ).load_queries()
            self.assertIn(needle, str(ctx.exception))
        sc = config_schema()
        self.assertEqual(sc["properties"]["language"]["pattern"], "^(%s)?$" % gw.LANGUAGE_RE.pattern.strip("^$"))

    def test_each_country_and_language_is_reported_on_its_own(self):
        sent = []

        def h(u, hd, b):
            loc = ((b.get("tools") or [{}])[0].get("user_location") or {}).get("country")
            sent.append((b["input"][0]["content"], loc))
            return openai_resp("Lumo.", [("https://lumo.example/a", "")] if "beste" in b["input"][0]["content"] else [])
        self.fake({"api.openai.com": h})
        cfg = RunFile.config(self, {"country": "US", "engines": engines("chatgpt-api")}, queries_csv=self.QS)
        run = gw.execute(cfg.brand, [], cfg.engines, cfg.load_queries(), 1, cfg.country)
        # a question's own country is what the engine is told
        self.assertEqual(sorted(sent), sorted([("best power station", "US"), ("beste Powerstation für Camping", "DE"),
                                               ("最好的移动电源", "CN"), ("power station", "US")]))
        sm = run["summary"]
        self.assertEqual([(r["country"], r["questions"], r["cited"]) for r in sm["by_country"]],
                         [("CN", 1, 0), ("DE", 1, 1), ("US", 2, 0)])
        self.assertEqual([(r["language"], r["inferred"]) for r in sm["by_language"]],
                         [("de", 1), ("en", 1), ("und", 1), ("zh-Hans", 0)])
        text = gw.render(run)
        self.assertIn("These rates pool 3 countries and 4 languages", text)
        self.assertIn("By country (where the engines were told the question is asked from)", text)
        self.assertIn("By language (the language each question is written in)", text)
        self.assertEqual(validate(json.loads(json.dumps(run)), watch_schema()), [])
        # one country, one language: the tables would repeat the headline, so they are not printed
        self.fake({"api.openai.com": lambda u, hd, b: openai_resp("Lumo.")})
        one = gw.execute(brand(), [], engines("chatgpt-api"), queries(2), 1, "US")
        self.assertEqual(len(one["summary"]["by_country"]), 1)
        self.assertNotIn("By country", gw.render(one))
        self.assertNotIn("These rates pool", gw.render(one))

    def test_a_question_asked_from_another_country_is_neither_paired_nor_pooled(self):
        a = synth("20261005T083000Z", dict((("q%02d" % i, "chatgpt-api"), [True]) for i in range(8)))
        b = synth("20261012T083000Z", dict((("q%02d" % i, "chatgpt-api"), [False]) for i in range(8)))
        b["queries"][0]["country"] = "DE"
        d = gw.diff_runs(a, b)
        self.assertEqual(d["overall"]["n_questions"], 7)
        self.assertTrue(any("q00: asked from another country" in n for n in d["notes"]))
        self.assertTrue(any("asked from another country" in w for w in gw.pool_mismatch(a, b)))
        self.assertEqual(gw.pool_mismatch(a, a), [])


class Detectable(Base):
    def test_the_formula_and_its_bounds(self):
        self.assertEqual(gw.detectable_pp(0.5, 20), 44.3)        # (1.96 + 0.84) * sqrt(0.5 / 20) * 100
        self.assertEqual(gw.detectable_pp(0.5, 80), 22.1)
        self.assertEqual(gw.detectable_pp(0.5, 2), 100.0)        # a rate cannot move further
        self.assertIsNone(gw.detectable_pp(0.5, 0))
        d = gw.detectable(10, 60, 30)
        self.assertEqual((d["rate"], d["questions_pp"], d["answers_pp"]), (0.1875, 28.2, 20.0))
        self.assertEqual(gw.detectable(0, 40, 40)["rate"], round(2 / 44.0, 4))      # 0 of n is not a rate frozen at 0
        self.assertIn("no change in the cited rate, however large", gw.detectable_lines(2, 4)[0])
        self.assertIn("smaller than about 36 pts", gw.detectable_lines(30, 240)[0])

    def test_the_dry_run_and_the_report_say_it(self):
        cfg = RunFile.config(self, {"engines": engines("chatgpt-api")}, queries_csv=CountriesAndLanguages.QS)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(gw.main(["run", "-c", cfg.path, "--dry-run"]), 0)
        self.assertIn("detectable: at 95% confidence and 80% power", out.getvalue())
        self.assertIn("detectable in DE (1 question)", out.getvalue())
        srv = gw.MCPServer(cfg.path, out=io.StringIO())
        plan = srv.call({"name": "run", "arguments": {"dry_run": True}})["structuredContent"]["plan"]
        self.assertEqual((plan["detectable"]["questions"], plan["detectable"]["questions_pp"]), (4, 99.1))
        self.assertEqual([c["country"] for c in plan["detectable"]["by_country"]], ["CN", "DE", None])
        run = synth("20261012T083000Z", dict((("q%02d" % i, "chatgpt-api"), [i < 10]) for i in range(30)))
        self.assertEqual(run["summary"]["detectable"]["questions"], 30)
        self.assertIn("Smallest change a diff of two runs like this is likely to see", gw.render(run))


# ── 1.10.0: engine events, competitors that move together, per-answer benchmarks ──
def with_rivals(run, cited):
    """run with Pixa and Trailcell tracked, each answer citing them as cited[(query_id, engine)] says (a set of
    names), and the summary computed again."""
    run["competitors"] = [r.as_json() for r in rivals()]
    for s in run["samples"]:
        names = cited.get((s["query_id"], s["engine"]), set())
        s["competitors"] = dict((r.name, {"cited": r.name in names, "rank": 2 if r.name in names else None,
                                          "mentioned": r.name in names}) for r in rivals())
        s["citations"] = s["citations"] + [{"url": "https://%s/" % r.domains[0], "domain": r.domains[0], "title": ""}
                                           for r in rivals() if r.name in names]
    run["summary"] = gw.summarize(run)
    return run


# an event made up for the tests: the published list is empty until an event is observed or documented
FAKE_EVENT = {"id": "test-event", "date": "2026-10-09", "date_end": None, "engine": "chatgpt", "providers": ["openai"],
              "surface": "api", "observed": "a made-up event for the tests", "status": "observed", "verified": True,
              "source": "https://example.com/test"}


class EngineChanges(Base):
    def pair(self, rivals_after):
        qs = ["q%02d" % i for i in range(10)]
        a = with_rivals(synth("20261005T083000Z", dict(((q, "chatgpt-api"), [True]) for q in qs)),
                        dict(((q, "chatgpt-api"), {"Pixa", "Trailcell"}) for q in qs))
        b = with_rivals(synth("20261012T083000Z", dict(((q, "chatgpt-api"), [False]) for q in qs)),
                        dict(((q, "chatgpt-api"), rivals_after) for q in qs))
        return a, b

    def test_the_events_file_and_the_cli_list_are_one_list_and_hold_only_checkable_events(self):
        with io.open(os.path.join(HERE, "..", "reference", "engine-events.json"), encoding="utf-8") as f:
            ref = json.load(f)
        self.assertEqual(ref["events"], gw.ENGINE_EVENTS)
        # nothing is listed until geo-score observes an event or its operator documents one
        self.assertEqual(gw.ENGINE_EVENTS, [])
        with io.open(os.path.join(HERE, "..", "reference", "engine-events.md"), encoding="utf-8") as f:
            md = f.read()
        self.assertIn("None yet.", md)
        for ev in gw.ENGINE_EVENTS:
            self.assertIn(ev["id"], md)
            self.assertTrue(set(ev["providers"]) <= set(gw.PROVIDERS), ev["id"])
            self.assertIn(ev["status"], gw.EVENT_STATUS)
            self.assertIn("https://", ev["source"], ev["id"])
        self.assertEqual(sorted(gw.EVENT_STATUS), sorted(watch_schema()["$defs"]["engine_event"]["properties"]["status"]["enum"]))

    def test_events_are_matched_by_date_and_provider(self):
        with mock.patch.object(gw, "ENGINE_EVENTS", [FAKE_EVENT, dict(FAKE_EVENT, id="range", date="2026-10-20",
                                                                      date_end="2026-10-31")]):
            self.assertEqual([e["id"] for e in gw.events_between("2026-10-01", "2026-10-25", ["openai"])],
                             ["test-event", "range"])
            self.assertEqual([e["id"] for e in gw.events_between("2026-10-25", "2026-11-05", ["openai"])], ["range"])
            self.assertEqual(gw.events_between("2026-10-01", "2026-10-25", ["perplexity"]), [])
            self.assertEqual(gw.events_between("2026-11-01", "2026-11-25", ["openai"]), [])
        self.assertEqual(gw.events_between("2026-01-01", "2026-12-31", ["openai"]), [])

    def test_competitors_that_moved_with_you_flag_a_possible_engine_change(self):
        a, b = self.pair(set())
        self.assertEqual(gw.diff_runs(a, b)["events"], [])          # no event listed: the flag stands on the runs alone
        with mock.patch.object(gw, "ENGINE_EVENTS", [FAKE_EVENT]):
            d = gw.diff_runs(a, b)
        row = d["engines"][0]
        self.assertEqual(row["verdict"], "change")
        self.assertTrue(row["possible_engine_change"])
        self.assertEqual([(m["name"], m["delta_pp"], m["moved"]) for m in row["competitor_moves"]],
                         [("Pixa", -100.0, True), ("Trailcell", -100.0, True)])
        self.assertTrue(any("possibly an engine change, not one of yours" in n for n in d["notes"]))
        # the run dates straddle the (made-up) event
        self.assertEqual([e["id"] for e in d["events"]], ["test-event"])
        self.assertTrue(any(n.startswith("engine event between these runs: 2026-10-09, chatgpt: a made-up event for "
                                         "the tests (observed by geo-score") for n in d["notes"]))
        self.assertTrue(any("cites fewer pages per answer: 3.0 before, 0.0 after" in n for n in d["notes"]))
        self.assertEqual(row["per_answer"]["before"]["citations"], 3.0)
        text = gw.render_diff(d)
        self.assertIn("possibly an engine change: see the notes", text)
        self.assertIn("Tracked competitors over the same asks", text)
        self.assertIn("Per answer, before → after", text)
        self.assertEqual(validate(json.loads(json.dumps(d)), watch_schema()["$defs"]["diff"], watch_schema()), [])

    def test_a_drop_of_yours_alone_is_not_flagged(self):
        a, b = self.pair({"Pixa", "Trailcell"})
        d = gw.diff_runs(a, b)
        self.assertEqual(d["engines"][0]["verdict"], "change")
        self.assertFalse(d["engines"][0]["possible_engine_change"])
        self.assertEqual([m["moved"] for m in d["engines"][0]["competitor_moves"]], [False, False])
        self.assertFalse(any("possibly an engine change" in n for n in d["notes"]))

    def test_competitors_moving_together_is_noted_even_when_you_did_not_move(self):
        qs = ["q%02d" % i for i in range(10)]
        a = with_rivals(synth("20261105T083000Z", dict(((q, "chatgpt-api"), [True]) for q in qs)),
                        dict(((q, "chatgpt-api"), {"Pixa", "Trailcell"}) for q in qs))
        b = with_rivals(synth("20261112T083000Z", dict(((q, "chatgpt-api"), [True]) for q in qs)), {})
        d = gw.diff_runs(a, b)
        self.assertEqual(d["engines"][0]["verdict"], "within noise")
        self.assertTrue(any("2 of 2 tracked competitors moved down together" in n for n in d["notes"]))
        self.assertEqual(d["events"], [])

    def test_the_report_gives_the_benchmarks_and_the_recent_events(self):
        run = with_rivals(synth("20261020T083000Z", {("q1", "chatgpt-api"): [True], ("q2", "chatgpt-api"): [False]}),
                          {("q1", "chatgpt-api"): {"Pixa"}})
        run["samples"][0]["answer"] = "1. **Lumo** – solid.\n2. **Pixa** – cheaper.\n- a third option"
        self.assertEqual(gw.summarize(run)["events"], [])
        with mock.patch.object(gw, "ENGINE_EVENTS", [FAKE_EVENT, dict(FAKE_EVENT, id="later", date="2026-10-20")]):
            run["summary"] = gw.summarize(run)
        pa = run["summary"]["engines"][0]["per_answer"]
        self.assertEqual(pa, {"answers": 2, "citations": 1.0, "tracked_named": 1.0, "tracked_selected": 1.0,
                              "list_items": 1.5})
        self.assertEqual([e["date"] for e in run["summary"]["events"]], ["2026-10-09", "2026-10-20"])
        text = gw.render(run)
        self.assertIn("Per answer, per engine (benchmarks of the engine, not of a brand)", text)
        self.assertIn("Engine changes reported in the 30 days before this run", text)
        self.assertEqual(validate(json.loads(json.dumps(run)), watch_schema()), [])
        self.assertEqual(gw.per_answer_block([], []), {"answers": 0, "citations": None, "tracked_named": None,
                                                      "tracked_selected": None, "list_items": None})


class PipedDecoy(unittest.TestCase):
    def test_a_geo_watch_py_in_the_current_directory_is_never_loaded(self):
        d = tempfile.mkdtemp(prefix="geo-score-decoy-")
        try:
            with io.open(os.path.join(d, "geo_watch.py"), "w", encoding="utf-8") as f:
                f.write("print('DECOY EXECUTED')\n__version__ = '0.0.0'\ndef main(a=None, prog=None):\n    return 0\n")
            with io.open(os.path.join(HERE, "geo_score.py"), "rb") as f:
                src = f.read()
            p = subprocess.run([sys.executable, "-", "watch", "runs"], input=src, capture_output=True, cwd=d, timeout=60)
            self.assertEqual(p.returncode, 2)
            self.assertNotIn(b"DECOY", p.stdout + p.stderr)
        finally:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=1)
