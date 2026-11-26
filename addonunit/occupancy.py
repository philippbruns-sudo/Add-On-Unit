"""Belegungszaehlung.

Bewusst frei von Hardware, Datenbank und Netzwerk: diese Klasse laesst sich
vollstaendig ohne Raspberry Pi testen. Das ist der Teil, in dem die Fehler
stecken, die spaeter im Feld teuer werden.

Modell
------
Wir fuehren kein blosses Hoch- und Runterzaehlen, sondern zwei Groessen:

* ``present``  - Kennzeichen, von denen wir *wissen*, dass sie drin stehen
* ``unknown``  - Anzahl Fahrzeuge, die drin stehen, aber kein Kennzeichen haben
                 (Altbestand bei Inbetriebnahme, verpasste Lesungen)

Belegung = len(present) + unknown

Der Vorteil: eine Doppellesung erhoeht den Zaehler nicht, weil ein bereits
bekanntes Kennzeichen kein zweites Mal ins Set kann. Reines Inkrementieren
haette denselben Lesefehler dauerhaft im Bestand.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Iterable

from .models import Decision, Direction, PlateEvent, utcnow


class Occupancy:
    def __init__(
        self,
        capacity: int,
        debounce_seconds: int = 30,
        max_stay_hours: int = 24,
    ) -> None:
        self.capacity = capacity
        self.debounce = timedelta(seconds=debounce_seconds)
        self.max_stay = timedelta(hours=max_stay_hours)

        self._present: dict[str, datetime] = {}
        self._unknown: int = 0
        self._last_seen: dict[tuple[str, Direction], datetime] = {}

        # Diagnosezaehler - zeigen, wie gut die Erkennung tatsaechlich laeuft
        self.stat_duplicates = 0
        self.stat_phantom_exits = 0
        self.stat_expired = 0

    # ------------------------------------------------------------------ #
    # Abfragen
    # ------------------------------------------------------------------ #

    @property
    def occupancy(self) -> int:
        return max(0, len(self._present) + self._unknown)

    @property
    def free(self) -> int:
        return max(0, self.capacity - self.occupancy)

    @property
    def known(self) -> int:
        return len(self._present)

    @property
    def unknown(self) -> int:
        return self._unknown

    def present_since(self) -> dict[str, datetime]:
        return dict(self._present)

    # ------------------------------------------------------------------ #
    # Ereignisse
    # ------------------------------------------------------------------ #

    def apply(self, event: PlateEvent) -> Decision:
        """Ein Kamera-Ereignis verarbeiten."""
        if not event.plate:
            return Decision(False, "duplicate", self.occupancy)

        key = (event.plate, event.direction)
        last = self._last_seen.get(key)
        if last is not None and event.ts - last < self.debounce:
            self.stat_duplicates += 1
            return Decision(False, "duplicate", self.occupancy)
        self._last_seen[key] = event.ts

        if event.direction is Direction.IN:
            return self._enter(event)
        return self._leave(event)

    def _enter(self, event: PlateEvent) -> Decision:
        if event.plate in self._present:
            # Zweite Einfahrt ohne dazwischenliegende Ausfahrt. Die Ausfahrt
            # wurde vermutlich verpasst; der Bestand bleibt korrekt, wir
            # frischen nur den Zeitstempel auf.
            self._present[event.plate] = event.ts
            return Decision(False, "already_inside", self.occupancy)

        self._present[event.plate] = event.ts
        return Decision(True, "entered", self.occupancy)

    def _leave(self, event: PlateEvent) -> Decision:
        if event.plate in self._present:
            del self._present[event.plate]
            return Decision(True, "left", self.occupancy)

        if self._unknown > 0:
            # Fahrzeug aus dem Altbestand oder mit verpasster Einfahrt.
            self._unknown -= 1
            return Decision(True, "left_unknown", self.occupancy)

        # Ausfahrt bei rechnerisch leerem Parkhaus. Passiert, wenn die
        # Einfahrtserkennung Fahrzeuge verliert. Wird nur gezaehlt, damit
        # der Zaehler nicht negativ wird.
        self.stat_phantom_exits += 1
        return Decision(False, "phantom_exit", self.occupancy)

    def purge(self, now: datetime | None = None) -> list[str]:
        """Ueberfaellige Kennzeichen entfernen.

        Ein Fahrzeug, das seit ``max_stay`` als anwesend gilt, ist mit hoher
        Wahrscheinlichkeit laengst weg und seine Ausfahrt wurde verpasst.
        Ohne diese Bereinigung laeuft der Zaehler ueber Wochen nach oben.
        """
        now = now or utcnow()
        stale = [p for p, since in self._present.items() if now - since > self.max_stay]
        for plate in stale:
            del self._present[plate]
        self.stat_expired += len(stale)

        cutoff = now - max(self.debounce * 10, timedelta(minutes=10))
        self._last_seen = {k: v for k, v in self._last_seen.items() if v > cutoff}
        return stale

    # ------------------------------------------------------------------ #
    # Manuelle Korrektur
    # ------------------------------------------------------------------ #

    def set_occupancy(self, value: int) -> Decision:
        """Belegung von Hand setzen (Taster am Geraet oder Web-Oberflaeche).

        Der Mensch hat recht: das bisherige Kennzeichenwissen wird verworfen
        und der Wert als Altbestand uebernommen. Faehrt eines dieser Fahrzeuge
        spaeter raus, laeuft das ueber den ``unknown``-Zaehler korrekt zurueck.
        """
        value = max(0, min(int(value), self.capacity))
        self._present.clear()
        self._unknown = value
        return Decision(True, "manual", self.occupancy)

    def adjust(self, delta: int) -> Decision:
        """Bestand um delta korrigieren, ohne das Kennzeichenwissen zu verwerfen.

        Wichtig fuer die Taster: ``set_occupancy`` loescht bewusst alle
        bekannten Kennzeichen, weil dort ein Mensch den Gesamtbestand neu
        setzt. Fuer eine Korrektur um ein Fahrzeug waere das viel zu grob -
        ein einziger Tastendruck wuerde die gesamte Zuordnung wegwerfen und
        jede spaetere Ausfahrt zur "Ausfahrt ohne Bestand" machen.

        Deshalb hier feiner:
        * nach oben  -> ein nicht erfasstes Fahrzeug kommt hinzu
        * nach unten -> erst die nicht erfassten abbauen, danach die am
          laengsten stehenden Kennzeichen entfernen (deren Ausfahrt wurde
          mit der groessten Wahrscheinlichkeit verpasst)
        """
        delta = int(delta)
        if delta > 0:
            self._unknown = min(self._unknown + delta,
                                max(self.capacity - len(self._present), 0))
        elif delta < 0:
            remaining = -delta
            take = min(self._unknown, remaining)
            self._unknown -= take
            remaining -= take
            if remaining and self._present:
                oldest = sorted(self._present.items(), key=lambda kv: kv[1])
                for plate, _ in oldest[:remaining]:
                    del self._present[plate]
        return Decision(True, "manual", self.occupancy)

    # ------------------------------------------------------------------ #
    # Persistenz
    # ------------------------------------------------------------------ #

    def snapshot(self) -> dict[str, Any]:
        return {
            "capacity": self.capacity,
            "unknown": self._unknown,
            "present": {p: ts.isoformat() for p, ts in self._present.items()},
            "stats": {
                "duplicates": self.stat_duplicates,
                "phantom_exits": self.stat_phantom_exits,
                "expired": self.stat_expired,
            },
        }

    def restore(self, data: dict[str, Any]) -> None:
        self._unknown = int(data.get("unknown", 0))
        self._present = {
            p: datetime.fromisoformat(ts)
            for p, ts in (data.get("present") or {}).items()
        }
        stats = data.get("stats") or {}
        self.stat_duplicates = int(stats.get("duplicates", 0))
        self.stat_phantom_exits = int(stats.get("phantom_exits", 0))
        self.stat_expired = int(stats.get("expired", 0))

    def replay(self, events: Iterable[PlateEvent]) -> None:
        for event in events:
            self.apply(event)
