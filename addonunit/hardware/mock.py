"""Hardware-Attrappe fuer die Entwicklung ohne Relaisboard.

Zeichnet den Displayinhalt und die Relaiszustaende ins Log und haelt sie
abfragbar, damit die Web-Oberflaeche auch ohne Peripherie etwas anzeigt.
"""

from __future__ import annotations

import logging
import random

from ..models import Signal
from .base import Hardware

log = logging.getLogger("hw.mock")


class MockHardware(Hardware):
    def __init__(self, verbose: bool = True) -> None:
        self.verbose = verbose
        self.signal = Signal.RED
        self.full_sign = False
        self.gate_pulse = False
        self.backlight = True
        self.fan = False
        self.lines: list[str] = ["", "", "", ""]

    def start(self) -> None:
        log.info("Mock-Hardware aktiv - keine GPIO-Zugriffe")

    def set_signal(self, signal: Signal) -> None:
        if signal is not self.signal:
            log.info("Signal -> %s", signal.value.upper())
        self.signal = signal

    def set_full_sign(self, on: bool) -> None:
        if on != self.full_sign:
            log.info("VOLL-Schild -> %s", "AN" if on else "AUS")
        self.full_sign = on

    def pulse_gate(self, seconds: float = 1.0) -> None:
        import threading
        self.gate_pulse = True
        log.info("Torimpuls %.1f s", seconds)
        timer = threading.Timer(seconds, lambda: setattr(self, "gate_pulse", False))
        timer.daemon = True
        timer.start()

    def write_display(self, lines: list[str]) -> None:
        if self.verbose and lines != self.lines:
            border = "+" + "-" * 20 + "+"
            log.debug("\n%s\n%s\n%s", border,
                      "\n".join("|%-20s|" % line[:20] for line in lines), border)
        self.lines = list(lines)

    def test_relay(self, name: str, seconds: float = 1.0) -> bool:
        if name not in {"relay_signal", "relay_gate", "relay_spare"}:
            return False
        log.info("Relaistest %s fuer %.1f s", name, seconds)
        return True

    def set_backlight(self, on: bool) -> None:
        self.backlight = on

    def set_fan(self, on: bool) -> None:
        if on != self.fan:
            log.info("Luefter -> %s", "AN" if on else "AUS")
        self.fan = on

    def cpu_temperature(self) -> float | None:
        # Plausibler Verlauf, damit die Luefterregelung testbar ist.
        return round(random.uniform(42.0, 58.0), 1)

    # Von der Web-Oberflaeche aus ausloesbar, damit sich die Taster ohne
    # angeschlossene Hardware testen lassen.
    def press(self, button: str, event: str = "press") -> None:
        """button: 'a' (+) | 'b' (-) | 'both'"""
        self._fire_button(button, event)
