"""Builds a SYNTHETIC stress-test corpus (merged cells, hidden sheet, unit mismatch, duplicate evidence, injected conflicts)
plus ground truth. Use it for regression testing only; for real accuracy numbers drop public reports + your own ground_truth.json
into the same layout and run eval/run_eval.py."""
import os, json, sys, openpyxl, docx
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas
OUT = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(__file__), "sample")
os.makedirs(OUT, exist_ok=True)
FY, PY = "FY2024", "FY2023"

# Excel: facility sheets with merged title cells + hidden sheet
wb = openpyxl.Workbook(); wb.remove(wb.active)
def plant(name, elec, dsl, gas, wd, wc):
    ws = wb.create_sheet(name); ws.merge_cells("A1:D1"); ws["A1"] = name
    ws.append(["Metric", "Unit", "FY2023-24", "FY2022-23"])
    for lab, u, a, b in (("Electricity consumption", "kWh", elec, elec * .9), ("Diesel consumption", "L", dsl, dsl * .95), ("Natural gas consumption", "m3", gas, gas),
                         ("Water withdrawal", "kL", wd, wd), ("Water consumption", "kL", wc, wc)): ws.append([lab, u, a, b])
plant("Pune Plant", 1250000, 42000, 18000, 5400, 3100); plant("Chennai Plant", 850000, 30000, 0, 4100, 2400)
hs = wb.create_sheet("Fin"); hs.sheet_state = "hidden"; hs.append(["Metric", "Unit", "FY2023-24"]); hs.append(["Revenue from operations", "INR crore", 540])
wb.save(f"{OUT}/operations_data.xlsx")

# Word: HR + energy total (MWh vs kWh), different boundary on headcount
d = docx.Document(); d.add_paragraph("HR and Operations Note. Reporting period: FY2023-24")
d.add_paragraph("Total employees (standalone): 1,320"); d.add_paragraph("Female employees: 410")
d.add_paragraph("Electricity consumption 2,100 MWh in FY2023-24"); d.add_paragraph("Hazardous waste generated 12 tonnes in FY2023-24")
d.add_paragraph("Independent directors: 50 %"); d.save(f"{OUT}/hr_ops_note.docx")

# PDF: sustainability report (digital text) with duplicate sentence + estimated water + reported Scope 1
c = canvas.Canvas(f"{OUT}/sustainability_report.pdf", pagesize=A4); y = 800
for ln in ["Acme Industries Sustainability Report", "Reporting period: FY2023-24", "FY2023-24 FY2022-23",
           "Total employees 1,250 1,190", "Scope 1 emissions 193 tCO2e", "Total waste generated 80 tonnes", "Hazardous waste generated 12 tonnes in FY2023-24",
           "Water consumption estimated at 9,000 kL in FY2023-24", "We are committed to reducing our carbon footprint through a published climate policy."]:
    c.drawString(60, y, ln); y -= 22
c.save()

# Questionnaire with unconventional column names/wording
q = openpyxl.Workbook(); ws = q.active; ws.title = "Disclosure"; ws.append(["Ref", "Disclosure requirement", "Entity response"])
QS = [("Q1", "What was the total purchased electricity use in the reporting year?"), ("Q2", "How much diesel did the company burn in FY2023-24?"),
      ("Q3", "Report Scope 1 GHG emissions for FY2023-24."), ("Q4", "Report Scope 2 emissions (location-based) for FY2023-24."),
      ("Q5", "What is your total headcount?"), ("Q6", "Number of women employees?"), ("Q7", "Total water withdrawn in the year (kL)?"),
      ("Q8", "Hazardous waste generated?"), ("Q9", "Describe your climate policy."), ("Q10", "What is your Lost Time Injury Frequency Rate?"),
      ("Q11", "Water consumption for FY2023-24?"), ("Q12", "What was total revenue from operations?"), ("Q13", "Share of independent directors on the board?")]
for r in QS: ws.append(list(r))
q.save(f"{OUT}/questionnaire.xlsx")

factors = {f["metric"]: f["value"] for f in json.load(open(os.path.join(os.path.dirname(__file__), "..", "app", "factors.json")))["factors"]}
s1 = (72000 * factors["fuel_diesel"] + 18000 * factors["fuel_natural_gas"]) / 1000
s2 = 2100000 * factors["energy_electricity"] / 1000
gt = {"questionnaire": "questionnaire.xlsx", "period": "FY2023-24",
      "facts": [{"metric_id": "energy_electricity", "year": FY, "facility": "Pune Plant", "canonical_value": 1250000}, {"metric_id": "energy_electricity", "year": FY, "facility": "Chennai Plant", "canonical_value": 850000},
                {"metric_id": "energy_electricity", "year": FY, "facility": None, "canonical_value": 2100000}, {"metric_id": "fuel_diesel", "year": FY, "facility": "Pune Plant", "canonical_value": 42000},
                {"metric_id": "fuel_diesel", "year": PY, "facility": "Pune Plant", "canonical_value": 39900}, {"metric_id": "water_withdrawal", "year": FY, "facility": "Chennai Plant", "canonical_value": 4100},
                {"metric_id": "employees_total", "year": FY, "facility": None, "canonical_value": 1320}, {"metric_id": "employees_total", "year": FY, "facility": None, "canonical_value": 1250},
                {"metric_id": "employees_female", "year": FY, "facility": None, "canonical_value": 410}, {"metric_id": "scope1_reported", "year": FY, "facility": None, "canonical_value": 193},
                {"metric_id": "revenue", "year": FY, "facility": None, "canonical_value": 540}, {"metric_id": "waste_hazardous", "year": FY, "facility": None, "canonical_value": 12},
                {"metric_id": "board_independent_pct", "year": FY, "facility": None, "canonical_value": 50}],
      "answers": {"Q1": {"status": "answered", "value": 2100000}, "Q2": {"status": "answered", "value": 72000}, "Q3": {"status": "answered", "value": 193},
                  "Q4": {"status": "calculated", "value": s2}, "Q5": {"status": "conflict"}, "Q6": {"status": "answered", "value": 410},
                  "Q7": {"status": "answered", "value": 9500}, "Q8": {"status": "answered", "value": 12}, "Q9": {"status": "qualitative_review"},
                  "Q10": {"status": "missing_disclosure"}, "Q11": {"status": "conflict"}, "Q12": {"status": "answered", "value": 540}, "Q13": {"status": "answered", "value": 50}},
      "notes": "Q7 expected 9,500 kL = 5,400+4,100 aggregated from facilities; Q11 water consumption: PDF total 9,000 kL (estimated) vs facilities sum 5,500 kL -> conflict."}
json.dump(gt, open(f"{OUT}/ground_truth.json", "w"), indent=1); print("sample written to", OUT)
