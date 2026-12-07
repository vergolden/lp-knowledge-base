#!/usr/bin/env python3
"""Start an isolated, temporary web demo with synthetic documents."""
import json
from pathlib import Path
import sys
import tempfile

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'app'))
import server

with tempfile.TemporaryDirectory(prefix='homework_kb_comparison_') as tmp:
    server.DB=str(Path(tmp)/'benchmark.db')
    server.init()
    for line in (ROOT/'tests_data/kb_documents.jsonl').read_text(encoding='utf-8').splitlines():
        if line.strip(): server.add_document(json.loads(line))
    http=server.ThreadingHTTPServer(('127.0.0.1',0),server.Handler)
    print(f'Учебная база с пятью документами: http://127.0.0.1:{http.server_port}',flush=True)
    try: http.serve_forever()
    except KeyboardInterrupt: pass
    finally: http.server_close()
