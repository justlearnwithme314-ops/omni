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


if __name__ == "__main__":
    unittest.main()
