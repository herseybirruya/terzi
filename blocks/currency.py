"""What a spoken price is worth in the currencies chosen in Settings: "250 baht" -> "250 baht (376 TL · 7,3 $)".

The day's rates come from the free, keyless frankfurter.dev (central bank rates). Only the request for
the public list goes out, and only when a currency is chosen. They are kept in workspace/rates.json;
without internet the last known rates are used.
"""
import json
import os
import re
import threading
import time
import urllib.request
from pathlib import Path

URL = "https://api.frankfurter.dev/v2/rates?base=USD"
FILE = "rates.json"
FRESH_S = 24 * 3600
RETRY_S = 600
SHOWN = {"TRY": "TL", "USD": "$", "EUR": "€", "GBP": "£", "THB": "baht"}   # what Settings offers
# "rupi" is left out: it can be Indian or Indonesian, and no number is better than a wrong one
SPOKEN = {"$": "USD", "dolar": "USD", "€": "EUR", "euro": "EUR", "avro": "EUR", "£": "GBP", "sterlin": "GBP",
          "฿": "THB", "baht": "THB", "₺": "TRY", "tl": "TRY", "lira": "TRY", "dong": "VND", "yen": "JPY", "won": "KRW"}

_lock, _tried = threading.Lock(), {}


def _get():
    req = urllib.request.Request(URL, headers={"User-Agent": "Mozilla/5.0 (video editor)"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode("utf-8"))


def _read(workspace):
    try:
        d = json.loads((Path(workspace) / FILE).read_text(encoding="utf-8"))
        return d if isinstance(d["usd"], dict) else {}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def refresh(workspace):
    """Fetch and keep today's rates. {"usd": {code: units for one dollar}, "date", "at"}; raises offline."""
    data = _get()
    usd = {r["quote"]: float(r["rate"]) for r in data if float(r["rate"]) > 0}
    if not set(SHOWN) - {"USD"} <= set(usd):
        raise ValueError("rates are missing in the answer")
    out = {"at": time.time(), "date": max(r["date"] for r in data), "usd": {**usd, "USD": 1.0}}
    path = Path(workspace) / FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    with _lock:
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(out), encoding="utf-8")
        os.replace(tmp, path)
    return out


def known(workspace):
    """The kept rates at once, {} when there are none. Old ones are renewed in the background."""
    d = _read(workspace)
    if time.time() - (d.get("at") or 0) > FRESH_S and time.time() - _tried.get(str(workspace), 0) > RETRY_S:
        _tried[str(workspace)] = time.time()

        def work():
            try:
                refresh(workspace)
            except Exception as e:
                print(f"[currency] rates not renewed: {type(e).__name__}")
        threading.Thread(target=work, daemon=True).start()
    return d.get("usd") or {}


def chosen(settings):
    """Currency codes ticked in Settings. Rates typed in an older version count as lira (and dollar)."""
    v = settings.get("visuals") or {}
    picked = v.get("price_currencies")
    if picked is None:
        old = str(v.get("lira_rates") or "")
        picked = ["TRY"] * bool(old.strip()) + ["USD"] * ("dolar" in old.lower() or "$" in old)
    return [c for c in SHOWN if c in picked] if isinstance(picked, list) else []


def convert(price, currencies, usd):
    """The price with its worth in `currencies`; unchanged when a rate or the number is unclear."""
    m = re.search(r"(\d[\d.,]*)(?:\s(bin|milyon)(?:\s(\d{1,3}))?)?", price, re.I)
    word = re.search(r"[$€£฿₺]|[^\W\d_]+$", price)
    cur = word and SPOKEN.get(word.group(0).lower())
    if not m or not usd.get(cur):
        return price
    num = m.group(1).strip(".,")
    num = re.sub(r"[.,]", "", num) if re.fullmatch(r"\d{1,3}([.,]\d{3})+", num) else num.replace(",", ".")
    try:
        dollars = (float(num) * {"bin": 1e3, "milyon": 1e6}.get((m.group(2) or "").lower(), 1) + int(m.group(3) or 0)) / usd[cur]
    except ValueError:  # "1.200.50"
        return price
    fmt = lambda x: (f"{x:,.0f}" if x >= 10 else f"{x:.1f}".removesuffix(".0") if x >= 1
                     else f"{x:.2f}").translate({44: ".", 46: ","})
    said = [f"{fmt(dollars * usd[c])} {SHOWN[c]}" for c in currencies if c != cur and usd.get(c)]
    return f"{price} ({' · '.join(said)})" if said else price
