import base64
import gzip
import hashlib
import http.server
import threading
import urllib.parse
from typing import ClassVar

import pytest

from albumferry import pixel
from albumferry.cli import build_parser
from albumferry.photos import PixelBackend, Progress
from albumferry.pixel import (
    PixelPhotos,
    credential_email,
    decode,
    dig,
    encode,
    exchange_oauth_token,
    looks_like_credential,
    normalize_oauth_token,
    validate_scotty_token,
)


def test_protobuf_roundtrip_and_empty_submessage():
    sha = hashlib.sha1(b"hello").digest()
    raw = encode({1: {1: {1: sha}, 2: {}}})
    decoded = decode(raw)
    inner = decode(decoded[1][0])
    assert dig(raw, 1, 1, 1) == sha
    assert inner[2] == [b""]

    repeated = encode({1: ["k1", "k2"], 2: "alb_key", 7: 1700000000})
    d = decode(repeated)
    assert [x.decode() for x in d[1]] == ["k1", "k2"]
    assert d[2] == [b"alb_key"]
    assert d[7] == [1700000000]


def test_validate_scotty_token():
    good = encode({1: 2, 2: b"opaque-scotty-payload"})
    assert validate_scotty_token(good) == good

    with pytest.raises(ValueError, match="version"):
        validate_scotty_token(encode({1: 99, 2: b"abc"}))
    with pytest.raises(ValueError, match="missing payload"):
        validate_scotty_token(encode({1: 2}))
    with pytest.raises(ValueError, match="missing payload"):
        validate_scotty_token(encode({1: 2, 2: b""}))


def test_credential_helpers():
    cred = "androidId=0123456789abcdef&Email=alice%40gmail.com&Token=aas_et%2Fsecret&lang=en_US"
    assert looks_like_credential(cred)
    assert credential_email(cred) == "alice@gmail.com"
    assert not looks_like_credential("oauth2_4/0AExampleLongTokenValue12345")
    assert normalize_oauth_token("oauth_token=oauth2_4/0AExampleLongToken") == "oauth2_4/0AExampleLongToken"
    with pytest.raises(ValueError):
        normalize_oauth_token("short")


class FakeMobileGoogle(http.server.BaseHTTPRequestHandler):
    """Simulates Google Embedded Setup exchange, Android auth, Scotty upload, and Photos RPCs."""

    icloud_body = b"pixel-xl-test-photo-bytes" * 4000
    existing_hashes: ClassVar[dict[bytes, str]] = {}
    seen: ClassVar[dict] = {}
    auth_error: ClassVar[str | None] = None
    fail_first_bearer: ClassVar[bool] = False

    def do_GET(self):
        if self.path.startswith("/icloud/"):
            self.send_response(200)
            self.send_header("Content-Length", str(len(self.icloud_body)))
            self.end_headers()
            self.wfile.write(self.icloud_body)
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        data = self.rfile.read(length)

        if self.path == "/exchange":
            form = urllib.parse.parse_qs(data.decode())
            FakeMobileGoogle.seen["exchange"] = (form, dict(self.headers))
            if FakeMobileGoogle.auth_error:
                out = f"Error={FakeMobileGoogle.auth_error}\n".encode()
                self._send(403, out)
                return
            out = b"Email=alice@gmail.com\nToken=aas_et/MASTER123\n"
            self._send(200, out)
            return

        if self.path == "/auth":
            form = urllib.parse.parse_qs(data.decode())
            FakeMobileGoogle.seen["auth"] = (form, dict(self.headers))
            out = gzip.compress(b"Auth=ya29.PIXELBEARER\nExpiry=4102444800\n")
            self._send(200, out, gzipped=True)
            return

        if self.path == "/find_hash":
            sha = dig(data, 1, 1, 1)
            FakeMobileGoogle.seen["find_hash"] = (sha, dict(self.headers))
            existing = FakeMobileGoogle.existing_hashes.get(sha)
            if existing:
                resp = encode({1: {2: {2: {1: existing}}}})
            else:
                resp = encode({1: {}})
            self._send(200, gzip.compress(resp), gzipped=True)
            return

        if self.path == "/upload":
            FakeMobileGoogle.seen["upload_init"] = (decode(data), dict(self.headers))
            self.send_response(200)
            self.send_header("X-GUploader-UploadID", "UPLOAD_ID_42")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if self.path == "/commit":
            FakeMobileGoogle.seen["commit"] = (data, dict(self.headers))
            resp = encode({1: {3: {1: "AF1QipMEDIAKEY1"}}})
            self._send(200, resp)
            return

        if self.path == "/create_album":
            FakeMobileGoogle.seen["create_album"] = (data, dict(self.headers))
            resp = encode({1: {1: "AF1QipALBUMKEY1"}})
            self._send(200, resp)
            return

        if self.path == "/add_to_album":
            FakeMobileGoogle.seen["add_to_album"] = (data, dict(self.headers))
            self._send(200, b"")
            return

        self.send_response(404)
        self.end_headers()

    def do_PUT(self):
        length = int(self.headers.get("Content-Length", "0"))
        data = self.rfile.read(length)
        FakeMobileGoogle.seen["upload_put"] = (self.path, data, dict(self.headers))
        scotty = encode({1: 2, 2: b"scotty-final-bytes"})
        self._send(200, scotty)

    def _send(self, code, body, *, gzipped=False):
        self.send_response(code)
        if gzipped:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture
def mobile_server(monkeypatch):
    FakeMobileGoogle.seen = {}
    FakeMobileGoogle.existing_hashes = {}
    FakeMobileGoogle.auth_error = None
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeMobileGoogle)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    monkeypatch.setattr(pixel, "EXCHANGE_URL", base + "/exchange")
    monkeypatch.setattr(pixel, "AUTH_URL", base + "/auth")
    monkeypatch.setattr(pixel, "FIND_BY_HASH", base + "/find_hash")
    monkeypatch.setattr(pixel, "UPLOAD_URL", base + "/upload")
    monkeypatch.setattr(pixel, "COMMIT", base + "/commit")
    monkeypatch.setattr(pixel, "CREATE_ALBUM", base + "/create_album")
    monkeypatch.setattr(pixel, "ADD_TO_ALBUM", base + "/add_to_album")
    yield base
    srv.shutdown()


def test_exchange_oauth_token(mobile_server):
    email, cred = exchange_oauth_token("oauth2_4/0ATestCookieValue123456", android_id="0011223344556677")
    assert email == "alice@gmail.com"
    params = urllib.parse.parse_qs(cred)
    assert params["Email"] == ["alice@gmail.com"]
    assert params["Token"] == ["aas_et/MASTER123"]
    assert params["androidId"] == ["0011223344556677"]
    assert params["app"] == ["com.google.android.apps.photos"]

    form, _ = FakeMobileGoogle.seen["exchange"]
    assert form["service"] == ["ac2dm"]
    assert form["Token"] == ["oauth2_4/0ATestCookieValue123456"]

    FakeMobileGoogle.auth_error = "BadAuthentication"
    with pytest.raises(RuntimeError, match="rejected"):
        exchange_oauth_token("oauth2_4/0ATestCookieValue123456")


def test_pixel_upload_and_album_flow(mobile_server, tmp_path):
    _, cred = exchange_oauth_token("oauth2_4/0ATestCookieValue123456", android_id="0011223344556677")
    client = PixelPhotos(cred)
    client.validate()

    f = {
        "path": "Trip/IMG_0001.HEIC",
        "url": mobile_server + "/icloud/IMG_0001.HEIC",
        "size": len(FakeMobileGoogle.icloud_body),
        "epoch": 1700000123,
    }
    media_key, skipped = client.upload_from_icloud(f)
    assert media_key == "AF1QipMEDIAKEY1"
    assert not skipped

    expected_sha = hashlib.sha1(FakeMobileGoogle.icloud_body).digest()
    expected_b64 = base64.b64encode(expected_sha).decode()

    upload_proto, upload_headers = FakeMobileGoogle.seen["upload_init"]
    assert upload_proto[7] == [len(FakeMobileGoogle.icloud_body)]
    assert upload_headers["X-Goog-Hash"] == f"sha1={expected_b64}"
    assert upload_headers["X-Upload-Content-Length"] == str(len(FakeMobileGoogle.icloud_body))

    put_path, put_data, _ = FakeMobileGoogle.seen["upload_put"]
    assert put_path == "/upload?upload_id=UPLOAD_ID_42"
    assert put_data == FakeMobileGoogle.icloud_body

    commit_bytes, commit_headers = FakeMobileGoogle.seen["commit"]
    lower_headers = {k.lower(): v for k, v in commit_headers.items()}
    assert lower_headers["x-goog-ext-173412678-bin"] == "CgcIAhClARgC"
    assert lower_headers["x-goog-ext-174067345-bin"] == "CgIIAg=="
    assert dig(commit_bytes, 1, 2) == b"IMG_0001.HEIC"
    assert dig(commit_bytes, 1, 3) == expected_sha
    assert dig(commit_bytes, 1, 4, 1) == 1700000123
    assert dig(commit_bytes, 1, 7) == 3  # Original quality
    assert dig(commit_bytes, 2, 3) == b"Pixel XL"
    assert dig(commit_bytes, 2, 4) == b"Google"
    assert dig(commit_bytes, 2, 5) == 28
    assert decode(commit_bytes)[3] == [b"\x01\x03"]

    # Backend creates album on first flush and adds to it on second flush.
    backend = PixelBackend(client)
    progress = Progress(str(tmp_path / "albums" / "tok.json"))
    assert backend.flush_batch([(f, media_key)], progress, "Summer Trip", False) == {
        "Trip/IMG_0001.HEIC": None
    }
    assert progress.album_id == "AF1QipALBUMKEY1"
    alb_bytes, _ = FakeMobileGoogle.seen["create_album"]
    assert dig(alb_bytes, 1) == b"Summer Trip"
    assert dig(alb_bytes, 4, 1, 1) == b"AF1QipMEDIAKEY1"
    assert dig(alb_bytes, 8, 3) == b"Pixel XL"

    f2 = {**f, "path": "Trip/IMG_0002.HEIC"}
    assert backend.flush_batch([(f2, "AF1QipMEDIAKEY2")], progress, "Summer Trip", False) == {
        "Trip/IMG_0002.HEIC": None
    }
    add_bytes, _ = FakeMobileGoogle.seen["add_to_album"]
    assert dig(add_bytes, 1) == b"AF1QipMEDIAKEY2"
    assert dig(add_bytes, 2) == b"AF1QipALBUMKEY1"


def test_pixel_skips_existing_hash(mobile_server):
    _, cred = exchange_oauth_token("oauth2_4/0ATestCookieValue123456", android_id="0011223344556677")
    expected_sha = hashlib.sha1(FakeMobileGoogle.icloud_body).digest()
    FakeMobileGoogle.existing_hashes[expected_sha] = "AF1QipALREADYHERE"

    client = PixelPhotos(cred)
    f = {
        "path": "Trip/IMG_0001.HEIC",
        "url": mobile_server + "/icloud/IMG_0001.HEIC",
        "size": len(FakeMobileGoogle.icloud_body),
        "epoch": 1700000123,
    }
    media_key, skipped = client.upload_from_icloud(f)
    assert media_key == "AF1QipALREADYHERE"
    assert skipped
    assert "upload_init" not in FakeMobileGoogle.seen
    assert "upload_put" not in FakeMobileGoogle.seen


def test_pixel_saver_and_quota_models(mobile_server):
    _, cred = exchange_oauth_token("oauth2_4/0ATestCookieValue123456", android_id="0011223344556677")
    saver = PixelPhotos(cred, saver=True)
    assert saver.model == "Pixel 2" and saver.quality == 1
    quota = PixelPhotos(cred, use_quota=True)
    assert quota.model == "Pixel 8" and quota.quality == 3


def test_cli_subcommands():
    p = build_parser()
    a1 = p.parse_args(["photos", "https://photos.icloud.com/shared/album/abc", "--dry-run"])
    assert a1.command == "photos" and a1.dry_run and not a1.library_api
    a2 = p.parse_args(["phone", "https://photos.icloud.com/shared/album/abc", "--no-live"])
    assert a2.command == "phone" and a2.no_live
    a3 = p.parse_args(["login", "--status"])
    assert a3.command == "login" and a3.status


def test_login_cli_lifecycle(mobile_server, tmp_path):
    from albumferry.cli import run_login

    p = build_parser()
    cred_file = str(tmp_path / "pixel.cred")

    assert run_login(p.parse_args(["login", "--status", "--cred-file", cred_file])) == 1
    assert (
        run_login(
            p.parse_args(["login", "--token", "oauth2_4/0ATestCookieValue123456", "--cred-file", cred_file])
        )
        == 0
    )
    assert run_login(p.parse_args(["login", "--status", "--cred-file", cred_file])) == 0
    assert run_login(p.parse_args(["login", "--logout", "--cred-file", cred_file])) == 0
    assert run_login(p.parse_args(["login", "--status", "--cred-file", cred_file])) == 1
