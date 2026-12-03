"""Tests der Kernlogik. Ausfuehren mit:  python3 -m unittest discover tests"""

from __future__ import annotations

import os
import re
import shutil
import sys
import unittest
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from addonunit.lights import TrafficLight            # noqa: E402
from addonunit.models import Direction, Mode, PlateEvent, Signal, normalise_plate, utcnow  # noqa: E402
from addonunit.occupancy import Occupancy            # noqa: E402


def ev(plate, direction, offset_s=0):
    return PlateEvent(plate=plate, direction=direction,
                      ts=utcnow() + timedelta(seconds=offset_s))


class TestPlateNormalisation(unittest.TestCase):
    def test_formats_collapse_to_one_key(self):
        for variant in ["MZ-AB 123", "mz ab123", "MZAB123", " MZ-AB-123 "]:
            self.assertEqual(normalise_plate(variant), "MZAB123")

    def test_same_car_in_and_out_matches(self):
        occ = Occupancy(capacity=10)
        occ.apply(ev("MZ-AB 123", Direction.IN))
        self.assertEqual(occ.occupancy, 1)
        # Ausfahrt in anderer Schreibweise muss dasselbe Fahrzeug treffen
        occ.apply(ev("mzab123", Direction.OUT, 60))
        self.assertEqual(occ.occupancy, 0)


class TestOccupancy(unittest.TestCase):
    def setUp(self):
        self.occ = Occupancy(capacity=10, debounce_seconds=30, max_stay_hours=24)

    def test_entry_and_exit(self):
        self.assertTrue(self.occ.apply(ev("AA1", Direction.IN)).accepted)
        self.assertEqual(self.occ.occupancy, 1)
        self.assertEqual(self.occ.free, 9)
        self.assertTrue(self.occ.apply(ev("AA1", Direction.OUT, 60)).accepted)
        self.assertEqual(self.occ.occupancy, 0)

    def test_duplicate_read_is_ignored(self):
        self.occ.apply(ev("AA1", Direction.IN))
        d = self.occ.apply(ev("AA1", Direction.IN, 2))
        self.assertFalse(d.accepted)
        self.assertEqual(d.reason, "duplicate")
        self.assertEqual(self.occ.occupancy, 1)

    def test_second_entry_after_debounce_does_not_double_count(self):
        """Verpasste Ausfahrt, dann erneute Einfahrt: Bestand bleibt 1."""
        self.occ.apply(ev("AA1", Direction.IN))
        d = self.occ.apply(ev("AA1", Direction.IN, 3600))
        self.assertFalse(d.accepted)
        self.assertEqual(d.reason, "already_inside")
        self.assertEqual(self.occ.occupancy, 1)

    def test_exit_without_entry_never_goes_negative(self):
        d = self.occ.apply(ev("ZZ9", Direction.OUT))
        self.assertFalse(d.accepted)
        self.assertEqual(d.reason, "phantom_exit")
        self.assertEqual(self.occ.occupancy, 0)
        self.assertEqual(self.occ.stat_phantom_exits, 1)

    def test_manual_value_drains_via_unknown(self):
        """Altbestand bei Inbetriebnahme faehrt korrekt aus."""
        self.occ.set_occupancy(5)
        self.assertEqual(self.occ.occupancy, 5)
        self.occ.apply(ev("XX1", Direction.OUT))     # nie eingefahren
        self.assertEqual(self.occ.occupancy, 4)
        self.occ.apply(ev("XX2", Direction.OUT, 60))
        self.assertEqual(self.occ.occupancy, 3)

    def test_manual_value_is_clamped(self):
        self.occ.set_occupancy(999)
        self.assertEqual(self.occ.occupancy, 10)
        self.occ.set_occupancy(-5)
        self.assertEqual(self.occ.occupancy, 0)

    def test_purge_removes_long_stayers(self):
        old = utcnow() - timedelta(hours=30)
        self.occ.apply(PlateEvent(plate="OLD1", direction=Direction.IN, ts=old))
        self.occ.apply(ev("NEW1", Direction.IN))
        self.assertEqual(self.occ.occupancy, 2)
        stale = self.occ.purge()
        self.assertEqual(stale, ["OLD1"])
        self.assertEqual(self.occ.occupancy, 1)

    def test_snapshot_roundtrip(self):
        self.occ.apply(ev("AA1", Direction.IN))
        self.occ.set_occupancy(4)
        self.occ.apply(ev("BB2", Direction.IN, 60))
        restored = Occupancy(capacity=10)
        restored.restore(self.occ.snapshot())
        self.assertEqual(restored.occupancy, self.occ.occupancy)
        self.assertEqual(restored.known, self.occ.known)

    def test_drift_over_a_busy_day(self):
        """1000 Ein- und Ausfahrten mit 20 % Doppellesungen: kein Drift."""
        plates = [f"P{i:03d}" for i in range(60)]
        inside: list[str] = []
        t = 0
        for i in range(1000):
            t += 120
            if not inside or i % 2 == 0:
                free = [p for p in plates if p not in inside]
                if not free:
                    continue
                plate, direction = free[0], Direction.IN
                inside.append(plate)
            else:
                plate, direction = inside.pop(0), Direction.OUT
            self.occ.capacity = 100
            self.occ.apply(ev(plate, direction, t))
            if i % 5 == 0:  # Doppellesung
                self.occ.apply(ev(plate, direction, t + 1))
        self.assertEqual(self.occ.occupancy, len(inside))


class TestTrafficLight(unittest.TestCase):
    def test_hysteresis_prevents_flicker(self):
        light = TrafficLight(red_below_free=1, release_at_free=3)
        self.assertEqual(light.update(10), Signal.GREEN)
        self.assertEqual(light.update(0), Signal.RED)
        # Ein Platz frei reicht noch nicht zum Umschalten
        self.assertEqual(light.update(1), Signal.RED)
        self.assertEqual(light.update(2), Signal.RED)
        self.assertEqual(light.update(3), Signal.GREEN)

    def test_starts_red(self):
        self.assertEqual(TrafficLight().signal, Signal.RED)

    def test_forced_modes(self):
        light = TrafficLight()
        light.set_mode(Mode.FORCE_RED, free=50)
        self.assertEqual(light.update(50), Signal.RED)
        light.set_mode(Mode.FORCE_GREEN, free=0)
        self.assertEqual(light.update(0), Signal.GREEN)
        light.set_mode(Mode.AUTO, free=0)
        self.assertEqual(light.update(0), Signal.RED)

    def test_invalid_thresholds_rejected(self):
        with self.assertRaises(ValueError):
            TrafficLight(red_below_free=5, release_at_free=2)


class TestDisplay(unittest.TestCase):
    def test_lines_fit_20x4(self):
        from addonunit import display
        for lines in (
            display.render_status("Parkhaus Mitte", 42, 120, 78,
                                  Signal.GREEN, Mode.AUTO),
            display.render_setup(999),
            display.render_boot(),
        ):
            self.assertEqual(len(lines), 4)
            for line in lines:
                self.assertEqual(len(line), 20, repr(line))

    def test_nothing_is_silently_truncated(self):
        """_fit schneidet stumm ab - hier pruefen wir, dass die festen
        Hinweistexte auch wirklich vollstaendig hineinpassen."""
        from addonunit import display
        for line in display.render_setup(10):
            self.assertLessEqual(len(line.rstrip()), 20)
        self.assertIn("warten", display.render_setup(10)[3])

    def test_ascii_only(self):
        """HD44780 hat keine verlaesslichen Umlaute."""
        from addonunit import display
        for line in display.render_status("Parkhaus", 5, 10, 5,
                                          Signal.RED, Mode.FORCE_RED):
            line.encode("ascii")


if __name__ == "__main__":
    unittest.main(verbosity=2)


class TestMqttParsing(unittest.TestCase):
    """Der Parser laesst sich ohne Broker und ohne paho-mqtt pruefen,
    weil paho erst in start() importiert wird."""

    def _source(self, **overrides):
        from addonunit.config import DEFAULTS
        from addonunit.sources.mqtt import MqttSource
        cfg = dict(DEFAULTS["mqtt"])
        # Hier wird das allgemeine Parsen geprueft, nicht die Arvoo-Vorgabe:
        # deshalb die schlichten Pfade, passend zu den Nutzlasten unten.
        cfg.update(plate_path="plate", direction_path="direction",
                   mac_path="mac", confidence_path="confidence")
        cfg.update(overrides)
        return MqttSource(cfg, {"log_raw": False}, lambda e: None)

    def test_nested_paths(self):
        src = self._source(
            plate_path="results.0.plate",
            direction_path="results.0.direction",
            confidence_path="results.0.confidence",
            camera_path="camera",
            timestamp_path="timestamp",
        )
        payload = {
            "camera": "einfahrt-nord",
            "timestamp": "2026-07-29T10:15:00Z",
            "results": [{"plate": "MZ-AB 123", "direction": "approaching",
                         "confidence": 0.94}],
        }
        event = src.parse(payload)
        self.assertIsNotNone(event)
        self.assertEqual(event.plate, "MZAB123")
        self.assertEqual(event.direction, Direction.IN)
        self.assertEqual(event.camera, "einfahrt-nord")
        self.assertAlmostEqual(event.confidence, 0.94)

    def test_unknown_direction_is_rejected_not_guessed(self):
        src = self._source()
        self.assertIsNone(src.parse({"plate": "AA1", "direction": "seitwaerts"}))

    def test_missing_plate_is_rejected(self):
        src = self._source()
        self.assertIsNone(src.parse({"direction": "in"}))

    def test_epoch_milliseconds(self):
        src = self._source()
        event = src.parse({"plate": "AA1", "direction": "in",
                           "timestamp": 1785318702491})
        self.assertEqual(event.ts.year, 2026)

    def test_missing_timestamp_falls_back_to_now(self):
        src = self._source()
        event = src.parse({"plate": "AA1", "direction": "in"})
        self.assertLess(abs((utcnow() - event.ts).total_seconds()), 5)


class TestGate(unittest.TestCase):
    def setUp(self):
        import tempfile
        from addonunit.gate import GateController
        from addonunit.store import Store
        self.tmp = tempfile.mkdtemp()
        self.store = Store(self.tmp + "/t.db")
        self.pulses = []
        self.gate = GateController(
            store=self.store, pulse=self.pulses.append,
            pulse_seconds=1.0, cooldown_seconds=30.0)

    def tearDown(self):
        self.store.close()

    def test_whitelisted_plate_opens(self):
        self.store.add_whitelist("MZ-AB 123", label="Hausmeister")
        d = self.gate.handle_event(ev("MZAB123", Direction.IN))
        self.assertTrue(d.opened)
        self.assertEqual(len(self.pulses), 1)

    def test_writing_style_does_not_matter(self):
        """Eintrag mit Bindestrich, Kamera liefert ohne - muss trotzdem greifen."""
        self.store.add_whitelist("MZ-AB 123")
        self.assertTrue(self.gate.handle_event(ev("mzab123", Direction.IN)).opened)

    def test_unknown_plate_stays_shut(self):
        d = self.gate.handle_event(ev("XX-YY 1", Direction.IN))
        self.assertFalse(d.opened)
        self.assertEqual(d.reason, "nicht eingetragen")
        self.assertEqual(self.pulses, [])

    def test_deactivated_entry_stays_shut(self):
        self.store.add_whitelist("AA1", active=False)
        d = self.gate.handle_event(ev("AA1", Direction.IN))
        self.assertFalse(d.opened)
        self.assertEqual(d.reason, "deaktiviert")

    def test_expired_entry_stays_shut(self):
        self.store.add_whitelist("AA1", valid_until=utcnow() - timedelta(days=1))
        d = self.gate.handle_event(ev("AA1", Direction.IN))
        self.assertFalse(d.opened)
        self.assertEqual(d.reason, "abgelaufen")

    def test_not_yet_valid_stays_shut(self):
        self.store.add_whitelist("AA1", valid_from=utcnow() + timedelta(days=1))
        self.assertEqual(self.gate.handle_event(ev("AA1", Direction.IN)).reason,
                         "noch nicht gueltig")

    def test_cooldown_prevents_second_pulse(self):
        """Doppellesung waehrend einer Durchfahrt darf nicht zweimal impulsen."""
        self.store.add_whitelist("AA1")
        self.assertTrue(self.gate.handle_event(ev("AA1", Direction.IN)).opened)
        d = self.gate.handle_event(ev("AA1", Direction.IN, 3))
        self.assertFalse(d.opened)
        self.assertEqual(d.reason, "Sperrzeit")
        self.assertEqual(len(self.pulses), 1)

    def test_cooldown_expires(self):
        self.store.add_whitelist("AA1")
        self.gate.handle_event(ev("AA1", Direction.IN))
        self.assertTrue(self.gate.handle_event(ev("AA1", Direction.IN, 60)).opened)
        self.assertEqual(len(self.pulses), 2)

    def test_direction_restriction(self):
        self.store.add_whitelist("AA1")
        self.gate.open_on = "in"
        self.assertFalse(self.gate.handle_event(ev("AA1", Direction.OUT)).opened)
        self.assertTrue(self.gate.handle_event(ev("AA1", Direction.IN)).opened)

    def test_disabled_gate_never_opens(self):
        self.store.add_whitelist("AA1")
        self.gate.enabled = False
        self.assertFalse(self.gate.handle_event(ev("AA1", Direction.IN)).opened)

    def test_usage_counter(self):
        self.store.add_whitelist("AA1")
        self.gate.handle_event(ev("AA1", Direction.IN))
        entry = self.store.find_whitelist("AA1")
        self.assertEqual(entry.use_count, 1)
        self.assertIsNotNone(entry.last_used)

    def test_duplicate_add_updates_instead_of_failing(self):
        self.store.add_whitelist("AA1", label="alt")
        self.store.add_whitelist("AA-1", label="neu")
        self.assertEqual(len(self.store.list_whitelist()), 1)
        self.assertEqual(self.store.find_whitelist("AA1").label, "neu")


class TestSettings(unittest.TestCase):
    """Plug-and-Play: Einstellungen muessen vor Ort aenderbar sein und ein
    Software-Update ueberleben."""

    def setUp(self):
        import tempfile
        from addonunit import config as cfgmod
        from addonunit.settings import SettingsStore
        from addonunit.store import Store
        self.tmp = tempfile.mkdtemp()
        self.dbpath = self.tmp + "/s.db"
        self.store = Store(self.dbpath)
        self.cfg = cfgmod.load(None)
        self.settings = SettingsStore(self.store, self.cfg)

    def tearDown(self):
        self.store.close()

    def test_serial_generated_once(self):
        serial = self.cfg["device"]["serial"]
        self.assertTrue(serial.startswith("AOU-"))
        # Neustart darf keine neue Kennung erzeugen
        from addonunit import config as cfgmod
        from addonunit.settings import SettingsStore
        cfg2 = cfgmod.load(None)
        SettingsStore(self.store, cfg2)
        self.assertEqual(cfg2["device"]["serial"], serial)

    def test_overrides_survive_config_reload(self):
        """Kern von Plug and Play: ein Update ersetzt die YAML, nicht die
        vor Ort gesetzten Werte."""
        self.settings.update({"site": {"capacity": 250}})
        from addonunit import config as cfgmod
        from addonunit.settings import SettingsStore
        fresh = cfgmod.load(None)               # Werkszustand wie nach Update
        self.assertEqual(fresh["site"]["capacity"], 120)
        SettingsStore(self.store, fresh)
        self.assertEqual(fresh["site"]["capacity"], 250)

    def test_protected_fields_are_rejected(self):
        r = self.settings.update({"web": {"password": "x"},
                                  "storage": {"database": "/etc/passwd"}})
        self.assertIn("web.password", r["rejected"])
        self.assertIn("storage.database", r["rejected"])
        self.assertEqual(r["applied"], {})

    def test_restart_required_is_reported(self):
        r = self.settings.update({"mqtt": {"host": "10.0.0.5"}})
        self.assertEqual(r["restart_required"], ["mqtt.host"])
        r = self.settings.update({"site": {"name": "X"}})
        self.assertEqual(r["applied"], {"site.name": "X"})

    def test_export_omits_identity_and_secrets(self):
        self.settings.update({"site": {"capacity": 77},
                              "mqtt": {"host": "10.0.0.5"}})
        self.settings.update({"mqtt": {"password": "geheim"}}, force=True)
        data = self.settings.export()
        self.assertNotIn("device", data["settings"])
        self.assertNotIn("password", data["settings"].get("mqtt", {}))
        self.assertEqual(data["settings"]["site"]["capacity"], 77)

    def test_import_keeps_target_identity(self):
        serial = self.cfg["device"]["serial"]
        self.settings.import_({"format": "addonunit/1",
                               "settings": {"site": {"capacity": 300},
                                            "device": {"serial": "AOU-FREMD"}}})
        self.assertEqual(self.cfg["device"]["serial"], serial)
        self.assertEqual(self.cfg["site"]["capacity"], 300)

    def test_import_rejects_unknown_format(self):
        with self.assertRaises(ValueError):
            self.settings.import_({"format": "irgendwas", "settings": {}})


class TestModules(unittest.TestCase):
    def _controller(self, entry=True, gate=True):
        import tempfile
        from addonunit import config as cfgmod
        from addonunit.controller import Controller
        from addonunit.hardware.mock import MockHardware
        from addonunit.store import Store
        tmp = tempfile.mkdtemp()
        cfg = cfgmod.load(None)
        cfg["modules"]["entry_control"] = entry
        cfg["modules"]["gate_control"] = gate
        cfg["storage"]["database"] = tmp + "/m.db"
        store = Store(cfg["storage"]["database"])
        hw = MockHardware(verbose=False); hw.start()
        return Controller(cfg, hw, store), store, hw

    def test_gate_only_site_does_not_count(self):
        ctrl, store, hw = self._controller(entry=False, gate=True)
        store.add_whitelist("AA1")
        ctrl.handle_event(ev("AA1", Direction.IN))
        ctrl.handle_event(ev("BB2", Direction.IN))
        self.assertEqual(ctrl.occupancy.occupancy, 0)
        self.assertEqual(ctrl.gate.open_count, 1)
        # Direkt nach dem Oeffnen steht die Tormeldung auf dem Display;
        # danach wieder die Dauerinfo der Toranlage.
        self.assertIn("Fahrzeug erkannt", " ".join(hw.lines))
        ctrl.gate_message_seconds = 0.0
        ctrl._gate_message_until = 0.0
        ctrl._apply_outputs()
        self.assertIn("Torsteuerung", " ".join(hw.lines))
        store.close()

    def test_entry_only_site_ignores_whitelist(self):
        ctrl, store, hw = self._controller(entry=True, gate=False)
        store.add_whitelist("AA1")
        ctrl.handle_event(ev("AA1", Direction.IN))
        self.assertEqual(ctrl.occupancy.occupancy, 1)
        self.assertEqual(ctrl.gate.open_count, 0)
        store.close()

    def test_module_can_be_switched_at_runtime(self):
        ctrl, store, hw = self._controller(entry=True, gate=True)
        ctrl.apply_settings({"modules": {"entry_control": False}})
        self.assertFalse(ctrl.entry_control)
        ctrl.handle_event(ev("CC3", Direction.IN))
        self.assertEqual(ctrl.occupancy.occupancy, 0)
        ctrl.apply_settings({"modules": {"entry_control": True}})
        ctrl.handle_event(ev("DD4", Direction.IN))
        self.assertEqual(ctrl.occupancy.occupancy, 1)
        store.close()



class TestButtons(unittest.TestCase):
    """Bedienkonzept: + und - korrigieren den Bestand direkt, das Menue
    (beide Taster 2 s) setzt nur noch die Stellplatzanzahl."""

    def setUp(self):
        import tempfile
        from ampel_shim import build
        self.ctrl, self.store = build(tempfile.mkdtemp())

    def tearDown(self):
        self.store.close()

    def test_plus_minus_change_occupancy_without_menu(self):
        self.ctrl.set_occupancy(50)
        self.ctrl.handle_button("a", "press")
        self.assertEqual(self.ctrl.occupancy.occupancy, 51)
        self.ctrl.handle_button("b", "press")
        self.ctrl.handle_button("b", "press")
        self.assertEqual(self.ctrl.occupancy.occupancy, 49)
        self.assertFalse(self.ctrl.setup_mode)

    def test_correction_keeps_plate_knowledge(self):
        """Ein Tastendruck darf nicht die gesamte Kennzeichenzuordnung
        verwerfen - sonst waere jede spaetere Ausfahrt eine 'Ausfahrt ohne
        Bestand'."""
        for plate in ("AA1", "BB2", "CC3"):
            self.ctrl.handle_event(ev(plate, Direction.IN))
        self.assertEqual(self.ctrl.occupancy.known, 3)
        self.ctrl.handle_button("a", "press")
        self.assertEqual(self.ctrl.occupancy.known, 3)
        self.assertEqual(self.ctrl.occupancy.occupancy, 4)
        # Bekanntes Fahrzeug faehrt aus -> muss sauber zurueckzaehlen
        d = self.ctrl.handle_event(ev("AA1", Direction.OUT, 120))
        self.assertEqual(d.reason, "left")

    def test_occupancy_never_negative(self):
        self.ctrl.set_occupancy(2)
        for _ in range(10):
            self.ctrl.handle_button("b", "press")
        self.assertEqual(self.ctrl.occupancy.occupancy, 0)

    def test_menu_only_edits_capacity(self):
        self.ctrl.set_occupancy(40)
        before = self.ctrl.occupancy.occupancy
        self.ctrl.handle_button("both", "hold")
        self.assertTrue(self.ctrl.setup_mode)
        for _ in range(5):
            self.ctrl.handle_button("a", "press")
        self.assertEqual(self.ctrl.setup_capacity, 125)
        self.assertEqual(self.ctrl.occupancy.occupancy, before,
                         "Bestand darf sich im Menue nicht aendern")
        self.ctrl.handle_button("both", "hold")
        self.assertFalse(self.ctrl.setup_mode)
        self.assertEqual(self.ctrl.occupancy.capacity, 125)

    def test_capacity_never_below_one(self):
        self.ctrl.handle_button("both", "hold")
        for _ in range(500):
            self.ctrl.handle_button("b", "press")
        self.assertGreaterEqual(self.ctrl.setup_capacity, 1)

    def test_menu_display_shows_capacity(self):
        self.ctrl.handle_button("both", "hold")
        self.assertIn("Stellplaetze", " ".join(self.ctrl.hardware.lines))

    def test_gate_only_site_ignores_correction(self):
        """Ohne Einfahrtkontrolle gibt es keinen Bestand zu korrigieren."""
        self.ctrl.entry_control = False
        self.ctrl.handle_button("a", "press")
        self.assertEqual(self.ctrl.occupancy.occupancy, 0)


class TestHardwareWiring(unittest.TestCase):
    """Diese Luecke hat einen echten Fehler durchgelassen: run.py baut die
    Pi-Hardware zusammen, wurde aber von keinem Test beruehrt, weil alle
    anderen im Mock-Modus laufen. Ein umbenannter Parameter fiel deshalb erst
    beim Start auf dem Geraet auf.

    PiHardware.__init__ fasst kein GPIO an - das passiert erst in start().
    Deshalb laesst sich der Aufbau auch ohne Raspberry Pi pruefen.
    """

    def test_build_hardware_pi_matches_config_defaults(self):
        import run
        from addonunit.config import DEFAULTS
        cfg = dict(DEFAULTS["hardware"])
        cfg["driver"] = "pi"
        hw = run.build_hardware(cfg)          # darf nicht KeyError werfen
        self.assertEqual(hw.pins["relay_signal"], DEFAULTS["hardware"]["relay_signal"])
        self.assertEqual(hw.pins["relay_gate"], DEFAULTS["hardware"]["relay_gate"])

    def test_config_keys_exist_as_constructor_parameters(self):
        import inspect
        from addonunit.config import DEFAULTS
        from addonunit.hardware.pi import PiHardware
        params = set(inspect.signature(PiHardware.__init__).parameters)
        for key in DEFAULTS["hardware"]:
            if key in {"driver", "fan_on_celsius", "fan_off_celsius",
                       "setup_step_seconds", "setup_exit_seconds"}:
                continue   # werden nicht an die Hardware durchgereicht
            self.assertIn(key, params,
                          f"'{key}' steht in der Config, aber PiHardware "
                          f"kennt den Parameter nicht")

    def test_missing_key_falls_back_instead_of_crashing(self):
        import run
        hw = run.build_hardware({"driver": "pi"})   # voellig leere Sektion
        self.assertEqual(hw.pins["relay_signal"], 26)
        self.assertEqual(hw.pins["relay_gate"], 20)

    def test_hex_lcd_address_from_yaml_is_accepted(self):
        import run
        hw = run.build_hardware({"driver": "pi", "lcd_address": "0x3f"})
        self.assertEqual(hw.lcd_address, 0x3F)


class TestFrontend(unittest.TestCase):
    """Ein Syntaxfehler im Frontend-JavaScript ist besonders tueckisch: Die
    Seite rendert normal, aber kein einziger Klick-Handler wird angehaengt und
    nichts aktualisiert sich. Ohne Browser-Konsole sieht das aus wie ein
    Backend-Problem - deshalb wird hier gegengeprueft."""

    HTML = Path(__file__).resolve().parents[1] / "addonunit/web/static/index.html"

    def _script(self) -> str:
        html = self.HTML.read_text(encoding="utf-8")
        return html[html.rindex("<script>") + 8: html.rindex("</script>")]

    @unittest.skipUnless(shutil.which("node"), "node nicht vorhanden")
    def test_javascript_parses(self):
        import subprocess, tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False,
                                         encoding="utf-8") as fh:
            fh.write(self._script())
            path = fh.name
        result = subprocess.run(["node", "--check", path],
                                capture_output=True, text=True)
        os.unlink(path)
        self.assertEqual(result.returncode, 0,
                         "Frontend-JavaScript ist nicht lauffaehig:\n"
                         + result.stderr)

    def test_referenced_elements_exist(self):
        """Ein $("#tippfehler") liefert null, und das naechste .onclick wirft -
        mit derselben Wirkung wie ein Syntaxfehler."""
        html = self.HTML.read_text(encoding="utf-8")
        ids = set(re.findall(r'\bid="([^"]+)"', html))
        refs = set(re.findall(r'\$\("#([A-Za-z0-9_-]+)"\)', html))
        self.assertEqual(refs - ids, set(),
                         "Im Skript referenzierte Elemente fehlen im HTML")

    def test_every_view_has_a_nav_button(self):
        html = self.HTML.read_text(encoding="utf-8")
        views = set(re.findall(r'id="view-([a-z]+)"', html))
        navs = set(re.findall(r'data-view="([a-z]+)"', html))
        self.assertEqual(views, navs)

    def test_api_paths_have_routes(self):
        html = self.HTML.read_text(encoding="utf-8")
        app = (Path(__file__).resolve().parents[1]
               / "addonunit/web/app.py").read_text(encoding="utf-8")
        routes = set(re.findall(r'@app\.route\("(/api/[^"<]*)', app))
        used = set(re.findall(r'["\'](/api/[a-z/]+)', html))
        missing = {p for p in used
                   if not any(p.startswith(r.rstrip("/")) for r in routes)}
        self.assertEqual(missing, set(), f"Ohne passende Route: {missing}")


class TestSingleInstance(unittest.TestCase):
    """Zwei Instanzen schreiben sonst abwechselnd auf dasselbe Display -
    jede aus ihrer eigenen Datenbank. Das Ergebnis sind widerspruechliche
    Zahlen zwischen Display und Weboberflaeche."""

    def test_second_instance_is_refused(self):
        from addonunit.singleton import AlreadyRunning, SingleInstance
        first = SingleInstance("addonunit-test")
        first.acquire()
        try:
            with self.assertRaises(AlreadyRunning):
                SingleInstance("addonunit-test").acquire()
        finally:
            first.release()

    def test_lock_is_reusable_after_release(self):
        from addonunit.singleton import SingleInstance
        a = SingleInstance("addonunit-test2")
        a.acquire()
        a.release()
        b = SingleInstance("addonunit-test2")
        b.acquire()          # darf nicht scheitern
        b.release()

    def test_context_manager(self):
        from addonunit.singleton import AlreadyRunning, SingleInstance
        with SingleInstance("addonunit-test3"):
            with self.assertRaises(AlreadyRunning):
                SingleInstance("addonunit-test3").acquire()
        SingleInstance("addonunit-test3").acquire()   # nach dem Block frei


class TestStopMessage(unittest.TestCase):
    def test_stopped_screen_fits_and_is_ascii(self):
        from addonunit import display
        lines = display.render_stopped("Parkhaus")
        self.assertEqual(len(lines), 4)
        for line in lines:
            self.assertEqual(len(line), 20)
            line.encode("ascii")

    def test_display_is_not_cleared_on_stop(self):
        """Ein leergeraeumtes Display sieht aus wie ein Geraet ohne Strom."""
        import tempfile
        from ampel_shim import build
        ctrl, store = build(tempfile.mkdtemp())
        ctrl.start()
        ctrl.stop()
        self.assertIn("gestoppt", " ".join(ctrl.hardware.lines))
        store.close()


class TestDeployment(unittest.TestCase):
    """Fehler in den Ausrollskripten fallen erst auf dem Geraet auf und sehen
    dort aus wie Softwarefehler. Deshalb hier gegengeprueft."""

    ROOT = Path(__file__).resolve().parents[1]

    def test_install_creates_venv_with_system_site_packages(self):
        """Ohne den Schalter findet gpiozero keinen Pin-Treiber, faellt auf die
        experimentelle NativeFactory zurueck und der Dienst laeuft still im
        Mock-Modus - mit dunklem Display."""
        script = (self.ROOT / "deploy/install.sh").read_text()
        self.assertIn("python3 -m venv --system-site-packages", script)

    def test_lgpio_comes_from_apt_not_pip(self):
        """Ueber pip laesst sich lgpio auf Raspberry Pi OS nicht installieren:
        kein Wheel vorhanden, und der Quelltextbau scheitert an fehlendem swig.
        Der Treiber muss deshalb aus dem Systempaket kommen."""
        req = (self.ROOT / "requirements.txt").read_text()
        installable = [ln.strip() for ln in req.splitlines()
                       if ln.strip() and not ln.strip().startswith("#")]
        self.assertFalse([ln for ln in installable if ln.lower().startswith("lgpio")],
                         "lgpio darf nicht als pip-Abhaengigkeit stehen")
        script = (self.ROOT / "deploy/install.sh").read_text()
        self.assertIn("python3-lgpio", script,
                      "install.sh muss das Systempaket installieren")

    def test_service_unit_keys_are_in_correct_sections(self):
        """StartLimitIntervalSec gehoert in [Unit]. In [Service] wird der
        Schluessel von systemd stillschweigend ignoriert."""
        unit = (self.ROOT / "deploy/addonunit.service").read_text()
        sections, current = {}, None
        for line in unit.splitlines():
            stripped = line.strip()
            if stripped.startswith("[") and stripped.endswith("]"):
                current = stripped
                sections[current] = []
            elif current and stripped and not stripped.startswith("#"):
                sections[current].append(stripped.split("=", 1)[0])
        self.assertIn("StartLimitIntervalSec", sections.get("[Unit]", []),
                      "StartLimitIntervalSec steht nicht in [Unit]")
        self.assertNotIn("StartLimitIntervalSec", sections.get("[Service]", []))

    def test_service_paths_match_install_target(self):
        unit = (self.ROOT / "deploy/addonunit.service").read_text()
        script = (self.ROOT / "deploy/install.sh").read_text()
        target = re.search(r"^TARGET=(\S+)", script, re.M).group(1)
        self.assertIn(f"WorkingDirectory={target}", unit)
        self.assertIn(f"{target}/.venv/bin/python", unit)

    def test_service_user_matches_install_script(self):
        unit = (self.ROOT / "deploy/addonunit.service").read_text()
        script = (self.ROOT / "deploy/install.sh").read_text()
        user = re.search(r"^SERVICE_USER=(\S+)", script, re.M).group(1)
        self.assertIn(f"User={user}", unit)


class TestInstallScriptOrdering(unittest.TestCase):
    """Ein fehlschlagender MQTT-Broker hat die ganze Installation abgebrochen,
    weil das Skript mit 'set -e' laeuft und Mosquitto vor systemd kam. Ohne
    Broker laeuft die Anlage im Simulatorbetrieb weiter - ohne systemd-Unit
    gar nicht. Die Reihenfolge ist deshalb sicherheitsrelevant."""

    SCRIPT = (Path(__file__).resolve().parents[1] / "deploy/install.sh").read_text()

    def test_systemd_is_enabled_before_optional_parts(self):
        systemd = self.SCRIPT.index("systemctl enable addonunit")
        mosquitto = self.SCRIPT.index("setup_mosquitto()")
        self.assertLess(systemd, mosquitto,
                        "systemd muss vor dem optionalen Broker eingerichtet sein")

    def test_mosquitto_failure_is_caught(self):
        self.assertIn("if ! setup_mosquitto; then", self.SCRIPT,
                      "Broker-Fehler muss abgefangen werden, sonst bricht "
                      "'set -e' die Installation ab")

    def test_pin_driver_is_verified_and_fatal(self):
        """Lieber bei der Installation scheitern als spaeter still im
        Mock-Modus laufen."""
        self.assertIn('import lgpio', self.SCRIPT)
        self.assertIn("exit 1", self.SCRIPT)

    def test_existing_listener_is_not_duplicated(self):
        """Ein zweiter Listener auf 1883 scheitert mit 'Address already in use'."""
        self.assertIn("listener[[:space:]]+1883", self.SCRIPT)

    def test_script_is_syntactically_valid(self):
        import subprocess
        path = Path(__file__).resolve().parents[1] / "deploy/install.sh"
        r = subprocess.run(["bash", "-n", str(path)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)


class TestServiceSandbox(unittest.TestCase):
    """ProtectSystem=strict macht das Dateisystem schreibgeschuetzt. lgpio legt
    beim Import eine Datei im Arbeitsverzeichnis an - ist das nicht freigegeben,
    scheitert der Import und der Dienst faellt still in den Mock-Modus."""

    UNIT = (Path(__file__).resolve().parents[1]
            / "deploy/addonunit.service").read_text()

    def _values(self, key: str) -> list[str]:
        return [ln.split("=", 1)[1].strip()
                for ln in self.UNIT.splitlines()
                if ln.strip().startswith(key + "=")]

    def test_working_directory_is_writable(self):
        workdir = self._values("WorkingDirectory")[0]
        rw = self._values("ReadWritePaths")
        self.assertTrue(
            any(workdir == path or workdir.startswith(path.rstrip("/") + "/")
                for path in rw),
            f"WorkingDirectory {workdir} liegt in keinem ReadWritePaths {rw} - "
            "lgpio kann seine Benachrichtigungsdatei nicht anlegen")

    def test_data_directory_stays_writable(self):
        rw = self._values("ReadWritePaths")
        self.assertTrue(any("/opt/addonunit" in path for path in rw))


class TestVersion(unittest.TestCase):
    """Mehrfach ist Zeit dabei verlorengegangen, dass auf dem Geraet ein
    anderer Stand lief als angenommen. Die Version muss deshalb an allen
    Stellen ablesbar sein, an denen man nachschaut."""

    def test_version_is_defined(self):
        from addonunit import __build__, __version__, version_string
        self.assertRegex(__version__, r"^\d+\.\d+\.\d+$")
        self.assertRegex(__build__, r"^\d{4}-\d{2}-\d{2}$")
        self.assertIn(__version__, version_string())

    def test_version_appears_in_state(self):
        import tempfile
        from addonunit import __version__
        from ampel_shim import build
        ctrl, store = build(tempfile.mkdtemp())
        self.assertEqual(ctrl.state()["version"], __version__)
        store.close()

    def test_healthz_reports_version(self):
        # Nicht am Quelltext pruefen, sondern an der Antwort - sonst bricht
        # der Test, sobald jemand einen Kommentar in die Funktion schreibt.
        import tempfile
        from addonunit import __version__
        from addonunit.web.app import create_app
        from ampel_shim import build
        ctrl, store = build(tempfile.mkdtemp())
        ctrl.config["web"]["auth_enabled"] = False
        client = create_app(ctrl, ctrl.config).test_client()
        self.assertEqual(client.get("/healthz").get_json()["version"],
                         __version__)
        store.close()

    def test_install_script_restores_system_site_packages(self):
        """Ein frueherer venv-Aufruf ohne Schalter setzt pyvenv.cfg zurueck -
        danach ist der Pin-Treiber unsichtbar und das Display bleibt dunkel."""
        script = (Path(__file__).resolve().parents[1]
                  / "deploy/install.sh").read_text()
        self.assertIn("include-system-site-packages", script)


class TestButtonTiming(unittest.TestCase):
    """Die Tastenlogik der Pi-Hardware laesst sich ohne GPIO pruefen, indem
    gpiozero durch eine Attrappe ersetzt wird. Genau diese Schicht war bisher
    ungetestet - und dort steckten die Fehler, die erst am Geraet auffielen."""

    def setUp(self):
        import types
        fake = types.ModuleType("gpiozero")

        class FakeButton:
            def __init__(self, pin, **kw):
                self.pin = types.SimpleNamespace(number=pin)
                self.when_pressed = self.when_released = None

            def close(self):
                pass

        class FakeOut:
            def __init__(self, pin, **kw):
                self.value = False

            def on(self):
                self.value = True

            def off(self):
                self.value = False

            def close(self):
                pass

        fake.Button, fake.OutputDevice = FakeButton, FakeOut
        self._saved = sys.modules.get("gpiozero")
        sys.modules["gpiozero"] = fake

        from addonunit.hardware.pi import PiHardware
        self.hw = PiHardware(repeat_delay=0.3, repeat_interval=0.1,
                             repeat_min_interval=0.02, both_window=0.2,
                             hold_seconds=0.6, backlight_seconds=0)
        self.hw._init_lcd = lambda: None
        self.hw.start()
        self.events = []
        self.hw.on_button(lambda b, e: self.events.append((b, e)))

    def tearDown(self):
        self.hw.stop()
        if self._saved is not None:
            sys.modules["gpiozero"] = self._saved
        else:
            sys.modules.pop("gpiozero", None)

    def _btn(self, label):
        return self.hw._buttons[label]

    def test_short_press_fires_once(self):
        import time
        self._btn("a").when_pressed()
        time.sleep(0.25)
        self._btn("a").when_released()
        time.sleep(0.15)
        self.assertEqual(self.events, [("a", "press")])

    def test_holding_repeats_and_accelerates(self):
        import time
        self._btn("a").when_pressed()
        time.sleep(1.2)
        self._btn("a").when_released()
        time.sleep(0.1)
        self.assertGreater(len(self.events), 5,
                           "Halten muss wiederholt ausloesen")
        self.assertTrue(all(e == ("a", "press") for e in self.events))

    def test_release_stops_the_repeat(self):
        import time
        self._btn("a").when_pressed()
        time.sleep(0.8)
        self._btn("a").when_released()
        count = len(self.events)
        time.sleep(0.5)
        self.assertEqual(len(self.events), count,
                         "Nach dem Loslassen darf nichts mehr kommen")

    def test_both_buttons_open_menu_without_counting(self):
        """Wer das Menue oeffnet, drueckt nie exakt gleichzeitig. Der zuerst
        getroffene Taster darf den Bestand trotzdem nicht verstellen."""
        import time
        self._btn("a").when_pressed()
        time.sleep(0.07)
        self._btn("b").when_pressed()
        time.sleep(0.9)
        self._btn("a").when_released()
        self._btn("b").when_released()
        time.sleep(0.1)
        self.assertEqual(self.events, [("both", "hold")])

    def test_single_press_is_not_delayed_beyond_the_window(self):
        import time
        start = time.monotonic()
        self._btn("a").when_pressed()
        while not self.events and time.monotonic() - start < 1.0:
            time.sleep(0.01)
        self._btn("a").when_released()
        self.assertTrue(self.events)
        self.assertLess(time.monotonic() - start, 0.5,
                        "Einzeldruck darf sich nicht spuerbar verzoegern")


class TestTopicDirection(unittest.TestCase):
    """Bei getrennten Kameras fuer Ein- und Ausfahrt meldet jede ihre Richtung
    relativ zu sich selbst: Ein ausfahrendes Fahrzeug naehert sich der
    Ausfahrtskamera. Wer das Feld blind uebernimmt, zaehlt jede Ausfahrt als
    Einfahrt. Der Anbringungsort ist die verlaesslichere Information."""

    def _source(self, **overrides):
        from addonunit.config import DEFAULTS
        from addonunit.sources.mqtt import MqttSource
        cfg = dict(DEFAULTS["mqtt"])
        # Hier wird das allgemeine Parsen geprueft, nicht die Arvoo-Vorgabe:
        # deshalb die schlichten Pfade, passend zu den Nutzlasten unten.
        cfg.update(plate_path="plate", direction_path="direction",
                   mac_path="mac", confidence_path="confidence")
        cfg.update(overrides)
        return MqttSource(cfg, {"log_raw": False}, lambda e: None)

    def test_topic_overrides_the_direction_field(self):
        src = self._source(topic_direction={"anpr/ausfahrt": "out"})
        event = src.parse({"plate": "AA1", "direction": "approaching"},
                          topic="anpr/ausfahrt")
        self.assertEqual(event.direction, Direction.OUT)

    def test_wildcards_work(self):
        src = self._source(topic_direction={"*/einfahrt/*": "in"})
        event = src.parse({"plate": "AA1", "direction": "departing"},
                          topic="parkhaus/einfahrt/cam1")
        self.assertEqual(event.direction, Direction.IN)

    def test_falls_back_to_the_field_when_topic_unknown(self):
        src = self._source(topic_direction={"anpr/ausfahrt": "out"})
        event = src.parse({"plate": "AA1", "direction": "approaching"},
                          topic="anpr/einfahrt")
        self.assertEqual(event.direction, Direction.IN)

    def test_without_mapping_nothing_changes(self):
        src = self._source()
        event = src.parse({"plate": "AA1", "direction": "departing"},
                          topic="irgendwas")
        self.assertEqual(event.direction, Direction.OUT)


class TestHttpSource(unittest.TestCase):
    """Die Kameras schieben ihre Ergebnisse ohnehin per HTTP POST an die Cloud.
    Nimmt das Feld 'URL(s)' mehrere Ziele an, laesst sich der Pi als zweites
    eintragen - dann entfaellt der MQTT-Broker als eigenes Bauteil."""

    def setUp(self):
        import tempfile
        from addonunit.config import DEFAULTS
        from addonunit.sources.http import HttpSource
        self.events = []
        cfg = dict(DEFAULTS["mqtt"])
        cfg.update(plate_path="results.0.plate",
                   direction_path="results.0.direction",
                   topic_direction={"einfahrt": "in", "ausfahrt": "out"})
        self.src = HttpSource(
            cfg,
            {"log_raw": False, "http_token": "geheim",
             "raw_log_path": tempfile.mkdtemp() + "/raw.jsonl"},
            self.events.append)

    def _post(self, plate, direction, source):
        return self.src.handle(
            {"results": [{"plate": plate, "direction": direction}]},
            source=source)

    def test_path_beats_the_direction_field(self):
        """Beide Kameras melden 'approaching' - eine Einfahrt, eine Ausfahrt."""
        self._post("MZ-AB 123", "approaching", "einfahrt")
        self._post("MZ-AB 123", "approaching", "ausfahrt")
        self.assertEqual([e.direction for e in self.events],
                         [Direction.IN, Direction.OUT])

    def test_plate_is_normalised(self):
        self._post("MZ-AB 123", "approaching", "einfahrt")
        self.assertEqual(self.events[0].plate, "MZAB123")

    def test_batch_of_events_in_one_post(self):
        result = self.src.handle(
            [{"results": [{"plate": "AA1", "direction": "x"}]},
             {"results": [{"plate": "BB2", "direction": "x"}]}],
            source="einfahrt")
        self.assertEqual(result, {"received": 2, "accepted": 2})

    def test_unusable_event_does_not_break_the_rest(self):
        """Die Kamera darf nicht in eine Wiederholungsschleife geraten, nur
        weil ein einzelnes Ereignis unbrauchbar ist."""
        result = self.src.handle(
            [{"results": [{"plate": "", "direction": "x"}]},
             {"results": [{"plate": "CC3", "direction": "x"}]}],
            source="einfahrt")
        self.assertEqual(result["accepted"], 1)
        self.assertEqual(self.src.parse_failures, 1)

    def test_token_check(self):
        self.assertTrue(self.src.check_token("geheim"))
        self.assertFalse(self.src.check_token("falsch"))
        self.assertFalse(self.src.check_token(None))

    def test_without_token_everything_passes(self):
        from addonunit.config import DEFAULTS
        from addonunit.sources.http import HttpSource
        open_src = HttpSource(dict(DEFAULTS["mqtt"]),
                              {"log_raw": False}, lambda e: None)
        self.assertTrue(open_src.check_token(None))

    def test_status_reports_type(self):
        self.assertEqual(self.src.status()["type"], "http")


class TestCameraRegistry(unittest.TestCase):
    """Kameras werden ueber die MAC identifiziert, nicht ueber IP oder Topic:
    Die MAC klebt am Geraet, IP-Adressen aendern sich und Topics werden beim
    Einrichten vertippt."""

    def setUp(self):
        import tempfile
        from addonunit.cameras import CameraRegistry
        from addonunit.store import Store
        self.store = Store(tempfile.mkdtemp() + "/c.db")
        self.reg = CameraRegistry(self.store)

    def tearDown(self):
        self.store.close()

    def test_mac_notation_does_not_matter(self):
        from addonunit.cameras import normalise_mac
        for variant in ["AA:BB:CC:DD:EE:FF", "aa-bb-cc-dd-ee-ff",
                        "aabbccddeeff", "AA BB CC DD EE FF"]:
            self.assertEqual(normalise_mac(variant), "AABBCCDDEEFF")

    def test_invalid_mac_is_rejected(self):
        from addonunit.cameras import normalise_mac
        self.assertEqual(normalise_mac("AA:BB:CC"), "")
        self.assertEqual(normalise_mac(None), "")

    def test_unknown_camera_registers_itself(self):
        camera, reason = self.reg.resolve("AA:BB:CC:00:00:01")
        self.assertIsNotNone(camera)
        self.assertIn("nicht zugeordnet", reason)
        self.assertEqual(len(self.store.camera_rows()), 1)

    def test_unassigned_camera_is_not_guessed(self):
        """Ein falsch herum gezaehltes Fahrzeug ist schlimmer als ein nicht
        gezaehltes."""
        _, reason = self.reg.resolve("AA:BB:CC:00:00:01")
        self.assertNotEqual(reason, "ok")

    def test_assigned_camera_resolves(self):
        self.store.add_camera("AA:BB:CC:00:00:01", name="Nord", direction="in")
        self.reg.invalidate()
        camera, reason = self.reg.resolve("aabbcc000001")
        self.assertEqual(reason, "ok")
        self.assertEqual(camera.as_direction(), Direction.IN)

    def test_deactivated_camera_is_ignored(self):
        self.store.add_camera("AA1BB2CC3DD4", direction="in", active=False)
        self.reg.invalidate()
        _, reason = self.reg.resolve("AA1BB2CC3DD4")
        self.assertEqual(reason, "deaktiviert")

    def test_invalid_direction_rejected(self):
        with self.assertRaises(ValueError):
            self.store.add_camera("AA1BB2CC3DD4", direction="seitwaerts")

    def test_summary_counts(self):
        self.store.add_camera("AA1BB2CC3DD4", direction="in")
        self.store.add_camera("BB1BB2CC3DD4", direction=None)
        self.reg.invalidate()
        summary = self.reg.summary()
        self.assertEqual(summary["total"], 2)
        self.assertEqual(summary["assigned"], 1)
        self.assertEqual(summary["unassigned"], 1)


class TestCameraDirectionWins(unittest.TestCase):
    """Rangfolge: Kameraverwaltung schlaegt Pfad, Pfad schlaegt Richtungsfeld."""

    def setUp(self):
        import tempfile
        from addonunit.cameras import CameraRegistry
        from addonunit.config import DEFAULTS
        from addonunit.sources.mapping import PayloadMapper
        from addonunit.store import Store
        self.store = Store(tempfile.mkdtemp() + "/c.db")
        self.reg = CameraRegistry(self.store)
        cfg = dict(DEFAULTS["mqtt"])
        # Allgemeine Nutzlast, nicht Arvoo - Pfade passend zu _msg() unten.
        cfg.update(mac_path="device.mac", plate_path="plate",
                   direction_path="direction",
                   topic_direction={"einfahrt": "in"})
        self.mapper = PayloadMapper(cfg, self.reg)

    def tearDown(self):
        self.store.close()

    def _msg(self, mac, direction="approaching"):
        return {"device": {"mac": mac},
                "plate": "MZ-AB 123", "direction": direction}

    def test_registry_beats_path_and_field(self):
        self.store.add_camera("AA1BB2CC3DD4", name="Ausfahrt", direction="out")
        self.reg.invalidate()
        event = self.mapper.parse(self._msg("AA1BB2CC3DD4"), source="einfahrt")
        self.assertEqual(event.direction, Direction.OUT)
        self.assertEqual(event.camera, "Ausfahrt")

    def test_unassigned_camera_blocks_the_event(self):
        """Auch wenn Pfad und Feld eine Richtung haetten - eine bekannte,
        aber unzugeordnete Kamera wird nicht ueberstimmt."""
        self.reg.resolve("AA1BB2CC3DD4")
        self.assertIsNone(self.mapper.parse(self._msg("AA1BB2CC3DD4"),
                                            source="einfahrt"))

    def test_without_mac_the_path_still_works(self):
        event = self.mapper.parse({"plate": "AA1", "direction": "x"},
                                  source="einfahrt")
        self.assertEqual(event.direction, Direction.IN)

    def test_event_counter_increases(self):
        self.store.add_camera("AA1BB2CC3DD4", direction="in")
        self.reg.invalidate()
        self.mapper.parse(self._msg("AA1BB2CC3DD4"))
        row = [c for c in self.store.camera_rows()
               if c["mac"] == "AA1BB2CC3DD4"][0]
        self.assertEqual(row["event_count"], 1)
        self.assertEqual(row["last_plate"], "MZAB123")


class TestPayloadTolerance(unittest.TestCase):
    """ANPR-Kameras senden ihre Ergebnisse sehr unterschiedlich: reines JSON,
    multipart mit Bildern, oder ein Formularfeld mit JSON darin. Eine Kamera,
    deren POST abgelehnt wird, wiederholt endlos und staut auf - im Feld
    sichtbar als 'results pending'. Deshalb wird hier moeglichst viel
    angenommen und im Zweifel trotzdem mit 200 geantwortet."""

    def setUp(self):
        import tempfile
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from ampel_shim import build
        from addonunit.sources.http import HttpSource
        from addonunit.web.app import create_app
        self.tmp = tempfile.mkdtemp()
        self.ctrl, self.store = build(self.tmp)
        self.ctrl.config["mqtt"].update(plate_path="results.0.plate",
                                        direction_path="results.0.direction")
        self.ctrl.config["web"].update(auth_enabled=False, max_upload_mb=32)
        self.ctrl.source = HttpSource(
            self.ctrl.config["mqtt"],
            {"log_raw": False, "http_token": "t",
             "raw_log_path": self.tmp + "/raw.jsonl"},
            self.ctrl.handle_event, registry=self.ctrl.cameras)
        self.client = create_app(self.ctrl, self.ctrl.config).test_client()
        self.url = "/api/lpr/einfahrt?token=t"

    def tearDown(self):
        self.store.close()

    @staticmethod
    def _image():
        import io
        return io.BytesIO(b"\xff\xd8\xff" + b"x" * 50_000)

    @staticmethod
    def _json(plate):
        import json as _json
        return _json.dumps({"results": [{"plate": plate, "direction": "in"}]})

    def test_plain_json(self):
        r = self.client.post(self.url,
                             json={"results": [{"plate": "AA 1",
                                                "direction": "in"}]})
        self.assertEqual(r.get_json()["accepted"], 1)

    def test_multipart_with_image(self):
        """Der wahrscheinlichste Fall, wenn Kennzeichenbilder mitgehen."""
        r = self.client.post(self.url, content_type="multipart/form-data",
                             data={"json": self._json("BB 2"),
                                   "image": (self._image(), "auto.jpg")})
        self.assertEqual(r.get_json()["accepted"], 1)

    def test_multipart_with_unknown_field_name(self):
        r = self.client.post(self.url, content_type="multipart/form-data",
                             data={"beliebig": self._json("CC 3"),
                                   "img": (self._image(), "auto.jpg")})
        self.assertEqual(r.get_json()["accepted"], 1)

    def test_json_with_wrong_content_type(self):
        r = self.client.post(self.url, data=self._json("EE 5"),
                             content_type="text/plain")
        self.assertEqual(r.get_json()["accepted"], 1)

    def test_unreadable_payload_still_answers_200(self):
        """Ein 4xx wuerde die Kamera in eine Wiederholungsschleife schicken."""
        r = self.client.post(self.url, data=self._image().read(),
                             content_type="application/octet-stream")
        self.assertEqual(r.status_code, 200)
        self.assertIn("warning", r.get_json())

    def test_oversized_upload_answers_200(self):
        self.ctrl.config["web"]["max_upload_mb"] = 1
        from addonunit.web.app import create_app
        client = create_app(self.ctrl, self.ctrl.config).test_client()
        r = client.post(self.url, data=b"x" * (2 * 1024 * 1024),
                        content_type="application/octet-stream")
        self.assertEqual(r.status_code, 200)

    def test_wrong_token_is_still_refused(self):
        """Toleranz beim Format heisst nicht Toleranz bei der Berechtigung."""
        r = self.client.post("/api/lpr/einfahrt?token=falsch",
                             json={"plate": "X", "direction": "in"})
        self.assertEqual(r.status_code, 401)


class TestReset(unittest.TestCase):
    """Nach einem Werkstatttest mit echten Fahrzeugen muessen die Kennzeichen
    weg, bevor das Geraet ausgeliefert wird - sie sind personenbezogene Daten.
    Abgestuft, weil 'Protokoll leeren' und 'Anlage zuruecksetzen' zwei
    verschiedene Dinge sind."""

    def setUp(self):
        import tempfile
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from ampel_shim import build
        self.ctrl, self.store = build(tempfile.mkdtemp())
        self.serial = self.ctrl.config["device"]["serial"]
        self.store.add_whitelist("AA1", label="Hausmeister")
        self.store.add_camera("AABBCCDDEEFF", name="Nord", direction="in")
        self.ctrl.cameras.invalidate()
        for plate in ("MZ1", "MZ2", "MZ3"):
            self.ctrl.handle_event(ev(plate, Direction.IN))

    def tearDown(self):
        self.store.close()

    def test_events_scope_keeps_everything_else(self):
        before = self.ctrl.occupancy.occupancy
        self.ctrl.reset("events")
        self.assertEqual(self.store.recent_events(10), [])
        self.assertEqual(len(self.store.list_whitelist()), 1)
        self.assertEqual(len(self.store.camera_rows()), 1)
        self.assertEqual(self.ctrl.occupancy.occupancy, before)

    def test_state_scope_clears_the_counter(self):
        self.ctrl.reset("state")
        self.assertEqual(self.ctrl.occupancy.occupancy, 0)
        self.assertEqual(len(self.store.list_whitelist()), 1,
                         "Whitelist darf hier noch nicht weg sein")

    def test_factory_scope_clears_whitelist_and_cameras(self):
        self.ctrl.reset("factory")
        self.assertEqual(self.store.list_whitelist(), [])
        self.assertEqual(self.store.camera_rows(), [])
        self.assertEqual(self.ctrl.occupancy.occupancy, 0)

    def test_serial_survives_factory_reset(self):
        """Die Kennung identifiziert die Hardware, nicht die Daten darauf."""
        self.ctrl.reset("factory")
        overrides = self.store.load_state("settings_overrides")
        self.assertEqual(overrides["device"]["serial"], self.serial)

    def test_statistics_are_cleared_too(self):
        self.ctrl.handle_event(ev("MZ1", Direction.IN, 1))   # Doppellesung
        self.assertGreater(self.ctrl.occupancy.stat_duplicates, 0)
        self.ctrl.reset("state")
        self.assertEqual(self.ctrl.occupancy.stat_duplicates, 0)

    def test_unknown_scope_is_rejected(self):
        with self.assertRaises(ValueError):
            self.ctrl.reset("alles")

    def test_counter_does_not_come_back_after_reset(self):
        """Ohne Nachziehen des laufenden Zustands schriebe der naechste
        Speichervorgang die alten Zahlen zurueck in die Datenbank."""
        self.ctrl.reset("state")
        self.ctrl._persist()
        saved = self.store.load_state("occupancy")
        self.assertEqual(saved["unknown"], 0)
        self.assertEqual(saved["present"], {})


class TestResetApi(unittest.TestCase):
    def setUp(self):
        import tempfile
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from ampel_shim import build
        from addonunit.web.app import create_app
        self.ctrl, self.store = build(tempfile.mkdtemp())
        self.ctrl.config["web"]["auth_enabled"] = False
        self.client = create_app(self.ctrl, self.ctrl.config).test_client()

    def tearDown(self):
        self.store.close()

    def test_confirmation_is_required(self):
        """Ein versehentlicher POST darf nicht die Anlage leeren."""
        r = self.client.post("/api/reset", json={"scope": "factory"})
        self.assertEqual(r.status_code, 400)

    def test_unknown_scope_gives_400(self):
        r = self.client.post("/api/reset",
                             json={"scope": "alles", "confirm": True})
        self.assertEqual(r.status_code, 400)

    def test_valid_request_works(self):
        r = self.client.post("/api/reset",
                             json={"scope": "events", "confirm": True})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["ok"])


class TestMotionDirection(unittest.TestCase):
    """Arvoo meldet unter velocity.direction nur "S" (Fahrzeug faehrt auf die
    Kamera zu) oder "N" (faehrt weg) - keine Ein-/Ausfahrt. Was das bedeutet,
    haengt an der Montage: Eine Kamera an der Ausfahrt sieht einfahrende
    Fahrzeuge von hinten. Ohne diese Unterscheidung zaehlt sie jede Ausfahrt
    als Einfahrt."""

    def setUp(self):
        import tempfile
        from addonunit.cameras import CameraRegistry
        from addonunit.config import DEFAULTS
        from addonunit.sources.mapping import PayloadMapper
        from addonunit.store import Store
        self.store = Store(tempfile.mkdtemp() + "/c.db")
        self.reg = CameraRegistry(self.store)
        cfg = dict(DEFAULTS["mqtt"])
        cfg.update(mac_path="mac",
                   plate_path="object.licensePlate.textNormalized",
                   confidence_path="object.licensePlate.confidence",
                   direction_path="")
        self.mapper = PayloadMapper(cfg, self.reg)

    def tearDown(self):
        self.store.close()

    def _arvoo(self, mac, motion):
        """Nachbildung des echten Arvoo-Aufbaus."""
        return {"mac": mac,
                "object": {"licensePlate": {"text": "XX:T_123",
                                            "textNormalized": "XX:T123",
                                            "confidence": 906}},
                "velocity": {"direction": motion, "speed": 0}}

    def test_entry_camera(self):
        self.store.add_camera("AA1BB2CC3DD4", name="Einfahrt", direction="in")
        self.reg.invalidate()
        self.assertEqual(
            self.mapper.parse(self._arvoo("AA1BB2CC3DD4", "S")).direction,
            Direction.IN, "auf die Einfahrtskamera zu = Einfahrt")
        self.assertEqual(
            self.mapper.parse(self._arvoo("AA1BB2CC3DD4", "N")).direction,
            Direction.OUT, "von der Einfahrtskamera weg = Ausfahrt")

    def test_exit_camera_is_mirrored(self):
        """Der Fall, der ohne Verrechnung falsch herum zaehlen wuerde."""
        self.store.add_camera("BB1BB2CC3DD4", name="Ausfahrt", direction="out")
        self.reg.invalidate()
        self.assertEqual(
            self.mapper.parse(self._arvoo("BB1BB2CC3DD4", "S")).direction,
            Direction.OUT, "auf die Ausfahrtskamera zu = Ausfahrt")
        self.assertEqual(
            self.mapper.parse(self._arvoo("BB1BB2CC3DD4", "N")).direction,
            Direction.IN, "von der Ausfahrtskamera weg = Einfahrt")

    def test_plate_is_read_and_normalised(self):
        self.store.add_camera("AA1BB2CC3DD4", direction="in")
        self.reg.invalidate()
        event = self.mapper.parse(self._arvoo("AA1BB2CC3DD4", "S"))
        self.assertEqual(event.plate, "XXT123")

    def test_confidence_in_permille_becomes_fraction(self):
        """906 sind Promille - ungerechnet staende in der Oberflaeche 90600 %."""
        self.store.add_camera("AA1BB2CC3DD4", direction="in")
        self.reg.invalidate()
        event = self.mapper.parse(self._arvoo("AA1BB2CC3DD4", "S"))
        self.assertAlmostEqual(event.confidence, 0.906, places=3)

    def test_percent_and_fraction_also_work(self):
        from addonunit.sources.mapping import _as_float
        self.assertAlmostEqual(_as_float(906), 0.906)    # Promille
        self.assertAlmostEqual(_as_float(90.6), 0.906)   # Prozent
        self.assertAlmostEqual(_as_float(0.906), 0.906)  # Bruchteil
        self.assertIsNone(_as_float(None))

    def test_missing_motion_falls_back_to_camera_default(self):
        self.store.add_camera("AA1BB2CC3DD4", direction="in")
        self.reg.invalidate()
        event = self.mapper.parse({"mac": "AA1BB2CC3DD4",
                                   "object": {"licensePlate":
                                              {"textNormalized": "AA1"}}})
        self.assertEqual(event.direction, Direction.IN)

    def test_unknown_motion_value_falls_back(self):
        self.store.add_camera("AA1BB2CC3DD4", direction="in")
        self.reg.invalidate()
        event = self.mapper.parse(self._arvoo("AA1BB2CC3DD4", "SW"))
        self.assertEqual(event.direction, Direction.IN)


class TestRepository(unittest.TestCase):
    """Was ins Repository gelangt, landet bei jedem Klon auf jeder Anlage -
    und auf GitHub. Zugangsdaten und Kennzeichen duerfen dort nicht hin."""

    ROOT = Path(__file__).resolve().parents[1]

    def test_gitignore_protects_secrets_and_personal_data(self):
        ignore = (self.ROOT / ".gitignore").read_text()
        for pattern in ("config.yaml", "data/", "*.db", "*.jsonl", ".venv/"):
            self.assertIn(pattern, ignore, f"{pattern} fehlt in .gitignore")

    def test_install_never_overwrites_plant_config(self):
        """Eine config.yaml im Arbeitsverzeichnis darf die der Anlage nicht
        ueberschreiben - sonst reisst ein Update die Einstellungen weg."""
        script = (self.ROOT / "deploy/install.sh").read_text()
        self.assertIn("--exclude='config.yaml'", script)
        self.assertIn("--exclude='.git'", script)

    def test_update_script_is_valid(self):
        import subprocess
        r = subprocess.run(["bash", "-n", str(self.ROOT / "deploy/update.sh")],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_update_refuses_local_changes(self):
        """Ein git pull ueber lokale Aenderungen wuerde sie verlieren."""
        script = (self.ROOT / "deploy/update.sh").read_text()
        self.assertIn("git status --porcelain", script)
        self.assertIn("--ff-only", script)

    def test_revision_is_part_of_version_string(self):
        """Zwischen zwei Freigaben sagt nur der Commit, welcher Code laeuft."""
        import addonunit
        if addonunit.__revision__:
            self.assertIn(addonunit.__revision__, addonunit.version_string())

    def test_no_real_credentials_in_example_config(self):
        example = (self.ROOT / "config.example.yaml").read_text()
        self.assertNotIn("api-key=", example)
        self.assertIn('http_token: ""', example)


class TestNoRealPlates(unittest.TestCase):
    """Kennzeichen sind personenbezogene Daten. Ein echtes Kennzeichen aus
    einem Testaufbau war schon einmal in die Tests geraten und waere mit dem
    Repository auf GitHub gelandet. Fuer Tests nur Fantasiekennzeichen
    verwenden - 'XX' ist kein vergebenes Unterscheidungszeichen."""

    KNOWN_REAL = ("SUL772", "SU:L772", "SU:L_772")

    def test_no_known_real_plate_in_repository(self):
        root = Path(__file__).resolve().parents[1]
        for path in root.rglob("*"):
            if not path.is_file() or ".git" in path.parts or \
                    path.suffix not in {".py", ".md", ".yaml", ".html", ".sh", ".yml"}:
                continue
            if path.name == "test_logic.py":
                # Diese Klasse selbst nennt die Kennzeichen, um sie zu suchen
                text = path.read_text(encoding="utf-8").split(
                    "class TestNoRealPlates")[0]
            else:
                text = path.read_text(encoding="utf-8")
            for plate in self.KNOWN_REAL:
                self.assertNotIn(plate, text,
                                 f"Echtes Kennzeichen {plate} in {path.name}")


class TestNoSilentDemo(unittest.TestCase):
    """Erfundene Daten auf einem Seriengeraet sind gefaehrlich: Ein Simulator
    schaltet die echte Ampel nach Phantasiefahrzeugen, und Demodaten in der
    Oberflaeche lassen eine ausgefallene Anlage wie eine laufende aussehen."""

    ROOT = Path(__file__).resolve().parents[1]

    def test_plant_template_is_productive(self):
        """install.sh kopiert diese Vorlage auf jede neue Anlage."""
        import yaml
        cfg = yaml.safe_load((self.ROOT / "config.example.yaml").read_text())
        self.assertEqual(cfg["hardware"]["driver"], "pi")
        self.assertNotEqual(cfg["source"]["type"], "simulator")

    def test_frontend_demo_only_for_local_file(self):
        html = (self.ROOT / "addonunit/web/static/index.html").read_text()
        catch = html[html.index("async function refresh()"):]
        catch = catch[:catch.index("\n}\n")]
        self.assertIn('location.protocol==="file:"', catch,
                      "Demodaten duerfen nur bei lokal geoeffneter Datei erscheinen")
        self.assertIn("showOffline()", catch)

    def test_simulator_is_flagged_in_state_and_display(self):
        import tempfile
        from ampel_shim import build
        from addonunit.sources.simulator import SimulatorSource
        ctrl, store = build(tempfile.mkdtemp())
        ctrl.source = SimulatorSource(ctrl.config["simulator"],
                                      ctrl.config["source"], ctrl.handle_event)
        self.assertTrue(ctrl.state()["simulated"])
        ctrl._apply_outputs()
        self.assertIn("SIMULATION", ctrl.hardware.lines[0])
        store.close()

    def test_real_source_is_not_flagged(self):
        import tempfile
        from ampel_shim import build
        from addonunit.sources.http import HttpSource
        ctrl, store = build(tempfile.mkdtemp())
        ctrl.source = HttpSource(ctrl.config["mqtt"], {"log_raw": False},
                                 ctrl.handle_event)
        self.assertFalse(ctrl.state()["simulated"])
        ctrl._apply_outputs()
        self.assertNotIn("SIMULATION", ctrl.hardware.lines[0])
        store.close()


class TestOpenForAll(unittest.TestCase):
    """Schalter 'Tor fuer alle Fahrzeuge': oeffnet bei jedem erkannten
    Kennzeichen, ohne Whitelist. Fuer Anlagen, bei denen das Tor nur eine
    Schranke ist und nicht der Zutrittsschutz - etwa waehrend der
    Inbetriebnahme oder bei Veranstaltungen."""

    def setUp(self):
        import tempfile
        from addonunit.gate import GateController
        from addonunit.store import Store
        self.tmp = tempfile.mkdtemp()
        self.store = Store(self.tmp + "/t.db")
        self.pulses = []
        self.gate = GateController(
            store=self.store, pulse=self.pulses.append,
            pulse_seconds=1.0, cooldown_seconds=30.0)

    def tearDown(self):
        self.store.close()

    def test_unknown_plate_opens_when_switch_is_on(self):
        self.gate.open_for_all = True
        d = self.gate.handle_event(ev("XX-YY 1", Direction.IN))
        self.assertTrue(d.opened)
        self.assertEqual(d.reason, "alle Fahrzeuge")
        self.assertEqual(len(self.pulses), 1)

    def test_switch_off_keeps_whitelist_behaviour(self):
        d = self.gate.handle_event(ev("XX-YY 1", Direction.IN))
        self.assertFalse(d.opened)
        self.assertEqual(d.reason, "nicht eingetragen")

    def test_whitelist_label_still_wins(self):
        """Steht das Fahrzeug in der Liste, soll die Bezeichnung im Protokoll
        erscheinen - sonst verliert man beim Umschalten die Zuordnung."""
        self.store.add_whitelist("AA1", label="Hausmeister")
        self.gate.open_for_all = True
        d = self.gate.handle_event(ev("AA1", Direction.IN))
        self.assertTrue(d.opened)
        self.assertEqual(d.label, "Hausmeister")

    def test_blocked_entry_stays_blocked(self):
        """Ein gesperrter Eintrag ist eine bewusste Entscheidung des
        Betreibers und darf vom Sammelschalter nicht ueberstimmt werden."""
        self.store.add_whitelist("AA1", label="Gesperrt", active=False)
        self.gate.open_for_all = True
        d = self.gate.handle_event(ev("AA1", Direction.IN))
        self.assertFalse(d.opened)
        self.assertEqual(d.reason, "deaktiviert")

    def test_cooldown_still_applies(self):
        self.gate.open_for_all = True
        self.assertTrue(self.gate.handle_event(ev("BB2", Direction.IN)).opened)
        self.assertFalse(self.gate.handle_event(ev("BB2", Direction.IN, 3)).opened)
        self.assertEqual(len(self.pulses), 1)

    def test_direction_restriction_still_applies(self):
        self.gate.open_for_all = True
        self.gate.open_on = "in"
        self.assertFalse(self.gate.handle_event(ev("CC3", Direction.OUT)).opened)

    def test_disabled_gate_wins_over_switch(self):
        self.gate.open_for_all = True
        self.gate.enabled = False
        self.assertFalse(self.gate.handle_event(ev("DD4", Direction.IN)).opened)

    def test_status_reports_the_switch(self):
        self.gate.open_for_all = True
        self.assertTrue(self.gate.status()["open_for_all"])


class TestGateDisplayMessage(unittest.TestCase):
    """Beim Oeffnen zeigt das Display 'Fahrzeug erkannt / Tor oeffnet'. Die
    Meldung verdraengt die Normalanzeige nur fuer wenige Sekunden - dauerhaft
    wuerde sie die Belegung verdecken."""

    def test_message_fits_the_display(self):
        from addonunit import display
        for lines in (display.render_gate_opening(),
                      display.render_gate_opening(plate="XXT123")):
            self.assertEqual(len(lines), 4)
            for line in lines:
                self.assertEqual(len(line), 20, repr(line))
                line.encode("ascii")

    def test_message_contains_the_wording(self):
        from addonunit import display
        text = " ".join(display.render_gate_opening())
        self.assertIn("Fahrzeug erkannt", text)
        self.assertIn("Tor oeffnet", text)

    def test_controller_shows_message_after_opening(self):
        import tempfile
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from ampel_shim import build
        ctrl, store = build(tempfile.mkdtemp())
        store.add_whitelist("AA1")
        ctrl.cameras.invalidate()
        ctrl.handle_event(ev("AA1", Direction.IN))
        self.assertIn("Fahrzeug erkannt", " ".join(ctrl.hardware.lines))
        store.close()

    def test_message_expires(self):
        import tempfile
        from ampel_shim import build
        ctrl, store = build(tempfile.mkdtemp())
        ctrl.gate_message_seconds = 0.0      # sofort abgelaufen
        store.add_whitelist("AA1")
        ctrl.handle_event(ev("AA1", Direction.IN))
        ctrl._apply_outputs()
        self.assertNotIn("Fahrzeug erkannt", " ".join(ctrl.hardware.lines))
        store.close()

    def test_setup_mode_is_not_interrupted(self):
        """Wer gerade die Stellplatzanzahl einstellt, soll nicht von einer
        Tormeldung aus dem Menue geworfen werden."""
        import tempfile
        from ampel_shim import build
        ctrl, store = build(tempfile.mkdtemp())
        store.add_whitelist("AA1")
        ctrl.handle_button("both", "hold")
        ctrl.handle_event(ev("AA1", Direction.IN))
        self.assertIn("EINRICHTEN", " ".join(ctrl.hardware.lines))
        store.close()


class TestWriteLoad(unittest.TestCase):
    """Die SD-Karte eines Kundengeraets ist nach einem Monat gestorben.
    Hauptursache: der Zustand wurde alle 30 Sekunden geschrieben, auch wenn
    sich nichts geaendert hatte. Diese Tests halten fest, dass unveraenderter
    Zustand keinen Schreibvorgang mehr verursacht."""

    def setUp(self):
        import tempfile
        from ampel_shim import build
        self.tmp = tempfile.mkdtemp()
        self.ctrl, self.store = build(self.tmp)

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_unchanged_state_is_not_written_again(self):
        self.ctrl._persist()
        before = self.store.writes
        for _ in range(20):
            self.ctrl._persist()
        self.assertEqual(self.store.writes, before,
                         "unveraenderter Zustand darf nicht geschrieben werden")

    def test_real_change_is_written(self):
        self.ctrl._persist()
        before = self.store.writes
        self.ctrl.set_occupancy(7)
        self.ctrl._persist()
        self.assertGreater(self.store.writes, before)

    def test_tick_loop_has_no_unconditional_interval(self):
        # Ein zeitgesteuertes Schreiben ohne Aenderungspruefung waere ein
        # Rueckfall in genau den Fehler, der die Karte gekostet hat.
        source = Path(__file__).resolve().parents[1] / "addonunit/controller.py"
        text = source.read_text(encoding="utf-8")
        loop = text.split("def _tick_loop")[1].split("def _update_fan")[0]
        self.assertNotIn("_last_save > 30", loop)

    def test_counter_and_timestamp_are_reported(self):
        self.ctrl.set_occupancy(3)
        self.ctrl._persist()
        self.assertGreater(self.store.writes, 0)
        self.assertIsNotNone(self.store.last_write)

    def test_a_quiet_day_costs_almost_nothing(self):
        # 24 Stunden Leerlauf, einmal pro Sekunde geprueft: kein Schreibvorgang.
        self.ctrl._persist()
        before = self.store.writes
        for _ in range(86400):
            self.ctrl._persist()
        self.assertEqual(self.store.writes, before)


class TestWriteFailureIsLoud(unittest.TestCase):
    """Read-only-Dateisystem ist der Vorbote einer sterbenden Karte. Das Geraet
    muss das melden, nicht verschlucken."""

    def setUp(self):
        import tempfile
        from ampel_shim import build
        self.tmp = tempfile.mkdtemp()
        self.ctrl, self.store = build(self.tmp)

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _break_writing(self):
        """Simuliert ein read-only gemountetes Dateisystem.

        sqlite3.Connection laesst sich nicht direkt veraendern, deshalb ein
        Stellvertreter, der alles durchlaesst und nur beim Schreiben wirft -
        genau wie SQLite auf einer sterbenden Karte.
        """
        import sqlite3

        class ReadOnlyConnection:
            def __init__(self, real):
                self._real = real

            def commit(self):
                raise sqlite3.OperationalError(
                    "attempt to write a readonly database")

            def __getattr__(self, name):
                return getattr(self._real, name)

        self._real_conn = self.store._conn
        self.store._conn = ReadOnlyConnection(self._real_conn)

    def _repair_writing(self):
        self.store._conn = self._real_conn

    def test_failure_is_recorded_not_swallowed(self):
        self._break_writing()
        self.ctrl.set_occupancy(5)
        self.ctrl._persist()
        self.assertTrue(self.store.write_error,
                        "Schreibfehler muss im Store hinterlegt sein")
        self.assertGreater(self.store.write_errors, 0)

    def test_failure_does_not_crash_the_controller(self):
        self._break_writing()
        self.ctrl.set_occupancy(5)
        self.ctrl._persist()          # darf nicht werfen
        self.assertEqual(self.ctrl.occupancy.occupancy, 5)

    def test_failure_reaches_the_display(self):
        self._break_writing()
        self.ctrl.set_occupancy(5)
        self.ctrl._persist()
        self.ctrl._apply_outputs()
        self.assertIn("SPEICHER", " ".join(self.ctrl.hardware.lines).upper())

    def test_failure_is_in_the_state_for_the_frontend(self):
        self._break_writing()
        self.ctrl.set_occupancy(5)
        self.ctrl._persist()
        state = self.ctrl.state()
        self.assertTrue(state["storage"]["write_error"])

    def test_healthy_store_reports_no_error(self):
        self.ctrl.set_occupancy(2)
        self.ctrl._persist()
        self.assertEqual(self.store.write_error, "")
        self.assertFalse(self.ctrl.state()["storage"]["write_error"])

    def test_a_failed_write_is_retried_after_recovery(self):
        self._break_writing()
        self.ctrl.set_occupancy(5)
        self.ctrl._persist()
        self._repair_writing()
        self.ctrl._persist()
        self.assertEqual(self.store.write_error, "")
        self.assertEqual(self.store.load_state("occupancy")["unknown"], 5)


class TestStorageCleanup(unittest.TestCase):
    """Kennzeichen sind personenbezogen und auf einer SD-Karte zugleich
    Schreiblast. Beides begrenzt dieselbe Aufraeumroutine - die vorher nur
    beim Programmstart lief und auf einem monatelang laufenden Geraet damit
    nie."""

    def setUp(self):
        import tempfile
        from ampel_shim import build
        self.tmp = tempfile.mkdtemp()
        self.ctrl, self.store = build(self.tmp)

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_plate_is_cleared_after_the_car_left(self):
        self.ctrl.handle_event(ev("XX-A 100", Direction.IN))
        self.ctrl.handle_event(ev("XX-A 100", Direction.OUT, 600))
        self.store.anonymise_departed()
        plates = [e["plate"] for e in self.store.recent_events(20)]
        self.assertNotIn("XXA100", plates)

    def test_plate_of_a_parked_car_is_kept(self):
        # Solange das Auto drinsteht, braucht die Zaehllogik das Kennzeichen.
        self.ctrl.handle_event(ev("XX-B 200", Direction.IN))
        self.store.anonymise_departed()
        plates = [e["plate"] for e in self.store.recent_events(20)]
        self.assertIn("XXB200", plates)

    def test_hard_limit_after_48_hours(self):
        self.ctrl.handle_event(ev("XX-C 300", Direction.IN, -3 * 24 * 3600))
        removed = self.store.purge_personal_data(retention_hours=48)
        self.assertEqual(removed, 1)
        plates = [e["plate"] for e in self.store.recent_events(20)]
        self.assertNotIn("XXC300", plates)

    def test_fresh_event_survives_the_hard_limit(self):
        self.ctrl.handle_event(ev("XX-D 400", Direction.IN))
        self.store.purge_personal_data(retention_hours=48)
        plates = [e["plate"] for e in self.store.recent_events(20)]
        self.assertIn("XXD400", plates)

    def test_event_log_is_capped(self):
        for i in range(60):
            self.ctrl.handle_event(ev("XX-E %03d" % i, Direction.IN, i))
        removed = self.store.trim_events(20)
        self.assertEqual(removed, 40)
        self.assertEqual(len(self.store.recent_events(1000)), 20)

    def test_trimming_keeps_the_newest(self):
        for i in range(30):
            self.ctrl.handle_event(ev("XX-F %03d" % i, Direction.IN, i))
        self.store.trim_events(5)
        kept = self.store.recent_events(10)
        self.assertEqual(len(kept), 5)
        self.assertIn("XXF029", [e["plate"] for e in kept])

    def test_day_counters_survive_trimming(self):
        for i in range(30):
            self.ctrl.handle_event(ev("XX-G %03d" % i, Direction.IN, i))
        before = self.store.today()["entered"]
        self.store.trim_events(5)
        self.assertEqual(self.store.today()["entered"], before)

    def test_cleanup_without_work_writes_nothing(self):
        # Alle 15 Minuten aufraeumen darf nicht selbst zur Schreiblast werden.
        self.ctrl._cleanup_storage()
        before = self.store.writes
        for _ in range(10):
            self.ctrl._cleanup_storage()
        self.assertEqual(self.store.writes, before)

    def test_cleanup_runs_in_the_tick_loop(self):
        source = Path(__file__).resolve().parents[1] / "addonunit/controller.py"
        loop = source.read_text(encoding="utf-8").split(
            "def _tick_loop")[1].split("def _update_fan")[0]
        self.assertIn("_cleanup_storage", loop)

    def test_defaults_are_set(self):
        from addonunit import config as cfgmod
        storage = cfgmod.load(None)["storage"]
        self.assertEqual(storage["retention_hours"], 48)
        self.assertTrue(storage["clear_plate_after_exit"])
        self.assertGreater(storage["max_events"], 0)


class TestRawLog(unittest.TestCase):
    """Der Rohdatenmitschnitt ist ein Einrichtungswerkzeug. Ab Werk aus, und
    falls eingeschaltet vergessen, begrenzt."""

    def _source(self, tmp, **over):
        from addonunit import config as cfgmod
        from addonunit.sources.http import HttpSource
        cfg = cfgmod.load(None)
        src = dict(cfg["source"])
        src["raw_log_path"] = tmp + "/raw.jsonl"
        src.update(over)
        return HttpSource(cfg, src, lambda e: None)

    def test_raw_log_is_off_by_default(self):
        from addonunit import config as cfgmod
        self.assertFalse(cfgmod.load(None)["source"]["log_raw"])

    def test_example_config_does_not_enable_it(self):
        text = (Path(__file__).resolve().parents[1]
                / "config.example.yaml").read_text(encoding="utf-8")
        enabled = [ln for ln in text.splitlines()
                   if ln.strip().startswith("log_raw:")
                   and "true" in ln.split("#")[0].lower()]
        self.assertEqual(enabled, [], "log_raw darf in der Vorlage nicht an sein")

    def test_nothing_is_written_when_off(self):
        import tempfile
        tmp = tempfile.mkdtemp()
        src = self._source(tmp, log_raw=False)
        src._write_raw("test", {"a": 1})
        self.assertFalse(Path(tmp + "/raw.jsonl").exists())
        shutil.rmtree(tmp, ignore_errors=True)

    def test_rotation_at_the_limit(self):
        import tempfile
        tmp = tempfile.mkdtemp()
        src = self._source(tmp, log_raw=True, max_raw_log_mb=0.001)
        for _ in range(200):
            src._write_raw("test", {"payload": "x" * 100})
        self.assertTrue(src.rotate_raw_log())
        self.assertTrue(Path(tmp + "/raw.jsonl.1").exists())
        self.assertLess(Path(tmp + "/raw.jsonl.1").stat().st_size, 1048576)
        shutil.rmtree(tmp, ignore_errors=True)

    def test_rotation_below_the_limit_does_nothing(self):
        import tempfile
        tmp = tempfile.mkdtemp()
        src = self._source(tmp, log_raw=True, max_raw_log_mb=5)
        src._write_raw("test", {"a": 1})
        self.assertFalse(src.rotate_raw_log())
        shutil.rmtree(tmp, ignore_errors=True)

    def test_only_one_backup_is_kept(self):
        import tempfile
        tmp = tempfile.mkdtemp()
        src = self._source(tmp, log_raw=True, max_raw_log_mb=0.001)
        for _ in range(3):
            for _ in range(200):
                src._write_raw("test", {"payload": "x" * 100})
            src.rotate_raw_log()
        files = sorted(p.name for p in Path(tmp).glob("raw.jsonl*"))
        self.assertLessEqual(len(files), 2, "mehr als eine Sicherung")
        self.assertNotIn("raw.jsonl.2", files)
        shutil.rmtree(tmp, ignore_errors=True)

    def test_mqtt_source_can_write_raw_data(self):
        # Vorher rief die MQTT-Quelle einen Schreiber auf, den sie nicht
        # besass - jedes Ereignis endete im AttributeError.
        import tempfile
        from addonunit import config as cfgmod
        from addonunit.sources.mqtt import MqttSource
        tmp = tempfile.mkdtemp()
        cfg = cfgmod.load(None)
        src = dict(cfg["source"])
        src["log_raw"] = True
        src["raw_log_path"] = tmp + "/raw.jsonl"
        source = MqttSource(cfg, src, lambda e: None)
        source._write_raw("anpr/test", {"plate": "XX-H 500"})
        self.assertTrue(Path(tmp + "/raw.jsonl").exists())
        self.assertTrue(callable(source.rotate_raw_log))
        shutil.rmtree(tmp, ignore_errors=True)


class TestHealthEndpoint(unittest.TestCase):
    """/healthz soll eine sterbende Karte verraten. "ok" allein hat beim
    Kundengeraet eine Woche lang nichts gemeldet, obwohl nichts mehr
    gespeichert wurde."""

    def setUp(self):
        import tempfile
        from ampel_shim import build
        from addonunit.web.app import create_app
        self.tmp = tempfile.mkdtemp()
        self.ctrl, self.store = build(self.tmp)
        self.ctrl.config["web"]["auth_enabled"] = False
        app = create_app(self.ctrl, self.ctrl.config)
        app.config["TESTING"] = True
        self.client = app.test_client()

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_healthy_device_reports_ok(self):
        data = self.client.get("/healthz").get_json()
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["problems"], [])

    def test_last_write_is_reported(self):
        self.ctrl.set_occupancy(4)
        self.ctrl._persist()
        data = self.client.get("/healthz").get_json()
        self.assertIsNotNone(data["storage"]["last_write"])
        self.assertGreater(data["storage"]["writes"], 0)

    def test_free_space_is_reported(self):
        data = self.client.get("/healthz").get_json()
        self.assertIsNotNone(data["storage"]["free_mb"])

    def test_last_event_field_exists(self):
        self.assertIn("last_event", self.client.get("/healthz").get_json())

    def test_write_error_turns_status_red(self):
        self.store.write_error = "attempt to write a readonly database"
        response = self.client.get("/healthz")
        self.assertEqual(response.status_code, 503)
        data = response.get_json()
        self.assertEqual(data["status"], "fehler")
        self.assertIn("speicher", data["problems"])

    def test_mock_fallback_turns_status_red(self):
        self.ctrl.hardware_fallback = "lgpio fehlt"
        self.assertIn("hardware",
                      self.client.get("/healthz").get_json()["problems"])

    def test_storage_is_part_of_the_state(self):
        state = self.ctrl.state()
        for key in ("writes", "last_write", "write_error", "free_mb"):
            self.assertIn(key, state["storage"])

    def test_frontend_shows_the_write_error(self):
        html = (Path(__file__).resolve().parents[1]
                / "addonunit/web/static/index.html").read_text(encoding="utf-8")
        self.assertIn('id="store-note"', html)
        self.assertIn("write_error", html)


class TestUpdateScript(unittest.TestCase):
    """Beim Einrichten des zweiten Geraets lief update.sh in /opt/addonunit
    und meldete nur 'Kein git-Klon', ohne zu sagen, was zu tun ist. Dahinter
    lag die gefaehrlichere Falle: ein frischer Klon ist immer schon aktuell,
    das Skript haette Erfolg gemeldet und nichts installiert."""

    def setUp(self):
        self.script = (Path(__file__).resolve().parents[1]
                       / "deploy/update.sh").read_text(encoding="utf-8")

    def test_script_is_syntactically_valid(self):
        import subprocess
        path = Path(__file__).resolve().parents[1] / "deploy/update.sh"
        self.assertEqual(
            subprocess.run(["bash", "-n", str(path)]).returncode, 0)

    def test_missing_clone_names_the_way_out(self):
        hint = self.script.split("if [[ ! -d .git ]]")[1].split("\nfi\n")[0]
        self.assertIn("git clone", hint)
        self.assertIn("REPO_URL", hint)

    def test_repo_url_is_defined(self):
        self.assertIn("REPO_URL=", self.script)
        self.assertIn("Add-On-Unit", self.script)

    def test_install_target_is_explained(self):
        hint = self.script.split("if [[ ! -d .git ]]")[1].split("\nfi\n")[0]
        self.assertIn("/opt/addonunit", hint)

    def test_installed_revision_decides_not_only_the_pull(self):
        # Der entscheidende Vergleich ist REVISION der Installation gegen
        # HEAD des Klons - sonst bleibt alter Code auf dem Geraet.
        self.assertIn("REVISION", self.script)
        self.assertIn('"$INSTALLED" == "$NEW"', self.script)

    def test_fresh_clone_does_not_report_success_without_installing(self):
        block = self.script.split('if [[ "$OLD" == "$NEW" ]]')[1]
        early_exit = block.split("\nfi\n")[0]
        # Ein exit 0 darf nur fallen, wenn auch die Installation den Stand hat.
        self.assertIn("INSTALLED", early_exit.split("exit 0")[0])

    def test_install_is_reached_when_clone_is_current(self):
        # Nach dem OLD==NEW-Block muss die Installation folgen, nicht enden.
        after = self.script.split('if [[ "$OLD" == "$NEW" ]]')[1]
        self.assertIn("install.sh", after)

    def test_diff_output_is_skipped_without_changes(self):
        # git log OLD..NEW ist bei gleichem Stand leer - kein Grund, es
        # trotzdem aufzurufen und einen leeren Block zu drucken.
        self.assertIn('if [[ "$OLD" != "$NEW" ]]', self.script)


class TestUnparsedPayloadIsVisible(unittest.TestCase):
    """Beim zweiten Geraet kam alles an, nur passten die Feldpfade nicht zur
    Arvoo-Firmware. parse() sucht das Kennzeichen zuerst und brach ab, bevor
    es die MAC ansah - die Kamera registrierte sich also nie. Fuer den
    Monteur sah das aus wie 'nichts kommt an'. Dasselbe Muster wie die stille
    SD-Karte: das Geraet weiss es, sagt es aber nicht."""

    ARVOO = {
        "camera": {"serial": "aa:bb:cc:dd:ee:01"},
        "object": {"licensePlate": {"textNormalized": "XX-T 123",
                                    "confidence": 906}},
        "velocity": {"direction": "S"},
    }

    def setUp(self):
        import tempfile
        from ampel_shim import build
        self.tmp = tempfile.mkdtemp()
        self.ctrl, self.store = build(self.tmp)

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _mapper(self, **over):
        from addonunit import config as cfgmod
        from addonunit.sources.mapping import PayloadMapper
        cfg = dict(cfgmod.load(None)["mqtt"])
        cfg.update(over)
        return PayloadMapper(cfg, self.ctrl.cameras)

    def test_camera_registers_even_when_the_plate_path_is_wrong(self):
        # Entscheidend: die Kamera muss sichtbar werden, auch wenn das
        # Kennzeichen nicht gefunden wird. Sonst sucht man im Netzwerk,
        # waehrend es eine Konfigurationssache ist.
        mapper = self._mapper(plate_path="gibtsnicht",
                              mac_path="camera.serial")
        self.assertIsNone(mapper.parse(self.ARVOO))
        macs = [c.mac for c in self.store.list_cameras()]
        self.assertEqual(len(macs), 1, "Kamera muss registriert sein")

    def test_reason_is_reported(self):
        mapper = self._mapper(plate_path="gibtsnicht",
                              mac_path="camera.serial")
        mapper.parse(self.ARVOO)
        self.assertIn("gibtsnicht", mapper.last_problem)

    def test_available_keys_are_offered(self):
        # Die vorhandenen Schluessel sind der Hinweis, der die Suche beendet.
        mapper = self._mapper(plate_path="gibtsnicht",
                              mac_path="camera.serial")
        mapper.parse(self.ARVOO)
        self.assertIn("object", " ".join(mapper.last_keys))

    def test_arvoo_payload_works_with_the_defaults(self):
        # Das Geraet wird ausschliesslich mit Arvoo-Kameras gebaut, also
        # muessen die Vorgaben dazu passen.
        mapper = self._mapper()
        camera = self.ctrl.cameras
        mapper.parse(self.ARVOO)              # registriert die Kamera
        cam = self.store.list_cameras()[0]
        self.store.update_camera(cam.id, direction="in")
        camera.invalidate()
        event = mapper.parse(self.ARVOO)
        self.assertIsNotNone(event, "Arvoo-JSON muss ohne Umbau passen")
        self.assertEqual(event.plate, "XXT123")

    def test_confidence_is_read_from_the_arvoo_path(self):
        mapper = self._mapper()
        mapper.parse(self.ARVOO)
        cam = self.store.list_cameras()[0]
        self.store.update_camera(cam.id, direction="in")
        self.ctrl.cameras.invalidate()
        event = mapper.parse(self.ARVOO)
        self.assertAlmostEqual(event.confidence, 0.906, places=3)

    def test_problem_is_cleared_after_a_good_event(self):
        mapper = self._mapper(mac_path="camera.serial")
        mapper.parse({"nonsense": 1})
        self.assertTrue(mapper.last_problem)
        mapper.parse(self.ARVOO)
        cam = self.store.list_cameras()[0]
        self.store.update_camera(cam.id, direction="in")
        self.ctrl.cameras.invalidate()
        mapper.parse(self.ARVOO)
        self.assertEqual(mapper.last_problem, "")

    def test_source_status_carries_the_problem(self):
        import tempfile
        from addonunit import config as cfgmod
        from addonunit.sources.http import HttpSource
        cfg = cfgmod.load(None)
        cfg["mqtt"]["plate_path"] = "gibtsnicht"
        src = HttpSource(cfg["mqtt"], cfg["source"],
                         self.ctrl.handle_event, registry=self.ctrl.cameras)
        src.handle(self.ARVOO, source="/api/lpr/einfahrt")
        status = src.status()
        self.assertIn("gibtsnicht", status["last_problem"])
        self.assertTrue(status["last_keys"])

    def test_frontend_shows_the_parse_problem(self):
        html = (Path(__file__).resolve().parents[1]
                / "addonunit/web/static/index.html").read_text(encoding="utf-8")
        self.assertIn("last_problem", html)
        self.assertIn('id="parse-note"', html)

    def test_example_config_does_not_freeze_the_field_paths(self):
        """Eine ausgeschriebene Zeile in der Vorlage ueberstimmt den Code fuer
        immer: install.sh kopiert die Vorlage einmal nach config.yaml und
        fasst sie danach nie wieder an. So lief ein Geraet mit den alten
        geratenen Pfaden weiter, obwohl der Code es besser wusste - und kein
        Update konnte das heilen. Die Pfade gehoeren deshalb in den Code."""
        text = (Path(__file__).resolve().parents[1]
                / "config.example.yaml").read_text(encoding="utf-8")
        for key in ("plate_path", "mac_path", "confidence_path"):
            active = [ln for ln in text.splitlines()
                      if ln.strip().startswith(key + ":")]
            self.assertEqual(active, [],
                             f"{key} darf in der Vorlage nicht gesetzt sein")

    def test_defaults_are_arvoo(self):
        from addonunit import config as cfgmod
        mqtt = cfgmod.load(None)["mqtt"]
        self.assertIn("licensePlate", mqtt["plate_path"])
        self.assertEqual(mqtt["mac_path"], "camera.serial")

    def test_example_config_still_documents_the_paths(self):
        # Auskommentiert, aber auffindbar - sonst weiss niemand mehr, dass es
        # die Schalter gibt.
        text = (Path(__file__).resolve().parents[1]
                / "config.example.yaml").read_text(encoding="utf-8")
        self.assertIn("plate_path", text)
        self.assertIn("camera.serial", text)


class TestConfigMigration(unittest.TestCase):
    """Jede Anlage, die mit der alten Vorlage aufgebaut wurde, hat die
    geratenen Feldpfade in ihrer config.yaml - und die ueberstimmen den Code
    dauerhaft, weil install.sh config.yaml nie anfasst. Das laesst sich nicht
    von Hand auf jedem Geraet nachziehen, also macht es die Installation."""

    def setUp(self):
        import tempfile
        self.tmp = tempfile.mkdtemp()
        self.path = Path(self.tmp) / "config.yaml"
        self.script = (Path(__file__).resolve().parents[1]
                       / "deploy/migrate_config.py")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self):
        import subprocess
        return subprocess.run(
            ["python3", "-I", str(self.script), str(self.path)],
            capture_output=True, text=True)

    def _write(self, text):
        self.path.write_text(text, encoding="utf-8")

    def test_guessed_paths_are_commented_out(self):
        self._write('mqtt:\n  plate_path: "plate"\n  mac_path: "mac"\n')
        self._run()
        text = self.path.read_text(encoding="utf-8")
        for line in text.splitlines():
            stripped = line.strip()
            self.assertFalse(stripped.startswith("plate_path:"), line)
            self.assertFalse(stripped.startswith("mac_path:"), line)

    def test_a_backup_is_kept(self):
        self._write('mqtt:\n  plate_path: "plate"\n')
        self._run()
        backups = list(Path(self.tmp).glob("config.yaml.*"))
        self.assertTrue(backups, "Sicherung muss angelegt werden")
        self.assertIn("plate_path", backups[0].read_text(encoding="utf-8"))

    def test_individual_paths_are_never_touched(self):
        # Entscheidend: eine Anlage mit einer anderen Kamera darf nicht
        # stillschweigend auf Arvoo umgestellt werden.
        self._write('mqtt:\n  plate_path: "results.0.kennzeichen"\n')
        self._run()
        self.assertIn('results.0.kennzeichen',
                      self.path.read_text(encoding="utf-8"))
        line = [ln for ln in self.path.read_text(encoding="utf-8").splitlines()
                if "results.0.kennzeichen" in ln][0]
        self.assertFalse(line.strip().startswith("#"), "darf nicht deaktiviert werden")

    def test_arvoo_paths_are_left_alone(self):
        # Schon richtig gesetzt - unveraendert lassen, aber auch nicht stoeren.
        before = ('mqtt:\n'
                  '  plate_path: "object.licensePlate.textNormalized"\n')
        self._write(before)
        self._run()
        self.assertEqual(self.path.read_text(encoding="utf-8"), before)

    def test_nothing_to_do_leaves_the_file_byte_identical(self):
        before = 'site:\n  name: "Testanlage"\n  capacity: 42\n'
        self._write(before)
        self._run()
        self.assertEqual(self.path.read_text(encoding="utf-8"), before)
        self.assertEqual(list(Path(self.tmp).glob("config.yaml.*")), [])

    def test_everything_else_survives(self):
        self._write('site:\n  name: "Meine Anlage"\n  capacity: 77\n'
                    'mqtt:\n  plate_path: "plate"\n'
                    'web:\n  password: "geheim"\n')
        self._run()
        text = self.path.read_text(encoding="utf-8")
        self.assertIn('capacity: 77', text)
        self.assertIn('"Meine Anlage"', text)
        self.assertIn('"geheim"', text)

    def test_it_is_idempotent(self):
        self._write('mqtt:\n  plate_path: "plate"\n')
        self._run()
        once = self.path.read_text(encoding="utf-8")
        self._run()
        self.assertEqual(self.path.read_text(encoding="utf-8"), once)

    def test_result_is_valid_yaml_and_loads(self):
        import yaml
        self._write('site:\n  name: "A"\nmqtt:\n  plate_path: "plate"\n'
                    '  mac_path: "mac"\n  topic: "anpr/#"\n')
        self._run()
        data = yaml.safe_load(self.path.read_text(encoding="utf-8"))
        self.assertEqual(data["mqtt"]["topic"], "anpr/#")
        self.assertNotIn("plate_path", data["mqtt"])

    def test_missing_file_is_not_an_error(self):
        # Bei einer Erstinstallation gibt es noch keine config.yaml.
        result = self._run()
        self.assertEqual(result.returncode, 0)

    def test_install_script_runs_the_migration(self):
        script = (Path(__file__).resolve().parents[1]
                  / "deploy/install.sh").read_text(encoding="utf-8")
        self.assertIn("migrate_config.py", script)

    def test_migration_runs_after_config_is_in_place(self):
        script = (Path(__file__).resolve().parents[1]
                  / "deploy/install.sh").read_text(encoding="utf-8")
        self.assertLess(script.index('cp "$TARGET/config.example.yaml"'),
                        script.index("migrate_config.py"))


class TestSettingsSurviveRestart(unittest.TestCase):
    """Was vor Ort eingestellt wird, muss einen Neustart ueberleben. Die
    Stellplatzanzahl sprang nach jedem Neustart auf den Vorlagenwert zurueck:
    set_capacity() schrieb nur in den Speicher, und _restore() holt die
    Kapazitaet bewusst aus der Konfiguration statt aus dem Zustandsabbild.
    Das Tastermenue am Geraet machte es richtig, die Oberflaeche nicht -
    zwei Wege zum selben Wert, einer davon vergesslich."""

    def setUp(self):
        import tempfile
        self.tmp = tempfile.mkdtemp()
        self.db = self.tmp + "/r.db"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _boot(self):
        """Geraet starten - wie beim echten Start mit frischer Konfiguration
        aus der Datei und den vor Ort gesetzten Werten darueber."""
        from addonunit import config as cfgmod
        from addonunit.controller import Controller
        from addonunit.hardware.mock import MockHardware
        from addonunit.store import Store
        cfg = cfgmod.load(None)
        cfg["storage"]["database"] = self.db
        store = Store(self.db)
        hw = MockHardware(verbose=False)
        hw.start()
        ctrl = Controller(cfg, hw, store)
        ctrl._restore()
        return ctrl, store

    def test_capacity_from_the_web_interface_survives(self):
        ctrl, store = self._boot()
        default = ctrl.occupancy.capacity
        ctrl.set_capacity(45)
        store.close()

        ctrl2, store2 = self._boot()
        self.assertNotEqual(45, default, "Testwert muss sich unterscheiden")
        self.assertEqual(ctrl2.occupancy.capacity, 45)
        store2.close()

    def test_capacity_from_the_buttons_survives(self):
        # Dieser Weg war schon richtig - festhalten, damit er so bleibt.
        ctrl, store = self._boot()
        ctrl.handle_button("both", "hold")
        ctrl.setup_capacity = 33
        ctrl._leave_setup(save=True)
        store.close()

        ctrl2, store2 = self._boot()
        self.assertEqual(ctrl2.occupancy.capacity, 33)
        store2.close()

    def test_gate_settings_survive(self):
        ctrl, store = self._boot()
        ctrl.set_gate_settings(pulse_seconds=2.5, open_on="out",
                               open_for_all=True)
        store.close()

        ctrl2, store2 = self._boot()
        self.assertAlmostEqual(ctrl2.gate.pulse_seconds, 2.5)
        self.assertEqual(ctrl2.gate.open_on, "out")
        self.assertTrue(ctrl2.gate.open_for_all)
        store2.close()

    def test_thresholds_survive(self):
        ctrl, store = self._boot()
        ctrl.set_thresholds(red_below_free=3, release_at_free=8)
        store.close()

        ctrl2, store2 = self._boot()
        self.assertEqual(ctrl2.light.red_below_free, 3)
        self.assertEqual(ctrl2.light.release_at_free, 8)
        store2.close()

    def test_site_name_survives(self):
        ctrl, store = self._boot()
        ctrl.apply_settings({"site": {"name": "Parkplatz Nord"}})
        store.close()

        ctrl2, store2 = self._boot()
        self.assertEqual(ctrl2.site_name, "Parkplatz Nord")
        store2.close()

    def test_occupancy_survives_too(self):
        # Der Bestand darf durch die Kapazitaetsrettung nicht verloren gehen.
        ctrl, store = self._boot()
        ctrl.set_capacity(50)
        ctrl.set_occupancy(7)
        store.close()

        ctrl2, store2 = self._boot()
        self.assertEqual(ctrl2.occupancy.capacity, 50)
        self.assertEqual(ctrl2.occupancy.occupancy, 7)
        store2.close()

    def test_capacity_is_stored_as_a_setting_not_only_in_the_snapshot(self):
        # Der Unterschied ist wichtig: Einstellungen ueberleben auch ein
        # Zuruecksetzen des Zaehlers, das Zustandsabbild nicht.
        ctrl, store = self._boot()
        ctrl.set_capacity(60)
        overrides = store.load_state("settings_overrides") or {}
        self.assertEqual((overrides.get("site") or {}).get("capacity"), 60)
        store.close()

    def test_capacity_survives_a_counter_reset(self):
        ctrl, store = self._boot()
        ctrl.set_capacity(25)
        ctrl.reset("state")
        store.close()

        ctrl2, store2 = self._boot()
        self.assertEqual(ctrl2.occupancy.capacity, 25)
        store2.close()

    def test_every_setter_goes_through_the_settings_store(self):
        # Zwei Persistenzwege waren die Ursache. Jeder Setter, der die
        # Konfiguration aendert, muss den dauerhaften Weg nehmen.
        source = (Path(__file__).resolve().parents[1]
                  / "addonunit/controller.py").read_text(encoding="utf-8")
        for name in ("def set_capacity", "def set_thresholds",
                     "def set_gate_settings"):
            body = source.split(name)[1].split("\n    def ")[0]
            self.assertIn("self.settings.update", body,
                          f"{name} schreibt nicht dauerhaft")
