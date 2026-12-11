This folder holds tiktoken's cl100k_base vocabulary, so indexing works without
internet. The file name is the SHA-1 of its download URL, which is the name
tiktoken looks for in TIKTOKEN_CACHE_DIR. tiktoken checks its SHA-256 on load.

To add or refresh it, run from the repository root:

    python scripts/bundle_tiktoken_vocab.py

The script takes the copy tiktoken has already cached on this machine, or
downloads it, checks the hash and writes it here. See chunker/vocab.py.
