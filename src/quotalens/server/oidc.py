"""Signing in to the page with OpenID Connect, on the standard library.

The server runs the authorization code flow with PKCE against one provider and checks the ID
token itself: the RS256 signature against the provider's published keys, then issuer, audience,
times, nonce and group. The provider may be reached over plain HTTP, so nothing in a token is
believed before its signature checks out.

Sessions and sign-ins in progress live in memory. A restart signs everyone out, which is the
price of keeping no database.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import json
import logging
import math
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

from .config import Config

log = logging.getLogger(__name__)

FETCH_TIMEOUT = 5  # seconds for each request to the provider
MAX_DOC = 256 * 1024  # bytes read from any provider response
LEEWAY = 60  # seconds of clock difference allowed on exp, iat and nbf
LOGIN_TTL = 600  # seconds a started sign-in stays good
MAX_PENDING = 1000
MAX_SESSIONS = 1000
KEYS_REFETCH = 60  # seconds between key fetches caused by a key id the server does not know
KEYS_MAX_AGE = 3600  # seconds a fetched key set is used before it is read again, so removed keys go
MIN_MODULUS_BITS = 2048  # RSA keys with a shorter modulus are refused
# The DER prefix of a SHA-256 DigestInfo, RFC 8017 section 9.2 note 1.
SHA256_DIGEST_INFO = bytes.fromhex("3031300d060960864801650304020105000420")
B64URL = re.compile(r"[A-Za-z0-9_-]*")
# What a request to the provider can raise: connection and read failures (OSError, which
# ProviderRefused is too, http.client.IncompleteRead and other HTTPExceptions) and bodies that
# are not JSON.
FETCH_ERRORS = (OSError, ValueError, http.client.HTTPException)
MAX_NUMERIC_DATE = 10**12  # seconds; a time past this (about the year 33658) is refused


class SignInError(Exception):
    """A sign-in that cannot finish. The message is shown to the person signing in."""


class SignInExpired(SignInError):
    """A sign-in that came back too late, or after another tab had started one of its own."""


class ProviderRefused(OSError):
    """The provider answered with an error status. `doc` is the JSON body, if it had one, which
    the token endpoint fills with the reason (RFC 6749 section 5.2)."""

    def __init__(self, url: str, status: int, doc: Any) -> None:
        super().__init__(f"{url} answered {status}")
        self.status = status
        self.doc = doc


def b64url_decode(text: str) -> bytes:
    if not isinstance(text, str) or not B64URL.fullmatch(text) or len(text) % 4 == 1:
        raise ValueError("not base64url")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def verify_rs256(n: int, e: int, data: bytes, signature: bytes) -> bool:
    """RSASSA-PKCS1-v1_5 with SHA-256 (RFC 8017 section 8.2.2), by rebuilding the expected
    encoded message and comparing it whole."""
    k = (n.bit_length() + 7) // 8
    if n.bit_length() < MIN_MODULUS_BITS or len(signature) != k:
        return False
    s = int.from_bytes(signature, "big")
    if s >= n:
        return False
    digest = SHA256_DIGEST_INFO + hashlib.sha256(data).digest()
    expected = b"\x00\x01" + b"\xff" * (k - len(digest) - 3) + b"\x00" + digest
    return hmac.compare_digest(pow(s, e, n).to_bytes(k, "big"), expected)


def rsa_key(jwk: Any) -> tuple[int, int] | None:
    """(n, e) of a JWK that can check RS256 signatures, or None for any other key."""
    if not isinstance(jwk, dict) or jwk.get("kty") != "RSA":
        return None
    if jwk.get("use", "sig") != "sig" or jwk.get("alg", "RS256") != "RS256":
        return None
    try:
        n = int.from_bytes(b64url_decode(jwk["n"]), "big")
        e = int.from_bytes(b64url_decode(jwk["e"]), "big")
    except (KeyError, ValueError):
        return None
    if n.bit_length() < MIN_MODULUS_BITS or e < 3 or e % 2 == 0 or e >= n:
        return None
    return n, e


def _no_constant(name: str) -> Any:
    raise ValueError(f"{name} is not JSON")


def loads(raw: bytes | str) -> Any:
    """json.loads without NaN and Infinity, which the standard library accepts by default."""
    return json.loads(raw, parse_constant=_no_constant)


def fetch_json(url: str, data: bytes | None = None, headers: dict[str, str] | None = None) -> Any:
    """One request to the provider and its parsed JSON body. An error status raises
    ProviderRefused, carrying the body when it is JSON."""
    request = urllib.request.Request(url, data=data, headers={"Accept": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=FETCH_TIMEOUT) as r:
            raw = r.read(MAX_DOC + 1)
    except urllib.error.HTTPError as e:
        with e:
            raw = e.read(MAX_DOC + 1)
        try:
            doc = loads(raw) if len(raw) <= MAX_DOC else None
        except ValueError:
            doc = None
        raise ProviderRefused(url, e.code, doc) from None
    if len(raw) > MAX_DOC:
        raise ValueError(f"{url} answered with more than {MAX_DOC} bytes")
    return loads(raw)


def _web_url(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        parts = urllib.parse.urlsplit(value)
        return parts.scheme in ("http", "https") and bool(parts.hostname)
    except ValueError:  # "http://[" and other addresses urlsplit cannot take apart
        return False


@dataclass(frozen=True)
class Endpoints:
    authorize: str
    token: str
    jwks: str
    end_session: str | None


class Provider:
    """The provider's endpoints and signing keys, fetched when first needed and kept."""

    def __init__(self, issuer: str, discovery_url: str, fetch: Callable[..., Any] = fetch_json,
                 clock: Callable[[], float] = time.time) -> None:
        self.issuer = issuer
        self.discovery_url = discovery_url
        self._fetch = fetch
        self._clock = clock
        # Two locks, so a slow key fetch does not hold up starting a sign-in.
        self._lock = threading.Lock()
        self._keys_lock = threading.Lock()
        self._endpoints: Endpoints | None = None
        self._keys: dict[str | None, tuple[int, int]] = {}
        self._keys_read: float | None = None  # when the key set was last read successfully
        self._keys_tried: float | None = None  # when it was last asked for, successfully or not

    def endpoints(self) -> Endpoints:
        with self._lock:
            if self._endpoints is None:
                self._endpoints = self._discover()
            return self._endpoints

    def _discover(self) -> Endpoints:
        try:
            doc = self._fetch(self.discovery_url)
        except FETCH_ERRORS as e:
            log.error("could not read %s: %s", self.discovery_url, e)
            raise SignInError("the sign-in provider could not be reached") from None
        if not isinstance(doc, dict):
            raise SignInError("the sign-in provider sent a bad configuration")
        if doc.get("issuer") != self.issuer:
            log.error("%s names issuer %r, expected %r", self.discovery_url, doc.get("issuer"), self.issuer)
            raise SignInError("the sign-in provider names a different issuer")
        urls = [doc.get(name) for name in ("authorization_endpoint", "token_endpoint", "jwks_uri")]
        if not all(_web_url(u) for u in urls):
            raise SignInError("the sign-in provider sent a bad configuration")
        end = doc.get("end_session_endpoint")
        return Endpoints(*urls, end if _web_url(end) else None)

    def key(self, kid: str | None) -> tuple[int, int]:
        """The key a token's header names, from a key set read less than an hour ago. The set is
        read again when it is older than that or lacks the id, at most once a minute; a failed
        read leaves nothing usable until a later read works."""
        endpoints = self.endpoints()
        with self._keys_lock:
            now = self._clock()
            found = self._pick(kid)
            fresh = self._keys_read is not None and now - self._keys_read < KEYS_MAX_AGE
            tried_lately = self._keys_tried is not None and now - self._keys_tried < KEYS_REFETCH
            if (found is None or not fresh) and not tried_lately:
                self._keys_tried = now
                try:
                    doc = self._fetch(endpoints.jwks)
                except FETCH_ERRORS as e:
                    log.error("could not read %s: %s", endpoints.jwks, e)
                    raise SignInError("the sign-in provider could not be reached") from None
                keys = doc.get("keys") if isinstance(doc, dict) else None
                self._keys = {}
                for jwk in keys if isinstance(keys, list) else []:
                    pair = rsa_key(jwk)
                    if pair is not None:
                        self._keys[jwk.get("kid") if isinstance(jwk.get("kid"), str) else None] = pair
                self._keys_read, fresh = now, True
                found = self._pick(kid)
            if not fresh:
                raise SignInError("the sign-in provider's keys could not be read lately; try again in a minute")
            if found is None:
                raise SignInError("the sign-in token was signed with an unknown key")
            return found

    def _pick(self, kid: str | None) -> tuple[int, int] | None:
        if kid is not None:
            return self._keys.get(kid)
        # A header without a key id names the only key, if there is one.
        return next(iter(self._keys.values())) if len(self._keys) == 1 else None


def _number(value: Any) -> bool:
    """A NumericDate this server can compare: an int or a finite float, within MAX_NUMERIC_DATE.
    The int is bounded first, since math.isfinite turns a huge int into a float and overflows."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if isinstance(value, int):
        return abs(value) < MAX_NUMERIC_DATE
    return math.isfinite(value) and abs(value) < MAX_NUMERIC_DATE


def check_id_token(token: str, provider: Provider, client_id: str, nonce: str, now: float) -> dict[str, Any]:
    """The claims of an ID token whose signature and claims all hold (OIDC Core 3.1.3.7)."""
    parts = token.split(".") if isinstance(token, str) else []
    if len(parts) != 3:
        raise SignInError("the sign-in token is malformed")
    try:
        header = loads(b64url_decode(parts[0]))
        signature = b64url_decode(parts[2])
    except ValueError:
        raise SignInError("the sign-in token is malformed") from None
    if not isinstance(header, dict) or header.get("alg") != "RS256" or "crit" in header:
        raise SignInError("the sign-in token is not signed with RS256")
    kid = header.get("kid")
    if kid is not None and not isinstance(kid, str):
        raise SignInError("the sign-in token is malformed")
    n, e = provider.key(kid)
    if not verify_rs256(n, e, f"{parts[0]}.{parts[1]}".encode("ascii"), signature):
        raise SignInError("the sign-in token's signature does not match")
    try:
        claims = loads(b64url_decode(parts[1]))
    except ValueError:
        raise SignInError("the sign-in token is malformed") from None
    if not isinstance(claims, dict):
        raise SignInError("the sign-in token is malformed")
    if claims.get("iss") != provider.issuer:
        raise SignInError("the sign-in token is from a different issuer")
    aud = claims.get("aud")
    audiences = [aud] if isinstance(aud, str) else aud if isinstance(aud, list) else []
    if client_id not in audiences or not all(isinstance(a, str) for a in audiences):
        raise SignInError("the sign-in token is for a different application")
    # azp, when present (null included) or needed for several audiences, must name this client.
    if (len(audiences) > 1 or "azp" in claims) and claims.get("azp") != client_id:
        raise SignInError("the sign-in token is for a different application")
    if not _number(claims.get("exp")) or claims["exp"] <= now - LEEWAY:
        raise SignInError("the sign-in token has expired")
    if not _number(claims.get("iat")) or claims["iat"] > now + LEEWAY:
        raise SignInError("the sign-in token is dated in the future")
    if "nbf" in claims and (not _number(claims["nbf"]) or claims["nbf"] > now + LEEWAY):
        raise SignInError("the sign-in token is not valid yet")
    got = claims.get("nonce")
    # The nonce this server makes is ASCII; anything else cannot match and may not even encode.
    if not isinstance(got, str) or not got.isascii() or not hmac.compare_digest(got.encode(), nonce.encode()):
        raise SignInError("the sign-in token does not belong to this sign-in")
    if not isinstance(claims.get("sub"), str) or not claims["sub"]:
        raise SignInError("the sign-in token names no user")
    return claims


def group_name(name: str) -> str:
    """Keycloak sends groups as paths ("/quotalens") or names ("quotalens"); both compare equal."""
    return name.strip().lstrip("/")


def allowed(claims: dict[str, Any], groups: tuple[str, ...]) -> bool:
    if not groups:
        return True
    have = claims.get("groups")
    names = {group_name(g) for g in have if isinstance(g, str)} if isinstance(have, list) else set()
    return bool(names & {group_name(g) for g in groups})


def display_name(claims: dict[str, Any]) -> str:
    for key in ("preferred_username", "name", "email", "sub"):
        value = claims.get(key)
        if isinstance(value, str) and value.strip():
            # JSON can carry lone surrogates ("\\ud800"), which UTF-8 cannot encode.
            return value.strip().encode("utf-8", "replace").decode("utf-8")
    return "unknown"


@dataclass(frozen=True)
class Pending:
    nonce: str
    verifier: str
    started: float
    again: bool = False  # the page started it in place of one that had expired


@dataclass(frozen=True)
class Session:
    user: str
    id_token: str
    expires: float
    admin: bool = False  # may add accounts and sign them out
    form_token: str = ""  # sent back by every form that changes something, against forged requests


class Expiring:
    """A dict of entries with a deadline, capped in size, safe across request threads."""

    def __init__(self, limit: int, clock: Callable[[], float]) -> None:
        self._items: dict[str, tuple[float, Any]] = {}
        self._limit = limit
        self._clock = clock
        self._lock = threading.Lock()

    def add(self, value: Any, deadline: float) -> str:
        key = secrets.token_urlsafe(32)
        with self._lock:
            if len(self._items) >= self._limit:
                now = self._clock()
                self._items = {k: v for k, v in self._items.items() if v[0] > now}
            while len(self._items) >= self._limit:
                del self._items[min(self._items, key=lambda k: self._items[k][0])]
            self._items[key] = (deadline, value)
        return key

    def get(self, key: str, pop: bool = False) -> Any:
        with self._lock:
            item = self._items.pop(key, None) if pop else self._items.get(key)
            if item is None:
                return None
            if item[0] <= self._clock():
                self._items.pop(key, None)
                return None
            return item[1]

    def drop(self, key: str) -> Any:
        return self.get(key, pop=True)


class SignIn:
    """Starts and finishes sign-ins and keeps the sessions they make."""

    def __init__(self, config: Config, provider: Provider | None = None,
                 fetch: Callable[..., Any] = fetch_json, clock: Callable[[], float] = time.time) -> None:
        self.config = config
        self.provider = provider or Provider(config.oidc_issuer, config.oidc_discovery_url, fetch, clock)
        self._fetch = fetch
        self._clock = clock
        self._pending = Expiring(MAX_PENDING, clock)
        self._sessions = Expiring(MAX_SESSIONS, clock)
        self.redirect_uri = config.public_url + "/oidc/callback"
        self.secure = urllib.parse.urlsplit(config.public_url).scheme == "https"

    def start(self, again: bool = False) -> tuple[str, str]:
        """(state, the provider's sign-in address) for a new sign-in."""
        endpoints = self.provider.endpoints()
        nonce, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
        state = self._pending.add(Pending(nonce, verifier, self._clock(), again), self._clock() + LOGIN_TTL)
        query = urllib.parse.urlencode({
            "response_type": "code",
            "client_id": self.config.oidc_client_id,
            "redirect_uri": self.redirect_uri,
            "scope": "openid profile",
            "state": state,
            "nonce": nonce,
            "code_challenge": b64url_encode(hashlib.sha256(verifier.encode("ascii")).digest()),
            "code_challenge_method": "S256",
        })
        joiner = "&" if urllib.parse.urlsplit(endpoints.authorize).query else "?"
        return state, endpoints.authorize + joiner + query

    def restart(self, expired: SignInExpired, state: str) -> tuple[str, str]:
        """Starts a sign-in in place of the expired one with this state. Only once in a row: a
        browser that keeps no cookies would go back and forth to the provider for ever, so the
        second time the error itself is raised."""
        pending = self._pending.get(state)
        if pending is not None and pending.again:
            raise expired
        log.info("started a sign-in again: %s", expired)
        return self.start(again=True)

    def finish(self, state: str, cookie_state: str, code: str) -> str:
        """The new session's id, once the code is exchanged and its ID token checks out."""
        # The state must come back in the browser that started the sign-in (RFC 6749 10.12).
        if (not state or not cookie_state or not state.isascii() or not cookie_state.isascii()
                or not hmac.compare_digest(state.encode(), cookie_state.encode())):
            raise SignInExpired("this sign-in was started in another browser or has expired; sign in again")
        pending = self._pending.drop(state)
        if pending is None:
            raise SignInExpired("this sign-in has expired; sign in again")
        if not code:
            raise SignInError("the sign-in provider sent no code")
        claims, id_token = self._exchange(code, pending)
        admin = bool(self.config.oidc_admin_groups) and allowed(claims, self.config.oidc_admin_groups)
        if not admin and not allowed(claims, self.config.oidc_groups):
            log.warning("sign-in refused for %s: not in %s", display_name(claims),
                        ", ".join(self.config.oidc_groups + self.config.oidc_admin_groups))
            raise SignInError("your account is not in a group allowed to see this page")
        user = display_name(claims)
        log.info("signed in: %s%s", user, " (admin)" if admin else "")
        expires = self._clock() + self.config.session_hours * 3600
        return self._sessions.add(Session(user, id_token, expires, admin, secrets.token_urlsafe(32)), expires)

    def _exchange(self, code: str, pending: Pending) -> tuple[dict[str, Any], str]:
        endpoints = self.provider.endpoints()
        form = {"grant_type": "authorization_code", "code": code, "redirect_uri": self.redirect_uri,
                "code_verifier": pending.verifier}
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        if self.config.oidc_client_secret:
            # client_secret_basic: each part form-encoded before base64 (RFC 6749 section 2.3.1).
            pair = (urllib.parse.quote_plus(self.config.oidc_client_id) + ":"
                    + urllib.parse.quote_plus(self.config.oidc_client_secret))
            headers["Authorization"] = "Basic " + base64.b64encode(pair.encode()).decode("ascii")
        else:
            form["client_id"] = self.config.oidc_client_id
        try:
            answer = self._fetch(endpoints.token, urllib.parse.urlencode(form).encode(), headers)
        except ProviderRefused as e:
            answer = e.doc  # a refused code comes back as 400 with {"error": ...}
        except FETCH_ERRORS as e:
            log.error("could not exchange the sign-in code at %s: %s", endpoints.token, e)
            raise SignInError("the sign-in provider could not be reached") from None
        token = answer.get("id_token") if isinstance(answer, dict) else None
        if not isinstance(token, str):
            error = answer.get("error") if isinstance(answer, dict) else None
            log.warning("the provider refused the sign-in code: %s", error)
            raise SignInError("the sign-in provider refused the sign-in")
        return check_id_token(token, self.provider, self.config.oidc_client_id, pending.nonce, self._clock()), token

    def session(self, sid: str | None) -> Session | None:
        return self._sessions.get(sid) if sid else None

    def sign_out(self, sid: str | None) -> str:
        """Ends the session and gives the address to send the browser to next."""
        session = self._sessions.drop(sid) if sid else None
        home = self.config.public_url + "/"
        try:
            end = self.provider.endpoints().end_session
        except SignInError:
            end = None
        if session is None or end is None:
            return home
        query = urllib.parse.urlencode({"id_token_hint": session.id_token, "post_logout_redirect_uri": home,
                                        "client_id": self.config.oidc_client_id})
        return end + ("&" if urllib.parse.urlsplit(end).query else "?") + query
