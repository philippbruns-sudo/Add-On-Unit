"""Ampellogik.

Getrennt von der Zaehlung, weil sich die Regel ("ab wann rot?") sehr viel
haeufiger aendert als die Zaehlung selbst.
"""

from __future__ import annotations

from .models import Mode, Signal


class TrafficLight:
    """Entscheidet ueber das Signalbild.

    Hysterese: Zwischen "wird rot" und "wird wieder gruen" liegt eine Luecke.
    Ohne sie flackert die Ampel, sobald die Belegung um die Schwelle pendelt -
    ein Fahrzeug faehrt raus, das naechste rein, und das Signal springt im
    Sekundentakt. Fuer die Relais waere das ausserdem Verschleiss.
    """

    def __init__(self, red_below_free: int = 1, release_at_free: int = 3) -> None:
        if release_at_free < red_below_free:
            raise ValueError("release_at_free muss >= red_below_free sein")
        self.red_below_free = red_below_free
        self.release_at_free = release_at_free
        self.mode = Mode.AUTO
        self._signal = Signal.RED  # Ruhezustand ist rot

    @property
    def signal(self) -> Signal:
        return self._signal

    def update(self, free: int) -> Signal:
        if self.mode is Mode.FORCE_RED:
            self._signal = Signal.RED
        elif self.mode is Mode.FORCE_GREEN:
            self._signal = Signal.GREEN
        elif self._signal is Signal.GREEN:
            if free < self.red_below_free:
                self._signal = Signal.RED
        else:
            if free >= self.release_at_free:
                self._signal = Signal.GREEN
        return self._signal

    def set_mode(self, mode: Mode, free: int) -> Signal:
        self.mode = mode
        if mode is Mode.AUTO:
            # Beim Zurueckschalten neu bewerten, statt den erzwungenen
            # Zustand bis zur naechsten Aenderung stehen zu lassen.
            self._signal = Signal.GREEN if free >= self.release_at_free else Signal.RED
        return self.update(free)
