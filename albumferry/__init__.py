"""AlbumFerry: move iCloud shared albums to an Android phone or Google Photos."""

import os

__version__ = "0.2.0"


def data_dir():
    """Return ~/.albumferry, keeping ~/.album2phone if an existing user already has it."""
    home = os.path.expanduser("~/.albumferry")
    legacy = os.path.expanduser("~/.album2phone")
    if not os.path.exists(home) and os.path.exists(legacy):
        return legacy
    return home
