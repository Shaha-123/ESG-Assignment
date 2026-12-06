"""Agent registry + orchestration engine: persisted task graph, retries with backoff, optional-step degradation, resume after failure."""
import json, os, time, threading, traceback
from dataclasses import dataclass, field
from typing import Callable
from . import db
from .llm import LLM

MAX_RETRIES = int(os.getenv("ESG_MAX_RETRIES", "3"))

@dataclass
class AgentSpec:
    name: str
    description: str
    inputs: dict
    outputs: dict
    tools: list
    run: Callable = field(repr=False, default=None)

REGISTRY: dict = {}

def agent(name, description, inputs, outputs, tools):
    def deco(fn):
        REGISTRY[name] = AgentSpec(name, description, inputs, outputs, tools, fn); return fn
    return deco

class Ctx:
    def __init__(self, wid, params, task_id, attempt, llm):
        self.wid, self.params, self.task_id, self.attempt, self.llm = wid, params, task_id, attempt, llm
    def tool(self, name, target, fn, *a, **k):
        t0, status = time.time(), "ok"
        try: return fn(*a, **k)
        except Exception: status = "error"; raise
        finally:
            db.x("INSERT INTO tool_calls(task_id,tool,target,status,latency_ms,ts) VALUES(?,?,?,?,?,?)",
                 (self.task_id, name, str(target)[:200], status, int((time.time() - t0) * 1000), db.now()))

class StepFailed(Exception): pass

def create_workflow(name, params):
    wid = db.x("INSERT INTO workflows(name,status,params_json,created_at) VALUES(?,?,?,?)", (name, "queued", json.dumps(params), db.now()))
    db.audit(wid, "user", "workflow_created", {"name": name})
    return wid

def start(wid):
    threading.Thread(target=run_workflow, args=(wid,), daemon=True).start()

def _params(wid): return json.loads(db.one("SELECT params_json FROM workflows WHERE id=?", (wid,))["params_json"])

def _ensure_task(wid, agent_name, seq, reason="", optional=False):
    t = db.one("SELECT * FROM tasks WHERE workflow_id=? AND agent=?", (wid, agent_name))
    if t:
        db.x("UPDATE tasks SET seq=?, reason=?, optional=? WHERE id=?", (seq, reason, int(optional), t["id"])); return t["id"]
    return db.x("INSERT INTO tasks(workflow_id,agent,seq,status,reason,optional) VALUES(?,?,?,?,?,?)", (wid, agent_name, seq, "pending", reason, int(optional)))

def run_agent(wid, name, seq, reason="", optional=False):
    tid = _ensure_task(wid, name, seq, reason, optional)
    t = db.one("SELECT * FROM tasks WHERE id=?", (tid,))
    if t["status"] == "done":
        return json.loads(t["output_json"] or "{}")
    llm = LLM(); last = None
    for k in range(1, MAX_RETRIES + 1):
        attempt = (db.one("SELECT attempt FROM tasks WHERE id=?", (tid,))["attempt"] or 0) + 1
        params = _params(wid)
        db.x("UPDATE tasks SET status='running', attempt=?, t0=?, t1=NULL WHERE id=?", (attempt, time.time(), tid))
        t0 = time.time()
        try:
            inj = params.get("inject_failure") or {}
            if inj.get("agent") == name and attempt <= int(inj.get("times", 1)):
                raise RuntimeError(f"injected fault (chaos test) on attempt {attempt}")
            out = REGISTRY[name].run(Ctx(wid, params, tid, attempt, llm))
            agg = db.one("SELECT COALESCE(SUM(tokens_in),0) ti, COALESCE(SUM(tokens_out),0) to_, COALESCE(SUM(cost_usd),0) c FROM llm_calls WHERE task_id=?", (tid,))
            ntools = db.one("SELECT COUNT(*) n FROM tool_calls WHERE task_id=?", (tid,))["n"]
            db.x("UPDATE tasks SET status='done', output_json=?, error=NULL, t1=?, latency_ms=?, tokens_in=?, tokens_out=?, cost_usd=?, tool_calls=? WHERE id=?",
                 (json.dumps(out, default=str), time.time(), int((time.time() - t0) * 1000), agg["ti"], agg["to_"], agg["c"], ntools, tid))
            db.audit(wid, name, "task_done", {"attempt": attempt}); return out
        except Exception as e:
            last = f"{type(e).__name__}: {e}"
            db.x("UPDATE tasks SET status='retrying', error=?, t1=?, latency_ms=? WHERE id=?", (last[:500], time.time(), int((time.time() - t0) * 1000), tid))
            db.audit(wid, name, "task_error", {"attempt": attempt, "error": last[:300], "trace": traceback.format_exc()[-400:]})
            time.sleep(min(0.4 * k, 1.5))
    db.x("UPDATE tasks SET status=? WHERE id=?", ("skipped" if optional else "failed", tid))
    if optional:
        db.audit(wid, name, "optional_step_degraded", last); return {"degraded": True, "error": last}
    raise StepFailed(f"{name}: {last}")

def run_workflow(wid):
    import app.agents  # noqa: registers agents
    db.x("UPDATE workflows SET status='running', error=NULL WHERE id=?", (wid,))
    oid = _ensure_task(wid, "orchestrator", 0, "drives the plan, retries, resume")
    db.x("UPDATE tasks SET status='running', t0=COALESCE(t0,?) WHERE id=?", (time.time(), oid))
    try:
        plan = run_agent(wid, "planner", 1, "decide which agents are needed for these inputs")
        for i, s in enumerate(plan["steps"], 2):
            run_agent(wid, s["agent"], i, s["reason"], s.get("optional", False))
        summary = json.loads(db.one("SELECT output_json FROM tasks WHERE workflow_id=? AND agent='report'", (wid,))["output_json"])
        db.x("UPDATE tasks SET status='done', output_json=?, t1=? WHERE id=?", (json.dumps({"steps": len(plan["steps"])}), time.time(), oid))
        db.x("UPDATE workflows SET status='done', finished_at=?, result_json=? WHERE id=?", (db.now(), json.dumps(summary), wid))
        db.audit(wid, "orchestrator", "workflow_done", {})
    except Exception as e:
        db.x("UPDATE tasks SET status='failed', error=?, t1=? WHERE id=?", (str(e)[:500], time.time(), oid))
        db.x("UPDATE workflows SET status='failed', error=?, finished_at=? WHERE id=?", (str(e)[:500], db.now(), wid))
        db.audit(wid, "orchestrator", "workflow_failed", str(e)[:300])

def resume(wid):
    """Re-run a failed workflow: finished tasks are skipped, failed ones retried. Injected faults are cleared."""
    p = _params(wid); p["inject_failure"] = None
    db.x("UPDATE workflows SET params_json=? WHERE id=?", (json.dumps(p), wid))
    db.x("UPDATE tasks SET status='pending' WHERE workflow_id=? AND status IN ('failed','retrying','running')", (wid,))
    db.audit(wid, "user", "workflow_resume", {})
    start(wid)
