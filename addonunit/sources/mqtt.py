"""Kamera-Ereignisse ueber MQTT.

Das JSON-Schema der Kamera ist nicht fest verdrahtet, sondern ueber Pfade in
der Config abgebildet. Grund: Arvoo/SmartSys liefert je nach Firmware und
Konfiguration unterschiedliche Strukturen, und ein fest kodierter Parser
faellt beim naechsten Firmware-Update um.

Vorgehen bei der Inbetriebnahme:

1. ``log_raw: true`` lassen und den Dienst starten
2. ein Auto durchfahren lassen
3. in ``data/raw_events.jsonl`` nachsehen, wie die Kamera das Ereignis
   tatsaechlich aufbaut
4. ``plate_path`` / ``direction_path`` in der Config darauf anpassen
"""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Any, Callable

from ..models import PlateEvent, utcnow
from .mapping import PayloadMapper

log = logging.getLogger("source.mqtt")


class MqttSource:
    def __init__(
        self,
        settings: dict[str, Any],
        source_settings: dict[str, Any],
        on_event: Callable[[PlateEvent], None],
        registry=None,
    ) -> None:
        self.cfg = settings
        self.mapper = PayloadMapper(settings, registry)
        self.on_event = on_event
        self.log_raw = source_settings.get("log_raw", True)
        self.raw_path = Path(source_settings.get(
            "raw_log_path", "data/raw_events.jsonl"))
        self._client = None
        self._thread: threading.Thread | None = None
        self._raw_lock = threading.Lock()
        self.connected = False
        self.last_message: datetime | None = None
        self.message_count = 0
        self.parse_failures = 0

    # ------------------------------------------------------------------ #

    def start(self) -> None:
        try:
            import paho.mqtt.client as mqtt
        except ImportError as exc:  # pragma: no cover
            raise RuntimeError(
                "paho-mqtt fehlt. Installation: pip install paho-mqtt"
            ) from exc

        try:
            client = mqtt.Client(
                mqtt.CallbackAPIVersion.VERSION2,
                client_id=self.cfg.get("client_id", "addonunit"),
            )
        except AttributeError:  # paho < 2.0
            client = mqtt.Client(client_id=self.cfg.get("client_id", "addonunit"))

        if self.cfg.get("username"):
            client.username_pw_set(self.cfg["username"], self.cfg.get("password"))

        client.on_connect = self._on_connect
        client.on_disconnect = self._on_disconnect
        client.on_message = self._on_message
        # Bei Netzwerkausfall selbstaendig neu verbinden, mit wachsender
        # Wartezeit. Ohne das steht der Dienst nach einem Switch-Neustart still.
        client.reconnect_delay_set(min_delay=1, max_delay=60)

        self._client = client
        client.connect_async(
            self.cfg.get("host", "127.0.0.1"),
            int(self.cfg.get("port", 1883)),
            int(self.cfg.get("keepalive", 60)),
        )
        client.loop_start()
        log.info("MQTT verbindet zu %s:%s, Topic %s",
                 self.cfg.get("host"), self.cfg.get("port"), self.cfg.get("topic"))

    def stop(self) -> None:
        if self._client is not None:
            self._client.loop_stop()
            self._client.disconnect()

    # ------------------------------------------------------------------ #

    def _on_connect(self, client, userdata, flags, reason_code, properties=None):
        ok = getattr(reason_code, "is_failure", None)
        failed = ok if isinstance(ok, bool) else (reason_code != 0)
        if failed:
            log.error("MQTT-Verbindung abgelehnt: %s", reason_code)
            return
        self.connected = True
        topic = self.cfg.get("topic", "anpr/#")
        client.subscribe(topic, qos=1)
        log.info("MQTT verbunden, abonniert: %s", topic)

    def _on_disconnect(self, client, userdata, *args):
        self.connected = False
        log.warning("MQTT-Verbindung verloren, versuche erneut")

    def _on_message(self, client, userdata, message):
        self.message_count += 1
        self.last_message = utcnow()
        try:
            payload = json.loads(message.payload.decode("utf-8", "replace"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            self.parse_failures += 1
            log.warning("Nachricht auf %s ist kein JSON", message.topic)
            return

        self._write_raw(message.topic, payload)

        event = self.parse(payload, topic=message.topic)
        if event is None:
            self.parse_failures += 1
            return
        try:
            self.on_event(event)
        except Exception:  # noqa: BLE001
            log.exception("Fehler beim Verarbeiten eines Ereignisses")

    # ------------------------------------------------------------------ #

    def parse(self, payload: Any, topic: str = "") -> PlateEvent | None:
        return self.mapper.parse(payload, source=topic)

    def status(self) -> dict[str, Any]:
        return {
            "type": "mqtt",
            "connected": self.connected,
            "messages": self.message_count,
            "parse_failures": self.parse_failures,
            "last_message": self.last_message.isoformat()
            if self.last_message else None,
        }


