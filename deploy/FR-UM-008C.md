# FlyingRAG Acer retrieval release FR-UM-008C

Private deployment source commit fbff05dcb4e8507a2de1ddae60cbafec03fb07a3. This publication carries the application source, tests and launchers from that commit. The Acer data, local paths, credentials and operational history are maintained separately.

Use the signed Acer CPython 3.12.16 environment with SQLite 3.54.1, MCP 2.3.0 and LanceDB 0.39.0. Package sources and platform-specific wheel hashes are pinned in requirements-acer-008c.txt. With the matching Windows runtime, install in a separate environment using python -m pip install --require-hashes -r deploy/requirements-acer-008c.txt. Provision the model, query corpus, SQLite metadata, protected loopback credentials and site configuration from the operator's verified backup.

The optional numeric alpha argument uses automatic query routing when omitted. Explicit weights retain their original meaning. Missing requested clauses, documents or numerical evidence are reported as partial results. An unconfirmed numerical condition is not proof of absence from the corpus. Known retrieval misses and false confidence remain.

To deploy on a qualified Acer, drain P2, stop it, select the accepted source tree and start the existing logon launcher. Verify tools/list, an uncached request, database identity, read-only mutations policy and operator pause. Roll back the source and launcher to the previously tested release on failed acceptance. Corpus migration and index maintenance are outside this release.

## ASUS: единая установка P2

Релиз ASUS наследует квалифицированный поиск и сериализацию b9470c6.
Рабочие SQLite и LanceDB находятся в data/. Одна среда local/runtime/p2
использует CPython 3.12.16 из local/runtime/python, SQLite 3.54.1,
MCP 2.3.0 и LanceDB 0.39.0. Состав среды закреплён в
deploy/requirements-asus-p2.lock.

Контроллер запускается из рабочего корня:

    .\local\runtime\p2\Scripts\python.exe -I -B deploy\asus_service.py status
    .\local\runtime\p2\Scripts\python.exe -I -B deploy\asus_service.py restart

Тот же контроллер запускается при входе в Windows. P2 обслуживает loopback
HTTP с Compact JSON. Для stdio передайте rag_server/stdio_bridge.py параметры
--url http://127.0.0.1:38093/mcp и --token-file с путём до локального файла
токена. Токен хранится в local/p2-state. Контроллер проверяет, что root
config.yaml указывает на рабочую пару data/metadata.db и data/lancedb.

Единственный watcher живёт в P2, держит отдельную блокировку наблюдателя и
запускает indexer.py той же средой. Большие файлы попадают в отложенную
очередь на 02:00 по местному времени. При штатном завершении сервис досылает
принятые запросы, затем завершает очередь watcher. Обновления документов
сериализованы общей блокировкой писателя. Оператор может запускать indexer.py
на отдельном согласованном пути. Клиентские подключения используют токен
чтения. После нормальной записи новых строк LanceDB включает их в FTS
до очередного штатного обслуживания индекса.
