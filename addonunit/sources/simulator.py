"""Ereignisgenerator fuer Tests ohne Kamera.

Erzeugt absichtlich auch fehlerhafte Ereignisse - Doppellesungen und verpasste
Ausfahrten. Genau diese Faelle bringen einen naiven Zaehler zum Driften, und
nur mit ihnen laesst sich pruefen, ob die Korrekturlogik greift.
"""

from __future__ import annotations

import logging
import random
import string
import threading
from typing import Any, Callable

from ..models import Direction, PlateEvent

log = logging.getLogger("source.sim")

_DISTRICTS = ["MZ", "WI", "F", "DA", "GG", "AZ", "KH", "WO", "B", "M", "K", "HH"]


def random_plate() -> str:
    district = random.choice(_DISTRICTS)
    letters = "".join(random.choices(string.ascii_uppercase, k=random.choice([1, 2])))
    number = random.randint(1, 9999)
    return f"{district}-{letters} {number}"


class SimulatorSource:
    def __init__(
        self,
        settings: dict[str, Any],
        source_settings: dict[str, Any],
        on_event: Callable[[PlateEvent], None],
    ) -> None:
        self.interval = float(settings.get("interval_seconds", 5.0))
        self.duplicate_chance = float(settings.get("duplicate_chance", 0.15))
        self.missed_exit_chance = float(settings.get("missed_exit_chance", 0.05))
        self.on_event = on_event

        self._pool = [random_plate() for _ in range(int(settings.get("pool_size", 40)))]
        self._inside: list[str] = []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.message_count = 0

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="simulator")
        self._thread.start()
        log.warning("=" * 62)
        log.warning("SIMULATOR AKTIV - alle Fahrzeuge sind erfunden.")
        log.warning("Zaehlerstand, Ampel und Tor reagieren auf Phantasiedaten.")
        log.warning("Fuer den Betrieb: source.type auf http oder mqtt setzen.")
        log.warning("=" * 62)
        log.info("Simulator laeuft, alle %.1f s ein Ereignis", self.interval)

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self._tick()
            except Exception:  # noqa: BLE001
                log.exception("Simulatorfehler")

    def _tick(self) -> None:
        # Bei wenig Bestand eher Einfahrten, sonst gemischt.
        want_entry = not self._inside or random.random() < 0.55
        if want_entry:
            candidates = [p for p in self._pool if p not in self._inside]
            if not candidates:
                return
            plate = random.choice(candidates)
            self._inside.append(plate)
            self._emit(plate, Direction.IN)
        else:
            plate = random.choice(self._inside)
            self._inside.remove(plate)
            if random.random() < self.missed_exit_chance:
                log.debug("Simulierte verpasste Ausfahrt: %s", plate)
                return
            self._emit(plate, Direction.OUT)

    def _emit(self, plate: str, direction: Direction) -> None:
        self._send(plate, direction)
        if random.random() < self.duplicate_chance:
            # Zweite Lesung desselben Fahrzeugs kurz danach
            self._send(plate, direction)

    def _send(self, plate: str, direction: Direction) -> None:
        self.message_count += 1
        self.on_event(PlateEvent(
            plate=plate,
            direction=direction,
            camera="sim-cam-1",
            confidence=round(random.uniform(0.80, 0.99), 2),
            raw={"simulated": True},
        ))

    def status(self) -> dict[str, Any]:
        return {
            "type": "simulator",
            "connected": True,
            "messages": self.message_count,
            "parse_failures": 0,
            "last_message": None,
        }
