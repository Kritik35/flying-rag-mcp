# FlyingRAG Acer retrieval release FR-UM-008C

Private deployment source commit fbff05dcb4e8507a2de1ddae60cbafec03fb07a3. This publication carries the application source, tests and launchers from that commit. The Acer data, local paths, credentials and operational history are maintained separately.

Use the signed Acer CPython 3.12.16 environment with SQLite 3.54.1, MCP 2.3.0 and LanceDB 0.39.0. Package sources and platform-specific wheel hashes are pinned in requirements-acer-008c.txt. With the matching Windows runtime, install in a separate environment using python -m pip install --require-hashes -r deploy/requirements-acer-008c.txt. Provision the model, query corpus, SQLite metadata, protected loopback credentials and site configuration from the operator's verified backup.

The optional numeric alpha argument uses automatic query routing when omitted. Explicit weights retain their original meaning. Missing requested clauses, documents or numerical evidence are reported as partial results. An unconfirmed numerical condition is not proof of absence from the corpus. Known retrieval misses and false confidence remain.

To deploy on a qualified Acer, drain P2, stop it, select the accepted source tree and start the existing logon launcher. Verify tools/list, an uncached request, database identity, read-only mutations policy and operator pause. Roll back the source and launcher to the previously tested release on failed acceptance. Corpus migration and index maintenance are outside this release.
