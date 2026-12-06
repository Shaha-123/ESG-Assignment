"""Shows exactly what the extractor sees in a PDF/XLSX/DOCX: every fact it extracts, and the raw lines around keywords.
Usage:  python eval\\diagnose.py "path\\to\\file.pdf" "scope 1" "ltifr" "women"   > diag.txt"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.extract import load_any, facts_from_chunk
path, kws = sys.argv[1], [k.lower() for k in sys.argv[2:]]
chunks, warn, stats = load_any(path, "FY2024")
print("lines/chunks:", len(chunks), "| warnings:", warn, "| stats:", stats)
print("\n=== FACTS EXTRACTED ===")
n = 0
for c in chunks:
    for f in facts_from_chunk(c["text"], c["meta"], c["ref"], "FY2024"):
        n += 1; print(f"{f['metric_id']:32} {f['year']} {f['value']:>14,.4f} {f['unit_raw']:<10} conf={f['confidence']} {f['ref']} | {c['text'][:90]}")
print("total facts:", n)
for k in kws:
    print(f"\n=== RAW LINES AROUND '{k}' ===")
    for i, c in enumerate(chunks):
        if k in c["text"].lower():
            for d in range(-2, 3):
                if 0 <= i + d < len(chunks): print(("-> " if d == 0 else "   ") + chunks[i + d]["ref"] + " | " + chunks[i + d]["text"][:160])
            print("   ...")
