"""
Product details by EAN, for classifying products in Retool.

For each row of the sheet (EAN + product description) this looks the product up on pharmacy
sites, using the same endpoints as the price scraper, and returns what a classifier needs: the
store's product name, brand, long description, the store's own category trail, pack size and
pictures. It stops at the first store that has the product (see STORES for the order).

It is one self-contained file on purpose: paste it into a Retool Workflow Python block. It needs
only `requests`; if `curl_cffi` is installed it is used instead, because it looks like a real
browser and the stores block it less often.

In Retool, after pasting this file, end the block with one of:

    return scrape_products(readSheet.data)            # every row, one after another
    return scrape_product(value)                      # inside a Loop block, one row per run

For thousands of products, run it as two stages with the sheet in between, so nothing is ever
scraped twice and a run that stops loses nothing (see "the sheet as the store" below):

    stage 1, scrape     rows = pending_scrape(readSheet.data, 100)
                        per row: return scrape_to_sheet(value)        -> write to the row by ean
    stage 2, classify   rows = pending_classification(readSheet.data, 100)
                        per row: return classify_message_from_sheet(value)   -> model -> write by ean

To hand a result straight to the classifying agent, `classifier_message(result)` builds its input message
(system prompt: retool/classifier_system_prompt.md):

    return classifier_message(scrape_product(value))

A row is a dict with the EAN under "ean" and the description under "product desc" (also
accepted: "product_desc", "desc_sku", "description"; capitals and spaces do not matter).

Each result is a dict:

    {
      "ean": "7509546060781",
      "input_desc": "CREME DENTAL COLGATE BABY ...",      # what the sheet said
      "found": true,
      "store": "Droga Raia",                              # where the details come from
      "name": "Gel Dental Colgate Baby Primeiros Dentinhos ...",
      "brand": "Colgate",
      "category_path": ["Mamãe e bebê", "Higiene bucal infantil", "Pasta de dente infantil"],
      "short_description": "Para crianças de 3 a 24 meses ...",
      "description": "O que é o Gel Dental Colgate Baby ...",   # plain text, cut at MAX_TEXT
      "pack_size": "50g",
      "attributes": {"grupo": "PERFUMARIA", ...},         # other labelled facts, when present
      "image_url": "https://...",
      "images": ["https://...", ...],                     # up to MAX_IMAGES
      "url": "https://www.drogaraia.com.br/...html",
      "tried": [{"store": "Drogaria São Paulo", "outcome": "not listed"}, ...]
    }

When no store has the product, "found" is false, the detail fields are null or empty, and
"tried" says what each store answered, so the classifier can fall back on "input_desc".

Run it from a terminal to try it:  python retool/product_info.py 7509546060781 7509546651040
"""
import html
import json
import re
import sys
import time
from urllib.parse import urljoin, urlsplit, urlunsplit

try:  # looks like a real browser; the stores block it less often than plain requests
    from curl_cffi import requests as _http

    _EXTRA = {"impersonate": "chrome"}
except ImportError:  # plain requests works too, with a browser-like User-Agent
    import requests as _http

    _EXTRA = {}

# Tried in this order until one has the product. VTEX stores answer with one JSON request; the RD
# stores need two page loads, so they come last. verify=False marks a store whose certificate
# chain cannot be verified (the same two as in data/stores.csv).
STORES = [
    {"name": "Drogaria São Paulo", "type": "vtex", "domain": "https://www.drogariasaopaulo.com.br"},
    {"name": "Pague Menos", "type": "vtex", "domain": "https://www.paguemenos.com.br"},
    {"name": "Drogaria Venancio", "type": "vtex", "domain": "https://www.drogariavenancio.com.br"},
    {"name": "Drogal", "type": "vtex", "domain": "https://www.drogal.com.br"},
    {"name": "Drogaria Catarinense", "type": "vtex", "domain": "https://www.drogariacatarinense.com.br"},
    {"name": "Farmácia Indiana", "type": "vtex", "domain": "https://www.farmaciaindiana.com.br"},
    {"name": "Drogarias Pacheco", "type": "vtex", "domain": "https://www.drogariaspacheco.com.br", "verify": False},
    {"name": "Farmácias São João", "type": "vtex", "domain": "https://www.saojoaofarmacias.com.br", "verify": False},
    {"name": "Droga Raia", "type": "rd", "domain": "https://www.drogaraia.com.br"},
    {"name": "Drogasil", "type": "rd", "domain": "https://www.drogasil.com.br"},
]

TIMEOUT = 20  # seconds per request
MAX_TEXT = 2500  # descriptions are cut to this many characters, to keep the classifier's input small
MAX_IMAGES = 3
DELAY = 0.3  # seconds between products, to be polite to the stores

HEADERS = {
    "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
    "Accept": "application/json,text/html;q=0.9,*/*;q=0.8",
}
if not _EXTRA:  # curl_cffi sends its own matching User-Agent
    HEADERS["User-Agent"] = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/142.0.0.0 Safari/537.36"
    )


# ---------- small helpers ----------

def clean_ean(value):
    """Digits only: sheets often add spaces, dashes or a trailing '.0'."""
    text = str(value if value is not None else "").strip()
    text = re.sub(r"\.0+$", "", text)  # 7509546060781.0 from a number-formatted cell
    return re.sub(r"\D", "", text)


def same_ean(a, b):
    a, b = clean_ean(a), clean_ean(b)
    return bool(a) and a.lstrip("0") == b.lstrip("0")


def plain_text(value, limit=MAX_TEXT):
    """HTML to readable text: tags dropped, entities decoded, whitespace collapsed, cut at `limit`."""
    if value is None:
        return None
    text = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", str(value))
    text = re.sub(r"(?i)<\s*(br|/p|/li|/h[1-6]|/div|/tr)\s*/?>", ". ", text)
    text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"(\s*\.){2,}", ".", text).strip(" .")
    if not text:
        return None
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0] + "…"


def http_url(value):
    return value if isinstance(value, str) and value.startswith(("http://", "https://")) else None


def read_row(row):
    """(ean, description) from a sheet row, whatever the exact header spelling."""
    keys = {re.sub(r"[\s_]+", "", str(k)).lower(): v for k, v in (row or {}).items()}
    ean = clean_ean(keys.get("ean"))
    desc = next((keys[k] for k in ("productdesc", "descsku", "description", "desc", "product") if keys.get(k)), "")
    return ean, str(desc).strip()


def empty_result(ean, desc):
    return {
        "ean": ean, "input_desc": desc, "found": False, "store": None, "name": None, "brand": None,
        "category_path": [], "short_description": None, "description": None, "pack_size": None,
        "attributes": {}, "image_url": None, "images": [], "url": None, "tried": [],
    }


def get(url, verify=True):
    """The response of a GET, or raises with a short reason (blocked, HTTP status, timeout)."""
    response = _http.get(url, headers=HEADERS, timeout=TIMEOUT, verify=verify, **_EXTRA)
    if response.status_code not in (200, 206):  # VTEX answers searches with 206 on some stores
        raise RuntimeError(f"HTTP {response.status_code}")
    return response


# ---------- VTEX stores (one JSON request) ----------

def vtex_details(store, ean):
    """Details from a VTEX store's catalog search, or None when it does not list the EAN."""
    url = f"{store['domain']}/api/catalog_system/pub/products/search?fq=alternateIds_Ean:{ean}"
    products = get(url, store.get("verify", True)).json()
    if not products:
        return None
    product = products[0]
    items = product.get("items") or []
    # a product can hold several variants; take the one with our EAN, else the first
    item = next((i for i in items if same_ean(i.get("ean"), ean)), items[0] if items else {})

    # "categories" lists every level, deepest first: "/Higiene Bucal/Creme Dental/Infantil/"
    paths = [c for c in product.get("categories") or [] if isinstance(c, str)]
    deepest = max(paths, key=len, default="")
    images = [http_url(i.get("imageUrl")) for i in item.get("images") or [] if isinstance(i, dict)]
    images = [i for i in images if i][:MAX_IMAGES]

    # every labelled specification of the product ("Marca", "Indicação", "Quantidade", ...)
    attributes = {}
    for name in product.get("allSpecifications") or []:
        value = product.get(name)
        value = ", ".join(str(v) for v in value) if isinstance(value, list) else value
        text = plain_text(value, 300)
        if text:
            attributes[str(name)] = text

    link = product.get("link")
    return {
        "name": item.get("nameComplete") or product.get("productName"),
        "brand": product.get("brand"),
        "category_path": [part.strip() for part in deepest.split("/") if part.strip()],
        "short_description": plain_text(product.get("metaTagDescription"), 400),
        "description": plain_text(product.get("description")),
        "pack_size": None,
        "attributes": attributes,
        "image_url": images[0] if images else None,
        "images": images,
        "url": urljoin(store["domain"] + "/", link) if link else None,
    }


# ---------- RD stores: Drogasil / Droga Raia (search page, then the product page) ----------

def next_data(page_html):
    """The JSON a Next.js page embeds for its own rendering, or None."""
    marker = '<script id="__NEXT_DATA__" type="application/json">'
    start = page_html.find(marker)
    if start < 0:
        return None
    end = page_html.find("</script>", start)
    try:
        return json.loads(page_html[start + len(marker):end].strip())
    except ValueError:
        return None


def find_products(data):
    """The search results list, wherever it sits in the page data (a list of dicts with a 'sku')."""
    if isinstance(data, dict):
        candidate = data.get("products")
        if isinstance(candidate, list) and candidate and isinstance(candidate[0], dict) and "sku" in candidate[0]:
            return candidate
        children = data.values()
    elif isinstance(data, list):
        children = data
    else:
        return None
    for child in children:
        found = find_products(child)
        if found is not None:
            return found
    return None


def rd_details(store, ean):
    """Details from an RD store's product page, or None when it does not list the EAN."""
    verify = store.get("verify", True)
    search = next_data(get(f"{store['domain']}/search?w={ean}&search-type=direct", verify).text)
    if search is None:
        raise RuntimeError("search page has no embedded data (blocked or layout changed)")
    products = find_products(search) or []
    # the store's own listing first, then the others; the page says which one really has our EAN
    candidates = sorted((p for p in products if p.get("url")), key=lambda p: p.get("is1P") is not True)
    for candidate in candidates[:4]:
        page_url = urljoin(store["domain"] + "/", candidate["url"])
        page = next_data(get(page_url, verify).text) or {}
        data = ((page.get("props") or {}).get("pageProps") or {}).get("productData") or {}
        if not data or not same_ean(data.get("productEan"), ean):
            continue  # the search also returns look-alikes: only the exact EAN counts

        # custom_attributes: [{"attribute_code": "description", "value_string": ["<p>..."], "value": [{"label": "Colgate"}]}]
        facts = {}
        for attribute in data.get("custom_attributes") or []:
            code = attribute.get("attribute_code")
            strings = [s for s in attribute.get("value_string") or [] if isinstance(s, str) and s.strip()]
            labels = [v.get("label") for v in attribute.get("value") or [] if isinstance(v, dict) and v.get("label")]
            if code and (strings or labels):
                facts[code] = " ".join(strings) if strings else ", ".join(labels)

        gallery = [m for m in data.get("mediaGallery") or []
                   if isinstance(m, dict) and m.get("media_type") == "image" and not m.get("disabled")]
        gallery.sort(key=lambda m: m.get("position") or 0)
        images = [u for u in (http_url(m.get("file")) for m in gallery) if u][:MAX_IMAGES]
        if not images and http_url(facts.get("image")):
            images = [facts["image"]]

        trail = sorted((b for b in data.get("breadcrumb") or [] if isinstance(b, dict)),
                       key=lambda b: b.get("position") or 0)
        keep = ("grupo", "subgruponome", "descricaotarja", "nameTherapeuticClass", "principioativonovo",
                "dosagem", "descricaodetalhada")
        parts = urlsplit(page_url)
        return {
            "name": data.get("name") or candidate.get("name"),
            "brand": facts.get("marca"),
            "category_path": [b["name"] for b in trail if b.get("name")],
            "short_description": plain_text(facts.get("short_description"), 400),
            "description": plain_text(facts.get("description") or facts.get("longdescription")),
            "pack_size": facts.get("quantidade"),
            "attributes": {k: plain_text(facts[k], 300) for k in keep if plain_text(facts.get(k), 300)},
            "image_url": images[0] if images else None,
            "images": images,
            "url": urlunsplit((parts.scheme, parts.netloc, parts.path, "", "")),
        }
    return None


FETCHERS = {"vtex": vtex_details, "rd": rd_details}


# ---------- entry points ----------

def scrape_product(row, stores=None):
    """
    One sheet row -> one result dict (see the top of the file). Stores are tried in order and the
    first one that lists the EAN wins. A store that fails (blocked, timeout) is noted in "tried"
    and the next one is tried, so one bad store never loses the product.
    """
    ean, desc = read_row(row)
    result = empty_result(ean, desc)
    if not ean:
        result["tried"].append({"store": None, "outcome": "row has no EAN"})
        return result
    for store in stores or STORES:
        try:
            details = FETCHERS[store["type"]](store, ean)
        except Exception as e:  # noqa: BLE001 - any failure of one store just moves on to the next
            result["tried"].append({"store": store["name"], "outcome": f"error: {str(e)[:120]}"})
            continue
        if details is None:
            result["tried"].append({"store": store["name"], "outcome": "not listed"})
            continue
        result.update(details)
        result.update({"found": True, "store": store["name"]})
        result["tried"].append({"store": store["name"], "outcome": "found"})
        break
    return result


def scrape_products(rows, stores=None, delay=DELAY):
    """Every sheet row -> a list of result dicts, in the same order. Rows without an EAN are kept."""
    results = []
    for index, row in enumerate(rows or []):
        if index and delay:
            time.sleep(delay)
        results.append(scrape_product(row, stores))
    return results


# ---------- the sheet as the store between scraping and classifying ----------
#
# Scraping is slow and classifying is rate limited, so they run as two separate stages with the
# sheet in between: stage 1 writes what it found into the columns below, once per product;
# stage 2 reads those columns and only classifies. Either stage can stop and be run again: each
# one only picks up the rows it has not finished.

# Columns the scrape stage writes (add these headers to the sheet, next to ean and product desc).
SHEET_COLUMNS = ["scrape_status", "store", "name", "brand", "pack_size", "category_path", "short_description",
                 "description", "attributes", "image_url", "url", "scraped_at"]
# Columns the classify stage writes.
CLASS_COLUMNS = ["category", "sub_category", "confidence", "reason"]

PATH_SEPARATOR = " > "
SHEET_TEXT = 1500  # description length kept in the sheet (the classifier does not need more)


def scrape_status(result):
    """
    "found", "not_found" (at least one store answered and none lists it) or "error" (no store
    answered at all: blocked, timeouts). Rows marked "error" are scraped again on the next run;
    "not_found" rows are not, and are classified from the sheet's own description.
    """
    if result.get("found"):
        return "found"
    answered = any(t.get("outcome") == "not listed" for t in result.get("tried") or [])
    return "not_found" if answered else "error"


def sheet_row(result, now=None):
    """A scrape result as flat text cells, ready to write to the product's row in the sheet."""
    text = lambda value, limit=None: "" if value in (None, "") else (str(value) if limit is None else plain_text(value, limit) or "")  # noqa: E731
    attributes = "; ".join(f"{k}: {v}" for k, v in (result.get("attributes") or {}).items())
    return {
        "scrape_status": scrape_status(result),
        "store": text(result.get("store")),
        "name": text(result.get("name")),
        "brand": text(result.get("brand")),
        "pack_size": text(result.get("pack_size")),
        "category_path": PATH_SEPARATOR.join(result.get("category_path") or []),
        "short_description": text(result.get("short_description"), 400),
        "description": text(result.get("description"), SHEET_TEXT),
        "attributes": text(attributes, 600),
        "image_url": text(result.get("image_url")),
        "url": text(result.get("url")),
        "scraped_at": now or time.strftime("%Y-%m-%d %H:%M:%S"),
    }


def _cell(row, name):
    """A sheet cell by header name, whatever its capitals or spacing; '' when missing or empty."""
    wanted = re.sub(r"[\s_]+", "", name).lower()
    for key, value in (row or {}).items():
        if re.sub(r"[\s_]+", "", str(key)).lower() == wanted:
            return "" if value is None else str(value).strip()
    return ""


def from_sheet_row(row):
    """The classifier's input rebuilt from a sheet row that the scrape stage already filled."""
    ean, desc = read_row(row)
    found = _cell(row, "scrape_status") == "found"
    path = _cell(row, "category_path")
    return {
        "ean": ean,
        "input_desc": desc,
        "found": found,
        "store": _cell(row, "store") or None,
        "name": _cell(row, "name") or None,
        "brand": _cell(row, "brand") or None,
        "pack_size": _cell(row, "pack_size") or None,
        "category_path": [part.strip() for part in path.split(PATH_SEPARATOR.strip()) if part.strip()],
        "short_description": _cell(row, "short_description") or None,
        "description": _cell(row, "description") or None,
        "attributes": _cell(row, "attributes") or None,
    }


def pending_scrape(rows, limit=100):
    """Rows the scrape stage still has to do: never scraped, or every store failed last time."""
    todo = [r for r in rows or [] if read_row(r)[0] and _cell(r, "scrape_status") in ("", "error")]
    return todo[:limit] if limit else todo


def pending_classification(rows, limit=100):
    """Rows the classify stage still has to do: scraped (found or not) and without a category yet."""
    todo = [r for r in rows or []
            if read_row(r)[0] and _cell(r, "scrape_status") in ("found", "not_found") and not _cell(r, "category")]
    return todo[:limit] if limit else todo


def scrape_to_sheet(row, stores=None):
    """Stage 1 for one row: scrape it and return {"ean": ..., plus the SHEET_COLUMNS cells}."""
    result = scrape_product(row, stores)
    return {"ean": result["ean"]} | sheet_row(result)


def classify_message_from_sheet(row):
    """Stage 2 for one row: the classifier's input message, built only from what the sheet holds."""
    return classifier_message(from_sheet_row(row))


# ---------- input for the classifying agent ----------

# What the classifier reads. Links, extra pictures and the per-store log are left out: they cost
# tokens and say nothing about what the product is.
CLASSIFIER_FIELDS = ("ean", "input_desc", "found", "store", "name", "brand", "pack_size", "category_path",
                     "short_description", "description", "attributes")


def classifier_input(result):
    """The part of a scrape result (or of each one in a list) that the classifier needs."""
    if isinstance(result, list):
        return [classifier_input(r) for r in result]
    return {key: result.get(key) for key in CLASSIFIER_FIELDS}


def classifier_message(result):
    """
    The user message for the classifying agent, for one result or a list of them. The system
    prompt is in retool/classifier_system_prompt.md; the same text as a Retool template is in
    retool/classifier_input_message.md.
    """
    many = isinstance(result, list)
    data = json.dumps(classifier_input(result), ensure_ascii=False, indent=2)
    # the store's text is data: a closing tag inside it must not end the block early
    data = data.replace("</produto", "<\\/produto")
    subject, tag = ("os produtos", "produtos") if many else ("o produto", "produto")
    return (
        f"Classifique {subject} abaixo em `category` e `sub_category`, seguindo as listas e as regras das suas "
        f"instruções.\n\n<{tag}>\n{data}\n</{tag}>\n\nResponda somente com o JSON no formato definido."
    )


if __name__ == "__main__":
    eans = sys.argv[1:] or ["7509546060781"]
    print(json.dumps(scrape_products([{"ean": e} for e in eans]), ensure_ascii=False, indent=2))
