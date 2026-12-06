"""FastAPI service: uploads, workflows, evidence, approvals, observability, exports. Serves the dashboard at /."""
import os, json, hashlib, shutil
from fastapi import FastAPI, UploadFile, File, Form, HTTPException
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from typing import Optional, List
from . import db, engine
import app.agents  # noqa: registers agents
from .agents import UPLOADS

app = FastAPI(title="ESG Sustainability Intelligence Platform")
db.init()
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

@app.post("/api/documents")
async def upload(files: List[UploadFile] = File(...), role: str = Form("evidence"), kind: str = Form("primary")):
    os.makedirs(UPLOADS, exist_ok=True); out = []
    for f in files:
        data = await f.read(); sha = hashlib.sha256(data).hexdigest()
        path = os.path.join(UPLOADS, f"{sha[:12]}_{os.path.basename(f.filename)}"); open(path, "wb").write(data)
        did = db.x("INSERT INTO documents(name,role,kind,path,sha256,uploaded_at) VALUES(?,?,?,?,?,?)", (f.filename, role, kind, path, sha, db.now()))
        out.append({"id": did, "name": f.filename, "role": role})
    return out

@app.get("/api/documents")
def documents(): return db.q("SELECT id,name,role,kind,url,sha256,uploaded_at,retrieved_at,workflow_id,stats_json FROM documents ORDER BY id DESC")

class WorkflowIn(BaseModel):
    name: str = "ESG workflow"
    questionnaire_id: Optional[int] = None
    doc_ids: List[int] = []
    company: str = ""
    period: str = ""
    frameworks: List[str] = ["BRSR", "GRI"]
    material_topics: List[str] = []
    web: bool = False
    urls: List[str] = []
    queries: List[str] = []
    inject_failure: Optional[dict] = None   # chaos test, e.g. {"agent":"rag","times":2}

@app.post("/api/workflows")
def create(w: WorkflowIn):
    wid = engine.create_workflow(w.name, w.model_dump()); engine.start(wid); return {"id": wid}

@app.get("/api/workflows")
def workflows(): return db.q("SELECT id,name,status,created_at,finished_at,error FROM workflows ORDER BY id DESC")

@app.get("/api/workflows/{wid}")
def workflow(wid: int):
    wf = db.one("SELECT * FROM workflows WHERE id=?", (wid,))
    if not wf: raise HTTPException(404)
    tasks = db.q("SELECT id,agent,seq,status,attempt,reason,optional,error,t0,t1,latency_ms,tokens_in,tokens_out,cost_usd,tool_calls,output_json FROM tasks WHERE workflow_id=? ORDER BY seq", (wid,))
    return {"workflow": dict(wf, params=json.loads(wf["params_json"]), result=json.loads(wf["result_json"] or "null")), "tasks": tasks,
            "totals": {"tokens_in": sum(t["tokens_in"] or 0 for t in tasks), "tokens_out": sum(t["tokens_out"] or 0 for t in tasks),
                       "cost_usd": round(sum(t["cost_usd"] or 0 for t in tasks), 5), "retries": sum(max((t["attempt"] or 1) - 1, 0) for t in tasks),
                       "errors": db.one("SELECT COUNT(*) n FROM audit WHERE workflow_id=? AND action IN ('task_error','workflow_failed')", (wid,))["n"]}}

@app.post("/api/workflows/{wid}/resume")
def resume(wid: int): engine.resume(wid); return {"ok": True}

def _tbl(name):
    return lambda wid: db.q(f"SELECT * FROM {name} WHERE workflow_id=? ORDER BY id", (wid,))
for _n in ("answers", "conflicts", "calculations", "findings", "audit", "approvals", "metrics"):
    app.get(f"/api/workflows/{{wid}}/{_n}")(_tbl(_n))

@app.get("/api/workflows/{wid}/tools")
def tools(wid: int):
    return db.q("SELECT tc.* FROM tool_calls tc JOIN tasks t ON t.id=tc.task_id WHERE t.workflow_id=? ORDER BY tc.id", (wid,))

@app.get("/api/workflows/{wid}/llm")
def llm(wid: int):
    return db.q("SELECT l.* FROM llm_calls l JOIN tasks t ON t.id=l.task_id WHERE t.workflow_id=? ORDER BY l.id", (wid,))

@app.get("/api/agents")
def agents():
    return [{"name": s.name, "description": s.description, "inputs": s.inputs, "outputs": s.outputs, "tools": s.tools} for s in engine.REGISTRY.values()]

class ApprovalIn(BaseModel):
    target_type: str            # answer | conflict
    target_id: int
    decision: str               # approve | reject | resolve
    reviewer: str = "reviewer"
    note: str = ""
    chosen_value_index: Optional[int] = None   # for conflict resolution: index into conflict values

@app.post("/api/workflows/{wid}/approvals")
def approve(wid: int, a: ApprovalIn):
    if a.target_type == "answer":
        if a.decision not in ("approve", "reject"): raise HTTPException(400, "answers: approve|reject")
        db.x("UPDATE answers SET review_status=? WHERE id=? AND workflow_id=?", ("approved" if a.decision == "approve" else "rejected", a.target_id, wid))
    elif a.target_type == "conflict":
        c = db.one("SELECT * FROM conflicts WHERE id=? AND workflow_id=?", (a.target_id, wid))
        if not c: raise HTTPException(404)
        if a.decision != "resolve" or a.chosen_value_index is None or not a.note.strip(): raise HTTPException(400, "resolve needs chosen_value_index and a justification note")
        vals = json.loads(c["values_json"]); ch = vals[a.chosen_value_index]
        db.x("UPDATE conflicts SET status='resolved', resolution_json=? WHERE id=?", (json.dumps({"chosen": ch, "by": a.reviewer, "note": a.note}), c["id"]))
        cu = ch.get("unit") or ""
        db.x("UPDATE answers SET status='answered_resolved', answer=?, value=?, canonical_value=?, review_status='approved', rationale=COALESCE(rationale,'') || ? WHERE workflow_id=? AND metric_id=? AND status='conflict'",
             (f"{ch['canonical']:,.2f} {cu}", ch["canonical"], ch["canonical"], f" | conflict #{c['id']} resolved by {a.reviewer}: {a.note}", wid, c["metric_id"]))
    else: raise HTTPException(400, "target_type")
    db.x("INSERT INTO approvals(workflow_id,target_type,target_id,decision,reviewer,note,ts) VALUES(?,?,?,?,?,?,?)", (wid, a.target_type, a.target_id, a.decision, a.reviewer, a.note, db.now()))
    db.audit(wid, a.reviewer, f"{a.target_type}_{a.decision}", {"id": a.target_id, "note": a.note}); return {"ok": True}

@app.get("/api/workflows/{wid}/export")
def export(wid: int):
    p = os.path.join(ROOT, "data", "reports", f"workflow_{wid}_filled_questionnaire.xlsx")
    if not os.path.exists(p): raise HTTPException(404, "not generated yet")
    return FileResponse(p, filename=os.path.basename(p))

@app.get("/api/workflows/{wid}/report")
def report(wid: int):
    p = os.path.join(ROOT, "data", "reports", f"workflow_{wid}_report.md")
    if not os.path.exists(p): raise HTTPException(404, "not generated yet")
    return PlainTextResponse(open(p, encoding="utf-8").read())

@app.get("/api/health")
def health(): return {"ok": True, "llm": bool(os.getenv("ANTHROPIC_API_KEY"))}

app.mount("/", StaticFiles(directory=os.path.join(ROOT, "ui"), html=True), name="ui")
