import http.server
import json
import threading
import time
from typing import ClassVar

import pytest

import albumferry.photos as album2gphotos
from albumferry.photos import Google, Progress, mime, parse_batch


def test_mime():
    assert mime("IMG_0001.HEIC") == "image/heic"
    assert mime("IMG_0002.MOV") == "video/quicktime"
    assert mime("a.jpg") == "image/jpeg"
    assert mime("noext") == "application/octet-stream"


def test_parse_batch():
    items = [({"path": "A/a.jpg"}, "t1"), ({"path": "A/b.jpg"}, "t2"), ({"path": "A/c.jpg"}, "t3")]
    res = {
        "newMediaItemResults": [
            {"uploadToken": "t2", "status": {"code": 3, "message": "bad file"}},
            {"uploadToken": "t1", "status": {"message": "Success"}},
        ]
    }
    assert parse_batch(items, res) == {
        "A/a.jpg": None,
        "A/b.jpg": "bad file",
        "A/c.jpg": "missing from Google's response",
    }


def test_progress_roundtrip(tmp_path):
    path = str(tmp_path / "albums" / "x.json")
    p = Progress(path)
    assert p.album_id is None and p.done == set()
    p.album_id, p.done = "alb", {"A/a.jpg"}
    p.save()
    q = Progress(path)
    assert q.album_id == "alb" and q.done == {"A/a.jpg"}


class Fake(http.server.BaseHTTPRequestHandler):
    """Serves an 'iCloud' file at /icloud/* and the Google Photos endpoints at /v1/*."""

    body = b"x" * 300_000
    seen: ClassVar[dict] = {}

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", str(len(self.body)))
        self.end_headers()
        self.wfile.write(self.body)

    def do_POST(self):
        data = self.rfile.read(int(self.headers["Content-Length"]))
        if self.path == "/v1/uploads":
            Fake.seen["upload"] = (data, dict(self.headers))
            out = b"UPLOADTOKEN"
        else:
            Fake.seen["batch"] = json.loads(data)
            out = json.dumps(
                {"newMediaItemResults": [{"uploadToken": "UPLOADTOKEN", "status": {"message": "Success"}}]}
            ).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


@pytest.fixture
def server(monkeypatch):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Fake)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    monkeypatch.setattr(album2gphotos, "API", base + "/v1")
    yield base
    srv.shutdown()


def signed_in():
    g = Google.__new__(Google)
    g.lock, g.access, g.expires = threading.RLock(), "ACCESS", time.time() + 3600
    return g


def test_upload_streams_and_adds(server):
    g = signed_in()
    f = {"path": "Trip/IMG_1.HEIC", "url": server + "/icloud/IMG_1.HEIC", "size": len(Fake.body)}
    token = g.upload(f)
    assert token == "UPLOADTOKEN"
    data, headers = Fake.seen["upload"]
    assert data == Fake.body
    assert headers["Authorization"] == "Bearer ACCESS"
    assert headers["X-Goog-Upload-Content-Type"] == "image/heic"
    assert headers["X-Goog-Upload-Protocol"] == "raw"

    assert g.add([(f, token)], "ALBUM") == {"Trip/IMG_1.HEIC": None}
    assert Fake.seen["batch"] == {
        "albumId": "ALBUM",
        "newMediaItems": [{"simpleMediaItem": {"uploadToken": "UPLOADTOKEN", "fileName": "IMG_1.HEIC"}}],
    }


def test_upload_rejects_wrong_size(server):
    f = {"path": "Trip/IMG_1.HEIC", "url": server + "/icloud/IMG_1.HEIC", "size": 5}
    with pytest.raises(RuntimeError, match="expected 5"):
        signed_in().upload(f)


def test_sign_in_loopback(tmp_path, monkeypatch):
    import base64
    import hashlib
    import urllib.parse
    import urllib.request

    g = Google.__new__(Google)
    g.client_id, g.client_secret, g.token_file = "CID", "SECRET", str(tmp_path / "token.json")
    sent = {}

    def browser(url):
        q = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlparse(url).query).items()}
        sent.update(q)
        cb = q["redirect_uri"] + "?" + urllib.parse.urlencode({"code": "CODE", "state": q["state"]})
        threading.Thread(target=lambda: urllib.request.urlopen(cb).read(), daemon=True).start()

    def token_request(**params):
        sent["token_params"] = params
        return {"refresh_token": "REFRESH", "access_token": "ACCESS", "expires_in": 3599}

    monkeypatch.setattr(album2gphotos.webbrowser, "open", browser)
    monkeypatch.setattr(g, "_token_request", token_request)
    g.sign_in()

    assert sent["scope"] == album2gphotos.SCOPE and sent["access_type"] == "offline"
    verifier = sent["token_params"]["code_verifier"]
    expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    assert sent["code_challenge"] == expected
    assert sent["token_params"]["code"] == "CODE"
    assert g.access == "ACCESS"
    assert json.loads((tmp_path / "token.json").read_text()) == {"refresh_token": "REFRESH"}


def test_network_down():
    import socket
    import urllib.error

    from albumferry.photos import STOP_ERRORS, network_down

    assert network_down(urllib.error.URLError(socket.gaierror(11001, "getaddrinfo failed")))
    assert network_down(ConnectionResetError())
    assert network_down(TimeoutError())
    assert not network_down(urllib.error.HTTPError("u", 403, "Forbidden", {}, None))
    assert not network_down(RuntimeError("iCloud sent 5 bytes, expected 9"))
    assert STOP_ERRORS.search("Insufficient storage") and not STOP_ERRORS.search("HTTP 403: expired")
