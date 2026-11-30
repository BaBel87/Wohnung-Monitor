#!/usr/bin/env python3
"""
Wohnungs-Monitor

Prüft Webseiten auf neue Inserate und meldet sie per Telegram und/oder E-Mail.

  Einstellungen (Webseiten, Filter):  config.yaml
  Zugangsdaten (Telegram, E-Mail):    Umgebungsvariablen, auf GitHub als Secrets
  Bereits gemeldete Inserate:         state/seen.json (wird automatisch gepflegt)

Aufruf:
  python monitor.py              normaler Durchlauf
  python monitor.py --test       nur eine Testnachricht an alle Kanäle senden
  python monitor.py --dry-run    prüfen und anzeigen, aber nichts senden oder speichern
"""

import argparse
import hashlib
import html
import json
import os
import re
import smtplib
import sys
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import urljoin

import requests
import yaml
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent
DEFAULT_CONFIG = ROOT / "config.yaml"
STATE_FILE = ROOT / "state" / "seen.json"

USER_AGENT = "Mozilla/5.0 (compatible; privater Wohnungs-Monitor)"
TIMEOUT = 30

DEFAULT_SETTINGS = {
    # Beim allerersten Durchlauf einer Seite auch die schon vorhandenen Inserate melden?
    "notify_on_first_run": True,
    # Höchstens so viele Einzelnachrichten pro Seite und Durchlauf, der Rest kommt als Sammelnachricht.
    "max_messages_per_run": 10,
    # Nach so vielen Fehlversuchen in Folge kommt eine Warnung (8 x 15 Minuten = etwa 2 Stunden).
    "error_alert_after": 8,
    # Ein verschwundenes Inserat wird nach so vielen Tagen vergessen. Taucht es später
    # wieder auf, wird es erneut gemeldet.
    "forget_after_days": 30,
}

KNOWN_FIELDS = ("id", "title", "type", "address", "city", "district", "offer", "rooms", "area",
                "rent", "available", "url", "wbs", "image", "note")
NUMERIC_FIELDS = ("rooms", "area", "rent")
TEXT_FIELDS = ("title", "type", "address", "city", "district", "offer", "available", "note")
EMPTY_WORDS = ("null", "none", "undefined", "n/a", "-", "k.a.", "k. a.")


def log(msg):
    print(msg, flush=True)


# --------------------------------------------------------------------------
# Hilfsfunktionen
# --------------------------------------------------------------------------

def now_utc():
    return datetime.now(timezone.utc)


def env(name):
    """Liest eine Umgebungsvariable. Leere Werte (fehlende GitHub-Secrets) zählen als nicht gesetzt."""
    value = os.environ.get(name, "")
    value = value.strip()
    return value or None


def split_list(value):
    if not value:
        return []
    return [part.strip() for part in re.split(r"[,;\s]+", value) if part.strip()]


def parse_number(value, number_format="de"):
    """
    Macht aus '1.234,56 EUR', '2,5 Zimmer', '55.3' oder 780 eine Zahl. Unbekannt -> None.
    number_format 'plain': Werte wie '1656.70' aus Datenschnittstellen (Punkt = Komma).
    number_format 'de': deutsche Schreibweise, '1.200' = eintausendzweihundert.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if number_format == "plain":
        try:
            return float(str(value).strip())
        except ValueError:
            pass
    match = re.search(r"\d[\d.,]*", str(value))
    if not match:
        return None
    num = match.group(0).rstrip(".,")
    if "," in num and "." in num:
        if num.rfind(",") > num.rfind("."):      # deutsch: 1.234,56
            num = num.replace(".", "").replace(",", ".")
        else:                                    # englisch: 1,234.56
            num = num.replace(",", "")
    elif "," in num:
        if num.count(",") > 1:                   # 1,234,567
            num = num.replace(",", "")
        else:                                    # 2,5 oder 55,30
            num = num.replace(",", ".")
    elif num.count(".") > 1:                     # 1.234.567
        num = num.replace(".", "")
    elif num.count(".") == 1:
        left, right = num.split(".")
        if len(right) == 3 and 1 <= len(left) <= 3:  # 1.200 = Tausenderpunkt
            num = left + right
    try:
        return float(num)
    except ValueError:
        return None


def parse_bool(value):
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    text = str(value).strip().lower()
    if text in ("true", "1", "yes", "ja", "y"):
        return True
    if text in ("false", "0", "no", "nein", "n", ""):
        return False
    return None


def format_number(value):
    """Deutsche Schreibweise: 1234.5 -> '1.234,5'."""
    if value is None:
        return None
    if float(value).is_integer():
        text = f"{int(value):,}"
    else:
        text = f"{value:,.2f}".rstrip("0").rstrip(".")
    return text.replace(",", "X").replace(".", ",").replace("X", ".")


def maybe_json(value):
    """Manche Seiten verpacken JSON als Text in JSON. Solche Texte werden ausgepackt."""
    if isinstance(value, str) and value.strip()[:1] in ("{", "["):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def get_path(data, path):
    """
    Holt einen Wert aus verschachteltem JSON, z.B. 'result' oder 'daten.liste.0.titel'.
    Ein * am Ende eines Teils passt auf den ersten Schlüssel, der so beginnt
    (für Schlüssel mit wechselnder Nummer, z.B. 'angebote--*').
    """
    if path in (None, "", "."):
        return data
    current = maybe_json(data)
    for part in str(path).split("."):
        if isinstance(current, dict):
            if part.endswith("*"):
                prefix = part[:-1]
                key = next((k for k in current if str(k).startswith(prefix)), None)
                current = current.get(key) if key is not None else None
            else:
                current = current.get(part)
        elif isinstance(current, list) and part.isdigit() and int(part) < len(current):
            current = current[int(part)]
        else:
            return None
        if current is None:
            return None
        current = maybe_json(current)
    return current


def resolve_field(entry, spec):
    """
    Feldangabe für JSON-Daten:
      'title'                          -> Wert unter diesem Pfad
      '{strasse} {nr}, {plz} {ort}'    -> mehrere Werte zu einem Text zusammengesetzt
    """
    if spec is None:
        return None
    spec = str(spec)
    if "{" not in spec:
        return get_path(entry, spec)
    parts = []

    def fill(match):
        value = get_path(entry, match.group(1).strip())
        value = clean_text(value)
        if value:
            parts.append(value)
        return value or ""

    text = re.sub(r"\{([^}]+)\}", fill, spec)
    if not parts:
        return None
    text = re.sub(r"\s+,", ",", text)            # Komma direkt nach fehlendem Wert
    text = re.sub(r"^[\s,]+|[\s,]+$", "", text)  # Reste am Anfang/Ende
    return re.sub(r"\s{2,}", " ", text)


def clean_text(value):
    if value is None:
        return None
    text = re.sub(r"\s+", " ", str(value)).strip()
    if text.lower() in EMPTY_WORDS:
        return None
    return text or None


def strip_label(text):
    """'Straße: Musterweg 1' -> 'Musterweg 1' (Beschriftungen aus HTML-Listen entfernen)."""
    if not text:
        return text
    match = re.match(r"^[A-Za-zÄÖÜäöüß .\-/]{2,25}:\s+(.+)$", text)
    return match.group(1).strip() if match else text


def slugify(text):
    text = (text or "inserat").lower()
    for old, new in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        text = text.replace(old, new)
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    return text[:60] or "inserat"


# --------------------------------------------------------------------------
# Webseiten abrufen
# --------------------------------------------------------------------------

def http_request(session, url, method="GET", json_body=None, headers=None, data=None, retries=2):
    last_error = None
    for attempt in range(retries + 1):
        try:
            response = session.request(method, url, json=json_body, data=data, headers=headers,
                                       timeout=TIMEOUT)
            if response.status_code >= 500:
                raise requests.HTTPError(f"Serverfehler {response.status_code}")
            response.raise_for_status()
            return response
        except requests.RequestException as error:
            last_error = error
            if attempt < retries:
                time.sleep(5 * (attempt + 1))
    raise last_error


def fetch_html(site, session):
    """HTML einer Seite holen, bei render: true mit einem echten (unsichtbaren) Browser."""
    url = site["url"]
    if site.get("render"):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as error:
            raise RuntimeError("render: true braucht Playwright, das ist nicht installiert") from error
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            try:
                page = browser.new_page(user_agent=USER_AGENT)
                page.goto(url, wait_until="networkidle", timeout=60000)
                if site.get("wait_for"):
                    page.wait_for_selector(site["wait_for"], timeout=30000)
                return page.content()
            finally:
                browser.close()
    return http_request(session, url).text


def select_value(element, spec):
    """
    Liest einen Wert aus einem HTML-Element.
      'h3'               -> Text des ersten h3
      'a@href'           -> Attribut href des ersten Links
      '@data-id'         -> Attribut des Elements selbst
      ['.str', '.ort']   -> mehrere Werte, mit Komma verbunden
    """
    if not spec:
        return None
    if isinstance(spec, list):
        values = [clean_text(strip_label(clean_text(select_value(element, part)))) for part in spec]
        values = [value for value in values if value]
        return ", ".join(values) or None
    selector, _, attribute = str(spec).partition("@")
    selector = selector.strip()
    target = element.select_one(selector) if selector else element
    if target is None:
        return None
    if attribute:
        value = target.get(attribute.strip())
        if isinstance(value, list):
            value = " ".join(value)
        return value
    return target.get_text(" ", strip=True)


def ensure_list(items, site):
    if not isinstance(items, list):
        raise ValueError(f"Unter '{site.get('items_path', '')}' steht keine Liste. "
                         "Das Format der Seite hat sich vermutlich geändert.")
    return items


def map_json_items(items, site):
    fields = site.get("fields", {})
    raw = []
    for entry in items:
        if isinstance(entry, dict):
            raw.append({key: resolve_field(entry, spec) for key, spec in fields.items()})
    return raw


def collect_json_api(site, session):
    """Seiten mit eigener Datenschnittstelle (z.B. KAIFU)."""
    method = str(site.get("method", "GET")).upper()
    response = http_request(session, site["url"], method=method,
                            json_body=site.get("body"), headers=site.get("headers"))
    try:
        data = response.json()
    except ValueError as error:
        raise ValueError("Antwort ist kein JSON, die Schnittstelle hat sich vermutlich geändert") from error
    items = ensure_list(get_path(data, site.get("items_path", "")), site)
    return map_json_items(items, site)


def collect_embedded_json(site, session):
    """Seiten, die ihre Angebote als Datenblock im HTML mitliefern (z.B. FRANK)."""
    page = fetch_html(site, session)
    soup = BeautifulSoup(page, "html.parser")
    selector = site.get("script_selector") or 'script[type="application/json"]'
    script = soup.select_one(selector)
    if script is None:
        raise ValueError(f"Datenblock '{selector}' nicht gefunden. "
                         "Das Layout der Seite hat sich vermutlich geändert.")
    try:
        data = json.loads(script.string or script.get_text())
    except ValueError as error:
        raise ValueError("Der Datenblock ist kein gültiges JSON") from error
    items = ensure_list(get_path(data, site.get("items_path", "")), site)
    return map_json_items(items, site)


IMMOSOLVE_CONFIG_URL = "https://config.hpm.immosolve.eu/hpmconfigurationsservice/v1/configurations/{mandator}"


def collect_immosolve(site, session):
    """
    Wohnungsportale von immosolve (Adresse wie https://2222820.hpm.immosolve.eu/...),
    die viele Genossenschaften nutzen. Nötig sind nur die Nummer vor '.hpm.immosolve.eu'
    (mandator) und die Objektart (object_identifier, 2 = Mietwohnungen).
    """
    mandator = str(site["mandator"]).strip()
    object_identifier = int(site.get("object_identifier", 2))
    portal = f"https://{mandator}.hpm.immosolve.eu"
    headers = {"Origin": portal, "Referer": portal + "/"}

    config = http_request(session, IMMOSOLVE_CONFIG_URL.format(mandator=mandator), headers=headers).json()
    presentation_id = get_path(config, f"presentationConfig.config_{object_identifier}.presentationId")
    server = get_path(config, "mandatorConstants.server") or "api2.immosolve.eu"
    if not presentation_id:
        raise ValueError(f"Objektart {object_identifier} ist bei diesem Portal nicht eingerichtet")

    body = {
        "presentationId": presentation_id,
        "mandatorId": hashlib.md5(mandator.encode("utf-8")).hexdigest(),
        "objectIdentifier": object_identifier,
        "allowedObjectIdentifiers": [object_identifier],
        "calendarData": True,
        "city": None, "regions": None, "personCount": None, "dateStart": None, "dateEnd": None,
        "roomsStart": None, "roomsEnd": None, "priceStart": None, "priceEnd": None,
        "areaStart": None, "areaEnd": None, "floor": None, "specialties": [], "userCode": None,
        "elementsPerPage": 2000, "currentPage": 1, "orderBy": None,
        "objectId": None, "objectCode": None, "category": None,
    }
    response = http_request(session, f"https://{server}/immosolve2/api/rest/hpm/estates/list",
                            method="POST", json_body=body, headers=headers)
    try:
        data = response.json()
    except ValueError as error:
        raise ValueError("Antwort von immosolve ist kein JSON") from error
    items = data.get("immoObjects") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise ValueError("Antwort von immosolve hat nicht das erwartete Format")

    raw = []
    for entry in items:
        if isinstance(entry, dict):
            object_id = entry.get("id")
            title = clean_text((entry.get("labels") or {}).get("titel"))
            link = (f"{portal}/#!/detail-expose-{object_identifier}-{object_id}-{slugify(title)}"
                    if object_id is not None else None)
            raw.append(immosolve_entry(entry, link))
    return raw


def immosolve_entry(entry, link):
    """Übersetzt ein Inserat von immosolve (neues und altes Portal) in die gemeinsamen Felder."""
    labels = entry.get("labels") or {}
    rooms = labels.get("anzahlZimmer")
    whole = parse_number(labels.get("anzahlGanzeZimmer"))
    half = parse_number(labels.get("anzahlHalbeZimmer"))
    if whole:                       # "2 1/2" sicher als 2,5 lesen
        rooms = whole + 0.5 * (half or 0)
    return {
        "id": entry.get("id"),
        "title": labels.get("titel"),
        "address": resolve_field(labels, "{strasse} {hausnummer}, {plz} {ort}"),
        "city": labels.get("ort"),
        "district": clean_text(labels.get("stadtteil")) or labels.get("searchRegion"),
        "rooms": rooms,
        "area": labels.get("wohnflaeche") or labels.get("nutzflaeche"),
        "rent": labels.get("monatlGesamtkosten") or labels.get("preis"),
        "available": labels.get("availableStart"),
        "url": link,
    }


DWR_ASSIGNMENT = re.compile(
    r'(s\d+)(?:\[(\d+)\]|\.(\w+))=("(?:\\.|[^"\\])*"|-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?|null|true|false|s\d+);')


def parse_dwr(text):
    """Liest die Antwort des alten immosolve-Portals (DWR, JavaScript-Zuweisungen statt JSON)."""
    if "_remoteHandleException" in text:
        message = re.search(r'message:"((?:\\.|[^"\\])*)"', text)
        raise ValueError("immosolve meldet: " + (message.group(1) if message else "unbekannter Fehler"))
    objects = {name: ([] if kind == "[]" else {})
               for name, kind in re.findall(r"var (s\d+)=(\[\]|\{\});", text)}

    def value(token):
        if token.startswith('"'):
            try:
                return json.loads(token)
            except ValueError:
                return token[1:-1]
        if token == "null":
            return None
        if token in ("true", "false"):
            return token == "true"
        if token.startswith("s"):
            return objects.get(token)
        return float(token) if any(c in token for c in ".eE") else int(token)

    for name, index, key, token in DWR_ASSIGNMENT.findall(text):
        target = objects.setdefault(name, [] if index else {})
        if index:
            position = int(index)
            while len(target) <= position:
                target.append(None)
            target[position] = value(token)
        else:
            target[key] = value(token)
    callback = re.search(r"_remoteHandleCallback\('[^']*','[^']*',\{(.*?)\}\);", text, re.S)
    if not callback:
        raise ValueError("Antwort von immosolve hat nicht das erwartete Format")
    reference = re.search(r"immoObjects:(s\d+)", callback.group(1))
    items = objects.get(reference.group(1)) if reference else []
    return [item for item in (items or []) if isinstance(item, dict)]


def collect_immosolve_classic(site, session):
    """
    Älteres immosolve-Portal (Adresse wie .../immosolve_presentation/pub/modern/2223228/HP/immo.jsp).
    Nötig ist nur die Nummer in der Adresse (mandator).
    """
    mandator = str(site["mandator"]).strip()
    object_identifier = int(site.get("object_identifier", 2))
    server = site.get("server") or "asp2.immosolve.eu"
    presentation = site.get("presentation") or "HP"
    page = f"/immosolve_presentation/pub/modern/{mandator}/{presentation}/immo.jsp"
    nulls = "\n".join(f"c0-e{n}=null:null" for n in range(10, 26))
    fields = ("presentationId", "mandatorId", "userCode", "elementsPerPage", "currentPage", "orderBy",
              "objectIdentifier", "allowedObjectIdentifiers", "priceStart", "priceEnd", "roomsStart",
              "roomsEnd", "areaStart", "areaEnd", "chosenLocation", "radius", "city", "minimumLocation",
              "maximumLocation", "regions", "category", "personCount", "dateStart", "dateEnd")
    refs = [1, 2, 3, 4, 5, 6, 7, 8] + list(range(10, 26))
    param = ", ".join(f"{field}:reference:c0-e{ref}" for field, ref in zip(fields, refs))
    body = (
        "callCount=1\n"
        f"page={page}\n"
        "httpSessionId=\nscriptSessionId=\n"
        "c0-scriptName=ImmoObjectDWRManager\nc0-methodName=getDisponibleObjects\nc0-id=0\n"
        f"c0-e1=string:{hashlib.md5(presentation.encode('utf-8')).hexdigest()}\n"
        f"c0-e2=string:{hashlib.md5(mandator.encode('utf-8')).hexdigest()}\n"
        "c0-e3=null:null\nc0-e4=string:500\nc0-e5=number:1\nc0-e6=null:null\n"
        f"c0-e7=number:{object_identifier}\nc0-e9=number:{object_identifier}\n"
        "c0-e8=Array:[reference:c0-e9]\n"
        f"{nulls}\n"
        f"c0-param0=Object_LoginParameters:{{{param}}}\n"
        "batchId=0\n"
    )
    headers = {"Content-Type": "text/plain", "Origin": f"https://{server}",
               "Referer": f"https://{server}{page}"}
    response = http_request(
        session, f"https://{server}/immosolve2/dwr/call/plaincall/ImmoObjectDWRManager.getDisponibleObjects.dwr",
        method="POST", data=body.encode("utf-8"), headers=headers)
    link = page_link(site)
    return [immosolve_entry(entry, link) for entry in parse_dwr(response.text)]


def collect_html(site, session):
    page = fetch_html(site, session)
    soup = BeautifulSoup(page, "html.parser")
    if site.get("require_selector") and soup.select_one(site["require_selector"]) is None:
        raise ValueError(f"Bereich '{site['require_selector']}' nicht gefunden. "
                         "Das Layout der Seite hat sich vermutlich geändert.")
    fields = site.get("fields", {})
    raw = []
    for element in soup.select(site["item_selector"]):
        raw.append({key: select_value(element, spec) for key, spec in fields.items()})
    return raw


def collect_change(site, session):
    """
    Ohne Einzelinserate: meldet, sobald sich der Angebotsbereich einer Seite ändert.
    Skripte, Stile und per ignore_patterns ausgenommene Texte zählen nicht als Änderung.
    """
    page = fetch_html(site, session)
    soup = BeautifulSoup(page, "html.parser")
    selector = site.get("selector") or "body"
    area = soup.select_one(selector)
    if area is None:
        raise ValueError(f"Bereich '{selector}' nicht gefunden. "
                         "Das Layout der Seite hat sich vermutlich geändert.")
    for tag in area.select("script, style, noscript, template"):
        tag.decompose()
    lines = []
    for line in area.get_text("\n", strip=True).split("\n"):
        for pattern in site.get("ignore_patterns", []) or []:
            line = re.sub(pattern, "", line)
        line = clean_text(line)
        if line and line not in lines:
            lines.append(line)
    digest = hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()[:16]
    return [{
        "id": f"aenderung-{digest}",
        "title": "Die Angebotsseite hat sich geändert",
        "url": page_link(site),
        "lines": lines,
    }]


COLLECTORS = {
    "json_api": collect_json_api,
    "embedded_json": collect_embedded_json,
    "immosolve": collect_immosolve,
    "immosolve_classic": collect_immosolve_classic,
    "html": collect_html,
    "change": collect_change,
}

# Welche Angaben ein Seitentyp in config.yaml mindestens braucht
REQUIRED_KEYS = {
    "json_api": ("url",),
    "embedded_json": ("url",),
    "immosolve": ("mandator",),
    "immosolve_classic": ("mandator",),
    "html": ("url", "item_selector"),
    "change": ("url",),
}


def normalize(raw, site):
    """Bringt die Rohdaten in eine einheitliche Form und vergibt eine eindeutige ID."""
    base = site.get("base_url") or site.get("page_url") or site.get("url") or ""
    number_format = site.get("number_format") or (
        "plain" if site["type"] in ("json_api", "embedded_json") else "de")
    item = {key: raw.get(key) for key in KNOWN_FIELDS}
    for key in TEXT_FIELDS:
        item[key] = clean_text(item[key])
        if site["type"] == "html" and key != "title":
            item[key] = strip_label(item[key])
    for key in NUMERIC_FIELDS:
        value = parse_number(item[key], number_format)
        item[key] = value if value else None   # 0 heißt hier "keine Angabe"
    item["wbs"] = parse_bool(item["wbs"])
    for key in ("url", "image"):
        if item[key] and str(item[key]).strip() not in ("#", ""):
            item[key] = urljoin(base, str(item[key]).strip())
        else:
            item[key] = None
    if item["id"] in (None, ""):
        item["id"] = item["url"]
    if item["id"] in (None, ""):
        fingerprint = "|".join(str(item.get(k) or "") for k in ("title", "address", "rent", "rooms", "area"))
        item["id"] = "hash-" + hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()[:16]
    item["id"] = str(item["id"])
    return item


# --------------------------------------------------------------------------
# Filter
# --------------------------------------------------------------------------

def merged_filters(config, site):
    combined = dict(config.get("filters") or {})
    combined.update(site.get("filters") or {})
    return combined


def passes_filters(item, filters):
    """Fehlt bei einem Inserat eine Angabe (z.B. keine Fläche), wird es sicherheitshalber gemeldet."""
    if not filters:
        return True

    def in_range(key, low_key, high_key):
        value = item.get(key)
        if value is None:
            return True
        low = parse_number(filters.get(low_key))
        high = parse_number(filters.get(high_key))
        if low is not None and value < low:
            return False
        if high is not None and value > high:
            return False
        return True

    if not in_range("rooms", "min_rooms", "max_rooms"):
        return False
    if not in_range("area", "min_area", "max_area"):
        return False
    if not in_range("rent", "min_rent", "max_rent"):
        return False

    def words(key):
        value = filters.get(key) or []
        if isinstance(value, str):
            value = [value]
        return [str(word).lower() for word in value if str(word).strip()]

    def contains_any(value, wanted):
        text_value = str(value or "").lower()
        return any(word in text_value for word in wanted)

    text = " ".join(str(item.get(k) or "") for k in ("title", "type", "address", "city", "district"))
    include = words("include_keywords")
    if include and not contains_any(text, include):
        return False
    exclude = words("exclude_keywords")
    if exclude and contains_any(text, exclude):
        return False

    cities = words("cities")
    place = item.get("city") or item.get("address")
    if cities and place and not contains_any(place, cities):
        return False
    types = words("types")
    if types and item.get("type") and not contains_any(item["type"], types):
        return False
    exclude_types = words("exclude_types")
    if exclude_types and item.get("type") and contains_any(item["type"], exclude_types):
        return False
    offers = words("offers")
    if offers and item.get("offer") and not contains_any(item["offer"], offers):
        return False

    wanted_wbs = parse_bool(filters.get("wbs_required"))
    if wanted_wbs is not None and item.get("wbs") is not None and item["wbs"] != wanted_wbs:
        return False
    return True


# --------------------------------------------------------------------------
# Benachrichtigungen
# --------------------------------------------------------------------------

class Notifier:
    def __init__(self, dry_run=False):
        self.dry_run = dry_run
        self.tg_token = env("TELEGRAM_BOT_TOKEN")
        self.tg_chats = split_list(env("TELEGRAM_CHAT_ID"))
        self.smtp_host = env("SMTP_HOST")
        self.smtp_port = int(env("SMTP_PORT") or 587)
        self.smtp_user = env("SMTP_USER")
        self.smtp_password = env("SMTP_PASSWORD")
        self.mail_to = split_list(env("MAIL_TO"))
        self.mail_from = env("MAIL_FROM") or self.smtp_user
        self.failures = 0

    def channels(self):
        names = []
        if self.tg_token and self.tg_chats:
            names.append("Telegram")
        if self.smtp_host and self.smtp_user and self.smtp_password and self.mail_to:
            names.append("E-Mail")
        return names

    def explain_missing(self):
        hints = []
        if self.tg_token and not self.tg_chats:
            hints.append("TELEGRAM_CHAT_ID fehlt.")
        if self.tg_chats and not self.tg_token:
            hints.append("TELEGRAM_BOT_TOKEN fehlt.")
        mail_parts = {"SMTP_HOST": self.smtp_host, "SMTP_USER": self.smtp_user,
                      "SMTP_PASSWORD": self.smtp_password, "MAIL_TO": self.mail_to}
        if any(mail_parts.values()) and not all(mail_parts.values()):
            missing = [name for name, value in mail_parts.items() if not value]
            hints.append("Für E-Mail fehlt: " + ", ".join(missing) + ".")
        return " ".join(hints)

    def send(self, subject, text, tg_html):
        """Sendet an alle eingerichteten Kanäle. True, wenn mindestens einer geklappt hat."""
        if self.dry_run:
            log("  [Probelauf, nichts gesendet]\n  " + text.replace("\n", "\n  "))
            return True
        ok = False
        if "Telegram" in self.channels():
            ok = self._telegram(tg_html) or ok
        if "E-Mail" in self.channels():
            ok = self._email(subject, text) or ok
        if not ok:
            self.failures += 1
        return ok

    def _telegram(self, message):
        url = f"https://api.telegram.org/bot{self.tg_token}/sendMessage"
        all_ok = True
        for chat in self.tg_chats:
            payload = {"chat_id": chat, "text": message[:4000], "parse_mode": "HTML"}
            for attempt in range(3):
                try:
                    response = requests.post(url, json=payload, timeout=TIMEOUT)
                    if response.status_code == 429:
                        wait = response.json().get("parameters", {}).get("retry_after", 5)
                        time.sleep(min(int(wait), 30))
                        continue
                    data = response.json()
                    if not data.get("ok"):
                        raise RuntimeError(data.get("description", "unbekannter Fehler"))
                    break
                except Exception as error:  # noqa: BLE001
                    if attempt == 2:
                        log(f"  Telegram-Fehler: {error}")
                        all_ok = False
                    else:
                        time.sleep(3)
            time.sleep(1)  # Telegram mag keine Nachrichtenfluten
        return all_ok

    def _email(self, subject, text):
        message = EmailMessage()
        message["Subject"] = subject
        message["From"] = self.mail_from
        message["To"] = ", ".join(self.mail_to)
        message.set_content(text)
        try:
            if self.smtp_port == 465:
                with smtplib.SMTP_SSL(self.smtp_host, self.smtp_port, timeout=TIMEOUT) as server:
                    self._login(server)
                    server.send_message(message)
            else:
                with smtplib.SMTP(self.smtp_host, self.smtp_port, timeout=TIMEOUT) as server:
                    server.starttls()
                    self._login(server)
                    server.send_message(message)
            return True
        except smtplib.SMTPAuthenticationError as error:
            log(f"  E-Mail-Fehler: {error}")
            log("  Der Server hat die Anmeldung abgelehnt. Prüfen: SMTP_USER ist die vollständige "
                "Adresse (name@anbieter.de), SMTP_PASSWORD stimmt, externer Zugriff (POP3/IMAP) ist "
                "beim Anbieter eingeschaltet.")
            return False
        except Exception as error:  # noqa: BLE001
            log(f"  E-Mail-Fehler: {error}")
            return False

    def _login(self, server):
        """
        Meldet sich per LOGIN oder PLAIN an (die Verbindung ist bereits verschlüsselt).
        CRAM-MD5 wird bewusst übersprungen, weil manche Anbieter es anbieten, aber ablehnen.
        """
        server.ehlo()
        offered = server.esmtp_features.get("auth", "").upper().split()
        usable = [method for method in ("PLAIN", "LOGIN") if method in offered]
        domain = self.smtp_user.split("@")[-1] if "@" in self.smtp_user else None
        log(f"  Anmeldung bei {self.smtp_host}:{self.smtp_port} "
            f"als {'Adresse @' + domain if domain else 'Name ohne @ (meist falsch, vollständige Adresse nutzen)'}, "
            f"Server bietet: {' '.join(offered) or 'keine Angabe'}")
        if usable:
            server.esmtp_features["auth"] = " ".join(usable)
        server.login(self.smtp_user, self.smtp_password)


def page_link(site):
    """Adresse der Angebotsseite für Menschen (nicht die Datenschnittstelle)."""
    if site.get("page_url"):
        return site["page_url"]
    if site["type"] == "immosolve":
        return f"https://{site['mandator']}.hpm.immosolve.eu/"
    if site["type"] == "immosolve_classic":
        server = site.get("server") or "asp2.immosolve.eu"
        return f"https://{server}/immosolve_presentation/pub/modern/{site['mandator']}/HP/immo.jsp"
    return site.get("url", "")


def describe(item):
    """Zeilen für die Nachricht, ohne leere Angaben."""
    facts = []
    if item.get("rooms") is not None:
        facts.append(f"{format_number(item['rooms'])} Zimmer")
    if item.get("area") is not None:
        facts.append(f"{format_number(item['area'])} m²")
    if item.get("rent") is not None:
        facts.append(f"{format_number(item['rent'])} € Gesamtmiete")
    lines = []
    if item.get("type"):
        lines.append(item["type"])
    if item.get("address") and item.get("district"):
        lines.append(f"{item['address']} ({item['district']})")
    elif item.get("address") or item.get("district"):
        lines.append(item.get("address") or item.get("district"))
    if facts:
        lines.append(" · ".join(facts))
    if item.get("available"):
        lines.append(f"Frei ab: {item['available']}")
    if item.get("wbs") is True:
        lines.append("Wohnberechtigungsschein erforderlich")
    if item.get("note"):
        lines.append(item["note"])
    return lines


def build_message(site, item):
    name = site["name"]
    title = item.get("title") or item.get("address") or "Neues Inserat"
    page_url = page_link(site)
    link = item.get("url") or page_url
    lines = describe(item)

    subject = f"Neu bei {name}: {title}"
    links = [f"Zum Inserat: {link}"] if link != page_url else []
    links.append(f"Alle Angebote: {page_url}")
    text = "\n".join([f"Neu bei {name}", title, *lines, "", *links])
    tg_lines = [f"<b>Neu bei {html.escape(name)}</b>", f"<b>{html.escape(title)}</b>"]
    tg_lines += [html.escape(line) for line in lines]
    tg_lines.append(f'<a href="{html.escape(link, quote=True)}">Zum Inserat</a>')
    return subject, text, "\n".join(tg_lines)


def build_summary(site, count):
    page_url = page_link(site)
    subject = f"{count} weitere neue Inserate bei {site['name']}"
    text = f"Außerdem gibt es {count} weitere neue Inserate bei {site['name']}.\n\nAlle Angebote: {page_url}"
    tg = (f"<b>{count} weitere neue Inserate bei {html.escape(site['name'])}</b>\n"
          f'<a href="{html.escape(page_url, quote=True)}">Alle Angebote ansehen</a>')
    return subject, text, tg


def build_alert(site, errors, error):
    page_url = page_link(site)
    subject = f"Wohnungs-Monitor: Problem mit {site['name']}"
    text = (f"Die Seite {site['name']} konnte {errors}-mal in Folge nicht gelesen werden.\n"
            f"Letzter Fehler: {error}\n\nBitte selbst nachsehen: {page_url}\n"
            "Wenn das Problem bleibt, hat sich die Seite vermutlich geändert.")
    tg = (f"<b>Wohnungs-Monitor: Problem mit {html.escape(site['name'])}</b>\n"
          f"{errors}-mal in Folge nicht lesbar.\nLetzter Fehler: {html.escape(str(error))[:300]}\n"
          f'<a href="{html.escape(page_url, quote=True)}">Selbst nachsehen</a>')
    return subject, text, tg


def build_recovered(site):
    subject = f"Wohnungs-Monitor: {site['name']} funktioniert wieder"
    text = f"Die Seite {site['name']} kann wieder gelesen werden. Die Überwachung läuft normal weiter."
    tg = f"<b>{html.escape(site['name'])} funktioniert wieder.</b> Die Überwachung läuft normal weiter."
    return subject, text, tg


# --------------------------------------------------------------------------
# Zustand (bereits gemeldete Inserate)
# --------------------------------------------------------------------------

def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except ValueError:
            log("Warnung: state/seen.json war beschädigt und wird neu angelegt.")
    return {"sites": {}}


def save_state(state):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=1, sort_keys=True, ensure_ascii=False) + "\n",
                          encoding="utf-8")


def keep_repository_active(state, now):
    """
    GitHub pausiert Zeitpläne in öffentlichen Repositories nach 60 Tagen ohne Aktivität.
    Alle 25 Tage wird deshalb ein Datum aktualisiert, damit der Workflow etwas speichert.
    """
    last = state.get("keepalive")
    try:
        last_date = datetime.fromisoformat(last) if last else None
    except ValueError:
        last_date = None
    if last_date is None or now - last_date > timedelta(days=25):
        state["keepalive"] = now.isoformat(timespec="seconds")


# --------------------------------------------------------------------------
# Ablauf
# --------------------------------------------------------------------------

def load_config(path):
    with open(path, encoding="utf-8") as handle:
        config = yaml.safe_load(handle) or {}
    settings = dict(DEFAULT_SETTINGS)
    settings.update(config.get("settings") or {})
    config["settings"] = settings
    sites = [site for site in (config.get("sites") or []) if site and site.get("enabled", True)]
    names = set()
    for site in sites:
        for key in ("name", "type"):
            if not site.get(key):
                raise SystemExit(f"config.yaml: Bei einer Seite fehlt '{key}'.")
        if site["type"] not in COLLECTORS:
            raise SystemExit(f"config.yaml: Unbekannter Typ '{site['type']}' bei {site['name']}. "
                             f"Möglich: {', '.join(COLLECTORS)}")
        for key in REQUIRED_KEYS[site["type"]]:
            if not site.get(key):
                raise SystemExit(f"config.yaml: Bei {site['name']} fehlt '{key}'.")
        if site["name"] in names:
            raise SystemExit(f"config.yaml: Der Name '{site['name']}' kommt doppelt vor.")
        names.add(site["name"])
    config["sites"] = sites
    return config


def check_site(site, config, state, notifier, session, now):
    settings = config["settings"]
    name = site["name"]
    sites_state = state.setdefault("sites", {})
    first_run = name not in sites_state
    entry = sites_state.setdefault(name, {"seen": {}, "errors": 0})
    seen = entry.setdefault("seen", {})
    today = now.date().isoformat()

    log(f"\n{name}: prüfe {site.get('url') or page_link(site)}")
    try:
        raw_items = COLLECTORS[site["type"]](site, session)
    except Exception as error:  # noqa: BLE001
        entry["errors"] = int(entry.get("errors", 0)) + 1
        log(f"  Fehler ({entry['errors']}. in Folge): {error}")
        if entry["errors"] == int(settings["error_alert_after"]):
            notifier.send(*build_alert(site, entry["errors"], error))
        return

    if int(entry.get("errors", 0)) >= int(settings["error_alert_after"]):
        notifier.send(*build_recovered(site))
    entry["errors"] = 0

    if site["type"] == "change" and raw_items:
        # Neue Zeilen gegenüber dem letzten Stand zeigen, damit man sieht, was dazukam
        lines = raw_items[0].get("lines") or []
        previous = set(entry.get("lines") or [])
        added = [line for line in lines if line not in previous]
        if previous and added:
            raw_items[0]["note"] = "Neu auf der Seite: " + " · ".join(added)[:400]
        elif previous:
            raw_items[0]["note"] = "Es wurde etwas entfernt, vermutlich ist ein Angebot weg."
        entry["lines"] = lines

    items, seen_ids = [], set()
    for raw in raw_items:
        item = normalize(raw, site)
        if item["id"] not in seen_ids:
            seen_ids.add(item["id"])
            items.append(item)
    if site["type"] == "change":
        log("  Angebotsbereich gelesen")
    else:
        log(f"  {len(items)} Inserat(e) online")

    filters = merged_filters(config, site) if site["type"] != "change" else {}
    if first_run and site["type"] == "change":
        candidates = []
        log("  Erster Durchlauf: aktueller Stand der Seite wird gemerkt.")
    elif first_run and not settings["notify_on_first_run"]:
        candidates = []
        log("  Erster Durchlauf: vorhandene Inserate werden nur gemerkt.")
    else:
        candidates = [item for item in items if item["id"] not in seen]
    matching = [item for item in candidates if passes_filters(item, filters)]
    skipped = len(candidates) - len(matching)
    if skipped:
        log(f"  {skipped} neue(s) Inserat(e) von den Filtern aussortiert")

    limit = max(int(settings["max_messages_per_run"]), 1)
    failed_ids = set()
    for index, item in enumerate(matching):
        if index < limit:
            log(f"  NEU: {item.get('title') or item['id']}")
            if not notifier.send(*build_message(site, item)):
                failed_ids.add(item["id"])
    if len(matching) > limit:
        rest = matching[limit:]
        log(f"  {len(rest)} weitere neue Inserate als Sammelnachricht")
        if not notifier.send(*build_summary(site, len(rest))):
            failed_ids.update(item["id"] for item in rest)
    if failed_ids:
        log(f"  {len(failed_ids)} Meldung(en) fehlgeschlagen, sie werden beim nächsten Mal wiederholt.")

    # Zustand aktualisieren (Datum statt Uhrzeit, damit nicht bei jedem Lauf etwas gespeichert wird)
    for item in items:
        if item["id"] in failed_ids:
            continue
        record = seen.setdefault(item["id"], {"first": today})
        record["last"] = today
    # Bei Änderungsseiten werden auch frühere Zustände gemerkt: Kehrt die Seite z.B. zu
    # "Zurzeit keine Angebote" zurück, kommt keine Meldung.
    cutoff = (now - timedelta(days=int(settings["forget_after_days"]))).date().isoformat()
    for key in list(seen):
        if seen[key].get("last", today) < cutoff:
            del seen[key]


def run_test(notifier):
    channels = notifier.channels()
    if not channels:
        log("Kein Benachrichtigungskanal eingerichtet. " + notifier.explain_missing())
        return 1
    log("Sende Testnachricht an: " + ", ".join(channels))
    ok_all = True
    if "Telegram" in channels:
        ok_all = notifier._telegram("<b>Wohnungs-Monitor</b>\nTest erfolgreich. "
                                    "Ab jetzt bekommst du hier neue Inserate.") and ok_all
    if "E-Mail" in channels:
        ok_all = notifier._email("Wohnungs-Monitor: Test erfolgreich",
                                 "Test erfolgreich. Ab jetzt bekommst du hier neue Inserate.") and ok_all
    log("Alles gesendet." if ok_all else "Mindestens ein Kanal hat nicht funktioniert, siehe Fehler oben.")
    return 0 if ok_all else 1


def main():
    parser = argparse.ArgumentParser(description="Wohnungs-Monitor")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG))
    parser.add_argument("--test", action="store_true", help="nur Testnachricht senden")
    parser.add_argument("--dry-run", action="store_true", help="nichts senden, nichts speichern")
    args = parser.parse_args()

    notifier = Notifier(dry_run=args.dry_run)
    if args.test:
        return run_test(notifier)

    if not args.dry_run and not notifier.channels():
        log("Kein Benachrichtigungskanal eingerichtet. Bitte Telegram- oder E-Mail-Secrets anlegen. "
            + notifier.explain_missing())
        return 1
    log("Kanäle: " + (", ".join(notifier.channels()) or "keine (Probelauf)"))

    config = load_config(args.config)
    if not config["sites"]:
        log("In config.yaml ist keine aktive Seite eingetragen.")
        return 1

    state = load_state()
    now = now_utc()
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT,
                            "Accept": "application/json, text/html;q=0.9, */*;q=0.8",
                            "Accept-Language": "de-DE,de;q=0.9"})
    for site in config["sites"]:
        check_site(site, config, state, notifier, session, now)

    keep_repository_active(state, now)
    if args.dry_run:
        log("\nProbelauf: state/seen.json wurde nicht verändert.")
    else:
        save_state(state)
    if notifier.failures:
        log(f"\n{notifier.failures} Benachrichtigung(en) konnten nicht gesendet werden. "
            "Der Lauf wird deshalb als fehlgeschlagen markiert, damit GitHub dich warnt.")
        return 1
    log("\nFertig.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
