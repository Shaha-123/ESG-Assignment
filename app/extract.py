"""Universal extraction: PDF (digital + OCR if available), multi-sheet Excel (merged/hidden/formula cells), Word, text/HTML.
Every output line carries a reference (page/line or Sheet!Cell). Metric facts are derived from the taxonomy in metrics.json."""
import re, os, json, hashlib
from .units import DIMS, parse_unit, unit_in_text

TAX = json.load(open(os.path.join(os.path.dirname(__file__), "metrics.json")))
METRICS = {m["id"]: m for m in TAX}

def _alias_re(a):
    p = re.escape(a).replace(r"\ ", r"\s+").replace(r"\-", r"[-\s]?")
    return re.compile(r"(?<!non[- ])(?<!other )(?<![A-Za-z])" + p + r"(?![A-Za-z])", re.I)

ALIASES = [(m["id"], a, _alias_re(a)) for m in TAX for a in m["aliases"]]
NUM = re.compile(r"(?<![\w.,])-?\d{1,3}(?:,\d{2,3})+(?:\.\d+)?|(?<![\w.,])-?\d+(?:\.\d+)?")
YEAR = re.compile(r"\b(?:FY\s?|Fiscal\s+)?(20[123]\d)(?:\s?[-–/]\s?(\d{2,4}))?\b", re.I)
FOOT = re.compile(r"\(\d{1,2}\)|\(\*+\)|(?<=\s)\*+(?=\s|$)")
UNIT_CTX = re.compile(r"\(\s*in\s+([^)]{1,30})\)", re.I)
SUBSET = re.compile(r"(?<!including )(?<!inclusive of )differently[- ]abled|persons with disabilit", re.I)
GENDER = re.compile(r"\bmale\b.*\bfemale\b", re.I)
STARRED = re.compile(r"[\d)]\s*\*\s*$")
SECTION = re.compile(r"^\s*from\s+(non[- ]?renewable|renewable)\s+sources", re.I)
FAC = re.compile(r"\b((?:[A-Z][\w&.-]*\s+){0,2}[A-Z][\w&.-]*\s+(?:[Pp]lant|[Ff]acility|[Ff]actory|[Ss]ite|[Oo]ffice|[Mm]ill|[Ww]arehouse|[Cc]ampus))\b")
ESTIMATED = re.compile(r"\b(estimated|estimate|approx\w*|projected|assumed)\b", re.I)

def best_alias(text):
    best = None
    for mid, a, rx in ALIASES:
        mt = rx.search(text)
        if mt and (best is None or len(a) > best[1] or (len(a) == best[1] and mt.start() < best[2].start())):
            best = (mid, len(a), mt)
    return best

def norm_year(m):
    """Canonical period = financial year END year: '2023-24', 'FY 2024', 'Fiscal 2024' -> 'FY2024'."""
    y1, y2 = m.group(1), m.group(2)
    end = int(y1)
    if y2:
        end = int(y1[:2] + y2[-2:]) if len(y2) == 2 else int(y2)
        if end < int(y1): end += 100
    return f"FY{end}"

def years_in(text):
    return [norm_year(m) for m in YEAR.finditer(text)]

def mask_years(text):
    return YEAR.sub(lambda m: " " * len(m.group()), text)

def text_hash(t):
    return hashlib.sha1(re.sub(r"[^a-z0-9]", "", t.lower()).encode()).hexdigest()[:16]

def facility_in(text):
    m = FAC.search(text)
    if not m:
        return None
    f = re.sub(r"^(The|At|In|For)\s+", "", m.group(1).strip())
    return f

def qualifiers(text):
    t = text.lower()
    boundary = "consolidated" if "consolidated" in t else "standalone" if "standalone" in t else None
    method = "market" if re.search(r"market[- ]based", t) else "location" if re.search(r"location[- ]based", t) else None
    basis = "estimated" if ESTIMATED.search(text) else "actual"
    return boundary, method, basis

def _fact(metric_id, value, factor, token, year, facility, text, ref, struct, ambiguous=False, chunk_meta=None):
    dim = METRICS[metric_id]["dim"]
    boundary, method, basis = qualifiers(text)
    known = factor is not None and (token != "" or dim in ("count", "ratio"))
    conf = 0.9 if struct else 0.8
    if not known: conf -= 0.35
    if basis == "estimated": conf -= 0.1
    if ambiguous: conf = min(conf, 0.6)
    if chunk_meta and chunk_meta.get("hidden"): conf -= 0.1
    f = factor if factor is not None else 1.0
    return dict(metric_id=metric_id, value=value, unit_raw=token if token is not None else "?", unit_known=int(known),
                canonical_value=value * f, canonical_unit=DIMS[dim][0], year=year, facility=facility,
                boundary=boundary, method=method, basis=basis, confidence=round(max(conf, 0.1), 2), ref=ref, evidence=text)

def facts_from_chunk(text, meta, ref, default_year=None):
    """Derive metric facts from one chunk (structured Excel cell or free-text line)."""
    st = meta.get("struct")
    if st:
        hit = best_alias(st["label"])
        if not hit:
            return []
        mid = hit[0]; dim = METRICS[mid]["dim"]
        factor, tok = None, None
        for src in (st.get("unit_hint") or "", st["label"], st.get("col_header") or ""):
            factor, tok = unit_in_text(src, dim) if src else (None, None)
            if factor is not None: break
        if factor is None and dim in ("count", "ratio"): factor, tok = 1.0, ""
        year = st.get("year") or default_year
        return [_fact(mid, st["value"], factor, tok, year, st.get("facility"), text, ref, True, chunk_meta=meta)]
    if re.match(r"^\s*(\(\d{1,2}\)|\*|note\b)", text, re.I):      # footnotes are not data
        return []
    if meta.get("subset") or STARRED.search(text):                 # sub-population tables / footnoted values are not company totals
        return []
    hit = best_alias(text)
    if not hit:
        return []
    mid, _, mt = hit
    sect = meta.get("section")
    if mid == "energy_electricity" and sect:                       # BRSR splits electricity by source
        mid = "energy_renewable_electricity" if sect == "renewable" else "energy_nonrenewable_electricity"
    dim = METRICS[mid]["dim"]
    if dim != "ratio" and re.search(r"intensity|per rupee|per ₹|per employee|per unit|per square|per million|/\s*(rupee|₹|turnover|revenue|employee)", text, re.I):
        return []                                                   # intensities / ratios are not totals
    line_years = years_in(text)
    rest = FOOT.sub(" ", mask_years(text[mt.end():]))[:260]
    if dim == "co2e" and re.search(r"of\s+CO\b(?!2)", rest):          # PDF split 'CO2' into 'CO ... 2'
        rest = re.sub(r"(?<=\s)2(?=\s+\d)", " ", rest)
    first = NUM.search(rest)
    before = unit_in_text(rest[:first.start()], dim) if first else (None, None)
    pairs = []
    for nm in NUM.finditer(rest):
        factor, tok = parse_unit(rest[nm.end():], dim, allow_blank=False)
        if factor is None: factor, tok = before
        if factor is None and meta.get("header_unit"): factor, tok = unit_in_text(meta["header_unit"], dim)
        if factor is None and dim in ("count", "ratio", "percent"): factor, tok = 1.0, ""
        if factor is None: continue                                 # a quantity with no unit is never guessed
        val = float(nm.group().replace(",", ""))
        if dim == "count" and val % 1: continue                     # a headcount is a whole number
        pairs.append((val, factor, tok))
        if len(pairs) == 4: break
    if not pairs:
        return []
    hy = meta.get("header_years") or []
    ambiguous = False
    if len(pairs) >= 2 and len(hy) >= len(pairs): years = hy[:len(pairs)]
    elif len(pairs) >= 2 and len(line_years) >= len(pairs): years = line_years[:len(pairs)]
    else:
        ambiguous = len(pairs) >= 2; pairs = pairs[:1]
        years = [hy[0] if hy else (line_years[0] if line_years else meta.get("ctx_year") or default_year)]
    fac = facility_in(text) or meta.get("facility")
    out = [_fact(mid, v, f, t, y, fac, text, ref, False, ambiguous, meta) for (v, f, t), y in zip(pairs, years)]
    if mid == "employees_total":     # BRSR row (the arithmetic below is the check, no header needed): Total | Male no, % | Female no, %  (checked arithmetically)
        n = [float(x.replace(",", "")) for x in NUM.findall(rest)]
        if len(n) >= 5 and n[0] and abs(n[1] / n[0] * 100 - n[2]) < .6 and abs(n[3] / n[0] * 100 - n[4]) < .6 and abs(n[1] + n[3] - n[0]) < 1:
            out.append(_fact("employees_female", n[3], 1.0, "", years[0], fac, text, ref, False, True, meta))
    return out

def parse_unit_before(seg, dim):
    m = NUM.search(mask_years(seg))
    return unit_in_text(seg[:m.start()] if m else seg, dim)

# ---------------------------------------------------------------- loaders
def lines_to_chunks(lines, page=None, prefix="", doc_year=None):
    chunks, ctx_year, hdr, hdr_ttl = [], doc_year, [], 0
    unit_ctx, unit_ttl, sect, sect_ttl = None, 0, None, 0
    sub_ttl, gen_ttl = 0, 0
    for i, ln in enumerate(lines, 1):
        t = re.sub(r"\s+", " ", ln).strip()
        if len(t) < 3: continue
        ys = years_in(t)
        if len(ys) >= 2 and not best_alias(t) and not NUM.search(FOOT.sub(" ", mask_years(t))):
            hdr, hdr_ttl = ys, 12
        elif len(ys) == 1 and re.search(r"(reporting period|financial year|fiscal|calendar year|\bFY\b)", t, re.I) and not best_alias(t):
            ctx_year = ys[0]
        mu = UNIT_CTX.search(t)
        if mu: unit_ctx, unit_ttl = mu.group(1), 25
        if SUBSET.search(t): sub_ttl = 10
        if GENDER.search(t): gen_ttl = 15
        ms = SECTION.match(t)
        if ms: sect, sect_ttl = ("nonrenewable" if "non" in ms.group(1).lower() else "renewable"), 14
        meta = {"page": page, "ctx_year": ctx_year, "header_years": hdr if hdr_ttl > 0 else [],
                "header_unit": unit_ctx if unit_ttl > 0 else None, "section": sect if sect_ttl > 0 else None,
                "subset": sub_ttl > 0, "gender_header": gen_ttl > 0}
        hdr_ttl -= 1; unit_ttl -= 1; sect_ttl -= 1; sub_ttl -= 1; gen_ttl -= 1
        chunks.append({"ref": f"{prefix}L{i}" if page is None else f"p{page}:L{i}", "text": t, "meta": meta})
    _join_wrapped(chunks)
    return chunks

def _has_num(t):
    return bool(NUM.search(FOOT.sub(" ", mask_years(t))))

def _join_wrapped(chunks):
    """PDF table rows often wrap: label on one line, unit + numbers on the next. Re-attach them (max 3 lines)."""
    for i, c in enumerate(chunks):
        hit = best_alias(c["text"])
        if not hit or _has_num(c["text"][hit[2].end():]) or UNIT_CTX.search(c["text"]): continue
        acc, parts, j = c["text"], [], i + 1
        while j < len(chunks) and j <= i + 3 and not best_alias(chunks[j]["text"]):
            nxt = chunks[j]["text"]
            cont = acc.count("(") > acc.count(")") or nxt[:1] in "(" or nxt[:1].islower() or (parts and parts[-1][:1] == "(")
            if not cont: break
            parts.append(nxt); acc += " " + nxt; j += 1
            if _has_num(nxt): break
        if parts and _has_num(" ".join(parts)): c["text"] = acc; continue
        prev = chunks[i - 1]["text"] if i else ""
        if re.match(r"^[A-Za-z]+(?:\(\d\))?\s+-?[\d.,]+\s+-?[\d.,]+$", prev) and not best_alias(prev):
            c["text"] = c["text"] + " " + prev                      # label printed below its numbers

def load_pdf(path, doc_year=None):
    pages, warn = [], []
    try:
        import pdfplumber
        with pdfplumber.open(path) as pdf:
            pages = [(p.extract_text() or "") for p in pdf.pages]
    except Exception:
        from pypdf import PdfReader
        pages = [(p.extract_text() or "") for p in PdfReader(path).pages]
    chunks = []
    for n, txt in enumerate(pages, 1):
        if not txt.strip():
            try:
                import pytesseract
                from pdf2image import convert_from_path
                txt = pytesseract.image_to_string(convert_from_path(path, first_page=n, last_page=n)[0]); warn.append(f"p{n}: OCR used")
            except Exception:
                warn.append(f"p{n}: no text layer and OCR unavailable (install tesseract + poppler)")
                continue
        chunks += lines_to_chunks(txt.splitlines(), page=n, doc_year=doc_year)
    return chunks, warn, {"pages": len(pages)}

def load_docx(path, doc_year=None):
    import docx
    d = docx.Document(path); lines = [p.text for p in d.paragraphs]
    for t in d.tables:
        for r in t.rows:
            cells = []
            for c in r.cells:
                if not cells or c.text != cells[-1]: cells.append(c.text)
            lines.append(" | ".join(x.strip() for x in cells))
    return lines_to_chunks(lines, prefix="", doc_year=doc_year), [], {"paragraphs": len(d.paragraphs), "tables": len(d.tables)}

def load_text(path, doc_year=None):
    raw = open(path, encoding="utf-8", errors="ignore").read()
    if path.lower().endswith((".html", ".htm")):
        from bs4 import BeautifulSoup
        raw = BeautifulSoup(raw, "html.parser").get_text("\n")
    return lines_to_chunks(raw.splitlines(), doc_year=doc_year), [], {}

def load_xlsx(path, doc_year=None):
    import openpyxl
    from openpyxl.utils import get_column_letter as L
    wb = openpyxl.load_workbook(path, data_only=True)
    wf = openpyxl.load_workbook(path)
    chunks, warn, stats = [], [], {"sheets": len(wb.worksheets), "hidden_sheets": 0, "merged_ranges": 0, "uncached_formulas": 0}
    for ws in wb.worksheets:
        hidden = ws.sheet_state != "visible"
        stats["hidden_sheets"] += int(hidden)
        merged = {}
        for rng in ws.merged_cells.ranges:
            stats["merged_ranges"] += 1
            v = ws.cell(rng.min_row, rng.min_col).value
            for r in range(rng.min_row, rng.max_row + 1):
                for c in range(rng.min_col, rng.max_col + 1): merged[(r, c)] = v
        wsf = wf[ws.title]
        hy, ht, section, sec_year, fac_sheet = {}, {}, None, None, facility_in(ws.title)
        for r in range(1, min(ws.max_row, 5000) + 1):
            row = {}
            for c in range(1, min(ws.max_column, 60) + 1):
                v = merged.get((r, c), ws.cell(r, c).value)
                if v is None and isinstance(wsf.cell(r, c).value, str) and wsf.cell(r, c).value.startswith("="):
                    stats["uncached_formulas"] += 1
                if v is not None and str(v).strip() != "": row[c] = v
            if not row: continue
            nums = {c: v for c, v in row.items() if isinstance(v, (int, float)) and not isinstance(v, bool)}
            strs = {c: str(v).strip() for c, v in row.items() if c not in nums}
            if not nums:                                   # header / section row
                distinct = set(strs.values())
                if len(distinct) == 1:
                    s = next(iter(distinct)); ys = years_in(s)
                    if ys and len(s) < 30: sec_year = ys[0]
                    else: section = s
                    continue
                for c, s in strs.items():
                    ys = years_in(s)
                    if ys: hy[c] = ys[0]
                    ht[c] = s
                continue
            label_c = next((c for c in sorted(strs) if len(strs[c]) > 2), None)
            if label_c is None: continue
            label = strs[label_c]
            unit_col = next((c for c, h in ht.items() if h.lower() in ("unit", "units", "uom")), None)
            fac_col = next((c for c, h in ht.items() if re.search(r"facilit|plant|site|location", h, re.I)), None)
            unit_hint = strs.get(unit_col) if unit_col else None
            facility = strs.get(fac_col) if fac_col else (facility_in(section or "") or (section if section and re.search(r"plant|facility|site|unit", section, re.I) else None) or fac_sheet)
            for c, v in nums.items():
                if c < label_c: continue
                h = ht.get(c, "")
                if re.search(r"s\.?\s?no|sr\.?|serial|index|^#$", h, re.I): continue
                year = hy.get(c) or (years_in(label) or [None])[0] or sec_year or doc_year
                ref = f"{ws.title}!{L(c)}{r}" + (" [hidden sheet]" if hidden else "")
                text = f"{label} | {h} {year or ''}: {v:,.10g} {unit_hint or ''}".replace("  ", " ").strip()
                meta = {"sheet": ws.title, "hidden": hidden, "page": None,
                        "struct": {"label": label, "value": float(v), "unit_hint": unit_hint, "year": year,
                                   "facility": facility, "col_header": h}}
                chunks.append({"ref": ref, "text": text, "meta": meta})
    if stats["uncached_formulas"]: warn.append(f"{stats['uncached_formulas']} formula cells have no cached value (open+save in Excel)")
    if stats["hidden_sheets"]: warn.append(f"{stats['hidden_sheets']} hidden sheet(s) were read and flagged")
    return chunks, warn, stats

def load_any(path, doc_year=None):
    p = path.lower()
    if p.endswith(".pdf"): return load_pdf(path, doc_year)
    if p.endswith((".xlsx", ".xlsm")): return load_xlsx(path, doc_year)
    if p.endswith(".docx"): return load_docx(path, doc_year)
    if p.endswith((".txt", ".md", ".csv", ".html", ".htm")): return load_text(path, doc_year)
    raise ValueError(f"Unsupported file type: {path}")

# ---------------------------------------------------------------- questionnaire parsing (no fixed column names)
def parse_questionnaire(path):
    import openpyxl, csv
    if path.lower().endswith(".csv"):
        wb = openpyxl.Workbook(); ws = wb.active
        for row in csv.reader(open(path, encoding="utf-8", errors="ignore")): ws.append(row)
    else:
        wb = openpyxl.load_workbook(path)
        ws = next((s for s in wb.worksheets if s.sheet_state == "visible"), wb.active)
    cols = range(1, ws.max_column + 1)
    def qscore(c):
        vals = [str(ws.cell(r, c).value).strip() for r in range(1, ws.max_row + 1) if ws.cell(r, c).value]
        return sum(1 for v in vals if len(v) >= 25 or v.endswith("?")), vals
    q_col = max(cols, key=lambda c: qscore(c)[0])
    first_q = next(r for r in range(1, ws.max_row + 1) if ws.cell(r, q_col).value and len(str(ws.cell(r, q_col).value)) >= 15 and
                   (str(ws.cell(r, q_col).value).endswith("?") or len(str(ws.cell(r, q_col).value)) >= 25) and r > 1) if ws.max_row > 1 else 2
    header_row = first_q - 1 if first_q > 1 else None
    qrows = [r for r in range(first_q, ws.max_row + 1) if ws.cell(r, q_col).value and len(str(ws.cell(r, q_col).value).strip()) > 8]
    def empty_ratio(c): return sum(1 for r in qrows if not ws.cell(r, c).value) / max(len(qrows), 1)
    a_col = next((c for c in cols if c != q_col and header_row and re.search(r"answer|response|reply|disclos|value|remark", str(ws.cell(header_row, c).value or ""), re.I)
                  and empty_ratio(c) > .5), None)
    if a_col is None: a_col = next((c for c in cols if c > q_col and empty_ratio(c) > .9), ws.max_column + 1)
    id_col = next((c for c in cols if c != q_col and c != a_col and qrows and
                   sum(1 for r in qrows if ws.cell(r, c).value and len(str(ws.cell(r, c).value)) <= 14) / len(qrows) > .8), None)
    items = [{"row": r, "qid": str(ws.cell(r, id_col).value) if id_col else f"R{r}", "question": str(ws.cell(r, q_col).value).strip()} for r in qrows]
    return {"sheet": ws.title, "q_col": q_col, "a_col": a_col, "id_col": id_col, "header_row": header_row, "items": items}