"""The cl100k_base vocabulary, from the repository instead of the internet.

Chunk sizes and the reranker's document budget are counted with tiktoken's
cl100k_base. tiktoken does not ship the vocabulary: on first use it downloads
it from openaipublic.blob.core.windows.net and caches it. On a machine without
internet the first indexing run therefore failed before a single file was read.

The file is kept in chunker/vocab/ under the name tiktoken gives its cache
entry (the SHA-1 of the download URL), and TIKTOKEN_CACHE_DIR points there.
tiktoken still checks the file against the SHA-256 it expects, so a damaged
or substituted file is rejected rather than used. The encoding is the same as
the downloaded one, so chunk boundaries do not change.

scripts/bundle_tiktoken_vocab.py puts the file in place.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

VOCAB_DIR = Path(__file__).resolve().parent / "vocab"
CL100K_URL = "https://openaipublic.blob.core.windows.net/encodings/cl100k_base.tiktoken"
# The hash tiktoken itself checks (tiktoken_ext/openai_public.py).
CL100K_SHA256 = "223921b76ee99bde995b7ff738513eef100fb51d18c93597a113bcffe865b2a7"
CACHE_NAME = hashlib.sha1(CL100K_URL.encode()).hexdigest()


def bundled_path() -> Path:
    return VOCAB_DIR / CACHE_NAME


def use_bundled_vocab() -> bool:
    """Point tiktoken at the bundled vocabulary when it is there.

    An explicit TIKTOKEN_CACHE_DIR is left alone: the operator chose it.
    Returns True when the bundled file is the one tiktoken will read.
    """
    if os.environ.get("TIKTOKEN_CACHE_DIR"):
        return Path(os.environ["TIKTOKEN_CACHE_DIR"]).resolve() == VOCAB_DIR
    if not bundled_path().is_file():
        return False
    os.environ["TIKTOKEN_CACHE_DIR"] = str(VOCAB_DIR)
    return True
