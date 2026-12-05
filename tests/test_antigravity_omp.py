"""Google Antigravity sign-in and models, done the way Oh My Pi does it. Offline."""
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from test_capabilities import CapCase  # noqa: E402
from src.pi.ai import discovery, oauth  # noqa: E402
from src.pi.ai.models import ModelRegistry  # noqa: E402
from src.pi.commands import Commands  # noqa: E402

ROSTER = {
    "gemini-3.8-flash-low": {"displayName": "Gemini 3.8 Flash (Low)", "supportsImages": True, "thinkingLevel": 1},
    "gemini-3.8-flash-high": {"displayName": "Gemini 3.8 Flash (High)", "supportsImages": True, "thinkingLevel": 3},
    "gemini-4-argon-disabled": {"displayName": "Gemini 4 Argon", "disabled": True, "model": "MODEL_PLACEHOLDER_M421"},
    "gemini-2.5-pro": {"displayName": "Gemini 2.5 Pro"},
    "chat_20706": {"displayName": "chat"},
    "internal-thing": {"displayName": "Internal", "isInternal": True},
    "claude-sonnet-5-5-medium": {"displayName": "Claude Sonnet 5.5 (Medium)", "supportsImages": True},
}


class TestClientIdentity(unittest.TestCase):
    def setUp(self):
        oauth._ag_version.update(found=None, failed_at=0.0)
        self.addCleanup(lambda: oauth._ag_version.update(found=None, failed_at=0.0))

    def test_manifest_version_parsing(self):
        self.assertEqual(oauth.parse_antigravity_manifest_version("files:\n  - url: x\nversion: 2.36.0\npath: y"), "2.36.0")
        self.assertEqual(oauth.parse_antigravity_manifest_version("version: '2.40.1'  # latest"), "2.40.1")
        self.assertIsNone(oauth.parse_antigravity_manifest_version("version: beta"))
        self.assertIsNone(oauth.parse_antigravity_manifest_version("nothing here"))

    def test_user_agent_follows_platform_version_and_overrides(self):
        with mock.patch.dict(os.environ, {"OMNI_OFFLINE": "1"}), mock.patch.object(sys, "platform", "darwin"):
            self.assertEqual(oauth.antigravity_user_agent(),
                             "antigravity/hub/2.26.0 (aidev_client; os_type=darwin; arch=arm64; cl=1005016104)")
        with mock.patch.dict(os.environ, {"OMNI_OFFLINE": "1"}), mock.patch.object(sys, "platform", "freebsd13"):
            self.assertIn("os_type=linux; arch=amd64", oauth.antigravity_user_agent())     # the closest real build
        with mock.patch.dict(os.environ, {"PI_AI_ANTIGRAVITY_VERSION": "9.9.9", "PI_AI_ANTIGRAVITY_OS": "x"}):
            self.assertTrue(oauth.antigravity_user_agent().startswith("antigravity/hub/9.9.9 (aidev_client; os_type=x;"))

    def test_version_lookup_once_and_backs_off_after_failure(self):
        class Resp:
            def __init__(self, body):
                self.body = body

            def read(self, n=-1):
                return self.body

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False
        calls = []

        def ok(req, timeout=None):
            calls.append(req.full_url)
            return Resp(b"version: 2.37.4\n")
        env = {k: v for k, v in os.environ.items() if k not in ("PI_OFFLINE", "OMNI_OFFLINE", "PI_AI_ANTIGRAVITY_VERSION", "OMNI_ANTIGRAVITY_VERSION")}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(oauth.urllib.request, "urlopen", side_effect=ok):
            self.assertEqual(oauth.antigravity_version(), "2.37.4")
            self.assertEqual(oauth.antigravity_version(), "2.37.4")
        self.assertEqual(len(calls), 1)
        oauth._ag_version.update(found=None, failed_at=0.0)
        failing = mock.Mock(side_effect=OSError("offline"))
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(oauth.urllib.request, "urlopen", failing):
            self.assertEqual(oauth.antigravity_version(), oauth.DEFAULT_ANTIGRAVITY_VERSION)
            self.assertEqual(oauth.antigravity_version(), oauth.DEFAULT_ANTIGRAVITY_VERSION)
        self.assertEqual(failing.call_count, 1)                                       # not retried at once

    def test_cloud_code_requests_carry_the_identity(self):
        with mock.patch.object(oauth, "http_json", return_value={}) as hj, mock.patch.dict(os.environ, {"OMNI_OFFLINE": "1"}):
            oauth._cloud_code(":loadCodeAssist", "TOKEN", {"metadata": {}})
        headers = hj.call_args.kwargs["headers"]
        self.assertEqual(headers["Authorization"], "Bearer TOKEN")
        self.assertTrue(headers["User-Agent"].startswith("antigravity/hub/"))
        self.assertEqual(headers["Content-Type"], "application/json")


class TestSignIn(unittest.TestCase):
    def test_refresh_rediscovers_a_missing_project(self):
        tok = {"access_token": "new", "expires_in": 3600}
        with mock.patch.object(oauth, "antigravity_client", return_value=("cid", "sec")), \
                mock.patch.object(oauth, "http_json", return_value=tok), \
                mock.patch.object(oauth, "discover_antigravity_project", return_value="proj-9") as disc:
            kept = oauth.refresh_antigravity({"type": "oauth", "refresh": "r", "projectId": "proj-1", "email": "a@b"})
            self.assertEqual((kept["access"], kept["projectId"], kept["email"]), ("new", "proj-1", "a@b"))
            disc.assert_not_called()
            found = oauth.refresh_antigravity({"type": "oauth", "refresh": "r"})
        self.assertEqual(found["projectId"], "proj-9")

    def test_validation_required_message(self):
        raw = ("Your account needs verification. https://accounts.google.com/signin/continue?sarp=1&scc=1 "
               "to continue")
        msg = oauth._validation_message(raw, "me@example.com")
        self.assertIn("verify this account (me@example.com)", msg)
        self.assertIn("https://accounts.google.com/signin/continue?sarp=1&scc=1", msg)
        self.assertIsNone(oauth._validation_message("quota exceeded"))


class TestRoster(CapCase):
    def test_unavailable_and_internal_rows_are_dropped(self):
        built = discovery.build_antigravity_models(ROSTER)
        ids = sorted(m["id"] for m in built)
        self.assertEqual(ids, ["claude-sonnet-5-5", "gemini-3.8-flash"])

    def test_discovered_roster_replaces_the_bundled_list(self):
        reg = ModelRegistry(self.agent)
        bundled = {m["id"] for m in reg.all() if m["provider"] == "google-antigravity"}
        self.assertIn("gemini-2.5-flash", bundled)                                    # the bundled names before discovery
        reg.set_discovered_models("google-antigravity", discovery.build_antigravity_models(ROSTER))
        now = sorted(m["id"] for m in reg.all() if m["provider"] == "google-antigravity")
        self.assertEqual(now, ["claude-sonnet-5-5", "gemini-3.8-flash"])
        self.assertTrue(any(m["provider"] == "anthropic" for m in reg.all()))       # other providers untouched
        reg.set_discovered_models("google-antigravity", [])                           # an empty roster keeps the bundled list
        self.assertIn("gemini-2.5-flash", {m["id"] for m in reg.all() if m["provider"] == "google-antigravity"})

    def test_cached_roster_is_authoritative_at_startup(self):
        discovery.save_cached_provider(self.agent, "google-antigravity", discovery.build_antigravity_models(ROSTER))
        ids = sorted(m["id"] for m in ModelRegistry(self.agent).all() if m["provider"] == "google-antigravity")
        self.assertEqual(ids, ["claude-sonnet-5-5", "gemini-3.8-flash"])

    def test_login_loads_the_roster_and_leaves_a_dead_model(self):
        s = self.session(profile="tcoder")
        s.set_model(s.registry.find("google-antigravity", "gemini-2.5-flash"))
        notes = []

        class P:
            def notify(self, text, level="info"):
                notes.append((level, text))

            def __getattr__(self, name):
                return lambda *a, **k: None

        def fake_refresh(providers=None, force=False, allow_network=True):
            s.registry.set_discovered_models("google-antigravity", discovery.build_antigravity_models(ROSTER))
            return {"updated": [{"provider": "google-antigravity", "count": 2}], "errors": {}}
        cred = {"type": "oauth", "access": "a", "refresh": "r", "expires": 9_999_999_999_999, "projectId": "p", "email": "me@x"}
        with mock.patch.object(oauth, "login", return_value=cred), mock.patch.object(s, "refresh_models", side_effect=fake_refresh) as rm:
            Commands(s, P())._oauth_login("google-antigravity")
        rm.assert_called_once_with(providers=["google-antigravity"], force=True)
        self.assertEqual(s.model["provider"], "google-antigravity")
        self.assertIn(s.model["id"], ("claude-sonnet-5-5", "gemini-3.8-flash"))     # not the dead bundled name
        self.assertTrue(any("Loading the models" in t for _l, t in notes))

    def test_login_reports_a_failed_roster(self):
        s = self.session(profile="tcoder")
        notes = []

        class P:
            def notify(self, text, level="info"):
                notes.append((level, text))

            def __getattr__(self, name):
                return lambda *a, **k: None
        cred = {"type": "oauth", "access": "a", "refresh": "r", "expires": 9_999_999_999_999, "projectId": "p"}
        with mock.patch.object(oauth, "login", return_value=cred), \
                mock.patch.object(s, "refresh_models", return_value={"updated": [], "errors": {"google-antigravity": "HTTP 403"}}):
            Commands(s, P())._oauth_login("google-antigravity")
        self.assertTrue(any(l == "warning" and "HTTP 403" in t and "/model refresh google-antigravity" in t for l, t in notes))



import importlib  # noqa: E402
st = importlib.import_module("src.pi.ai.stream")

ROSTER2 = {
    "gemini-3.8-flash-tiered": {"model": "MODEL_PLACEHOLDER_M322", "maxOutputTokens": 65536, "thinkingLevel": 3},
    "claude-sonnet-5-5-low": {"displayName": "Claude Sonnet 5.5 (Low)", "model": "MODEL_PLACEHOLDER_M403", "maxOutputTokens": 64000, "thinkingLevel": 1},
    "claude-sonnet-5-5-high": {"displayName": "Claude Sonnet 5.5 (High)", "model": "MODEL_PLACEHOLDER_M405", "maxOutputTokens": 64000, "thinkingLevel": 3},
}
SORTS = [{"groups": [{"modelIds": ["claude-sonnet-5-5-low", "claude-sonnet-5-5-high"]}]}]
TOOL = {"name": "read", "description": "Read a file", "parameters": {"type": "object", "properties": {
    "path": {"type": "string"}, "mode": {"type": "string", "enum": ["", "fast"]}}}}


def convo():
    return {"systemPrompt": "Be brief.", "tools": [TOOL], "messages": [
        {"role": "user", "content": "read a.txt", "timestamp": 0},
        {"role": "assistant", "content": [{"type": "toolCall", "id": "call_1", "name": "read", "arguments": {"path": "a.txt"}},
                                          {"type": "toolCall", "id": "call_2", "name": "read", "arguments": {"path": "b.txt"}}]},
        {"role": "toolResult", "toolCallId": "call_1", "toolName": "read", "content": [{"type": "text", "text": "A"}]},
        {"role": "toolResult", "toolCallId": "call_2", "toolName": "read", "content": [{"type": "text", "text": "B"}]}]}


def sse_ok(*_a, **_k):
    yield {"response": {"candidates": [{"content": {"parts": [{"text": "ok"}]}, "finishReason": "STOP"}]}}


class TestOmpRequest(unittest.TestCase):
    def models(self):
        return {m["id"]: m for m in discovery.build_antigravity_models(ROSTER2, SORTS)}

    def test_roster_is_not_limited_to_recommended_and_keeps_tier_constants(self):
        built = self.models()
        self.assertEqual(sorted(built), ["claude-sonnet-5-5", "gemini-3.8-flash"])      # the tiered Flash is kept
        self.assertEqual(built["claude-sonnet-5-5"]["wireProfiles"]["claude-sonnet-5-5-high"],
                         {"modelEnum": "MODEL_PLACEHOLDER_M405", "maxOutputTokens": 64000, "thinkingLevel": "HIGH"})

    def test_body_matches_omp(self):
        m = self.models()["claude-sonnet-5-5"]
        state = {}
        body = st.antigravity_request(m, convo(), {"reasoning": "high", "projectId": "proj-1"}, state)
        self.assertEqual(list(body), ["project", "requestId", "request", "model", "userAgent"])
        self.assertEqual((body["project"], body["model"], body["userAgent"]), ("proj-1", "claude-sonnet-5-5-high", "antigravity"))
        req = body["request"]
        self.assertEqual(req["systemInstruction"], {"role": "user", "parts": [{"text": "Be brief."}]})
        self.assertEqual(req["toolConfig"], {"functionCallingConfig": {"mode": "VALIDATED"}})
        self.assertEqual(req["generationConfig"], {"maxOutputTokens": 64000,
                                                   "thinkingConfig": {"includeThoughts": True, "thinkingLevel": "HIGH"}})
        labels = req["labels"]
        self.assertEqual(list(labels), sorted(labels))                                   # alphabetical, like the client
        self.assertEqual((labels["model_enum"], labels["used_claude"], labels["used_non_gemini_model"], labels["last_step_index"]),
                         ("MODEL_PLACEHOLDER_M405", "true", "true", "3"))
        self.assertTrue(req["sessionId"].startswith("-") and req["sessionId"][1:].isdigit())
        parts = body["requestId"].split("/")
        self.assertEqual((parts[0], parts[1], parts[3], parts[4]), ("agent", state["agentId"], state["trajectoryId"], "4"))
        self.assertEqual(labels["request_id"], f"{state['trajectoryId']}-0")
        again = st.antigravity_request(m, convo(), {"reasoning": "high", "projectId": "proj-1"}, state)
        self.assertEqual((again["request"]["labels"]["request_id"], again["requestId"].split("/")[4]),
                         (f"{state['trajectoryId']}-1", "5"))                            # the step never moves backwards
        calls = [p for c in req["contents"] for p in c["parts"] if "functionCall" in p]
        results = [p for c in req["contents"] for p in c["parts"] if "functionResponse" in p]
        self.assertEqual([p["functionCall"]["id"] for p in calls], ["call_1", "call_2"])     # Claude needs the ids
        self.assertEqual([p["functionResponse"]["id"] for p in results], ["call_1", "call_2"])
        self.assertFalse(any("thoughtSignature" in p for p in calls))
        self.assertEqual(len([c for c in req["contents"] if any("functionResponse" in p for p in c["parts"])]), 1)

    def test_gemini_gets_the_sentinel_on_the_first_call_only_and_no_ids(self):
        body = st.antigravity_request(self.models()["gemini-3.8-flash"], convo(), {"reasoning": "low", "projectId": "p"})
        self.assertEqual(body["model"], "gemini-3.8-flash-tiered")
        self.assertEqual(body["request"]["generationConfig"]["thinkingConfig"], {"includeThoughts": True, "thinkingLevel": "HIGH"})
        self.assertEqual((body["request"]["labels"]["used_claude"], body["request"]["labels"]["used_non_gemini_model"]), ("false", "false"))
        calls = [p for c in body["request"]["contents"] for p in c["parts"] if "functionCall" in p]
        self.assertEqual([p.get("thoughtSignature") for p in calls], ["skip_thought_signature_validator", None])
        self.assertFalse(any("id" in p["functionCall"] for p in calls))

    def test_thinking_off_sends_no_thinking_config(self):
        body = st.antigravity_request(self.models()["claude-sonnet-5-5"], convo(), {"reasoning": "off", "projectId": "p"})
        self.assertNotIn("thinkingConfig", body["request"]["generationConfig"])

    def test_empty_enum_values_are_dropped_for_google(self):
        self.assertEqual(st.gemini_schema(TOOL["parameters"])["properties"]["mode"]["enum"], ["fast"])
        self.assertNotIn("enum", st.gemini_schema({"type": "integer", "enum": [1, 2]}))
        self.assertNotIn("enum", st.gemini_schema({"type": "string", "enum": [""]}))

    def test_structured_key_is_accepted(self):
        seen = {}

        def fake_sse(url, headers, body, signal, on_response=None):
            seen.update(url=url, auth=headers["Authorization"], project=body["project"])
            yield from sse_ok()
        with mock.patch.object(st, "_sse", fake_sse), mock.patch.dict(os.environ, {"OMNI_OFFLINE": "1"}):
            events = list(st.stream_antigravity(self.models()["gemini-3.8-flash"],
                                                {"systemPrompt": "", "messages": [{"role": "user", "content": "hi", "timestamp": 0}]},
                                                {"apiKey": json.dumps({"token": "TKN", "projectId": "pp"})}))
        self.assertEqual((seen["auth"], seen["project"]), ("Bearer TKN", "pp"))
        self.assertTrue(seen["url"].endswith("/v1internal:streamGenerateContent?alt=sse"))
        self.assertEqual(events[-1]["message"]["content"][0]["text"], "ok")

    def test_endpoint_fails_over_before_anything_is_shown(self):
        calls = []

        def flaky(url, headers, body, signal, on_response=None):
            calls.append(url)
            if "sandbox" not in url:
                raise st.ProviderError("503 unavailable", status=503)
            yield from sse_ok()
        st._AG_GOOD_ENDPOINT.clear()
        self.addCleanup(st._AG_GOOD_ENDPOINT.clear)
        m = self.models()["gemini-3.8-flash"]
        ctx = {"messages": [{"role": "user", "content": "hi", "timestamp": 0}]}
        with mock.patch.object(st, "_sse", flaky), mock.patch.dict(os.environ, {"OMNI_OFFLINE": "1"}):
            list(st.stream_antigravity(m, ctx, {"apiKey": "t", "projectId": "p"}))
            self.assertEqual([u.split("//")[1].split("/")[0] for u in calls],
                             ["daily-cloudcode-pa.googleapis.com", "daily-cloudcode-pa.sandbox.googleapis.com"])
            calls.clear()
            list(st.stream_antigravity(m, ctx, {"apiKey": "t", "projectId": "p"}))
        self.assertIn("sandbox", calls[0])                                              # the last good endpoint goes first



class TestOmpRetryPolicy(unittest.TestCase):
    """OMP google-gemini-cli: one attempt per endpoint, a temporary error (408, 429, 5xx) moves to the next endpoint,
    and only the last endpoint retries - 1 + 3 attempts, waiting Google's hint or 1 s, 2 s, 4 s, within 5 minutes."""

    def setUp(self):
        st._AG_GOOD_ENDPOINT.clear()
        self.addCleanup(st._AG_GOOD_ENDPOINT.clear)
        self.model = {"id": "gemini-3.8-flash", "provider": "google-antigravity", "api": "google-antigravity", "reasoning": False,
                      "baseUrl": "https://daily-cloudcode-pa.googleapis.com", "wireVariants": {"default": "gemini-3.8-flash-tiered"}}
        self.ctx = {"messages": [{"role": "user", "content": "hi", "timestamp": 0}]}
        self.calls, self.waits = [], []

    def run_with(self, script):
        """script: list of (status | None for ok, body) consumed per request."""
        steps = list(script)

        def fake(url, headers, body, signal, on_response=None):
            self.calls.append("sandbox" if "sandbox" in url else "daily")
            status, text = steps.pop(0)
            if status is not None:
                raise st.ProviderError(f"{status} x", status=status, body=text)
            yield from sse_ok()
        with mock.patch.object(st, "_sse", fake), mock.patch.object(st, "_ag_wait", side_effect=lambda sec, _sig: self.waits.append(sec)), \
                mock.patch.dict(os.environ, {"OMNI_OFFLINE": "1"}):
            return list(st.stream_antigravity(self.model, self.ctx, {"apiKey": "t", "projectId": "p"}))

    def test_429_moves_to_the_sandbox_endpoint_at_once(self):
        events = self.run_with([(429, "Resource has been exhausted"), (None, "")])
        self.assertEqual(self.calls, ["daily", "sandbox"])
        self.assertEqual(self.waits, [])                                                # no waiting before failover
        self.assertEqual(events[-1]["message"]["content"][0]["text"], "ok")

    def test_last_endpoint_retries_with_backoff_then_succeeds(self):
        self.run_with([(429, ""), (429, ""), (503, ""), (None, "")])
        self.assertEqual(self.calls, ["daily", "sandbox", "sandbox", "sandbox"])
        self.assertEqual(self.waits, [1.0, 2.0])

    def test_google_retry_delay_is_honoured(self):
        body = '{"error": {"details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "3.5s"}]}}'
        self.run_with([(429, ""), (429, body), (None, "")])
        self.assertEqual(self.waits, [3.5])

    def test_gives_up_after_four_attempts_on_the_last_endpoint(self):
        with self.assertRaises(st.ProviderError):
            self.run_with([(429, "")] * 5)
        self.assertEqual(self.calls, ["daily"] + ["sandbox"] * 4)
        self.assertEqual(self.waits, [1.0, 2.0, 4.0])

    def test_a_hint_beyond_the_budget_is_reported_at_once(self):
        with self.assertRaises(st.ProviderError):
            self.run_with([(429, ""), (429, '"retryDelay": "900s"')])
        self.assertEqual(self.calls, ["daily", "sandbox"])
        self.assertEqual(self.waits, [])

    def test_other_errors_are_not_retried(self):
        with self.assertRaises(st.ProviderError):
            self.run_with([(400, "bad request")])
        self.assertEqual(self.calls, ["daily"])

    def test_retry_hint_parsing(self):
        mk = lambda **kw: st.ProviderError("x", status=429, **kw)  # noqa: E731
        self.assertEqual(st.antigravity_retry_hint(mk(retry_after=7)), 7.0)
        self.assertEqual(st.antigravity_retry_hint(mk(body='"retryDelay": "250ms"')), 0.25)
        self.assertEqual(st.antigravity_retry_hint(mk(body="retry-after-ms=1500")), 1.5)
        self.assertIsNone(st.antigravity_retry_hint(mk(body="nothing")))


class TestKeyringBlocking(CapCase):
    def test_a_429_does_not_block_a_keyring_key_that_was_not_used(self):
        s = self.session(profile="tcoder")
        with mock.patch.object(s.auth, "_load", return_value={"google-antigravity": {"type": "oauth", "access": "a"}}):
            self.assertEqual(s.auth.key_source("google-antigravity"), "auth.json")
        with mock.patch.object(s.auth, "_load", return_value={}), mock.patch.object(s.auth, "_omni_keyring", return_value=None):
            self.assertEqual(s.auth.key_source("nobody"), "none")


class TestExtensionModelsUseTheBuiltIn(CapCase):
    def test_antigravity_extension_model_switches_to_google_antigravity(self):
        s = self.session(profile="tcoder")
        s.registry.set_discovered_models("google-antigravity", discovery.build_antigravity_models(ROSTER2, SORTS))
        s.registry.register_provider("antigravity", {"api": "faux", "baseUrl": "x", "apiKey": "k", "models": [{"id": "gemini-3.8-flash"}]})
        ext_model = s.registry.find("antigravity", "gemini-3.8-flash")
        s.set_model(ext_model)
        with mock.patch.object(s.auth, "has_auth", side_effect=lambda p: p in ("google-antigravity", "antigravity", "faux")):
            got = s._builtin_antigravity(ext_model)
            self.assertEqual((got["provider"], got["id"]), ("google-antigravity", "gemini-3.8-flash"))
            self.assertEqual(s.model["provider"], "google-antigravity")                # switched for good
            with mock.patch.object(s.settings, "get", side_effect=lambda k, d=None: True if k == "antigravityExtension" else d):
                self.assertIsNone(s._builtin_antigravity(ext_model))                   # opted out
        with mock.patch.object(s.auth, "has_auth", return_value=False):
            self.assertIsNone(s._builtin_antigravity(ext_model))


    def test_a_404_reloads_the_roster_once_and_retries(self):
        from src.pi.ai import Faux
        s = self.session(profile="tcoder")
        old = [{"id": "gem", "name": "Gem", "api": "faux", "reasoning": False, "wireVariants": {"low": "gem-low"}}]
        new = [{"id": "gem", "name": "Gem", "api": "faux", "reasoning": False, "wireVariants": {"default": "gem-tiered"}}]
        s.registry.set_discovered_models("google-antigravity", old)
        s.set_model(s.registry.find("google-antigravity", "gem"))
        calls = []

        def refresh(providers=None, force=False, allow_network=True):
            calls.append((providers, force))
            s.registry.set_discovered_models("google-antigravity", new)
            return {"updated": [{"provider": "google-antigravity", "count": 1}], "errors": {}}
        Faux.queue = [{"error": "Requested entity was not found.", "status": 404}, {"text": "fine"}]
        with mock.patch.object(s, "refresh_models", side_effect=refresh), \
                mock.patch.object(s.auth, "get_api_key", return_value="k"):
            s.prompt("hi")
        last = [e["message"] for e in s.sessions.entries if e["type"] == "message" and e["message"]["role"] == "assistant"][-1]
        self.assertEqual(last["content"][0]["text"], "fine")
        self.assertEqual(calls, [(["google-antigravity"], True)])
        self.assertEqual(s.model["wireVariants"], {"default": "gem-tiered"})

        Faux.queue = [{"error": "Requested entity was not found.", "status": 404}]
        with mock.patch.object(s, "refresh_models", side_effect=refresh), \
                mock.patch.object(s.auth, "get_api_key", return_value="k"):
            s.prompt("again")                                                         # roster unchanged: report it
        last = [e["message"] for e in s.sessions.entries if e["type"] == "message" and e["message"]["role"] == "assistant"][-1]
        self.assertEqual(last["stopReason"], "error")



class TestNoRetrySnowball(CapCase):
    def test_the_agent_does_not_retry_what_the_provider_already_retried(self):
        s = self.session(profile="tcoder")
        calls = []

        def provider(model, context, options):
            calls.append(1)
            err = st.ProviderError("429 Resource has been exhausted", status=429)
            err.retried = True
            raise err
            yield
        with mock.patch.dict(st.API_STREAMS if hasattr(st, "API_STREAMS") else {}, {}), \
                mock.patch.object(st, "stream", side_effect=provider), \
                mock.patch("src.pi.agent.ai_stream", side_effect=provider, create=True):
            s.prompt("hi")
        last = [e["message"] for e in s.sessions.entries if e["type"] == "message" and e["message"]["role"] == "assistant"][-1]
        self.assertEqual(last["stopReason"], "error")
        self.assertEqual(len(calls), 1)                                                # no agent-level retries on top



class TestSystemPromptIdentity(unittest.TestCase):
    """Antigravity answers 429 "Resource has been exhausted" to a system prompt that says it runs inside Pi."""

    def test_the_harness_name_is_replaced(self):
        f = st.antigravity_system_text
        self.assertEqual(f("You are a coding assistant running inside pi, a coding agent harness."),
                         "You are a coding assistant running inside omni, a coding agent harness.")
        self.assertEqual(f("running inside Pi."), "running inside Omni.")
        self.assertEqual(f("Pi's docs and pi documentation"), "Omni's docs and omni documentation")

    def test_paths_and_names_are_left_alone(self):
        f = st.antigravity_system_text
        for t in ("see ~/.pi/agent/auth.json", "C:\\Users\\pi and C:\\pi\\x", "PI_MODEL env", "the pi-coding-agent package",
                  "pi.dev", "spinning pipeline", "api key", "pip install"):
            self.assertEqual(f(t), t)

    def test_the_request_carries_the_renamed_prompt(self):
        m = {"id": "gemini-3.8-flash", "provider": "google-antigravity", "reasoning": False, "wireVariants": {"default": "g"}}
        body = st.antigravity_request(m, {"systemPrompt": "You are a coding assistant running inside pi.", "messages": [
            {"role": "user", "content": "tell me about pi", "timestamp": 0}]}, {"projectId": "p"})
        self.assertEqual(body["request"]["systemInstruction"]["parts"][0]["text"], "You are a coding assistant running inside omni.")
        self.assertEqual(body["request"]["contents"][0]["parts"][0]["text"], "tell me about pi")      # your own words are not touched


if __name__ == "__main__":
    unittest.main()
