"""Rate-limited, authenticated HTTP client for the Friedberg portal.

Auth is a UIT token in the FgpFrames.aspx query string: fetching that page
exchanges the token for an .ASPXAUTH cookie. Without .ASPXAUTH the image
endpoint answers HTTP 200 with the terms-of-use page instead of a JPEG, so
`is_html` below is the check that matters, not the status code.
"""

import http.cookiejar
import json
import threading
import time
import urllib.error
import urllib.request

from . import config


class AuthError(RuntimeError):
    pass


class WithheldError(RuntimeError):
    """The server served the terms-of-use page for an image that a valid
    session still cannot see. Not retryable, and not an auth failure."""


class RateLimiter:
    def __init__(self, per_second):
        self._min_gap = 1.0 / per_second if per_second > 0 else 0.0
        self._lock = threading.Lock()
        self._next = 0.0

    def wait(self):
        if not self._min_gap:
            return
        with self._lock:
            now = time.monotonic()
            due = max(now, self._next)
            self._next = due + self._min_gap
        gap = due - time.monotonic()
        if gap > 0:
            time.sleep(gap)


class Client:
    def __init__(self, site="genizah", uit=None, rate=config.DEFAULT_RATE,
                 retries=config.DEFAULT_RETRIES, verbose=False):
        self.site = config.SITES[site]
        self.host = self.site["host"]
        self.uit = uit
        self.retries = retries
        self.verbose = verbose
        self.limiter = RateLimiter(rate)
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar))
        self._auth_lock = threading.Lock()
        self._authed = False
        self.stats = {"requests": 0, "retries": 0, "reauth": 0}

    # ---- auth -----------------------------------------------------------

    def _base_headers(self):
        return {"User-Agent": config.UA, "Referer": f"https://{self.host}/"}

    def authenticate(self, force=False):
        with self._auth_lock:
            if self._authed and not force:
                return
            url = f"https://{self.host}{config.FRAMES}"
            if self.uit:
                url += f"&UIT={self.uit}"
            req = urllib.request.Request(url, headers=self._base_headers())
            with self.opener.open(req, timeout=config.DEFAULT_TIMEOUT) as r:
                r.read()
            names = {c.name for c in self.jar}
            if self.uit and ".ASPXAUTH" not in names:
                raise AuthError(
                    "UIT did not yield an .ASPXAUTH cookie — the token has "
                    "probably expired. Open the site in a browser, copy the "
                    "fresh UIT from the URL and pass it with --uit.")
            self._authed = True
            self.stats["reauth"] += 1
            if self.verbose:
                print(f"[auth] cookies: {sorted(names)}")

    @property
    def authenticated(self):
        return ".ASPXAUTH" in {c.name for c in self.jar}

    # ---- raw calls ------------------------------------------------------

    def call(self, method, payload=None, timeout=config.DEFAULT_TIMEOUT,
             retries=None):
        """POST a WCF JSON method and return the unwrapped `d` value.

        `retries` overrides the client default. Optional enrichment calls pass
        1: some methods answer HTTP 500 for a whole site (GetAlmaIdByInventoryId
        does on the Nachum site), and retrying those costs ~15 s of backoff per
        item for a value that is never going to arrive.
        """
        if not self._authed:
            self.authenticate()
        url = f"https://{self.host}{config.SVC}/{method}"
        body = json.dumps(payload or {}).encode()
        headers = self._base_headers()
        headers.update({"Content-Type": "application/json",
                        "Origin": f"https://{self.host}"})
        tries = self.retries if retries is None else max(1, retries)
        last = None
        for attempt in range(tries):
            self.limiter.wait()
            try:
                req = urllib.request.Request(url, data=body, headers=headers)
                with self.opener.open(req, timeout=timeout) as r:
                    raw = r.read().decode("utf-8-sig")
                self.stats["requests"] += 1
                return json.loads(raw).get("d")
            except Exception as exc:                      # noqa: BLE001
                last = exc
                self.stats["retries"] += 1
                if attempt == tries - 1:
                    break
                time.sleep(min(2 ** attempt, 30))
        raise RuntimeError(f"{method} failed after {tries} tries: {last}")

    def download(self, url, timeout=config.IMAGE_TIMEOUT):
        """Fetch a binary. Returns (bytes, content_type).

        HTML back from the image endpoint means one of two things, and they
        need opposite handling: the session lapsed (re-authenticate and retry),
        or this particular image is withheld from this account (give up now —
        retrying costs the whole backoff ladder for an answer that will not
        change). Distinguished by whether a forced re-auth makes it work.
        """
        if not self._authed:
            self.authenticate()
        last = None
        reauthed = False
        for attempt in range(self.retries):
            self.limiter.wait()
            try:
                req = urllib.request.Request(url, headers=self._base_headers())
                with self.opener.open(req, timeout=timeout) as r:
                    data = r.read()
                    ctype = r.headers.get("Content-Type", "")
                self.stats["requests"] += 1
                if is_html(data, ctype):
                    if reauthed:
                        raise WithheldError("terms-of-use page returned for a "
                                            "freshly authenticated session")
                    self.authenticate(force=True)
                    reauthed = True
                    raise RuntimeError("got HTML, not an image; re-authenticated")
                return data, ctype
            except WithheldError:
                raise
            except Exception as exc:                      # noqa: BLE001
                last = exc
                self.stats["retries"] += 1
                if attempt == self.retries - 1:
                    break
                time.sleep(min(2 ** attempt, 30))
        raise RuntimeError(f"download failed after {self.retries} tries: {last}")

    # ---- domain helpers -------------------------------------------------

    def image_url(self, guid, func_type="None"):
        return (f"https://{self.host}{config.FILEBYID}?id={guid}"
                f"&funcType={func_type}&mainSiteType={self.site['main_site_type']}")


def is_html(data, ctype=""):
    if "html" in (ctype or "").lower():
        return True
    head = data[:512].lstrip()
    return head[:1] == b"<" or head[:3] == b"\xef\xbb\xbf" and b"<" in head[:16]
