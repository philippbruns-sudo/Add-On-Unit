"""Datenmodelle fuer die Ampelsteuerung."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any


class Direction(Enum):
    """Fahrtrichtung eines erkannten Fahrzeugs."""

    IN = "in"
    OUT = "out"


class Signal(Enum):
    """Zustand des Ampelsignals."""

    RED = "rot"
    GREEN = "gruen"


class Mode(Enum):
    """Betriebsart der Ampel."""

    AUTO = "auto"
    FORCE_RED = "force_red"
    FORCE_GREEN = "force_green"


_PLATE_CLEAN = re.compile(r"[^A-Z0-9]")


def normalise_plate(raw: str) -> str:
    """Kennzeichen auf eine vergleichbare Form bringen.

    Kameras liefern dasselbe Kennzeichen mal mit, mal ohne Trennzeichen
    ("MZ-AB 123" vs "MZAB123"). Ohne Normalisierung zaehlt dasselbe
    Fahrzeug bei Ein- und Ausfahrt als zwei verschiedene.
    """
    return _PLATE_CLEAN.sub("", (raw or "").upper())


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(slots=True)
class PlateEvent:
    """Ein von der Kamera gemeldetes Kennzeichen-Ereignis."""

    plate: str
    direction: Direction
    ts: datetime = field(default_factory=utcnow)
    camera: str = ""
    confidence: float | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.plate = normalise_plate(self.plate)
        if self.ts.tzinfo is None:
            self.ts = self.ts.replace(tzinfo=timezone.utc)


@dataclass(slots=True)
class Decision:
    """Ergebnis der Bewertung eines Ereignisses."""

    accepted: bool
    reason: str
    occupancy: int

    @property
    def label(self) -> str:
        return _REASON_LABELS.get(self.reason, self.reason)


_REASON_LABELS = {
    "entered": "Einfahrt",
    "left": "Ausfahrt",
    "left_unknown": "Ausfahrt (nicht erfasst)",
    "duplicate": "Doppellesung verworfen",
    "already_inside": "Steht bereits drin",
    "phantom_exit": "Ausfahrt ohne Bestand",
    "expired": "Zeitueberschreitung entfernt",
    "manual": "Manuell gesetzt",
}
