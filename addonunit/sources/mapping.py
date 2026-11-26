"""Uebersetzung des Kamera-JSON in ein PlateEvent.

Bewusst getrennt von der Transportschicht: Ob die Kamera ueber MQTT
veroeffentlicht oder per HTTP POST zustellt, aendert nichts am Inhalt. Beide
Quellen nutzen deshalb dieselbe Zuordnung - und dieselben Tests.
"""

from __future__ import annotations

import fnmatch
import logging
from datetime import datetime, timezone
from typing import Any

from ..config import dig
from ..models import Direction, PlateEvent, utcnow

log = logging.getLogger("source.map")


class PayloadMapper:
    """Bildet das JSON der Kamera auf ein PlateEvent ab.

    Die Pfade stehen in der Konfiguration, nicht im Code: Arvoo/SmartSys
    liefert je nach Firmware unterschiedliche Strukturen, und ein fest
    kodierter Parser faellt beim naechsten Update um.
    """

    def __init__(self, cfg: dict[str, Any], registry=None) -> None:
        self.cfg = cfg
        self.registry = registry   # CameraRegistry, optional

    def parse(self, payload: Any, source: str = "") -> PlateEvent | None:
        plate = dig(payload, self.cfg.get("plate_path", "plate"))
        if not plate:
            log.debug("Kein Kennzeichen unter '%s' in '%s'",
                      self.cfg.get("plate_path"), source)
            return None

        # Rangfolge der Richtungsbestimmung, von verlaesslich nach vage:
        #
        #   1. Kameraverwaltung ueber die MAC - haengt am Geraet, wird beim
        #      Einrichten einmal gesetzt und kann sich nicht verschieben
        #   2. Topic bzw. URL-Pfad - richtig, solange niemand umverkabelt
        #   3. Richtungsfeld der Kamera - meldet relativ zur Kamera selbst und
        #      ist bei getrennten Ein-/Ausfahrtskameras irrefuehrend
        mac = dig(payload, self.cfg.get("mac_path", "mac"))
        camera_name = ""
        direction = None

        if self.registry is not None and mac:
            camera, reason = self.registry.resolve(mac)
            if camera is not None:
                camera_name = camera.name or camera.mac
                if reason != "ok":
                    log.warning("Kamera %s: %s - Ereignis verworfen",
                                camera_name, reason)
                    return None
                # Bewegungsrichtung relativ zur Kamera mit der Montage
                # verrechnen: Eine Kamera an der Ausfahrt sieht einfahrende
                # Fahrzeuge von hinten.
                approaching = self._approaching(payload)
                if approaching is None:
                    direction = camera.as_direction(approaching=True)
                else:
                    direction = camera.as_direction(approaching=approaching)

        if direction is None:
            direction = self._from_source(source)
        raw = dig(payload, self.cfg.get("direction_path", "direction"))
        if direction is None:
            direction = self._from_field(raw)
        if direction is None:
            log.warning("Richtung nicht bestimmbar (Feld '%s', Quelle '%s') - "
                        "Kamera zuordnen oder direction_map ergaenzen",
                        raw, source)
            return None

        event = PlateEvent(
            plate=str(plate),
            direction=direction,
            ts=self._timestamp(dig(payload, self.cfg.get(
                "timestamp_path", "timestamp"))),
            camera=camera_name or str(
                dig(payload, self.cfg.get("camera_path", "camera"))
                or source or ""),
            confidence=_as_float(dig(payload, self.cfg.get(
                "confidence_path", "confidence"))),
            raw=payload if isinstance(payload, dict) else {"payload": payload},
        )
        if self.registry is not None and mac:
            self.registry.note_event(str(mac), event.plate)
        return event

    def _approaching(self, payload: Any) -> bool | None:
        """Faehrt das Fahrzeug auf die Kamera zu?

        None bedeutet: nicht feststellbar. Dann gilt die Vorgabe der Kamera,
        weil viele Anlagen ohnehin nur Fahrzeuge in einer Richtung sehen.
        """
        raw = dig(payload, self.cfg.get("motion_path", "velocity.direction"))
        if raw is None:
            return None
        value = str(raw).strip().lower()
        toward = [str(v).lower() for v in (self.cfg.get("motion_toward") or [])]
        away = [str(v).lower() for v in (self.cfg.get("motion_away") or [])]
        if value in toward:
            return True
        if value in away:
            return False
        log.warning("Unbekannte Bewegungsrichtung '%s' - motion_toward bzw. "
                    "motion_away in der Konfiguration ergaenzen", raw)
        return None

    def _from_source(self, source: str) -> Direction | None:
        mapping = self.cfg.get("topic_direction") or {}
        if not mapping or not source:
            return None
        for pattern, value in mapping.items():
            if fnmatch.fnmatch(source, pattern):
                if value == "in":
                    return Direction.IN
                if value == "out":
                    return Direction.OUT
                log.warning("topic_direction fuer '%s' muss 'in' oder 'out' "
                            "sein, ist aber '%s'", pattern, value)
        return None

    def _from_field(self, value: Any) -> Direction | None:
        if value is None:
            return None
        mapped = (self.cfg.get("direction_map") or {}).get(
            str(value).strip().lower())
        if mapped == "in":
            return Direction.IN
        if mapped == "out":
            return Direction.OUT
        return None

    @staticmethod
    def _timestamp(value: Any) -> datetime:
        if value is None:
            return utcnow()
        if isinstance(value, (int, float)):
            # Manche Kameras liefern Millisekunden seit Epoche
            seconds = value / 1000.0 if value > 1e11 else float(value)
            return datetime.fromtimestamp(seconds, tz=timezone.utc)
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            return utcnow()


def _as_float(value: Any) -> float | None:
    """Sicherheitswert auf 0..1 bringen.

    Arvoo liefert Promille (906 statt 0.906), andere Hersteller Prozent oder
    bereits einen Bruchteil. Ohne Umrechnung staende in der Oberflaeche
    "90600 %".
    """
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number > 1.0:
        number = number / 1000.0 if number > 100.0 else number / 100.0
    return max(0.0, min(number, 1.0))
