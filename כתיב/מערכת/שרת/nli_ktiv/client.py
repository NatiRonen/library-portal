"""Rate-limited HTTP client with retries. Standard library only, no pip installs."""

import gzip
import http.client
import json
import random
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import config


class RateLimiter:
    """Process-wide token bucket, so N worker threads share one request budget."""

    def __init__(self, rate_per_sec):
        self.min_interval = 1.0 / rate_per_sec if rate_per_sec > 0 else 0.0
        self._lock = threading.Lock()
        self._next = 0.0

    def wait(self):
        if not self.min_interval:
            return
        with self._lock:
            now = time.monotonic()
            slot = max(now, self._next)
            self._next = slot + self.min_interval
        delay = slot - time.monotonic()
        if delay > 0:
            time.sleep(delay)


# Rosetta answers "this image is not available to you" with a 5xx and an XML
# body, not with a 4xx. Treating those as transient is what turned a handful
# of broken manuscripts into a dead run: each one was retried five times,
# every retry fed the failure streak, the breaker read the streak as "the
# server is down" and went to sleep, the build gave up, and the next round
# started at the same item in the same biggest-first order and did it again.
# Three rounds in a row produced zero pages in twenty minutes each.
#
# The marker is the body. A real outage returns Cloudflare's or Rosetta's
# generic error page; this returns a specific complaint about the item.
# Match the machine-readable part, not the prose. Rosetta sends at least two
# wordings behind the same refusal -- "image allow DPI validation error" and
# "Error, no permissions, please contact administrator" -- and a marker built
# from one of them silently fails on the other, which is exactly what happened
# on the first attempt at this fix.
PERMANENT_BODY_MARKERS = (
    "<parameter>unauthorized</parameter>",  # not ours to fetch, at any size
    "does not exist in our database",       # the catalogue points at nothing
)


def _is_item_refusal(detail):
    """A 5xx that is really about this one item, not about the server."""
    return any(m in detail for m in PERMANENT_BODY_MARKERS)


# Prefix of the Permanent raised when an image request returns something that
# is not an image (see Client.download).
NOT_AN_IMAGE = "not an image"


def _is_challenge(headers):
    """Cloudflare is answering with a bot check instead of the resource."""
    return (headers.get("cf-mitigated") or "").lower() == "challenge"


# Cloudflare's firewall block ("Attention Required! | Cloudflare" / "you have
# been blocked") is a 403 with no cf-mitigated header and a gzipped HTML body.
# Read as a plain 403 it was a Permanent, and on 2026-11-26 --salvage turned
# 2,296 blocked pages into "missing" notice pages inside 46 PDFs recorded as
# built -- which are then never fetched again. It is a block on this client,
# not an answer about the page, so it must travel as Blocked.
CF_BLOCK_MARKERS = (
    b"Attention Required! | Cloudflare",
    b"you have been blocked",
    b'id="cf-error-details"',
)


def _body_text(body, headers):
    """The response body, un-gzipped when the server compressed it."""
    if body[:2] == b"\x1f\x8b" or (headers.get("Content-Encoding") or "") == "gzip":
        try:
            return gzip.decompress(body)
        except Exception:  # noqa: BLE001 - truncated or not really gzip
            return body
    return body


def _is_cf_block(status, headers, body):
    """Cloudflare's firewall is refusing this client outright."""
    if status != 403:
        return False
    if (headers.get("cf-mitigated") or "").strip():
        return True
    text = _body_text(body or b"", headers)
    return any(m in text for m in CF_BLOCK_MARKERS)


class Transient(Exception):
    """Retryable failure (5xx, 429, timeout, connection reset)."""


class Blocked(Transient):
    """Cloudflare has put this client behind a challenge.

    Unlike ordinary 429 shaping, retrying does not get through: on 2026-11-15
    every request got `cf-mitigated: challenge` for over an hour, mixed with
    `500 unauthorized` bodies that look like item refusals. Those refusals
    reset the failure streak, the breaker never tripped, and the build burned
    through 47,000 manuscripts in a few hours without fetching a single page.
    """


class Stalled(Exception):
    """The breaker has given up: this process is not going to recover.

    Deliberately not a Transient -- nothing should retry it. It travels up
    out of the worker pool so the build exits and the bulk loop starts a new
    process, which is the thing that has actually fixed this every time.
    """


class Permanent(Exception):
    """Non-retryable failure (404, 403, malformed payload)."""


class Client:
    # --- circuit breaker -----------------------------------------------------
    # When the origin goes down, per-request retries are the wrong tool: every
    # page burns its full ladder (1+2+4+8+16 s) and then the next page does the
    # same. Measured against a real outage, that works out to roughly 8 seconds
    # per manuscript across four workers — and with 411,700 still queued, a
    # round would grind for ~886 hours without ever reaching the check at the
    # end of it. The job looks alive the whole time and achieves nothing.
    #
    # So failures are also counted globally. Once enough land back to back, the
    # workers stop trying for a while instead of hammering a server that is
    # already in trouble; one success anywhere resets the count, so recovery is
    # automatic and needs nobody watching.
    BREAKER_AFTER = 25
    BREAKER_SLEEPS = (60, 300, 900)     # escalating, then held at the last
    # ...and then give up, rather than hold at 900s for ever. Three outages
    # here ended the same way: the network or the origin came back, this
    # process did not, and it sat in fifteen-minute naps for ten, six and
    # eleven hours while a plain `curl` from the same machine got HTTP 200.
    # Whatever the cause -- stale resolver state, a poisoned connection pool,
    # a half-open socket -- a fresh process has recovered instantly every
    # time. So after this many consecutive long naps the fetcher raises, the
    # build exits, and the surrounding loop starts a new one on its next
    # round. A ten-hour stall becomes a forty-five minute one.
    BREAKER_GIVE_UP_AFTER = 3
    # Cloudflare challenges in a row, with no success between, before the
    # breaker trips on them alone.
    CHALLENGES_TO_TRIP = 3

    def __init__(self, rate=config.DEFAULT_RATE, timeout=config.DEFAULT_TIMEOUT,
                 retries=config.DEFAULT_RETRIES, verbose=False):
        self.limiter = RateLimiter(rate)
        self.timeout = timeout
        self.retries = retries
        self.verbose = verbose
        self._fail_streak = 0
        self._breaker_trips = 0
        self._challenges = 0
        self._breaker_lock = threading.Lock()
        # A cookie jar matters: Cloudflare hands out _cfuvid / BIGipServer
        # cookies and reusing them keeps us on the same happy path.
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(),
            urllib.request.HTTPRedirectHandler(),
        )
        # urllib opens a fresh TCP+TLS connection per request. Measured against
        # the IIIF image endpoint at 4 concurrent workers: 7.08 req/s without
        # connection reuse, 9.79 req/s with it. Over ~13M page images that 38%
        # is worth a dedicated keep-alive path — used by download() only, so
        # the cookie/redirect handling above still covers the metadata calls.
        self._conns = threading.local()

    def _headers(self, extra=None):
        h = {
            "User-Agent": config.USER_AGENT,
            "Referer": config.REFERER,
            "Accept-Encoding": "gzip",
            "Accept-Language": "he,en;q=0.8",
        }
        if extra:
            h.update(extra)
        return h

    def _once(self, url, data=None, headers=None):
        self.limiter.wait()
        req = urllib.request.Request(url, data=data, headers=self._headers(headers),
                                     method="POST" if data else "GET")
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                body = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
                return body
        except urllib.error.HTTPError as e:
            code = e.code
            raw, detail = b"", ""
            try:
                raw = e.read()
                detail = _body_text(raw, e.headers or {})[:200].decode("utf-8", "replace")
            except Exception:
                pass
            if _is_challenge(e.headers or {}):
                raise Blocked(f"HTTP {code} Cloudflare challenge") from e
            if _is_cf_block(code, e.headers or {}, raw):
                raise Blocked(f"HTTP {code} Cloudflare block") from e
            if code in (408, 429, 500, 502, 503, 504, 520, 521, 522, 524):
                if _is_item_refusal(detail):
                    raise Permanent(f"HTTP {code} {detail}") from e
                raise Transient(f"HTTP {code} {detail}") from e
            raise Permanent(f"HTTP {code} {detail}") from e
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            raise Transient(f"{type(e).__name__}: {e}") from e

    # --- keep-alive GET path (images) --------------------------------------

    RETRY_CODES = (408, 429, 500, 502, 503, 504, 520, 521, 522, 524)

    def _conn_for(self, host, timeout=None):
        """A per-thread connection, recycled before it can go stale.

        A keep-alive socket the server has quietly dropped does not raise —
        the request goes out and no answer ever comes back, so the caller
        blocks until the socket timeout. Sampling a stalled harvest found 98.8%
        of its time parked in `poll` on exactly that. Retiring a connection
        after a bounded number of requests, and whenever it has been idle long
        enough for the far end to have given up on it, keeps that off the
        critical path.
        """
        pool = getattr(self._conns, "pool", None)
        if pool is None:
            pool = self._conns.pool = {}
        entry = pool.get(host)
        now = time.monotonic()
        if entry is not None:
            conn, count, last = entry
            if (count >= config.KEEPALIVE_MAX_REQUESTS
                    or now - last > config.KEEPALIVE_MAX_IDLE):
                try:
                    conn.close()
                except Exception:  # noqa: BLE001 - closing a spent socket
                    pass
                entry = None
        if entry is None:
            entry = (http.client.HTTPSConnection(
                host, timeout=timeout or self.timeout), 0, now)
        conn, count, _ = entry
        pool[host] = (conn, count + 1, now)
        return conn

    def _drop_conn(self, host):
        pool = getattr(self._conns, "pool", None) or {}
        entry = pool.pop(host, None)
        if entry is not None:
            try:
                entry[0].close()
            except Exception:  # noqa: BLE001 - a dead socket is why we're here
                pass

    def _once_keepalive(self, url, headers=None, timeout=None):
        """GET over a per-thread reused connection. Raises Transient/Permanent
        like _once does, so fetch()'s backoff covers it unchanged."""
        parts = urllib.parse.urlsplit(url)
        if parts.scheme != "https":
            raise Permanent(f"keep-alive path is https-only: {url[:120]}")
        host = parts.netloc
        path = parts.path + (f"?{parts.query}" if parts.query else "")
        self.limiter.wait()
        conn = self._conn_for(host, timeout)
        try:
            conn.request("GET", path, headers=self._headers(headers))
            resp = conn.getresponse()
            body = resp.read()          # must drain before the next request
            status = resp.status
            if resp.headers.get("Connection", "").lower() == "close":
                self._drop_conn(host)
        except Exception as e:  # noqa: BLE001 - socket died, retry on a new one
            self._drop_conn(host)
            raise Transient(f"{type(e).__name__}: {e}") from e

        if status == 200:
            if resp.headers.get("Content-Encoding") == "gzip":
                body = gzip.decompress(body)
            return body
        # Error bodies come gzipped too; read raw, "unauthorized" went unseen,
        # the refusal was retried as Transient and fed the breaker.
        detail = _body_text(body, resp.headers)[:200].decode("utf-8", "replace")
        if status in (301, 302, 303, 307, 308):
            # Rare here; hand it to the urllib path, which follows redirects.
            self._drop_conn(host)
            return self._once(url, headers=headers)
        if _is_challenge(resp.headers):
            raise Blocked(f"HTTP {status} Cloudflare challenge")
        if _is_cf_block(status, resp.headers, body):
            raise Blocked(f"HTTP {status} Cloudflare block")
        if status in self.RETRY_CODES:
            if _is_item_refusal(detail):
                raise Permanent(f"HTTP {status} {detail}")
            raise Transient(f"HTTP {status} {detail}")
        raise Permanent(f"HTTP {status} {detail}")

    def _breaker_wait(self):
        """Hold off if the last many requests all failed. Returns seconds slept."""
        with self._breaker_lock:
            if self._fail_streak < self.BREAKER_AFTER:
                return 0
            tier = min(self._breaker_trips, len(self.BREAKER_SLEEPS) - 1)
            nap = self.BREAKER_SLEEPS[tier]
            self._breaker_trips += 1
            longest = len(self.BREAKER_SLEEPS) - 1
            # Count only the naps at the longest tier: the short ones are
            # ordinary backoff and recover on their own all the time.
            held = self._breaker_trips - longest
            give_up = tier == longest and held > self.BREAKER_GIVE_UP_AFTER
        if give_up:
            raise Stalled(
                f"{self._fail_streak} consecutive failures and "
                f"{held} naps of {nap}s with no success — giving up so a "
                "fresh process can take over")
        if self.verbose:
            print(f"    !! {self._fail_streak} failures in a row — pausing "
                  f"{nap}s before trying again", flush=True)
        time.sleep(nap)
        return nap

    def _record(self, ok):
        with self._breaker_lock:
            if ok:
                self._fail_streak = 0
                self._breaker_trips = 0
                self._challenges = 0
            else:
                self._fail_streak += 1

    def fetch(self, url, data=None, headers=None, keepalive=False,
              timeout=None):
        """GET/POST with exponential backoff on transient errors."""
        self._breaker_wait()
        last = None
        for attempt in range(self.retries):
            try:
                if keepalive and data is None:
                    body = self._once_keepalive(url, headers=headers,
                                                timeout=timeout)
                else:
                    body = self._once(url, data=data, headers=headers)
                self._record(True)
                return body
            except Blocked as e:
                # Retrying a challenge only prolongs it, so it is never
                # retried here. But one challenge is not a block: tripping the
                # breaker on the first one turned a passing hiccup into a
                # 45-minute nap every round for two days (2026-11-17..19).
                # Only a run of them with no success in between stops every
                # worker.
                with self._breaker_lock:
                    self._challenges += 1
                    if self._challenges >= self.CHALLENGES_TO_TRIP:
                        self._fail_streak = max(self._fail_streak + 1,
                                                self.BREAKER_AFTER)
                    else:
                        self._fail_streak += 1
                if self.verbose:
                    print(f"    blocked ({e}) {url[:90]}", flush=True)
                raise
            except Transient as e:
                last = e
                # 1s, 2s, 4s, 8s, 16s plus jitter
                backoff = (2 ** attempt) + random.uniform(0, 0.75)
                if self.verbose:
                    print(f"    retry {attempt + 1}/{self.retries} in {backoff:.1f}s "
                          f"({e}) {url[:90]}")
                time.sleep(backoff)
            except Permanent:
                # A 404 is the catalogue being wrong, not the server being
                # down, so it must not count towards the breaker -- but it is
                # no proof the server is healthy either. Resetting the streak
                # here is what let a Cloudflare block (challenges mixed with
                # "unauthorized" bodies) run for hours without tripping it.
                raise
        self._record(False)
        raise Transient(f"gave up after {self.retries} attempts: {last}")

    def json(self, url, payload=None, headers=None):
        data = None
        h = dict(headers or {})
        if payload is not None:
            data = json.dumps(payload).encode()
            h["Content-Type"] = "application/json"
            h["Origin"] = config.ORIGIN
        raw = self.fetch(url, data=data, headers=h)
        try:
            return json.loads(raw)
        except json.JSONDecodeError as e:
            raise Permanent(f"bad JSON ({e}) from {url[:120]}") from e

    def download(self, url, dest, headers=None):
        """Fetch to a temp file then rename, so a partial file is never mistaken
        for a finished one on resume. Returns bytes written."""
        raw = self.fetch(url, headers=headers, keepalive=True,
                         timeout=config.IMAGE_TIMEOUT)
        # The image server answers a corrupt master with HTTP 200 and a text
        # body ("Status: 404 ... TPTImage :: TIFF error: ..."). Saved as-is it
        # became a .jpg that every later round reused and crashed on: 437 of
        # them across 140 manuscripts by 2026-11-25.
        if dest.suffix.lower() in (".jpg", ".jpeg") and raw[:2] != b"\xff\xd8":
            snippet = raw[:160].decode("utf-8", "replace").replace("\r\n", " ")
            raise Permanent(f"{NOT_AN_IMAGE}: {snippet}")
        tmp = dest.with_suffix(dest.suffix + ".part")
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_bytes(raw)
        tmp.replace(dest)
        return len(raw)
