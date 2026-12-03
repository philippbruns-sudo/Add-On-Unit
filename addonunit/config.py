"""Konfiguration aus YAML mit Vorgabewerten."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import yaml

DEFAULTS: dict[str, Any] = {
    # ------------------------------------------------------------------ #
    # Geraeteidentitaet. Wird bei der Inbetriebnahme gesetzt, nicht im Image
    # mitgeliefert - sonst tragen alle ausgelieferten Geraete denselben Namen.
    # ------------------------------------------------------------------ #
    "device": {
        "serial": None,          # wird beim ersten Start erzeugt
        "location": "",          # Adresse/Standort fuer die Anlagenliste
        "commissioned": False,   # false = Ersteinrichtung noch offen
    },

    # ------------------------------------------------------------------ #
    # Funktionsmodule. Jede Anlage bekommt nur, was sie braucht: manche nur
    # Einfahrtkontrolle, manche nur Torsteuerung, manche beides.
    # ------------------------------------------------------------------ #
    "modules": {
        "entry_control": True,   # Zaehlung + Ampel
        "gate_control": True,    # Whitelist + Tor
    },

    "site": {
        "name": "Parkhaus",
        "capacity": 120,
    },
    "counting": {
        "debounce_seconds": 30,
        "max_stay_hours": 24,
        "purge_interval_seconds": 300,
    },
    "lights": {
        "red_below_free": 1,     # rot, sobald weniger als so viele Plaetze frei
        "release_at_free": 3,    # wieder gruen ab so vielen freien Plaetzen
        "full_sign": True,
    },
    "hardware": {
        "driver": "mock",        # "mock" oder "pi"
        "relay_signal": 26,
        "relay_gate": 20,        # Torsteuerung (Impuls)
        "relay_spare": 21,
        "button_a": 5,
        "button_b": 6,
        "fan_pin": 12,
        "lcd_address": None,     # None = 0x27; mit i2cdetect -y 1 pruefen
        "lcd_port": 1,
        "hold_seconds": 2.0,        # beide Taster so lange = Menue oeffnen
        "setup_exit_seconds": 5.0,   # Wartezeit bis Uebernehmen und Schliessen
        "both_window": 0.25,         # Fenster, in dem zwei Druecke als
                                     # "gleichzeitig" gelten
        "repeat_delay": 0.6,         # Halten: Wartezeit bis zum Dauerlauf
        "repeat_interval": 0.30,     # Startabstand der Wiederholungen
        "repeat_min_interval": 0.05, # schnellster Abstand nach Beschleunigung
        "backlight_seconds": 60,
        "fan_on_celsius": 60.0,
        "fan_off_celsius": 52.0,
    },
    "gate": {
        "enabled": True,
        "pulse_seconds": 1.0,      # Impulsdauer fuer den Torantrieb
        "cooldown_seconds": 10.0,  # Sperrzeit je Kennzeichen
        "open_on": "both",         # "in" | "out" | "both"
        # Oeffnet fuer jedes erkannte Fahrzeug, ohne Whitelist. Gesperrte
        # Eintraege bleiben trotzdem gesperrt.
        "open_for_all": False,
        # Wie lange "Fahrzeug erkannt / Tor oeffnet" auf dem Display steht
        "message_seconds": 5.0,
    },
    "source": {
        "type": "simulator",     # "simulator" | "http" | "mqtt"
        # Token fuer den HTTP-Empfang. Wird als ?token=... an die URL gehaengt,
        # die in der Kamera hinterlegt wird.
        "http_token": "",
        # Rohdatenmitschnitt ist ein Werkzeug fuer die Einrichtung, kein
        # Dauerbetrieb: jede Kameranachricht landet samt Bildverweis als Zeile
        # auf der SD-Karte. Zum Anlernen einer neuen Kamera kurz einschalten,
        # danach wieder aus. max_raw_log_mb begrenzt den Schaden, falls es
        # eingeschaltet vergessen wird.
        "log_raw": False,
        "raw_log_path": "data/raw_events.jsonl",
        "max_raw_log_mb": 5,
    },
    "mqtt": {
        "host": "127.0.0.1",
        "port": 1883,
        "username": None,
        "password": None,
        "topic": "anpr/#",
        "client_id": "addonunit",
        "keepalive": 60,
        # Pfade in das JSON der Kamera. Punktnotation, Listenindex als Zahl.
        #
        # Vorgabe ist Arvoo/SmartSys, weil das Geraet ausschliesslich damit
        # gebaut wird. Vorher standen hier geratene Allerweltspfade ("plate",
        # "mac") und die Arvoo-Pfade nur als Kommentar - ein neu
        # eingerichtetes Geraet empfing damit alles und verstand nichts,
        # ohne dass es irgendwo sichtbar wurde. Fuer eine andere Kamera die
        # Pfade in der config.yaml der Anlage ueberschreiben.
        "plate_path": "object.licensePlate.textNormalized",
        "confidence_path": "object.licensePlate.confidence",
        "direction_path": "",          # Arvoo hat kein Ein-/Ausfahrtsfeld
        "timestamp_path": "timestamp",
        "camera_path": "camera",
        # Pfad zur MAC-Adresse. Ueber sie wird die Kamera identifiziert und
        # ihrer Richtung zugeordnet - siehe Kameraverwaltung in der
        # Oberflaeche. Arvoo liefert sie als camera.serial.
        "mac_path": "camera.serial",
        # Bewegungsrichtung relativ zur Kamera. Arvoo liefert unter
        # velocity.direction "S" (Fahrzeug faehrt auf die Kamera zu) oder "N"
        # (faehrt weg). Was das fuer die Zaehlung bedeutet, haengt an der
        # Montage und wird je Kamera in der Oberflaeche festgelegt.
        "motion_path": "velocity.direction",
        "motion_toward": ["S", "toward", "approaching", "forward"],
        "motion_away": ["N", "away", "departing", "reverse"],
        # Feste Richtung je Topic. Ueberschreibt das Richtungsfeld der Kamera.
        # Bei getrennten Kameras fuer Ein- und Ausfahrt ist das die
        # verlaesslichere Zuordnung: Jede Kamera meldet ihre Richtung relativ
        # zu sich selbst, ein ausfahrendes Fahrzeug "naehert" sich also der
        # Ausfahrtskamera. Wildcards mit * sind erlaubt.
        "topic_direction": {},
        "direction_map": {
            "in": "in", "entry": "in", "approaching": "in",
            "forward": "in", "einfahrt": "in",
            "out": "out", "exit": "out", "departing": "out",
            "reverse": "out", "ausfahrt": "out",
        },
    },
    "simulator": {
        "interval_seconds": 5.0,
        "pool_size": 40,
        "duplicate_chance": 0.15,   # wie oft dasselbe Kennzeichen doppelt kommt
        "missed_exit_chance": 0.05, # wie oft eine Ausfahrt verloren geht
    },
    "web": {
        "host": "0.0.0.0",
        "port": 8080,
        "username": "admin",
        "password": "bitte-aendern",
        "auth_enabled": True,
        # Obergrenze fuer eingehende POSTs. Kameras schicken Kennzeichenbilder
        # mit; zu eng gesetzt lehnt der Server ab und die Kamera staut auf.
        "max_upload_mb": 32,
    },
    "storage": {
        "database": "data/addonunit.db",
        # Kennzeichen sind personenbezogen und auf einer SD-Karte zudem
        # Schreiblast. Beide Grenzen greifen: nach der Ausfahrt sofort, und
        # spaetestens nach 48 Stunden fuer alles, was nie ausgefahren ist.
        "clear_plate_after_exit": True,
        "retention_hours": 48,
        "retention_days": 7,       # Altlast, nur falls jemand Tage setzt
        # Obergrenzen gegen unbegrenzt wachsende Tabellen. Die Tageszaehler
        # in counters bleiben davon unberuehrt, die Statistik also komplett.
        "max_events": 2000,
        "max_gate_log": 1000,
        "cleanup_interval_seconds": 900,
    },
    "logging": {
        "level": "INFO",
        "file": None,
    },
}


def _merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def load(path: str | Path | None = None) -> dict[str, Any]:
    if path is None:
        return copy.deepcopy(DEFAULTS)
    file = Path(path)
    if not file.exists():
        raise FileNotFoundError(f"Konfiguration nicht gefunden: {file}")
    with file.open("r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    return _merge(DEFAULTS, data)


def dig(data: Any, path: str) -> Any:
    """Wert ueber Punktnotation aus verschachteltem JSON holen.

    ``dig(msg, "results.0.plate")`` liefert msg["results"][0]["plate"].
    Fehlende Zwischenstufen ergeben None statt einer Exception - die
    Kameras liefern nicht bei jedem Ereignis jedes Feld.
    """
    current = data
    for part in path.split("."):
        if current is None:
            return None
        if isinstance(current, list):
            try:
                current = current[int(part)]
            except (ValueError, IndexError):
                return None
        elif isinstance(current, dict):
            current = current.get(part)
        else:
            return None
    return current
