#!/usr/bin/env python3
"""Start der Add-On-Unit.

    python3 run.py                      # Vorgabewerte, Simulator, Mock-Hardware
    python3 run.py -c config.yaml       # mit eigener Konfiguration
    python3 run.py -c config.yaml --dry # Konfiguration nur pruefen
"""

from __future__ import annotations

import argparse
import logging
import signal
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from addonunit import version_string  # noqa: E402
from addonunit import config as config_module  # noqa: E402
from addonunit.controller import Controller  # noqa: E402
from addonunit.singleton import AlreadyRunning, SingleInstance  # noqa: E402
from addonunit.store import Store  # noqa: E402
from addonunit.web.app import create_app  # noqa: E402

log = logging.getLogger("main")


def setup_logging(cfg: dict) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if cfg.get("file"):
        Path(cfg["file"]).parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(cfg["file"], encoding="utf-8"))
    logging.basicConfig(
        level=getattr(logging, str(cfg.get("level", "INFO")).upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)-12s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=handlers,
    )
    logging.getLogger("werkzeug").setLevel(logging.WARNING)


def build_hardware(cfg: dict):
    driver = str(cfg.get("driver", "mock")).lower()
    if driver == "pi":
        from addonunit.hardware.pi import PiHardware
        address = cfg.get("lcd_address")
        if isinstance(address, str):
            address = int(address, 16)
        # cfg.get statt cfg[...]: eine aeltere config.yaml, in der ein Schluessel
        # fehlt, soll den Dienst nicht am Start hindern. Die Vorgaben stammen
        # aus addonunit/config.py und passen zur dokumentierten Verdrahtung.
        return PiHardware(
            relay_signal=int(cfg.get("relay_signal", 26)),
            relay_gate=int(cfg.get("relay_gate", 20)),
            relay_spare=int(cfg.get("relay_spare", 21)),
            button_a=int(cfg.get("button_a", 5)),
            button_b=int(cfg.get("button_b", 6)),
            fan_pin=cfg.get("fan_pin"),
            lcd_address=address,
            lcd_port=int(cfg.get("lcd_port", 1)),
            hold_seconds=float(cfg.get("hold_seconds", 2.0)),
            backlight_seconds=int(cfg.get("backlight_seconds", 60)),
            both_window=float(cfg.get("both_window", 0.25)),
            repeat_delay=float(cfg.get("repeat_delay", 0.6)),
            repeat_interval=float(cfg.get("repeat_interval", 0.30)),
            repeat_min_interval=float(cfg.get("repeat_min_interval", 0.05)),
        )
    from addonunit.hardware.mock import MockHardware
    return MockHardware()


def build_source(cfg: dict, controller: Controller):
    kind = str(cfg["source"].get("type", "simulator")).lower()
    if kind == "http":
        from addonunit.sources.http import HttpSource
        return HttpSource(cfg["mqtt"], cfg["source"], controller.handle_event,
                          registry=controller.cameras)
    if kind == "mqtt":
        from addonunit.sources.mqtt import MqttSource
        return MqttSource(cfg["mqtt"], cfg["source"], controller.handle_event,
                          registry=controller.cameras)
    from addonunit.sources.simulator import SimulatorSource
    return SimulatorSource(cfg["simulator"], cfg["source"], controller.handle_event)


def main() -> int:
    parser = argparse.ArgumentParser(description="Add-On-Unit Parkraumsteuerung")
    parser.add_argument("-c", "--config", help="Pfad zur YAML-Konfiguration")
    parser.add_argument("--dry", action="store_true",
                        help="nur Konfiguration pruefen und beenden")
    args = parser.parse_args()

    cfg = config_module.load(args.config)
    setup_logging(cfg["logging"])
    log.info("Add-On-Unit %s, Konfiguration: %s",
             version_string(), args.config or "Vorgabewerte")

    if cfg["web"].get("auth_enabled", True) and \
            cfg["web"].get("password") == "bitte-aendern":
        log.warning("Das Standardpasswort der Weboberflaeche ist noch gesetzt. "
                    "Vor einer Portfreigabe unbedingt aendern.")

    if args.dry:
        import json
        print(json.dumps(cfg, indent=2, ensure_ascii=False, default=str))
        return 0

    # Sperre setzen, BEVOR Hardware angefasst wird. Zwei Instanzen wuerden
    # sonst abwechselnd auf dasselbe Display schreiben - jede aus ihrer
    # eigenen Datenbank, mit widerspruechlichen Zahlen.
    lock = SingleInstance()
    try:
        lock.acquire()
    except AlreadyRunning:
        log.error("Es laeuft bereits eine Instanz. Diese wird nicht gestartet.")
        log.error("Laufende Prozesse:  ps aux | grep run.py")
        log.error("Dienst:             systemctl status addonunit")
        return 1

    store = Store(cfg["storage"]["database"])
    hardware = build_hardware(cfg["hardware"])
    hardware_fallback = ""
    try:
        hardware.start()
    except Exception as exc:  # noqa: BLE001
        log.exception("Hardware nicht initialisierbar")
        # Teilweise belegte Pins wieder freigeben, sonst bleiben die
        # Relaisausgaenge dieses Prozesses haengen.
        try:
            hardware.stop()
        except Exception:  # noqa: BLE001
            pass

        hardware_fallback = str(exc) or exc.__class__.__name__
        log.error("=" * 62)
        log.error("GERAET LAEUFT IM MOCK-MODUS - Display und Relais sind TOT.")
        log.error("Grund: %s", hardware_fallback)
        log.error("Haeufigste Ursache: gpiozero findet keinen Pin-Treiber.")
        log.error("Pruefen mit:  %s -c 'import lgpio'", sys.executable)
        log.error("Beheben mit:  %s -m pip install lgpio", sys.executable)
        log.error("Die Weboberflaeche bleibt erreichbar, um das zu sehen.")
        log.error("=" * 62)

        from addonunit.hardware.mock import MockHardware
        hardware = MockHardware()
        hardware.start()

    controller = Controller(cfg, hardware, store)
    controller.hardware_fallback = hardware_fallback
    source = build_source(cfg, controller)
    controller.source = source

    if str(cfg["source"].get("type")).lower() == "simulator" and \
            not isinstance(hardware, type(None)) and \
            hardware.__class__.__name__ == "PiHardware":
        log.error("ACHTUNG: Simulator mit echter Hardware - die Relais schalten "
                  "nach erfundenen Fahrzeugen. Nur zum Test der Verdrahtung!")

    controller.start()
    source.start()

    # Einmal direkt nach dem Start aufraeumen, danach laufend im Sekundentakt
    # des Controllers. Nur beim Start reichte nicht: ein Seriengeraet startet
    # monatelang nicht neu.
    controller._cleanup_storage()

    stopping = False

    def shutdown(signum, frame):  # noqa: ARG001
        nonlocal stopping
        if stopping:
            return
        stopping = True
        log.info("Beende...")
        source.stop()
        controller.stop()
        store.close()
        lock.release()
        sys.exit(0)

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    app = create_app(controller, cfg)
    web = cfg["web"]
    log.info("Weboberflaeche auf http://%s:%s", web["host"], web["port"])
    try:
        from waitress import serve
        serve(app, host=web["host"], port=int(web["port"]), threads=6)
    except ImportError:
        log.warning("waitress nicht installiert - nutze den Flask-Entwicklungs"
                    "server. Fuer den Dauerbetrieb: pip install waitress")
        app.run(host=web["host"], port=int(web["port"]), threaded=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
