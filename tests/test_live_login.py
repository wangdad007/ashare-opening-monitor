"""Local HTTP integration tests. No outbound requests or credentials."""
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
import secrets
import subprocess
from threading import Thread
from unittest.mock import patch
from urllib.parse import urlencode

import pytest

from ashare_monitor.web import make_server


@pytest.fixture
def live(tmp_path):
    token = secrets.token_urlsafe()
    with make_server(tmp_path, 0, access_token=token, trusted_proxy=True) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .01})
        thread.start()

        def request(path="/live", method="GET", form=None, **headers):
            with closing(HTTPConnection("localhost", server.server_port, timeout=3)) as conn:
                body = None
                if form is not None:
                    body = urlencode(form)
                    headers["Content-Type"] = "application/x-www-form-urlencoded"
                    method = "POST"
                conn.request(method, path, body, headers)
                response = conn.getresponse()
                body = response.readline() if response.getheader("Content-Type", "").startswith("text/event-stream") else response.read()
                return response.status, response.headers, body.decode()

        try:
            yield server, request
        finally:
            server.shutdown()
            thread.join()


def test_navigation_and_isolation(live):
    server, get = live
    for path in ["/", "/live"]:
        status, headers, _ = get(path, Accept="text/html, */*")
        assert status == 303 and headers["Location"] == "/live/login?next=/live"
        assert headers["Cache-Control"] == "no-store" and "WWW-Authenticate" not in headers
    for path in ["/live", "/live.js", "/live.css", "/api/live-board", "/api/live-board/stream", "/api/stock-chart"]:
        assert get(path)[0] == 401
    assert get("/api/live-board", Accept="text/html")[0] == 401
    auth = {"X-Access-Token": server.access_token}
    assert get("/api/dashboard", **auth)[0] == get("/index.html", **auth)[0] == 403
    assert 'id="legacy" hidden' in get(**auth)[2]
    assert 'id="logout" hidden' in get(**auth)[2]
    assert get("/live", "HEAD", **auth)[::2] == (200, "")
    for method in ["POST", "DELETE", "PUT", "PATCH", "OPTIONS"]:
        assert get("/api/live-board", method, **auth)[0] == 405
    server.trusted_proxy = False
    assert get(Accept="text/html")[0] == 303
    assert 'id="legacy" hidden' not in get(**auth)[2]
    server.access_token = ""
    assert get()[0] == get("/")[0] == 200
    assert get("/live/login", form={})[0] == 405


def test_session_and_logout(live, tmp_path):
    server, get = live
    token = server.access_token
    before = list(tmp_path.rglob("*"))
    status, policy, page = get("/live/login")
    assert policy["Referrer-Policy"] == "same-origin"
    assert status == 200 and 'autocomplete="current-password"' in page and 'checked' in page
    headers = {"X-Forwarded-Proto": "https", "Origin": f"https://localhost:{server.server_port}"}
    for path in ["/live/login", "/live/logout"]:
        assert get(path, form={}, Origin="null")[0] == 403
        assert get(path, form={}, Origin="https://other.invalid")[0] == 403
    for target in ["//other.invalid", "https://other.invalid", "/live/../", "/live", "/live%0a"]:
        status, h, _ = get("/live/login", form=dict(passcode=token, remember="on", next=target), **headers)
        assert status == 303 and h["Location"] == "/live"
        raw = h["Set-Cookie"]
        assert token not in raw
        assert all(v in raw for v in ("HttpOnly", "Secure", "SameSite=Lax", "Path=/", "Max-Age=2592000"))
    cookie = raw.split(";")[0]
    for path in ["/live", "/live.css", "/live.js", "/api/live-board", "/api/live-board/stream"]:
        status, _, body = get(path, Cookie=cookie)
        assert status == 200
        if path == "/live":
            assert get(path, Cookie=cookie)[1]["Referrer-Policy"] == "same-origin"
            assert 'id="logout" hidden' not in body and token not in body
        if path.endswith("stream"):
            assert body == "event: board\n"
    assert get("/api/dashboard", Cookie=cookie)[0] == 403
    assert get(Cookie=cookie[:-1]+"x")[0] == 401
    with patch("ashare_monitor.web.time.time", return_value=10**10):
        assert get(Cookie=cookie)[0] == 401
    status, h, _ = get("/live/logout", form={}, **headers)
    assert status == 303 and h["Location"] == "/live/login"
    assert "Max-Age=0" in h["Set-Cookie"] and "Secure" in h["Set-Cookie"]
    server.access_token = secrets.token_urlsafe()
    assert get(Cookie=cookie)[0] == 401
    server.trusted_proxy = False
    status, h, _ = get("/live/login", form=dict(passcode=server.access_token), **{"X-Forwarded-Proto": "https"})
    assert status == 303 and "Secure" not in h["Set-Cookie"] and "Max-Age" not in h["Set-Cookie"]
    assert get(Cookie=h["Set-Cookie"].split(";")[0])[0] == 200
    status, h, _ = get("/live?token="+server.access_token)
    assert status == 302 and server.access_token not in h["Set-Cookie"]
    assert get(Cookie=h["Set-Cookie"].split(";")[0])[0] == 200
    assert list(tmp_path.rglob("*")) == before


@pytest.mark.parametrize("proxy", [True, False])
def test_login_throttle(live, proxy):
    server, request = live
    server.trusted_proxy = proxy
    def login(value, **headers):
        return request("/live/login", form={"passcode": value}, **headers)
    first = {"X-Real-IP": "192.0.2.1"}
    for _ in range(10):
        status, h, body = login("", **first)
        assert status == 401 and "口令错误" in body and "Set-Cookie" not in h
    status, _, body = login(server.access_token, **first)
    assert status == 429 and "尝试次数过多" in body
    assert login(server.access_token, **{"X-Forwarded-For": "192.0.2.2, 192.0.2.1"})[0] == (303 if proxy else 429)
    for key in server.failures:
        server.failures[key] = (0, 10)
    assert login(server.access_token, **first)[0] == 303


def test_after_midnight_latest_day_chart_backfill(tmp_path):
    from datetime import date, timedelta
    import json
    from ashare_monitor.web import Dashboard, selected_day
    yesterday = (date.fromisoformat(selected_day(None)) - timedelta(days=1)).isoformat()
    folder = tmp_path / "reports" / "golden_windows" / yesterday
    folder.mkdir(parents=True)
    tick = dict(code="600396.XSHG", price=10.13, pre_close=9.21, open_price=9.30, high=10.13, low=9.28,
                tick_time=yesterday + "T15:00:02+08:00", volume=200)
    (folder / "live_board.json").write_text(json.dumps(dict(day=yesterday, mode="live", stocks=[tick])), encoding="utf-8")
    with (
        patch("ashare_monitor.web._fetch_kline", return_value=dict(bars=[dict(date="2026-12-11", open=9, high=9.5, low=8.9, close=9.21, volume=100)])) as k,
        patch("ashare_monitor.web._fetch_minute", return_value=dict(day=yesterday, pre_close=9.21, points=[dict(t="09:30", price=9.30), dict(t="15:00", price=10.13)])) as m,
    ):
        chart = Dashboard(tmp_path).stock_chart("600396.XSHG", yesterday, True)
        assert chart["kline"]["source"] == "公开参照日K（腾讯）"
        assert len(chart["kline"]["bars"]) == 2
        assert len(chart["minute"]["points"]) == 2
        assert k.call_count >= 1 and m.call_count >= 1


def test_zoom_and_auto_selection():
    js = Path(__file__).parents[1]/"ashare_monitor/web_static/live.js"
    subprocess.run(["node", "--check", js], check=True)
    setup = """
const assert=require('node:assert/strict'),nodes={},calls=[];
const window={addEventListener(){}},localStorage={getItem(){},setItem(){}};
const setInterval=()=>{},ResizeObserver=class{observe(){}};
const document={documentElement:{classList:{toggle(){}}},querySelectorAll:()=>[],addEventListener(){},
 getElementById:id=>nodes[id]??={children:[],value:'',clientWidth:400,clientHeight:200,classList:{toggle(){}}}};
const fetch=url=>{calls.push(url);return new Promise(()=>{})};
"""
    checks = """
data={day:today()};board={stocks:[{code:'600000.XSHG',name:'样例'}]};
classic();classic();
assert.equal(calls.length,1);assert.match(calls[0],/ref=1/);
const points=Array.from({length:60},(_,i)=>({t:String(i+10)}));
let w=chartWindow('test',points,10);
w.zoom(.5);w=chartWindow('test',points,10);
assert.equal(w.start,30);
points.push({t:'70'});
w=chartWindow('test',points,10);assert.equal(w.start,31);
w.move(30,5);points.shift();w=chartWindow('test',points,10);
assert.equal(w.start,4);w.zoom(.01,0);
assert.equal(chartWindow('test',points,10).count,10);
board.stocks=[{code:'600001.XSHG',name:'样例二'}];classic();
assert.equal(zooms.size,0);assert.equal(calls.length,2);assert.match(calls[1],/ref=1/);
"""
    subprocess.run(["node"], input=setup+js.read_text().rstrip().removesuffix("refresh();")+checks,
                   text=True, check=True, timeout=10)
