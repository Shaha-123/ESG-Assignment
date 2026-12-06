"""Unit normalisation. Every quantity is converted to a canonical unit before comparison or calculation."""
import re

DIMS = {
    "energy": ("kWh", {"kwh": 1, "mwh": 1e3, "gwh": 1e6, "gj": 277.7778, "mj": 0.2777778, "tj": 277777.8}),
    "co2e": ("tCO2e", {"tco2e": 1, "tco2": 1, "tco2eq": 1, "tonnesco2e": 1, "tonnesofco2e": 1, "tonnesco2": 1,
                       "tonnesofco2": 1, "tonneco2e": 1, "metrictonnesofco2equivalent": 1, "metrictonnesco2equivalent": 1, "tonnesofco2equivalent": 1, "tco2equivalent": 1, "metrictonnesofco2e": 1, "metrictonnesofco": 1, "metrictonnesco": 1, "tonnesco2eq": 1, "tonnesofco2eq": 1,
                       "kgco2e": 1e-3, "kgco2": 1e-3, "ktco2e": 1e3, "ktco2": 1e3}),
    "water": ("kL", {"kl": 1, "m3": 1, "cubicmeters": 1, "cubicmetres": 1, "kilolitres": 1, "kilolitre": 1,
                     "kiloliters": 1, "megalitres": 1e3, "megaliters": 1e3, "l": 1e-3, "litres": 1e-3, "liters": 1e-3}),
    "liquid_fuel": ("L", {"l": 1, "litres": 1, "liters": 1, "litre": 1, "kl": 1e3, "kilolitres": 1e3, "m3": 1e3}),
    "gas": ("m3", {"m3": 1, "scm": 1, "nm3": 1, "cubicmeters": 1, "cubicmetres": 1, "mmscm": 1e6}),
    "waste": ("t", {"t": 1, "metrictonnes": 1, "metrictonne": 1, "tonnes": 1, "tonne": 1, "tons": 1, "mt": 1, "metrictons": 1, "kg": 1e-3, "kgs": 1e-3,
                    "kilograms": 1e-3}),
    "money": ("INR crore", {"crore": 1, "crores": 1, "cr": 1, "inrcrore": 1, "inrcrores": 1, "rscrore": 1, "₹crore": 1,
                            "lakh": 0.01, "lakhs": 0.01, "inrlakh": 0.01, "rslakh": 0.01, "₹lakh": 0.01,
                            "inrmillion": 0.1, "inrmn": 0.1, "millioninr": 0.1, "inrbillion": 100}),
    "count": ("count", {"": 1, "persons": 1, "employees": 1, "people": 1, "nos": 1, "no": 1, "workers": 1, "numbers": 1,
                        "incidents": 1, "fatalities": 1}),
    "percent": ("%", {"%": 1, "percent": 1, "pct": 1}),
    "ratio": ("ratio", {"": 1, "permillionhours": 1, "per200000hours": 1, "permanhours": 1, "permillionmanhours": 1}),
}
MULT = {"thousand": 1e3, "million": 1e6, "mn": 1e6, "billion": 1e9, "bn": 1e9, "lakh": 1e5, "lakhs": 1e5,
        "crore": 1e7, "crores": 1e7}

def norm(s):
    return re.sub(r"[^a-z0-9₹%]", "", s.lower().replace("₂", "2").replace("³", "3").replace("µ", "u"))

def canonical_unit(dim):
    return DIMS[dim][0]

def parse_unit(after, dim, allow_blank=True):
    """Read a unit from the words that follow a number. Returns (factor_to_canonical, token) or (None, None)."""
    table = DIMS[dim][1]
    words = after.strip().split()
    mult = 1.0
    if dim != "money" and words and words[0].lower().strip(".,;:") in MULT:
        mult = MULT[words[0].lower().strip(".,;:")]; words = words[1:]
    for n in range(min(4, len(words)), 0, -1):
        k = norm(" ".join(words[:n]).strip(".,;:()|"))
        if k and k in table:
            return table[k] * mult, k
    if allow_blank and "" in table:
        return mult, ""
    return None, None

def unit_in_text(text, dim):
    """Find a unit anywhere in a short segment, e.g. '(in GJ)', 'Metric tonnes of CO2 equivalent', a Unit column value."""
    table = DIMS[dim][1]
    words = [w.strip(".,;:()|`'\"") for w in re.split(r"[\s/]+", text)]
    words = [w for w in words if w]
    for n in range(min(5, len(words)), 0, -1):
        for st in range(0, len(words) - n + 1):
            k = norm(" ".join(words[st:st + n]))
            if k and k in table:
                return table[k], k
    return None, None
