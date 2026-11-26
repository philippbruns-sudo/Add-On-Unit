"""Sicherstellen, dass nur eine Instanz laeuft.

Warum das noetig ist
--------------------
I2C und GPIO sind nicht exklusiv: Zwei Prozesse koennen gleichzeitig auf
dasselbe Display schreiben, ohne dass das Betriebssystem eingreift. Laeuft
etwa eine von Hand gestartete Instanz neben dem systemd-Dienst, schreiben
beide abwechselnd auf das LCD - aber jede aus ihrer *eigenen* Datenbank.
Das Display zeigt dann andere Zahlen als die Weboberflaeche, und niemand
kommt von selbst darauf, woran es liegt.

Der Webserver wuerde zwar am belegten Port scheitern, aber erst *nachdem*
Hardware und Zaehlung schon gestartet sind. Bei ``Restart=always`` ergibt
das eine Schleife aus Starten, Display beschreiben und Abstuerzen.

Umsetzung
---------
Ein abstrakter Unix-Socket (Name beginnt mit einem Nullbyte). Der lebt im
Netzwerk-Namespace statt im Dateisystem - dadurch wirkt er auch ueber
``PrivateTmp=true`` der systemd-Unit hinweg, was eine Sperrdatei in /tmp
nicht taete. Und er wird vom Kernel automatisch freigegeben, wenn der
Prozess endet; eine verwaiste Sperre nach einem Absturz gibt es nicht.
"""

from __future__ import annotations

import logging
import socket

log = logging.getLogger("singleton")


class AlreadyRunning(RuntimeError):
    pass


class SingleInstance:
    def __init__(self, name: str = "addonunit") -> None:
        self.name = name
        self._sock: socket.socket | None = None

    def acquire(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        try:
            sock.bind("\0" + self.name)
        except OSError as exc:
            sock.close()
            raise AlreadyRunning(
                f"Es laeuft bereits eine Instanz von {self.name}."
            ) from exc
        self._sock = sock
        log.debug("Instanzsperre gesetzt: %s", self.name)

    def release(self) -> None:
        if self._sock is not None:
            self._sock.close()
            self._sock = None

    def __enter__(self) -> "SingleInstance":
        self.acquire()
        return self

    def __exit__(self, *exc) -> None:
        self.release()
