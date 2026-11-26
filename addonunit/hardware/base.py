"""Gemeinsame Schnittstelle fuer echte und simulierte Hardware.

Der gesamte uebrige Code kennt nur diese Klasse. Dadurch laeuft die Anwendung
identisch auf dem Notebook (MockHardware) und auf dem Pi (PiHardware), und der
Umbau auf das Relaisboard ist ein Eintrag in der Config.
"""

from __future__ import annotations

from typing import Callable, Protocol

from ..models import Signal


class ButtonHandler(Protocol):
    def __call__(self, button: str, event: str) -> None:
        """button: 'a' | 'b'   event: 'press' | 'hold'"""


class Hardware:
    """Basisklasse. Alle Methoden sind no-ops, damit Teilimplementierungen
    moeglich sind (z. B. Display vorhanden, Relais noch nicht)."""

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    # -- Ampel ---------------------------------------------------------- #

    def set_signal(self, signal: Signal) -> None:
        """Signalbild ausgeben."""

    def set_full_sign(self, on: bool) -> None:
        """'VOLL'-Schild schalten."""

    # -- Tor ------------------------------------------------------------ #

    def pulse_gate(self, seconds: float = 1.0) -> None:
        """Torrelais kurz anziehen (Taster-Nachbildung fuer den Antrieb)."""

    # -- Display -------------------------------------------------------- #

    def write_display(self, lines: list[str]) -> None:
        """Genau 4 Zeilen a 20 Zeichen ausgeben."""

    def set_backlight(self, on: bool) -> None:
        pass

    # -- Inbetriebnahme ------------------------------------------------- #

    def test_relay(self, name: str, seconds: float = 1.0) -> bool:
        """Einzelnes Relais kurz schalten, damit der Monteur die Verdrahtung
        pruefen kann, ohne ein Auto durchfahren zu lassen."""
        return False

    # -- Sonstiges ------------------------------------------------------ #

    def set_fan(self, on: bool) -> None:
        pass

    def on_button(self, handler: ButtonHandler) -> None:
        self._button_handler = handler

    def _fire_button(self, button: str, event: str) -> None:
        handler: Callable | None = getattr(self, "_button_handler", None)
        if handler is not None:
            handler(button, event)

    def cpu_temperature(self) -> float | None:
        return None
