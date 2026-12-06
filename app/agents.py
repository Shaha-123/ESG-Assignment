"""The 12 agents. Each is a registered function with declared I/O schema and tools; all state is persisted in SQLite."""
import json, os, re, time, hashlib, urllib.parse, urllib.robotparser
from . import db
from .engine import agent, REGISTRY
from .extract import (load_any, facts_from_chunk, text_hash, METRICS, TAX, best_alias, years_in, facility_in, qualifiers,
                      parse_questionnaire, lines_to_chunks)
from .rag import Index
from .resolve import resolve, independent, dimensions
from .units import canonical_unit

UPLOADS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "uploads")
FRAMEWORKS = json.load(open(os.path.join(os.path.dirname(__file__), "frameworks.json")))

def _factors():
    return json.load(open(os.getenv("ESG_FACTORS", os.path.join(os.path.dirname(__file__), "factors.json"))))

def period_of(params):
    ys = years_in(params.get("period") or ""); return ys[0] if ys else None

def wf_docs(wid, params):
    ids = params.get("doc_ids") or []
    rows = db.q(f"SELECT * FROM documents WHERE id IN ({','.join('?' * len(ids))})", ids) if ids else []
    return rows + db.q("SELECT * FROM documents WHERE workflow_id=?", (wid,))

def ensure_chunks(doc, doc_year):
    if db.one("SELECT 1 x FROM chunks WHERE doc_id=? LIMIT 1", (doc["id"],)):
        return json.loads(doc["stats_json"] or "{}")
    chunks, warn, stats = load_any(doc["path"], doc_year)
    db.many("INSERT INTO chunks(doc_id,ref,text,text_hash,meta_json) VALUES(?,?,?,?,?)",
            [(doc["id"], c["ref"], c["text"], text_hash(c["text"]), json.dumps(c["meta"])) for c in chunks])
    stats.update(chunks=len(chunks), warnings=warn)
    db.x("UPDATE documents SET stats_json=? WHERE id=?", (json.dumps(stats), doc["id"])); return stats

def store_facts(wid, doc, doc_year):
    db.x("DELETE FROM metrics WHERE workflow_id=? AND doc_id=?", (wid, doc["id"]))
    rows = []
    for c in db.q("SELECT * FROM chunks WHERE doc_id=?", (doc["id"],)):
        for f in facts_from_chunk(c["text"], json.loads(c["meta_json"]), c["ref"], doc_year):
            rows.append((wid, doc["id"], c["id"], f["metric_id"], f["value"], f["unit_raw"], f["unit_known"], f["canonical_value"],
                         f["canonical_unit"], f["year"], f["facility"], f["boundary"], f["method"], f["basis"], f["confidence"],
                         f["ref"], f["evidence"], text_hash(f["evidence"])))
    db.many("INSERT INTO metrics(workflow_id,doc_id,chunk_id,metric_id,value,unit_raw,unit_known,canonical_value,canonical_unit,year,facility,boundary,method,basis,confidence,ref,evidence,text_hash) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    return len(rows)

def fmt(v, unit):
    s = f"{v:.4g}" if abs(v) < 1 else (f"{v:,.2f}".rstrip("0").rstrip(".") if abs(v) < 1e6 else f"{v:,.0f}")
    return f"{s} {unit}"

# ------------------------------------------------------------------ 1. orchestrator (spec only; logic lives in engine.run_workflow)
@agent("orchestrator", "Runs the plan, tracks task state, retries with backoff, degrades optional steps and resumes after failure.",
       {"workflow_id": "int"}, {"status": "done|failed", "steps": "int"}, ["task_store", "retry_policy", "audit_log"])
def _orchestrator(ctx): return {}

# ------------------------------------------------------------------ 2. planner
@agent("planner", "Chooses which agents are required for the supplied inputs and explains why.",
       {"params": "questionnaire_id?, doc_ids[], web?, frameworks[], period?"}, {"steps": "[{agent, reason, optional}]"}, ["db"])
def planner(ctx):
    p, steps = ctx.params, []
    add = lambda a, why, opt=False: steps.append({"agent": a, "reason": why, "optional": opt})
    docs, has_q, web = p.get("doc_ids") or [], bool(p.get("questionnaire_id")), bool(p.get("web"))
    if not (docs or has_q or web or p.get("urls")):
        raise ValueError("No evidence documents, questionnaire, or web sources supplied")
    if docs: add("document_extraction", f"{len(docs)} evidence document(s) to parse into referenced metric facts")
    if has_q: add("esg_mapping", "questionnaire supplied: map questions to ESG metrics semantically")
    if web or p.get("urls"):
        add("research", "find metrics with no evidence and decide what to look up", True)
        add("web_search", "search sustainability sources for the gaps (robots-aware, rate-limited)", True)
        add("web_scraping", "fetch and extract discovered/seed pages", True)
    add("rag", "hybrid retrieval and evidence-grounded answer assembly")
    add("calculation", "deterministic GHG + intensity calculations from activity data")
    if p.get("frameworks", ["BRSR", "GRI"]): add("compliance", "framework mapping: missing disclosure vs non-compliance")
    add("verification", "conflict detection, duplicate-evidence handling and grounding checks")
    add("report", "export filled questionnaire, audit report and scorecard")
    return {"steps": steps}

# ------------------------------------------------------------------ 3. document extraction
@agent("document_extraction", "Parses PDF/Excel/Word/text (OCR when available) into referenced chunks and normalised metric facts.",
       {"doc_ids": "int[]"}, {"documents": "[{name, chunks, facts, warnings}]"}, ["pdfplumber", "pypdf", "openpyxl", "python-docx", "tesseract?"])
def document_extraction(ctx):
    out, yr = [], period_of(ctx.params)
    for d in [d for d in wf_docs(ctx.wid, ctx.params) if d["role"] == "evidence"]:
        stats = ctx.tool("extract", d["name"], ensure_chunks, d, yr)
        n = store_facts(ctx.wid, d, yr)
        out.append({"doc_id": d["id"], "name": d["name"], "chunks": stats.get("chunks"), "facts": n, "warnings": stats.get("warnings", [])})
    db.audit(ctx.wid, "document_extraction", "facts_extracted", {"documents": len(out), "facts": sum(o["facts"] for o in out)})
    return {"documents": out}

# ------------------------------------------------------------------ 4. ESG mapping (semantic, no fixed columns)
@agent("esg_mapping", "Maps free-form questionnaire questions to ESG metrics using alias match + hybrid similarity (+LLM for ambiguity).",
       {"questionnaire_id": "int"}, {"questions": "int", "mapped": "int", "ambiguous": "int"}, ["hybrid_index", "llm?"])
def esg_mapping(ctx):
    doc = db.one("SELECT * FROM documents WHERE id=?", (ctx.params["questionnaire_id"],))
    qs = ctx.tool("parse_questionnaire", doc["name"], parse_questionnaire, doc["path"])
    db.x("DELETE FROM answers WHERE workflow_id=?", (ctx.wid,))
    midx = Index([{"text": f"{m['name']} {' '.join(m['aliases'])} {m['description']}", "meta": {}, "doc_id": None, "mid": m["id"]} for m in TAX])
    mapped = amb = 0
    for it in qs["items"]:
        q = it["question"]; hit = best_alias(q); dense, _ = midx.scores(q)
        order = sorted(range(len(TAX)), key=lambda i: -dense[i]); top, second = dense[order[0]], dense[order[1]]
        mid, score, note = None, 0.0, ""
        if hit: mid, score, note = hit[0], 1.0, "alias match"
        elif top >= 0.22 and top - second >= 0.03: mid, score, note = TAX[order[0]]["id"], float(top), "semantic similarity"
        elif top >= 0.18:
            amb += 1; cands = [TAX[i]["id"] for i in order[:4]]
            ans = ctx.llm.complete(ctx.task_id, "Pick the single ESG metric id that the question asks for, or NONE. Output only the id.",
                                   f"Question: {q}\nCandidates: " + "; ".join(f"{c} ({METRICS[c]['name']})" for c in cands)) if ctx.llm.available else None
            if ans and ans.strip() in cands: mid, score, note = ans.strip(), 0.7, "LLM disambiguation"
            else: mid, score, note = cands[0], float(top), "low-confidence similarity (needs review)"
        mapped += bool(mid)
        ys = years_in(q); _, method, _ = qualifiers(q)
        db.x("INSERT INTO answers(workflow_id,qid,row_idx,question,metric_id,map_score,map_note,year,facility,method,status) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
             (ctx.wid, it["qid"], it["row"], q, mid, round(score, 3), note, ys[0] if ys else period_of(ctx.params), facility_in(q), method, "mapped"))
    return {"questions": len(qs["items"]), "mapped": mapped, "ambiguous": amb, "layout": {k: qs[k] for k in ("sheet", "q_col", "a_col", "id_col")}}

# ------------------------------------------------------------------ 5. research
@agent("research", "Finds evidence gaps (metrics needed but undocumented) and plans targeted web look-ups.",
       {"answers": "db", "frameworks": "str[]"}, {"gaps": "str[]", "queries": "str[]", "seed_urls": "str[]"}, ["db"])
def research(ctx):
    need = {r["metric_id"] for r in db.q("SELECT DISTINCT metric_id FROM answers WHERE workflow_id=? AND metric_id IS NOT NULL", (ctx.wid,))}
    for fw in ctx.params.get("frameworks", ["BRSR", "GRI"]):
        need |= {r["metric"] for r in FRAMEWORKS.get(fw, {}).get("requirements", [])}
    have = {r["metric_id"] for r in db.q("SELECT DISTINCT metric_id FROM metrics WHERE workflow_id=?", (ctx.wid,))}
    gaps = sorted(need - have); co, per = ctx.params.get("company", ""), ctx.params.get("period", "")
    queries = ctx.params.get("queries") or [f"{co} {METRICS[g]['name']} {per} sustainability report" for g in gaps[:5]]
    return {"gaps": gaps, "queries": queries[:5], "seed_urls": ctx.params.get("urls") or []}

# ------------------------------------------------------------------ 6. web search
UA = "ESG-Platform-Bot/1.0 (+research; respects robots.txt)"
_last = {}
def polite(host, gap=1.5):
    w = _last.get(host, 0) + gap - time.time()
    if w > 0: time.sleep(w)
    _last[host] = time.time()

@agent("web_search", "Searches the web for sustainability evidence; records query, URL, title and retrieval timestamp.",
       {"queries": "str[]"}, {"results": "[{query,url,title,retrieved_at}]"}, ["duckduckgo_html", "requests"])
def web_search(ctx):
    import requests
    from bs4 import BeautifulSoup
    r = db.one("SELECT output_json FROM tasks WHERE workflow_id=? AND agent='research'", (ctx.wid,))
    queries = json.loads(r["output_json"]).get("queries", []) if r and r["output_json"] else []
    results = []
    for qy in queries:
        polite("duckduckgo.com")
        resp = ctx.tool("http_get", qy, requests.get, "https://html.duckduckgo.com/html/", params={"q": qy}, headers={"User-Agent": UA}, timeout=20)
        resp.raise_for_status()
        for a in BeautifulSoup(resp.text, "html.parser").select("a.result__a")[:3]:
            href = a.get("href", ""); u = urllib.parse.parse_qs(urllib.parse.urlparse(href).query).get("uddg", [href])[0]
            results.append({"query": qy, "url": u, "title": a.get_text(strip=True), "retrieved_at": db.now()})
    return {"results": results}

# ------------------------------------------------------------------ 7. web scraping
_robots = {}
def allowed(url):
    p = urllib.parse.urlparse(url); base = f"{p.scheme}://{p.netloc}"
    if base not in _robots:
        rp = urllib.robotparser.RobotFileParser(); rp.set_url(base + "/robots.txt")
        try: rp.read()
        except Exception: rp = None
        _robots[base] = rp
    return True if _robots[base] is None else _robots[base].can_fetch(UA, url)

def fetch_page(url):
    import requests
    polite(urllib.parse.urlparse(url).netloc)
    r = requests.get(url, headers={"User-Agent": UA}, timeout=25); r.raise_for_status(); return r

@agent("web_scraping", "Fetches pages/PDFs (robots.txt + rate limits, pagination, optional JS rendering) and stores them as secondary evidence.",
       {"urls": "str[]"}, {"fetched": "[{url,doc_id,pages,facts}]", "blocked": "str[]"}, ["requests", "beautifulsoup4", "playwright?"])
def web_scraping(ctx):
    from bs4 import BeautifulSoup
    r = db.one("SELECT output_json FROM tasks WHERE workflow_id=? AND agent='research'", (ctx.wid,))
    res = json.loads(r["output_json"]) if r and r["output_json"] else {}
    s = db.one("SELECT output_json FROM tasks WHERE workflow_id=? AND agent='web_search'", (ctx.wid,))
    found = [x["url"] for x in (json.loads(s["output_json"]).get("results", []) if s and s["output_json"] else [])]
    urls = (res.get("seed_urls") or ctx.params.get("urls") or []) + found[:6]
    fetched, blocked, yr = [], [], period_of(ctx.params)
    for url in dict.fromkeys(urls):
        if not allowed(url): blocked.append(url); continue
        text_lines, pages, nxt, path = [], 0, url, None
        while nxt and pages < int(ctx.params.get("max_pages", 3)):
            if not allowed(nxt): blocked.append(nxt); break
            resp = ctx.tool("http_get", nxt, fetch_page, nxt)
            if "pdf" in resp.headers.get("content-type", "") or nxt.lower().endswith(".pdf"):
                os.makedirs(UPLOADS, exist_ok=True); path = os.path.join(UPLOADS, "web_" + hashlib.sha1(nxt.encode()).hexdigest()[:10] + ".pdf")
                open(path, "wb").write(resp.content); break
            soup = BeautifulSoup(resp.text, "html.parser")
            for t in soup(["script", "style", "noscript"]): t.decompose()
            body = soup.get_text("\n")
            if len(body.strip()) < 300 and os.getenv("ESG_JS_RENDER") == "1":
                from playwright.sync_api import sync_playwright
                with sync_playwright() as pw:
                    b = pw.chromium.launch(); pg = b.new_page(); pg.goto(nxt, timeout=30000); body = BeautifulSoup(pg.content(), "html.parser").get_text("\n"); b.close()
            text_lines += [f"{l}" for l in body.splitlines()]; pages += 1
            n = soup.select_one("a[rel=next]") or next((a for a in soup.select("a") if a.get_text(strip=True).lower() in ("next", "next ›", "›", "»")), None)
            nxt = urllib.parse.urljoin(nxt, n["href"]) if n and n.get("href") else None
        if path is None:
            os.makedirs(UPLOADS, exist_ok=True); path = os.path.join(UPLOADS, "web_" + hashlib.sha1(url.encode()).hexdigest()[:10] + ".txt")
            open(path, "w", encoding="utf-8").write("\n".join(text_lines))
        sha = hashlib.sha256(open(path, "rb").read()).hexdigest()
        did = db.x("INSERT INTO documents(name,role,kind,path,url,sha256,retrieved_at,uploaded_at,workflow_id) VALUES(?,?,?,?,?,?,?,?,?)",
                   (url[:120], "evidence", "secondary", path, url, sha, db.now(), db.now(), ctx.wid))
        doc = db.one("SELECT * FROM documents WHERE id=?", (did,)); ensure_chunks(doc, yr)
        fetched.append({"url": url, "doc_id": did, "pages": pages, "facts": store_facts(ctx.wid, doc, yr)})
    return {"fetched": fetched, "blocked": blocked}

# ------------------------------------------------------------------ 8. RAG / answer assembly
def _chunks(wid, params):
    docs = {d["id"]: d for d in wf_docs(wid, params) if d["role"] == "evidence"}
    if not docs: return [], docs
    rows = db.q(f"SELECT * FROM chunks WHERE doc_id IN ({','.join('?' * len(docs))})", list(docs))
    return [dict(r, meta=json.loads(r["meta_json"])) for r in rows], docs

@agent("rag", "Hybrid (semantic+keyword) retrieval with period/facility filters; separates primary vs secondary evidence and collapses duplicates.",
       {"answers": "db", "chunks": "db"}, {"answered": "int", "conflicts": "int", "missing": "int", "qualitative": "int"}, ["hybrid_index", "resolver"])
def rag(ctx):
    chunks, docs = _chunks(ctx.wid, ctx.params); idx = Index(chunks); stat = {"answered": 0, "conflicts": 0, "missing": 0, "qualitative": 0}
    def ev(r):
        d = docs.get(r["doc_id"], {}); return {"record_id": r["id"], "doc": d.get("name"), "doc_kind": d.get("kind"), "ref": r["ref"], "text": r["evidence"],
                                              "value": r["value"], "unit": r["unit_raw"], "basis": r["basis"], "confidence": r["confidence"], "facility": r["facility"]}
    for a in db.q("SELECT * FROM answers WHERE workflow_id=?", (ctx.wid,)):
        upd = {}
        if a["metric_id"]:
            res = resolve(ctx.wid, a["metric_id"], a["year"], a["facility"], a["method"])
            seen, evs = set(), []
            for r in res["records"]:
                e = ev(r); e["duplicate_of_earlier"] = r["text_hash"] in seen; seen.add(r["text_hash"]); evs.append(e)
            kinds = {e["doc_kind"] for e in evs}
            if res["status"] == "ok":
                cu = res["unit"]; conf = sum(r["confidence"] for r in res["records"]) / len(res["records"]) + (0.05 if independent(res["records"]) > 1 else 0) - (0.1 if res.get("aggregated") else 0)
                note = "; ".join(res["notes"] + (["only secondary (web) evidence"] if kinds == {"secondary"} else []) + [f"{independent(res['records'])} independent evidence item(s)"])
                upd = dict(status="answered", value=res["value"], unit=cu, canonical_value=res["value"], canonical_unit=cu, answer=fmt(res["value"], cu),
                           confidence=round(min(conf, .99), 2), evidence_json=json.dumps(evs), rationale=note, year=res["year"]); stat["answered"] += 1
            elif res["status"] == "conflict":
                n = sum(len(c["clusters"]) for c in res["conflicts"])
                upd = dict(status="conflict", answer=None, confidence=0, evidence_json=json.dumps(evs), year=res["year"],
                           rationale=f"{n} competing values; not auto-selected; see Conflicts"); stat["conflicts"] += 1
            else:
                hits = idx.search(a["question"], 2, a["year"], a["facility"])
                upd = dict(status="missing_disclosure", answer=None, confidence=0, evidence_json="[]",
                           rationale="No evidence found for this disclosure (absence of data is not non-compliance). " + "; ".join(res["notes"]) +
                           (" Closest passages (not asserted): " + " || ".join(h["ref"] + ": " + h["text"][:80] for h in hits if h["cosine"] > .12) if hits else "")); stat["missing"] += 1
        else:
            hits = [h for h in idx.search(a["question"], 3, a["year"], a["facility"]) if h["cosine"] >= .15]
            if hits:
                upd = dict(status="qualitative_review", answer=hits[0]["text"][:300], confidence=round(min(.6, hits[0]["cosine"] + .2), 2),
                           evidence_json=json.dumps([{"doc": docs[h["doc_id"]]["name"], "doc_kind": docs[h["doc_id"]]["kind"], "ref": h["ref"], "text": h["text"], "cosine": h["cosine"]} for h in hits]),
                           rationale="No metric matched; best retrieved passage returned for human review"); stat["qualitative"] += 1
            else:
                upd = dict(status="missing_disclosure", answer=None, confidence=0, evidence_json="[]", rationale="No matching metric or passage found"); stat["missing"] += 1
        cols = ", ".join(f"{k}=?" for k in upd)
        db.x(f"UPDATE answers SET {cols} WHERE id=?", (*upd.values(), a["id"]))
    return stat

# ------------------------------------------------------------------ 9. calculation (deterministic, no LLM)
@agent("calculation", "Deterministic Scope 1 / Scope 2 (location & market) and intensity calculations with versioned, referenced emission factors.",
       {"metrics": "db", "factors": "factors.json"}, {"years": "str[]", "calculations": "int", "blocked": "[...]"}, ["emission_factor_table", "unit_converter"])
def calculation(ctx):
    fac = _factors(); F = {f["metric"]: f for f in fac["factors"]}
    db.x("DELETE FROM calculations WHERE workflow_id=?", (ctx.wid,)); db.x("DELETE FROM conflicts WHERE workflow_id=? AND scope='calculated_vs_reported'", (ctx.wid,))
    years = sorted({r["year"] for r in db.q("SELECT DISTINCT year FROM metrics WHERE workflow_id=? AND metric_id IN ('fuel_diesel','fuel_natural_gas','energy_electricity','energy_renewable_electricity','energy_nonrenewable_electricity')", (ctx.wid,)) if r["year"]})
    p = period_of(ctx.params)
    if p: years = [y for y in years if y == p]
    blocked, n, calc_by_year = [], 0, {}
    def ins(name, scope, year, formula, inputs, result, unit, factors, warns):
        return db.x("INSERT INTO calculations(workflow_id,name,scope,year,formula,inputs_json,result,unit,factor_json,warnings) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (ctx.wid, name, scope, year, formula, json.dumps(inputs), result, unit, json.dumps(factors), "; ".join(warns)))
    def activity(metric, year):
        r = resolve(ctx.wid, metric, year)
        if r["status"] == "conflict": blocked.append({"metric": metric, "year": year, "reason": "open conflict in input data"}); return None
        return r if r["status"] == "ok" else None
    for y in years:
        s1 = []; ids = {}
        for m in ("fuel_diesel", "fuel_natural_gas"):
            r = activity(m, y)
            if r and m in F:
                f = F[m]; t = r["value"] * f["value"] / 1000
                warns = [] if f["verified"] else [f"UNVERIFIED emission factor {f['id']} ({f['source']})"]
                ids[m] = ins(f"{METRICS[m]['name']} emissions", "1", y, f"{r['value']:,.2f} {r['unit']} × {f['value']} {f['unit']} ÷ 1000 = {t:,.3f} tCO2e",
                             [{"metric": m, "value": r["value"], "unit": r["unit"], "evidence_record_ids": [x["id"] for x in r["records"]]}], t, "tCO2e", f, warns); s1.append(t); n += 1
        if s1:
            ids["s1"] = ins("Scope 1 total (calculated)", "1", y, " + ".join(f"{x:,.3f}" for x in s1) + f" = {sum(s1):,.3f} tCO2e",
                            [{"calculation_ids": [v for k, v in ids.items()]}], sum(s1), "tCO2e", {}, ["partial: only available fuels included"] if len(s1) < 2 else []); n += 1
            calc_by_year.setdefault(y, {})["s1"] = (ids["s1"], sum(s1))
        e = activity("energy_electricity", y)
        if not e:                                                    # company reports renewable / non-renewable separately
            rn_, nr_ = activity("energy_renewable_electricity", y), activity("energy_nonrenewable_electricity", y)
            if rn_ and nr_:
                tot_e = rn_["value"] + nr_["value"]
                did = ins("Total electricity (derived)", "energy", y, f"renewable {rn_['value']:,.0f} kWh + non-renewable {nr_['value']:,.0f} kWh = {tot_e:,.0f} kWh",
                          [{"metric": "energy_renewable_electricity", "value": rn_["value"], "evidence_record_ids": [x["id"] for x in rn_["records"]]},
                           {"metric": "energy_nonrenewable_electricity", "value": nr_["value"], "evidence_record_ids": [x["id"] for x in nr_["records"]]}],
                          tot_e, "kWh", {}, ["derived: company discloses electricity by source, not a single total"])
                e = {"value": tot_e, "unit": "kWh", "records": rn_["records"] + nr_["records"]}; calc_by_year.setdefault(y, {})["elec"] = (did, tot_e); n += 1
        if e and "energy_electricity" in F:
            f = F["energy_electricity"]; loc = e["value"] * f["value"] / 1000; warns = [] if f["verified"] else [f"UNVERIFIED emission factor {f['id']} ({f['source']})"]
            lid = ins("Scope 2 location-based (calculated)", "2", y, f"{e['value']:,.2f} kWh × {f['value']} kgCO2e/kWh ÷ 1000 = {loc:,.3f} tCO2e",
                      [{"metric": "energy_electricity", "value": e["value"], "unit": "kWh", "evidence_record_ids": [x["id"] for x in e["records"]]}], loc, "tCO2e", f, warns); n += 1
            rn = activity("energy_renewable_electricity", y); mk, mw = loc, warns + ["no market-based instruments disclosed: market-based = location-based"]
            if rn: mk, mw = max(e["value"] - rn["value"], 0) * f["value"] / 1000, warns
            mid = ins("Scope 2 market-based (calculated)", "2", y, f"(electricity {e['value']:,.0f} − renewable {rn['value'] if rn else 0:,.0f}) kWh × {f['value']} ÷ 1000 = {mk:,.3f} tCO2e",
                      [{"metric": "energy_electricity", "value": e["value"]}], mk, "tCO2e", f, mw); n += 1
            calc_by_year.setdefault(y, {}).update(s2loc=(lid, loc), s2mkt=(mid, mk))
        cy = calc_by_year.get(y, {})
        if "s1" in cy and "s2loc" in cy:
            tot = cy["s1"][1] + cy["s2loc"][1]
            rev, emp = activity("revenue", y), activity("employees_total", y)
            for den, nm, unit in ((rev, "revenue", "tCO2e per INR crore"), (emp, "employees", "tCO2e per employee")):
                if den and den["value"]:
                    ins(f"Intensity per {nm} (Scope 1+2 location)", "intensity", y, f"{tot:,.3f} tCO2e ÷ {den['value']:,.2f} = {tot / den['value']:,.4f}",
                        [{"metric": den["records"][0]["metric_id"], "value": den["value"]}], tot / den["value"], unit, {}, []); n += 1
        for key, rep_metric in (("s1", "scope1_reported"), ("s2loc", "scope2_reported")):                    # calculated vs reported
            rr = resolve(ctx.wid, rep_metric, y)
            if key in cy and rr["status"] == "ok" and rr["value"] and abs(cy[key][1] - rr["value"]) / rr["value"] > .05:
                db.x("INSERT INTO conflicts(workflow_id,metric_id,year,scope,dimensions,values_json,status,request) VALUES(?,?,?,?,?,?,?,?)",
                     (ctx.wid, rep_metric, y, "calculated_vs_reported", json.dumps(["calculated_vs_reported"]),
                      json.dumps([{"label": "reported", "canonical": rr["value"], "unit": "tCO2e", "refs": [r["ref"] for r in rr["records"]]},
                                  {"label": "calculated", "canonical": cy[key][1], "unit": "tCO2e", "calc_id": cy[key][0]}]), "open",
                      "Reported figure differs >5% from platform calculation: obtain the company's methodology and emission factors, or confirm which boundary was used."))
                db.audit(ctx.wid, "calculation", "conflict_escalated", {"metric": rep_metric, "year": y})
    for a in db.q("SELECT * FROM answers WHERE workflow_id=? AND status='missing_disclosure' AND metric_id IN ('scope1_reported','scope2_reported','energy_electricity')", (ctx.wid,)):
        y = a["year"] if a["year"] in calc_by_year else (sorted(calc_by_year)[-1] if calc_by_year else None)
        key = {"scope1_reported": "s1", "energy_electricity": "elec"}.get(a["metric_id"], "s2mkt" if a["method"] == "market" else "s2loc")
        unit = "kWh" if key == "elec" else "tCO2e"
        if y and key in calc_by_year[y]:
            cid, val = calc_by_year[y][key]; c = db.one("SELECT * FROM calculations WHERE id=?", (cid,))
            db.x("UPDATE answers SET status='calculated', answer=?, value=?, unit=?, canonical_value=?, canonical_unit=?, confidence=0.7, calc_ids_json=?, year=?, rationale=? WHERE id=?",
                 (fmt(val, unit) + " (calculated by platform)", val, unit, val, unit, json.dumps([cid]), y, f"Not reported by company; derived: {c['formula']}. {c['warnings']}", a["id"]))
    return {"years": years, "calculations": n, "blocked": blocked, "factor_set": fac["version"]}

# ------------------------------------------------------------------ 10. compliance
@agent("compliance", "Maps disclosures to frameworks (BRSR/GRI configurable); separates missing disclosure from non-compliance after applicability + materiality.",
       {"frameworks": "str[]", "material_topics": "str[]?"}, {"findings": "int", "by_status": "dict"}, ["frameworks.json", "resolver"])
def compliance(ctx):
    db.x("DELETE FROM findings WHERE workflow_id=?", (ctx.wid,)); y = period_of(ctx.params); mt = ctx.params.get("material_topics") or []
    calc_metrics = {"scope1_reported": "1", "scope2_reported": "2", "energy_electricity": "energy"}; by = {}
    def add(fw, rid, title, status, detail):
        db.x("INSERT INTO findings(workflow_id,framework,req_id,title,status,detail) VALUES(?,?,?,?,?,?)", (ctx.wid, fw, rid, title, status, detail)); by[status] = by.get(status, 0) + 1
    for fw in ctx.params.get("frameworks", ["BRSR", "GRI"]):
        for rq in FRAMEWORKS.get(fw, {}).get("requirements", []):
            if ctx.params.get("not_applicable", {}).get(fw) or rq["id"] in (ctx.params.get("not_applicable_ids") or []):
                add(fw, rq["id"], rq["title"], "not_applicable", "Marked not applicable in workflow parameters"); continue
            if mt and rq["topic"] not in mt and not rq.get("always_material"):
                add(fw, rq["id"], rq["title"], "not_material", f"Topic '{rq['topic']}' not in materiality assessment"); continue
            r = resolve(ctx.wid, rq["metric"], y)
            if r["status"] == "ok": add(fw, rq["id"], rq["title"], "disclosed", f"{fmt(r['value'], r['unit'])} ({r['year']}), {len(r['records'])} evidence record(s)")
            elif r["status"] == "conflict": add(fw, rq["id"], rq["title"], "disclosed_conflicted", "Evidence exists but values conflict; unresolved")
            elif rq["metric"] in calc_metrics and db.one("SELECT 1 x FROM calculations WHERE workflow_id=? AND scope=?", (ctx.wid, calc_metrics[rq["metric"]])):
                add(fw, rq["id"], rq["title"], "calculated_only", "Company has not disclosed; platform could derive it from activity data. Disclosure still missing.")
            else: add(fw, rq["id"], rq["title"], "missing_disclosure", "No evidence supplied. This is a data gap, not a finding of non-compliance. " + "; ".join(r["notes"]))
    for c in FRAMEWORKS["constraints"]:
        a = resolve(ctx.wid, c["a"], y)
        b = resolve(ctx.wid, c["b"], y) if c.get("b") else None
        if a["status"] != "ok" or (b and b["status"] != "ok"): continue
        bad = (a["value"] > b["value"]) if c["op"] == "<=" else not (c["lo"] <= a["value"] <= c["hi"])
        add("DATA-INTEGRITY", c["id"], c["title"], "non_compliant" if bad else "pass",
            f"{c['a']}={a['value']:,.2f}" + (f" vs {c['b']}={b['value']:,.2f}" if b else ""))
    return {"findings": sum(by.values()), "by_status": by}

# ------------------------------------------------------------------ 11. verification
@agent("verification", "Detects conflicts across period/boundary/unit/actual-vs-estimated, handles duplicate evidence, grounds every answer, scores validation pass rate.",
       {"answers": "db", "metrics": "db"}, {"checks_total": "int", "checks_passed": "int", "pass_rate": "float", "conflicts": "int"}, ["resolver", "grounding_checks"])
def verification(ctx):
    db.x("DELETE FROM conflicts WHERE workflow_id=? AND scope!='calculated_vs_reported'", (ctx.wid,))
    docs = {d["id"]: d for d in wf_docs(ctx.wid, ctx.params)}; nconf = 0
    for m in db.q("SELECT DISTINCT metric_id FROM metrics WHERE workflow_id=?", (ctx.wid,)):
        ys = sorted({r["year"] for r in db.q("SELECT DISTINCT year FROM metrics WHERE workflow_id=? AND metric_id=?", (ctx.wid, m["metric_id"])) if r["year"]}) or [None]
        for y in ys:
            res = resolve(ctx.wid, m["metric_id"], y)
            for c in res["conflicts"]:
                def src(cl): return [{"doc": docs.get(r["doc_id"], {}).get("name"), "kind": docs.get(r["doc_id"], {}).get("kind"), "ref": r["ref"], "text": r["evidence"]} for r in cl]
                vals = []
                for i, cl in enumerate([x for x in c["clusters"] if x]):
                    if c["scope"] == "total_vs_facilities" and i == 1:      # second side is the SUM of facility records, not one facility
                        tot = sum(r["canonical_value"] for r in cl)
                        vals.append({"canonical": tot, "unit": cl[0]["canonical_unit"], "reported": f"{tot:,.10g} {cl[0]['canonical_unit']} (sum of {len(cl)} facility records)", "basis": cl[0]["basis"],
                                     "boundary": cl[0]["boundary"], "method": cl[0]["method"], "independent_evidence": independent(cl), "sources": src(cl)})
                    else:
                        vals.append({"canonical": cl[0]["canonical_value"], "unit": cl[0]["canonical_unit"], "reported": f"{cl[0]['value']:,.10g} {cl[0]['unit_raw']}", "basis": cl[0]["basis"],
                                     "boundary": cl[0]["boundary"], "method": cl[0]["method"], "independent_evidence": independent(cl), "sources": src(cl)})
                dims = dimensions([cl for cl in c["clusters"] if cl]); nm = METRICS[m["metric_id"]]["name"]
                db.x("INSERT INTO conflicts(workflow_id,metric_id,year,scope,dimensions,values_json,status,request) VALUES(?,?,?,?,?,?,?,?)",
                     (ctx.wid, m["metric_id"], res["year"], c["scope"], json.dumps(dims), json.dumps(vals), "open",
                      f"Request evidence for '{nm}' ({res['year'] or 'period unspecified'}): a signed/audited source stating one value with explicit boundary, unit and actual-vs-estimated basis. Differences detected: {', '.join(dims)}."))
                db.audit(ctx.wid, "verification", "conflict_escalated", {"metric": m["metric_id"], "year": res["year"], "dimensions": dims}); nconf += 1
    total = passed = 0
    for a in db.q("SELECT * FROM answers WHERE workflow_id=? AND status IN ('answered','calculated','conflict')", (ctx.wid,)):
        evs = json.loads(a["evidence_json"] or "[]"); checks = {}
        checks["has_evidence"] = bool(evs) or bool(json.loads(a["calc_ids_json"] or "[]"))
        if a["status"] == "answered":
            checks["value_grounded_in_evidence"] = all(any(re.sub(r"[, ]", "", f"{e['value']:,.10g}") in re.sub(r"[, ]", "", e["text"]) for e in [x]) for x in evs if x.get("value") is not None) and bool(evs)
            checks["units_recognised"] = all(r["unit_known"] for r in db.q(f"SELECT unit_known FROM metrics WHERE id IN ({','.join('?' * len(evs))})", [e["record_id"] for e in evs])) if evs else False
            checks["reference_resolvable"] = all(db.one("SELECT 1 x FROM metrics m JOIN chunks c ON c.id=m.chunk_id WHERE m.id=?", (e["record_id"],)) for e in evs) if evs else False
            checks["plausible_range"] = a["value"] is not None and a["value"] >= 0 and not (a["canonical_unit"] == "%" and a["value"] > 100)
        if a["status"] == "calculated":
            checks["calculation_traceable"] = bool(db.one("SELECT 1 x FROM calculations WHERE id=?", (json.loads(a["calc_ids_json"])[0],)))
        checks["no_open_conflict"] = a["status"] != "conflict"
        total += len(checks); passed += sum(checks.values()); bad = [k for k, v in checks.items() if not v]
        db.x("UPDATE answers SET rationale=? WHERE id=?", ((a["rationale"] or "") + f" | verification {len(checks) - len(bad)}/{len(checks)}" + (f" failed: {', '.join(bad)}" if bad else ""), a["id"]))
    return {"checks_total": total, "checks_passed": passed, "pass_rate": round(passed / total, 4) if total else None, "conflicts": nconf}

# ------------------------------------------------------------------ 12. report
@agent("report", "Writes the filled questionnaire (with source references), the audit report and the scorecard.",
       {"all": "db"}, {"files": "str[]", "scorecard": "dict"}, ["openpyxl", "llm?"])
def report(ctx):
    import openpyxl, csv
    out_dir = os.path.join(os.path.dirname(UPLOADS), "reports"); os.makedirs(out_dir, exist_ok=True)
    A = db.q("SELECT * FROM answers WHERE workflow_id=? ORDER BY row_idx", (ctx.wid,)); C = db.q("SELECT * FROM conflicts WHERE workflow_id=?", (ctx.wid,))
    K = db.q("SELECT * FROM calculations WHERE workflow_id=?", (ctx.wid,)); Fd = db.q("SELECT * FROM findings WHERE workflow_id=?", (ctx.wid,))
    cnt = {}
    for a in A: cnt[a["status"]] = cnt.get(a["status"], 0) + 1
    filled = [a for a in A if a["status"] in ("answered", "calculated")]
    with_ev = [a for a in filled if json.loads(a["evidence_json"] or "[]") or json.loads(a["calc_ids_json"] or "[]")]
    v = json.loads((db.one("SELECT output_json FROM tasks WHERE workflow_id=? AND agent='verification'", (ctx.wid,)) or {"output_json": "{}"})["output_json"] or "{}")
    score = {"questions": len(A), "status_counts": cnt, "autofill_rate": round(len(filled) / len(A), 3) if A else None,
             "evidence_coverage": round(len(with_ev) / len(filled), 3) if filled else None, "validation_pass_rate": v.get("pass_rate"), "open_conflicts": sum(c["status"] == "open" for c in C)}
    files = []
    q = db.one("SELECT * FROM documents WHERE id=?", (ctx.params.get("questionnaire_id") or -1,))
    if q:
        if q["path"].lower().endswith(".csv"):
            wb = openpyxl.Workbook(); ws = wb.active
            for row in csv.reader(open(q["path"], encoding="utf-8", errors="ignore")): ws.append(row)
        else:
            wb = openpyxl.load_workbook(q["path"]); lay = parse_questionnaire(q["path"]); ws = wb[lay["sheet"]]
        lay = parse_questionnaire(q["path"]); ac, hr = lay["a_col"], lay["header_row"] or 1
        for i, h in enumerate(("Response", "Source reference", "Status")): ws.cell(hr, ac + i).value = ws.cell(hr, ac + i).value or h
        by_row = {a["row_idx"]: a for a in A}
        for r, a in by_row.items():
            evs = json.loads(a["evidence_json"] or "[]")
            src = "; ".join(f"{e.get('doc')} @ {e.get('ref')}" for e in evs[:3]) if evs else ("calc #" + ",".join(map(str, json.loads(a["calc_ids_json"] or "[]"))) if a["calc_ids_json"] else "")
            ws.cell(r, ac).value = a["answer"] if a["answer"] else {"conflict": "CONFLICT – needs evidence", "missing_disclosure": "Not disclosed in supplied evidence"}.get(a["status"], "")
            ws.cell(r, ac + 1).value = src; ws.cell(r, ac + 2).value = a["status"]
        fp = os.path.join(out_dir, f"workflow_{ctx.wid}_filled_questionnaire.xlsx"); wb.save(fp); files.append(fp)
    summary = f"{len(A)} questions: {cnt}. {len(C)} conflict(s) detected, {len(K)} calculation(s), {len(Fd)} framework finding(s)."
    if ctx.llm.available:
        t = ctx.llm.complete(ctx.task_id, "Write a 3-sentence executive summary using ONLY the JSON facts provided. Do not add numbers.", json.dumps({"score": score, "conflicts": [c["metric_id"] for c in C]}))
        summary = t or summary
    L = [f"# ESG Workflow {ctx.wid} report\n", f"Generated {db.now()}\n", f"## Summary\n{summary}\n", f"## Scorecard\n```json\n{json.dumps(score, indent=1)}\n```\n", "## Answers"]
    for a in A:
        L.append(f"- **{a['qid']}** {a['question']}\n  - {a['status']}: {a['answer'] or '—'} (conf {a['confidence']})  \n  - {a['rationale'] or ''}")
        for e in json.loads(a["evidence_json"] or "[]")[:3]: L.append(f"  - evidence: {e.get('doc')} @ {e.get('ref')} — {e.get('text', '')[:120]}")
    L += ["\n## Conflicts"] + [f"- #{c['id']} {c['metric_id']} {c['year']} [{c['scope']}] dims={c['dimensions']} status={c['status']}" for c in C]
    L += ["\n## Calculations"] + [f"- {k['name']} ({k['year']}): {k['formula']} {('⚠ ' + k['warnings']) if k['warnings'] else ''}" for k in K]
    L += ["\n## Framework findings"] + [f"- {f['framework']} {f['req_id']} {f['title']}: **{f['status']}** — {f['detail']}" for f in Fd]
    L += ["\n## Audit trail"] + [f"- {x['ts']} {x['actor']} {x['action']} {x['detail'][:120]}" for x in db.q("SELECT * FROM audit WHERE workflow_id=? ORDER BY id", (ctx.wid,))]
    fp = os.path.join(out_dir, f"workflow_{ctx.wid}_report.md"); open(fp, "w", encoding="utf-8").write("\n".join(L)); files.append(fp)
    return {"files": files, "scorecard": score}
