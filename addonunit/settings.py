"""Einstellungen zur Laufzeit aendern.

Warum das eine eigene Schicht ist
---------------------------------
Fuer eine Einzelanlage reicht eine YAML-Datei, die man per SSH bearbeitet.
Fuer ein Seriengeraet nicht: Der Monteur vor Ort hat keine Shell, und ein
Software-Update darf die Einstellungen der Anlage nicht ueberschreiben.

Deshalb zwei Ebenen:

* ``config.yaml``  - Vorgaben, kommen mit dem Image, werden bei Updates ersetzt
* Datenbank        - was vor Ort eingestellt wurde, ueberlebt jedes Update

Beim Start wird die Datenbank ueber die YAML gelegt. Was die Oberflaeche
aendert, landet in der Datenbank - nie in der Datei.

Nicht alles laesst sich im Betrieb umschalten: GPIO-Pins sind beim Start
belegt worden, die MQTT-Verbindung steht. Solche Felder sind unten als
``NEEDS_RESTART`` markiert, damit die Oberflaeche das ehrlich anzeigen kann,
statt eine Aenderung vorzutaeuschen, die erst nach einem Neustart greift.
"""

from __future__ import annotations

import copy
import logging
import secrets
from typing import Any

log = logging.getLogger("settings")

# Eigener Platzhalter fuer "steht nicht in den Abweichungen" - None waere
# ein gueltiger Einstellungswert (etwa mqtt.username).
_FEHLT = object()

# Pfade, die erst nach einem Neustart wirksam werden
NEEDS_RESTART = {
    "hardware.driver", "hardware.relay_signal", "hardware.relay_gate",
    "hardware.relay_spare", "hardware.button_a", "hardware.button_b",
    "hardware.fan_pin", "hardware.lcd_address", "hardware.lcd_port",
    "mqtt.host", "mqtt.port", "mqtt.username", "mqtt.password",
    "mqtt.topic", "mqtt.client_id",
    "source.type", "web.port", "web.host",
}

# Was die Oberflaeche ueberhaupt aendern darf. Alles andere wird ignoriert -
# ein offener Endpunkt, der beliebige Konfigurationspfade setzt, waere eine
# unnoetig grosse Angriffsflaeche.
EDITABLE = {
    "device.location", "device.commissioned",
    "modules.entry_control", "modules.gate_control",
    "site.name", "site.capacity",
    "counting.debounce_seconds", "counting.max_stay_hours",
    "lights.red_below_free", "lights.release_at_free", "lights.full_sign",
    "gate.enabled", "gate.pulse_seconds", "gate.cooldown_seconds", "gate.open_on",
    "gate.open_for_all", "gate.message_seconds",
    "storage.retention_days",
} | NEEDS_RESTART

SECRET_PATHS = {"mqtt.password", "web.password"}


def dig(data: dict, path: str, default: Any = None) -> Any:
    node: Any = data
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            return default
        node = node[part]
    return node


def put(data: dict, path: str, value: Any) -> None:
    parts = path.split(".")
    node = data
    for part in parts[:-1]:
        node = node.setdefault(part, {})
    node[parts[-1]] = value


def merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = merge(out[key], value)
        else:
            out[key] = value
    return out


class SettingsStore:
    """Haelt die vor Ort gesetzten Abweichungen von der Datei."""

    def __init__(self, store, config: dict) -> None:
        self.store = store
        self.config = config
        self._overrides: dict = store.load_state("settings_overrides") or {}
        self.pending_restart: set[str] = set()
        self._apply_overrides()
        self._ensure_serial()

    def _apply_overrides(self) -> None:
        merged = merge(self.config, self._overrides)
        self.config.clear()
        self.config.update(merged)

    def _ensure_serial(self) -> None:
        """Beim ersten Start eine Kennung erzeugen.

        Sie darf nicht im Image stecken, sonst haben alle geklonten Karten
        dieselbe - und in einer Anlagenliste waeren die Geraete nicht
        unterscheidbar.
        """
        if not dig(self.config, "device.serial"):
            serial = "AOU-" + secrets.token_hex(3).upper()
            self.update({"device": {"serial": serial}}, force=True)
            log.info("Geraetekennung erzeugt: %s", serial)

    # ------------------------------------------------------------------ #

    def update(self, patch: dict, force: bool = False) -> dict[str, Any]:
        """Aenderungen uebernehmen. Gibt zurueck, was geschah."""
        flat = _flatten(patch)
        applied, rejected, restart = {}, [], []

        for path, value in flat.items():
            if not force and path not in EDITABLE:
                rejected.append(path)
                continue
            # Verglichen wird gegen die gespeicherten Abweichungen, nicht
            # gegen die laufende Konfiguration. Letzteres war eine Falle: Wer
            # self.config vorher selbst setzte - und genau das taten die
            # Setter im Controller - bekam hier "ist schon gleich" und die
            # Aenderung wurde nie gespeichert. Sie galt bis zum Neustart und
            # war dann weg, ohne eine einzige Fehlermeldung.
            if dig(self._overrides, path, _FEHLT) == value:
                continue
            put(self._overrides, path, value)
            put(self.config, path, value)
            applied[path] = "***" if path in SECRET_PATHS else value
            if path in NEEDS_RESTART:
                restart.append(path)
                self.pending_restart.add(path)

        if applied:
            self.store.save_state("settings_overrides", self._overrides)
            log.info("Einstellungen geaendert: %s", ", ".join(applied))
        if rejected:
            log.warning("Nicht aenderbare Felder ignoriert: %s", rejected)

        return {"applied": applied, "rejected": rejected,
                "restart_required": sorted(self.pending_restart)}

    def export(self) -> dict:
        """Konfiguration ausgeben, um sie auf eine andere Anlage zu uebertragen.

        Ohne Geraetekennung und ohne Passwoerter - die sind je Geraet
        verschieden und haben in einer Vorlage nichts zu suchen.
        """
        data = copy.deepcopy(self._overrides)
        data.pop("device", None)
        for path in SECRET_PATHS:
            parts = path.split(".")
            node = data
            for part in parts[:-1]:
                node = node.get(part, {}) if isinstance(node, dict) else {}
            if isinstance(node, dict):
                node.pop(parts[-1], None)
        return {"format": "addonunit/1", "settings": data}

    def import_(self, payload: dict) -> dict[str, Any]:
        if payload.get("format") != "addonunit/1":
            raise ValueError("Unbekanntes Dateiformat")
        settings = payload.get("settings") or {}
        settings.pop("device", None)   # Kennung des Zielgeraets behalten
        return self.update(settings)


def _flatten(data: dict, prefix: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in (data or {}).items():
        path = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            out.update(_flatten(value, path))
        else:
            out[path] = value
    return out
