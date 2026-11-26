"""Torsteuerung mit Kennzeichen-Whitelist.

Unabhaengig von der Einfahrtskontrolle: die Ampel regelt den allgemeinen
Verkehr nach Belegung, das Tor oeffnet nur fuer eingetragene Fahrzeuge.

Impuls statt Dauerkontakt
-------------------------
Torantriebe und Schrankensteuerungen erwarten in aller Regel einen
potentialfreien *Impuls* (Taster-Nachbildung), keinen gehaltenen Kontakt.
Ein dauerhaft geschlossenes Relais interpretieren viele Steuerungen als
"Tor dauerhaft offen halten" oder als Stoerung. Deshalb zieht das Relais
hier nur ``pulse_seconds`` an und faellt dann wieder ab.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

from .models import Direction, PlateEvent, normalise_plate, utcnow

log = logging.getLogger("gate")


@dataclass(slots=True)
class WhitelistEntry:
    plate: str
    label: str = ""
    note: str = ""
    active: bool = True
    valid_from: datetime | None = None
    valid_until: datetime | None = None
    id: int | None = None
    use_count: int = 0
    last_used: datetime | None = None

    def is_valid_at(self, moment: datetime) -> tuple[bool, str]:
        if not self.active:
            return False, "deaktiviert"
        if self.valid_from and moment < self.valid_from:
            return False, "noch nicht gueltig"
        if self.valid_until and moment > self.valid_until:
            return False, "abgelaufen"
        return True, "gueltig"


@dataclass(slots=True)
class GateDecision:
    opened: bool
    reason: str
    plate: str = ""
    label: str = ""


class GateController:
    def __init__(
        self,
        store,
        pulse: Callable[[float], None],
        pulse_seconds: float = 1.0,
        cooldown_seconds: float = 10.0,
        open_on: str = "both",
        enabled: bool = True,
        open_for_all: bool = False,
    ) -> None:
        self.store = store
        self._pulse = pulse
        self.pulse_seconds = pulse_seconds
        self.cooldown_seconds = cooldown_seconds
        self.open_on = open_on          # "in" | "out" | "both"
        self.enabled = enabled
        # Oeffnet fuer jedes erkannte Kennzeichen, ohne Whitelist. Gedacht
        # fuer Anlagen, bei denen das Tor nur eine Schranke ist und nicht der
        # Zutrittsschutz - und fuer die Inbetriebnahme, solange die Liste
        # noch leer ist.
        self.open_for_all = open_for_all

        self._lock = threading.Lock()
        self._last_open: dict[str, datetime] = {}
        self.last_decision: GateDecision | None = None
        self.open_count = 0
        self.reject_count = 0
        self.busy_until: datetime | None = None

    # ------------------------------------------------------------------ #

    def handle_event(self, event: PlateEvent) -> GateDecision:
        """Kamera-Ereignis auf Toroeffnung pruefen."""
        if not self.enabled:
            return self._note(GateDecision(False, "Torsteuerung aus", event.plate))

        if self.open_on == "in" and event.direction is not Direction.IN:
            return self._note(GateDecision(False, "nur Einfahrt", event.plate))
        if self.open_on == "out" and event.direction is not Direction.OUT:
            return self._note(GateDecision(False, "nur Ausfahrt", event.plate))

        entry = self.store.find_whitelist(event.plate)

        # Ein gesperrter oder abgelaufener Eintrag ist eine bewusste
        # Entscheidung des Betreibers und wird auch vom Sammelschalter nicht
        # ueberstimmt. Nur unbekannte Fahrzeuge laesst er durch.
        if entry is not None:
            valid, why = entry.is_valid_at(event.ts)
            if not valid:
                self.reject_count += 1
                return self._note(
                    GateDecision(False, why, event.plate, entry.label))
        elif not self.open_for_all:
            self.reject_count += 1
            return self._note(GateDecision(False, "nicht eingetragen", event.plate))

        with self._lock:
            last = self._last_open.get(event.plate)
            if last and (event.ts - last).total_seconds() < self.cooldown_seconds:
                # Doppellesung derselben Durchfahrt - nicht zweimal impulsen
                return self._note(GateDecision(
                    False, "Sperrzeit", event.plate,
                    entry.label if entry else ""))
            self._last_open[event.plate] = event.ts

        if entry is not None:
            return self._open(event.plate, entry.label, "Whitelist")
        return self._open(event.plate, "", "alle Fahrzeuge")

    def open_manually(self, by: str = "Weboberflaeche") -> GateDecision:
        return self._open("", "", by)

    # ------------------------------------------------------------------ #

    def _open(self, plate: str, label: str, reason: str) -> GateDecision:
        try:
            self._pulse(self.pulse_seconds)
        except Exception:  # noqa: BLE001
            log.exception("Torimpuls fehlgeschlagen")
            return self._note(GateDecision(False, "Hardwarefehler", plate, label))

        self.open_count += 1
        self.busy_until = utcnow().replace(microsecond=0)
        decision = GateDecision(True, reason, plate, label)
        if plate:
            self.store.touch_whitelist(plate)
        self.store.record_gate(plate, label, True, reason)
        log.info("Tor geoeffnet: %s (%s)", plate or "manuell", reason)
        return self._note(decision, persist=False)

    def _note(self, decision: GateDecision, persist: bool = True) -> GateDecision:
        self.last_decision = decision
        if persist and decision.plate and decision.reason not in {
                "nicht eingetragen", "nur Einfahrt", "nur Ausfahrt"}:
            # Abgelehnte Versuche eingetragener Fahrzeuge sind interessant,
            # jedes fremde Kennzeichen zu protokollieren waere nur Rauschen.
            self.store.record_gate(decision.plate, decision.label,
                                   False, decision.reason)
        return decision

    def status(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "pulse_seconds": self.pulse_seconds,
            "cooldown_seconds": self.cooldown_seconds,
            "open_on": self.open_on,
            "open_for_all": self.open_for_all,
            "opens": self.open_count,
            "rejects": self.reject_count,
            "last": {
                "opened": self.last_decision.opened,
                "reason": self.last_decision.reason,
                "plate": self.last_decision.plate,
                "label": self.last_decision.label,
            } if self.last_decision else None,
        }


def parse_date(value: Any) -> datetime | None:
    """ISO-Datum aus der Weboberflaeche einlesen, leer = keine Grenze."""
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        if len(text) == 10:  # nur Datum -> Tagesbeginn bzw. -ende
            parsed = datetime.fromisoformat(text)
        else:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def clean_plate(value: Any) -> str:
    return normalise_plate(str(value or ""))
