# Add-On-Unit — Hinweise für Claude Code

Raspberry-Pi-4-Gerät von Smart Parking: zählt Fahrzeuge über ANPR-Kameras
(Arvoo) und schaltet daraus eine Einfahrtsampel; zusätzlich Torsteuerung über
eine Kennzeichen-Whitelist. Wird als Seriengerät auf vielen Anlagen verbaut.

Sprache: Code-Kommentare, Log-Meldungen, Oberfläche und Commit-Nachrichten
auf **Deutsch**. Kommentare erklären das *Warum*, nicht das *Was*.

## Befehle

```bash
python3 -m unittest discover -s tests          # alle Tests, müssen grün sein
python3 run.py                                 # Mock-Hardware + Simulator, http://localhost:8080
python3 run.py -c config.example.yaml --dry    # Konfiguration prüfen
node --check <js>                              # Frontend-Skript prüfen (Test macht das automatisch)
```

Auf dem Pi: `bash deploy/update.sh` (git pull + Tests + Installation).

## Aufbau

- `addonunit/occupancy.py` — Zähllogik ohne I/O. Bestand = bekannte Kennzeichen + `unknown`.
- `addonunit/controller.py` — einziger Ort, der Zustand ändert. Drei Threads, RLock.
- `addonunit/sources/mapping.py` — Kamera-JSON → PlateEvent, gemeinsam für HTTP und MQTT.
- `addonunit/cameras.py` — Kameraverwaltung über MAC (bei Arvoo: `camera.serial`).
- `addonunit/settings.py` — Laufzeiteinstellungen in SQLite über die YAML gelegt; Positivliste `EDITABLE`.
- `addonunit/hardware/pi.py` — GPIO, LCD, Taster. `gpiozero` wird erst in `start()` importiert.
- `addonunit/web/static/index.html` — gesamtes Frontend, Vanilla-JS, fällt ohne Backend auf Demodaten zurück.

## Harte Regeln — jede davon hat schon einmal einen Fehler verursacht

**Hardware und Sicherheit**
- Relais sind low-aktiv. Kanal 1 ist ein Umschalter: stromlos = NC = **Rot**. Ruhezustand muss immer Rot sein.
- Torrelais (Kanal 2) arbeitet als **Impuls**, nie als Dauerkontakt.
- Schalter `gate.open_for_all` öffnet für jedes erkannte Fahrzeug. Gesperrte oder abgelaufene Whitelist-Einträge bleiben trotzdem gesperrt — sie sind eine bewusste Entscheidung des Betreibers.
- Ein stiller Rückfall auf Mock-Hardware ist verboten — er muss laut sein (Log-Block + rotes Band im Frontend).

**Kameradaten (Arvoo)**
- `velocity.direction` ist `S` (auf Kamera zu) oder `N` (weg) — **keine** Ein-/Ausfahrt. Die Bedeutung hängt an der Montage und wird je Kamera in der Oberfläche festgelegt. Nie global zuordnen.
- Kennzeichen aus `object.licensePlate.textNormalized`, Sicherheit in Promille (906 = 90,6 %).
- Der HTTP-Empfang `/api/lpr/<pfad>` antwortet **immer 200**, auch bei unlesbarer Nutzlast — sonst staut die Kamera auf („results pending"). Nur ein falscher Token gibt 401.
- Kameras schicken Bilder mit (multipart). Das Einlesen muss tolerant bleiben.

**Raspberry Pi OS / Deployment**
- venv **immer** mit `--system-site-packages`. `lgpio` kommt aus apt (`python3-lgpio`), **nicht** aus pip — es gibt kein Wheel, der Bau scheitert an fehlendem swig.
- systemd-Unit: `ReadWritePaths` muss das ganze `/opt/addonunit` umfassen, weil `lgpio` beim Import eine Datei im Arbeitsverzeichnis anlegt. `StartLimitIntervalSec` gehört in `[Unit]`.
- `install.sh`: Pflichtteil vor Optionalem (Mosquitto darf die Installation nicht abbrechen). `config.yaml` wird nie überschrieben.
- Nur eine Instanz: Sperre über abstrakten Unix-Socket. I²C/GPIO sind nicht exklusiv.

**Display (HD44780, 20×4)**
- Nur ASCII: `GRUEN`, `Plaetze` — keine Umlaute.
- Jede Zeile exakt 20 Zeichen; `_fit()` schneidet stumm ab, deshalb gibt es einen Test für feste Hinweistexte.

**Frontend**
- Keine doppelten `const`-Namen in einer Funktion — ein Syntaxfehler legt das komplette Skript still, die Seite sieht aber normal aus.
- Jede neue `$("#id")` muss im HTML existieren; jeder API-Pfad braucht eine Route. Beides prüfen die Tests.

**Keine stillen Demo-Zustände**
- `config.example.yaml` ist die Vorlage für jede Anlage: `driver: pi`, `source.type: http`. Nie auf Simulator/Mock zurückstellen.
- Der Simulator muss sichtbar sein: Warnblock im Log, `*SIMULATION*` auf dem LCD, rotes Band im Frontend.
- Frontend-Demodaten nur bei `location.protocol === "file:"`. Auf dem Gerät zeigt ein Verbindungsausfall „Zustand unbekannt", nie erfundene Zahlen.

**SD-Karte — hat auf einem Kundengerät nach einem Monat zum Ausfall geführt**
- **Nie zeitgesteuert schreiben.** Jeder Schreibvorgang braucht eine echte Änderung. `save_state()` vergleicht gegen den letzten geschriebenen Wert und schreibt nur bei Unterschied; ein Intervall daneben hebt diesen Schutz auf. `TestWriteLoad` prüft das, auch im Quelltext der Tick-Schleife.
- Jede Aufräumfunktion zählt erst und schreibt nur, wenn es etwas zu tun gibt — sonst wird das Aufräumen selbst zur Schreiblast.
- Schreibfehler **nie** verschlucken. `Store._commit()` ist die einzige Stelle, die committet; sie meldet den Fehler als Log-Block, über `store.write_error` aufs LCD (`render_write_error`) und als rotes Band im Frontend. Ein read-only gemountetes Dateisystem ist der Vorbote einer sterbenden Karte.
- `log_raw` ist ein Einrichtungswerkzeug und bleibt ab Werk **aus**. Rotation bei `max_raw_log_mb`, eine Sicherung.
- Aufräumen läuft **laufend** (`cleanup_interval_seconds`), nicht nur beim Start — ein Seriengerät startet monatelang nicht neu.
- `/healthz` muss eine sterbende Karte verraten: letzter Schreibvorgang, Schreibfehler, freier Platz, letztes Kameraereignis, HTTP 503 bei Problemen.

**Daten**
- Kennzeichen sind personenbezogen. Nichts davon ins Repository, keine echten Kennzeichen in Tests.
- Kennzeichen im Protokoll werden nach der Ausfahrt geleert, spätestens nach `retention_hours` (48). Die Tageszähler in `counters` bleiben davon unberührt.
- `max_events` / `max_gate_log` deckeln die Protokolltabellen.
- Gerätekennung `AOU-…` entsteht beim ersten Start und überlebt jedes Zurücksetzen.

## Vorgehen bei Änderungen

1. Test schreiben, der das Verhalten festhält — bei Fehlern zuerst einen, der ihn reproduziert.
2. Ändern.
3. Alle Tests laufen lassen. Bei Frontend-Änderungen prüft `TestFrontend` die JS-Syntax.
4. Bei Änderungen an `deploy/`: `TestDeployment`, `TestInstallScriptOrdering`, `TestServiceSandbox` beachten.
5. Neue Konfigurationsschlüssel in `config.py` (Vorgabe) **und** `config.example.yaml` (Doku) eintragen.
