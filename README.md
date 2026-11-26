# Add-On-Unit

Zählt ein- und ausfahrende Fahrzeuge anhand der Kennzeichenmeldungen der
ANPR-Kameras und steuert daraus eine Einfahrtsampel. Läuft auf einem
Raspberry Pi 4 unter Raspberry Pi OS Lite (64-bit).

## Jetzt sofort starten – ohne Hardware

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install Flask PyYAML
python3 run.py
```

Dann `http://localhost:8080` öffnen. Es läuft der Simulator: er erzeugt
Kennzeichenereignisse inklusive Doppellesungen und verlorener Ausfahrten,
und die Mock-Hardware protokolliert Relais- und Displayzustände, statt
GPIO anzufassen. Die komplette Logik lässt sich so entwickeln und
durchtesten, bevor das Relaisboard da ist.

Tests:

```bash
python3 -m unittest discover -s tests -v
```

## Aufbau

```
run.py                  Start, verdrahtet alle Bausteine
addonunit/
  occupancy.py          Zähllogik – ohne I/O, vollständig testbar
  lights.py             Ampellogik mit Hysterese
  controller.py         hält den Zustand, einziger schreibender Ort
  display.py            4×20 Zeichen aufbereiten
  store.py              SQLite: Zustand, Protokoll, Tageszähler
  models.py             Ereignis, Richtung, Signal, Kennzeichennormalisierung
  config.py             YAML laden, Pfadauflösung für JSON
  sources/mqtt.py       Kameraereignisse, Feldzuordnung konfigurierbar
  sources/simulator.py  Ereignisgenerator für Tests
  hardware/pi.py        Relais, LCD, Taster, Lüfter
  hardware/mock.py      Attrappe für die Entwicklung
  gate.py               Torsteuerung: Whitelist, Impulslogik, Sperrzeit
  web/                  Flask-API und Oberfläche
```

## Wie gezählt wird

Nicht stumpf hoch und runter, sondern zwei Größen:

* **present** – Kennzeichen, von denen wir *wissen*, dass sie drin stehen
* **unknown** – Fahrzeuge ohne Kennzeichen (Altbestand, verpasste Lesungen)

Belegung = `len(present) + unknown`

Der Unterschied zählt im Alltag. Eine Doppellesung erhöht den Zähler nicht,
weil ein bekanntes Kennzeichen nicht zweimal ins Set kann. Reines
Inkrementieren hätte denselben Lesefehler dauerhaft im Bestand.

Weitere Absicherungen:

| Fall | Verhalten |
|---|---|
| Dasselbe Kennzeichen zweimal in 30 s | verworfen (`debounce_seconds`) |
| Zweite Einfahrt ohne Ausfahrt dazwischen | Bestand bleibt, Zeitstempel neu |
| Ausfahrt ohne bekannte Einfahrt | reduziert `unknown`, nie unter 0 |
| Fahrzeug seit über 24 h „drin" | wird entfernt (`max_stay_hours`) |
| Kennzeichen mal mit, mal ohne Trennzeichen | normalisiert auf eine Form |

Die Diagnosezähler in der Oberfläche – Doppellesungen, Ausfahrten ohne
Bestand, Zeitüberschreitungen – zeigen, wie gut die Kameraerkennung
tatsächlich arbeitet. Steigen die Phantom-Ausfahrten, verliert die
Einfahrtserkennung Fahrzeuge.

## Kameras anbinden

Zwei Wege. **HTTP ist meist der einfachere**, weil er ohne Broker auskommt.

### Weg 1: HTTP-POST direkt an den Pi

Die Kameras schieben ihre Ergebnisse ohnehin per HTTP an die Cloud. Nimmt das
Feld „URL(s)" in der Kameraoberfläche mehrere Ziele an, trägt man den Pi als
zweites ein — dann kommt dort exakt dasselbe JSON an.

```
http://<pi-ip>:8080/api/lpr/einfahrt?token=<http_token>
http://<pi-ip>:8080/api/lpr/ausfahrt?token=<http_token>
```

```yaml
source:
  type: http
  http_token: "einlangesZufallstoken"
mqtt:
  topic_direction:
    einfahrt: in
    ausfahrt: out
```

Der letzte Teil des Pfades bestimmt die Richtung. Bei zwei fest montierten
Kameras ist das die verlässlichere Zuordnung als das Richtungsfeld: Jede Kamera
meldet ihre Richtung relativ zu sich selbst — ein ausfahrendes Fahrzeug
*nähert* sich der Ausfahrtskamera und würde als „approaching" gemeldet.

Der Empfang antwortet immer mit 200, auch wenn ein Ereignis nicht zugeordnet
werden konnte. Sonst gerät die Kamera in eine Wiederholungsschleife.

### Weg 2: MQTT

1. In der Kameraoberfläche **MQTT JSON protocol** einschalten, Broker auf die
   IP des Pi, Port 1883. (HTTP JSON bleibt frei für die bestehende Auswertung.)
2. `source.type: mqtt` setzen, `log_raw: true` lassen.
3. Ein Auto durchfahren lassen.
4. In `data/raw_events.jsonl` nachsehen, wie das Ereignis wirklich aufgebaut ist.
5. `plate_path` und `direction_path` in `config.yaml` darauf anpassen –
   Punktnotation mit Listenindex, z. B. `results.0.plate`.
6. Jede Richtungsbezeichnung, die die Kamera liefert, in `direction_map`
   eintragen. Unbekannte Werte werden verworfen und protokolliert: lieber
   nichts zählen als falsch zählen.

## Kameraverwaltung

Kameras werden über ihre **MAC-Adresse** erkannt, nicht über IP oder Topic: Die
MAC klebt am Gerät, während IP-Adressen sich ändern und Topics beim Einrichten
vertippt werden.

Der Ablauf ist bewusst kurz gehalten:

1. Kamera anschließen und auf den Pi zeigen lassen
2. Sie meldet sich beim ersten Ereignis **von selbst** und erscheint in der
   Liste unter *Kameras*
3. Auf „→ rein" oder „→ raus" tippen — fertig

Bis dahin werden ihre Ereignisse **verworfen**, nicht geraten. Ohne bekannte
Richtung wäre jede Zählung Zufall, und ein falsch herum gezähltes Fahrzeug ist
schlimmer als ein nicht gezähltes. Die Oberfläche zeigt oben ein rotes Band,
solange eine Kamera offen ist.

### Bewegungsrichtung richtig deuten

Arvoo meldet unter `velocity.direction` nur zwei Werte:

| Wert | Bedeutung |
|---|---|
| `S` | Fahrzeug fährt **auf die Kamera zu** |
| `N` | Fahrzeug fährt **von der Kamera weg** |

Das ist keine Ein- oder Ausfahrt. Was es bedeutet, hängt an der Montage:

| Kamera montiert an | `S` | `N` |
|---|---|---|
| Einfahrt | Einfahrt | Ausfahrt |
| Ausfahrt | **Ausfahrt** | **Einfahrt** |

In der Oberfläche wird deshalb je Kamera nur angegeben, was ein **zufahrendes**
Fahrzeug bedeutet — die Gegenrichtung ergibt sich daraus. Eine global gesetzte
Zuordnung `S = Einfahrt` würde bei der Ausfahrtskamera jede Ausfahrt als
Einfahrt zählen.

### Rangfolge der Richtungsbestimmung

| Rang | Quelle | Warum |
|---|---|---|
| 1 | Kameraverwaltung über die MAC | hängt am Gerät, kann sich nicht verschieben |
| 2 | Topic bzw. URL-Pfad | richtig, solange niemand umverkabelt |
| 3 | Richtungsfeld der Kamera | meldet **relativ zur Kamera** |

Der dritte Rang ist die Falle bei zwei Kameras: Ein ausfahrendes Fahrzeug
*nähert* sich der Ausfahrtskamera, die meldet also `approaching`. Wer das Feld
blind übernimmt, zählt jede Ausfahrt als Einfahrt.

## Verdrahtung

| Funktion | BCM | Pin |
|---|---|---|
| I²C (LCD, PoE-HAT) | 2, 3 | 3, 5 |
| Relais 1 – Signalumschaltung | 26 | 37 |
| Relais 2 – **Torsteuerung** (Impuls) | 20 | 38 |
| Relais 3 – frei / „VOLL"-Schild | 21 | 40 |
| Taster A | 5 | 29 |
| Taster B | 6 | 31 |
| Lüfter (über MOSFET) | 12 | 32 |

**Relais 1 als Umschalter verdrahten, nicht als Ein/Aus:**

```
stromlos   -> NC geschlossen -> ROT
angezogen  -> NO geschlossen -> GRÜN
```

Damit ist Rot der Ruhezustand. Bei totem Pi, Stromausfall, Absturz oder
während des Bootens steht die Ampel auf Rot, ohne dass Software mitwirken
muss. Ergänzend in `/boot/firmware/config.txt`:

```
gpio=20,21,26=op,dh
```

Das setzt die Pins schon im Bootloader auf High, sodass die low-aktiven
Relais beim Einschalten nicht kurz anziehen.

## Serieneinsatz: zwei Ebenen der Konfiguration

Das Gerät ist als Seriengerät angelegt, nicht als Einzelanlage. Daraus folgt
eine Trennung, die man später nur schwer nachrüstet:

| Ebene | Inhalt | Bei einem Update |
|---|---|---|
| `config.yaml` | Werksvorgaben, kommt mit dem Image | wird ersetzt |
| SQLite `settings_overrides` | was vor Ort eingestellt wurde | **bleibt** |

Alles operativ Relevante ist über die Weboberfläche änderbar — der Monteur
braucht keine Shell. Beim Start wird die Datenbank über die Datei gelegt.

Nicht alles greift sofort: GPIO-Pins sind beim Start belegt worden, die
MQTT-Verbindung steht. Solche Felder sind als neustartpflichtig markiert, und
die Oberfläche sagt das offen, statt eine Änderung vorzutäuschen.

Was die Oberfläche ändern darf, ist eine Positivliste in `settings.py`.
Passwörter und Datenbankpfad stehen bewusst nicht darin.

### Funktionsmodule

```yaml
modules:
  entry_control: true    # Zählung + Ampel
  gate_control: true     # Whitelist + Tor
```

Beide Funktionen sind unabhängig. Eine reine Toranlage schaltet
`entry_control` ab: es wird nicht gezählt, das Ampelrelais bleibt frei, die
Navigation blendet den Bereich aus, und das Display zeigt statt der Belegung
den Torstatus.

### Geräteidentität

Die Kennung (`AOU-XXXXXX`) wird **beim ersten Start erzeugt**, nicht ins Image
gebrannt. Sonst trügen alle geklonten SD-Karten dieselbe und wären in einer
Anlagenliste nicht unterscheidbar.

### Konfiguration übertragen

Export liefert Einstellungen und Whitelist als JSON — ohne Gerätekennung und
ohne Passwörter, damit eine eingerichtete Anlage als Vorlage für die nächste
dienen kann.

## Torsteuerung

Zweite, von der Ampel unabhängige Funktion: Die Ampel regelt den allgemeinen
Verkehr nach Belegung, das Tor öffnet nur für Kennzeichen aus der Whitelist.

Relais 2 arbeitet als **Impuls**, nicht als Dauerkontakt. Torantriebe und
Schrankensteuerungen erwarten eine Taster-Nachbildung; ein dauerhaft
geschlossener Kontakt wird von vielen Steuerungen als „dauerhaft offen halten"
oder als Störung interpretiert.

| Absicherung | Verhalten |
|---|---|
| Schreibweise des Kennzeichens | normalisiert – „MZ-AB 123" trifft „mzab123" |
| Doppellesung während der Durchfahrt | Sperrzeit verhindert zweiten Impuls |
| Eintrag gesperrt oder abgelaufen | kein Impuls, wird protokolliert |
| Impuls läuft bereits | wird nicht verlängert oder erneut ausgelöst |
| Fremdes Kennzeichen | kein Protokolleintrag (wäre nur Rauschen) |

### Tor für alle Fahrzeuge

Unter *Torsteuerung → Torparameter* lässt sich von „Nur Whitelist" auf „Alle
Fahrzeuge" umschalten. Dann öffnet das Tor bei jedem erkannten Kennzeichen —
sinnvoll, wenn das Tor nur eine Schranke ist und nicht der Zutrittsschutz, oder
während der Inbetriebnahme, solange die Liste noch leer ist.

**Gesperrte und abgelaufene Einträge bleiben auch dann gesperrt.** Sie sind
eine bewusste Entscheidung des Betreibers und werden vom Sammelschalter nicht
überstimmt.

Bei jeder Öffnung zeigt das Display für fünf Sekunden „Fahrzeug erkannt / Tor
öffnet" (`gate.message_seconds`). Der Einrichtmodus wird davon nicht
unterbrochen.

Die Whitelist wird ausschließlich in der Weboberfläche gepflegt, nicht in der
Konfigurationsdatei – Zutrittsberechtigungen ändern sich im Betrieb.

## Bedienung am Gerät

| Aktion | Wirkung |
|---|---|
| **+** / **−** | Fahrzeugbestand um 1 korrigieren |
| Taster **halten** | läuft beschleunigt weiter |
| **+ und − zusammen 2 s** | Menü: Anzahl Stellplätze |
| **+** / **−** im Menü | Stellplatzanzahl ändern |
| 5 s warten im Menü | übernehmen und schließen |
| **+ und −** erneut 2 s | sofort übernehmen und schließen |

Die Aufteilung folgt der Häufigkeit: Der Bestand wird im Betrieb ständig
nachjustiert, die Stellplatzanzahl einmal bei der Inbetriebnahme. Deshalb
braucht die häufige Aktion kein Menü.

**Korrektur über die Taster ist schonender als über die Weboberfläche.** Das
Eingabefeld dort setzt den Gesamtbestand neu und verwirft dabei alle bekannten
Kennzeichen. Die Taster ändern nur den Unterschied: nach oben kommt ein nicht
erfasstes Fahrzeug hinzu, nach unten werden erst die nicht erfassten abgebaut
und danach die am längsten stehenden Kennzeichen entfernt. Die Zuordnung
bleibt so weit wie möglich erhalten.

**Zum Timing:** Ein Einzeldruck wird erst nach 250 ms gemeldet. Wer das Menü
öffnet, drückt beide Taster nie exakt gleichzeitig — ohne dieses Fenster würde
der zuerst getroffene Taster den Bestand verstellen, bevor das Menü aufgeht.

Alle Taster lassen sich in der Weboberfläche unter *Einstellungen →
Inbetriebnahme* auslösen, auch bevor sie verdrahtet sind.

## Entwicklung mit Git

Das Projekt liegt in einem **privaten** GitHub-Repository. Nicht hinein gehören
laut `.gitignore`: `config.yaml` (Passwort, Kamera-Token), `data/` (Datenbank
mit Kennzeichen), die venv und Archive. In Tests nur Fantasiekennzeichen
verwenden — ein Test prüft das.

Bei jedem Push laufen auf GitHub automatisch alle Tests
(`.github/workflows/tests.yml`). Ein roter Haken heißt: nicht auf Anlagen
ausrollen.

`CLAUDE.md` enthält Projektkontext und die Stolperfallen, auf die wir bereits
gestoßen sind — Claude Code liest die Datei automatisch.

### Erstinstallation auf einem Pi

```bash
sudo apt install -y git
git clone git@github.com:<organisation>/addonunit.git ~/addonunit
cd ~/addonunit && sudo bash deploy/install.sh
```

### Aktualisieren

```bash
cd ~/addonunit && bash deploy/update.sh
```

Holt den neuesten Stand, zeigt die Änderungen, lässt die Tests laufen und
installiert nur, wenn sie grün sind. Bricht ab, wenn im Arbeitsverzeichnis
lokale Änderungen liegen, statt sie zu überschreiben.

Welcher Stand auf einem Gerät läuft, steht im Log, in der Weboberfläche und
unter `/healthz` — inklusive Commit, etwa `1.0.0 (2026-09-21, git 451478a)`.

## Installation auf dem Pi

```bash
sudo bash deploy/install.sh
```

Legt Dienstbenutzer, venv, systemd-Unit und einen lokalen Mosquitto an,
aktiviert I²C und trägt die GPIO-Vorgaben ein. Danach `i2cdetect -y 1`
laufen lassen, `lcd_address` eintragen, `driver: pi` und `source: mqtt`
setzen, neu starten.

## Fernzugriff

Vor einer Portfreigabe zwingend:

* Passwort in `config.yaml` ändern
* **HTTPS davorschalten** – Basic Auth überträgt das Passwort sonst im
  Klartext. Caddy erledigt das mit drei Zeilen:

  ```
  addonunit.example.de {
      reverse_proxy 127.0.0.1:8080
  }
  ```
* fail2ban gegen Rateversuche

Die Oberfläche zeigt Kennzeichen, und die sind nach DSGVO personenbezogene
Daten. `storage.retention_days` leert sie im Protokoll nach der eingestellten
Frist; die Zählerstände bleiben erhalten. Für die Anlage selbst brauchst du
zusätzlich ein Verarbeitungsverzeichnis und ein Hinweisschild an der Einfahrt.

## Nur eine Instanz

Der Dienst setzt beim Start eine Sperre über einen abstrakten Unix-Socket und
verweigert den Start, wenn bereits eine Instanz läuft.

Der Grund ist nicht theoretisch: I²C und GPIO sind **nicht exklusiv**. Läuft
eine von Hand gestartete Instanz neben dem systemd-Dienst, schreiben beide
abwechselnd auf dasselbe Display — aber jede aus ihrer eigenen Datenbank.
Display und Weboberfläche zeigen dann widersprüchliche Zahlen, und die Ursache
ist von außen kaum zu erraten.

Der Webserver würde zwar am belegten Port scheitern, aber erst *nachdem*
Hardware und Zählung schon gestartet sind. Bei `Restart=always` ergibt das eine
Schleife aus Starten, Display beschreiben und Abstürzen.

Laufende Instanzen finden:

```bash
ps aux | grep [r]un.py
systemctl status addonunit
```

## Daten zurücksetzen

Unter *Einstellungen → Daten zurücksetzen*, abgestuft:

| Umfang | Löscht | Behält |
|---|---|---|
| Protokolle | Ereignis- und Torprotokoll | Whitelist, Kameras, Zählerstand |
| + Statistik | zusätzlich Tageszähler | Whitelist, Kameras, Zählerstand |
| + Zählerstand | zusätzlich Belegung und Betriebsart | Whitelist, Kameras |
| Werkszustand | zusätzlich Whitelist, Kameras, Einstellungen | nur die Gerätekennung |

Die **Gerätekennung überlebt jeden Umfang** — sie identifiziert die Hardware,
nicht die Daten darauf.

Nach einem Werkstatttest mit echten Fahrzeugen sind die erfassten Kennzeichen
personenbezogene Daten. Vor der Auslieferung mindestens die Protokolle leeren.

Technisch läuft anschließend ein `VACUUM`: Ohne das bliebe die Datei so groß
wie vorher, und die gelöschten Kennzeichen ständen weiterhin in den
Datenblöcken der Datei.

## Betrieb

```bash
systemctl status addonunit
journalctl -u addonunit -f
vcgencmd get_throttled          # alles außer 0x0 = Unterspannung gab es
```

`/healthz` antwortet ohne Anmeldung und eignet sich für Monitoring.
