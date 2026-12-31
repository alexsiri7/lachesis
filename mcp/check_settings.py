"""Refuses to start the server with a weak SECRET_KEY; mcp/Dockerfile runs it first.

It is not checked when the app is imported, because the acceptance harness imports the
app with a short key.
"""

from __future__ import annotations

import sys

from settings import settings

# RFC 7518 section 3.2: an HS256 key is at least as long as the hash output.
MIN_SECRET_KEY_BYTES = 32

if __name__ == "__main__":
    if len(settings.secret_key.encode()) < MIN_SECRET_KEY_BYTES:
        sys.exit(f"SECRET_KEY must be at least {MIN_SECRET_KEY_BYTES} bytes")
