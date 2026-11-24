# Wohnungs-Monitor

Prüft alle 15 Minuten Webseiten auf neue Mietangebote und meldet sie per Telegram und/oder E-Mail.
Läuft kostenlos über GitHub Actions.

| Datei | Zweck |
| --- | --- |
| `config.yaml` | Webseiten und Filter. Hier änderst du etwas. |
| `monitor.py` | Das Skript. |
| `requirements.txt` | Python-Pakete. |
| `.github/workflows/monitor.yml` | Zeitplan für GitHub. |
| `state/seen.json` | Schon gemeldete Inserate (automatisch). |

Zugangsdaten stehen nie in diesen Dateien, sondern als Secrets unter
Settings > Secrets and variables > Actions:

| Secret | Inhalt |
| --- | --- |
| `TELEGRAM_BOT_TOKEN` | Token von @BotFather |
| `TELEGRAM_CHAT_ID` | deine Chat-ID (mehrere mit Komma trennen) |
| `SMTP_HOST` | Postausgangsserver, z.B. `mail.gmx.net` |
| `SMTP_PORT` | meist `587` |
| `SMTP_USER` | deine E-Mail-Adresse |
| `SMTP_PASSWORD` | App-Passwort des Postfachs |
| `MAIL_TO` | Empfängeradresse(n), mit Komma getrennt |
| `MAIL_FROM` | optional, sonst wie `SMTP_USER` |

Lokal testen (ohne zu senden oder zu speichern):

```
pip install -r requirements.txt
python monitor.py --dry-run
```
