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

KNOWN_FIELDS = ("id", "title", "type", "address", "rooms", "area", "rent",
                "available", "url", "wbs", "image")
NUMERIC_FIELDS = ("rooms", "area", "rent")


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


def parse_number(value):
    """Macht aus '1.234,56 EUR', '2,5 Zimmer', '55.3' oder 780 eine Zahl. Unbekannt -> None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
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


def get_path(data, path):
    """Holt einen Wert aus verschachteltem JSON, z.B. 'result' oder 'daten.liste.0.titel'."""
    if path in (None, "", "."):
        return data
    current = data
    for part in str(path).split("."):
        if isinstance(current, dict):
            current = current.get(part)
        elif isinstance(current, list) and part.isdigit() and int(part) < len(current):
            current = current[int(part)]
        else:
            return None
        if current is None:
            return None
    return current


def clean_text(value):
    if value is None:
        return None
    text = re.sub(r"\s+", " ", str(value)).strip()
    return text or None


# --------------------------------------------------------------------------
# Webseiten abrufen
# --------------------------------------------------------------------------

def http_get(session, url, retries=2):
    last_error = None
    for attempt in range(retries + 1):
        try:
            response = session.get(url, timeout=TIMEOUT)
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
    return http_get(session, url).text


def select_value(element, spec):
    """
    Liest einen Wert aus einem HTML-Element.
      'h3'           -> Text des ersten h3
      'a@href'       -> Attribut href des ersten Links
      '@data-id'     -> Attribut des Elements selbst
    """
    if not spec:
        return None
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


def collect_json_api(site, session):
    response = http_get(session, site["url"])
    try:
        data = response.json()
    except ValueError as error:
        raise ValueError("Antwort ist kein JSON, die Schnittstelle hat sich vermutlich geändert") from error
    items = get_path(data, site.get("items_path", ""))
    if not isinstance(items, list):
        raise ValueError(f"Unter '{site.get('items_path', '')}' steht keine Liste. "
                         "Das Format der Seite hat sich vermutlich geändert.")
    fields = site.get("fields", {})
    raw = []
    for entry in items:
        if not isinstance(entry, dict):
            continue
        raw.append({key: get_path(entry, path) for key, path in fields.items()})
    return raw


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
    """Ohne Einzelinserate: meldet, sobald sich ein Bereich der Seite ändert."""
    page = fetch_html(site, session)
    soup = BeautifulSoup(page, "html.parser")
    selector = site.get("selector") or "body"
    area = soup.select_one(selector)
    if area is None:
        raise ValueError(f"Bereich '{selector}' nicht gefunden")
    text = area.get_text(" ", strip=True)
    for pattern in site.get("ignore_patterns", []) or []:
        text = re.sub(pattern, "", text)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    return [{
        "id": f"aenderung-{digest}",
        "title": "Die Seite hat sich geändert",
        "url": site.get("page_url") or site["url"],
    }]


COLLECTORS = {
    "json_api": collect_json_api,
    "html": collect_html,
    "change": collect_change,
}


def normalize(raw, site):
    """Bringt die Rohdaten in eine einheitliche Form und vergibt eine eindeutige ID."""
    base = site.get("base_url") or site.get("page_url") or site["url"]
    item = {key: raw.get(key) for key in KNOWN_FIELDS}
    for key in ("title", "type", "address", "available"):
        item[key] = clean_text(item[key])
    for key in NUMERIC_FIELDS:
        item[key] = parse_number(item[key])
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

    text = " ".join(str(item.get(k) or "") for k in ("title", "type", "address")).lower()
    include = [str(k).lower() for k in (filters.get("include_keywords") or [])]
    if include and not any(k in text for k in include):
        return False
    exclude = [str(k).lower() for k in (filters.get("exclude_keywords") or [])]
    if any(k in text for k in exclude):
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
    if item.get("address"):
        lines.append(item["address"])
    if facts:
        lines.append(" · ".join(facts))
    if item.get("available"):
        lines.append(f"Frei ab: {item['available']}")
    if item.get("wbs") is True:
        lines.append("Wohnberechtigungsschein erforderlich")
    return lines


def build_message(site, item):
    name = site["name"]
    title = item.get("title") or item.get("address") or "Neues Inserat"
    page_url = site.get("page_url") or site["url"]
    link = item.get("url") or page_url
    lines = describe(item)

    subject = f"Neu bei {name}: {title}"
    text = "\n".join([f"Neu bei {name}", title, *lines, "", f"Zum Inserat: {link}",
                      f"Alle Angebote: {page_url}"])
    tg_lines = [f"<b>Neu bei {html.escape(name)}</b>", f"<b>{html.escape(title)}</b>"]
    tg_lines += [html.escape(line) for line in lines]
    tg_lines.append(f'<a href="{html.escape(link, quote=True)}">Zum Inserat</a>')
    return subject, text, "\n".join(tg_lines)


def build_summary(site, count):
    page_url = site.get("page_url") or site["url"]
    subject = f"{count} weitere neue Inserate bei {site['name']}"
    text = f"Außerdem gibt es {count} weitere neue Inserate bei {site['name']}.\n\nAlle Angebote: {page_url}"
    tg = (f"<b>{count} weitere neue Inserate bei {html.escape(site['name'])}</b>\n"
          f'<a href="{html.escape(page_url, quote=True)}">Alle Angebote ansehen</a>')
    return subject, text, tg


def build_alert(site, errors, error):
    page_url = site.get("page_url") or site["url"]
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
        for key in ("name", "type", "url"):
            if not site.get(key):
                raise SystemExit(f"config.yaml: Bei einer Seite fehlt '{key}'.")
        if site["type"] not in COLLECTORS:
            raise SystemExit(f"config.yaml: Unbekannter Typ '{site['type']}' bei {site['name']}. "
                             f"Möglich: {', '.join(COLLECTORS)}")
        if site["type"] == "html" and not site.get("item_selector"):
            raise SystemExit(f"config.yaml: Bei {site['name']} fehlt 'item_selector'.")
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

    log(f"\n{name}: prüfe {site['url']}")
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

    items, seen_ids = [], set()
    for raw in raw_items:
        item = normalize(raw, site)
        if item["id"] not in seen_ids:
            seen_ids.add(item["id"])
            items.append(item)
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
    if site["type"] == "change":
        for key in list(seen):
            if key not in seen_ids:
                del seen[key]
    else:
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
    log("\nFertig.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
