"""SQLite persistence: every workflow, task, evidence row, answer, calculation and audit event lives here."""
import os, sqlite3, time, json

SCHEMA = """
CREATE TABLE IF NOT EXISTS documents(id INTEGER PRIMARY KEY, name TEXT, role TEXT, kind TEXT, path TEXT, url TEXT,
  sha256 TEXT, retrieved_at TEXT, uploaded_at TEXT, workflow_id INTEGER, stats_json TEXT);
CREATE TABLE IF NOT EXISTS chunks(id INTEGER PRIMARY KEY, doc_id INTEGER, ref TEXT, text TEXT, text_hash TEXT, meta_json TEXT);
CREATE INDEX IF NOT EXISTS ix_chunks_doc ON chunks(doc_id);
CREATE TABLE IF NOT EXISTS workflows(id INTEGER PRIMARY KEY, name TEXT, status TEXT, params_json TEXT, created_at TEXT,
  finished_at TEXT, error TEXT, result_json TEXT);
CREATE TABLE IF NOT EXISTS tasks(id INTEGER PRIMARY KEY, workflow_id INTEGER, agent TEXT, seq INTEGER, status TEXT,
  attempt INTEGER DEFAULT 0, reason TEXT, optional INTEGER DEFAULT 0, output_json TEXT, error TEXT,
  t0 REAL, t1 REAL, latency_ms INTEGER, tokens_in INTEGER DEFAULT 0, tokens_out INTEGER DEFAULT 0, cost_usd REAL DEFAULT 0,
  tool_calls INTEGER DEFAULT 0, UNIQUE(workflow_id, agent));
CREATE TABLE IF NOT EXISTS llm_calls(id INTEGER PRIMARY KEY, task_id INTEGER, model TEXT, tokens_in INTEGER, tokens_out INTEGER,
  latency_ms INTEGER, cost_usd REAL, error TEXT, ts TEXT);
CREATE TABLE IF NOT EXISTS tool_calls(id INTEGER PRIMARY KEY, task_id INTEGER, tool TEXT, target TEXT, status TEXT, latency_ms INTEGER, ts TEXT);
CREATE TABLE IF NOT EXISTS metrics(id INTEGER PRIMARY KEY, workflow_id INTEGER, doc_id INTEGER, chunk_id INTEGER, metric_id TEXT,
  value REAL, unit_raw TEXT, unit_known INTEGER, canonical_value REAL, canonical_unit TEXT, year TEXT, facility TEXT,
  boundary TEXT, method TEXT, basis TEXT, confidence REAL, ref TEXT, evidence TEXT, text_hash TEXT);
CREATE INDEX IF NOT EXISTS ix_metrics_wf ON metrics(workflow_id, metric_id);
CREATE TABLE IF NOT EXISTS answers(id INTEGER PRIMARY KEY, workflow_id INTEGER, qid TEXT, row_idx INTEGER, question TEXT,
  metric_id TEXT, map_score REAL, map_note TEXT, year TEXT, facility TEXT, method TEXT, answer TEXT, value REAL, unit TEXT,
  canonical_value REAL, canonical_unit TEXT, status TEXT, confidence REAL, evidence_json TEXT, calc_ids_json TEXT,
  rationale TEXT, review_status TEXT DEFAULT 'pending');
CREATE TABLE IF NOT EXISTS conflicts(id INTEGER PRIMARY KEY, workflow_id INTEGER, metric_id TEXT, year TEXT, scope TEXT,
  dimensions TEXT, values_json TEXT, status TEXT DEFAULT 'open', request TEXT, resolution_json TEXT);
CREATE TABLE IF NOT EXISTS calculations(id INTEGER PRIMARY KEY, workflow_id INTEGER, name TEXT, scope TEXT, year TEXT,
  formula TEXT, inputs_json TEXT, result REAL, unit TEXT, factor_json TEXT, warnings TEXT);
CREATE TABLE IF NOT EXISTS findings(id INTEGER PRIMARY KEY, workflow_id INTEGER, framework TEXT, req_id TEXT, title TEXT,
  status TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS approvals(id INTEGER PRIMARY KEY, workflow_id INTEGER, target_type TEXT, target_id INTEGER,
  decision TEXT, reviewer TEXT, note TEXT, ts TEXT);
CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY, workflow_id INTEGER, ts TEXT, actor TEXT, action TEXT, detail TEXT);
"""

def path():
    return os.getenv("ESG_DB", "data/esg.db")

def connect():
    p = path()
    os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
    c = sqlite3.connect(p, timeout=30, check_same_thread=False)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    return c

def init():
    c = connect(); c.executescript(SCHEMA); c.commit(); c.close()

def q(sql, args=()):
    c = connect()
    try:
        return [dict(r) for r in c.execute(sql, args).fetchall()]
    finally:
        c.close()

def one(sql, args=()):
    r = q(sql, args)
    return r[0] if r else None

def x(sql, args=()):
    c = connect()
    try:
        cur = c.execute(sql, args); c.commit(); return cur.lastrowid
    finally:
        c.close()

def many(sql, rows):
    c = connect()
    try:
        c.executemany(sql, rows); c.commit()
    finally:
        c.close()

def now():
    return time.strftime("%Y-%m-%dT%H:%M:%S")

def audit(wid, actor, action, detail=""):
    x("INSERT INTO audit(workflow_id,ts,actor,action,detail) VALUES(?,?,?,?,?)",
      (wid, now(), actor, action, detail if isinstance(detail, str) else json.dumps(detail)))

def schema_sql():
    return SCHEMA
