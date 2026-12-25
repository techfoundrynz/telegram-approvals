"""Bounded HTTP with no redirects, proxy inheritance, or response-body logging."""
import http.client
import http.cookiejar
import json
import time
import urllib.error
import urllib.request


class RemoteError(Exception):
    def __init__(self, status=0):
        self.status = status
        super().__init__("remote request failed")


class ProtocolError(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class HTTP:
    def __init__(self, base, headers=None, timeout=15):
        self.base = base.rstrip("/")
        self.headers = headers or {}
        self.timeout = timeout
        self.cookies = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), NoRedirect(),
            urllib.request.HTTPCookieProcessor(self.cookies))

    def clear_cookies(self):
        self.cookies.clear()

    def request(self, method, path, payload=None, timeout=None):
        if not path.startswith("/") or path.startswith("//"):
            raise ProtocolError("invalid relative path")
        data = None if payload is None else json.dumps(payload).encode()
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={**self.headers, "Content-Type": "application/json"})
        try:
            with self.opener.open(req, timeout=timeout or self.timeout) as response:
                raw = response.read(2_000_001)
                if len(raw) > 2_000_000:
                    raise ProtocolError("response too large")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as error:
            status = error.code
            error.close()
            raise RemoteError(status) from None
        except (urllib.error.URLError, http.client.HTTPException, OSError):
            raise RemoteError() from None
        except (ValueError, UnicodeError):
            raise ProtocolError("invalid JSON") from None


def retry_read(operation, sleep=time.sleep):
    """Only callers with safe, read-only operations may use this helper."""
    for attempt in range(3):
        try:
            return operation()
        except RemoteError as error:
            if error.status not in (0, 408, 429) and error.status < 500:
                raise
            if attempt == 2:
                raise
            sleep(0.25 * 2 ** attempt)
