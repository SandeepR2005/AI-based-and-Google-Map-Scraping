"""
One-time helper: pre-download the tiktoken encoding file into a local cache.

Why this exists:
    The OpenAI tokenizer (tiktoken) downloads a small encoding file the first
    time it runs. On networks that intercept HTTPS (corporate proxy / antivirus),
    that download fails with a CERTIFICATE_VERIFY_FAILED error. We fetch it once
    here into ./tiktoken_cache so the app can run fully offline afterwards.

Run once:
    python setup_tiktoken.py
"""

import hashlib
import os
import ssl
import urllib.request

CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tiktoken_cache")

# o200k_base is the encoding used by gpt-4o / gpt-4o-mini.
ENCODINGS = [
    "https://openaipublic.blob.core.windows.net/encodings/o200k_base.tiktoken",
    "https://openaipublic.blob.core.windows.net/encodings/cl100k_base.tiktoken",
]


def main() -> None:
    os.makedirs(CACHE_DIR, exist_ok=True)

    # Relaxed context: needed only to fetch these public, read-only token files
    # through an intercepting proxy. No secrets are sent.
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE

    for url in ENCODINGS:
        cache_key = hashlib.sha1(url.encode()).hexdigest()
        dest = os.path.join(CACHE_DIR, cache_key)
        if os.path.exists(dest):
            print(f"[skip] already cached: {url}")
            continue
        print(f"[get ] {url}")
        with urllib.request.urlopen(url, context=ctx, timeout=60) as resp:
            data = resp.read()
        with open(dest, "wb") as f:
            f.write(data)
        print(f"[ok  ] saved {len(data):,} bytes -> {dest}")

    print(f"\nDone. Cache dir: {CACHE_DIR}")


if __name__ == "__main__":
    main()
