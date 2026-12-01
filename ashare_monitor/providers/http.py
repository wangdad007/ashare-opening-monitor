import json
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit
from ..common import DataError, canonical


class JsonClient:
    def __init__(self, interval=1, timeout=20):
        self.interval = max(float(interval), 0.1)
        self.timeout = timeout
        self.last = 0.0

    def request(self, url, body=None, token=None):
        parts = urlsplit(url)
        if parts.username or parts.password or parts.query or parts.fragment:
            raise DataError("API 地址不可在 URL 中携带凭据、查询或片段")
        if parts.scheme != "https" and not (parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1", "::1")):
            raise DataError("非本机 API 必须使用 HTTPS")
        headers = {"Accept": "application/json", "User-Agent": "MarketResearchClient/1.0"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if token:
            headers["Authorization"] = "Bearer " + token
        # No retries on 401/403/429. Never print response bodies (which may echo credentials).
        for attempt in range(2):
            wait = self.interval - (time.monotonic() - self.last)
            if wait > 0:
                time.sleep(wait)
            self.last = time.monotonic()
            req = urllib.request.Request(url, canonical(body).encode() if body is not None else None, headers)
            try:
                # Disallow redirects so a Bearer token cannot travel to another host.
                opener = urllib.request.build_opener(NoRedirect())
                with opener.open(req, timeout=self.timeout) as response:
                    raw = response.read(64 * 1024 * 1024 + 1)
                if len(raw) > 64 * 1024 * 1024:
                    raise DataError("API 响应超过 64MB 限制")
                return json.loads(raw, parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
            except urllib.error.HTTPError as exc:
                if exc.code in (500, 502, 503, 504) and attempt == 0:
                    time.sleep(1)
                    continue
                raise DataError("API HTTP " + str(exc.code) + "；请检查权限、限频或服务状态") from None
            except (urllib.error.URLError, TimeoutError, OSError):
                if attempt == 0:
                    time.sleep(1)
                    continue
                raise DataError("API 网络超时或连接失败") from None
            except (ValueError, TypeError):
                raise DataError("API 未返回有效 JSON") from None


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None
