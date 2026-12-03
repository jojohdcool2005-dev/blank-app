# ⛽ Smarter Tanken

Interaktive Webapp zum Finden der günstigsten **Tankstellen** und öffentlichen **E-Ladesäulen** in deiner Nähe – inklusive interaktiver Karte, Favoriten, Preisvergleich mit Fahrzeugverbrauch und Umweg-Rechner.

---

## Schnellstart (Windows – am einfachsten)

1. ZIP-Datei **außerhalb von OneDrive** entpacken (z. B. nach `C:\Projekte\smarter-tanken`).
2. Doppelklick auf **`start_windows.bat`**.
   * Falls `uv` noch nicht installiert ist, installiert das Skript `uv` automatisch, lädt Python & alle Pakete und startet die App im Browser unter **http://localhost:8501**.

---

## Manueller Start (Windows, macOS & Linux)

### Option A: Mit `uv` (empfohlen – installiert Python automatisch)

1. `uv` installieren (falls noch nicht vorhanden):
   * **Windows (PowerShell):**
     ```powershell
     powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
     ```
   * **macOS / Linux:**
     ```bash
     curl -LsSf https://astral.sh/uv/install.sh | sh
     ```
2. Terminal neu öffnen, in den Projektordner wechseln und starten:
   ```bash
   uv sync --link-mode=copy
   uv run streamlit run streamlit_app.py
   ```

### Option B: Mit vorhandenem Python (`>= 3.10`) & `pip`

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate  |  macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
streamlit run streamlit_app.py
```

---

## Hinweise zur Nutzung

* **Live-Spritpreise (Tankerkönig API-Key):**
  Einen kostenlosen API-Key bekommst du unter https://creativecommons.tankerkoenig.de. Trage ihn in der App links in der Seitenleiste unter **„Tankerkönig API-Key“** ein (ohne Key zeigt die App automatisch Demo-Daten an).
* **E-Ladesäulen (EV):**
  Beim ersten Klick auf **„EV (Ladesäulen)“** lädt die App einmalig das offizielle Ladesäulenregister der Bundesnetzagentur herunter und speichert es lokal zwischen (`bnetza_ev_cache.parquet`). Danach laufen alle Suchen und Umkreis-Änderungen in Millisekunden (automatische Aktualisierung alle 24 Stunden).
* **Favoriten:**
  Mit dem Häkchen in der **`⭐`-Spalte** favorisierst du Stationen. Sie werden lokal in `favorites.json` gespeichert und erscheinen im Reiter **⭐ Favoriten**.

---

## Datenquellen & Lizenzen

* Spritpreise: [Tankerkönig.de](https://creativecommons.tankerkoenig.de) (CC BY 4.0)
* Ladesäulen: [Bundesnetzagentur Ladesäulenregister](https://www.bundesnetzagentur.de/ladesaeulenkarte) (CC BY 4.0) & OpenStreetMap (Fallback)
* Karte & Ortssuche: © OpenStreetMap-Mitwirkende (Leaflet, Nominatim, Photon, Open-Meteo)
