import base64
import datetime as dt
import hashlib
import http.client
import json
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from quotalens.reading import Reading
from quotalens.server import oidc
from quotalens.server.app import make_handler
from quotalens.server.config import Config
from quotalens.server.oidc import SHA256_DIGEST_INFO, Provider, SignIn, SignInError, b64url_encode, check_id_token
from quotalens.store import Store

# A 2048-bit RSA key made for these tests only; it signs nothing anywhere else.
N = int(
    "d3ab56285200452f2b1435e36379b872931264fcd47e3858517202df9d0fc5b5465af35a41780d0a12d9bbbdfdae87e9"
    "5e612e3dbb0ba2f32740a79155e6be1bc606f3ea0c7692d4f5aca2d13ccdb3c8406546e84d6b73079644ddc064c5a06c"
    "98c362ff6ba477df8d023dd64e64f30f2ba7436fd0bb2143b8150a1041407f534db5ce9fbce87d38fccdf5dcb4b1887c"
    "de2c3b753d1c677f8089213d17dcff52fcdfefa1c9dfe6a515b7147de2121eb61047ef9c1bd734217d49d37be81ea2b2"
    "748b7a6ecc536331fc5fddf59f7463147f317f87f88c5b421da71ff52ed17f27ae81d44fa57dadf8543cb63422da78f5"
    "c98cfd58cf7ba1a29438900477bdfd73", 16)
E = 65537
D = int(
    "53b588c73d56ba05a365c4c1fe8f1eb0c1151f3715da2cf25093642b86f3bbdeaaca413f4a70edc7341943b42965227e"
    "da4258853539aee1b67e4d469ed03812c7c7ec227d774f2e455256b9a4f03ccf4f183e68946590024a1d460d564d09da"
    "a8b76ca952aaa275985070a01634ba231fc2705b02135f5e66a87b685e45e19419dc5061a5bef02540e4c3669cfa5b24"
    "5521bafac25fa473702d1a8e063c566d22d167f53371d719b3b6f341292f02f65a4daa60179d5a003c7a6f844f0ef1af"
    "39698f06f6c09fbf269b350c0c597351ea83df297d074bcf146c507c76d40bc798dbdc3371ab71cdbfe91a82f69a1e31"
    "e547da58de56508c6e8f1a18b54613b1", 16)
ISSUER = "http://idp.test/realms/q"
CLIENT = "quotalens"
NOW = 1_764_162_000.0
JWK = {"kty": "RSA", "kid": "k1", "use": "sig", "alg": "RS256",
       "n": b64url_encode(N.to_bytes(256, "big")), "e": b64url_encode(E.to_bytes(3, "big"))}


def sign(data: bytes) -> bytes:
    digest = SHA256_DIGEST_INFO + hashlib.sha256(data).digest()
    em = b"\x00\x01" + b"\xff" * (256 - len(digest) - 3) + b"\x00" + digest
    return pow(int.from_bytes(em, "big"), D, N).to_bytes(256, "big")


def make_token(claims: dict, header: dict | None = None, signer=sign) -> str:
    head = b64url_encode(json.dumps({"alg": "RS256", "kid": "k1", "typ": "JWT", **(header or {})}).encode())
    body = b64url_encode(json.dumps(claims).encode())
    return f"{head}.{body}." + b64url_encode(signer(f"{head}.{body}".encode()))


def claims(**changes) -> dict:
    base = {"iss": ISSUER, "aud": CLIENT, "azp": CLIENT, "sub": "u-1", "exp": NOW + 300, "iat": NOW,
            "nonce": "n-1", "preferred_username": "alice", "groups": ["/quotalens"]}
    base.update(changes)
    return {k: v for k, v in base.items() if v is not None}


class FakeProvider:
    """Answers the requests the server makes to the provider: configuration, keys and token."""

    def __init__(self):
        self.keys = [JWK]
        self.issuer = ISSUER
        self.calls = []
        self.claims = claims()
        self.token_error = None

    def __call__(self, url, data=None, headers=None):
        self.calls.append((url, data, headers))
        if url == ISSUER + "/.well-known/openid-configuration":
            return {"issuer": self.issuer, "authorization_endpoint": ISSUER + "/auth?kc_idp_hint=x",
                    "token_endpoint": ISSUER + "/token", "jwks_uri": ISSUER + "/certs",
                    "end_session_endpoint": ISSUER + "/logout"}
        if url == ISSUER + "/certs":
            return {"keys": self.keys}
        if url == ISSUER + "/token":
            if self.token_error:
                return {"error": self.token_error}
            return {"id_token": make_token(self.claims), "access_token": "not-used"}
        raise OSError(f"unexpected request to {url}")


def config(**changes) -> Config:
    values = dict(host="127.0.0.1", port=0, data="", token="secret-token", timezone=None, oidc_issuer=ISSUER,
                  oidc_discovery_url=ISSUER + "/.well-known/openid-configuration", oidc_client_id=CLIENT,
                  oidc_client_secret="s3cret:/", oidc_groups=("quotalens",), public_url="http://page.test",
                  session_hours=12)
    values.update(changes)
    return Config(**values)


class SignatureTest(unittest.TestCase):
    def test_a_good_signature_and_tampering(self):
        data = b"header.payload"
        self.assertTrue(oidc.verify_rs256(N, E, data, sign(data)))
        self.assertFalse(oidc.verify_rs256(N, E, data + b"x", sign(data)))
        bad = bytearray(sign(data))
        bad[-1] ^= 1
        self.assertFalse(oidc.verify_rs256(N, E, data, bytes(bad)))
        self.assertFalse(oidc.verify_rs256(N, E, data, sign(data)[1:]))
        self.assertFalse(oidc.verify_rs256(N, E, data, N.to_bytes(256, "big")))

    def test_small_or_odd_keys_are_refused(self):
        self.assertIsNotNone(oidc.rsa_key(JWK))
        small = dict(JWK, n=b64url_encode((N >> 1032).to_bytes(128, "big")))
        for jwk in (small, dict(JWK, e=b64url_encode((2).to_bytes(1, "big"))), dict(JWK, kty="EC"),
                    dict(JWK, use="enc"), dict(JWK, alg="RS512"), dict(JWK, n="not base64!"), {"kty": "RSA"}):
            self.assertIsNone(oidc.rsa_key(jwk), jwk)

    def test_a_modulus_under_2048_bits_is_refused_even_at_256_bytes(self):
        data = b"header.payload"
        digest = SHA256_DIGEST_INFO + hashlib.sha256(data).digest()
        em = b"\x00\x01" + b"\xff" * (256 - len(digest) - 3) + b"\x00" + digest
        # With e = 1 the encoded message is its own signature, so only the modulus decides.
        self.assertTrue(oidc.verify_rs256(N, 1, data, em))
        short = N >> 1
        self.assertEqual((short.bit_length(), (short.bit_length() + 7) // 8), (2047, 256))
        self.assertFalse(oidc.verify_rs256(short, 1, data, em))
        self.assertIsNone(oidc.rsa_key(dict(JWK, n=b64url_encode(short.to_bytes(256, "big")))))

    def test_base64url_is_strict(self):
        self.assertEqual(oidc.b64url_decode("aGk"), b"hi")
        for bad in ("aGk=", "a+b/", "a", "a b"):
            with self.assertRaises(ValueError):
                oidc.b64url_decode(bad)


class IdTokenTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeProvider()
        self.provider = Provider(ISSUER, ISSUER + "/.well-known/openid-configuration", self.fake, lambda: NOW)

    def check(self, token, nonce="n-1"):
        return check_id_token(token, self.provider, CLIENT, nonce, NOW)

    def test_a_good_token(self):
        self.assertEqual(self.check(make_token(claims()))["preferred_username"], "alice")
        self.assertEqual(self.check(make_token(claims(aud=[CLIENT, "other"])))["sub"], "u-1")

    def test_bad_tokens_are_refused(self):
        def other_key(data):
            return sign(data + b"!")
        cases = {
            "signature": make_token(claims(), signer=other_key),
            "alg none": make_token(claims(), {"alg": "none"}),
            "alg HS256": make_token(claims(), {"alg": "HS256"}),
            "crit": make_token(claims(), {"crit": ["exp"]}),
            "issuer": make_token(claims(iss="http://evil.test")),
            "audience": make_token(claims(aud="other", azp=None)),
            "azp": make_token(claims(aud=[CLIENT, "other"], azp="other")),
            "expired": make_token(claims(exp=NOW - 61)),
            "exp bool": make_token(claims(exp=True)),
            "future iat": make_token(claims(iat=NOW + 61)),
            "nbf": make_token(claims(nbf=NOW + 61)),
            "nonce": make_token(claims(nonce="other")),
            "no nonce": make_token(claims(nonce=None)),
            "no sub": make_token(claims(sub="")),
            "kid": make_token(claims(), {"kid": "k9"}),
            "shape": "a.b",
            "payload": make_token(claims()).split(".")[0] + ".bm90IGpzb24." + "x",
        }
        for name, token in cases.items():
            with self.subTest(name), self.assertRaises(SignInError):
                self.check(token)

    def test_claims_of_the_wrong_kind_are_refused(self):
        head = b64url_encode(json.dumps({"alg": "RS256", "kid": "k1"}).encode())
        for name, constant in (("exp", "NaN"), ("iat", "NaN"), ("nbf", "NaN"), ("exp", "Infinity")):
            body = dict(claims())
            body.pop(name, None)
            part = b64url_encode((json.dumps(body)[:-1] + f', "{name}": {constant}}}').encode())
            with self.subTest(f"{name} {constant}"), self.assertRaises(SignInError):
                self.check(f"{head}.{part}." + b64url_encode(sign(f"{head}.{part}".encode())))
        for name, token in {"aud with a number": make_token(claims(aud=[CLIENT, 7])),
                            "azp null": make_token(claims(azp=None) | {"azp": None}),
                            "nonce not ascii": make_token(claims(nonce="n-1\u00e9")),
                            "nonce surrogate": make_token(claims(nonce="\ud800"))}.items():
            with self.subTest(name), self.assertRaises(SignInError):
                self.check(token)

    def test_a_display_name_that_cannot_be_encoded_is_replaced(self):
        self.assertEqual(oidc.display_name({"preferred_username": "a\ud800b"}), "a?b")

    def test_keys_are_read_again_after_an_hour(self):
        clock = [NOW]
        self.provider._clock = lambda: clock[0]
        self.check(make_token(claims()))
        self.fake.keys = [dict(JWK, kid="k2")]  # k1 taken out of the set
        clock[0] += oidc.KEYS_MAX_AGE
        with self.assertRaises(SignInError):
            check_id_token(make_token(claims(exp=clock[0] + 300, iat=clock[0])), self.provider, CLIENT, "n-1", clock[0])

    def test_a_failed_key_read_leaves_no_stale_keys(self):
        clock = [NOW]
        self.provider._clock = lambda: clock[0]
        self.check(make_token(claims()))
        original = self.fake.__call__
        down = [True]

        def fetch(url, data=None, headers=None):
            if url.endswith("/certs") and down[0]:
                raise OSError("connection refused")
            return original(url, data, headers)
        self.provider._fetch = fetch
        clock[0] += oidc.KEYS_MAX_AGE
        token = lambda: make_token(claims(exp=clock[0] + 300, iat=clock[0]))
        with self.assertLogs("quotalens.server.oidc", "ERROR"), self.assertRaises(SignInError):
            check_id_token(token(), self.provider, CLIENT, "n-1", clock[0])
        down[0] = False
        self.fake.keys = [dict(JWK, kid="k2")]  # k1 taken out meanwhile
        clock[0] += 1
        with self.assertRaises(SignInError):  # not the old k1, and no new read within the minute
            check_id_token(token(), self.provider, CLIENT, "n-1", clock[0])
        clock[0] += oidc.KEYS_REFETCH
        with self.assertRaises(SignInError):  # read again: k1 is gone
            check_id_token(token(), self.provider, CLIENT, "n-1", clock[0])
        self.assertEqual(oidc.check_id_token(make_token(claims(exp=clock[0] + 300, iat=clock[0]), {"kid": "k2"}),
                                             self.provider, CLIENT, "n-1", clock[0])["sub"], "u-1")

    def test_numeric_dates_out_of_range_are_refused(self):
        for name, value in (("exp", 10**310), ("iat", -(10**13)), ("nbf", 10**12), ("exp", 1e300)):
            with self.subTest(f"{name} {value}"), self.assertRaises(SignInError):
                self.check(make_token(claims(**{name: value})))

    def test_an_error_status_is_not_a_configuration(self):
        def refused(url, data=None, headers=None):
            raise oidc.ProviderRefused(url, 503, self.fake(url))  # a good-looking body on a 503
        provider = Provider(ISSUER, ISSUER + "/.well-known/openid-configuration", refused, lambda: NOW)
        with self.assertLogs("quotalens.server.oidc", "ERROR"), self.assertRaises(SignInError):
            provider.endpoints()

    def test_fetch_json_raises_on_an_error_status_with_the_body(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = b'{"error": "unavailable"}' if self.path == "/json" else b"<html>down</html>"
                self.send_response(503)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            with self.assertRaises(oidc.ProviderRefused) as e:
                oidc.fetch_json(base + "/json")
            self.assertEqual((e.exception.status, e.exception.doc), (503, {"error": "unavailable"}))
            with self.assertRaises(oidc.ProviderRefused) as e:
                oidc.fetch_json(base + "/html")
            self.assertIsNone(e.exception.doc)
        finally:
            server.shutdown()
            server.server_close()

    def test_a_cut_off_answer_is_a_sign_in_error(self):
        def cut(url, data=None, headers=None):
            raise http.client.IncompleteRead(b"{")
        provider = Provider(ISSUER, ISSUER + "/.well-known/openid-configuration", cut, lambda: NOW)
        with self.assertLogs("quotalens.server.oidc", "ERROR"), self.assertRaises(SignInError):
            provider.endpoints()

    def test_a_bad_address_in_the_configuration_is_a_sign_in_error(self):
        broken = FakeProvider()
        original = broken.__call__

        def fetch(url, data=None, headers=None):
            doc = original(url, data, headers)
            return dict(doc, jwks_uri="http://[") if url.endswith("openid-configuration") else doc
        provider = Provider(ISSUER, ISSUER + "/.well-known/openid-configuration", fetch, lambda: NOW)
        with self.assertRaises(SignInError):
            provider.endpoints()

    def test_a_late_token_inside_the_leeway_passes(self):
        self.check(make_token(claims(exp=NOW - 59, iat=NOW + 59, nbf=NOW + 59)))

    def test_a_new_key_id_fetches_the_keys_again_but_not_on_every_token(self):
        self.check(make_token(claims()))
        self.fake.keys = [dict(JWK, kid="k2")]
        clock = [NOW]
        self.provider._clock = lambda: clock[0]
        with self.assertRaises(SignInError):  # fetched less than a minute ago
            self.check(make_token(claims(), {"kid": "k2"}))
        clock[0] += oidc.KEYS_REFETCH
        self.check(make_token(claims(), {"kid": "k2"}))
        fetches = [c for c in self.fake.calls if c[0].endswith("/certs")]
        self.assertEqual(len(fetches), 2)

    def test_a_header_without_a_key_id_uses_the_only_key(self):
        head = b64url_encode(json.dumps({"alg": "RS256"}).encode())
        body = b64url_encode(json.dumps(claims()).encode())
        self.check(f"{head}.{body}." + b64url_encode(sign(f"{head}.{body}".encode())))

    def test_a_provider_naming_another_issuer_is_refused(self):
        self.fake.issuer = "http://evil.test"
        with self.assertLogs("quotalens.server.oidc", "ERROR"), self.assertRaises(SignInError):
            self.provider.endpoints()


class SignInTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeProvider()
        self.clock = [NOW]
        self.signin = SignIn(config(), fetch=self.fake, clock=lambda: self.clock[0])

    def begin(self):
        state, location = self.signin.start()
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(location).query)
        self.fake.claims = claims(nonce=query["nonce"][0])
        return state, query

    def test_the_sign_in_address(self):
        state, query = self.begin()
        self.assertEqual(query["state"], [state])
        self.assertEqual(query["kc_idp_hint"], ["x"])  # the provider's own query is kept
        self.assertEqual(query["redirect_uri"], ["http://page.test/oidc/callback"])
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.assertEqual(query["scope"], ["openid profile"])

    def test_a_sign_in_makes_a_session(self):
        state, query = self.begin()
        sid = self.signin.finish(state, state, "code-1")
        self.assertEqual(self.signin.session(sid).user, "alice")
        url, data, headers = self.fake.calls[-2]  # the token request, then the keys
        form = urllib.parse.parse_qs(data.decode())
        self.assertEqual(form["code"], ["code-1"])
        verifier = form["code_verifier"][0]
        challenge = b64url_encode(hashlib.sha256(verifier.encode()).digest())
        self.assertEqual(query["code_challenge"], [challenge])
        self.assertNotIn("client_secret", form)
        user, _, secret = base64.b64decode(headers["Authorization"].split()[1]).decode().partition(":")
        self.assertEqual((urllib.parse.unquote_plus(user), urllib.parse.unquote_plus(secret)), (CLIENT, "s3cret:/"))

    def test_a_public_client_sends_its_id_in_the_form(self):
        self.signin = SignIn(config(oidc_client_secret=""), fetch=self.fake, clock=lambda: self.clock[0])
        state, _ = self.begin()
        self.signin.finish(state, state, "code-1")
        url, data, headers = [c for c in self.fake.calls if c[0].endswith("/token")][0]
        self.assertEqual(urllib.parse.parse_qs(data.decode())["client_id"], [CLIENT])
        self.assertNotIn("Authorization", headers)

    def test_state_is_checked_and_used_once(self):
        state, _ = self.begin()
        with self.assertRaises(SignInError):
            self.signin.finish(state, "", "code-1")  # no cookie: another browser
        with self.assertRaises(SignInError):
            self.signin.finish(state, "other", "code-1")
        self.signin.finish(state, state, "code-1")
        with self.assertRaises(SignInError):
            self.signin.finish(state, state, "code-1")

    def test_a_sign_in_expires(self):
        state, _ = self.begin()
        self.clock[0] += oidc.LOGIN_TTL
        with self.assertRaises(SignInError):
            self.signin.finish(state, state, "code-1")

    def test_groups(self):
        for groups, allowed in ((["/quotalens"], True), (["quotalens"], True), (["/other"], False), (None, False),
                                ("quotalens", False)):
            with self.subTest(groups):
                state, query = self.begin()
                self.fake.claims = claims(nonce=query["nonce"][0], groups=groups)
                if allowed:
                    self.signin.finish(state, state, "code-1")
                else:
                    with self.assertLogs("quotalens.server.oidc", "WARNING"), self.assertRaises(SignInError):
                        self.signin.finish(state, state, "code-1")

    def test_no_groups_set_lets_anyone_in(self):
        self.signin = SignIn(config(oidc_groups=()), fetch=self.fake, clock=lambda: self.clock[0])
        state, query = self.begin()
        self.fake.claims = claims(nonce=query["nonce"][0], groups=None)
        self.signin.finish(state, state, "code-1")

    def test_a_refused_code(self):
        state, _ = self.begin()
        self.fake.token_error = "invalid_grant"
        with self.assertLogs("quotalens.server.oidc", "WARNING"), self.assertRaises(SignInError):
            self.signin.finish(state, state, "code-1")

    def test_a_refused_code_sent_as_an_error_status(self):
        state, _ = self.begin()
        original = self.fake.__call__

        def fetch(url, data=None, headers=None):
            if url.endswith("/token"):
                raise oidc.ProviderRefused(url, 400, {"error": "invalid_grant"})
            return original(url, data, headers)
        self.signin._fetch = fetch
        with self.assertLogs("quotalens.server.oidc", "WARNING") as logs, self.assertRaises(SignInError):
            self.signin.finish(state, state, "code-1")
        self.assertIn("invalid_grant", "\n".join(logs.output))

    def test_an_unreachable_provider(self):
        signin = SignIn(config(), fetch=self.unreachable, clock=lambda: NOW)
        with self.assertLogs("quotalens.server.oidc", "ERROR"), self.assertRaises(SignInError):
            signin.start()

    @staticmethod
    def unreachable(url, data=None, headers=None):
        raise OSError("connection refused")

    def test_sessions_expire_and_sign_out_goes_to_the_provider(self):
        state, _ = self.begin()
        sid = self.signin.finish(state, state, "code-1")
        location = self.signin.sign_out(sid)
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(location).query)
        self.assertTrue(location.startswith(ISSUER + "/logout?"))
        self.assertEqual(query["post_logout_redirect_uri"], ["http://page.test/"])
        self.assertEqual(query["client_id"], [CLIENT])
        self.assertIn("id_token_hint", query)
        self.assertIsNone(self.signin.session(sid))
        self.assertEqual(self.signin.sign_out(sid), "http://page.test/")
        state, _ = self.begin()
        sid = self.signin.finish(state, state, "code-1")
        self.clock[0] += 12 * 3600
        self.assertIsNone(self.signin.session(sid))

    def test_sessions_are_capped(self):
        sessions = oidc.Expiring(3, lambda: NOW)
        keys = [sessions.add(i, NOW + 10 + i) for i in range(4)]
        self.assertIsNone(sessions.get(keys[0]))  # the one closest to its end made room
        self.assertEqual([sessions.get(k) for k in keys[1:]], [1, 2, 3])


class ServerSignInTest(unittest.TestCase):
    """The sign-in routes and the page's gate, over HTTP."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.dir.name) / "readings.json")
        self.fake = FakeProvider()
        self.signin = SignIn(config(), fetch=self.fake, clock=lambda: NOW)
        handler = make_handler(config(data=str(Path(self.dir.name) / "readings.json")), self.store,
                               now=lambda: dt.datetime.fromtimestamp(NOW, dt.timezone.utc), signin=self.signin)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.dir.cleanup()

    def request(self, path, cookie="", method="GET", body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=5)
        try:
            conn.request(method, path, body=body, headers={"Cookie": cookie, **(headers or {})} if cookie
                         else headers or {})
            r = conn.getresponse()
            return r.status, r.getheader("Location", ""), r.headers.get_all("Set-Cookie") or [], r.read().decode()
        finally:
            conn.close()

    @staticmethod
    def cookie(set_cookies, name):
        for line in set_cookies:
            if line.startswith(name + "="):
                return line.split(";", 1)[0].split("=", 1)[1], line
        return None, ""

    def sign_in(self):
        status, location, cookies, _ = self.request("/login")
        self.assertEqual(status, 302)
        state, line = self.cookie(cookies, "quotalens_login")
        self.assertIn("HttpOnly", line)
        self.assertIn("SameSite=Lax", line)
        self.assertNotIn("Secure", line)  # the page is on http here
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(location).query)
        self.fake.claims = claims(nonce=query["nonce"][0])
        status, location, cookies, _ = self.request(f"/oidc/callback?state={state}&code=c-1",
                                                    cookie=f"quotalens_login={state}")
        self.assertEqual((status, location), (302, "/"))
        sid, line = self.cookie(cookies, "quotalens_session")
        self.assertIn(f"Max-Age={12 * 3600}", line)
        self.assertEqual(self.cookie(cookies, "quotalens_login")[0], "")
        return sid

    def test_the_page_needs_a_session(self):
        status, location, _, _ = self.request("/")
        self.assertEqual((status, location), (302, "/login"))
        sid = self.sign_in()
        status, _, _, body = self.request("/", cookie=f"quotalens_session={sid}")
        self.assertEqual(status, 200)
        self.assertIn("alice", body)
        self.assertIn('href="/logout"', body)
        self.assertEqual(self.request("/", cookie="quotalens_session=forged")[0], 302)

    def test_other_apps_cookies_on_the_same_host_do_not_hide_ours(self):
        # A browser sends every cookie of the host, whatever the port, and other apps write
        # values http.cookies cannot read: a space, JSON, an unfinished quote.
        odd = 'weird=a b c; ui={"k":1,"v":[1,2]}; my cookie=1; q="open'
        status, location, cookies, _ = self.request("/login")
        state, _ = self.cookie(cookies, "quotalens_login")
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(location).query)
        self.fake.claims = claims(nonce=query["nonce"][0])
        status, location, cookies, _ = self.request(f"/oidc/callback?state={state}&code=c-1",
                                                    cookie=f"{odd}; quotalens_login={state}")
        self.assertEqual((status, location), (302, "/"))
        sid, _ = self.cookie(cookies, "quotalens_session")
        status, _, _, body = self.request("/", cookie=f"{odd}; quotalens_session={sid}")
        self.assertEqual(status, 200)
        self.assertIn("alice", body)

    def test_health_static_and_readings_stay_open(self):
        self.assertEqual(self.request("/healthz")[0], 200)
        self.assertEqual(self.request("/static/style.css")[0], 200)
        body = json.dumps(Reading("codex", "home", dt.datetime.fromtimestamp(NOW, dt.timezone.utc)).to_json())
        status = self.request("/api/readings", method="POST", body=body,
                              headers={"Authorization": "Bearer secret-token", "Content-Type": "application/json"})[0]
        self.assertEqual(status, 204)

    def test_a_callback_with_an_error(self):
        with self.assertLogs("quotalens.server.app", "WARNING"):
            status, _, cookies, body = self.request("/oidc/callback?error=access_denied&state=x")
        self.assertEqual((status, body), (403, "the sign-in provider ended the sign-in\n"))
        self.assertIn("Max-Age=0", self.cookie(cookies, "quotalens_login")[1])
        self.assertEqual(self.request("/oidc/callback?" + "&".join(f"a{i}=1" for i in range(30)))[0], 400)

    def restarted(self, query, cookie=""):
        """The state of the sign-in the page starts in place of an expired one."""
        with self.assertLogs("quotalens.server.oidc", "INFO"):
            status, location, cookies, _ = self.request("/oidc/callback?" + query, cookie=cookie)
        self.assertEqual(status, 302)
        self.assertTrue(location.startswith(ISSUER + "/auth?"), location)
        sent = urllib.parse.parse_qs(urllib.parse.urlsplit(location).query)
        state, _ = self.cookie(cookies, "quotalens_login")
        self.assertEqual(sent["state"], [state])
        self.fake.claims = claims(nonce=sent["nonce"][0])
        return state

    def test_an_expired_sign_in_starts_again_by_itself(self):
        first, _ = self.cookie(self.request("/login")[2], "quotalens_login")
        second, _ = self.cookie(self.request("/login")[2], "quotalens_login")
        for name, query, cookie in (
                ("another tab started one since", f"state={first}&code=c-1", f"quotalens_login={second}"),
                ("the cookie is gone", f"state={first}&code=c-1", ""),
                ("the server restarted", "state=unknown&code=c-1", "quotalens_login=unknown"),
                ("Keycloak says so", f"error=temporarily_unavailable&error_description=authentication_expired"
                                     f"&state={first}", f"quotalens_login={first}")):
            with self.subTest(name):
                state = self.restarted(query, cookie)
                status, location, cookies, _ = self.request(f"/oidc/callback?state={state}&code=c-2",
                                                            cookie=f"quotalens_login={state}")
                self.assertEqual((status, location), (302, "/"))
                self.assertTrue(self.cookie(cookies, "quotalens_session")[0])

    def test_a_browser_without_cookies_is_told_the_second_time(self):
        # The provider answers at once when it knows the person, so this would go round for ever.
        state, _ = self.cookie(self.request("/login")[2], "quotalens_login")
        state = self.restarted(f"state={state}&code=c-1")
        status, location, _, body = self.request(f"/oidc/callback?state={state}&code=c-2")
        self.assertEqual((status, location), (403, ""))
        self.assertIn("another browser", body)

    def test_sign_out(self):
        sid = self.sign_in()
        status, location, cookies, _ = self.request("/logout", cookie=f"quotalens_session={sid}")
        self.assertEqual(status, 302)
        self.assertTrue(location.startswith(ISSUER + "/logout?"))
        self.assertIn("Max-Age=0", self.cookie(cookies, "quotalens_session")[1])
        self.assertEqual(self.request("/", cookie=f"quotalens_session={sid}")[0], 302)

    def test_sign_in_routes_take_get_only(self):
        self.assertEqual(self.request("/login", method="HEAD")[0], 405)
        self.assertEqual(self.request("/login", method="POST", body=b"x")[0], 404)

    def test_sign_in_routes_are_missing_when_sign_in_is_off(self):
        handler = make_handler(config(oidc_issuer=""), self.store)
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
            conn.request("GET", "/login")
            self.assertEqual(conn.getresponse().status, 404)
            conn.close()
        finally:
            server.shutdown()
            server.server_close()


class ConfigTest(unittest.TestCase):
    base = {"QUOTALENS_OIDC_ISSUER": ISSUER, "QUOTALENS_OIDC_CLIENT_ID": CLIENT,
            "QUOTALENS_PUBLIC_URL": "https://page.test/"}

    def test_sign_in_settings(self):
        c = Config.from_env({**self.base, "QUOTALENS_OIDC_GROUPS": " quotalens , /admins ,"})
        self.assertTrue(c.sign_in)
        self.assertEqual(c.public_url, "https://page.test")
        self.assertEqual(c.oidc_groups, ("quotalens", "/admins"))
        self.assertEqual(c.oidc_discovery_url, ISSUER + "/.well-known/openid-configuration")
        self.assertEqual(c.session_hours, 12)
        self.assertTrue(SignIn(c, fetch=FakeProvider()).secure)
        self.assertFalse(Config.from_env({}).sign_in)

    def test_bad_sign_in_settings(self):
        for env in ({**self.base, "QUOTALENS_OIDC_CLIENT_ID": ""}, {**self.base, "QUOTALENS_PUBLIC_URL": ""},
                    {**self.base, "QUOTALENS_PUBLIC_URL": "https://page.test/?x=1"},
                    {**self.base, "QUOTALENS_OIDC_ISSUER": "idp.test"},
                    {**self.base, "QUOTALENS_OIDC_DISCOVERY_URL": "ftp://idp.test"},
                    {**self.base, "QUOTALENS_SESSION_HOURS": "0"}, {**self.base, "QUOTALENS_SESSION_HOURS": "169"},
                    {**self.base, "QUOTALENS_PUBLIC_URL": "http://["}):
            with self.subTest(env), self.assertRaises(ValueError):
                Config.from_env(env)

    def test_session_hours_do_not_matter_without_sign_in(self):
        self.assertFalse(Config.from_env({"QUOTALENS_SESSION_HOURS": "169"}).sign_in)

    def test_an_upper_case_https_address_gets_secure_cookies(self):
        c = Config.from_env({**self.base, "QUOTALENS_PUBLIC_URL": "HTTPS://Page.test/app/"})
        self.assertEqual(c.public_url, "https://Page.test/app")
        self.assertTrue(SignIn(c, fetch=FakeProvider()).secure)

    def test_settings_without_an_issuer_warn(self):
        with self.assertLogs("quotalens.server.config", "WARNING"):
            self.assertFalse(Config.from_env({"QUOTALENS_OIDC_CLIENT_ID": CLIENT}).sign_in)


if __name__ == "__main__":
    unittest.main()
