"""Upload to Google Photos the way the Android app does, signed in as a Pixel XL.

Google Photos stores uploads from the original Pixel and Pixel XL in Original
quality without counting them against the account's storage. This client talks
to the same private endpoints the app uses, with that device in its requests.
The protocol comes from xob0t's gotohp and gpmc projects; it is unofficial and
may stop working whenever Google changes it.

You sign in once through Google's Embedded Setup page. Its one-time
oauth_token cookie is exchanged for a long-lived Android master token, which
is stored as a credential string and turned into short-lived bearer tokens.
"""

import base64
import contextlib
import gzip
import hashlib
import os
import secrets
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

EMBEDDED_SETUP = "https://accounts.google.com/EmbeddedSetup"
EXCHANGE_URL = "https://android.clients.google.com/auth"
AUTH_URL = "https://android.googleapis.com/auth"
UPLOAD_URL = "https://photos.googleapis.com/data/upload/uploadmedia/interactive"
RPC = "https://photosdata-pa.googleapis.com/6439526531001121323/"
FIND_BY_HASH = RPC + "5084965799730810217"
COMMIT = RPC + "16538846908252377752"
CREATE_ALBUM = RPC + "8386163679468898444"
ADD_TO_ALBUM = RPC + "484917746253879292"

PACKAGE = "com.google.android.apps.photos"
PHOTOS_SIG = "24bb24c05e47e0aefa68a58a766179d9b613a600"
PLAY_SERVICES_SIG = "38918a453d07199354f8b19af05ec6562ced5788"
SERVICE = (
    "oauth2:openid https://www.googleapis.com/auth/mobileapps.native "
    "https://www.googleapis.com/auth/photos.native"
)
MODEL, MAKE, API_LEVEL, APP_VERSION = "Pixel XL", "Google", 28, 49029607
RPC_HEADERS = {
    "x-goog-ext-173412678-bin": "CgcIAhClARgC",
    "x-goog-ext-174067345-bin": "CgIIAg==",
}
ORIGINAL_QUALITY = 3
SAVER_QUALITY = 1
ALBUM_BATCH = 500  # most media keys one album call takes
RETRY_STATUS = {429, 500, 502, 503, 504}
CHUNK_SIZE = 1024 * 1024
AUTH_ERRORS = {
    "BadAuthentication": "Google rejected the sign-in token. Sign in again.",
    "NeedsBrowser": "Google requires a fresh browser sign-in. Sign in again.",
    "MissingDroidguard": "Google rejected the device verification data.",
}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never forward auth tokens to a redirect target."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_AUTH_OPENER = urllib.request.build_opener(_NoRedirect)


def user_agent(language="en_US", model=MODEL):
    return (
        f"{PACKAGE}/{APP_VERSION} (Linux; U; Android 9; {language or 'en_US'}; {model}; "
        "Build/PQ2A.190205.001; Cronet/127.0.6510.5) (gzip)"
    )


# Minimal protobuf wire codec: varints, length-delimited fields, and nested messages.
def varint(n):
    if n < 0:
        n &= (1 << 64) - 1
    out = bytearray()
    while True:
        b, n = n & 0x7F, n >> 7
        out.append(b | 0x80 if n else b)
        if not n:
            return bytes(out)


def encode(message):
    """Encode {field_number: value}. Lists repeat a field; dicts are nested messages."""
    out = bytearray()
    for num, value in message.items():
        for v in value if isinstance(value, list) else [value]:
            if isinstance(v, (bool, int)):
                out += varint(num << 3) + varint(int(v))
                continue
            if isinstance(v, dict):
                v = encode(v)
            elif isinstance(v, str):
                v = v.encode("utf-8")
            out += varint(num << 3 | 2) + varint(len(v)) + v
    return bytes(out)


def decode(data):
    """Decode one protobuf message level into {field_number: [values]}."""
    out, i = {}, 0

    def read_varint():
        nonlocal i
        n = shift = 0
        while True:
            if i >= len(data):
                raise ValueError("truncated varint")
            b = data[i]
            i += 1
            n |= (b & 0x7F) << shift
            shift += 7
            if not b & 0x80:
                return n

    while i < len(data):
        key = read_varint()
        num, wire = key >> 3, key & 7
        if wire == 0:
            v = read_varint()
        elif wire == 2:
            n = read_varint()
            v = data[i : i + n]
            if len(v) != n:
                raise ValueError("truncated protobuf")
            i += n
        elif wire == 1:
            v, i = data[i : i + 8], i + 8
            if len(v) != 8:
                raise ValueError("truncated fixed64")
        elif wire == 5:
            v, i = data[i : i + 4], i + 4
            if len(v) != 4:
                raise ValueError("truncated fixed32")
        else:
            raise ValueError(f"unsupported protobuf wire type {wire}")
        out.setdefault(num, []).append(v)
    return out


def dig(data, *path):
    """Walk field numbers through nested messages, taking the first value at each level."""
    for num in path:
        values = decode(data).get(num)
        if not values:
            return None
        data = values[0]
    return data


def validate_scotty_token(raw):
    """Verify the upload-finalize envelope has field 1 == 2 and a non-empty field 2."""
    fields = decode(raw)
    f1 = fields.get(1, [])
    f2 = fields.get(2, [])
    if len(f1) != 1 or f1[0] != 2:
        raise ValueError(f"unexpected Scotty finalize token version: {f1}")
    if len(f2) != 1 or not isinstance(f2[0], bytes) or not f2[0]:
        raise ValueError("Scotty finalize token missing payload")
    return raw


def parse_kv(body):
    out = {}
    for line in body.splitlines():
        line = line.strip()
        if "=" in line:
            k, v = line.split("=", 1)
            out[k] = v
    return out


def read_body(resp):
    body = resp.read()
    if resp.headers.get("Content-Encoding", "").lower() == "gzip" and body:
        return gzip.decompress(body)
    return body


def http_error(err):
    try:
        body = read_body(err).decode(errors="replace")
    except OSError:
        body = ""
    return f"HTTP {err.code}: {body[:300]}"


def looks_like_credential(value):
    """True if value is an androidId=...&Token=... credential string rather than an oauth_token cookie."""
    value = value.strip()
    if "=" not in value or "&" not in value:
        return False
    params = urllib.parse.parse_qs(value)
    return bool(params.get("Token") and (params.get("Email") or params.get("androidId")))


def normalize_oauth_token(value):
    value = value.strip().removeprefix("oauth_token=")
    if len(value) < 16 or len(value) > 8192 or "\r" in value or "\n" in value:
        raise ValueError("Invalid oauth_token cookie value from Google Embedded Setup.")
    return value


def credential_email(credential):
    params = urllib.parse.parse_qs(credential.strip())
    emails = params.get("Email", [])
    return emails[0] if emails else ""


def _post_auth_form(url, params, headers):
    req = urllib.request.Request(
        url,
        data=urllib.parse.urlencode(params).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded", **headers},
        method="POST",
    )
    try:
        with _AUTH_OPENER.open(req, timeout=30) as r:
            return parse_kv(read_body(r).decode(errors="replace"))
    except urllib.error.HTTPError as e:
        parsed = parse_kv(read_body(e).decode(errors="replace"))
        if parsed.get("Error"):
            return parsed
        raise RuntimeError(f"Google auth returned HTTP {e.code}") from None


def _auth_error(code):
    return RuntimeError(AUTH_ERRORS.get(code, f"Google authentication failed: {code}"))


def exchange_oauth_token(oauth_token, android_id=None):
    """Trade the one-time Embedded Setup oauth_token cookie for a stored Pixel XL credential."""
    oauth_token = normalize_oauth_token(oauth_token)
    android_id = android_id or secrets.token_hex(8)
    values = _post_auth_form(
        EXCHANGE_URL,
        {
            "accountType": "HOSTED_OR_GOOGLE",
            "Email": "oauth-token@example.com",
            "has_permission": "1",
            "add_account": "1",
            "ACCESS_TOKEN": "1",
            "Token": oauth_token,
            "service": "ac2dm",
            "source": "android",
            "androidId": android_id,
            "device_country": "us",
            "operatorCountry": "us",
            "lang": "en",
            "sdk_version": "17",
            "google_play_services_version": "240913000",
            "client_sig": PLAY_SERVICES_SIG,
            "callerSig": PLAY_SERVICES_SIG,
            "droidguard_results": "dummy123",
        },
        {"Accept-Encoding": "identity", "User-Agent": "GoogleAuth/1.4"},
    )
    if values.get("Error"):
        raise _auth_error(values["Error"])
    master_token = values.get("Token", "")
    email = values.get("Email", "").strip()
    if not master_token or not email or "@" not in email:
        raise RuntimeError("Google auth response did not include a master token and email.")
    credential = urllib.parse.urlencode(
        {
            "androidId": android_id,
            "app": PACKAGE,
            "callerPkg": PACKAGE,
            "callerSig": PHOTOS_SIG,
            "client_sig": PHOTOS_SIG,
            "device_country": "us",
            "Email": email,
            "google_play_services_version": "240913000",
            "lang": "en_US",
            "oauth2_foreground": "1",
            "operatorCountry": "us",
            "sdk_version": "33",
            "service": SERVICE,
            "source": "android",
            "Token": master_token,
        }
    )
    return email, credential


def save_credential(path, credential):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(credential.strip() + "\n")
    if os.name == "posix":
        os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def load_credential(path):
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as fh:
        value = fh.read().strip()
    return value or None


def resolve_credential(raw_input):
    """Accept either an Embedded Setup oauth_token cookie or a raw androidId=... credential."""
    value = raw_input.strip()
    if looks_like_credential(value):
        email = credential_email(value) or "unknown account"
        return email, value
    return exchange_oauth_token(value)


def sign_in_via_chrome(browser, cred_file):
    """Open Google Embedded Setup in the connected Chrome window and capture oauth_token automatically."""
    from playwright.sync_api import Error as PlaywrightError

    parsed = urllib.parse.urlparse(EMBEDDED_SETUP)
    cookie_url = f"{parsed.scheme}://{parsed.netloc}"
    context = browser.contexts[0]
    seen_tokens = {c["value"] for c in context.cookies([cookie_url]) if c.get("name") == "oauth_token"}
    page = context.new_page()
    page.goto(EMBEDDED_SETUP, wait_until="domcontentloaded")
    print(
        "Sign in to Google in the Chrome window and click 'I agree'. Waiting...",
        flush=True,
    )
    while True:
        if page.is_closed():
            raise RuntimeError("Google sign-in tab was closed before sign-in completed.")
        cookies = context.cookies([cookie_url])
        for c in cookies:
            if c.get("name") != "oauth_token":
                continue
            val = c.get("value", "")
            if not val or val in seen_tokens:
                continue
            seen_tokens.add(val)
            try:
                email, cred = exchange_oauth_token(val)
                client = PixelPhotos(cred)
                client.validate()
            except RuntimeError as e:
                print(f"Google sign-in attempt did not complete ({e}). Still waiting...", flush=True)
                continue
            save_credential(cred_file, cred)
            with contextlib.suppress(PlaywrightError):
                page.set_content(
                    "<p style='font:16px sans-serif;padding:24px'>"
                    f"Signed in to Google Photos as {email} (Pixel XL). You can close this tab."
                    "</p>"
                )
            print(f"Signed in to Google Photos as {email} (Pixel XL mode).", flush=True)
            return client
        time.sleep(1.5)


class PixelPhotos:
    """Google Photos mobile API client masquerading as an original Pixel XL."""

    def __init__(self, credential, *, saver=False, use_quota=False):
        self.credential = credential.strip()
        params = urllib.parse.parse_qs(self.credential)
        if not params.get("Token"):
            raise ValueError("Invalid Google Photos credential string (missing Token).")
        self.email = (params.get("Email") or [""])[0]
        self.language = (params.get("lang") or ["en_US"])[0] or "en_US"
        self.saver = saver
        self.use_quota = use_quota
        self.model = "Pixel 8" if use_quota else ("Pixel 2" if saver else MODEL)
        self.quality = SAVER_QUALITY if saver else ORIGINAL_QUALITY
        self.ua = user_agent(self.language, MODEL)
        self.lock = threading.RLock()
        self._access = None
        self._expires = 0

    def _device_proto(self):
        return {3: self.model, 4: MAKE, 5: API_LEVEL}

    def bearer_token(self):
        with self.lock:
            if self._access and time.time() < self._expires - 60:
                return self._access
            pairs = urllib.parse.parse_qsl(self.credential, keep_blank_values=True)
            data = {}
            for k, v in pairs:
                if k in {"it_caveat_types", "assertion_jwt", "token_binding_alias"}:
                    continue
                data[k] = v
            data["app"] = PACKAGE
            data["callerPkg"] = PACKAGE
            resp = _post_auth_form(
                AUTH_URL,
                data,
                {
                    "Accept-Encoding": "gzip",
                    "app": PACKAGE,
                    "Connection": "Keep-Alive",
                    "device": data.get("androidId", ""),
                    "User-Agent": "GoogleAuth/1.4 (Pixel XL PQ2A.190205.001); gzip",
                },
            )
            if resp.get("Error"):
                raise _auth_error(resp["Error"])
            token = resp.get("Auth", "")
            expiry = resp.get("Expiry", "")
            if not token or not expiry:
                raise RuntimeError("Google auth response missing Auth token or Expiry.")
            self._access = token
            self._expires = int(expiry)
            return self._access

    def _rpc(self, url, payload, *, extra_headers=None, retries=3):
        attempt = 0
        while True:
            headers = {
                "Accept-Encoding": "gzip",
                "Accept-Language": self.language,
                "Content-Type": "application/x-protobuf",
                "User-Agent": self.ua,
                "Authorization": "Bearer " + self.bearer_token(),
            }
            if extra_headers:
                headers.update(extra_headers)
            req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=120) as r:
                    return read_body(r), r.headers
            except urllib.error.HTTPError as e:
                if e.code == 401 and attempt == 0:
                    with self.lock:
                        self._access, self._expires = None, 0
                    attempt += 1
                    continue
                if e.code not in RETRY_STATUS or attempt >= retries:
                    raise RuntimeError(http_error(e)) from None
            except OSError:
                if attempt >= retries:
                    raise
            time.sleep(min(2**attempt, 16))
            attempt += 1

    def validate(self):
        """Confirm the credential works against Google Photos by running a harmless hash check."""
        self.bearer_token()
        media_key = self.find_by_hash(b"\x00" * 20)
        if media_key:
            raise RuntimeError("Unexpected remote match for zero validation hash.")

    def find_by_hash(self, sha1_bytes):
        """Return the existing Google Photos media key for this SHA-1, or None."""
        payload = encode({1: {1: {1: sha1_bytes}, 2: {}}})
        body, _ = self._rpc(FIND_BY_HASH, payload)
        raw = dig(body, 1, 2, 2, 1)
        return raw.decode("utf-8") if isinstance(raw, bytes) and raw else None

    def get_upload_token(self, sha1_b64, file_size):
        payload = encode({1: 2, 2: 2, 3: 1, 4: 3, 7: file_size})
        _, headers = self._rpc(
            UPLOAD_URL,
            payload,
            extra_headers={
                "X-Goog-Hash": f"sha1={sha1_b64}",
                "X-Upload-Content-Length": str(file_size),
            },
        )
        token = headers.get("X-GUploader-UploadID")
        if not token:
            raise RuntimeError("Google upload response missing X-GUploader-UploadID header.")
        return token

    def upload_stream(self, fh, size, upload_token, *, retries=3):
        url = f"{UPLOAD_URL}?upload_id={urllib.parse.quote(upload_token, safe='')}"
        attempt = 0
        while True:
            fh.seek(0)
            req = urllib.request.Request(
                url,
                data=fh,
                method="PUT",
                headers={
                    "Accept-Encoding": "gzip",
                    "Accept-Language": self.language,
                    "User-Agent": self.ua,
                    "Authorization": "Bearer " + self.bearer_token(),
                    "Content-Length": str(size),
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=300) as r:
                    return validate_scotty_token(read_body(r))
            except urllib.error.HTTPError as e:
                if e.code == 401 and attempt == 0:
                    with self.lock:
                        self._access, self._expires = None, 0
                    attempt += 1
                    continue
                if e.code not in RETRY_STATUS or attempt >= retries:
                    raise RuntimeError(http_error(e)) from None
            except OSError:
                if attempt >= retries:
                    raise
            time.sleep(min(2**attempt, 16))
            attempt += 1

    def commit_upload(self, finalize_token_raw, file_name, sha1_bytes, timestamp=None):
        ts = int(timestamp) if timestamp and int(timestamp) > 0 else int(time.time())
        payload = encode(
            {
                1: {
                    1: finalize_token_raw,
                    2: file_name,
                    3: sha1_bytes,
                    4: {1: ts, 2: 46000000},
                    7: self.quality,
                    10: 1,
                },
                2: self._device_proto(),
                3: b"\x01\x03",
            }
        )
        body, _ = self._rpc(COMMIT, payload, extra_headers=RPC_HEADERS)
        for item in decode(body).get(1, []):
            raw = dig(item, 3, 1)
            if isinstance(raw, bytes) and raw:
                return raw.decode("utf-8")
        raise RuntimeError("Upload rejected by Google Photos (empty media key).")

    def upload_file_path(self, file_path, *, file_name=None, timestamp=None, force=False):
        """Upload a local file path. Returns (media_key, skipped_existing)."""
        name = file_name or os.path.basename(file_path)
        size = os.path.getsize(file_path)
        if timestamp is None:
            timestamp = int(os.path.getmtime(file_path))
        h = hashlib.sha1()
        with open(file_path, "rb") as fh:
            while chunk := fh.read(CHUNK_SIZE):
                h.update(chunk)
        sha1_bytes = h.digest()
        if not force:
            existing = self.find_by_hash(sha1_bytes)
            if existing:
                return existing, True
        sha1_b64 = base64.b64encode(sha1_bytes).decode("ascii")
        upload_token = self.get_upload_token(sha1_b64, size)
        with open(file_path, "rb") as fh:
            finalize_token = self.upload_stream(fh, size, upload_token)
        media_key = self.commit_upload(finalize_token, name, sha1_bytes, timestamp)
        return media_key, False

    def upload_from_icloud(self, f, *, force=False):
        """Download one iCloud file to a temp file, hash-check it, upload, and delete the temp file."""
        name = os.path.basename(f["path"])
        h = hashlib.sha1()
        received = 0
        with tempfile.TemporaryFile() as tmp:
            with urllib.request.urlopen(f["url"], timeout=120) as src:
                length = int(src.headers.get("Content-Length", -1))
                if length != f["size"]:
                    raise RuntimeError(f"iCloud sent {length} bytes, expected {f['size']}")
                while chunk := src.read(CHUNK_SIZE):
                    h.update(chunk)
                    tmp.write(chunk)
                    received += len(chunk)
            if received != f["size"]:
                raise RuntimeError(f"iCloud sent {received} bytes, expected {f['size']}")
            sha1_bytes = h.digest()
            if not force:
                existing = self.find_by_hash(sha1_bytes)
                if existing:
                    return existing, True
            sha1_b64 = base64.b64encode(sha1_bytes).decode("ascii")
            upload_token = self.get_upload_token(sha1_b64, received)
            finalize_token = self.upload_stream(tmp, received, upload_token)
            media_key = self.commit_upload(finalize_token, name, sha1_bytes, f.get("epoch"))
            return media_key, False

    def create_album(self, album_name, media_keys):
        if not media_keys:
            raise ValueError("create_album requires at least one media key.")
        payload = encode(
            {
                1: album_name,
                2: int(time.time()),
                3: 1,
                4: [{1: {1: key}} for key in media_keys],
                6: {},
                7: {1: 3},
                8: self._device_proto(),
            }
        )
        body, _ = self._rpc(CREATE_ALBUM, payload, extra_headers=RPC_HEADERS)
        raw = dig(body, 1, 1)
        if not isinstance(raw, bytes) or not raw:
            raise RuntimeError("Create album failed: Google Photos returned no album key.")
        return raw.decode("utf-8")

    def add_to_album(self, album_media_key, media_keys):
        if not media_keys:
            return
        payload = encode(
            {
                1: list(media_keys),
                2: album_media_key,
                5: {1: 2},
                6: self._device_proto(),
                7: int(time.time()),
            }
        )
        self._rpc(ADD_TO_ALBUM, payload, extra_headers=RPC_HEADERS)
