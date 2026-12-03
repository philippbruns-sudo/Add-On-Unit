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
        # Letzter Grund, warum eine Nutzlast nicht verwertbar war, und die
        # Schluessel, die stattdessen drinstanden. Beides geht in die
        # Oberflaeche: ohne diese Auskunft sieht eine falsch eingestellte
        # Feldzuordnung aus wie ein Netzwerkproblem, und man sucht stundenlang
        # an der falschen Stelle.
        self.last_problem = ""
        self.last_keys: list[str] = []

    def _note_problem(self, problem: str, payload: Any) -> None:
        self.last_problem = problem
        self.last_keys = _keys(payload)

    def parse(self, payload: Any, source: str = "") -> PlateEvent | None:
        # Rangfolge der Richtungsbestimmung, von verlaesslich nach vage:
        #
        #   1. Kameraverwaltung ueber die MAC - haengt am Geraet, wird beim
        #      Einrichten einmal gesetzt und kann sich nicht verschieben
        #   2. Topic bzw. URL-Pfad - richtig, solange niemand umverkabelt
        #   3. Richtungsfeld der Kamera - meldet relativ zur Kamera selbst und
        #      ist bei getrennten Ein-/Ausfahrtskameras irrefuehrend
        #
        # Die MAC wird VOR dem Kennzeichen ausgewertet. Vorher brach parse()
        # bei unpassendem plate_path sofort ab und erreichte die
        # Kameraverwaltung nie - die Kamera tauchte in der Oberflaeche also
        # nicht einmal als "nicht zugeordnet" auf, obwohl sie munter sendete.
        mac = dig(payload, self.cfg.get("mac_path", "mac"))
        camera_name = ""
        direction = None

        blocked = ""
        if self.registry is not None and mac:
            camera, reason = self.registry.resolve(mac)
            if camera is not None:
                camera_name = camera.name or camera.mac
                if reason != "ok":
                    # Grund merken, aber noch nicht abbrechen: eine falsche
                    # Feldzuordnung ist das grundlegendere Problem und soll
                    # zuerst gemeldet werden - eine zugeordnete Kamera, deren
                    # Kennzeichen nicht gefunden wird, zaehlt auch nicht.
                    blocked = reason
                else:
                    # Bewegungsrichtung relativ zur Kamera mit der Montage
                    # verrechnen: Eine Kamera an der Ausfahrt sieht
                    # einfahrende Fahrzeuge von hinten.
                    approaching = self._approaching(payload)
                    if approaching is None:
                        direction = camera.as_direction(approaching=True)
                    else:
                        direction = camera.as_direction(approaching=approaching)

        # Kennzeichen erst jetzt - die Kamera ist oben bereits registriert.
        plate_path = self.cfg.get("plate_path", "plate")
        plate = dig(payload, plate_path)
        if not plate:
            log.warning("Kein Kennzeichen unter '%s' in '%s'. Vorhandene "
                        "Schluessel: %s", plate_path, source,
                        ", ".join(_keys(payload)) or "keine")
            self._note_problem(
                "Daten kommen an, aber unter '%s' steht kein Kennzeichen. "
                "plate_path in der Konfiguration anpassen (Arvoo: "
                "object.licensePlate.textNormalized)" % plate_path, payload)
            return None

        if blocked:
            log.warning("Kamera %s: %s - Ereignis verworfen",
                        camera_name, blocked)
            self._note_problem(
                "Kamera %s: %s - in der Oberflaeche unter Kameras einer "
                "Richtung zuordnen" % (camera_name, blocked), payload)
            return None

        if direction is None:
            direction = self._from_source(source)
        raw = dig(payload, self.cfg.get("direction_path", "direction"))
        if direction is None:
            direction = self._from_field(raw)
        if direction is None:
            log.warning("Richtung nicht bestimmbar (Feld '%s', Quelle '%s') - "
                        "Kamera zuordnen oder direction_map ergaenzen",
                        raw, source)
            self._note_problem(
                "Richtung nicht bestimmbar: Kamera %s in der Oberflaeche "
                "einer Richtung zuordnen" % (camera_name or "ohne MAC"),
                payload)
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
        # Ein verwertbares Ereignis raeumt die Stoermeldung ab - sonst steht
        # ein behobenes Problem weiter in der Oberflaeche.
        self.last_problem = ""
        self.last_keys = []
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


def _keys(payload: Any, prefix: str = "", depth: int = 2) -> list[str]:
    """Vorhandene Pfade der Nutzlast auflisten.

    Das ist der Hinweis, der die Fehlersuche beendet: wer sieht, dass unter
    ``object.licensePlate`` etwas steht, braucht keinen Netzwerkmitschnitt.
    Zwei Ebenen reichen und halten die Liste lesbar.
    """
    if depth <= 0 or not isinstance(payload, dict):
        return []
    found: list[str] = []
    for key, value in list(payload.items())[:20]:
        path = f"{prefix}{key}"
        found.append(path)
        if isinstance(value, dict):
            found.extend(_keys(value, path + ".", depth - 1))
    return found[:40]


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
