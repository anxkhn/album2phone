"""Unified CLI for AlbumFerry."""

import argparse
import os
import sys

from albumferry import __version__, data_dir
from albumferry import phone as phone_mod
from albumferry import photos as photos_mod
from albumferry.pixel import (
    EMBEDDED_SETUP,
    PixelPhotos,
    credential_email,
    load_credential,
    resolve_credential,
    save_credential,
    sign_in_via_chrome,
)


def run_login(args):
    cred_file = args.cred_file
    if args.logout:
        if os.path.exists(cred_file):
            os.remove(cred_file)
            print(f"Removed saved Google Photos credential at {cred_file}.")
        else:
            print("No saved Google Photos credential found.")
        return 0

    if args.status:
        cred = load_credential(cred_file)
        if not cred:
            print("Not signed in to Google Photos. Run 'albumferry login' to sign in.")
            return 1
        email = credential_email(cred) or "unknown account"
        try:
            PixelPhotos(cred).validate()
        except RuntimeError as e:
            print(f"Saved credential for {email} is not valid: {e}")
            return 1
        print(f"Signed in to Google Photos as {email} (Pixel XL mode, {cred_file}).")
        return 0

    raw = args.token or os.environ.get("ALBUMFERRY_GOOGLE_AUTH")
    if raw:
        if raw == "-":
            raw = sys.stdin.readline().strip()
        if not raw:
            sys.exit("No token provided on stdin.")
        try:
            email, cred = resolve_credential(raw)
            PixelPhotos(cred).validate()
        except (ValueError, RuntimeError) as e:
            sys.exit(f"Google sign-in failed: {e}")
        save_credential(cred_file, cred)
        print(f"Signed in to Google Photos as {email} (Pixel XL mode).")
        return 0

    phone_mod.start_chrome(args, EMBEDDED_SETUP)
    with phone_mod.sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{args.port}")
        try:
            sign_in_via_chrome(browser, cred_file)
        except RuntimeError as e:
            sys.exit(str(e))
    return 0


def build_parser():
    p = argparse.ArgumentParser(
        prog="albumferry",
        description="Ferry an iCloud shared album in original quality to Google Photos or an Android phone.",
    )
    p.add_argument("--version", action="version", version=f"albumferry {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    p_photos = sub.add_parser(
        "photos",
        help="copy an iCloud shared album straight into Google Photos (Pixel XL free storage by default)",
        description=photos_mod.__doc__.splitlines()[0],
    )
    photos_mod.add_args(p_photos)
    p_photos.set_defaults(func=photos_mod.run)

    p_phone = sub.add_parser(
        "phone",
        help="download an iCloud shared album straight onto an Android phone over ADB",
        description=phone_mod.__doc__.splitlines()[0],
    )
    phone_mod.add_args(p_phone)
    p_phone.set_defaults(func=phone_mod.run)

    p_login = sub.add_parser(
        "login",
        help="sign in once to Google Photos (Pixel XL mode, no Google Cloud setup)",
        description="Sign in once to Google Photos using Embedded Setup or a saved token.",
    )
    p_login.add_argument(
        "--token",
        help="Embedded Setup oauth_token cookie or androidId=... credential string (pass '-' for stdin)",
    )
    p_login.add_argument(
        "--status", action="store_true", help="check the currently signed-in Google Photos account"
    )
    p_login.add_argument("--logout", action="store_true", help="remove the saved Google Photos credential")
    p_login.add_argument(
        "--cred-file",
        default=os.path.join(photos_mod.HOME, "pixel.cred"),
        help="credential file path (default: ~/.albumferry/gphotos/pixel.cred)",
    )
    p_login.add_argument(
        "--port", type=int, default=9333, help="Chrome remote debugging port (default: 9333)"
    )
    p_login.add_argument(
        "--profile",
        default=os.path.join(data_dir(), "chrome"),
        help="Chrome profile directory (default: ~/.albumferry/chrome)",
    )
    p_login.add_argument("--chrome", help="path to Chrome or Chromium if it is not found automatically")
    p_login.set_defaults(func=run_login)

    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        sys.exit(args.func(args))
    except KeyboardInterrupt:
        sys.exit("\nStopped. Run the same command again to resume.")


if __name__ == "__main__":
    main()
