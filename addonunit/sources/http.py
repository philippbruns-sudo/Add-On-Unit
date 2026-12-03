"""Kamera-Ereignisse per HTTP entgegennehmen.

Warum das oft der bessere Weg ist
---------------------------------
Die Kameras schieben ihre Ergebnisse ohnehin per HTTP POST an die Cloud. Nimmt
das Feld "URL(s)" in der Kameraoberflaeche mehrere Ziele an - der Plural im
Feldnamen legt das nahe -, laesst sich der Pi einfach als zweites Ziel
eintragen. Dann kommt hier exakt dasselbe JSON an, das auch die Plattform
bekommt.

Gegenueber MQTT entfaellt damit ein ganzes Bauteil: kein Broker, der laufen,
konfiguriert und abgesichert werden muss.

Die Richtung ergibt sich aus dem Pfad, nicht aus dem Inhalt:

    POST /api/lpr/einfahrt
    POST /api/lpr/ausfahrt

Das ist bei zwei fest montierten Kameras die verlaesslichere Zuordnung. Jede
Kamera meldet ihre Richtung relativ zu sich selbst - ein ausfahrendes Fahrzeug
naehert sich der Ausfahrtskamera und wuerde als "approaching" gemeldet.
"""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Any, Callable

from ..models import PlateEvent, utcnow
from .mapping import PayloadMapper
from .rawlog import RawLogMixin

log = logging.getLogger("source.http")


class HttpSource(RawLogMixin):
    """Passive Quelle: Der Webserver reicht eingehende POSTs hier herein."""

    def __init__(
        self,
        settings: dict[str, Any],
        source_settings: dict[str, Any],
        on_event: Callable[[PlateEvent], None],
        registry=None,
    ) -> None:
        self.cfg = settings
        self.mapper = PayloadMapper(settings, registry)
        self.on_event = on_event
        self.token = str(source_settings.get("http_token") or "")
        self._setup_raw_log(source_settings)

        self.message_count = 0
        self.parse_failures = 0
        self.rejected = 0
        self.last_message = None

    # ------------------------------------------------------------------ #

    def start(self) -> None:
        log.info("HTTP-Empfang bereit unter /api/lpr/<kamera>%s",
                 " (Token erforderlich)" if self.token else " (ohne Token!)")
        if not self.token:
            log.warning("Kein http_token gesetzt - jeder, der den Pi erreicht, "
                        "kann Ereignisse einspeisen und damit das Tor oeffnen.")

    def stop(self) -> None:
        pass

    # ------------------------------------------------------------------ #

    def check_token(self, supplied: str | None) -> bool:
        if not self.token:
            return True
        import secrets
        return secrets.compare_digest(str(supplied or ""), self.token)

    def handle(self, payload: Any, source: str = "") -> dict[str, Any]:
        """Einen eingegangenen POST verarbeiten.

        Gibt immer eine Antwort zurueck, statt Ausnahmen nach aussen zu lassen:
        Die Kamera soll nicht in eine Wiederholungsschleife geraten, nur weil
        ein einzelnes Ereignis nicht zugeordnet werden konnte.
        """
        self.message_count += 1
        self.last_message = utcnow()
        self._write_raw(source, payload)

        events = payload if isinstance(payload, list) else [payload]
        accepted = 0
        for item in events:
            event = self.mapper.parse(item, source=source)
            if event is None:
                self.parse_failures += 1
                continue
            try:
                self.on_event(event)
                accepted += 1
            except Exception:  # noqa: BLE001
                log.exception("Fehler beim Verarbeiten eines Ereignisses")

        return {"received": len(events), "accepted": accepted}

    def status(self) -> dict[str, Any]:
        return {
            "type": "http",
            # Eine passive Quelle ist immer "verbunden" - ob die Kamera
            # tatsaechlich sendet, zeigt der Zeitstempel der letzten Nachricht.
            "connected": True,
            "messages": self.message_count,
            "parse_failures": self.parse_failures,
            "rejected": self.rejected,
            "last_message": self.last_message.isoformat()
            if self.last_message else None,
            # Warum die letzte Nutzlast nicht verwertbar war, und was
            # stattdessen drinstand. Ohne das sieht eine falsche
            # Feldzuordnung aus wie ein Netzwerkproblem.
            "last_problem": self.mapper.last_problem,
            "last_keys": list(self.mapper.last_keys),
        }
