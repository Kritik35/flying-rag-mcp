import os, pathlib, sys, yaml
cfg_path = pathlib.Path(sys.argv[1])
alias = pathlib.Path("C:/RAG_Acer/repos/flying-rag-mcp/config.yaml")
cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8-sig"))
db = pathlib.Path(cfg["storage"]["metadata_db"])
lance = pathlib.Path(cfg["storage"]["lancedb_path"]) / "documents_1024.lance" / "_versions"
tables = pathlib.Path(cfg["tables"]["parquet_dir"])
sys.exit(0 if os.path.samefile(alias, cfg_path) and db.is_file() and db.stat().st_size and lance.is_dir() and any(lance.iterdir()) and tables.is_dir() else 1)
