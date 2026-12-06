"""Evidence resolution + conflict logic shared by RAG, Calculation and Verification. Never silently picks between values."""
import math
from . import db

TOL = 0.005  # 0.5% relative tolerance for "same value"

def _cluster(recs):
    recs = sorted(recs, key=lambda r: r["canonical_value"])
    out = []
    for r in recs:
        if out and math.isclose(out[-1][-1]["canonical_value"], r["canonical_value"], rel_tol=TOL, abs_tol=1e-9):
            out[-1].append(r)
        else:
            out.append([r])
    return out

def independent(cluster):
    """Duplicate evidence (identical text, or the same file) counts once."""
    seen, n = set(), 0
    for r in cluster:
        k = r["text_hash"] or r["id"]
        if k not in seen: seen.add(k); n += 1
    return n

def dimensions(clusters):
    reps = [c[0] for c in clusters]
    d = []
    if len({r["unit_raw"] for r in reps}) > 1: d.append("unit")
    if len({r["basis"] for r in reps}) > 1: d.append("actual_vs_estimated")
    if len({r["boundary"] for r in reps}) > 1: d.append("boundary")
    if len({r["method"] for r in reps}) > 1: d.append("method")
    if len({r["year"] for r in reps}) > 1: d.append("period")
    vals = sorted(r["canonical_value"] for r in reps if r["canonical_value"])
    for a, b in zip(vals, vals[1:]):
        ratio = b / a if a else 0
        if ratio > 0 and any(math.isclose(ratio, 10 ** k, rel_tol=0.02) for k in (1, 2, 3, 6)):
            d.append("unit_scale_suspected"); break
    return d or ["value"]

def resolve(wid, metric_id, year=None, facility=None, method=None):
    """Return the resolved state of a metric for a workflow: ok | missing | conflict, with all evidence clusters."""
    rows = db.q("SELECT * FROM metrics WHERE workflow_id=? AND metric_id=?", (wid, metric_id))
    notes = []
    if not rows:
        return {"status": "missing", "records": [], "clusters": [], "conflicts": [], "notes": notes, "year": year}
    if year:
        cand = [r for r in rows if r["year"] == year] or [r for r in rows if not r["year"]]
        if not cand: return {"status": "missing", "records": [], "clusters": [], "conflicts": [], "year": year,
                             "notes": [f"records exist only for other periods: {sorted({r['year'] for r in rows if r['year']})}"]}
        if any(not r["year"] for r in cand): notes.append("some evidence has no stated period")
    else:
        years = sorted({r["year"] for r in rows if r["year"]})
        year = years[-1] if years else None
        cand = [r for r in rows if r["year"] == year] if year else rows
        if len(years) > 1: notes.append(f"no period requested; latest available period {year} used (others: {years[:-1]})")
    if method:
        m = [r for r in cand if r["method"] == method]
        cand = m or [r for r in cand if not r["method"]] or cand
    if facility:
        cand = [r for r in cand if r["facility"] and facility.lower() in r["facility"].lower()]
    totals = [r for r in cand if not r["facility"]]
    facs = [r for r in cand if r["facility"]]
    conflicts, value, used, aggregated = [], None, [], False
    tclusters = _cluster(totals) if totals else []
    if tclusters:
        used += totals
        if len(tclusters) > 1: conflicts.append({"scope": "total", "clusters": tclusters})
        else: value = tclusters[0][0]["canonical_value"]
    fsum, fok = 0.0, bool(facs)
    byfac = {}
    for r in facs: byfac.setdefault(r["facility"].lower(), []).append(r)
    for f, rs in byfac.items():
        cl = _cluster(rs)
        if len(cl) > 1: conflicts.append({"scope": f"facility:{rs[0]['facility']}", "clusters": cl}); fok = False
        else: fsum += cl[0][0]["canonical_value"]
    if facs:
        used += facs
        if value is None and fok: value, aggregated = fsum, True; notes.append(f"aggregated from {len(byfac)} facilities")
        elif value is not None and fok and not math.isclose(value, fsum, rel_tol=0.02):
            conflicts.append({"scope": "total_vs_facilities", "clusters": [totals[:1], facs]}); 
    all_cl = _cluster(used)
    status = "conflict" if conflicts else "ok"
    return {"status": status, "value": None if conflicts else value, "unit": used[0]["canonical_unit"], "records": used,
            "clusters": all_cl, "conflicts": conflicts, "aggregated": aggregated, "notes": notes, "year": year}
