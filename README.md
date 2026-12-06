# Evidence Desk — ESG Sustainability Intelligence Platform

> **Every number needs a passport.** A multi-agent system that auto-fills ESG questionnaires and stamps each answer with where it came from, how it was derived, and who approved it. Missing data stays missing. Conflicting data is escalated, never silently picked.

Target domain: BRSR · GRI · IFRS S1/S2 · ESRS · GHG Protocol (BRSR + GRI requirement maps ship in `app/frameworks.json`; add others as JSON).

## Architecture

```mermaid
flowchart LR
  UI[Dashboard<br/>ui/index.html] <--> API[FastAPI<br/>app/main.py]
  API --> ENG[Orchestrator engine<br/>retry · resume · audit]
  ENG --> P[planner] --> DX[document_extraction] --> MAP[esg_mapping] --> R[research] --> WS[web_search] --> WSC[web_scraping]
  WSC --> RAG[rag] --> CALC[calculation] --> COMP[compliance] --> VER[verification] --> REP[report]
  DX & WSC & RAG & CALC & VER --> DB[(SQLite<br/>schema.sql)]
  ENG -.optional.-> LLM[Anthropic API<br/>token/cost tracked]
```

| # | Agent | Job | Deterministic? |
|---|---|---|---|
| 1 | orchestrator | runs the plan, retries with backoff, degrades optional steps, resumes after failure | yes |
| 2 | planner | picks the agents the inputs require, with reasons | yes |
| 3 | research | finds metrics with no evidence, drafts look-ups | yes |
| 4 | web_search | queries, records URL/title/timestamp | tool |
| 5 | web_scraping | robots.txt + rate limit, pagination, optional JS render (`ESG_JS_RENDER=1`), PDFs | tool |
| 6 | document_extraction | PDF (OCR fallback), multi-sheet Excel (merged/hidden/uncached cells), Word, text → referenced facts | yes |
| 7 | esg_mapping | question → metric without fixed columns/wording (alias match + hybrid similarity, LLM only for ambiguity) | mostly |
| 8 | rag | hybrid BM25 + char-n-gram TF-IDF (optional embeddings), period/facility filters, primary vs secondary, duplicate-evidence collapse | yes |
| 9 | calculation | Scope 1, Scope 2 (location/market), intensity; unit conversion; versioned factors; **no LLM math** | yes |
| 10 | compliance | applicability → materiality → *missing disclosure* vs *non-compliant* (constraint violations) | yes |
| 11 | verification | conflicts by value/unit/boundary/actual-vs-estimated/method/period, grounding checks, pass rate | yes |
| 12 | report | filled questionnaire (answer + source + status), markdown audit report, scorecard | yes (LLM summary optional) |

Design rules enforced in code: no hardcoded answers or templates; every fact stores `doc, page/line or Sheet!Cell, evidence text`; conflicts need a written justification to resolve; calculations store formula + inputs + factor; every action lands in `audit`.

## Run locally

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt            # optional OCR: apt install tesseract-ocr poppler-utils && pip install pytesseract pdf2image
cp .env.example .env                       # ANTHROPIC_API_KEY is optional
uvicorn app.main:app --reload              # dashboard at http://localhost:8000
```

Docker: `docker compose up --build`. Cloud: `render.yaml` is included (any Docker host works; mount a volume at `/srv/data`).

| Variable | Default | Purpose |
|---|---|---|
| `ANTHROPIC_API_KEY` | – | enables LLM disambiguation + grounded executive summary |
| `ESG_LLM_MODEL` | `claude-sonnet-5-5` | model |
| `ESG_PRICE_IN_PER_MTOK` / `ESG_PRICE_OUT_PER_MTOK` | 3 / 15 | cost tracking |
| `ESG_DB` | `data/esg.db` | SQLite path |
| `ESG_MAX_RETRIES` | 3 | per-agent retries |
| `ESG_FACTORS` | `app/factors.json` | emission-factor file |
| `ESG_EMBED=1` | off | dense embeddings (needs `sentence-transformers`) |
| `ESG_JS_RENDER=1` | off | Playwright rendering for JS-only pages |

## Demo script (maps to the required video)
1. **New workflow** → upload `eval/sample/questionnaire.xlsx` + the other sample files (run `python eval/make_sample_data.py` first), period `FY2023-24` → Start.
2. **Workflow monitor** → live timeline, retries, tokens, cost.
3. **Questionnaire** → open evidence on Q1 (MWh + kWh reconciled, duplicate collapsed), Q4 (calculated, factor warning), Q10 (missing disclosure ≠ non-compliance).
4. **Conflicts** → headcount (boundary), water (actual vs estimated), Scope 1 (reported vs calculated). Resolve one with a justification.
5. **Calculations / Compliance / Audit trail**.
6. **Failure recovery** → new workflow with *Chaos test → calculation fails*; it stops, finished agents stay done; click **Resume**. Or *rag fails twice* to show automatic retry.

## Tests and accuracy

```bash
pytest -q                       # 9 tests: units, extraction, real-PDF layouts, layout detection, full workflow, conflict resolution API, retry, resume
python eval/run_eval.py [dir]   # accuracy on any dir holding evidence files + questionnaire + ground_truth.json
```

### Accuracy on a real report

Evaluated on the **Infosys Integrated Annual Report 2023-24 (BRSR section)** against a hand-labelled answer key
(`eval/real_template/ground_truth.json`: 23 facts and 13 questions, written from the PDF text, not from platform output).
Run it yourself: `python eval/run_eval.py eval/sample/real_evidence`.

| Metric | First run (extractor had not seen this report) | After layout fixes |
|---|---|---|
| Extraction accuracy | 0.48 (11/23 facts) | 0.87 (20/23) |
| Auto-fill accuracy | 0.46 (6/13 answers) | 1.00 (13/13) |
| Evidence coverage | 1.00 | 1.00 |
| Validation pass rate | 0.88 | 0.98 |

The first column is an independent test. The fixes (table rows split across lines, the stray "2" of CO2, footnoted values,
sub-population tables, gender columns) were then written from this same document, so the second column is a **tuned result, not an
independent one**. A second company's report is the right independent test.

Known misses on this report: total waste (the row is labelled only "Total (A+B+...)") and the FY2023 headcount (a column-position issue).

### Regression test on synthetic data

`python eval/make_sample_data.py` builds a stress corpus (merged cells, hidden sheet, MWh/kWh mismatch, duplicate sentences,
injected conflicts). It scores 13/13 on facts and answers and is used only to catch regressions. It does not show that the system generalises.

## Known limits (be upfront about these)
- **Emission factors are placeholders** (`verified:false`; every calculation shows a warning). Replace with CEA / DEFRA / IPCC values and set `verified:true`.
- Text extraction is rule + taxonomy based (`app/metrics.json`, 17 metrics). Extending coverage = adding aliases/units, not code. Complex PDF tables and scanned pages rely on pdfplumber/OCR quality.
- Facility rows are summed only when no company-level total exists; a total that disagrees with the facility sum is raised as a conflict.
- Default retrieval is lexical + character n-gram; set `ESG_EMBED=1` for dense embeddings.
- Web search uses DuckDuckGo HTML results (may rate-limit); scraping honours robots.txt. Failure of web steps degrades gracefully.
- Chaos-test injection is a reliability test hook, not a mock: the real agent code runs on every non-injected attempt.
- Auth, multi-tenancy and PostgreSQL are out of scope (the SQL in `schema.sql` is portable).

## Submission checklist
- [ ] Public GitHub repo (this folder) · [ ] Deployed URL · [ ] Demo video link (script above) · [ ] README scores from **real** data · [ ] All submitted via the Google Form before **08.12.2026, 12:00 PM**
