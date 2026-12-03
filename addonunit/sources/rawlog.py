"""Rohdatenmitschnitt der Kameraquellen.

Gemeinsam fuer HTTP und MQTT, damit es nur eine Stelle gibt, die auf die
SD-Karte schreibt. Vorher hatte nur die HTTP-Quelle einen Schreiber; die
MQTT-Quelle rief ihn auf, ohne ihn zu besitzen, und verlor dadurch jedes
Ereignis mit einem AttributeError.

Der Mitschnitt ist ein Einrichtungswerkzeug: er zeigt, wie eine neue Kamera
ihr JSON aufbaut. Im Dauerbetrieb hat er nichts zu suchen - jede Nachricht
ist eine Zeile auf der Karte. Deshalb ist er ab Werk aus und rotiert, falls
ihn jemand eingeschaltet vergisst.
"""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Any

from ..models import utcnow

log = logging.getLogger(__name__)


class RawLogMixin:
    """Erwartet ``log_raw``, ``raw_path`` und ``max_raw_mb`` auf der Instanz."""

    def _setup_raw_log(self, source_settings: dict) -> None:
        self.log_raw = bool(source_settings.get("log_raw", False))
        self.raw_path = Path(source_settings.get(
            "raw_log_path", "data/raw_events.jsonl"))
        self.max_raw_mb = float(source_settings.get("max_raw_log_mb", 5))
        self._raw_lock = threading.Lock()

    def _write_raw(self, source: str, payload: Any) -> None:
        if not self.log_raw:
            return
        try:
            self.raw_path.parent.mkdir(parents=True, exist_ok=True)
            line = json.dumps({"received": utcnow().isoformat(),
                               "source": source, "payload": payload},
                              ensure_ascii=False)
            with self._raw_lock, self.raw_path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except Exception:  # noqa: BLE001
            log.debug("Rohdaten nicht schreibbar", exc_info=True)

    def rotate_raw_log(self) -> bool:
        """Mitschnitt bei Ueberschreitung durch eine Sicherung ersetzen.

        Eine Sicherung bleibt stehen, damit ein Fehlerbild nicht verloren
        geht; alles Aeltere wird verworfen.
        """
        if self.max_raw_mb <= 0:
            return False
        try:
            if not self.raw_path.exists():
                return False
            if self.raw_path.stat().st_size < self.max_raw_mb * 1048576:
                return False
            backup = self.raw_path.with_suffix(self.raw_path.suffix + ".1")
            with self._raw_lock:
                backup.unlink(missing_ok=True)
                self.raw_path.rename(backup)
            log.warning("Rohdatenmitschnitt hat %g MB erreicht und wurde "
                        "rotiert (%s). Fuer den Dauerbetrieb log_raw "
                        "abschalten.", self.max_raw_mb, backup.name)
            return True
        except OSError:
            log.debug("Rohdaten nicht rotierbar", exc_info=True)
            return False
