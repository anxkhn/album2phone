<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/banner-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="assets/banner-light.svg" />
    <img alt="AlbumFerry" src="assets/banner-light.svg" width="760" />
  </picture>

  <p>
    <img alt="Python 3.10+" src="https://img.shields.io/badge/python-3.10%2B-3776ab?style=flat-square" />
    <img alt="License MIT" src="https://img.shields.io/badge/license-MIT-1a7f37?style=flat-square" />
    <img alt="Ruff" src="https://img.shields.io/badge/linter-ruff-d7ff64?style=flat-square" />
    <img alt="Original Quality" src="https://img.shields.io/badge/quality-original%20HEIC%20%2F%20MOV-0969da?style=flat-square" />
  </p>
</div>

Move an entire iCloud shared album in original quality with one command, straight into **Google Photos** (mimicking an original Pixel XL for unlimited free storage, with no Google Cloud setup) or onto an **Android phone over ADB**.

```console
$ uv run albumferry photos https://photos.icloud.com/shared/album/0aBcDeFgHiJkLmNoPqRsTuV_w
Sign in to Google in the Chrome window and click 'I agree'. Waiting...
Signed in to Google Photos as you@gmail.com (Pixel XL mode).
Sign in to iCloud in the Chrome window. Waiting...
Summer Trip: 2390 files, 21.30 GB, 10 duplicates skipped -> Google Photos album "Summer Trip"
812/2390 files  7.02 GB / 21.30 GB  6.3 MB/s  ETA 0h 37m
```

## Why AlbumFerry exists

iCloud.com zips large selections on Apple's servers before letting you download them. On big albums that fails with `Internal Server Error`, even around 500 items. Saving photos one at a time works, but nobody wants to tap through 2,000 items on a phone.

AlbumFerry lists the album using your signed-in Chrome session, downloads each original as its own request, runs four workers at a time, refreshes Apple's 15-minute signed links in the background, and resumes where it left off.

## Choose a transfer mode

| Mode | Command | Phone needed | Google storage cost | Setup |
| --- | --- | --- | --- | --- |
| **Pixel XL direct upload** (default) | `uv run albumferry photos "<link>"` | No | **0 GB** (Original quality)[^1] | Sign in once in Chrome |
| **Android phone over ADB** | `uv run albumferry phone "<link>"` | Yes (USB) | 0 GB on original Pixel/XL | Enable USB debugging |
| **Official Library API** | `uv run albumferry photos "<link>" --library-api` | No | Counts against quota | Google Cloud OAuth JSON |

> [!TIP]
> Most people only need `uv run albumferry photos "<link>"`. You sign in to Google once, sign in to iCloud once, and AlbumFerry uploads every original photo and video into a matching Google Photos album at zero storage cost.

## How it works

```mermaid
flowchart LR
    You([You]) -->|Sign in once| Chrome[Chrome session]
    Chrome -->|CloudKit zone query| iCloud[(iCloud Shared Album)]
    iCloud -->|Signed 15m links| Ferry[AlbumFerry]

    Ferry -->|photos default| Pixel[Google Photos Mobile API<br/>Pixel XL, SHA-1 dedupe]
    Ferry -->|photos --library-api| LibAPI[Google Photos Library API<br/>OAuth appendonly]
    Ferry -->|phone| ADB[adb shell curl] --> Android[Android phone<br/>/sdcard/DCIM/Album]
```

- **Original files.** Downloads the exact HEIC, JPEG, MOV, and MP4 files uploaded from iPhone at full resolution. Apple Photos non-destructive edits are not baked in.
- **No permanent local copy.** `albumferry phone` fetches directly on the phone so the computer stores nothing. `albumferry photos` only holds one temporary file per active worker while hashing for SHA-1 dedupe and deletes it immediately after upload.
- **Safe to stop and resume.** Finished files are tracked locally (and in Pixel XL mode, checked against Google Photos by SHA-1 hash before uploading). Pressing `Ctrl+C` finishes in-flight uploads and commits them before exiting.
- **Fresh links.** Apple's download URLs expire roughly 15 minutes after listing. AlbumFerry reads each link's `e=` timestamp and refreshes the list in the background before expiry.
- **Duplicate filtering.** Exact re-uploads and near-identical metadata re-saves are skipped automatically, keeping the largest copy. See [Duplicates](#duplicates).

## Requirements

- [ ] [uv](https://docs.astral.sh/uv/)
- [ ] Google Chrome or Chromium on the computer
- [ ] An Apple ID that can open the shared album link
- [ ] *(Only for `albumferry phone`)* [ADB](https://developer.android.com/tools/releases/platform-tools) and an Android phone with **USB debugging** enabled (on Xiaomi, Redmi, and POCO phones, also enable **USB debugging (Security settings)**)

> [!NOTE]
> `albumferry phone` relies on `curl` on the phone, which ships in `/system/bin` on recent Android versions. Verify with `adb shell command -v curl`.

## Quick start

```sh
git clone https://github.com/anxkhn/albumferry.git
cd albumferry
```

### 1. Direct to Google Photos (Pixel XL mode, free storage)

```sh
uv run albumferry photos "<shared album link>" --dry-run   # preview count and size
uv run albumferry photos "<shared album link>"
```

On the first run:

1. A Chrome window opens Google's Embedded Setup page. Sign in to the Google account you want to back up to and click **I agree**. The page may spin forever after you click **I agree**, which is normal. AlbumFerry reads the `oauth_token` cookie directly from Chrome, trades it for a long-lived Android credential, validates it, and saves it to `~/.albumferry/gphotos/pixel.cred` (`0600`).
2. In the iCloud tab of the same Chrome window, sign in with your Apple ID and approve 2FA (choose **Trust** so future runs skip 2FA).
3. AlbumFerry uploads originals in parallel, skips anything already in your Google Photos library by SHA-1 hash, and groups everything into a Google Photos album with the same name.

You can also sign in ahead of time, check status, or sign out:

```sh
uv run albumferry login             # one-time browser sign-in
uv run albumferry login --status    # verify stored credential
uv run albumferry login --logout    # delete saved credential
```

<details>
<summary>Manual or headless sign-in (paste an <code>oauth_token</code> cookie or a <code>gotohp</code>/<code>gpmc</code> credential)</summary>

If you already have an `androidId=...` credential string from [gotohp](https://github.com/xob0t/gotohp), [gpmc](https://github.com/xob0t/gpmc), or ReVanced, or want to grab `oauth_token` from `https://accounts.google.com/EmbeddedSetup` manually in another browser:

```sh
uv run albumferry login --token - < token.txt
```

Passing `-` reads one line from stdin so the secret stays out of your shell history. You can also set `ALBUMFERRY_GOOGLE_AUTH`.

</details>

> [!CAUTION]
> Pixel XL mode uses Google Photos' unofficial Android mobile API (adapted from [gotohp](https://github.com/xob0t/gotohp)). It is not affiliated with or endorsed by Google, and Google can change or block it at any time. If you prefer the official API, pass `--library-api`.

#### Options for `albumferry photos`

| Option | Default | What it does |
| --- | --- | --- |
| `album` | required | Shared album link (`photos.icloud.com/shared/album/<id>`, `icloud.com/photos/#/sc,<id>`, or bare `<id>`). |
| `--title` | iCloud album name | Name of the Google Photos album to create. |
| `--no-album` | off | Upload to the library without creating an album. |
| `--workers` | `4` | Parallel uploads. |
| `--live` | off | Also upload Live Photo motion clips as separate short videos. |
| `--keep-duplicates` | off | Upload repeat copies as well. |
| `--force` | off | Upload even if the SHA-1 hash already exists in Google Photos. |
| `--max-gb` | unlimited | Stop after uploading this many GB (oldest items first). |
| `--storage-saver` | off | Upload in Storage Saver quality instead of Original (Pixel XL mode). |
| `--use-quota` | off | Identify as Pixel 8 so uploads count against your Google storage quota. |
| `--google-auth` | none | Pass an `oauth_token` cookie or `androidId=...` credential (`-` reads stdin). |
| `--cred-file` | `~/.albumferry/gphotos/pixel.cred` | Path to the stored Pixel XL credential. |
| `--library-api` | off | Use the official Google Photos Library API instead of Pixel XL mode. |
| `--client-secret` | `~/.albumferry/gphotos/client_secret.json` | Desktop OAuth client JSON for `--library-api`. |
| `--dry-run` | off | Print file count and total size, then exit. |
| `--port` | `9333` | Chrome remote debugging port. |
| `--profile` | `~/.albumferry/chrome` | Chrome profile directory. |
| `--chrome` | auto-detected | Path to Chrome or Chromium. |

<details>
<summary>Using the official Google Photos Library API (<code>--library-api</code>)</summary>

Official API uploads count against your Google storage quota and only request `photoslibrary.appendonly` (cannot read, edit, or delete existing items).

1. Open [console.cloud.google.com](https://console.cloud.google.com/) and create a project.
2. Open **APIs & Services > Library**, enable **Photos Library API**.
3. Open **Google Auth Platform** (or **OAuth consent screen**), set audience to **External**, and add your Gmail under **Test users**.
4. Under **Clients**, create an OAuth client of type **Desktop app**, download its JSON, and save it to `~/.albumferry/gphotos/client_secret.json`.
5. Run:
   ```sh
   uv run albumferry photos "<shared album link>" --library-api
   ```

While your OAuth app is in **Testing**, Google expires the refresh token after 7 days; AlbumFerry will prompt to sign in again automatically. Delete `~/.albumferry/gphotos/token.json` to sign out.

</details>

### 2. Download to an Android phone over ADB

```sh
uv run albumferry phone "<shared album link>" --dry-run
uv run albumferry phone "<shared album link>"
```

1. Sign in to iCloud in the Chrome window and approve 2FA.
2. Leave the window open while the phone pulls originals straight from Apple into `/sdcard/DCIM/<album name>`.
3. Live Photo motion clips go to a `Live Photo clips` subfolder so your gallery stays clean. Each file's modified timestamp is set to its capture time.

#### Options for `albumferry phone`

| Option | Default | What it does |
| --- | --- | --- |
| `album` | required | Shared album link or bare album ID. |
| `--serial` | only ready device | ADB device serial from `adb devices`. |
| `--dest` | `/sdcard/DCIM/<album name>` | Destination folder on the phone. |
| `--workers` | `4` | Parallel downloads on the phone. |
| `--no-live` | off | Skip Live Photo motion clips. |
| `--keep-duplicates` | off | Download repeat uploads as well. |
| `--dry-run` | off | Print file count and total size, then exit. |
| `--port` | `9333` | Chrome remote debugging port. |
| `--profile` | `~/.albumferry/chrome` | Chrome profile directory. |
| `--chrome` | auto-detected | Path to Chrome or Chromium. |

> [!IMPORTANT]
> Google Photos only backs up the Camera folder by default on Android. Open **Google Photos > Library > Photos on device**, select the album folder, and turn on **Backup**.

## Duplicates

A file counts as a duplicate when it matches an earlier item's filename and pixel dimensions and either:

- has the exact same byte size (same video or photo uploaded twice), or
- has the same capture timestamp and a size within 0.1% (re-saved with minor metadata changes).

The largest copy is kept. Burst shots taken a second apart are kept as separate files. Pass `--keep-duplicates` to disable deduplication.

## Legacy command names

If you used this project when it was called `album2phone`, both legacy entry points still work and existing data in `~/.album2phone` is picked up automatically when `~/.albumferry` does not exist yet:

- `uv run album2phone` -> `uv run albumferry phone`
- `uv run album2gphotos` -> `uv run albumferry photos`

## Troubleshooting

<details>
<summary><code>Found 0 ready ADB devices</code> or <code>Found 2 ready ADB devices</code></summary>

Run `adb devices`. The phone must show as `device`, not `unauthorized` or `offline`. Unlock the phone, accept the USB debugging prompt, and pass `--serial <id>` when more than one device is connected.

</details>

<details>
<summary>Google sign-in page keeps spinning after clicking <strong>I agree</strong></summary>

That is normal for Google's Embedded Setup page. Keep the tab open for a few seconds and watch the terminal: AlbumFerry reads the `oauth_token` cookie automatically as soon as Google sets it, then updates the tab.

</details>

<details>
<summary>Stays on <code>Waiting...</code> after signing in to iCloud</summary>

Reload the iCloud tab once you can see the album in Chrome. If you closed Chrome, run the command again and AlbumFerry will reopen it with your saved profile.

</details>

<details>
<summary><code>iCloud refused the album link</code></summary>

The Apple ID signed in to Chrome does not have access to this shared album. Ask the album owner to invite your Apple ID or enable link sharing.

</details>

<details>
<summary>Some files keep failing</summary>

AlbumFerry stops if the exact same set of files fails two rounds in a row. Check your network connection (and phone storage for `phone` mode), then run the same command again to resume.

</details>

> [!WARNING]
> `~/.albumferry/chrome` stores your iCloud browser session and `~/.albumferry/gphotos/pixel.cred` stores your Google Photos mobile credential (`chmod 600`). Delete those files or run `uv run albumferry login --logout` when you no longer need them.

## Development

```sh
uv run pytest
uv run ruff check . && uv run ruff format --check .
```

| Module | Role |
| --- | --- |
| [`albumferry/cli.py`](albumferry/cli.py) | Unified CLI (`photos`, `phone`, `login`) |
| [`albumferry/pixel.py`](albumferry/pixel.py) | Pixel XL Google Photos mobile API client, Embedded Setup exchange, and minimal protobuf codec |
| [`albumferry/photos.py`](albumferry/photos.py) | Google Photos uploader (Pixel XL default and `--library-api` backend), resume state, link refresh |
| [`albumferry/phone.py`](albumferry/phone.py) | iCloud CloudKit album listing, duplicate planner, Chrome CDP helper, and ADB downloader |

## Limits

- Works with iCloud shared albums (`photos.icloud.com/shared/album/...`). Legacy `icloud.com/sharedalbum/#...` public links and personal iCloud Photos libraries are not supported.
- Tested on macOS and Linux with Chrome/Chromium. Windows should work with Chrome installed.

## License

[MIT](LICENSE)

[^1]: Pixel XL mobile API protocol and Embedded Setup token exchange adapted from [xob0t/gotohp](https://github.com/xob0t/gotohp) and [xob0t/gpmc](https://github.com/xob0t/gpmc) (MIT).
