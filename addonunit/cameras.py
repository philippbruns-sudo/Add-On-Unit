"""Kameraverwaltung.

Eine Kamera wird ueber ihre MAC-Adresse identifiziert, nicht ueber IP oder
Topic: Die MAC klebt am Geraet, waehrend IP-Adressen sich aendern und Topics
beim Einrichten vertippt werden.

Selbstmeldung
-------------
Meldet sich eine unbekannte MAC, wird sie automatisch als *unzugeordnet*
angelegt. Der Monteur muss dann nur noch auf "Einfahrt" oder "Ausfahrt"
tippen, statt die MAC abzutippen. Ereignisse unzugeordneter Kameras werden
bewusst **verworfen**: Ohne bekannte Richtung waere jede Zaehlung geraten, und
ein falsch herum gezaehltes Fahrzeug ist schlimmer als ein nicht gezaehltes.
"""

from __future__ import annotations

import logging
import re
import threading
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .models import Direction

log = logging.getLogger("cameras")

_MAC_CLEAN = re.compile(r"[^0-9A-F]")


def normalise_mac(raw: Any) -> str:
    """MAC auf eine vergleichbare Form bringen.

    Kameras schreiben dieselbe Adresse mal als AA:BB:CC:DD:EE:FF, mal als
    aa-bb-cc-dd-ee-ff, mal ganz ohne Trennzeichen.
    """
    cleaned = _MAC_CLEAN.sub("", str(raw or "").upper())
    return cleaned if len(cleaned) == 12 else ""


def pretty_mac(mac: str) -> str:
    return ":".join(mac[i:i + 2] for i in range(0, len(mac), 2)) if mac else ""


@dataclass(slots=True)
class Camera:
    """Eine Kamera und ihre Deutung der gemeldeten Bewegungsrichtung.

    ``direction`` beschreibt, was ein Fahrzeug tut, das sich der Kamera
    *naehert* - bei Arvoo gemeldet als "S". Ein Fahrzeug, das sich entfernt
    ("N"), tut folglich das Gegenteil.

    Das ist der entscheidende Unterschied zu einer festen Zuordnung: Eine
    Kamera, die die Ausfahrt filmt, sieht einfahrende Fahrzeuge von hinten.
    Ohne diese Unterscheidung wuerde sie jede Ausfahrt als Einfahrt zaehlen.
    """

    mac: str
    name: str = ""
    direction: str | None = None      # was "auf die Kamera zu" bedeutet
    active: bool = True
    note: str = ""
    id: int | None = None
    event_count: int = 0
    first_seen: datetime | None = None
    last_seen: datetime | None = None
    last_plate: str = ""

    @property
    def assigned(self) -> bool:
        return self.direction in {"in", "out"}

    def as_direction(self, approaching: bool = True) -> Direction | None:
        """Fahrtrichtung bestimmen.

        approaching=True  - Fahrzeug faehrt auf die Kamera zu (Arvoo: "S")
        approaching=False - Fahrzeug faehrt von der Kamera weg (Arvoo: "N")
        """
        if self.direction not in {"in", "out"}:
            return None
        toward = Direction.IN if self.direction == "in" else Direction.OUT
        if approaching:
            return toward
        return Direction.OUT if toward is Direction.IN else Direction.IN


class CameraRegistry:
    """Zuordnung MAC -> Richtung, mit Zwischenspeicher.

    Bei jedem Ereignis in die Datenbank zu greifen waere unnoetig; die Liste
    ist klein und aendert sich selten. Der Zwischenspeicher wird bei jeder
    Aenderung ueber die Oberflaeche verworfen.
    """

    def __init__(self, store) -> None:
        self.store = store
        self._lock = threading.Lock()
        self._cache: dict[str, Camera] | None = None
        self.unassigned_events = 0

    # ------------------------------------------------------------------ #

    def _cameras(self) -> dict[str, Camera]:
        with self._lock:
            if self._cache is None:
                self._cache = {c.mac: c for c in self.store.list_cameras()}
            return self._cache

    def invalidate(self) -> None:
        with self._lock:
            self._cache = None

    # ------------------------------------------------------------------ #

    def resolve(self, mac_raw: Any) -> tuple[Camera | None, str]:
        """Kamera zu einer MAC finden. Unbekannte werden angelegt.

        Rueckgabe: (Kamera oder None, Begruendung fuer das Protokoll)
        """
        mac = normalise_mac(mac_raw)
        if not mac:
            return None, "keine MAC im Ereignis"

        camera = self._cameras().get(mac)
        if camera is None:
            self.store.add_camera(mac=mac, name="", direction=None, active=True)
            self.invalidate()
            camera = self._cameras().get(mac)
            log.warning("Unbekannte Kamera %s hat sich gemeldet - in der "
                        "Oberflaeche einer Richtung zuordnen", pretty_mac(mac))
            self.unassigned_events += 1
            return camera, "neu, noch nicht zugeordnet"

        if not camera.active:
            return camera, "deaktiviert"
        if not camera.assigned:
            self.unassigned_events += 1
            return camera, "noch nicht zugeordnet"
        return camera, "ok"

    def note_event(self, mac: str, plate: str) -> None:
        self.store.touch_camera(mac, plate)
        cached = self._cameras().get(normalise_mac(mac))
        if cached is not None:
            cached.event_count += 1
            cached.last_plate = plate

    def summary(self) -> dict[str, Any]:
        cameras = list(self._cameras().values())
        return {
            "total": len(cameras),
            "assigned": sum(1 for c in cameras if c.assigned and c.active),
            "unassigned": sum(1 for c in cameras if not c.assigned),
            "unassigned_events": self.unassigned_events,
        }
