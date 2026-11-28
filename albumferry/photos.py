"""Copy an iCloud shared album straight into Google Photos, without a phone.

By default this uploads through the Google Photos Android mobile API as a
Pixel XL, storing originals without counting against your Google storage quota
and without needing a Google Cloud project. Pass --library-api to use the
official Google Photos Library API instead.
"""

import argparse
import base64
import hashlib
import http.server
import json
import mimetypes
import os
import re
import secrets
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

from albumferry import data_dir
from albumferry.phone import (
    EXPIRED,
    FIELDS,
    JS_LIST_RECORDS,
    REFRESH_LEAD,
    PlaywrightError,
    album_token,
    human,
    icloud_page,
    links_deadline,
    plan,
    start_chrome,
    sync_playwright,
    wait_for_sign_in,
)
from albumferry.pixel import (
    ALBUM_BATCH,
    PixelPhotos,
    load_credential,
    resolve_credential,
    save_credential,
    sign_in_via_chrome,
)

HOME = os.path.join(data_dir(), "gphotos")
# Upload, create albums, and add to albums this app created. Nothing else in the library.
SCOPE = "https://www.googleapis.com/auth/photoslibrary.appendonly"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://photoslibrary.googleapis.com/v1"
BATCH = 50  # most items mediaItems:batchCreate accepts in one call
FLUSH_EVERY = 30  # seconds between batch commits/album updates while uploads run
RETRY_STATUS = {429, 500, 502, 503, 504}
OFFLINE_WAIT = 15  # seconds between checks while the internet connection is down
# Google errors that retrying other files won't fix: storage full, daily quota used up.
STOP_ERRORS = re.compile(r"storage|quota|exhausted", re.IGNORECASE)
MIME = {
    ".heic": "image/heic",
    ".heif": "image/heif",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".dng": "image/x-adobe-dng",
    ".mov": "video/quicktime",
    ".mp4": "video/mp4",
    ".m4v": "video/x-m4v",
}


def mime(name):
    ext = os.path.splitext(name)[1].lower()
    return MIME.get(ext) or mimetypes.guess_type(name)[0] or "application/octet-stream"


class StopUploading(Exception):
    """Google refuses more uploads for now, so the run ends after saving what is done."""


_offline = threading.Event()


def network_down(e):
    """True when the error means this computer lost its connection, not that a file is bad."""
    if isinstance(e, urllib.error.HTTPError):
        return False
    if isinstance(e, urllib.error.URLError):
        e = e.reason
    return isinstance(e, (socket.gaierror, ConnectionError, TimeoutError))


def wait_offline():
    if not _offline.is_set():
        _offline.set()
        print("\nNo internet connection. Waiting for it to come back...", flush=True)
    time.sleep(OFFLINE_WAIT)


def back_online():
    if _offline.is_set():
        _offline.clear()
        print("\nConnection is back.", flush=True)


def http_error(e):
    return f"HTTP {e.code}: {e.read().decode(errors='replace')[:300]}"


def load_client(path):
    if not os.path.exists(path):
        sys.exit(
            f"No Google OAuth client at {path}.\n"
            "Create a Desktop app OAuth client (see README, 'Official Library API'),\n"
            "download its JSON and save it there, or pass it with --client-secret."
        )
    with open(path) as fh:
        data = json.load(fh)
    if "installed" not in data:
        sys.exit(f"{path} is not a Desktop app OAuth client. Create one with type 'Desktop app'.")
    return data["installed"]["client_id"], data["installed"]["client_secret"]


def parse_batch(items, response):
    """Match batchCreate results to the files sent. Returns {path: error message or None}."""
    by_token = {r.get("uploadToken"): r.get("status", {}) for r in response.get("newMediaItemResults", [])}
    out = {}
    for f, token in items:
        status = by_token.get(token)
        if status is None:
            out[f["path"]] = "missing from Google's response"
        elif status.get("code", 0) != 0:
            out[f["path"]] = status.get("message", f"code {status['code']}")
        else:
            out[f["path"]] = None
    return out


class Progress:
    """Which files are already in Google Photos, and the album they go to."""

    def __init__(self, path):
        self.path = path
        data = {}
        if os.path.exists(path):
            with open(path) as fh:
                data = json.load(fh)
        self.album_id = data.get("album_id")
        self.done = set(data.get("done", []))

    def save(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump({"album_id": self.album_id, "done": sorted(self.done)}, fh)
        os.replace(tmp, self.path)


class Google:
    """Official Google Photos Library API client (counts against account storage)."""

    batch_size = BATCH

    def __init__(self, client_file, token_file):
        self.client_id, self.client_secret = load_client(client_file)
        self.token_file = token_file
        self.lock = threading.RLock()
        self.access, self.expires, self.refresh = None, 0, None
        if os.path.exists(token_file):
            with open(token_file) as fh:
                self.refresh = json.load(fh).get("refresh_token")
        if not self.refresh:
            self.sign_in()

    def _token_request(self, **params):
        body = urllib.parse.urlencode(
            {"client_id": self.client_id, "client_secret": self.client_secret, **params}
        ).encode()
        req = urllib.request.Request(
            TOKEN_URL, data=body, headers={"Content-Type": "application/x-www-form-urlencoded"}
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            try:
                return json.loads(e.read())
            except ValueError:
                return {"error": f"HTTP {e.code}"}

    def sign_in(self):
        """Browser sign-in with a loopback redirect and PKCE, the flow Google uses for desktop apps."""
        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        state, got = secrets.token_urlsafe(16), {}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(h):
                q = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlparse(h.path).query).items()}
                ok = q.get("state") == state
                if ok:
                    got.update(q)
                h.send_response(200 if ok else 400)
                h.send_header("Content-Type", "text/html; charset=utf-8")
                h.end_headers()
                msg = "Signed in to Google. You can close this tab." if "code" in q else "Sign-in failed."
                h.wfile.write(f"<p style='font:16px sans-serif'>{msg}</p>".encode())

            def log_message(h, *a):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        redirect = f"http://127.0.0.1:{server.server_port}/"
        url = (
            AUTH_URL
            + "?"
            + urllib.parse.urlencode(
                {
                    "client_id": self.client_id,
                    "redirect_uri": redirect,
                    "response_type": "code",
                    "scope": SCOPE,
                    "access_type": "offline",
                    "prompt": "consent",
                    "state": state,
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                }
            )
        )
        print(f"Sign in to Google in your browser. If it does not open, visit:\n{url}", flush=True)
        webbrowser.open(url)
        while "code" not in got and "error" not in got:
            server.handle_request()
        server.server_close()
        if "error" in got:
            sys.exit(f"Google sign-in failed: {got['error']}")
        d = self._token_request(
            grant_type="authorization_code", code=got["code"], redirect_uri=redirect, code_verifier=verifier
        )
        if "refresh_token" not in d:
            sys.exit(f"Google sign-in failed: {d}")
        self.refresh, self.access, self.expires = (
            d["refresh_token"],
            d["access_token"],
            time.time() + d["expires_in"],
        )
        os.makedirs(os.path.dirname(self.token_file), exist_ok=True)
        with open(self.token_file, "w") as fh:
            json.dump({"refresh_token": self.refresh}, fh)
        if os.name == "posix":
            os.chmod(self.token_file, 0o600)
        print("Signed in to Google.")

    def token(self):
        with self.lock:
            if time.time() < self.expires - 60:
                return self.access
            d = self._token_request(grant_type="refresh_token", refresh_token=self.refresh)
            if "access_token" not in d:
                if d.get("error") != "invalid_grant":
                    raise RuntimeError(f"Google token refresh failed: {d}")
                # Testing-mode refresh tokens expire after 7 days, or access was revoked.
                print("\nGoogle sign-in expired. Signing in again.")
                self.sign_in()
                return self.access
            self.access, self.expires = d["access_token"], time.time() + d["expires_in"]
            return self.access

    def api(self, method, path, payload=None):
        body = json.dumps(payload).encode() if payload is not None else None
        attempt = 0
        while True:
            req = urllib.request.Request(
                API + path,
                data=body,
                method=method,
                headers={"Authorization": "Bearer " + self.token(), "Content-Type": "application/json"},
            )
            try:
                with urllib.request.urlopen(req, timeout=120) as r:
                    data = json.loads(r.read() or b"{}")
                back_online()
                return data
            except urllib.error.HTTPError as e:
                if e.code not in RETRY_STATUS or attempt == 5:
                    raise RuntimeError(http_error(e)) from None
            except OSError as e:
                if network_down(e):
                    wait_offline()  # upload tokens last a day, so waiting loses nothing
                    continue
                if attempt == 5:
                    raise RuntimeError(str(e)) from None
            time.sleep(2**attempt)
            attempt += 1

    def upload(self, f):
        """Stream one file from its iCloud link into Google Photos. Returns the upload token."""
        name = os.path.basename(f["path"])
        with urllib.request.urlopen(f["url"], timeout=120) as src:
            length = int(src.headers.get("Content-Length", -1))
            if length != f["size"]:
                raise RuntimeError(f"iCloud sent {length} bytes, expected {f['size']}")
            req = urllib.request.Request(
                API + "/uploads",
                data=src,  # read and sent in blocks, never held in memory as a whole
                method="POST",
                headers={
                    "Authorization": "Bearer " + self.token(),
                    "Content-Type": "application/octet-stream",
                    "Content-Length": str(length),
                    "X-Goog-Upload-Content-Type": mime(name),
                    "X-Goog-Upload-Protocol": "raw",
                    "X-Goog-Upload-File-Name": name,
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=300) as r:
                    token = r.read().decode().strip()
            except urllib.error.HTTPError as e:
                raise RuntimeError(http_error(e)) from None
        if not token:
            raise RuntimeError("Google returned no upload token")
        return token

    def add(self, items, album_id):
        """Turn upload tokens into library items, in the album if one is given."""
        body = {
            "newMediaItems": [
                {"simpleMediaItem": {"uploadToken": t, "fileName": os.path.basename(f["path"])}}
                for f, t in items
            ]
        }
        if album_id:
            body["albumId"] = album_id
        return parse_batch(items, self.api("POST", "/mediaItems:batchCreate", body))

    def ensure_album(self, progress, title, no_album):
        if not no_album and not progress.album_id:
            progress.album_id = self.api("POST", "/albums", {"album": {"title": title}})["id"]
            progress.save()

    def upload_one(self, f):
        return self.upload(f), False

    def flush_batch(self, chunk, progress, title, no_album):
        return self.add(chunk, progress.album_id)


class PixelBackend:
    """Adapter around PixelPhotos for the shared upload loop."""

    batch_size = ALBUM_BATCH

    def __init__(self, client, *, force=False):
        self.client = client
        self.force = force

    def ensure_album(self, progress, title, no_album):
        # Mobile API creates albums together with the first batch of media keys.
        pass

    def upload_one(self, f):
        return self.client.upload_from_icloud(f, force=self.force)

    def flush_batch(self, chunk, progress, title, no_album):
        if no_album:
            return {f["path"]: None for f, _ in chunk}
        keys = [media_key for _, media_key in chunk]
        while True:
            try:
                if not progress.album_id:
                    progress.album_id = self.client.create_album(title, keys)
                else:
                    self.client.add_to_album(progress.album_id, keys)
                back_online()
                return {f["path"]: None for f, _ in chunk}
            except OSError as e:
                if network_down(e):
                    wait_offline()
                    continue
                raise RuntimeError(str(e)) from None


def _load_pixel_backend(browser, args, cred_file):
    raw = args.google_auth or os.environ.get("ALBUMFERRY_GOOGLE_AUTH")
    if raw:
        if raw == "-":
            raw = sys.stdin.readline().strip()
        email, cred = resolve_credential(raw)
        client = PixelPhotos(cred, saver=args.storage_saver, use_quota=args.use_quota)
        client.validate()
        save_credential(cred_file, cred)
        print(f"Signed in to Google Photos as {email} (Pixel XL mode).", flush=True)
        return PixelBackend(client, force=args.force)

    cred = load_credential(cred_file)
    if cred:
        client = PixelPhotos(cred, saver=args.storage_saver, use_quota=args.use_quota)
        try:
            client.bearer_token()
            mode = "Pixel XL, free storage"
            if args.use_quota:
                mode = "quota mode"
            elif args.storage_saver:
                mode = "Storage Saver"
            who = f" as {client.email}" if client.email else ""
            print(f"Signed in to Google Photos{who} ({mode}).", flush=True)
            return PixelBackend(client, force=args.force)
        except RuntimeError as e:
            print(f"Stored Google sign-in expired ({e}). Signing in again...", flush=True)

    client = sign_in_via_chrome(browser, cred_file)
    if args.storage_saver or args.use_quota:
        client = PixelPhotos(client.credential, saver=args.storage_saver, use_quota=args.use_quota)
    return PixelBackend(client, force=args.force)


def run(args):
    token = album_token(args.album)
    link = f"https://photos.icloud.com/shared/album/{token}"
    cred_file = args.cred_file or os.path.join(HOME, "pixel.cred")
    backend = None
    if not args.dry_run and args.library_api:
        backend = Google(args.client_secret, os.path.join(HOME, "token.json"))

    start_chrome(args, link)
    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{args.port}")
        if not args.dry_run and not args.library_api:
            backend = _load_pixel_backend(browser, args, cred_file)
        album = wait_for_sign_in(browser, link, token)
        title = args.title or album["title"]
        prog_name = f"{token}.library.json" if args.library_api else f"{token}.json"
        progress = Progress(os.path.join(HOME, "albums", prog_name))
        target = "your Google Photos library" if args.no_album else f'Google Photos album "{title}"'

        chrome = {"browser": browser}

        def list_files():
            """List the album in the Chrome tab, reconnecting first if Chrome went away."""
            b = chrome["browser"]
            if chrome.get("stale") or not b.is_connected() or not b.contexts:
                print("\nReconnecting to Chrome...", flush=True)
                start_chrome(args, link)  # reopens it with the same profile if it was closed
                b = chrome["browser"] = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{args.port}")
                chrome["stale"] = False
                if not b.contexts:
                    chrome["stale"] = True
                    raise PlaywrightError("Chrome has no window open yet")
            try:
                records = icloud_page(b, link).evaluate(JS_LIST_RECORDS, {**album, "fields": FIELDS})
            except PlaywrightError as e:
                # Don't close b: on a CDP connection that can close the user's Chrome.
                chrome["stale"] = "closed" in str(e)
                raise
            # The path only names the file and keys the progress file; nothing is written there.
            return plan(records, title, live=args.live, dedupe=not args.keep_duplicates)

        def upload_round(files, todo, total):
            """Upload one pass of files. Returns the paths that failed."""
            done_n, done_b = len(files) - len(todo), total - sum(f["size"] for f in todo)
            start_b, t0, failed, pending = done_b, time.time(), [], []
            skipped_remote = 0
            # Workers read the newest link and deadline, so a refresh reaches queued files.
            links = {f["path"]: f["url"] for f in files}
            state = {"deadline": links_deadline(files), "flushed": time.time()}

            def job(f):
                tries = 0
                while True:
                    if time.time() > state["deadline"]:
                        return EXPIRED, None, False
                    try:
                        item_ref, was_existing = backend.upload_one({**f, "url": links[f["path"]]})
                        back_online()
                        return None, item_ref, was_existing
                    except (RuntimeError, OSError) as e:
                        if network_down(e):
                            wait_offline()  # doesn't count as a try
                            continue
                        tries += 1
                        if tries == 3 or STOP_ERRORS.search(str(e)):
                            return str(e)[:200], None, False
                    time.sleep(5)

            def flush():
                """Commit uploaded items or add them to the album."""
                state["flushed"] = time.time()
                batch_size = backend.batch_size
                while pending:
                    chunk = pending[:batch_size]
                    del pending[:batch_size]
                    try:
                        results = backend.flush_batch(chunk, progress, title, args.no_album)
                    except RuntimeError as e:
                        results = {f["path"]: str(e)[:200] for f, _ in chunk}
                    stop = None
                    for f, _ in chunk:
                        err = results[f["path"]]
                        if err:
                            failed.append(f["path"])
                            print(f"\n{os.path.basename(f['path'])}: {err}")
                            if STOP_ERRORS.search(err):
                                stop = stop or err
                        else:
                            progress.done.add(f["path"])
                    progress.save()
                    if stop and not state.get("stopping"):
                        raise StopUploading(stop)

            def collect(fut, f):
                nonlocal done_n, done_b, skipped_remote
                err, item_ref, was_existing = fut.result()
                if err is EXPIRED:
                    return  # retried next round with fresh links
                if err:
                    failed.append(f["path"])
                    print(f"\n{os.path.basename(f['path'])}: {err}")
                    if STOP_ERRORS.search(err) and not state.get("stopping"):
                        raise StopUploading(err)
                    return
                if was_existing:
                    skipped_remote += 1
                pending.append((f, item_ref))
                done_n, done_b = done_n + 1, done_b + f["size"]
                rate = (done_b - start_b) / max(time.time() - t0, 1)
                eta = (total - done_b) / rate if rate else 0
                extra = f"  ({skipped_remote} already in library)" if skipped_remote else ""
                print(
                    f"\r{done_n}/{len(files)} files  {human(done_b)} / {human(total)}  "
                    f"{rate / 1e6:.1f} MB/s  ETA {int(eta // 3600)}h {int(eta % 3600 // 60):02d}m{extra} ",
                    end="",
                    flush=True,
                )

            with ThreadPoolExecutor(args.workers) as pool:
                jobs = {pool.submit(job, f): f for f in todo}
                try:
                    while jobs:
                        finished, _ = wait(jobs, timeout=2, return_when=FIRST_COMPLETED)
                        for fut in finished:
                            collect(fut, jobs.pop(fut))
                        if len(pending) >= backend.batch_size or (
                            pending and time.time() - state["flushed"] > FLUSH_EVERY
                        ):
                            flush()
                        if (
                            jobs
                            and time.time() > state["deadline"] - REFRESH_LEAD
                            and time.time() > state.get("refresh_after", 0)
                        ):
                            try:
                                fresh, _ = list_files()
                            except PlaywrightError as e:
                                print(f"\nCould not refresh links, retrying in 30s: {str(e)[:200]}")
                                state["refresh_after"] = time.time() + 30
                                continue
                            links.update({f["path"]: f["url"] for f in fresh})
                            state["deadline"] = links_deadline(fresh)
                    flush()
                except (KeyboardInterrupt, StopUploading):
                    # Keep what is already uploaded: finish running uploads and add them first.
                    state["stopping"] = True
                    for fut in jobs:
                        fut.cancel()
                    running = {fut: f for fut, f in jobs.items() if not fut.cancelled()}
                    print(f"\nStopping. Finishing {len(running)} uploads in progress...")
                    for fut in wait(running).done:
                        collect(fut, running[fut])
                    flush()
                    raise
            print()
            return failed

        failed_last = None
        while True:
            try:
                files, dups = list_files()
            except PlaywrightError as e:
                print(f"Could not list the album, retrying in 30s: {str(e)[:200]}")
                time.sleep(30)
                continue
            total = sum(f["size"] for f in files)
            print(
                f"{album['title']}: {len(files)} files, {human(total)}, {dups} duplicates skipped -> {target}"
            )
            if args.dry_run:
                return 0

            todo = [f for f in files if f["path"] not in progress.done]
            if not todo:
                print("All files are in Google Photos.")
                return 0
            if args.max_gb:
                # Oldest first, as plan() orders them, until this album's uploads reach the limit.
                room = args.max_gb * 1e9 - sum(f["size"] for f in files if f["path"] in progress.done)
                capped = []
                for f in todo:
                    if f["size"] > room:
                        break
                    room -= f["size"]
                    capped.append(f)
                if not capped:
                    left = sum(f["size"] for f in todo)
                    print(
                        f"Reached the {args.max_gb:g} GB limit. {len(todo)} files ({human(left)}) are not "
                        "uploaded. Run again with a higher --max-gb, or without it, to add them."
                    )
                    return 0
                todo = capped
            scope = [f for f in files if f["path"] in progress.done] + todo
            backend.ensure_album(progress, title, args.no_album)

            try:
                failed = upload_round(scope, todo, sum(f["size"] for f in scope))
            except StopUploading as e:
                print(
                    f"\nGoogle Photos stopped accepting uploads: {e}\n"
                    f"{len(progress.done)} files are in Google Photos. If your storage is full, free up "
                    "space or add storage, then run the same command to continue."
                )
                return 1
            if failed and failed == failed_last:
                print(f"{len(failed)} files keep failing. Run again later to retry them.")
                return 1
            failed_last = failed


def add_args(p):
    p.add_argument("album", help="shared album link, e.g. https://photos.icloud.com/shared/album/<id>")
    p.add_argument("--title", help="Google Photos album name (default: the iCloud album's name)")
    p.add_argument("--no-album", action="store_true", help="add to the library only, not to an album")
    p.add_argument("--workers", type=int, default=4, help="parallel uploads (default: 4)")
    p.add_argument("--live", action="store_true", help="also upload Live Photo motion clips as videos")
    p.add_argument("--keep-duplicates", action="store_true", help="upload repeated uploads too")
    p.add_argument(
        "--force",
        action="store_true",
        help="upload even if a file with the same SHA-1 already exists in Google Photos (Pixel XL mode)",
    )
    p.add_argument(
        "--max-gb",
        type=float,
        help="stop once this album's uploads reach this many GB, oldest photos first (default: no limit)",
    )
    p.add_argument("--dry-run", action="store_true", help="list what would upload, then stop")
    p.add_argument(
        "--google-auth",
        help="Embedded Setup oauth_token cookie or androidId=... credential string (pass '-' for stdin)",
    )
    p.add_argument(
        "--cred-file",
        default=os.path.join(HOME, "pixel.cred"),
        help="where to store the Pixel XL Google Photos credential (default: ~/.albumferry/gphotos/pixel.cred)",
    )
    p.add_argument(
        "--storage-saver",
        action="store_true",
        help="upload in Storage Saver quality instead of Original (Pixel XL mode)",
    )
    p.add_argument(
        "--use-quota",
        action="store_true",
        help="identify as a Pixel 8 so uploads count against Google storage quota",
    )
    p.add_argument(
        "--library-api",
        action="store_true",
        help="use the official Google Photos Library API instead of Pixel XL mode (counts against storage)",
    )
    p.add_argument(
        "--client-secret",
        default=os.path.join(HOME, "client_secret.json"),
        help="Google OAuth Desktop client JSON for --library-api (default: ~/.albumferry/gphotos/client_secret.json)",
    )
    p.add_argument("--port", type=int, default=9333, help="Chrome remote debugging port (default: 9333)")
    p.add_argument(
        "--profile",
        default=os.path.join(data_dir(), "chrome"),
        help="Chrome profile that keeps your iCloud sign-in (default: ~/.albumferry/chrome)",
    )
    p.add_argument("--chrome", help="path to Chrome or Chromium if it is not found automatically")
    return p


def main(argv=None):
    p = add_args(argparse.ArgumentParser(prog="albumferry photos", description=__doc__.splitlines()[0]))
    try:
        sys.exit(run(p.parse_args(argv)))
    except KeyboardInterrupt:
        sys.exit("\nStopped. Run the same command again to resume.")


if __name__ == "__main__":
    main()
