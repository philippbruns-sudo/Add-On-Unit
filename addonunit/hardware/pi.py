"""Ansteuerung der echten Peripherie am Raspberry Pi.

Die Importe von gpiozero und RPLCD stehen absichtlich in ``start()`` und nicht
am Modulkopf: so laesst sich dieses Modul auch auf einem Rechner ohne GPIO
importieren, und die Anwendung startet im Mock-Modus, ohne dass etwas fehlt.

Verdrahtung
-----------
Relaisboard (Waveshare 3-Kanal, low-aktiv), Kanaele auf BCM 26 / 20 / 21.

Kanal 1 wird als *Umschalter* betrieben, nicht als Ein/Aus:

    Relais stromlos -> NC geschlossen -> ROT leuchtet
    Relais angezogen -> NO geschlossen -> GRUEN leuchtet

Damit ist Rot der Ruhezustand: bei totem Pi, Stromausfall, Absturz oder
waehrend des Bootens steht die Ampel auf Rot, ohne dass Software mitwirken
muss. Das ist der einzige vertretbare Fehlerzustand einer Ampel.

Zusaetzlich in /boot/firmware/config.txt eintragen, damit die Pins schon im
Bootloader definiert sind und die Relais nicht kurz anziehen:

    gpio=20,21,26=op,dh
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path

from ..models import Signal
from .base import Hardware

log = logging.getLogger("hw.pi")

_THERMAL = Path("/sys/class/thermal/thermal_zone0/temp")


class PiHardware(Hardware):
    def __init__(
        self,
        relay_signal: int = 26,
        relay_gate: int = 20,
        relay_spare: int = 21,
        button_a: int = 5,
        button_b: int = 6,
        fan_pin: int = 12,
        lcd_address: int | None = None,
        lcd_port: int = 1,
        hold_seconds: float = 2.0,
        backlight_seconds: int = 60,
        both_window: float = 0.25,
        repeat_delay: float = 0.6,
        repeat_interval: float = 0.30,
        repeat_min_interval: float = 0.05,
    ) -> None:
        self.pins = dict(
            relay_signal=relay_signal,
            relay_gate=relay_gate,
            relay_spare=relay_spare,
            button_a=button_a,
            button_b=button_b,
            fan_pin=fan_pin,
        )
        self.lcd_address = lcd_address
        self.lcd_port = lcd_port
        self.hold_seconds = hold_seconds
        self.backlight_seconds = backlight_seconds
        self.both_window = both_window
        self.repeat_delay = repeat_delay
        self.repeat_interval = repeat_interval
        self.repeat_min_interval = repeat_min_interval

        self.signal = Signal.RED
        self.full_sign = False
        self.backlight = True
        self.fan = False
        self.lines = ["", "", "", ""]

        self._lcd = None
        self._relays: dict[str, object] = {}
        self._buttons: dict[str, object] = {}
        self._down: dict[str, bool] = {"a": False, "b": False}
        self._both_timer: threading.Timer | None = None
        self._both_fired = False
        self._single_timers: dict[str, threading.Timer] = {}
        self._repeat_stop: dict[str, threading.Event] = {}
        self._fan_dev = None
        self._backlight_timer: threading.Timer | None = None
        self._gate_timer: threading.Timer | None = None
        self._gate_lock = threading.Lock()

    # ------------------------------------------------------------------ #

    def start(self) -> None:
        from gpiozero import Button, OutputDevice

        # active_high=False: gpiozero .on() legt den Pin auf LOW, was das
        # low-aktive Relaisboard anziehen laesst. initial_value=False laesst
        # alle Relais stromlos - also Rot.
        for name in ("relay_signal", "relay_gate", "relay_spare"):
            self._relays[name] = OutputDevice(
                self.pins[name], active_high=False, initial_value=False
            )

        for label, pin in (("a", self.pins["button_a"]), ("b", self.pins["button_b"])):
            btn = Button(pin, pull_up=True, bounce_time=0.05)
            btn.when_pressed = self._make_pressed(label)
            btn.when_released = self._make_released(label)
            self._buttons[label] = btn

        if self.pins["fan_pin"] is not None:
            self._fan_dev = OutputDevice(self.pins["fan_pin"], initial_value=False)

        self._init_lcd()
        log.info("Pi-Hardware bereit: %s", self.pins)

    def _init_lcd(self) -> None:
        try:
            from RPLCD.i2c import CharLCD
        except ImportError:
            log.warning("RPLCD nicht installiert - Display bleibt dunkel")
            return
        try:
            self._lcd = CharLCD(
                i2c_expander="PCF8574",
                address=self.lcd_address or 0x27,
                port=self.lcd_port,
                cols=20,
                rows=4,
                auto_linebreaks=False,
            )
            self._lcd.clear()
        except Exception as exc:  # noqa: BLE001 - Bus-Fehler nicht fatal
            log.error("LCD nicht erreichbar (%s). Adresse mit "
                      "'i2cdetect -y 1' pruefen.", exc)
            self._lcd = None

    def stop(self) -> None:
        self._cancel_singles()
        for timer in (self._backlight_timer, self._gate_timer, self._both_timer):
            if timer:
                timer.cancel()
        # Relais stromlos schalten -> Ampel geht auf Rot.
        for dev in self._relays.values():
            try:
                dev.off()  # type: ignore[attr-defined]
                dev.close()  # type: ignore[attr-defined]
            except Exception:  # noqa: BLE001
                pass
        if self._fan_dev is not None:
            self._fan_dev.close()
        for btn in self._buttons.values():
            btn.close()  # type: ignore[attr-defined]
        # Displayinhalt und Beleuchtung bewusst NICHT zuruecksetzen: Die vom
        # Controller geschriebene Abschiedsmeldung soll lesbar bleiben.
        pass

    # ------------------------------------------------------------------ #

    def set_signal(self, signal: Signal) -> None:
        relay = self._relays.get("relay_signal")
        if relay is None:
            return
        if signal is Signal.GREEN:
            relay.on()   # type: ignore[attr-defined]  angezogen -> NO -> gruen
        else:
            relay.off()  # type: ignore[attr-defined]  stromlos -> NC -> rot
        if signal is not self.signal:
            log.info("Signal -> %s", signal.value.upper())
        self.signal = signal

    def set_full_sign(self, on: bool) -> None:
        relay = self._relays.get("relay_spare")
        if relay is not None:
            relay.on() if on else relay.off()  # type: ignore[attr-defined]
        self.full_sign = on

    # ------------------------------------------------------------------ #

    def pulse_gate(self, seconds: float = 1.0) -> None:
        """Torrelais fuer die angegebene Dauer anziehen.

        Laeuft in einem eigenen Thread, damit der Aufrufer nicht blockiert -
        waehrend des Impulses muessen Kameraereignisse weiter verarbeitet
        werden. Ein bereits laufender Impuls wird nicht verlaengert.
        """
        relay = self._relays.get("relay_gate")
        if relay is None:
            return
        with self._gate_lock:
            if self._gate_timer is not None and self._gate_timer.is_alive():
                log.debug("Torimpuls laeuft bereits")
                return
            relay.on()  # type: ignore[attr-defined]
            log.info("Torimpuls %.1f s", seconds)

            def release() -> None:
                try:
                    relay.off()  # type: ignore[attr-defined]
                except Exception:  # noqa: BLE001
                    log.exception("Torrelais liess sich nicht zuruecksetzen")

            self._gate_timer = threading.Timer(seconds, release)
            self._gate_timer.daemon = True
            self._gate_timer.start()

    # ------------------------------------------------------------------ #

    def write_display(self, lines: list[str]) -> None:
        self.lines = list(lines)
        if self._lcd is None:
            return
        try:
            for row in range(4):
                text = (lines[row] if row < len(lines) else "")[:20].ljust(20)
                self._lcd.cursor_pos = (row, 0)
                self._lcd.write_string(text)
        except Exception as exc:  # noqa: BLE001
            log.error("Schreibfehler am LCD: %s", exc)

    def test_relay(self, name: str, seconds: float = 1.0) -> bool:
        """Relais kurz anziehen und wieder loesen.

        Bei relay_signal bedeutet 'anziehen' Gruen - der Monteur sieht also,
        ob die Umschaltung richtig verdrahtet ist. Danach faellt es wieder auf
        den Ruhezustand Rot zurueck.
        """
        relay = self._relays.get(name)
        if relay is None:
            return False
        relay.on()  # type: ignore[attr-defined]
        log.info("Relaistest %s fuer %.1f s", name, seconds)

        def release() -> None:
            try:
                relay.off()  # type: ignore[attr-defined]
                if name == "relay_signal":
                    self.set_signal(self.signal)
            except Exception:  # noqa: BLE001
                log.exception("Relais nach Test nicht zurueckgesetzt")

        timer = threading.Timer(min(seconds, 5.0), release)
        timer.daemon = True
        timer.start()
        return True

    def set_backlight(self, on: bool) -> None:
        self.backlight = on
        if self._lcd is not None:
            try:
                self._lcd.backlight_enabled = on
            except Exception:  # noqa: BLE001
                pass

    def _touch_backlight(self) -> None:
        """Beleuchtung bei Bedienung an, danach automatisch aus."""
        self.set_backlight(True)
        self._cancel_singles()
        for timer in (self._backlight_timer, self._gate_timer, self._both_timer):
            if timer:
                timer.cancel()
        if self.backlight_seconds > 0:
            self._backlight_timer = threading.Timer(
                self.backlight_seconds, lambda: self.set_backlight(False)
            )
            self._backlight_timer.daemon = True
            self._backlight_timer.start()

    # ------------------------------------------------------------------ #

    def set_fan(self, on: bool) -> None:
        if self._fan_dev is not None:
            self._fan_dev.on() if on else self._fan_dev.off()
        self.fan = on

    def cpu_temperature(self) -> float | None:
        try:
            return int(_THERMAL.read_text().strip()) / 1000.0
        except Exception:  # noqa: BLE001
            return None

    # ------------------------------------------------------------------ #

    def _make_pressed(self, label: str):
        def handler() -> None:
            self._down[label] = True
            self._touch_backlight()

            if all(self._down.values()):
                # Beide unten: eventuell schon angelaufene Einzelaktionen
                # zuruecknehmen und auf die Haltezeit fuer das Menue warten.
                self._cancel_singles()
                self._both_fired = False
                self._both_timer = threading.Timer(self.hold_seconds,
                                                   self._fire_both)
                self._both_timer.daemon = True
                self._both_timer.start()
                return

            # Einzeldruck erst nach kurzer Wartezeit melden. Wer das Menue
            # oeffnen will, drueckt beide Taster nie exakt gleichzeitig -
            # ohne dieses Fenster wuerde der zuerst getroffene Taster den
            # Bestand verstellen, bevor das Menue aufgeht.
            timer = threading.Timer(self.both_window, self._start_single, (label,))
            timer.daemon = True
            self._single_timers[label] = timer
            timer.start()
        return handler

    def _make_released(self, label: str):
        def handler() -> None:
            self._down[label] = False
            self._cancel_single(label)
            if self._both_timer is not None:
                self._both_timer.cancel()
                self._both_timer = None
            if self._both_fired and not any(self._down.values()):
                self._both_fired = False
        return handler

    # ------------------------------------------------------------------ #

    def _start_single(self, label: str) -> None:
        """Erster Druck melden, danach beschleunigter Dauerlauf."""
        if not self._down[label] or self._both_fired:
            return
        self._fire_button(label, "press")

        stop = threading.Event()
        self._repeat_stop[label] = stop
        worker = threading.Thread(target=self._repeat, args=(label, stop),
                                  daemon=True, name=f"repeat-{label}")
        worker.start()

    def _repeat(self, label: str, stop: threading.Event) -> None:
        """Wiederholt, solange der Taster unten ist - mit wachsendem Tempo.

        Ohne Beschleunigung dauert das Einstellen grosser Werte ewig; ohne
        Startverzoegerung waere jeder normale Druck sofort ein Dauerlauf.
        """
        if stop.wait(self.repeat_delay):
            return
        interval = self.repeat_interval
        while self._down[label] and not self._both_fired:
            self._fire_button(label, "press")
            if stop.wait(interval):
                return
            interval = max(self.repeat_min_interval, interval * 0.82)

    def _cancel_single(self, label: str) -> None:
        timer = self._single_timers.pop(label, None)
        if timer is not None:
            timer.cancel()
        stop = self._repeat_stop.pop(label, None)
        if stop is not None:
            stop.set()

    def _cancel_singles(self) -> None:
        for label in list(self._down):
            self._cancel_single(label)

    def _fire_both(self) -> None:
        if not all(self._down.values()):
            return
        self._both_fired = True
        self._both_timer = None
        self._cancel_singles()
        self._touch_backlight()
        self._fire_button("both", "hold")
