"""Tests for scripts/ledger.py. Run: python3 -m unittest discover -s tests"""

from __future__ import annotations

import base64
import importlib.util
import io
import json
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
SPEC = importlib.util.spec_from_file_location(
    "ledger", Path(__file__).resolve().parent.parent / "scripts" / "ledger.py"
)
ledger = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ledger)
# No real pauses in tests; pacing is tested with an explicit `pace`.
ledger.PACE_SECONDS = 0

NOW = "2026-11-20T08:00:00Z"
REG = "https://ghcr.io/v2/example/app"
API = "https://api.github.com"
CHALLENGE = 'Bearer realm="https://ghcr.io/token",service="ghcr.io",scope="repository:example/app:pull"'


def digest(n: int) -> str:
    return "sha256:" + f"{n:x}".rjust(64, "0")


class Fake:
    """A transport answering from a route table; records every request."""

    def __init__(self, routes: dict, token_required: bool = True):
        self.routes = routes
        self.token_required = token_required
        self.calls = []

    def __call__(self, method, url, headers, data):
        self.calls.append((method, url, headers, data))
        if url.startswith("https://ghcr.io/token"):
            return 200, {}, b'{"token": "anon"}'
        if url.startswith("https://ghcr.io/") and self.token_required and headers.get("Authorization") != "Bearer anon":
            return 401, {"www-authenticate": CHALLENGE}, b""
        route = self.routes.get((method, url))
        if route is None:
            return 404, {}, b'{"message": "Not Found"}'
        return route(data) if callable(route) else route

    def heads(self):
        return [url for method, url, _, _ in self.calls if method == "HEAD"]


def tags_route(tags, link=None):
    return 200, ({"link": link} if link else {}), json.dumps({"tags": tags}).encode()


def manifest(n):
    return 200, {"docker-content-digest": digest(n)}, b""


def file_route(content: dict):
    return 200, {}, json.dumps({"content": base64.b64encode(json.dumps(content).encode()).decode()}).encode()


class ParseImagesTest(unittest.TestCase):
    def test_parses_names_options_and_comments(self):
        images = ledger.parse_images(
            "# comment\n\nghcr.io/example/app  seed=github-releases:example/app  # trailing\nquay.io/a/b\n"
        )
        self.assertEqual([i["name"] for i in images], ["ghcr.io/example/app", "quay.io/a/b"])
        self.assertEqual(images[0]["host"], "ghcr.io")
        self.assertEqual(images[0]["repo"], "example/app")
        self.assertEqual(images[0]["seed"], "example/app")
        self.assertIsNone(images[1]["seed"])

    def test_rejects_docker_hub_missing_host_traversal_and_unknown_options(self):
        for line in ["docker.io/library/nginx", "nginx", "library/nginx", "ghcr.io/a/../b", "ghcr.io/a/b foo=bar"]:
            with self.subTest(line=line), self.assertRaises(ledger.LedgerError):
                ledger.parse_images(line)

    def test_a_tag_filter_must_be_an_anchored_valid_pattern(self):
        (image,) = ledger.parse_images(r"ghcr.io/a/b tags=^v\d+\.\d+\.\d+$" + "\n")
        self.assertTrue(image["tags"].fullmatch("v1.2.3"))
        self.assertFalse(image["tags"].fullmatch("commit-abc"))
        self.assertIsNone(ledger.parse_images("ghcr.io/a/b\n")[0]["tags"])
        for bad in [r"tags=v\d+", r"tags=^v\d+", r"tags=v\d+$", "tags=^(v$", "tags=", "tags=^$"]:
            with self.subTest(bad=bad), self.assertRaises(ledger.LedgerError):
                ledger.parse_images(f"ghcr.io/a/b {bad}\n")

    def test_rebuilds_soak_is_the_only_rebuilds_value_and_refuses_a_seed(self):
        (image,) = ledger.parse_images("dhi.io/redis rebuilds=soak\n")
        self.assertTrue(image["rebuilds"])
        self.assertFalse(ledger.parse_images("ghcr.io/a/b\n")[0]["rebuilds"])
        for bad in ["rebuilds=yes", "rebuilds=", "rebuilds=soak seed=github-releases:a/b"]:
            with self.subTest(bad=bad), self.assertRaises(ledger.LedgerError):
                ledger.parse_images(f"dhi.io/redis {bad}\n")


class RegistryTest(unittest.TestCase):
    def test_fetches_an_anonymous_token_once_and_follows_pages(self):
        fake = Fake(
            {
                ("GET", f"{REG}/tags/list?n=1000"): tags_route(
                    ["1.0.0"], '</v2/example/app/tags/list?last=1.0.0&n=1000>; rel="next"'
                ),
                ("GET", f"{REG}/tags/list?last=1.0.0&n=1000"): tags_route(["1.1.0"]),
                ("HEAD", f"{REG}/manifests/1.1.0"): manifest(7),
            }
        )
        registry = ledger.Registry(fake, "ghcr.io")
        self.assertEqual(registry.tags("example/app"), ["1.0.0", "1.1.0"])
        self.assertEqual(registry.digest("example/app", "1.1.0"), digest(7))
        self.assertEqual(sum(url.startswith("https://ghcr.io/token") for _, url, _, _ in fake.calls), 1)
        head = [c for c in fake.calls if c[0] == "HEAD"][-1]
        self.assertIn("application/vnd.oci.image.index.v1+json", head[2]["Accept"])

    def test_errors_without_a_digest(self):
        fake = Fake({("HEAD", f"{REG}/manifests/1.0.0"): (200, {}, b"")})
        with self.assertRaises(ledger.LedgerError):
            ledger.Registry(fake, "ghcr.io").digest("example/app", "1.0.0")

    def test_follows_more_than_a_hundred_pages(self):
        routes = {}
        for page in range(150):
            url = f"{REG}/tags/list?n=1000" if page == 0 else f"{REG}/tags/list?last=t{page - 1}&n=1000"
            link = f'</v2/example/app/tags/list?last=t{page}&n=1000>; rel="next"' if page < 149 else None
            routes[("GET", url)] = tags_route([f"t{page}"], link)
        tags = ledger.Registry(Fake(routes), "ghcr.io").tags("example/app")
        self.assertEqual(len(tags), 150)

    def test_a_rate_limit_waits_for_retry_after_and_retries_once(self):
        answers = [(429, {"retry-after": "7"}, b""), manifest(3)]
        fake = Fake({("HEAD", f"{REG}/manifests/1.0.0"): lambda _data: answers.pop(0)})
        waits = []
        registry = ledger.Registry(fake, "ghcr.io", sleep=waits.append)
        self.assertEqual(registry.digest("example/app", "1.0.0"), digest(3))
        self.assertEqual(waits, [7.0])

    def test_retry_after_accepts_seconds_or_an_http_date(self):
        now = ledger.datetime(2026, 11, 23, 9, 0, 0, tzinfo=ledger.UTC)
        self.assertEqual(ledger.retry_delay({"retry-after": "12"}, now), 12)
        self.assertEqual(ledger.retry_delay({"retry-after": "Mon, 23 Nov 2026 09:00:30 GMT"}, now), 30)
        self.assertEqual(ledger.retry_delay({"retry-after": "Mon, 23 Nov 2026 08:59:00 GMT"}, now), 0)
        self.assertEqual(ledger.retry_delay({"retry-after": "soon"}, now), ledger.DEFAULT_RETRY_SECONDS)
        self.assertEqual(ledger.retry_delay({}, now), ledger.DEFAULT_RETRY_SECONDS)

    def test_without_retry_after_the_wait_doubles_with_jitter_and_is_capped(self):
        self.assertEqual(ledger.retry_delay({}, attempt=1, jitter=0.5), ledger.DEFAULT_RETRY_SECONDS * 2 + 0.5)
        self.assertEqual(ledger.retry_delay({}, attempt=10), ledger.MAX_RETRY_SECONDS)

    def test_requests_are_paced_but_the_first_is_not(self):
        fake = Fake({("HEAD", f"{REG}/manifests/1.0.0"): manifest(1), ("HEAD", f"{REG}/manifests/1.1.0"): manifest(2)})
        waits = []
        registry = ledger.Registry(fake, "ghcr.io", sleep=waits.append, pace=0.1)
        registry.digest("example/app", "1.0.0")
        registry.digest("example/app", "1.1.0")
        # 401, token, HEAD, HEAD: three pauses, none before the first request.
        self.assertEqual(waits, [0.1, 0.1, 0.1])

    def test_a_rate_limited_token_request_is_retried_once(self):
        answers = [(503, {"retry-after": "2"}, b""), (200, {}, b'{"token": "anon"}')]
        calls = []

        def transport(method, url, headers, data):
            calls.append(url)
            if url.startswith("https://ghcr.io/token"):
                return answers.pop(0)
            if headers.get("Authorization") != "Bearer anon":
                return 401, {"www-authenticate": CHALLENGE}, b""
            return manifest(5)

        waits = []
        registry = ledger.Registry(transport, "ghcr.io", sleep=waits.append)
        self.assertEqual(registry.digest("example/app", "1.0.0"), digest(5))
        self.assertEqual(waits, [2.0])

    def test_any_server_error_is_retried_and_ends_as_busy(self):
        answers = [(500, {}, b""), manifest(6)]
        fake = Fake({("HEAD", f"{REG}/manifests/1.0.0"): lambda _data: answers.pop(0)}, token_required=False)
        waits = []
        registry = ledger.Registry(fake, "ghcr.io", sleep=waits.append, jitter=lambda: 0.25)
        self.assertEqual(registry.digest("example/app", "1.0.0"), digest(6))
        self.assertEqual(waits, [ledger.DEFAULT_RETRY_SECONDS + 0.25])
        always = Fake({("HEAD", f"{REG}/manifests/1.0.0"): (500, {}, b"")}, token_required=False)
        with self.assertRaises(ledger.RegistryBusy):
            ledger.Registry(always, "ghcr.io", sleep=lambda _s: None).digest("example/app", "1.0.0")

    def test_version_order_ignores_the_v_prefix_and_puts_releases_after_prereleases(self):
        tags = ["2.0.0", "v1.0.0", "2.0.0-rc.1", "1.10.0", "v1.9.0"]
        self.assertEqual(sorted(tags, key=ledger.version_key), ["v1.0.0", "v1.9.0", "1.10.0", "2.0.0-rc.1", "2.0.0"])

    def test_a_registry_that_keeps_refusing_fails_the_image_and_long_waits_are_capped(self):
        fake = Fake({("HEAD", f"{REG}/manifests/1.0.0"): (429, {"retry-after": "3600"}, b"")}, token_required=False)
        waits = []
        with self.assertRaises(ledger.RegistryBusy):
            ledger.Registry(fake, "ghcr.io", sleep=waits.append).digest("example/app", "1.0.0")
        self.assertEqual(waits, [ledger.MAX_RETRY_SECONDS] * ledger.RETRIES)
        self.assertEqual(len(fake.heads()), ledger.RETRIES + 1)

    def test_an_expired_token_is_renewed_once(self):
        calls = []

        def transport(method, url, headers, data):
            calls.append(url)
            if url.startswith("https://ghcr.io/token"):
                return 200, {}, b'{"token": "fresh"}'
            if headers.get("Authorization") != "Bearer fresh":
                return 401, {"www-authenticate": CHALLENGE}, b""
            return manifest(4)

        registry = ledger.Registry(transport, "ghcr.io")
        registry.tokens["example/app"] = "expired"
        self.assertEqual(registry.digest("example/app", "1.0.0"), digest(4))
        self.assertEqual(sum(u.startswith("https://ghcr.io/token") for u in calls), 1)

    def test_a_token_that_keeps_failing_is_not_renewed_forever(self):
        calls = []

        def transport(method, url, headers, data):
            calls.append(url)
            if url.startswith("https://ghcr.io/token"):
                return 200, {}, b'{"token": "anon"}'
            return 401, {"www-authenticate": CHALLENGE}, b""

        with self.assertRaises(ledger.LedgerError):
            ledger.Registry(transport, "ghcr.io").digest("example/app", "1.0.0")
        self.assertEqual(sum(u.startswith("https://ghcr.io/token") for u in calls), 1)


DHI = "https://dhi.io/v2/redis"


class CredentialsTest(unittest.TestCase):
    def dhi(self, realm="https://dhi.io/token"):
        calls = []

        def transport(method, url, headers, data):
            calls.append((method, url, headers))
            if url.startswith(realm):
                ok = headers.get("Authorization") == "Basic " + base64.b64encode(b"ninja:secret").decode()
                return (200, {}, b'{"token": "pull"}') if ok else (401, {}, b"")
            if headers.get("Authorization") != "Bearer pull":
                return 401, {"www-authenticate": f'Bearer realm="{realm}",service="registry.docker.io"'}, b""
            return manifest(3)

        return transport, calls

    def test_credentials_go_only_to_the_registry_token_endpoint(self):
        transport, calls = self.dhi()
        registry = ledger.Registry(transport, "dhi.io", credentials=("ninja", "secret"))
        self.assertEqual(registry.digest("redis", "8.12.2-debian13"), digest(3))
        basic = [url for _, url, headers in calls if headers.get("Authorization", "").startswith("Basic")]
        self.assertEqual(len(basic), 1)
        self.assertTrue(basic[0].startswith("https://dhi.io/token?"))

    def test_a_token_realm_on_another_host_gets_no_credentials(self):
        transport, calls = self.dhi(realm="https://evil.example/token")
        registry = ledger.Registry(transport, "dhi.io", credentials=("ninja", "secret"))
        with self.assertRaises(ledger.LedgerError):
            registry.digest("redis", "8.12.2-debian13")
        self.assertFalse(any(url.startswith("https://evil.example") for _, url, _ in calls))

    def test_an_expired_dhi_token_without_a_challenge_is_renewed_at_the_known_realm(self):
        calls = []

        def transport(method, url, headers, data):
            calls.append((method, url, headers))
            if url.startswith("https://dhi.io/token?"):
                ok = headers.get("Authorization") == "Basic " + base64.b64encode(b"ninja:secret").decode()
                return (200, {}, b'{"token": "fresh"}') if ok else (401, {}, b"")
            if headers.get("Authorization") != "Bearer fresh":
                # dhi.io answers an expired pull token with a bare 401.
                return 401, {}, b""
            return manifest(5)

        registry = ledger.Registry(transport, "dhi.io", credentials=("ninja", "secret"))
        registry.tokens["python"] = "expired"
        self.assertEqual(registry.digest("python", "3.14-debian13"), digest(5))
        (token_url,) = [url for _, url, _ in calls if "/token?" in url]
        self.assertIn("scope=repository%3Apython%3Apull", token_url)
        self.assertIn("service=registry.docker.io", token_url)

    def test_a_bare_401_from_a_registry_without_a_known_challenge_fails(self):
        registry = ledger.Registry(lambda *_: (401, {}, b""), "ghcr.io")
        with self.assertRaisesRegex(ledger.LedgerError, "unsupported auth challenge"):
            registry.digest("example/app", "1.0.0")

    def test_a_dhi_token_that_keeps_failing_after_renewal_fails_closed(self):
        def transport(method, url, headers, data):
            if url.startswith("https://dhi.io/token?"):
                return 200, {}, b'{"token": "fresh"}'
            return 401, {}, b""

        registry = ledger.Registry(transport, "dhi.io", credentials=("ninja", "secret"))
        with self.assertRaisesRegex(ledger.LedgerError, "HTTP 401"):
            registry.digest("python", "3.14-debian13")

    def withholding(self, listing_status):
        calls = []

        def transport(method, url, headers, data):
            calls.append((method, url))
            if url.startswith("https://dhi.io/token?"):
                return 200, {}, b'{"token": "fresh"}'
            if "/tags/list" in url:
                return (200, {}, b'{"tags": ["3.14-debian13"]}') if listing_status == 200 else (listing_status, {}, b"")
            if url.endswith("/3.9-debian13"):
                return 401, {}, b""
            return manifest(6)

        return ledger.Registry(transport, "dhi.io", credentials=("ninja", "secret")), calls

    def test_a_tag_withheld_from_a_token_that_still_lists_the_repository_is_unavailable(self):
        registry, calls = self.withholding(200)
        registry.tokens["python"] = "fresh"
        with self.assertRaises(ledger.TagUnavailable) as raised:
            registry.digest("python", "3.9-debian13")
        self.assertEqual(raised.exception.tag, "3.9-debian13")
        self.assertIn(("GET", "https://dhi.io/v2/python/tags/list?n=1"), calls)
        self.assertEqual(registry.digest("python", "3.14-debian13"), digest(6))

    def test_a_401_with_a_token_that_cannot_list_the_repository_fails_closed(self):
        registry, _ = self.withholding(401)
        registry.tokens["python"] = "fresh"
        with self.assertRaises(ledger.LedgerError) as raised:
            registry.digest("python", "3.9-debian13")
        self.assertNotIsInstance(raised.exception, ledger.TagUnavailable)

    def test_a_registry_that_needs_a_login_fails_without_one(self):
        self.assertIsNone(ledger.registry_credentials("ghcr.io", {}))
        self.assertEqual(
            ledger.registry_credentials("dhi.io", {"DOCKERHUB_USERNAME": "ninja", "DOCKERHUB_TOKEN": "secret"}),
            ("ninja", "secret"),
        )
        for env in ({}, {"DOCKERHUB_USERNAME": "ninja"}, {"DOCKERHUB_USERNAME": "ninja", "DOCKERHUB_TOKEN": ""}):
            with (
                self.subTest(env=env),
                self.assertRaisesRegex(ledger.LedgerError, "DOCKERHUB_USERNAME and DOCKERHUB_TOKEN"),
            ):
                ledger.registry_credentials("dhi.io", env)


class SafeRedirectTest(unittest.TestCase):
    def redirect(self, url, target, auth):
        request = urllib.request.Request(url, headers={"Authorization": auth, "Accept": "application/json"})
        return ledger.SafeRedirect().redirect_request(request, None, 302, "Found", {}, target)

    def test_basic_credentials_never_follow_a_redirect(self):
        basic = "Basic " + base64.b64encode(b"ninja:secret").decode()
        for target in ("https://dhi.io/elsewhere", "https://evil.example/token"):
            with self.subTest(target=target), self.assertRaises(ledger.LedgerError):
                self.redirect("https://dhi.io/token?scope=x", target, basic)

    def test_a_bearer_token_is_dropped_on_another_host_and_kept_on_the_same_one(self):
        other = self.redirect("https://ghcr.io/v2/a/b/tags/list", "https://cdn.example/x", "Bearer t")
        self.assertIsNone(other.get_header("Authorization"))
        self.assertEqual(other.get_header("Accept"), "application/json")
        same = self.redirect("https://ghcr.io/v2/a/b/tags/list", "/v2/a/b/tags/list?n=1000", "Bearer t")
        self.assertEqual(same.full_url, "https://ghcr.io/v2/a/b/tags/list?n=1000")
        self.assertEqual(same.get_header("Authorization"), "Bearer t")

    def test_a_redirect_off_https_is_refused(self):
        with self.assertRaises(ledger.LedgerError):
            self.redirect("https://ghcr.io/v2/a/b/tags/list", "http://ghcr.io/v2/a/b/tags/list", "Bearer t")

    def test_the_transport_uses_the_safe_redirect_handler(self):
        self.assertTrue(any(isinstance(h, ledger.SafeRedirect) for h in ledger.OPENER.handlers))


def update(*args, **kwargs):
    """update_image's ledger only."""
    return ledger.update_image(*args, **kwargs)[0]


def release(published_at, immutable=None):
    return {"published_at": published_at, "immutable": immutable}


class UpdateImageTest(unittest.TestCase):
    def test_new_image_records_now_and_each_digest(self):
        result = update(None, ["1.0.0", "1.1.0"], {"1.0.0": digest(1), "1.1.0": digest(2)}.get, NOW)
        self.assertEqual(
            result["releases"],
            [
                {"version": "1.0.0", "releaseTimestamp": NOW, "digest": digest(1)},
                {"version": "1.1.0", "releaseTimestamp": NOW, "digest": digest(2)},
            ],
        )

    def test_seed_dates_apply_only_to_a_new_image_and_never_lie_in_the_future(self):
        info = {"1.0.0": release("2026-10-01T00:00:00Z"), "1.1.0": release("2026-12-01T00:00:00Z")}
        result = update(None, ["1.0.0", "1.1.0"], lambda t: digest(1), NOW, info)
        by_tag = {r["version"]: r for r in result["releases"]}
        self.assertEqual(by_tag["1.0.0"]["releaseTimestamp"], "2026-10-01T00:00:00Z")
        self.assertEqual(by_tag["1.0.0"]["seed"], "github-release")
        self.assertEqual(by_tag["1.1.0"]["releaseTimestamp"], NOW)
        self.assertNotIn("seed", by_tag["1.1.0"])

        existing = {"releases": [{"version": "1.2.0", "releaseTimestamp": NOW, "digest": digest(1)}]}
        later = update(existing, ["1.2.0", "1.0.0"], lambda t: digest(2), "2026-11-21T00:00:00Z", info)
        self.assertEqual(later["releases"][1]["releaseTimestamp"], "2026-11-21T00:00:00Z")
        self.assertNotIn("seed", later["releases"][1])


class FloatingTagTest(unittest.TestCase):
    OLD = "2026-10-01T00:00:00Z"

    def test_a_floating_tag_inherits_the_first_sight_of_its_digest(self):
        info = {"1.0.0": release(self.OLD)}
        result = update(None, ["1.0.0", "latest", "1"], lambda t: digest(1), NOW, info)
        by_tag = {r["version"]: r for r in result["releases"]}
        self.assertEqual(by_tag["latest"], {"version": "latest", "releaseTimestamp": self.OLD, "digest": digest(1)})
        self.assertEqual(result["floating"]["1"], [{"digest": digest(1), "seen": self.OLD}])

    def test_an_unsoaked_floating_tag_is_left_out(self):
        result = update(None, ["beta"], lambda t: digest(5), NOW)
        self.assertEqual(result["releases"], [])
        self.assertEqual(result["floating"], {"beta": [{"digest": digest(5), "seen": NOW}]})

    def test_a_move_keeps_exposing_the_newest_soaked_digest_until_the_new_one_soaks(self):
        existing = {"releases": [], "floating": {"latest": [{"digest": digest(1), "seen": self.OLD}]}}
        moved, events = ledger.update_image(existing, ["latest"], lambda t: digest(2), NOW)
        self.assertEqual(events, [])
        self.assertEqual(moved["releases"][0]["digest"], digest(1))
        self.assertEqual(moved["floating"]["latest"][-1], {"digest": digest(2), "seen": NOW})

        later = "2026-12-04T08:00:00Z"
        soaked = update(moved, ["latest"], lambda t: digest(2), later)
        self.assertEqual(soaked["releases"][0], {"version": "latest", "releaseTimestamp": NOW, "digest": digest(2)})

    def test_moving_back_to_a_known_digest_keeps_its_original_sight(self):
        history = [{"digest": digest(1), "seen": self.OLD}, {"digest": digest(2), "seen": NOW}]
        result = update({"releases": [], "floating": {"latest": history}}, ["latest"], lambda t: digest(1), NOW)
        self.assertEqual(result["floating"]["latest"][-1], {"digest": digest(1), "seen": self.OLD})
        self.assertEqual(result["releases"][0]["digest"], digest(1))

    def test_the_soak_window_is_configurable(self):
        result = update(None, ["beta"], lambda t: digest(5), NOW, soak_days=0)
        self.assertEqual(result["releases"][0]["digest"], digest(5))
        (image,) = ledger.parse_images("ghcr.io/a/b soak-days=7\n")
        self.assertEqual(image["soak_days"], 7)
        for bad in ("soak-days=-1", "soak-days=7d", "soak-days=1000"):
            with self.subTest(bad), self.assertRaises(ledger.LedgerError):
                ledger.parse_images(f"ghcr.io/a/b {bad}\n")

    def test_a_retagged_digest_counts_as_seen_when_the_tag_moved(self):
        moved_at = "2026-10-05T00:00:00Z"
        exact = {"version": "1.0.0", "releaseTimestamp": self.OLD, "digest": digest(1)}
        exact["retagged"] = [{"from": digest(1), "to": digest(2), "seen": moved_at}]
        result = update({"releases": [exact]}, ["1.0.0", "latest"], lambda t: digest(2), NOW)
        self.assertEqual(result["floating"]["latest"], [{"digest": digest(2), "seen": moved_at}])
        self.assertEqual(result["releases"][0]["digest"], digest(1))

    def test_a_floating_tag_that_disappears_stays_visible_as_deprecated(self):
        existing = {"releases": [], "floating": {"latest": [{"digest": digest(1), "seen": self.OLD}]}}
        gone = update(existing, [], lambda t: digest(9), NOW)
        self.assertEqual(
            gone["releases"],
            [{"version": "latest", "releaseTimestamp": self.OLD, "digest": digest(1), "isDeprecated": True}],
        )
        back = update(gone, ["latest"], lambda t: digest(1), NOW)
        self.assertNotIn("isDeprecated", back["releases"][0])

    def test_legacy_floating_entries_move_into_the_history(self):
        existing = {"releases": [{"version": "latest", "releaseTimestamp": self.OLD, "digest": digest(1)}]}
        result = update(existing, ["latest"], lambda t: digest(1), NOW)
        self.assertEqual(result["floating"], {"latest": [{"digest": digest(1), "seen": self.OLD}]})
        self.assertEqual(result["releases"][0]["releaseTimestamp"], self.OLD)

    def test_a_legacy_entry_takes_the_earlier_sight_of_the_same_digest_under_a_version_tag(self):
        existing = {
            "releases": [
                {"version": "1.0.0", "releaseTimestamp": self.OLD, "digest": digest(1)},
                {"version": "latest", "releaseTimestamp": NOW, "digest": digest(1)},
            ]
        }
        result = update(existing, ["1.0.0", "latest"], lambda t: digest(1), NOW)
        self.assertEqual(result["floating"]["latest"], [{"digest": digest(1), "seen": self.OLD}])
        self.assertIn({"version": "latest", "releaseTimestamp": self.OLD, "digest": digest(1)}, result["releases"])


class RebuildsTest(unittest.TestCase):
    OLD = "2026-10-01T00:00:00Z"
    TAG = "8.12.2-debian13"

    def test_a_new_version_tag_is_hidden_until_its_digest_soaks(self):
        result, events = ledger.update_image(None, [self.TAG], lambda t: digest(1), NOW, rebuilds=True)
        self.assertEqual((result["releases"], events), ([], []))
        self.assertEqual(result["floating"], {self.TAG: [{"digest": digest(1), "seen": NOW}]})

    def test_a_rebuild_opens_no_issue_and_does_not_restart_the_older_digest_soak(self):
        existing = {"releases": [], "floating": {self.TAG: [{"digest": digest(1), "seen": self.OLD}]}}
        rebuilt, events = ledger.update_image(existing, [self.TAG], lambda t: digest(2), NOW, rebuilds=True)
        self.assertEqual(events, [])
        self.assertEqual(
            rebuilt["releases"], [{"version": self.TAG, "releaseTimestamp": self.OLD, "digest": digest(1)}]
        )

        # A third digest before the second has soaked leaves the second's clock alone.
        later = "2026-12-04T08:00:00Z"
        again = update(rebuilt, [self.TAG], lambda t: digest(3), "2026-11-25T08:00:00Z", rebuilds=True)
        soaked = update(again, [self.TAG], lambda t: digest(3), later, rebuilds=True)
        self.assertEqual(soaked["releases"], [{"version": self.TAG, "releaseTimestamp": NOW, "digest": digest(2)}])

    def test_an_exact_entry_moves_into_the_history_when_the_image_switches(self):
        moved_at = "2026-10-05T00:00:00Z"
        exact = {"version": self.TAG, "releaseTimestamp": self.OLD, "digest": digest(1)}
        exact["retagged"] = [{"from": digest(1), "to": digest(2), "seen": moved_at}]
        result = update({"releases": [exact]}, [self.TAG], lambda t: digest(2), NOW, rebuilds=True)
        self.assertEqual(
            result["floating"][self.TAG],
            [{"digest": digest(1), "seen": self.OLD}, {"digest": digest(2), "seen": moved_at}],
        )
        self.assertEqual(result["releases"], [{"version": self.TAG, "releaseTimestamp": moved_at, "digest": digest(2)}])

    def test_dropping_rebuilds_freezes_the_soaked_digest_without_duplicates(self):
        history = [{"digest": digest(1), "seen": self.OLD}, {"digest": digest(2), "seen": NOW}]
        soaked = update(
            {"releases": [], "floating": {self.TAG: history}}, [self.TAG], lambda t: digest(2), NOW, rebuilds=True
        )
        exact = update(soaked, [self.TAG, "9.0.0-debian13"], lambda t: digest(3), NOW)
        self.assertEqual(
            exact["releases"],
            [
                {
                    "version": self.TAG,
                    "releaseTimestamp": self.OLD,
                    "digest": digest(1),
                    "retagged": [{"from": digest(1), "to": digest(3), "seen": NOW}],
                },
                {"version": "9.0.0-debian13", "releaseTimestamp": NOW, "digest": digest(3)},
            ],
        )
        self.assertNotIn("floating", exact)


class MoreUpdateImageTest(unittest.TestCase):
    def test_new_tags_record_the_release_immutable_flag(self):
        info = {"1.0.0": release("2026-10-01T00:00:00Z", True), "1.1.0": release("2026-10-02T00:00:00Z", False)}
        existing = {"releases": []}
        result = update(existing, ["1.0.0", "1.1.0", "1.2.0"], lambda t: digest(1), NOW, info)
        by_tag = {r["version"]: r for r in result["releases"]}
        self.assertIs(by_tag["1.0.0"]["immutable"], True)
        self.assertIs(by_tag["1.1.0"]["immutable"], False)
        self.assertNotIn("immutable", by_tag["1.2.0"])
        self.assertEqual(by_tag["1.0.0"]["releaseTimestamp"], NOW)

    def test_a_moved_version_tag_keeps_its_first_digest_and_is_reported_once(self):
        first = {"version": "1.0.0", "releaseTimestamp": "2026-10-01T00:00:00Z", "digest": digest(1)}
        moved, events = ledger.update_image({"releases": [first]}, ["1.0.0"], lambda t: digest(2), NOW)
        (entry,) = moved["releases"]
        self.assertEqual((entry["digest"], entry["releaseTimestamp"]), (digest(1), "2026-10-01T00:00:00Z"))
        self.assertEqual(entry["retagged"], [{"from": digest(1), "to": digest(2), "seen": NOW}])
        self.assertEqual(events, [{"tag": "1.0.0", "from": digest(1), "to": digest(2), "seen": NOW}])

        again, events = ledger.update_image(moved, ["1.0.0"], lambda t: digest(2), "2026-11-21T00:00:00Z")
        self.assertEqual((again, events), (moved, []))

        back, events = ledger.update_image(moved, ["1.0.0"], lambda t: digest(1), "2026-11-22T00:00:00Z")
        self.assertEqual(len(back["releases"][0]["retagged"]), 2)
        self.assertEqual(events[0]["to"], digest(1))

    def test_only_the_newest_known_version_tags_are_rechecked(self):
        tags = ["1.9.0", "1.10.0", "1.11.0", "2.0.0"]
        existing = {"releases": [{"version": t, "releaseTimestamp": NOW, "digest": digest(1)} for t in tags]}
        looked_up = []

        def digest_of(tag):
            looked_up.append(tag)
            return digest(1)

        result, _ = ledger.update_image(existing, [*tags, "2.1.0"], digest_of, NOW, recheck=2)
        # Natural version order: 1.11.0 and 2.0.0 are the newest known tags; 2.1.0 is new.
        self.assertEqual(sorted(looked_up), ["1.11.0", "2.0.0", "2.1.0"])
        self.assertEqual(len(result["releases"]), 5)

        looked_up.clear()
        ledger.update_image(existing, tags, digest_of, NOW, recheck=0)
        self.assertEqual(looked_up, [])
        (image,) = ledger.parse_images("ghcr.io/a/b recheck=5\n")
        self.assertEqual((image["recheck"], ledger.parse_images("ghcr.io/a/b\n")[0]["recheck"]), (5, 20))
        with self.assertRaises(ledger.LedgerError):
            ledger.parse_images("ghcr.io/a/b recheck=all\n")

    def test_an_unchecked_older_tag_keeps_its_first_digest(self):
        old = {"version": "1.0.0", "releaseTimestamp": "2026-10-01T00:00:00Z", "digest": digest(1)}
        new = {"version": "2.0.0", "releaseTimestamp": NOW, "digest": digest(2)}
        result, events = ledger.update_image(
            {"releases": [old, new]}, ["1.0.0", "2.0.0"], lambda t: digest(9), NOW, recheck=1
        )
        by_tag = {r["version"]: r for r in result["releases"]}
        self.assertEqual((by_tag["1.0.0"]["digest"], "retagged" in by_tag["1.0.0"]), (digest(1), False))
        self.assertEqual([e["tag"] for e in events], ["2.0.0"])

    def test_signature_and_attestation_tags_are_left_out(self):
        sig = "sha256-" + "a" * 64
        existing = {"releases": [{"version": f"{sig}.sig", "releaseTimestamp": NOW, "digest": digest(1)}]}
        result = update(existing, ["1.0.0", sig, f"{sig}.sig", f"{sig}.att"], lambda t: digest(2), NOW)
        self.assertEqual([r["version"] for r in result["releases"]], ["1.0.0"])

    def test_removed_tags_are_kept_as_deprecated_until_they_return(self):
        existing = {"releases": [{"version": "1.0.0", "releaseTimestamp": NOW, "digest": digest(1)}]}
        gone = update(existing, [], lambda t: digest(2), NOW)
        self.assertTrue(gone["releases"][0]["isDeprecated"])
        back = update(gone, ["1.0.0"], lambda t: digest(1), NOW)
        self.assertNotIn("isDeprecated", back["releases"][0])
        self.assertEqual(back["releases"][0]["digest"], digest(1))

    def test_source_url_is_kept(self):
        result = update(None, [], lambda t: digest(1), NOW, source_url="https://github.com/example/app")
        self.assertEqual(list(result), ["sourceUrl", "releases"])


class RunTest(unittest.TestCase):
    IMAGES = "ghcr.io/example/app seed=github-releases:example/app\nghcr.io/example/broken\n"

    def routes(self, existing=None, branch_exists=True):
        commits = []
        routes = {
            ("GET", f"{REG}/tags/list?n=1000"): tags_route(["1.0.0", "1.1.0"]),
            ("HEAD", f"{REG}/manifests/1.0.0"): manifest(1),
            ("HEAD", f"{REG}/manifests/1.1.0"): manifest(2),
            ("GET", "https://ghcr.io/v2/example/broken/tags/list?n=1000"): (404, {}, b""),
            ("GET", f"{API}/repos/example/app/releases?per_page=100&page=1"): (
                200,
                {},
                json.dumps([{"tag_name": "v1.0.0", "published_at": "2026-10-01T00:00:00Z"}]).encode(),
            ),
            ("GET", f"{API}/repos/DevSecNinja/ledger"): (200, {}, b'{"default_branch": "main"}'),
            ("GET", f"{API}/repos/DevSecNinja/ledger/git/ref/heads/main"): (200, {}, b'{"object": {"sha": "m1"}}'),
            ("POST", f"{API}/repos/DevSecNinja/ledger/git/refs"): (201, {}, b"{}"),
            ("POST", f"{API}/graphql"): lambda data: (
                commits.append(json.loads(data))
                or (200, {}, b'{"data": {"createCommitOnBranch": {"commit": {"oid": "c2"}}}}')
            ),
        }
        if branch_exists:
            routes[("GET", f"{API}/repos/DevSecNinja/ledger/git/ref/heads/data")] = (
                200,
                {},
                b'{"object": {"sha": "d1"}}',
            )
        if existing is not None:
            path = "images/ghcr.io/example/app.json"
            routes[("GET", f"{API}/repos/DevSecNinja/ledger/contents/{path}?ref=data")] = file_route(existing)
        return routes, commits

    def run_ledger(self, routes, apply=True, images=None):
        fake = Fake(routes)
        github = ledger.GitHub(fake, "token", "DevSecNinja/ledger")
        with redirect_stdout(io.StringIO()) as out:
            code = ledger.run(ledger.parse_images(images or self.IMAGES), github, fake, "data", NOW, apply)
        return code, fake, out.getvalue()

    def test_a_network_error_skips_only_that_image(self):
        routes, commits = self.routes()

        def unreachable(_data):
            raise urllib.error.URLError("name resolution failed")

        routes[("GET", "https://ghcr.io/v2/example/down/tags/list?n=1000")] = unreachable
        code, _fake, out = self.run_ledger(
            routes, images="ghcr.io/example/down\nghcr.io/example/app seed=github-releases:example/app\n"
        )
        self.assertEqual(code, 1)
        self.assertIn("::error::ghcr.io/example/down", out)
        (addition,) = commits[0]["variables"]["input"]["fileChanges"]["additions"]
        self.assertEqual(addition["path"], "images/ghcr.io/example/app.json")

    def test_a_login_registry_without_credentials_fails_closed_before_any_request(self):
        routes, commits = self.routes()
        with mock.patch.dict(ledger.os.environ, {"DOCKERHUB_USERNAME": "", "DOCKERHUB_TOKEN": ""}):
            code, fake, out = self.run_ledger(
                routes, images="dhi.io/redis rebuilds=soak\nghcr.io/example/app seed=github-releases:example/app\n"
            )
        self.assertEqual(code, 1)
        self.assertIn("::error::dhi.io/redis: dhi.io refuses anonymous tokens", out)
        self.assertFalse(any("dhi.io/" in url and "api.github.com" not in url for _, url, _, _ in fake.calls))
        (addition,) = commits[0]["variables"]["input"]["fileChanges"]["additions"]
        self.assertEqual(addition["path"], "images/ghcr.io/example/app.json")

    def test_a_withheld_tag_is_skipped_with_a_warning_and_the_rest_is_recorded(self):
        routes, commits = self.routes()
        # 1.0.0 is read before 1.1.0 turns out withheld, so the recomputation
        # must take its digest from the cache instead of reading it again.
        routes[("HEAD", f"{REG}/manifests/1.1.0")] = (404, {}, b"")
        routes[("GET", f"{REG}/tags/list?n=1")] = tags_route(["1.0.0"])
        code, fake, out = self.run_ledger(routes, images="ghcr.io/example/app\n")
        self.assertEqual(code, 0)
        self.assertIn("::warning::ghcr.io/example/app: skipped 1.1.0", out)
        (addition,) = commits[0]["variables"]["input"]["fileChanges"]["additions"]
        written = json.loads(base64.b64decode(addition["contents"]))
        self.assertEqual([r["version"] for r in written["releases"]], ["1.0.0"])
        self.assertEqual(fake.heads().count(f"{REG}/manifests/1.0.0"), 1)

    def test_commits_good_images_signed_on_the_data_branch_and_fails_for_broken_ones(self):
        routes, commits = self.routes()
        code, _fake, out = self.run_ledger(routes)
        self.assertEqual(code, 1)
        self.assertIn("::error::ghcr.io/example/broken", out)
        (mutation,) = commits
        payload = mutation["variables"]["input"]
        self.assertEqual(payload["branch"]["branchName"], "data")
        self.assertEqual(payload["expectedHeadOid"], "d1")
        (addition,) = payload["fileChanges"]["additions"]
        self.assertEqual(addition["path"], "images/ghcr.io/example/app.json")
        written = json.loads(base64.b64decode(addition["contents"]))
        self.assertEqual(written["sourceUrl"], "https://github.com/example/app")
        self.assertEqual(
            [(r["version"], r["releaseTimestamp"], r.get("seed")) for r in written["releases"]],
            [("1.0.0", "2026-10-01T00:00:00Z", "github-release"), ("1.1.0", NOW, None)],
        )

    def test_creates_the_data_branch_from_main_when_missing(self):
        routes, commits = self.routes(branch_exists=False)
        _, fake, _ = self.run_ledger(routes)
        create = [c for c in fake.calls if c[0] == "POST" and c[1].endswith("/git/refs")]
        self.assertEqual(json.loads(create[0][3]), {"ref": "refs/heads/data", "sha": "m1"})
        self.assertEqual(commits[0]["variables"]["input"]["expectedHeadOid"], "m1")

    def existing(self, first_digest=None):
        return {
            "sourceUrl": "https://github.com/example/app",
            "releases": [
                {"version": "1.0.0", "releaseTimestamp": "2026-10-01T00:00:00Z", "digest": first_digest or digest(1)},
                {"version": "1.1.0", "releaseTimestamp": NOW, "digest": digest(2)},
            ],
        }

    def test_no_new_tags_means_no_commit_and_no_release_reads(self):
        routes, commits = self.routes(existing=self.existing())
        _, fake, out = self.run_ledger(routes, images="ghcr.io/example/app seed=github-releases:example/app\n")
        self.assertEqual(commits, [])
        self.assertEqual(sorted(fake.heads()), [f"{REG}/manifests/1.0.0", f"{REG}/manifests/1.1.0"])
        self.assertFalse([c for c in fake.calls if "/releases" in c[1]])
        self.assertIn("No new tags.", out)

    def issue_routes(self, routes, open_issues=(), status=201, second_page=(), issue_body=""):
        issues = []
        routes[("GET", f"{API}/repos/DevSecNinja/ledger/issues/1")] = (
            200,
            {},
            json.dumps({"body": issue_body}).encode(),
        )
        comments = f"{API}/repos/DevSecNinja/ledger/issues/1/comments?per_page=100&page=1"
        routes[("GET", comments)] = (200, {}, b"[]")
        listing = f"{API}/repos/DevSecNinja/ledger/issues?state=open&per_page=100&page="
        routes[("GET", f"{listing}1")] = (200, {}, json.dumps(list(open_issues)).encode())
        routes[("GET", f"{listing}2")] = (200, {}, json.dumps(list(second_page)).encode())
        routes[("POST", f"{API}/repos/DevSecNinja/ledger/issues/1/comments")] = lambda data: (
            self.comments.append(json.loads(data)) or (201, {}, b"{}")
        )
        routes[("POST", f"{API}/repos/DevSecNinja/ledger/issues")] = lambda data: (
            issues.append(json.loads(data)) or (status, {}, b'{"html_url": "https://x/issues/9"}')
        )
        return issues

    def written(self, commits):
        (addition,) = commits[0]["variables"]["input"]["fileChanges"]["additions"]
        return json.loads(base64.b64decode(addition["contents"]))

    def test_a_moved_tag_is_committed_summarised_and_opens_one_issue(self):
        routes, commits = self.routes(existing=self.existing(first_digest=digest(7)))
        issues = self.issue_routes(routes)
        with tempfile.TemporaryDirectory() as tmp:
            summary = Path(tmp) / "summary.md"
            with mock.patch.dict("os.environ", {"GITHUB_STEP_SUMMARY": str(summary)}):
                code, _fake, out = self.run_ledger(
                    routes, images="ghcr.io/example/app seed=github-releases:example/app\n"
                )
            text = summary.read_text(encoding="utf-8")
        self.assertEqual(code, 0)
        self.assertIn("::warning::ghcr.io/example/app:1.0.0 moved", out)
        entry = self.written(commits)["releases"][0]
        self.assertEqual(entry["digest"], digest(7))
        self.assertEqual(
            entry["retagged"], [{"from": digest(7), "to": digest(1), "seen": NOW, "issue": "https://x/issues/9"}]
        )
        self.assertIn("`ghcr.io/example/app:1.0.0`", text)
        (issue,) = issues
        self.assertEqual(issue["title"], "Tag moved: ghcr.io/example/app:1.0.0")
        self.assertIn(f"<!-- ledger-transition ghcr.io/example/app:1.0.0 #1 {digest(7)} {digest(1)} -->", issue["body"])
        self.assertIn(f"First-seen digest (Renovate keeps using it): `{digest(7)}`", issue["body"])

    def test_a_failed_issue_is_committed_unnotified_and_retried_next_run(self):
        routes, commits = self.routes(existing=self.existing(first_digest=digest(7)))
        self.issue_routes(routes, status=403)
        code, _fake, out = self.run_ledger(routes, images="ghcr.io/example/app\n")
        self.assertEqual((code, len(commits)), (1, 1))
        self.assertIn("::error::could not open an issue", out)
        pending = self.written(commits)

        routes, commits = self.routes(existing=pending)
        issues = self.issue_routes(routes)
        code, _fake, _out = self.run_ledger(routes, images="ghcr.io/example/app\n")
        self.assertEqual((code, len(issues)), (0, 1))
        self.assertEqual(self.written(commits)["releases"][0]["retagged"][0]["issue"], "https://x/issues/9")

    def test_a_rate_limiting_registry_skips_its_other_images_this_run(self):
        routes, commits = self.routes()
        routes[("GET", "https://ghcr.io/v2/example/busy/tags/list?n=1000")] = (429, {"retry-after": "0"}, b"")
        code, fake, out = self.run_ledger(
            routes, images="ghcr.io/example/busy\nghcr.io/example/app seed=github-releases:example/app\n"
        )
        self.assertEqual((code, commits), (1, []))
        self.assertIn("::error::ghcr.io/example/app: skipped, ghcr.io is rate-limiting this run", out)
        self.assertFalse(
            any("example/app/" in url for _, url, _, _ in fake.calls if url.startswith("https://ghcr.io/v2"))
        )

    def test_a_tag_filter_skips_other_tags_before_any_lookup(self):
        routes, commits = self.routes()
        routes[("GET", f"{REG}/tags/list?n=1000")] = tags_route(["1.0.0", "1.1.0", "commit-abc", "latest"])
        code, fake, _out = self.run_ledger(routes, images="ghcr.io/example/app tags=^1\\.1\\.\\d+$\n")
        self.assertEqual(code, 0)
        self.assertEqual(fake.heads(), [f"{REG}/manifests/1.1.0"])
        written = self.written(commits)
        self.assertEqual([r["version"] for r in written["releases"]], ["1.1.0"])
        self.assertNotIn("floating", written)

    def test_a_narrower_filter_drops_stored_entries_outside_it(self):
        stored = self.existing()
        stored["floating"] = {"latest": [{"digest": digest(2), "seen": NOW}]}
        routes, commits = self.routes(existing=stored)
        code, _fake, _out = self.run_ledger(routes, images="ghcr.io/example/app tags=^1\\.1\\.\\d+$\n")
        self.assertEqual(code, 0)
        written = self.written(commits)
        self.assertEqual(written["releases"], [{"version": "1.1.0", "releaseTimestamp": NOW, "digest": digest(2)}])
        self.assertNotIn("latest", written.get("floating", {}))

    def setUp(self):
        self.comments = []

    def test_a_second_move_names_the_first_seen_digest_and_comments_on_the_open_issue(self):
        moved = self.existing(first_digest=digest(7))
        issue = "https://x/issues/1"
        moved["releases"][0]["retagged"] = [{"from": digest(7), "to": digest(8), "seen": NOW, "issue": issue}]
        routes, commits = self.routes(existing=moved)
        title = "Tag moved: ghcr.io/example/app:1.0.0"
        issues = self.issue_routes(routes, open_issues=[{"title": title, "html_url": issue}])
        code, _fake, _out = self.run_ledger(routes, images="ghcr.io/example/app\n")
        self.assertEqual((code, issues), (0, []))
        second = self.written(commits)["releases"][0]["retagged"][1]
        self.assertEqual((second["from"], second["to"], second["issue"]), (digest(8), digest(1), issue))
        (comment,) = self.comments
        self.assertIn(f"Previous digest: `{digest(8)}`", comment["body"])
        self.assertIn(f"First-seen digest (Renovate keeps using it): `{digest(7)}`", comment["body"])

    def test_a_delivered_transition_is_not_posted_again_after_a_failed_commit(self):
        routes, commits = self.routes(existing=self.existing(first_digest=digest(7)))
        marker = f"<!-- ledger-transition ghcr.io/example/app:1.0.0 #1 {digest(7)} {digest(1)} -->"
        title = "Tag moved: ghcr.io/example/app:1.0.0"
        issues = self.issue_routes(
            routes, open_issues=[{"title": title, "html_url": "https://x/issues/1"}], issue_body=f"...\n\n{marker}"
        )
        code, _fake, _out = self.run_ledger(routes, images="ghcr.io/example/app\n")
        self.assertEqual((code, issues, self.comments), (0, [], []))
        self.assertEqual(self.written(commits)["releases"][0]["retagged"][0]["issue"], "https://x/issues/1")

    def test_a_repeated_move_gets_its_own_alert(self):
        moved = self.existing(first_digest=digest(7))
        issue = "https://x/issues/1"
        moved["releases"][0]["retagged"] = [
            {"from": digest(7), "to": digest(1), "seen": NOW, "issue": issue},
            {"from": digest(1), "to": digest(7), "seen": NOW, "issue": issue},
        ]
        routes, commits = self.routes(existing=moved)
        first = f"<!-- ledger-transition ghcr.io/example/app:1.0.0 #1 {digest(7)} {digest(1)} -->"
        title = "Tag moved: ghcr.io/example/app:1.0.0"
        self.issue_routes(routes, open_issues=[{"title": title, "html_url": issue}], issue_body=first)
        code, _fake, _out = self.run_ledger(routes, images="ghcr.io/example/app\n")
        self.assertEqual(code, 0)
        (comment,) = self.comments
        self.assertIn(
            f"<!-- ledger-transition ghcr.io/example/app:1.0.0 #3 {digest(7)} {digest(1)} -->", comment["body"]
        )
        self.assertEqual(len(self.written(commits)["releases"][0]["retagged"]), 3)

    def test_an_open_issue_on_a_later_page_is_found(self):
        routes, commits = self.routes(existing=self.existing(first_digest=digest(7)))
        title = "Tag moved: ghcr.io/example/app:1.0.0"
        others = [{"title": f"other {n}", "html_url": f"https://x/issues/{n + 100}"} for n in range(100)]
        issues = self.issue_routes(
            routes, open_issues=others, second_page=[{"title": title, "html_url": "https://x/issues/1"}]
        )
        code, _fake, _out = self.run_ledger(routes, images="ghcr.io/example/app\n")
        self.assertEqual((code, issues, len(self.comments)), (0, [], 1))
        self.assertEqual(self.written(commits)["releases"][0]["retagged"][0]["issue"], "https://x/issues/1")

    def test_dry_run_writes_nothing(self):
        routes, commits = self.routes()
        _, fake, out = self.run_ledger(routes, apply=False)
        self.assertEqual(commits, [])
        self.assertFalse([c for c in fake.calls if c[0] == "POST"])
        self.assertIn("would write images/ghcr.io/example/app.json (2 releases)", out)


SHA_A = "a" * 40
SHA_B = "b" * 40


class GitReposTest(unittest.TestCase):
    def test_parses_github_repositories(self):
        repos = ledger.parse_git_repos("# comment\ngithub.com/github/awesome-copilot  # agents\n\n")
        self.assertEqual(repos, [{"name": "github.com/github/awesome-copilot", "repo": "github/awesome-copilot"}])
        for bad in (
            "gitlab.com/a/b",
            "github.com/a",
            "github.com/a/b/c",
            "github.com/../b",
            "github.com/a/b\ngithub.com/a/b",
        ):
            with self.subTest(bad=bad), self.assertRaises(ledger.LedgerError):
                ledger.parse_git_repos(bad)

    def test_versions_sort_by_first_seen_time(self):
        self.assertEqual(ledger.git_version("2026-11-20T08:00:00Z"), "2026.11.20.080000")
        self.assertLess(ledger.git_version("2026-11-20T08:00:00Z"), ledger.git_version("2026-11-20T20:05:09Z"))

    def test_records_a_new_head_once_and_never_changes_known_ones(self):
        first = ledger.update_git(None, SHA_A, NOW, "https://github.com/o/r")
        self.assertEqual(
            first,
            {
                "sourceUrl": "https://github.com/o/r",
                "releases": [{"version": "2026.11.20.080000", "releaseTimestamp": NOW, "digest": SHA_A}],
            },
        )
        later = "2026-11-21T08:00:00Z"
        self.assertEqual(ledger.update_git(first, SHA_A, later, "x"), first)
        second = ledger.update_git(first, SHA_B, later, "x")
        self.assertEqual([r["digest"] for r in second["releases"]], [SHA_A, SHA_B])
        # A HEAD that goes back to a known commit keeps its first date.
        self.assertEqual(ledger.update_git(second, SHA_A, "2026-11-22T08:00:00Z", "x"), second)
        self.assertEqual(len(first["releases"]), 1, "the stored ledger must not be mutated")
        with self.assertRaisesRegex(ledger.LedgerError, "unexpected commit SHA"):
            ledger.update_git(None, "main", NOW, "x")
        with self.assertRaisesRegex(ledger.LedgerError, "already recorded"):
            ledger.update_git(first, SHA_B, NOW, "x")


class RunGitTest(unittest.TestCase):
    REPOS = (
        {"name": "github.com/example/kit", "repo": "example/kit"},
        {"name": "github.com/example/gone", "repo": "example/gone"},
    )

    def routes(self, existing=None, head=SHA_B):
        commits = []
        routes = {
            ("GET", f"{API}/repos/DevSecNinja/ledger/git/ref/heads/data"): (200, {}, b'{"object": {"sha": "d1"}}'),
            ("GET", f"{API}/repos/example/kit"): (200, {}, b'{"default_branch": "main"}'),
            ("GET", f"{API}/repos/example/kit/git/ref/heads/main"): (
                200,
                {},
                json.dumps({"object": {"sha": head, "type": "commit"}}).encode(),
            ),
            ("POST", f"{API}/graphql"): lambda data: (
                commits.append(json.loads(data))
                or (200, {}, b'{"data": {"createCommitOnBranch": {"commit": {"oid": "c2"}}}}')
            ),
        }
        if existing is not None:
            routes[("GET", f"{API}/repos/DevSecNinja/ledger/contents/git/github.com/example/kit.json?ref=data")] = (
                file_route(existing)
            )
        return routes, commits

    def run_ledger(self, routes, repos=None, apply=True):
        fake = Fake(routes)
        github = ledger.GitHub(fake, "token", "DevSecNinja/ledger")
        with redirect_stdout(io.StringIO()) as out:
            code = ledger.run([], github, fake, "data", NOW, apply, list(repos or self.REPOS))
        return code, out.getvalue()

    def test_commits_a_new_head_and_fails_for_an_unreadable_repository(self):
        routes, commits = self.routes()
        code, out = self.run_ledger(routes)
        self.assertEqual(code, 1)
        self.assertIn("::error::github.com/example/gone", out)
        payload = commits[0]["variables"]["input"]
        self.assertEqual(payload["message"]["headline"], "chore(data): record 1 first-seen release(s)")
        self.assertIn(f"github.com/example/kit@{SHA_B[:12]}", payload["message"]["body"])
        (addition,) = payload["fileChanges"]["additions"]
        self.assertEqual(addition["path"], "git/github.com/example/kit.json")
        self.assertEqual(
            json.loads(base64.b64decode(addition["contents"])),
            {
                "sourceUrl": "https://github.com/example/kit",
                "releases": [{"version": "2026.11.20.080000", "releaseTimestamp": NOW, "digest": SHA_B}],
            },
        )

    def test_a_known_head_means_no_commit(self):
        known = {
            "sourceUrl": "https://github.com/example/kit",
            "releases": [{"version": "2026.11.01.000000", "releaseTimestamp": "2026-11-01T00:00:00Z", "digest": SHA_B}],
        }
        routes, commits = self.routes(existing=known)
        code, out = self.run_ledger(routes, repos=self.REPOS[:1])
        self.assertEqual((code, commits), (0, []))
        self.assertIn("No new tags.", out)

    def test_dry_run_writes_nothing(self):
        routes, commits = self.routes()
        code, out = self.run_ledger(routes, repos=self.REPOS[:1], apply=False)
        self.assertEqual((code, commits), (0, []))
        self.assertIn("would write git/github.com/example/kit.json (1 releases)", out)


class GitFileTest(unittest.TestCase):
    def test_the_committed_git_txt_parses(self):
        text = (Path(__file__).resolve().parent.parent / "git.txt").read_text(encoding="utf-8")
        self.assertEqual(
            [repo["name"] for repo in ledger.parse_git_repos(text)],
            ["github.com/github/awesome-copilot", "github.com/cloudflare/security-audit-skill"],
        )


if __name__ == "__main__":
    unittest.main()
