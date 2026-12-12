"""Put tiktoken's cl100k_base vocabulary into chunker/vocab/.

Uses the copy tiktoken already cached on this machine when there is one,
otherwise downloads it. Either way the SHA-256 must match the one tiktoken
expects, or nothing is written.

    python scripts/bundle_tiktoken_vocab.py
"""
from __future__ import annotations

import hashlib
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from chunker.vocab import CACHE_NAME, CL100K_SHA256, CL100K_URL, bundled_path  # noqa: E402


def _candidates() -> list[Path]:
    dirs = [os.environ.get("TIKTOKEN_CACHE_DIR"), os.environ.get("DATA_GYM_CACHE_DIR"),
            str(Path(tempfile.gettempdir()) / "data-gym-cache")]
    return [Path(d) / CACHE_NAME for d in dirs if d]


def _ok(data: bytes) -> bool:
    return hashlib.sha256(data).hexdigest() == CL100K_SHA256


def main() -> int:
    target = bundled_path()
    if target.is_file() and _ok(target.read_bytes()):
        print(f"already in place: {target}")
        return 0

    data = None
    for path in _candidates():
        if path.is_file() and path.resolve() != target.resolve():
            candidate = path.read_bytes()
            if _ok(candidate):
                print(f"using the local tiktoken cache: {path}")
                data = candidate
                break
    if data is None:
        import urllib.request

        print(f"downloading {CL100K_URL}")
        with urllib.request.urlopen(CL100K_URL, timeout=60) as resp:
            data = resp.read()
        if not _ok(data):
            print("hash mismatch: the downloaded file is not cl100k_base, nothing written")
            return 1

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    print(f"written: {target} ({len(data)} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
