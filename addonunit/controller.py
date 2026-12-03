"""Zusammenschaltung aller Bausteine.

Der Controller haelt den Zustand und ist der einzige Ort, an dem er veraendert
wird. Alle Zugriffe laufen ueber ein Lock, weil drei Threads beteiligt sind:
MQTT-Empfang, der Sekundentakt und die Web-Oberflaeche.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta
from typing import Any

from . import display
from . import __build__, __revision__, __version__
from .hardware.base import Hardware
from .cameras import CameraRegistry
from .gate import GateController
from .lights import TrafficLight
from .models import Decision, Mode, PlateEvent, Signal, utcnow
from .occupancy import Occupancy
from .settings import SettingsStore
from .store import Store

log = logging.getLogger("controller")

# Bedienkonzept am Geraet
# -----------------------
#   + / -                 Fahrzeugbestand direkt korrigieren (haeufigster Fall)
#   halten                laeuft beschleunigt weiter
#   + und - 2 s zusammen  Menue: Anzahl Stellplaetze
#
# Der Bestand wird bewusst OHNE Menue geaendert: Das ist die Handlung, die im
# Betrieb staendig vorkommt, waehrend die Stellplatzanzahl einmal bei der
# Inbetriebnahme gesetzt wird. Ein Menue davorzuschalten haette die haeufige
# Aufgabe hinter der seltenen versteckt.


class Controller:
    def __init__(
        self,
        config: dict[str, Any],
        hardware: Hardware,
        store: Store,
    ) -> None:
        self.hardware = hardware
        self.store = store
        self._lock = threading.RLock()

        # Vor Ort gesetzte Einstellungen ueber die Dateivorgaben legen,
        # bevor irgendetwas daraus gelesen wird.
        self.settings = SettingsStore(store, config)
        self.cameras = CameraRegistry(store)
        self.config = config

        site = config["site"]
        counting = config["counting"]
        lights = config["lights"]

        self.site_name = site["name"]
        self.occupancy = Occupancy(
            capacity=int(site["capacity"]),
            debounce_seconds=int(counting["debounce_seconds"]),
            max_stay_hours=int(counting["max_stay_hours"]),
        )
        self.light = TrafficLight(
            red_below_free=int(lights["red_below_free"]),
            release_at_free=int(lights["release_at_free"]),
        )
        self.show_full_sign = bool(lights.get("full_sign", True))

        modules = config.get("modules", {})
        self.entry_control = bool(modules.get("entry_control", True))
        self.gate_control = bool(modules.get("gate_control", True))

        gate_cfg = config.get("gate", {})
        self.gate = GateController(
            store=store,
            pulse=hardware.pulse_gate,
            pulse_seconds=float(gate_cfg.get("pulse_seconds", 1.0)),
            cooldown_seconds=float(gate_cfg.get("cooldown_seconds", 10.0)),
            open_on=str(gate_cfg.get("open_on", "both")),
            enabled=bool(gate_cfg.get("enabled", True))
                    and bool(modules.get("gate_control", True)),
            open_for_all=bool(gate_cfg.get("open_for_all", False)),
        )
        self.gate_message_seconds = float(gate_cfg.get("message_seconds", 5.0))
        self._gate_message_until = 0.0
        self._gate_message_plate = ""

        self.setup_mode = False
        self.setup_capacity = 0
        self._setup_touched = 0.0
        hw_cfg = config.get("hardware", {})
        self.setup_exit_seconds = float(hw_cfg.get("setup_exit_seconds", 5.0))
        self.last_decision: Decision | None = None
        self.started_at = utcnow()
        self.source = None            # wird von main gesetzt
        self.hardware_fallback = ""   # Grund, falls auf Mock zurueckgefallen

        self._fan_on = False
        self._dirty = False   # Tasteraenderung wartet auf Speicherung
        self._stop = threading.Event()
        self._ticker: threading.Thread | None = None
        self._last_purge = 0.0
        self._last_save = 0.0
        # Aufraeumen laufend, nicht nur beim Start: ein Seriengeraet laeuft
        # Monate durch und wuerde sonst nie etwas loeschen.
        self._last_cleanup = 0.0
        self.cleanup_interval = float(
            config.get("storage", {}).get("cleanup_interval_seconds", 900))

        hardware.on_button(self.handle_button)

    # ------------------------------------------------------------------ #
    # Lebenszyklus
    # ------------------------------------------------------------------ #

    def start(self) -> None:
        self._restore()
        self.hardware.write_display(display.render_boot())
        self._apply_outputs()
        self._ticker = threading.Thread(target=self._tick_loop, daemon=True,
                                        name="ticker")
        self._ticker.start()
        log.info("Controller gestartet: %s Plaetze, Belegung %s",
                 self.occupancy.capacity, self.occupancy.occupancy)

    def stop(self) -> None:
        self._stop.set()
        if self._ticker:
            self._ticker.join(timeout=3)
        self._persist()
        # Meldung stehen lassen, damit ein gestopptes Geraet nicht wie ein
        # stromloses aussieht.
        try:
            self.hardware.write_display(display.render_stopped(self.site_name))
        except Exception:  # noqa: BLE001
            pass
        self.hardware.stop()

    def _restore(self) -> None:
        saved = self.store.load_state("occupancy")
        if saved:
            try:
                self.occupancy.restore(saved)
                # Kapazitaet immer aus der Config, nicht aus dem Snapshot -
                # sonst laesst sie sich nicht mehr aendern.
                self.occupancy.capacity = int(self.config["site"]["capacity"])
                log.info("Zustand wiederhergestellt: %s Fahrzeuge",
                         self.occupancy.occupancy)
            except Exception:  # noqa: BLE001
                log.exception("Gespeicherter Zustand unlesbar, starte bei 0")
        thresholds = self.store.load_state("thresholds")
        if thresholds:
            try:
                self.light.red_below_free = int(thresholds["red_below_free"])
                self.light.release_at_free = int(thresholds["release_at_free"])
            except (KeyError, TypeError, ValueError):
                log.warning("Gespeicherte Schwellwerte unbrauchbar, nutze Config")
        mode = self.store.load_state("mode")
        if mode in {m.value for m in Mode}:
            self.light.mode = Mode(mode)

    def _cleanup_storage(self) -> None:
        """Laufendes Aufraeumen der Datenbank.

        Lief vorher nur beim Programmstart. Ein Seriengeraet startet
        monatelang nicht neu - entsprechend wurde nie etwas geloescht, bis
        die Datei zu gross und die Karte verschlissen war. Jede der Funktionen
        prueft selbst, ob es etwas zu tun gibt, und schreibt nur dann.
        """
        cfg = self.config.get("storage", {})
        try:
            if cfg.get("clear_plate_after_exit", True):
                cleared = self.store.anonymise_departed()
                if cleared:
                    log.info("%d Kennzeichen nach Ausfahrt geloescht", cleared)

            hours = float(cfg.get("retention_hours", 48))
            anonymised = self.store.purge_personal_data(retention_hours=hours)
            if anonymised:
                log.info("%d Kennzeichen nach %g Stunden geloescht",
                         anonymised, hours)

            trimmed = self.store.trim_events(int(cfg.get("max_events", 2000)))
            trimmed += self.store.trim_gate_log(
                int(cfg.get("max_gate_log", 1000)))
            if trimmed:
                log.info("%d alte Protokollzeilen entfernt", trimmed)

            if self.source is not None:
                rotate = getattr(self.source, "rotate_raw_log", None)
                if callable(rotate):
                    rotate()
        except Exception:  # noqa: BLE001
            log.exception("Aufraeumen der Datenbank fehlgeschlagen")

    def _persist(self) -> None:
        with self._lock:
            self.store.save_state("occupancy", self.occupancy.snapshot())
            self.store.save_state("mode", self.light.mode.value)
            self.store.save_state("thresholds", {
                "red_below_free": self.light.red_below_free,
                "release_at_free": self.light.release_at_free,
            })

    # ------------------------------------------------------------------ #
    # Ereignisse
    # ------------------------------------------------------------------ #

    def handle_event(self, event: PlateEvent) -> Decision:
        if not self.entry_control:
            # Reine Toranlage: nicht zaehlen, nur die Whitelist pruefen.
            decision = Decision(False, "duplicate", 0)
            if self.gate_control:
                self._note_gate(self.gate.handle_event(event))
            with self._lock:
                self._apply_outputs()
            return decision

        with self._lock:
            decision = self.occupancy.apply(event)
            self.last_decision = decision
            self.store.record(event, decision)
            if decision.accepted:
                log.info("%s %s -> Belegung %s/%s", decision.label, event.plate,
                         self.occupancy.occupancy, self.occupancy.capacity)
            else:
                log.debug("%s %s", decision.label, event.plate)
            self._apply_outputs()

        # Torpruefung bewusst ausserhalb des Locks: der Impuls laeuft in einem
        # eigenen Thread, aber die Whitelist-Abfrage geht an die Datenbank und
        # soll die Zaehlung nicht aufhalten.
        if self.gate_control:
            self._note_gate(self.gate.handle_event(event))
        return decision

    # ------------------------------------------------------------------ #
    # Taster
    # ------------------------------------------------------------------ #

    def _note_gate(self, decision) -> None:
        """Eine erfolgte Toroeffnung auf dem Display melden."""
        if decision is None or not decision.opened:
            return
        with self._lock:
            self._gate_message_until = time.monotonic() + self.gate_message_seconds
            self._gate_message_plate = decision.plate or ""
            self._apply_outputs()

    def handle_button(self, button: str, event: str) -> None:
        """button: 'a' (+) | 'b' (-) | 'both'   event: 'press' | 'hold'"""
        with self._lock:
            self._setup_touched = time.monotonic()

            if button == "both" and event == "hold":
                if self.setup_mode:
                    self._leave_setup(save=True)
                else:
                    self._enter_setup()
                self._apply_outputs()
                return

            delta = 1 if button == "a" else -1 if button == "b" else 0
            if delta == 0:
                return

            if self.setup_mode:
                self.setup_capacity = max(1, min(self.setup_capacity + delta, 9999))
            elif self.entry_control:
                # Kein Menue noetig: der Bestand ist die haeufigste Korrektur.
                self.occupancy.adjust(delta)
                self._dirty = True
            self._apply_outputs()

    def _enter_setup(self) -> None:
        self.setup_mode = True
        self.setup_capacity = self.occupancy.capacity
        log.info("Einrichtmodus geoeffnet, Stellplaetze %s", self.setup_capacity)

    def _leave_setup(self, save: bool) -> None:
        self.setup_mode = False
        if not save:
            log.info("Einrichtmodus ohne Uebernahme verlassen")
            return
        if self.setup_capacity == self.occupancy.capacity:
            log.info("Einrichtmodus geschlossen, Stellplaetze unveraendert")
            return
        self.occupancy.capacity = self.setup_capacity
        # self.config nicht selbst setzen - das macht settings.update().
        self.settings.update({"site": {"capacity": self.setup_capacity}})
        self._persist()
        log.info("Stellplaetze auf %s gesetzt", self.setup_capacity)

    # ------------------------------------------------------------------ #
    # Von der Web-Oberflaeche
    # ------------------------------------------------------------------ #

    def set_occupancy(self, value: int) -> None:
        with self._lock:
            self.occupancy.set_occupancy(value)
            self._persist()
            self._apply_outputs()
            log.info("Belegung ueber Weboberflaeche auf %s gesetzt",
                     self.occupancy.occupancy)

    def set_mode(self, mode: Mode) -> None:
        with self._lock:
            self.light.set_mode(mode, self.occupancy.free)
            self._persist()
            self._apply_outputs()
            log.info("Betriebsart -> %s", mode.value)

    def set_thresholds(self, red_below_free: int, release_at_free: int) -> None:
        with self._lock:
            if release_at_free < red_below_free:
                raise ValueError(
                    "Freigabeschwelle muss mindestens so gross sein wie die "
                    "Sperrschwelle")
            self.light.red_below_free = int(red_below_free)
            self.light.release_at_free = int(release_at_free)
            self.settings.update({"lights": {
                "red_below_free": int(red_below_free),
                "release_at_free": int(release_at_free),
            }})
            self._persist()
            self._apply_outputs()
            log.info("Schwellwerte: rot unter %s frei, gruen ab %s frei",
                     red_below_free, release_at_free)

    def set_gate_settings(self, **fields) -> None:
        with self._lock:
            if "enabled" in fields:
                self.gate.enabled = bool(fields["enabled"])
            if "pulse_seconds" in fields:
                self.gate.pulse_seconds = max(0.1, min(
                    float(fields["pulse_seconds"]), 10.0))
            if "cooldown_seconds" in fields:
                self.gate.cooldown_seconds = max(0.0, float(
                    fields["cooldown_seconds"]))
            if "open_on" in fields and fields["open_on"] in {"in", "out", "both"}:
                self.gate.open_on = fields["open_on"]
            if "open_for_all" in fields:
                self.gate.open_for_all = bool(fields["open_for_all"])
            self.settings.update({"gate": {
                "enabled": self.gate.enabled,
                "pulse_seconds": self.gate.pulse_seconds,
                "cooldown_seconds": self.gate.cooldown_seconds,
                "open_on": self.gate.open_on,
                "open_for_all": self.gate.open_for_all,
            }})
            self._persist()

    def reset(self, scope: str) -> dict:
        """Daten loeschen und den laufenden Zustand nachziehen.

        Ohne das Nachziehen zeigte die Anlage nach dem Zuruecksetzen weiter die
        alten Zahlen, bis jemand neu startet - und schriebe sie beim naechsten
        Speichern wieder in die Datenbank zurueck.
        """
        with self._lock:
            removed = self.store.reset(scope)

            if scope in {"state", "factory"}:
                self.occupancy.set_occupancy(0)
                self.light.set_mode(Mode.AUTO, self.occupancy.free)
                self.occupancy.stat_duplicates = 0
                self.occupancy.stat_phantom_exits = 0
                self.occupancy.stat_expired = 0

            if scope == "factory":
                self.settings._overrides = self.store.load_state(
                    "settings_overrides") or {}
                self.occupancy.capacity = int(self.config["site"]["capacity"])
                self.gate.open_count = 0
                self.gate.reject_count = 0
                self.gate.last_decision = None

            self.cameras.invalidate()
            self.cameras.unassigned_events = 0
            self._persist()
            self._apply_outputs()
            log.warning("Zuruecksetzen '%s': %s", scope, removed)
            return removed

    def apply_settings(self, patch: dict) -> dict:
        """Aenderungen aus der Oberflaeche uebernehmen und sofort wirksam machen,
        soweit das ohne Neustart geht."""
        with self._lock:
            result = self.settings.update(patch)
            cfg = self.config

            self.site_name = cfg["site"]["name"]
            self.occupancy.capacity = max(1, int(cfg["site"]["capacity"]))
            self.occupancy.debounce = timedelta(
                seconds=int(cfg["counting"]["debounce_seconds"]))
            self.occupancy.max_stay = timedelta(
                hours=int(cfg["counting"]["max_stay_hours"]))

            red = int(cfg["lights"]["red_below_free"])
            release = max(int(cfg["lights"]["release_at_free"]), red)
            self.light.red_below_free = red
            self.light.release_at_free = release
            self.show_full_sign = bool(cfg["lights"].get("full_sign", True))

            self.entry_control = bool(cfg["modules"]["entry_control"])
            self.gate_control = bool(cfg["modules"]["gate_control"])
            self.gate.enabled = bool(cfg["gate"]["enabled"]) and self.gate_control
            self.gate.pulse_seconds = max(0.1, min(
                float(cfg["gate"]["pulse_seconds"]), 10.0))
            self.gate.cooldown_seconds = max(0.0, float(
                cfg["gate"]["cooldown_seconds"]))
            if cfg["gate"]["open_on"] in {"in", "out", "both"}:
                self.gate.open_on = cfg["gate"]["open_on"]
            self.gate.open_for_all = bool(cfg["gate"].get("open_for_all", False))
            self.gate_message_seconds = float(
                cfg["gate"].get("message_seconds", 5.0))

            self._persist()
            self._apply_outputs()
            return result

    def set_capacity(self, value: int) -> None:
        with self._lock:
            self.occupancy.capacity = max(1, int(value))
            # Ueber die Einstellungen, nicht direkt in self.config: nur so
            # ueberlebt der Wert einen Neustart. _restore() holt die
            # Kapazitaet bewusst aus der Konfiguration und nicht aus dem
            # Zustandsabbild - sonst liesse sie sich nie mehr aendern.
            self.settings.update({"site": {"capacity": self.occupancy.capacity}})
            self._persist()
            self._apply_outputs()

    # ------------------------------------------------------------------ #
    # Ausgaben
    # ------------------------------------------------------------------ #

    def _apply_outputs(self) -> None:
        free = self.occupancy.free
        if self.entry_control:
            signal = self.light.update(free)
            self.hardware.set_signal(signal)
            if self.show_full_sign:
                self.hardware.set_full_sign(signal is Signal.RED)
        else:
            signal = self.light.signal

        # Ein Schreibfehler geht allem voran: ohne Speicher ist jede
        # Belegungsanzeige nur noch bis zum naechsten Neustart gueltig. Nur
        # der Einrichtmodus darf nicht verdraengt werden, sonst laesst sich
        # die Stellplatzanzahl nicht mehr einstellen.
        if not self.setup_mode and self.store.write_error:
            self.hardware.write_display(display.render_write_error(
                self.occupancy.occupancy, self.occupancy.capacity))
            return

        # Tormeldung geht allem voran - ausser dem Einrichtmodus: Wer gerade
        # die Stellplatzanzahl einstellt, soll nicht herausgeworfen werden.
        if not self.setup_mode and \
                time.monotonic() < self._gate_message_until:
            self.hardware.write_display(
                display.render_gate_opening(self._gate_message_plate))
            return

        if not self.entry_control:
            # Reine Toranlage: Display zeigt den Torstatus statt der Belegung.
            self.hardware.write_display(display.render_gate_only(
                site=self.site_name,
                opens=self.gate.open_count,
                last=self.gate.last_decision,
                enabled=self.gate.enabled,
            ))
            return

        if self.setup_mode:
            lines = display.render_setup(self.setup_capacity)
        else:
            lines = display.render_status(
                site=self.site_name,
                occupancy=self.occupancy.occupancy,
                capacity=self.occupancy.capacity,
                free=free,
                signal=signal,
                mode=self.light.mode,
                online=self._source_online(),
                simulated=self.simulated,
            )
        self.hardware.write_display(lines)

    @property
    def simulated(self) -> bool:
        """Laeuft der Simulator? Dann sind alle Zahlen erfunden - das muss
        ueberall sichtbar sein, wo jemand hinschaut."""
        status = self.source.status() if self.source else {}
        return status.get("type") == "simulator"

    def _source_online(self) -> bool:
        status = self.source.status() if self.source else {}
        return bool(status.get("connected", True))

    # ------------------------------------------------------------------ #
    # Sekundentakt
    # ------------------------------------------------------------------ #

    def _tick_loop(self) -> None:
        purge_interval = float(self.config["counting"]["purge_interval_seconds"])
        while not self._stop.wait(1.0):
            try:
                now = time.monotonic()

                if self.setup_mode and \
                        now - self._setup_touched > self.setup_exit_seconds:
                    with self._lock:
                        self._leave_setup(save=True)

                if now - self._last_purge > purge_interval:
                    self._last_purge = now
                    with self._lock:
                        stale = self.occupancy.purge()
                    if stale:
                        log.info("%d ueberfaellige Kennzeichen entfernt", len(stale))

                # Beim Halten der Taster kommen viele Aenderungen schnell
                # hintereinander. Nicht jede einzeln in die Datenbank
                # schreiben - das waere unnoetiger Schreibverschleiss auf der
                # SD-Karte. Stattdessen kurz nach der letzten Aenderung.
                #
                # Kein zeitgesteuertes Schreiben daneben: ein Intervall ohne
                # Aenderungspruefung hat auf einem Kundengeraet die Karte in
                # einem Monat verschlissen. _persist() prueft selbst, ob sich
                # etwas geaendert hat, und schreibt nur dann.
                if self._dirty and now - self._setup_touched > 1.5:
                    self._dirty = False
                    self._persist()

                if now - self._last_cleanup > self.cleanup_interval:
                    self._last_cleanup = now
                    self._cleanup_storage()

                self._update_fan()
                with self._lock:
                    self._apply_outputs()
            except Exception:  # noqa: BLE001
                log.exception("Fehler im Sekundentakt")

    def _update_fan(self) -> None:
        hw = self.config["hardware"]
        temp = self.hardware.cpu_temperature()
        if temp is None:
            return
        if not self._fan_on and temp >= float(hw.get("fan_on_celsius", 60.0)):
            self._fan_on = True
            self.hardware.set_fan(True)
        elif self._fan_on and temp <= float(hw.get("fan_off_celsius", 52.0)):
            self._fan_on = False
            self.hardware.set_fan(False)

    # ------------------------------------------------------------------ #

    def state(self) -> dict[str, Any]:
        with self._lock:
            temp = self.hardware.cpu_temperature()
            return {
                "site": self.site_name,
                "occupancy": self.occupancy.occupancy,
                "capacity": self.occupancy.capacity,
                "free": self.occupancy.free,
                "known": self.occupancy.known,
                "unknown": self.occupancy.unknown,
                "signal": self.light.signal.value,
                "mode": self.light.mode.value,
                "setup_mode": self.setup_mode,
                "setup_capacity": self.setup_capacity,
                "display": list(getattr(self.hardware, "lines", [])),
                "full_sign": getattr(self.hardware, "full_sign", False),
                "fan": self._fan_on,
                "cpu_temp": temp,
                "uptime_seconds": int((utcnow() - self.started_at).total_seconds()),
                "server_time": datetime.now().strftime("%H:%M:%S"),
                "today": self.store.today(),
                "stats": {
                    "duplicates": self.occupancy.stat_duplicates,
                    "phantom_exits": self.occupancy.stat_phantom_exits,
                    "expired": self.occupancy.stat_expired,
                },
                "source": self.source.status() if self.source else {},
                "thresholds": {
                    "red_below_free": self.light.red_below_free,
                    "release_at_free": self.light.release_at_free,
                },
                "gate": self.gate.status(),
                "storage": self.store.storage_health(),
                "cameras": self.cameras.summary(),
                "modules": {
                    "entry_control": self.entry_control,
                    "gate_control": self.gate_control,
                },
                "device": dict(self.config.get("device", {})),
                "version": __version__,
                "build": __build__,
                "revision": __revision__,
                "restart_required": sorted(self.settings.pending_restart),
                "hardware_fallback": self.hardware_fallback,
                "simulated": self.simulated,
                "gate_pulse": getattr(self.hardware, "gate_pulse", False),
            }
