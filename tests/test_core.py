import os, sys, json, time, glob, tempfile, subprocess
os.environ["ESG_DB"] = os.path.join(tempfile.mkdtemp(), "t.db")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import pytest
from fastapi.testclient import TestClient
from app.units import parse_unit, unit_in_text
from app.extract import facts_from_chunk, best_alias, parse_questionnaire
from app import db
from app.main import app

SAMPLE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "eval", "sample")
client = TestClient(app)

@pytest.fixture(scope="session", autouse=True)
def sample():
    subprocess.check_call([sys.executable, os.path.join(os.path.dirname(SAMPLE), "make_sample_data.py"), SAMPLE])

def test_unit_conversion():
    assert parse_unit("MWh in FY23", "energy")[0] == 1000
    assert parse_unit("tonnes of CO2e", "co2e")[0] == 1
    assert parse_unit("lakh", "money")[0] == 0.01
    assert parse_unit("million kWh", "energy")[0] == 1e6
    assert unit_in_text("Electricity (MWh)", "energy")[0] == 1000

def test_text_extraction_years_and_units():
    f = facts_from_chunk("Electricity consumption 1,250,000 kWh 1,100,000 kWh", {"header_years": ["FY2024", "FY2023"]}, "p1:L3")
    assert [(x["year"], x["canonical_value"]) for x in f] == [("FY2024", 1250000), ("FY2023", 1100000)]
    f = facts_from_chunk("FY2023-24 Scope 1 emissions: 1,234 tCO2e (estimated)", {}, "x")
    assert f[0]["value"] == 1234 and f[0]["basis"] == "estimated" and f[0]["year"] == "FY2024"
    assert best_alias("Hazardous waste generated 12 t")[0] == "waste_hazardous"

def test_questionnaire_layout_is_not_hardcoded():
    lay = parse_questionnaire(os.path.join(SAMPLE, "questionnaire.xlsx"))
    assert lay["q_col"] == 2 and lay["a_col"] == 3 and len(lay["items"]) == 13

def _upload(path, role):
    with open(path, "rb") as fh:
        return client.post("/api/documents", files=[("files", (os.path.basename(path), fh.read()))], data={"role": role}).json()[0]["id"]

def _setup(**extra):
    q = _upload(os.path.join(SAMPLE, "questionnaire.xlsx"), "questionnaire")
    ev = [_upload(p, "evidence") for p in glob.glob(SAMPLE + "/*") if p.endswith((".pdf", ".docx")) or p.endswith("operations_data.xlsx")]
    return client.post("/api/workflows", json={"questionnaire_id": q, "doc_ids": ev, "period": "FY2023-24", **extra}).json()["id"]

def _wait(wid, want=("done", "failed"), t=60):
    for _ in range(t * 10):
        s = client.get(f"/api/workflows/{wid}").json()
        if s["workflow"]["status"] in want: return s
        time.sleep(.1)
    raise AssertionError("timeout")

def test_full_workflow_and_conflict_resolution():
    wid = _setup(); s = _wait(wid)
    assert s["workflow"]["status"] == "done"
    A = {a["qid"]: a for a in client.get(f"/api/workflows/{wid}/answers").json()}
    assert A["Q1"]["canonical_value"] == 2100000 and A["Q5"]["status"] == "conflict" and A["Q10"]["status"] == "missing_disclosure"
    assert A["Q4"]["status"] == "calculated"
    C = client.get(f"/api/workflows/{wid}/conflicts").json(); c = next(x for x in C if x["metric_id"] == "employees_total")
    assert client.post(f"/api/workflows/{wid}/approvals", json={"target_type": "conflict", "target_id": c["id"], "decision": "resolve", "chosen_value_index": 0}).status_code == 400  # needs justification
    assert client.post(f"/api/workflows/{wid}/approvals", json={"target_type": "conflict", "target_id": c["id"], "decision": "resolve", "chosen_value_index": 0, "note": "HR payroll register is authoritative", "reviewer": "qa"}).status_code == 200
    A = {a["qid"]: a for a in client.get(f"/api/workflows/{wid}/answers").json()}
    assert A["Q5"]["status"] == "answered_resolved"
    assert any(a["action"] == "conflict_resolve" for a in client.get(f"/api/workflows/{wid}/audit").json())
    assert client.get(f"/api/workflows/{wid}/export").status_code == 200

def test_failure_recovery_and_resume():
    wid = _setup(inject_failure={"agent": "calculation", "times": 99}); s = _wait(wid)
    assert s["workflow"]["status"] == "failed"
    done_before = {t["agent"] for t in s["tasks"] if t["status"] == "done"}
    assert "rag" in done_before and "calculation" not in done_before
    client.post(f"/api/workflows/{wid}/resume"); time.sleep(.3); s = _wait(wid)
    assert s["workflow"]["status"] == "done"
    assert next(t for t in s["tasks"] if t["agent"] == "rag")["attempt"] == 1       # completed work was not redone

def test_transient_failure_is_retried():
    wid = _setup(inject_failure={"agent": "rag", "times": 2}); s = _wait(wid)
    assert s["workflow"]["status"] == "done" and next(t for t in s["tasks"] if t["agent"] == "rag")["attempt"] == 3

def test_registry_has_12_agents():
    assert len(client.get("/api/agents").json()) == 12


def test_real_brsr_layout_lines():
    """Lines copied from the Infosys FY2023-24 BRSR (Indian digit grouping, footnote markers, units in headers, renewable/non-renewable split)."""
    from app.extract import lines_to_chunks
    L = ["Parameter Fiscal 2024 (in GJ) Fiscal 2023 (in GJ)", "From renewable sources", "Total electricity consumption (A) 4,85,753 3,59,644",
         "From non-renewable sources", "Total electricity consumption (D) 3,12,952 3,52,490",
         "Parameter Fiscal 2024 (in kl) Fiscal 2023 (in kl)", "Total volume of water withdrawal (i + ii + iii + iv + v)(1) 22,61,619 22,74,679",
         "Parameter Unit Fiscal 2024 Fiscal 2023",
         "Total Scope 1 emissions (Break-up of the GHG into CO2, CH4, N2O, HFCs, PFCs, SF6, NF3, if available)(1) Metric tonnes of CO2 equivalent 7,150 8,593",
         "(1) Scope 1 emissions cover all owned offices (India, US and China) and leased offices in India; diesel / natural gas",
         "Fiscal 2024 (1) Fiscal 2023 (1)", "Lost Time Injury Frequency Rate (LTIFR) (per one millionperson hours worked) Employees(2) 0.127 0.376"]
    got = {}
    for c in lines_to_chunks(L, doc_year="FY2024"):
        for f in facts_from_chunk(c["text"], c["meta"], c["ref"], "FY2024"): got[(f["metric_id"], f["year"])] = f["canonical_value"]
    assert round(got[("energy_renewable_electricity", "FY2024")]) == round(485753 * 277.7778)
    assert round(got[("energy_nonrenewable_electricity", "FY2023")]) == round(352490 * 277.7778)
    assert got[("water_withdrawal", "FY2024")] == 2261619 and got[("water_withdrawal", "FY2023")] == 2274679
    assert got[("scope1_reported", "FY2024")] == 7150 and ("scope1_reported", "FY2023") in got
    assert got[("ltifr", "FY2024")] == 0.127
    assert not any(k[0] == "fuel_diesel" for k in got)          # footnote text was not mistaken for data


def test_infosys_pdf_layout_regressions():
    """Lines taken verbatim from the pdfplumber output of the Infosys FY2023-24 BRSR (diagnose.py)."""
    from app.extract import lines_to_chunks
    L = ["Parameter Unit Fiscal 2024 Fiscal 2023",
         "Total Scope 1 emissions (Break-up of the Metric tonnes of CO GHG into CO, CH4, NO, HFCs, PFCs, SF, 2 7,150 8,593",
         "Safety incident / number Category Fiscal 2024 (1) Fiscal 2023 (1)", "Employees(2) 0.127 0.376",
         "Lost Time Injury Frequency Rate (LTIFR) (per one million-", "person hours worked) Workers(3) NA NA",
         "a. Employees and workers (including differently-abled)",
         "S. No. Particulars Total (A) Male Female", "No. (B) % (B / A) No. (C) % (C / A)",
         "3 Total employees (D + E) 3,40,687 2,11,475 62.1 1,29,212 37.9",
         "b. Differently-abled employees and workers(3)", "3 Total employees (D + E) 1,130 826 73.1 304 26.9",
         "Other hazardous waste. Please specify, if any. (G) 98.68 (1) 57.47",
         "Other non-hazardous waste generated (H). Please specify, if any. 10,277.39 (2) 8,956.44",
         "(ii) Turnover (In ` crore)(1) 1,24,014 *"]
    got = {}
    for c in lines_to_chunks(L, doc_year="FY2024"):
        for f in facts_from_chunk(c["text"], c["meta"], c["ref"], "FY2024"): got.setdefault((f["metric_id"], f["year"]), []).append(f["canonical_value"])
    assert got[("scope1_reported", "FY2024")] == [7150] and got[("scope1_reported", "FY2023")] == [8593]
    assert got[("ltifr", "FY2024")] == [0.127]
    assert got[("employees_total", "FY2024")] == [340687]          # differently-abled table (1,130) excluded
    assert got[("employees_female", "FY2024")] == [129212]
    assert not any(k[0] in ("waste_hazardous", "revenue") for k in got)