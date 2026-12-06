"""Runs a full workflow on a directory (evidence files + questionnaire + ground_truth.json) and reports accuracy scores."""
import os, sys, json, math, glob, time, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
d = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(__file__), "sample")
os.environ.setdefault("ESG_DB", os.path.join(tempfile.mkdtemp(), "eval.db"))
from app import db, engine
import app.agents  # noqa
db.init(); gt = json.load(open(os.path.join(d, "ground_truth.json")))
def add(p, role):
    return db.x("INSERT INTO documents(name,role,kind,path,sha256,uploaded_at) VALUES(?,?,?,?,?,?)", (os.path.basename(p), role, "primary", p, "", db.now()))
qid = add(os.path.join(d, gt["questionnaire"]), "questionnaire")
ev = [add(p, "evidence") for p in sorted(glob.glob(os.path.join(d, "*"))) if p.lower().endswith((".pdf", ".xlsx", ".docx", ".txt")) and os.path.basename(p) != gt["questionnaire"]]
wid = engine.create_workflow("eval", {"questionnaire_id": qid, "doc_ids": ev, "period": gt.get("period", ""), "frameworks": ["BRSR", "GRI"]})
t0 = time.time(); engine.run_workflow(wid); dt = time.time() - t0
close = lambda a, b: math.isclose(a, b, rel_tol=0.01, abs_tol=1e-6)
M = db.q("SELECT * FROM metrics WHERE workflow_id=?", (wid,))
hit = sum(any(m["metric_id"] == f["metric_id"] and m["year"] == f["year"] and (m["facility"] or None) == f["facility"] and close(m["canonical_value"], f["canonical_value"]) for m in M) for f in gt["facts"])
A = {a["qid"]: a for a in db.q("SELECT * FROM answers WHERE workflow_id=?", (wid,))}
ok = 0; detail = {}
for k, e in gt["answers"].items():
    a = A.get(k); good = bool(a) and a["status"] == e["status"] and ("value" not in e or (a["canonical_value"] is not None and close(a["canonical_value"], e["value"])))
    ok += good; detail[k] = {"expected": e, "got": {"status": a["status"], "value": a["canonical_value"]} if a else None, "pass": good}
filled = [a for a in A.values() if a["status"] in ("answered", "calculated")]
cov = sum(1 for a in filled if json.loads(a["evidence_json"] or "[]") or json.loads(a["calc_ids_json"] or "[]")) / max(len(filled), 1)
ver = json.loads(db.one("SELECT output_json FROM tasks WHERE workflow_id=? AND agent='verification'", (wid,))["output_json"])
res = {"dataset": d, "wall_time_s": round(dt, 2), "extraction_accuracy": round(hit / len(gt["facts"]), 3), "autofill_accuracy": round(ok / len(gt["answers"]), 3),
       "evidence_coverage": round(cov, 3), "validation_pass_rate": ver["pass_rate"], "facts_found": f"{hit}/{len(gt['facts'])}", "answers_correct": f"{ok}/{len(gt['answers'])}"}
print(json.dumps(res, indent=1)); json.dump({"scores": res, "detail": detail}, open(os.path.join(d, "eval_result.json"), "w"), indent=1)
for k, v in detail.items():
    if not v["pass"]: print("MISS", k, v)
