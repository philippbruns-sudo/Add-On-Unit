"""Persistenz in SQLite.

Zwei Aufgaben:

1. Zustand ueber Neustarts retten. Ein Reboot um 3 Uhr nachts darf den
   Belegungszaehler nicht auf null setzen.
2. Ereignisprotokoll, um im Nachhinein nachvollziehen zu koennen, warum der
   Zaehler abgewichen ist.

Kennzeichen sind personenbezogene Daten. ``retention_days`` loescht sie nach
Ablauf; die aggregierten Zaehlerstaende bleiben davon unberuehrt.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .models import Decision, Direction, PlateEvent

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         TEXT    NOT NULL,
    plate      TEXT    NOT NULL,
    direction  TEXT    NOT NULL,
    camera     TEXT,
    confidence REAL,
    accepted   INTEGER NOT NULL,
    reason     TEXT    NOT NULL,
    occupancy  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);

CREATE TABLE IF NOT EXISTS state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS counters (
    day       TEXT PRIMARY KEY,
    entered   INTEGER NOT NULL DEFAULT 0,
    left      INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS whitelist (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    plate       TEXT    NOT NULL UNIQUE,
    label       TEXT    NOT NULL DEFAULT '',
    note        TEXT    NOT NULL DEFAULT '',
    active      INTEGER NOT NULL DEFAULT 1,
    valid_from  TEXT,
    valid_until TEXT,
    created_at  TEXT    NOT NULL,
    last_used   TEXT,
    use_count   INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS cameras (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    mac         TEXT    NOT NULL UNIQUE,
    name        TEXT    NOT NULL DEFAULT '',
    direction   TEXT,
    active      INTEGER NOT NULL DEFAULT 1,
    note        TEXT    NOT NULL DEFAULT '',
    first_seen  TEXT,
    last_seen   TEXT,
    last_plate  TEXT    NOT NULL DEFAULT '',
    event_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS gate_log (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    ts     TEXT    NOT NULL,
    plate  TEXT    NOT NULL DEFAULT '',
    label  TEXT    NOT NULL DEFAULT '',
    opened INTEGER NOT NULL,
    reason TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_gate_ts ON gate_log(ts);
"""


class Store:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        # WAL ueberlebt einen harten Stromausfall deutlich besser als der
        # Standardmodus - bei einer Anlage ohne USV nicht unwichtig.

        # Schreibstatistik. Ein Seriengeraet laeuft Monate durch; wenn die
        # Karte stirbt, muss nachvollziehbar sein, wie viel geschrieben wurde
        # und wann der letzte Schreibvorgang gelang.
        self.writes = 0
        self.last_write: datetime | None = None
        self.write_error = ""
        self.write_errors = 0
        # Letzter geschriebener Zustandswert je Schluessel. Nur damit laesst
        # sich erkennen, ob ein save_state ueberhaupt etwas aendert - ohne
        # diesen Vergleich schrieb das Geraet rund 90.000 Mal im Monat
        # denselben Wert auf die Karte.
        self._state_cache: dict[str, str] = {}

        with self._lock:
            self._conn.executescript(SCHEMA)
            self._commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------ #
    # Schreiben
    # ------------------------------------------------------------------ #

    def _commit(self) -> bool:
        """Schreibt und meldet Fehler, statt sie zu verschlucken.

        Eine sterbende SD-Karte zeigt sich zuerst als read-only gemountetes
        Dateisystem. Genau das hat beim Kundengeraet eine Woche lang niemand
        bemerkt, weil die Ausnahme in einem Sammel-except landete. Deshalb
        wird der Fehler hier festgehalten und vom Controller auf Display und
        Oberflaeche gebracht.

        Aufrufer haelt ``self._lock``.
        """
        try:
            self._conn.commit()
        except sqlite3.Error as exc:
            self.write_errors += 1
            self.write_error = str(exc)
            log.error("=" * 60)
            log.error("SCHREIBFEHLER IN DER DATENBANK: %s", exc)
            log.error("Datei: %s", self.path)
            log.error("Haeufig ist das Dateisystem read-only - die SD-Karte")
            log.error("ist dann meist defekt. Pruefen mit: mount | grep ' / '")
            log.error("=" * 60)
            try:
                self._conn.rollback()
            except sqlite3.Error:
                pass
            return False
        self.writes += 1
        self.last_write = datetime.now(timezone.utc)
        if self.write_error:
            log.warning("Datenbank wieder beschreibbar")
            self.write_error = ""
        return True

    def storage_health(self) -> dict[str, Any]:
        """Kennzahlen fuer /healthz und das Frontend."""
        free_mb = None
        try:
            import shutil as _sh
            free_mb = round(_sh.disk_usage(self.path.parent).free / 1048576, 1)
        except OSError:
            pass
        size_mb = None
        try:
            size_mb = round(self.path.stat().st_size / 1048576, 2)
        except OSError:
            pass
        return {
            "writes": self.writes,
            "last_write": self.last_write.isoformat() if self.last_write else None,
            "write_error": self.write_error,
            "write_errors": self.write_errors,
            "free_mb": free_mb,
            "database_mb": size_mb,
        }

    # ------------------------------------------------------------------ #

    def record(self, event: PlateEvent, decision: Decision) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO events (ts, plate, direction, camera, confidence,"
                " accepted, reason, occupancy) VALUES (?,?,?,?,?,?,?,?)",
                (
                    event.ts.isoformat(),
                    event.plate,
                    event.direction.value,
                    event.camera,
                    event.confidence,
                    int(decision.accepted),
                    decision.reason,
                    decision.occupancy,
                ),
            )
            if decision.accepted:
                day = event.ts.astimezone().strftime("%Y-%m-%d")
                column = "entered" if event.direction is Direction.IN else "left"
                self._conn.execute(
                    "INSERT INTO counters (day, entered, left) VALUES (?,0,0)"
                    " ON CONFLICT(day) DO NOTHING",
                    (day,),
                )
                self._conn.execute(
                    f"UPDATE counters SET {column} = {column} + 1 WHERE day = ?",
                    (day,),
                )
            self._commit()

    def recent_events(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    def today(self) -> dict[str, int]:
        day = datetime.now().strftime("%Y-%m-%d")
        with self._lock:
            row = self._conn.execute(
                "SELECT entered, left FROM counters WHERE day = ?", (day,)
            ).fetchone()
        return {"entered": row["entered"], "left": row["left"]} if row else {
            "entered": 0, "left": 0}

    def history(self, days: int = 14) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT day, entered, left FROM counters"
                " ORDER BY day DESC LIMIT ?", (days,)
            ).fetchall()
        return [dict(r) for r in reversed(rows)]

    # ------------------------------------------------------------------ #

    def save_state(self, key: str, value: Any) -> bool:
        """Schreibt nur, wenn sich der Wert wirklich geaendert hat.

        Gibt zurueck, ob geschrieben wurde. Der Vergleich ist der eigentliche
        Schutz der SD-Karte: im Leerlauf aendert sich der Zustand minutenlang
        nicht, und ein unveraenderter Wert hat auf der Karte nichts verloren.
        """
        encoded = json.dumps(value, sort_keys=True)
        with self._lock:
            if self._state_cache.get(key) == encoded:
                return False
            self._conn.execute(
                "INSERT INTO state (key, value) VALUES (?,?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, encoded),
            )
            if not self._commit():
                # Nicht in den Cache aufnehmen - sonst gilt ein Wert als
                # geschrieben, der die Karte nie erreicht hat.
                return False
            self._state_cache[key] = encoded
            return True

    def load_state(self, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM state WHERE key = ?", (key,)
            ).fetchone()
        return json.loads(row["value"]) if row else default

    # ------------------------------------------------------------------ #

    # ------------------------------------------------------------------ #
    # Kameras
    # ------------------------------------------------------------------ #

    def list_cameras(self) -> list:
        from .cameras import Camera
        parse = lambda v: datetime.fromisoformat(v) if v else None  # noqa: E731
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM cameras ORDER BY direction IS NULL DESC,"
                " direction, name, mac").fetchall()
        return [Camera(id=r["id"], mac=r["mac"], name=r["name"],
                       direction=r["direction"], active=bool(r["active"]),
                       note=r["note"], event_count=r["event_count"],
                       first_seen=parse(r["first_seen"]),
                       last_seen=parse(r["last_seen"]),
                       last_plate=r["last_plate"]) for r in rows]

    def camera_rows(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM cameras ORDER BY direction IS NULL DESC,"
                " direction, name, mac").fetchall()
        return [dict(r) for r in rows]

    def add_camera(self, mac: str, name: str = "", direction: str | None = None,
                   active: bool = True, note: str = "") -> dict[str, Any]:
        from .cameras import normalise_mac
        key = normalise_mac(mac)
        if not key:
            raise ValueError("Ungueltige MAC-Adresse")
        if direction not in {"in", "out", None}:
            raise ValueError("Richtung muss 'in', 'out' oder leer sein")
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            self._conn.execute(
                "INSERT INTO cameras (mac, name, direction, active, note,"
                " first_seen) VALUES (?,?,?,?,?,?)"
                " ON CONFLICT(mac) DO UPDATE SET name=excluded.name,"
                " direction=excluded.direction, active=excluded.active,"
                " note=excluded.note",
                (key, name, direction, int(active), note, now))
            self._commit()
            row = self._conn.execute("SELECT * FROM cameras WHERE mac = ?",
                                     (key,)).fetchone()
        return dict(row)

    def update_camera(self, camera_id: int, **fields) -> bool:
        allowed = {"name", "direction", "active", "note"}
        sets, values = [], []
        for key, value in fields.items():
            if key not in allowed:
                continue
            if key == "active":
                value = int(bool(value))
            if key == "direction" and value not in {"in", "out", None}:
                raise ValueError("Richtung muss 'in', 'out' oder leer sein")
            sets.append(f"{key} = ?")
            values.append(value)
        if not sets:
            return False
        values.append(camera_id)
        with self._lock:
            cur = self._conn.execute(
                f"UPDATE cameras SET {', '.join(sets)} WHERE id = ?", values)
            self._commit()
        return cur.rowcount > 0

    def delete_camera(self, camera_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM cameras WHERE id = ?",
                                     (camera_id,))
            self._commit()
        return cur.rowcount > 0

    def touch_camera(self, mac: str, plate: str = "") -> None:
        from .cameras import normalise_mac
        with self._lock:
            self._conn.execute(
                "UPDATE cameras SET event_count = event_count + 1,"
                " last_seen = ?, last_plate = ? WHERE mac = ?",
                (datetime.now(timezone.utc).isoformat(), plate,
                 normalise_mac(mac)))
            self._commit()

    # ------------------------------------------------------------------ #
    # Whitelist fuer die Torsteuerung
    # ------------------------------------------------------------------ #

    def _to_entry(self, row) -> "WhitelistEntry":
        from .gate import WhitelistEntry
        parse = lambda v: datetime.fromisoformat(v) if v else None  # noqa: E731
        return WhitelistEntry(
            id=row["id"],
            plate=row["plate"],
            label=row["label"],
            note=row["note"],
            active=bool(row["active"]),
            valid_from=parse(row["valid_from"]),
            valid_until=parse(row["valid_until"]),
            use_count=row["use_count"],
            last_used=parse(row["last_used"]),
        )

    def list_whitelist(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM whitelist ORDER BY active DESC, label, plate"
            ).fetchall()
        return [dict(r) for r in rows]

    def find_whitelist(self, plate: str):
        """Eintrag zu einem Kennzeichen holen. Vergleich immer normalisiert."""
        from .models import normalise_plate
        key = normalise_plate(plate)
        if not key:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM whitelist WHERE plate = ?", (key,)
            ).fetchone()
        return self._to_entry(row) if row else None

    def add_whitelist(self, plate: str, label: str = "", note: str = "",
                      active: bool = True, valid_from: datetime | None = None,
                      valid_until: datetime | None = None) -> dict[str, Any]:
        from .models import normalise_plate
        key = normalise_plate(plate)
        if not key:
            raise ValueError("Kennzeichen darf nicht leer sein")
        with self._lock:
            self._conn.execute(
                "INSERT INTO whitelist (plate, label, note, active, valid_from,"
                " valid_until, created_at) VALUES (?,?,?,?,?,?,?)"
                " ON CONFLICT(plate) DO UPDATE SET label=excluded.label,"
                " note=excluded.note, active=excluded.active,"
                " valid_from=excluded.valid_from, valid_until=excluded.valid_until",
                (key, label, note, int(active),
                 valid_from.isoformat() if valid_from else None,
                 valid_until.isoformat() if valid_until else None,
                 datetime.now(timezone.utc).isoformat()),
            )
            self._commit()
            row = self._conn.execute(
                "SELECT * FROM whitelist WHERE plate = ?", (key,)).fetchone()
        return dict(row)

    def update_whitelist(self, entry_id: int, **fields) -> bool:
        allowed = {"label", "note", "active", "valid_from", "valid_until"}
        sets, values = [], []
        for key, value in fields.items():
            if key not in allowed:
                continue
            if key == "active":
                value = int(bool(value))
            elif key in {"valid_from", "valid_until"} and isinstance(value, datetime):
                value = value.isoformat()
            sets.append(f"{key} = ?")
            values.append(value)
        if not sets:
            return False
        values.append(entry_id)
        with self._lock:
            cur = self._conn.execute(
                f"UPDATE whitelist SET {', '.join(sets)} WHERE id = ?", values)
            self._commit()
        return cur.rowcount > 0

    def delete_whitelist(self, entry_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM whitelist WHERE id = ?", (entry_id,))
            self._commit()
        return cur.rowcount > 0

    def touch_whitelist(self, plate: str) -> None:
        from .models import normalise_plate
        with self._lock:
            self._conn.execute(
                "UPDATE whitelist SET use_count = use_count + 1, last_used = ?"
                " WHERE plate = ?",
                (datetime.now(timezone.utc).isoformat(), normalise_plate(plate)),
            )
            self._commit()

    def record_gate(self, plate: str, label: str, opened: bool,
                    reason: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO gate_log (ts, plate, label, opened, reason)"
                " VALUES (?,?,?,?,?)",
                (datetime.now(timezone.utc).isoformat(), plate, label,
                 int(opened), reason),
            )
            self._commit()

    def gate_log(self, limit: int = 40) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM gate_log ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------ #
    # Zuruecksetzen
    # ------------------------------------------------------------------ #

    def reset(self, scope: str) -> dict[str, int]:
        """Daten loeschen. Abgestuft, weil die Faelle verschieden sind.

        events   - Ereignis- und Torprotokoll leeren. Kennzeichen sind
                   personenbezogene Daten; nach einem Werkstatttest mit echten
                   Fahrzeugen muessen sie weg, bevor das Geraet ausgeliefert
                   wird. Whitelist, Kameras und Zaehlerstand bleiben.
        counters - zusaetzlich die Tagesstatistik
        state    - zusaetzlich Belegung und Betriebsart auf Anfang
        factory  - alles ausser der Geraetekennung: auch Whitelist und
                   Kameraliste. Fuer die Auslieferung an einen Kunden.

        Die Geraetekennung bleibt immer erhalten - sie identifiziert die
        Hardware, nicht die Daten darauf.
        """
        order = ["events", "counters", "state", "factory"]
        if scope not in order:
            raise ValueError(f"Unbekannter Umfang '{scope}'")
        level = order.index(scope)
        removed: dict[str, int] = {}

        with self._lock:
            cur = self._conn.execute("DELETE FROM events")
            removed["events"] = cur.rowcount
            cur = self._conn.execute("DELETE FROM gate_log")
            removed["gate_log"] = cur.rowcount

            if level >= 1:
                cur = self._conn.execute("DELETE FROM counters")
                removed["counters"] = cur.rowcount

            if level >= 2:
                cur = self._conn.execute(
                    "DELETE FROM state WHERE key IN ('occupancy','mode')")
                removed["state"] = cur.rowcount

            if level >= 3:
                cur = self._conn.execute("DELETE FROM whitelist")
                removed["whitelist"] = cur.rowcount
                cur = self._conn.execute("DELETE FROM cameras")
                removed["cameras"] = cur.rowcount
                # Einstellungen zuruecksetzen, aber die Geraetekennung retten
                row = self._conn.execute(
                    "SELECT value FROM state WHERE key = 'settings_overrides'"
                ).fetchone()
                keep = {}
                if row:
                    try:
                        data = json.loads(row["value"])
                        serial = (data.get("device") or {}).get("serial")
                        if serial:
                            keep = {"device": {"serial": serial}}
                    except (ValueError, AttributeError):
                        pass
                self._conn.execute(
                    "INSERT INTO state (key, value) VALUES ('settings_overrides', ?)"
                    " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (json.dumps(keep),))
                removed["settings"] = 1

            self._commit()
            # Speicher freigeben - sonst bleibt die Datei so gross wie vorher,
            # und geloeschte Kennzeichen stehen weiterhin in den Datenbloecken.
            self._conn.execute("VACUUM")
        return removed

    # ------------------------------------------------------------------ #

    def purge_personal_data(self, retention_days: int = 0,
                            retention_hours: float = 0) -> int:
        """Kennzeichen aelterer Ereignisse anonymisieren.

        Die Zeile bleibt fuer die Statistik erhalten, das Kennzeichen wird
        entfernt. Das ist der Kompromiss zwischen Nachvollziehbarkeit und
        Datensparsamkeit. ``retention_hours`` gewinnt, wenn beides gesetzt
        ist - die Stundenangabe ist die genauere.
        """
        hours = float(retention_hours) if retention_hours else retention_days * 24
        if hours <= 0:
            return 0
        cutoff = (datetime.now(timezone.utc)
                  - timedelta(hours=hours)).isoformat()
        with self._lock:
            # Erst zaehlen: eine UPDATE-Anweisung, die nichts trifft, kostet
            # trotzdem einen Schreibvorgang auf der Karte.
            pending = self._conn.execute(
                "SELECT COUNT(*) AS n FROM events WHERE ts < ? AND plate != ''",
                (cutoff,)).fetchone()["n"]
            if not pending:
                return 0
            cur = self._conn.execute(
                "UPDATE events SET plate = '' WHERE ts < ? AND plate != ''",
                (cutoff,),
            )
            self._commit()
            return cur.rowcount

    def anonymise_departed(self) -> int:
        """Kennzeichen leeren, sobald das Fahrzeug die Anlage verlassen hat.

        Solange ein Auto drinsteht, braucht die Zaehllogik sein Kennzeichen.
        Danach nicht mehr: dann ist es nur noch ein personenbezogenes Datum
        ohne Zweck. Die Zeile selbst bleibt stehen, damit das Protokoll
        nachvollziehbar bleibt.
        """
        with self._lock:
            # Kennzeichen, deren letztes angenommenes Ereignis eine Ausfahrt
            # war - das Fahrzeug ist dann weg.
            rows = self._conn.execute(
                "SELECT plate FROM events WHERE plate != '' AND accepted = 1"
                " GROUP BY plate"
                " HAVING MAX(CASE WHEN direction = 'in' THEN ts END) IS NULL"
                "     OR MAX(CASE WHEN direction = 'out' THEN ts END) >"
                "        MAX(CASE WHEN direction = 'in' THEN ts END)"
            ).fetchall()
            plates = [r["plate"] for r in rows]
            if not plates:
                return 0
            marks = ",".join("?" * len(plates))
            cur = self._conn.execute(
                f"UPDATE events SET plate = '' WHERE plate IN ({marks})",
                plates)
            self._commit()
            return cur.rowcount

    def trim_events(self, max_rows: int) -> int:
        """Protokoll auf die jungsten ``max_rows`` Zeilen begrenzen.

        Ohne Obergrenze waechst die Tabelle mit jedem Fahrzeug weiter. Auf
        einer befahrenen Anlage sind das ueber Monate hunderttausende Zeilen -
        Platz und Schreibverschleiss, die niemand liest. Die Tageszaehler in
        ``counters`` bleiben unberuehrt, die Statistik also vollstaendig.
        """
        if max_rows <= 0:
            return 0
        with self._lock:
            total = self._conn.execute(
                "SELECT COUNT(*) AS n FROM events").fetchone()["n"]
            if total <= max_rows:
                return 0
            cur = self._conn.execute(
                "DELETE FROM events WHERE id NOT IN"
                " (SELECT id FROM events ORDER BY id DESC LIMIT ?)",
                (max_rows,))
            self._commit()
            return cur.rowcount

    def trim_gate_log(self, max_rows: int) -> int:
        """Dasselbe fuer das Torprotokoll."""
        if max_rows <= 0:
            return 0
        with self._lock:
            total = self._conn.execute(
                "SELECT COUNT(*) AS n FROM gate_log").fetchone()["n"]
            if total <= max_rows:
                return 0
            cur = self._conn.execute(
                "DELETE FROM gate_log WHERE id NOT IN"
                " (SELECT id FROM gate_log ORDER BY id DESC LIMIT ?)",
                (max_rows,))
            self._commit()
            return cur.rowcount
