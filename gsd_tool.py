#!/usr/bin/env python3
"""
GetShippingDocuments (GSD) test-order tool
==========================================
Paste product lines from an order page -> review -> build payload -> send.

Python 3.8+, standard library only (nothing to pip install).

  Web UI : python3 gsd_tool.py            (opens http://127.0.0.1:8765)
  CLI    : python3 gsd_tool.py --file order.txt [--order-id AB00012345]
                                [--env STG] [--parcels 1,1,2] [--postman out.json]
                                [--send] [--yes]

Secrets (merchant GUIDs, auth headers) live only in .env next to this file,
or in real environment variables of the same name, which take precedence.
gsd_config.json holds non-secret settings only. Secrets never appear in the
generated cURL / Postman output, which use {{base_url}} and {{merchantGUID}},
nor in gsd_runs.
"""
import argparse
import base64
import csv
import html
import datetime as dt
import json
import mimetypes
import os
import re
import shutil
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "gsd_config.json"
ENV_PATH = HERE / ".env"
ENV_EXAMPLE_PATH = HERE / ".env.example"
RUNS_DIR = HERE / "gsd_runs"
LOG_PATH = RUNS_DIR / "runs.csv"
API_PATH = "/Order/GetShippingDocuments"

DEFAULT_CONFIG = {
    "_readme": "Non-secret settings only. Merchant GUIDs and auth headers go in .env.",
    "environments": {
        "INT": "https://connect.bglobale.com",
        "STG": "https://connect2.bglobale.com",
        "PROD": "https://api.global-e.com",
    },
    "default_environment": "STG",
    "allow_prod_send": False,
    "timeout_seconds": 60,
    "verify_ssl": True,
    "parcel_code_format": "{orderId}-P{n}-{ts}",
}


# ----------------------------------------------------------------- config ---
def load_config():
    if not CONFIG_PATH.exists():
        CONFIG_PATH.write_text(json.dumps(DEFAULT_CONFIG, indent=2), encoding="utf-8")
    user = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    for k, v in user.items():
        if isinstance(v, dict) and isinstance(cfg.get(k), dict):
            cfg[k].update(v)
        else:
            cfg[k] = v
    return cfg


# ---------------------------------------------------------------- secrets ---
def ensure_env_file():
    """First run: copy .env.example (the single source of the required keys) to .env,
    with owner-only permissions. Stop with a clear message if neither file exists."""
    if ENV_PATH.exists():
        return
    if not ENV_EXAMPLE_PATH.exists():
        hint = ""
        for undotted in ("env.example", "env.example.txt", "_env.example"):
            if (HERE / undotted).exists():
                hint = (f"\n  Found '{undotted}' - the download dropped the leading dot. Rename it:\n"
                        f"    Mac:     mv {undotted} .env.example\n"
                        f"    Windows: ren {undotted} .env.example")
                break
        sys.exit(f"ERROR: No .env and no .env.example in {HERE}.\n"
                 f"  Put .env.example (from the repo) in this folder and run again.{hint}")
    shutil.copyfile(ENV_EXAMPLE_PATH, ENV_PATH)
    try:
        os.chmod(ENV_PATH, 0o600)
    except OSError:
        pass
    print(f"Created .env from .env.example - fill in your merchant GUID(s) there: {ENV_PATH}")


def read_dotenv():
    """Minimal .env reader: KEY=VALUE lines, # comments, optional quotes and 'export '.
    Re-read on every call so edits apply without restarting."""
    vals = {}
    if not ENV_PATH.exists():
        return vals
    for raw in ENV_PATH.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, val = (s.strip() for s in line.split("=", 1))
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "'\"":
            val = val[1:-1]
        else:
            val = re.split(r"\s+#", val, maxsplit=1)[0].strip()
        vals[key] = val
    return vals


def secret(name):
    """Real environment variable wins; otherwise .env."""
    return (os.environ.get(name) or read_dotenv().get(name) or "").strip()


def merchant_guid(cfg, env):
    return secret(f"GSD_MERCHANT_GUID_{env}")


def secret_headers():
    raw = secret("GSD_EXTRA_HEADERS")
    if not raw:
        return {}
    try:
        h = json.loads(raw)
        if not isinstance(h, dict):
            raise ValueError
        return {str(k): str(v) for k, v in h.items()}
    except ValueError:
        raise ValueError('GSD_EXTRA_HEADERS in .env must be JSON on one line, '
                         'e.g. {"Authorization": "Bearer xxxxx"}') from None


def legacy_secret_warnings(cfg):
    """Flag secrets still sitting in gsd_config.json from the old setup (they are ignored)."""
    w = []
    if any(str(v).strip() for v in (cfg.get("merchantGUID") or {}).values()):
        w.append("gsd_config.json still contains merchantGUID values. They are ignored now - "
                 "move them to .env (GSD_MERCHANT_GUID_<ENV>) and delete them from gsd_config.json.")
    if cfg.get("extra_headers"):
        w.append("gsd_config.json still contains extra_headers. They are ignored now - "
                 "move them to .env as GSD_EXTRA_HEADERS and delete them from gsd_config.json.")
    return w


# ---------------------------------------------------------------- parsing ---
COUNTRY_ISO = {
    "turkey": "TR", "turkiye": "TR", "türkiye": "TR", "china": "CN",
    "mexico": "MX", "united states": "US", "united states of america": "US",
    "usa": "US", "india": "IN", "vietnam": "VN", "viet nam": "VN",
    "portugal": "PT", "italy": "IT", "spain": "ES", "bangladesh": "BD",
    "cambodia": "KH", "indonesia": "ID", "sri lanka": "LK", "pakistan": "PK",
    "peru": "PE", "guatemala": "GT", "honduras": "HN", "el salvador": "SV",
    "nicaragua": "NI", "morocco": "MA", "tunisia": "TN", "egypt": "EG",
    "romania": "RO", "bulgaria": "BG", "poland": "PL", "lithuania": "LT",
    "ukraine": "UA", "myanmar": "MM", "burma": "MM", "thailand": "TH",
    "philippines": "PH", "malaysia": "MY", "taiwan": "TW",
    "south korea": "KR", "korea": "KR", "korea, republic of": "KR",
    "japan": "JP", "hong kong": "HK", "france": "FR", "germany": "DE",
    "united kingdom": "GB", "uk": "GB", "great britain": "GB", "canada": "CA",
    "brazil": "BR", "colombia": "CO", "ethiopia": "ET", "kenya": "KE",
    "madagascar": "MG", "mauritius": "MU", "jordan": "JO", "albania": "AL",
    "north macedonia": "MK", "macedonia": "MK", "serbia": "RS",
    "hungary": "HU", "czech republic": "CZ", "czechia": "CZ",
    "slovakia": "SK", "greece": "GR", "netherlands": "NL", "belgium": "BE",
    "australia": "AU", "dominican republic": "DO", "haiti": "HT",
    "laos": "LA", "nepal": "NP", "israel": "IL", "bosnia and herzegovina": "BA",
}
ISO_CODES = set(COUNTRY_ISO.values())

HEADER_RE = re.compile(r"^\s*([A-Z0-9]{8,20})\s+[-–—]\s+(\S.*?)\s*$")
CODE_FMT_RE = re.compile(r"^\d{7}[A-Z0-9]{3}[A-Z0-9]{3}$")
COLOR_RE = re.compile(r"\b(?i:colou?r)\s*:?\s*([A-Z0-9]{2,4})\b")
SIZE_RE = re.compile(r"\b(?i:size)\s*:?\s*([A-Z0-9]{1,4})\b")
DETAIL_RE = re.compile(
    r"\b(\d[\d.]{5,12})\s+([A-Za-zÀ-ſ][A-Za-zÀ-ſ .,'’()\-]*?)\s+"
    r"(\d+(?:[.,]\d+)?)\s*(?i:lbs?|kg|oz|g)\b\s+(\d+)\b")
# Generic order-number shape: 2-3 letters + 8 or more digits + optional 2-letter suffix
ORDER_ID_RE = re.compile(r"\b([A-Z]{2,3}\d{8,}[A-Z]{0,2})\b")
LOOSE_ID_RE = re.compile(r"^\s*([A-Z]{2}[A-Z0-9]{6,24})\s*$")


def country_to_iso(name):
    if not name:
        return ""
    n = re.sub(r"^the\s+", "", re.sub(r"\s+", " ", name.strip().lower()))
    if len(n) == 2 and n.upper() in ISO_CODES:
        return n.upper()
    return COUNTRY_ISO.get(n, "")


def parse_text(text):
    """Extract order id + product lines. Never guesses: unknowns are left blank and flagged."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    heads = []
    for i, ln in enumerate(lines):
        m = HEADER_RE.match(ln)
        if m and re.search(r"\d", m.group(1)) and re.search(r"[A-Za-z]", m.group(2)):
            rest = m.group(2)
            # Table rows put the other cells on the same line, separated by tabs
            sp = re.search(r"\t|\s{3,}", rest)
            name, tail = (rest[:sp.start()].strip(), rest[sp.start():]) if sp else (rest.strip(), "")
            heads.append((i, m.group(1), name, tail))

    # Order id: known patterns anywhere, else a standalone ID-looking line above the first product
    order_id = ""
    m = ORDER_ID_RE.search(text)
    if m:
        order_id = m.group(1)
    else:
        first = heads[0][0] if heads else len(lines)
        for ln in lines[:first]:
            lm = LOOSE_ID_RE.match(ln)
            if lm and re.search(r"\d", lm.group(1)):
                order_id = lm.group(1)
                break

    items, notes = [], []
    for k, (i, code, name, tail) in enumerate(heads):
        end = heads[k + 1][0] if k + 1 < len(heads) else len(lines)
        block = tail + " " + " ".join(lines[i + 1:end])
        cm, sm, dm = COLOR_RE.search(block), SIZE_RE.search(block), DETAIL_RE.search(block)
        country = dm.group(2).strip() if dm else ""
        iso = country_to_iso(country)
        qty = int(dm.group(4)) if dm else 1
        items.append({
            "code": code, "name": name,
            "color": cm.group(1) if cm else "", "size": sm.group(1) if sm else "",
            "hs": dm.group(1) if dm else "", "country": country, "iso": iso,
            "qty": qty, "parcel": 1,
        })
        if not dm:
            notes.append({"level": "note", "item": k, "msg":
                          "No HS/country/weight/qty line found - quantity defaulted to 1, enter the origin ISO code."})
        elif not iso:
            notes.append({"level": "note", "item": k, "msg":
                          f'Country "{country}" not recognised - enter the 2-letter ISO code yourself.'})
    return {"orderId": order_id, "items": items, "notes": notes}


# --------------------------------------------------------------- building ---
def _norm_items(items):
    out = []
    for it in items or []:
        it = dict(it)
        it["code"] = str(it.get("code", "")).strip()
        it["iso"] = str(it.get("iso", "")).strip().upper()
        for f in ("qty", "parcel"):
            try:
                it[f] = int(str(it.get(f, "")).strip())
            except ValueError:
                it[f] = None
        out.append(it)
    return out


def validate(order_id, items):
    errors, warnings = [], []
    if not order_id:
        errors.append({"item": None, "msg": "Order ID is required."})
    elif not re.fullmatch(r"[A-Za-z0-9_\-]{4,40}", order_id):
        errors.append({"item": None, "msg": "Order ID has unexpected characters."})
    if not items:
        errors.append({"item": None, "msg": "No products to send."})
    seen = {}
    for i, it in enumerate(items):
        code = it["code"]
        if not code:
            errors.append({"item": i, "msg": "Product code is empty."})
            continue
        if re.search(r"\s", code):
            errors.append({"item": i, "msg": "Product code contains spaces."})
        if not re.fullmatch(r"[A-Z]{2}", it["iso"]):
            errors.append({"item": i, "msg": "Origin ISO code missing or not 2 letters"
                           + (f' (country: {it.get("country")})' if it.get("country") else "") + "."})
        if not it["qty"] or it["qty"] < 1:
            errors.append({"item": i, "msg": "Quantity must be a whole number of at least 1."})
        if not it["parcel"] or it["parcel"] < 1:
            errors.append({"item": i, "msg": "Parcel number must be 1 or higher."})
        if CODE_FMT_RE.match(code):
            if it.get("color") and code[7:10] != it["color"]:
                warnings.append({"item": i, "msg": f'Color in code is "{code[7:10]}" but the Color line says "{it["color"]}".'})
            if it.get("size") and code[10:13] != it["size"]:
                warnings.append({"item": i, "msg": f'Size in code is "{code[10:13]}" but the Size line says "{it["size"]}".'})
        else:
            warnings.append({"item": i, "msg": "Code doesn't match the usual 7-digit style + 3 color + 3 size format."})
        if code in seen:
            warnings.append({"item": i, "msg": f"Duplicate of item {seen[code] + 1} - it will be sent as a separate line."})
        else:
            seen[code] = i
    return errors, warnings


def build_all(cfg, req):
    order_id = str(req.get("orderId", "")).strip()
    env = req.get("env") or cfg["default_environment"]
    items = _norm_items(req.get("items"))
    errors, warnings = validate(order_id, items)

    codes_in = {str(k): str(v).strip() for k, v in (req.get("parcelCodes") or {}).items() if str(v).strip()}
    ts = dt.datetime.now().strftime("%y%m%d%H%M")
    groups = {}
    for it in items:
        groups.setdefault(it["parcel"] or 1, []).append(it)
    parcel_codes, parcels = {}, []
    for n in sorted(groups):
        pc = codes_in.get(str(n)) or cfg["parcel_code_format"].format(orderId=order_id or "ORDER", n=n, ts=ts)
        parcel_codes[str(n)] = pc
        parcels.append({
            "ParcelCode": pc,
            "Products": [{"DeliveryQuantity": str(it["qty"] or 1), "ProductCode": it["code"],
                          "OriginCountryCode": it["iso"]} for it in groups[n]],
        })
    body = {"OrderId": order_id, "Parcels": parcels}
    return {
        "errors": errors, "warnings": warnings, "parcelCodes": parcel_codes, "body": body,
        "curl": curl_for(body), "postman": postman_for(order_id, body, cfg["environments"].get(env, "")),
    }


def curl_for(body):
    raw = json.dumps(body, indent=2).replace("'", "'\\''")
    return ("curl --location --request POST '{{base_url}}" + API_PATH + "?merchantGUID={{merchantGUID}}' \\\n"
            "--header 'Content-Type: application/json' \\\n"
            f"--data-raw '{raw}'")


def postman_for(order_id, body, base_url):
    return {
        "info": {"name": f"GSD - {order_id}",
                 "schema": "https://schema.getpostman.com/json/collection/v2.1.0/collection.json"},
        "item": [{
            "name": f"GetShippingDocuments - {order_id}",
            "request": {
                "method": "POST",
                "header": [{"key": "Content-Type", "value": "application/json"}],
                "body": {"mode": "raw", "raw": json.dumps(body, indent=2), "options": {"raw": {"language": "json"}}},
                "url": {"raw": "{{base_url}}" + API_PATH + "?merchantGUID={{merchantGUID}}",
                        "host": ["{{base_url}}"], "path": ["Order", "GetShippingDocuments"],
                        "query": [{"key": "merchantGUID", "value": "{{merchantGUID}}"}]},
            },
        }],
        "variable": [{"key": "base_url", "value": base_url}, {"key": "merchantGUID", "value": ""}],
    }


# ---------------------------------------------------------------- sending ---
DOC_SIGNATURES = {"JVBER": "pdf", "iVBOR": "png", "/9j/": "jpg", "XlhB": "zpl"}


def _walk(obj, path=""):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from _walk(v, f"{path}.{k}" if path else str(k))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _walk(v, f"{path}[{i}]")
    elif isinstance(obj, str):
        yield path, obj


def handle_send(cfg, req):
    res = build_all(cfg, req)
    env = req.get("env") or cfg["default_environment"]
    blocked = [e["msg"] for e in res["errors"]]
    guid = merchant_guid(cfg, env)
    if env not in cfg["environments"]:
        blocked.append(f"Unknown environment {env}.")
    if not guid:
        blocked.append(f"No merchantGUID set for {env}. Add GSD_MERCHANT_GUID_{env}=... to the .env file.")
    try:
        extra = secret_headers()
    except ValueError as e:
        extra = {}
        blocked.append(str(e))
    if env == "PROD" and not cfg.get("allow_prod_send"):
        blocked.append("Sending to PROD is switched off (allow_prod_send in gsd_config.json).")
    if res["warnings"] and not req.get("ack"):
        blocked.append("There are warnings - review them and tick the confirmation before sending.")
    if blocked:
        return {"sent": False, "blocked": blocked}

    body = res["body"]
    base = cfg["environments"][env].rstrip("/")
    url = f"{base}{API_PATH}?merchantGUID={urllib.parse.quote(guid)}"
    masked = f"{base}{API_PATH}?merchantGUID=***"
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    headers.update(extra)
    ctx = None if cfg.get("verify_ssl", True) else ssl._create_unverified_context()
    request = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers, method="POST")

    t0 = time.time()
    status, raw, net_err = None, b"", None
    try:
        with urllib.request.urlopen(request, timeout=cfg.get("timeout_seconds", 60), context=ctx) as r:
            status, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        net_err = str(getattr(e, "reason", e))
    elapsed = int((time.time() - t0) * 1000)

    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    folder_name = f"{stamp}_{re.sub(r'[^A-Za-z0-9_-]', '_', body['OrderId'])}_{env}"
    folder, k = RUNS_DIR / folder_name, 1
    while folder.exists():
        k += 1
        folder = RUNS_DIR / f"{folder_name}_{k}"
    folder_name = folder.name
    folder.mkdir(parents=True)
    (folder / "request.json").write_text(json.dumps({"env": env, "url": masked, "body": body}, indent=2), encoding="utf-8")

    text = raw.decode("utf-8", errors="replace")
    parsed = None
    try:
        parsed = json.loads(text) if text.strip() else None
    except json.JSONDecodeError:
        pass
    if parsed is not None:
        (folder / "response.json").write_text(json.dumps(parsed, indent=2), encoding="utf-8")
    else:
        (folder / "response.txt").write_text(net_err or text, encoding="utf-8")

    files, links = [], []
    if parsed is not None:
        for path, s in _walk(parsed):
            st = s.lstrip()
            ext = next((e for sig, e in DOC_SIGNATURES.items() if st.startswith(sig)), None)
            if ext and len(st) > 200:
                try:
                    data = base64.b64decode(st, validate=False)
                    fname = f"{len(files) + 1:02d}_{re.sub(r'[^A-Za-z0-9]+', '_', path)[-60:]}.{ext}"
                    (folder / fname).write_bytes(data)
                    files.append({"name": fname, "url": f"/runs/{folder_name}/{fname}"})
                except (ValueError, base64.binascii.Error):
                    pass
            elif st.startswith("http") and re.search(r"url|link|document|label|invoice", path, re.I):
                links.append({"field": path, "url": st})

    is_success = parsed.get("IsSuccess") if isinstance(parsed, dict) else None
    api_errors = parsed.get("Errors") if isinstance(parsed, dict) else None

    RUNS_DIR.mkdir(exist_ok=True)
    new_log = not LOG_PATH.exists()
    with LOG_PATH.open("a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new_log:
            w.writerow(["timestamp", "env", "orderId", "parcels", "products", "http_status",
                        "is_success", "errors", "folder"])
        w.writerow([stamp, env, body["OrderId"], len(body["Parcels"]),
                    sum(len(p["Products"]) for p in body["Parcels"]), status if status else "",
                    is_success, json.dumps(api_errors) if api_errors else (net_err or ""), folder_name])

    return {"sent": True, "status": status, "networkError": net_err, "isSuccess": is_success,
            "apiErrors": api_errors, "files": files, "links": links, "folder": str(folder),
            "elapsedMs": elapsed, "raw": (json.dumps(parsed, indent=2) if parsed is not None else (net_err or text))[:200000]}


def recent_runs(n=20):
    if not LOG_PATH.exists():
        return []
    with LOG_PATH.open(encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    return rows[-n:][::-1]


# ------------------------------------------------------------ bookmarklet ---
# Runs inside the user's own (already signed-in, SSO-authenticated) browser tab on the order page.
# It turns the page DOM into text (hidden tabs included, table cells tab-separated)
# and opens this tool with that text in the URL fragment. The fragment never
# leaves the browser, and no cookies or credentials are involved.
BOOKMARKLET = r"""javascript:(()=>{const B=new Set(['DIV','P','TR','LI','UL','OL','TABLE','TBODY','THEAD','TFOOT','SECTION','ARTICLE','MAIN','ASIDE','NAV','H1','H2','H3','H4','H5','H6','FORM','FIELDSET','DL','DT','DD','HEADER','FOOTER','BR','HR','PRE']),X=new Set(['SCRIPT','STYLE','NOSCRIPT','TEMPLATE','SVG','IFRAME','SELECT','OPTION','BUTTON']);let o='';const w=n=>{if(n.nodeType===3){o+=n.nodeValue.replace(/\s+/g,' ');return}if(n.nodeType!==1)return;const g=n.nodeName.toUpperCase();if(X.has(g))return;const b=B.has(g);if(b)o+='\n';for(const c of n.childNodes)w(c);o+=(g==='TD'||g==='TH')?'\t':(b?'\n':' ')};w(document.body);const t=o.split('\n').map(l=>l.replace(/[ \t]+/g,m=>m.indexOf('\t')>-1?'\t':' ').trim()).filter(Boolean).join('\n');const id=new URLSearchParams(location.search).get('orderID')||new URLSearchParams(location.search).get('orderId')||'';window.open('__ORIGIN__/\x23import='+encodeURIComponent(JSON.stringify({text:t,orderId:id,src:location.href})),'gsd_tool')})()"""


def bookmarklet(port):
    return BOOKMARKLET.replace("__ORIGIN__", f"http://127.0.0.1:{port}")


# ----------------------------------------------------------------- server ---
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, data, ctype="application/json"):
        payload = data if isinstance(data, bytes) else (
            data.encode() if isinstance(data, str) else json.dumps(data).encode())
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/":
            bm = html.escape(bookmarklet(self.server.server_port), quote=True)
            return self._send(200, PAGE.replace("__BOOKMARKLET__", bm), "text/html; charset=utf-8")
        if path == "/api/config":
            cfg = load_config()
            envs = list(cfg["environments"])
            return self._send(200, {"environments": envs, "default": cfg["default_environment"],
                                    "guidSet": {e: bool(merchant_guid(cfg, e)) for e in envs},
                                    "allowProd": bool(cfg.get("allow_prod_send")),
                                    "warnings": legacy_secret_warnings(cfg)})
        if path == "/api/runs":
            return self._send(200, recent_runs())
        if path.startswith("/runs/"):
            p = (RUNS_DIR / urllib.parse.unquote(path[len("/runs/"):])).resolve()
            if RUNS_DIR.resolve() in p.parents and p.is_file():
                return self._send(200, p.read_bytes(), mimetypes.guess_type(p.name)[0] or "application/octet-stream")
        self._send(404, {"error": "not found"})

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        try:
            n = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(n) or b"{}")
            cfg = load_config()
            if path == "/api/parse":
                return self._send(200, parse_text(req.get("text", "")))
            if path == "/api/build":
                return self._send(200, build_all(cfg, req))
            if path == "/api/send":
                return self._send(200, handle_send(cfg, req))
            self._send(404, {"error": "not found"})
        except Exception as e:  # surface errors in the UI instead of a silent failure
            self._send(500, {"error": f"{type(e).__name__}: {e}"})


# -------------------------------------------------------------------- CLI ---
def run_cli(args, cfg):
    text = sys.stdin.read() if args.file == "-" else Path(args.file).read_text(encoding="utf-8")
    parsed = parse_text(text)
    items = parsed["items"]
    if args.parcels:
        nums = [int(x) for x in args.parcels.split(",")]
        if len(nums) != len(items):
            print(f"--parcels has {len(nums)} values but {len(items)} items were parsed.")
            return 2
        for it, n in zip(items, nums):
            it["parcel"] = n
    order_id = args.order_id or parsed["orderId"]
    env = args.env or cfg["default_environment"]

    print(f"\nOrder ID: {order_id or '(not found)'}   Environment: {env}\n")
    print(f"{'#':>2}  {'Code':<16}{'Origin':<16}{'ISO':<5}{'Qty':<5}{'Parcel':<7}Product")
    for i, it in enumerate(items, 1):
        print(f"{i:>2}  {it['code']:<16}{(it['country'] or '-'):<16}{(it['iso'] or '??'):<5}"
              f"{it['qty']:<5}{it['parcel']:<7}{it['name']}")
    for n in parsed["notes"]:
        print(f"  note  item {n['item'] + 1}: {n['msg']}")

    req = {"orderId": order_id, "env": env, "items": items, "parcelCodes": {}, "ack": args.yes}
    res = build_all(cfg, req)
    for e in res["errors"]:
        print(f"  ERROR {'item ' + str(e['item'] + 1) + ': ' if e['item'] is not None else ''}{e['msg']}")
    for w in res["warnings"]:
        print(f"  WARN  item {w['item'] + 1}: {w['msg']}")
    print("\n" + json.dumps(res["body"], indent=2))
    if args.postman:
        Path(args.postman).write_text(json.dumps(res["postman"], indent=2), encoding="utf-8")
        print(f"\nPostman collection written to {args.postman}")
    if not args.send:
        return 1 if res["errors"] else 0

    r = handle_send(cfg, req)
    if not r["sent"]:
        print("\nNOT SENT:\n  - " + "\n  - ".join(r["blocked"]))
        return 2
    print(f"\nHTTP {r['status']}  IsSuccess={r['isSuccess']}  ({r['elapsedMs']} ms)")
    if r["networkError"]:
        print(f"Network error: {r['networkError']}")
    if r["apiErrors"]:
        print("Errors: " + json.dumps(r["apiErrors"], indent=2))
    for f in r["files"]:
        print(f"Saved document: {f['name']}")
    print(f"Run folder: {r['folder']}")
    return 0 if r["isSuccess"] is True else 1


def main():
    ap = argparse.ArgumentParser(description="GetShippingDocuments test-order tool")
    ap.add_argument("--file", help="Order text file to parse (use - for stdin). Omit to start the web UI.")
    ap.add_argument("--order-id")
    ap.add_argument("--env")
    ap.add_argument("--parcels", help="Comma-separated parcel number per item, e.g. 1,1,2")
    ap.add_argument("--postman", help="Write a Postman v2.1 collection to this path")
    ap.add_argument("--send", action="store_true", help="Send the request")
    ap.add_argument("--yes", action="store_true", help="Accept warnings when sending")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()
    cfg = load_config()
    ensure_env_file()
    for w in legacy_secret_warnings(cfg):
        print(f"WARNING: {w}")

    if args.file:
        sys.exit(run_cli(args, cfg))

    srv = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    url = f"http://127.0.0.1:{args.port}"
    print(f"GSD tool running at {url}  (settings: {CONFIG_PATH.name}, secrets: {ENV_PATH.name})  Ctrl+C to stop")
    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


# ------------------------------------------------------------------- page ---
PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>GSD test-order tool</title>
<style>
:root{--bg:#f6f5f2;--card:#fff;--ink:#1d1d1b;--mut:#6b6b66;--line:#e3e1dc;--ok:#1f7a3f;--warn:#8a5a00;--err:#b3261e}
*{box-sizing:border-box}body{margin:0;font:14px/1.45 -apple-system,"Segoe UI",Roboto,sans-serif;background:var(--bg);color:var(--ink)}
header{display:flex;align-items:center;gap:12px;padding:12px 24px;border-bottom:1px solid var(--line);background:#fff;position:sticky;top:0;z-index:2}
header h1{font-size:15px;margin:0;font-weight:600}.sp{flex:1}
main{max-width:1200px;margin:0 auto;padding:20px 24px;display:grid;gap:16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px}
.card h2{font-size:12px;text-transform:uppercase;letter-spacing:.07em;color:var(--mut);margin:0 0 12px;font-weight:600}
textarea{width:100%;min-height:150px;font:12px/1.4 ui-monospace,Menlo,Consolas,monospace;border:1px solid var(--line);border-radius:8px;padding:10px;resize:vertical}
input,select{font:inherit;border:1px solid var(--line);border-radius:6px;padding:6px 8px;background:#fff;color:var(--ink)}
input:focus,select:focus,textarea:focus{outline:2px solid #1d1d1b22;border-color:var(--ink)}
button{font:inherit;border:1px solid var(--ink);background:var(--ink);color:#fff;border-radius:6px;padding:7px 14px;cursor:pointer}
button.ghost{background:#fff;color:var(--ink);border-color:var(--line)}button:disabled{opacity:.35;cursor:not-allowed}
.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:6px;border-bottom:1px solid var(--line);vertical-align:middle}
th{font-size:12px;color:var(--mut);font-weight:500}
td input{width:100%}td.code input,.mono{font-family:ui-monospace,Menlo,Consolas,monospace}td.code input{min-width:150px}
input.iso{width:54px;text-transform:uppercase}input.num{width:64px}
tr.warn td{background:#fff8e6}tr.err td{background:#fdecea}
.msgs{margin:10px 0 0;padding:0;list-style:none;display:grid;gap:4px}
.msgs li{padding:6px 10px;border-radius:6px;font-size:13px}
.msgs .error{background:#fdecea;color:var(--err)}.msgs .warn{background:#fff8e6;color:var(--warn)}.msgs .note{background:#f1f0ec;color:var(--mut)}
.tabs{display:flex;gap:4px;margin-bottom:8px}.tabs button{background:#fff;color:var(--mut);border-color:var(--line)}.tabs button.on{color:var(--ink);border-color:var(--ink)}
pre{margin:0;background:#1d1d1b;color:#f3f1ea;padding:12px;border-radius:8px;overflow:auto;max-height:420px;font:12px/1.45 ui-monospace,Menlo,Consolas,monospace;white-space:pre}
.badge{font-size:12px;padding:3px 9px;border-radius:999px;border:1px solid var(--line)}
.badge.ok{color:var(--ok);border-color:#b9dcc5}.badge.no{color:var(--err);border-color:#f0c4c0}
.result{font-size:15px;font-weight:600;margin-bottom:8px}.result.ok{color:var(--ok)}.result.bad{color:var(--err)}
.muted{color:var(--mut);font-size:12px}a{color:inherit}
details summary{cursor:pointer;margin:8px 0}
a.bm{display:inline-block;padding:8px 14px;border-radius:6px;background:#2f6f6a;color:#fff;text-decoration:none;font-weight:600;cursor:grab;white-space:nowrap}
.card.flash{outline:2px solid #2f6f6a}
</style></head><body>
<header><h1>GetShippingDocuments &middot; test orders</h1><span class="sp"></span>
<label class="muted" for="env">Environment</label><select id="env"></select><span id="guid" class="badge"></span></header>
<main>
<section class="card"><h2>0 &middot; Pull from the order page (one-time setup)</h2>
<div class="row"><a class="bm" href="__BOOKMARKLET__" onclick="event.preventDefault();alert('Drag this button to your bookmarks bar, then click it while on an order page.')">&#8599; Send to GSD</a>
<span class="muted">Drag this to your bookmarks bar. Then open any order in the Global-e admin (signed in through your usual SSO) and click it. The order opens here already parsed.<br>
It reads the page in your own browser tab; no passwords or cookies are passed to this tool. Keep this tool running while you use it.</span></div></section>

<section class="card"><h2>1 &middot; Paste order</h2>
<textarea id="paste" placeholder="Paste the product lines from the order details page. Copying the whole page is fine; everything except product lines is ignored."></textarea>
<div class="row" style="margin-top:10px"><button id="parseBtn">Parse</button>
<label>Order ID <input id="orderId" class="mono" placeholder="AB00012345" style="width:220px"></label>
<span id="parseInfo" class="muted"></span></div></section>

<section class="card"><h2>2 &middot; Review items</h2>
<table><thead><tr><th>#</th><th>Product code</th><th>Product</th><th>Color / Size</th><th>Origin</th><th>ISO</th><th>Qty</th><th>Parcel</th><th></th></tr></thead>
<tbody id="items"><tr><td colspan="9" class="muted">Nothing parsed yet.</td></tr></tbody></table>
<div class="row" style="margin-top:10px"><button class="ghost" id="addRow">Add row</button>
<span class="muted">Multi-parcel: give items different parcel numbers.</span></div>
<div id="parcelCodes" class="row" style="margin-top:12px"></div>
<ul id="msgs" class="msgs"></ul></section>

<section class="card"><h2>3 &middot; Request</h2>
<div class="tabs"><button data-t="body" class="on">JSON body</button><button data-t="curl">cURL</button><button data-t="postman">Postman collection</button></div>
<pre id="out">The request appears here once items are parsed.</pre>
<div class="row" style="margin-top:10px"><button class="ghost" id="copyBtn">Copy</button><button class="ghost" id="dlBtn">Download Postman collection</button>
<span class="sp"></span><label id="ackWrap" class="muted" style="display:none"><input type="checkbox" id="ack"> I've reviewed the warnings</label>
<button id="sendBtn" disabled>Send</button></div></section>

<section class="card"><h2>4 &middot; Response</h2><div id="resp" class="muted">Nothing sent yet.</div></section>
<section class="card"><h2>Recent runs</h2><div id="runs" class="muted">None yet.</div></section>
</main>
<script>
const $=s=>document.querySelector(s);
const S={items:[],parcelCodes:{},notes:[],b:null,tab:'body',cfg:null,pcKeys:''};
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
async function api(p,d){const r=await fetch(p,d===undefined?{}:{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(d)});const j=await r.json();if(j&&j.error&&!r.ok)alertBox(j.error);return j;}
function alertBox(m){$('#resp').innerHTML=`<div class="result bad">Tool error</div><pre>${esc(m)}</pre>`;}

async function init(){S.cfg=await api('/api/config');$('#env').innerHTML=S.cfg.environments.map(e=>`<option ${e===S.cfg.default?'selected':''}>${e}</option>`).join('');
 $('#env').onchange=()=>{envBadge();build();};envBadge();loadRuns();importFromHash();
 if(S.cfg.warnings&&S.cfg.warnings.length){const d=document.createElement('section');d.className='card';
  d.innerHTML='<ul class="msgs">'+S.cfg.warnings.map(w=>`<li class="error">${esc(w)}</li>`).join('')+'</ul>';document.querySelector('main').prepend(d);}}
function envBadge(){const e=$('#env').value,ok=S.cfg.guidSet[e];const b=$('#guid');b.className='badge '+(ok?'ok':'no');
 b.textContent=ok?'merchantGUID set':`merchantGUID missing (.env: GSD_MERCHANT_GUID_${e})`;$('#sendBtn').textContent='Send to '+e;updateSend();}

async function doParse(forcedId,src){const r=await api('/api/parse',{text:$('#paste').value});
 S.items=r.items;S.notes=r.notes;S.parcelCodes={};S.pcKeys='';const oid=forcedId||r.orderId||'';$('#orderId').value=oid;$('#ack').checked=false;
 let info=`${r.items.length} item(s) found`+(oid?' · Order ID '+oid:' · no Order ID found, enter it');
 if(src)info='Imported from order page · '+info+(r.items.length?'':' — no product lines on that page. Open the view that lists the products and click the bookmark again.');
 $('#parseInfo').textContent=info;renderItems();build();}
$('#parseBtn').onclick=()=>doParse();
function importFromHash(){const h=location.hash;if(!h.startsWith('#import='))return;let d;
 try{d=JSON.parse(decodeURIComponent(h.slice(8)));}catch(e){return;}
 history.replaceState(null,'',location.pathname);$('#paste').value=d.text||'';doParse(d.orderId,d.src||'order page');
 window.scrollTo({top:0,behavior:'smooth'});}
window.addEventListener('hashchange',importFromHash);

function renderItems(){const tb=$('#items');if(!S.items.length){tb.innerHTML='<tr><td colspan="9" class="muted">Nothing parsed yet.</td></tr>';return;}
 tb.innerHTML=S.items.map((it,i)=>`<tr data-i="${i}"><td>${i+1}</td><td class="code"><input data-f="code" value="${esc(it.code)}"></td>
 <td>${esc(it.name)}</td><td class="muted mono">${esc(it.color||'–')} / ${esc(it.size||'–')}</td><td>${esc(it.country||'–')}</td>
 <td><input class="iso" data-f="iso" maxlength="2" value="${esc(it.iso)}"></td><td><input class="num" data-f="qty" type="number" min="1" value="${esc(it.qty)}"></td>
 <td><input class="num" data-f="parcel" type="number" min="1" value="${esc(it.parcel)}"></td><td><button class="ghost" data-del="${i}" title="Remove row">×</button></td></tr>`).join('');}
$('#items').addEventListener('input',e=>{const f=e.target.dataset.f;if(!f)return;const i=+e.target.closest('tr').dataset.i;
 S.items[i][f]=f==='iso'?e.target.value.toUpperCase():e.target.value;S.notes=S.notes.filter(n=>n.item!==i);schedule();});
$('#items').addEventListener('click',e=>{const d=e.target.dataset.del;if(d===undefined)return;S.items.splice(+d,1);
 S.notes=S.notes.filter(n=>n.item!==+d).map(n=>({...n,item:n.item>+d?n.item-1:n.item}));renderItems();build();});
$('#addRow').onclick=()=>{S.items.push({code:'',name:'(added manually)',color:'',size:'',country:'',iso:'',qty:1,parcel:1});renderItems();build();};
$('#orderId').addEventListener('input',()=>{S.parcelCodes={};S.pcKeys='';schedule();});
$('#ack').onchange=updateSend;
let tmr;function schedule(){clearTimeout(tmr);tmr=setTimeout(build,250);}
function req(){return{orderId:$('#orderId').value.trim(),env:$('#env').value,items:S.items,parcelCodes:S.parcelCodes};}

async function build(){if(!S.items.length){S.b=null;$('#out').textContent='The request appears here once items are parsed.';$('#msgs').innerHTML='';$('#parcelCodes').innerHTML='';updateSend();return;}
 const r=await api('/api/build',req());if(r.error)return;S.b=r;S.parcelCodes=r.parcelCodes;renderParcelCodes();renderMsgs();renderOut();markRows();updateSend();}

function renderParcelCodes(){const keys=Object.keys(S.parcelCodes).join(',');if(keys===S.pcKeys)return;S.pcKeys=keys;
 $('#parcelCodes').innerHTML='<span class="muted">Parcel codes:</span>'+Object.entries(S.parcelCodes).map(([n,c])=>
 `<label class="muted">#${esc(n)} <input class="mono" data-pc="${esc(n)}" value="${esc(c)}" style="width:250px"></label>`).join('');
 $('#parcelCodes').querySelectorAll('input').forEach(inp=>inp.oninput=()=>{S.parcelCodes[inp.dataset.pc]=inp.value;schedule();});}

function lbl(m){return m.item===null||m.item===undefined?'':`Item ${m.item+1}: `;}
function renderMsgs(){const r=S.b;const all=[...r.errors.map(m=>({...m,c:'error'})),...r.warnings.map(m=>({...m,c:'warn'})),...S.notes.map(m=>({...m,c:'note'}))];
 $('#msgs').innerHTML=all.map(m=>`<li class="${m.c}">${esc(lbl(m)+m.msg)}</li>`).join('');}
function markRows(){document.querySelectorAll('#items tr[data-i]').forEach(tr=>{const i=+tr.dataset.i;
 tr.className=S.b.errors.some(e=>e.item===i)?'err':S.b.warnings.some(w=>w.item===i)?'warn':'';});}
function renderOut(){if(!S.b)return;const r=S.b;$('#out').textContent=S.tab==='body'?JSON.stringify(r.body,null,2):S.tab==='curl'?r.curl:JSON.stringify(r.postman,null,2);}
document.querySelectorAll('.tabs button').forEach(b=>b.onclick=()=>{document.querySelectorAll('.tabs button').forEach(x=>x.classList.remove('on'));b.classList.add('on');S.tab=b.dataset.t;renderOut();});
function updateSend(){const b=S.b,e=$('#env').value;const hasW=!!(b&&b.warnings.length);$('#ackWrap').style.display=hasW?'':'none';
 $('#sendBtn').disabled=!b||b.errors.length>0||!S.cfg||!S.cfg.guidSet[e]||(hasW&&!$('#ack').checked)||(e==='PROD'&&!S.cfg.allowProd);}

$('#copyBtn').onclick=()=>navigator.clipboard.writeText($('#out').textContent);
$('#dlBtn').onclick=()=>{if(!S.b)return;const blob=new Blob([JSON.stringify(S.b.postman,null,2)],{type:'application/json'});
 const a=document.createElement('a');a.href=URL.createObjectURL(blob);a.download=`GSD - ${S.b.body.OrderId||'order'}.postman_collection.json`;a.click();};

$('#sendBtn').onclick=async()=>{const e=$('#env').value;if(e==='PROD'&&!confirm('Send this to PROD?'))return;
 $('#sendBtn').disabled=true;$('#resp').innerHTML='<span class="muted">Sending…</span>';
 const r=await api('/api/send',{...req(),ack:$('#ack').checked});if(!r.error)renderResp(r);loadRuns();updateSend();};

function renderResp(r){if(!r.sent){$('#resp').innerHTML=`<div class="result bad">Not sent</div><ul class="msgs">${r.blocked.map(m=>`<li class="error">${esc(m)}</li>`).join('')}</ul>`;return;}
 const ok=r.isSuccess===true;let h=`<div class="result ${ok?'ok':'bad'}">${ok?'IsSuccess = true':(r.networkError?'Could not reach the API':'IsSuccess is not true')}
 <span class="muted"> · HTTP ${r.status??'—'} · ${r.elapsedMs} ms</span></div>`;
 if(r.networkError)h+=`<ul class="msgs"><li class="error">${esc(r.networkError)} (check VPN / IP whitelisting)</li></ul>`;
 if(r.apiErrors)h+=`<div class="muted">Errors</div><pre>${esc(JSON.stringify(r.apiErrors,null,2))}</pre>`;
 if(r.files.length)h+='<p>Documents: '+r.files.map(f=>`<a href="${esc(f.url)}" target="_blank">${esc(f.name)}</a>`).join(' · ')+'</p>';
 if(r.links.length)h+='<p>Links: '+r.links.map(l=>`<a href="${esc(l.url)}" target="_blank">${esc(l.field)}</a>`).join(' · ')+'</p>';
 h+=`<details><summary class="muted">Raw response</summary><pre>${esc(r.raw)}</pre></details><div class="muted">Saved to ${esc(r.folder)}</div>`;$('#resp').innerHTML=h;}

async function loadRuns(){const rows=await api('/api/runs');if(!rows.length)return;
 $('#runs').innerHTML='<table><thead><tr><th>When</th><th>Env</th><th>Order</th><th>Parcels</th><th>Products</th><th>HTTP</th><th>IsSuccess</th><th>Errors</th></tr></thead><tbody>'+
 rows.map(r=>`<tr><td class="mono">${esc(r.timestamp)}</td><td>${esc(r.env)}</td><td class="mono">${esc(r.orderId)}</td><td>${esc(r.parcels)}</td><td>${esc(r.products)}</td><td>${esc(r.http_status)}</td><td>${esc(r.is_success)}</td><td class="muted">${esc((r.errors||'').slice(0,120))}</td></tr>`).join('')+'</tbody></table>';}
init();
</script></body></html>"""

if __name__ == "__main__":
    main()
