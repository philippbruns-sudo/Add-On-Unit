"""Weboberflaeche und JSON-Schnittstelle.

Flask statt FastAPI, weil hier kein async gebraucht wird und eine Abhaengigkeit
weniger auf einem Geraet, das jahrelang unbeaufsichtigt laufen soll, ein echter
Vorteil ist.

Zur Absicherung: Diese Oberflaeche zeigt Kennzeichen an. Wenn sie ueber eine
Portfreigabe aus dem Internet erreichbar ist, gehoert zwingend HTTPS davor
(Caddy oder nginx als Reverse Proxy) - Basic Auth allein ueberträgt das
Passwort im Klartext.
"""

from __future__ import annotations

import json
import logging
import secrets
from functools import wraps
from pathlib import Path

from flask import Flask, Response, jsonify, request, send_from_directory

from .. import __build__, __revision__, __version__
from ..gate import clean_plate, parse_date
from ..models import Mode, utcnow

log = logging.getLogger("web")
STATIC = Path(__file__).parent / "static"


def create_app(controller, config: dict) -> Flask:
    web_cfg = config["web"]
    app = Flask(__name__, static_folder=None)
    app.config["JSON_SORT_KEYS"] = False
    # Kameras schicken Kennzeichenbilder mit. Eine zu enge Grenze fuehrt zu
    # 413-Antworten, woraufhin die Kamera endlos wiederholt und aufstaut.
    app.config["MAX_CONTENT_LENGTH"] = int(
        config.get("web", {}).get("max_upload_mb", 32)) * 1024 * 1024

    def check_auth(auth) -> bool:
        if not web_cfg.get("auth_enabled", True):
            return True
        if auth is None:
            return False
        user_ok = secrets.compare_digest(
            auth.username or "", str(web_cfg.get("username", "admin")))
        pass_ok = secrets.compare_digest(
            auth.password or "", str(web_cfg.get("password", "")))
        return user_ok and pass_ok

    def protected(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            if not check_auth(request.authorization):
                return Response(
                    "Anmeldung erforderlich", 401,
                    {"WWW-Authenticate": 'Basic realm="Add-On-Unit"'},
                )
            return fn(*args, **kwargs)
        return wrapper

    # -- Seiten --------------------------------------------------------- #

    @app.route("/")
    @protected
    def index():
        return send_from_directory(STATIC, "index.html")

    @app.route("/api/state")
    @protected
    def state():
        return jsonify(controller.state())

    @app.route("/api/events")
    @protected
    def events():
        limit = min(int(request.args.get("limit", 40)), 200)
        return jsonify(controller.store.recent_events(limit))

    @app.route("/api/history")
    @protected
    def history():
        return jsonify(controller.store.history(14))

    # -- Bedienung ------------------------------------------------------ #

    @app.route("/api/occupancy", methods=["POST"])
    @protected
    def set_occupancy():
        data = request.get_json(silent=True) or {}
        try:
            value = int(data["value"])
        except (KeyError, TypeError, ValueError):
            return jsonify({"error": "Feld 'value' fehlt oder ist keine Zahl"}), 400
        controller.set_occupancy(value)
        return jsonify(controller.state())

    @app.route("/api/mode", methods=["POST"])
    @protected
    def set_mode():
        data = request.get_json(silent=True) or {}
        value = str(data.get("value", ""))
        try:
            mode = Mode(value)
        except ValueError:
            return jsonify({
                "error": f"Unbekannte Betriebsart '{value}'",
                "allowed": [m.value for m in Mode],
            }), 400
        controller.set_mode(mode)
        return jsonify(controller.state())

    @app.route("/api/capacity", methods=["POST"])
    @protected
    def set_capacity():
        data = request.get_json(silent=True) or {}
        try:
            value = int(data["value"])
        except (KeyError, TypeError, ValueError):
            return jsonify({"error": "Feld 'value' fehlt oder ist keine Zahl"}), 400
        if value < 1:
            return jsonify({"error": "Kapazitaet muss mindestens 1 sein"}), 400
        controller.set_capacity(value)
        return jsonify(controller.state())

    @app.route("/api/thresholds", methods=["POST"])
    @protected
    def set_thresholds():
        data = request.get_json(silent=True) or {}
        try:
            red = int(data["red_below_free"])
            release = int(data["release_at_free"])
        except (KeyError, TypeError, ValueError):
            return jsonify({"error": "red_below_free und release_at_free "
                                     "muessen ganze Zahlen sein"}), 400
        try:
            controller.set_thresholds(red, release)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify(controller.state())

    # -- Torsteuerung --------------------------------------------------- #

    @app.route("/api/whitelist")
    @protected
    def list_whitelist():
        return jsonify(controller.store.list_whitelist())

    @app.route("/api/whitelist", methods=["POST"])
    @protected
    def add_whitelist():
        data = request.get_json(silent=True) or {}
        plate = clean_plate(data.get("plate"))
        if not plate:
            return jsonify({"error": "Kennzeichen fehlt"}), 400
        try:
            entry = controller.store.add_whitelist(
                plate=plate,
                label=str(data.get("label", "")).strip(),
                note=str(data.get("note", "")).strip(),
                active=bool(data.get("active", True)),
                valid_from=parse_date(data.get("valid_from")),
                valid_until=parse_date(data.get("valid_until")),
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify(entry), 201

    @app.route("/api/whitelist/<int:entry_id>", methods=["PATCH"])
    @protected
    def update_whitelist(entry_id: int):
        data = request.get_json(silent=True) or {}
        fields = {}
        for key in ("label", "note"):
            if key in data:
                fields[key] = str(data[key]).strip()
        if "active" in data:
            fields["active"] = bool(data["active"])
        for key in ("valid_from", "valid_until"):
            if key in data:
                parsed = parse_date(data[key])
                fields[key] = parsed.isoformat() if parsed else None
        if not controller.store.update_whitelist(entry_id, **fields):
            return jsonify({"error": "Eintrag nicht gefunden"}), 404
        return jsonify({"ok": True})

    @app.route("/api/whitelist/<int:entry_id>", methods=["DELETE"])
    @protected
    def delete_whitelist(entry_id: int):
        if not controller.store.delete_whitelist(entry_id):
            return jsonify({"error": "Eintrag nicht gefunden"}), 404
        return jsonify({"ok": True})

    @app.route("/api/gate/open", methods=["POST"])
    @protected
    def open_gate():
        decision = controller.gate.open_manually()
        return jsonify({"opened": decision.opened, "reason": decision.reason})

    @app.route("/api/gate/settings", methods=["POST"])
    @protected
    def gate_settings():
        data = request.get_json(silent=True) or {}
        try:
            controller.set_gate_settings(**data)
        except (TypeError, ValueError) as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify(controller.state())

    @app.route("/api/gate/log")
    @protected
    def gate_log():
        limit = min(int(request.args.get("limit", 40)), 200)
        return jsonify(controller.store.gate_log(limit))

    # -- Kameraverwaltung ------------------------------------------------ #

    @app.route("/api/cameras")
    @protected
    def list_cameras():
        return jsonify(controller.store.camera_rows())

    @app.route("/api/cameras", methods=["POST"])
    @protected
    def add_camera():
        data = request.get_json(silent=True) or {}
        direction = data.get("direction") or None
        try:
            row = controller.store.add_camera(
                mac=data.get("mac", ""),
                name=str(data.get("name", "")).strip(),
                direction=direction,
                active=bool(data.get("active", True)),
                note=str(data.get("note", "")).strip(),
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        controller.cameras.invalidate()
        return jsonify(row), 201

    @app.route("/api/cameras/<int:camera_id>", methods=["PATCH"])
    @protected
    def update_camera(camera_id: int):
        data = request.get_json(silent=True) or {}
        fields = {}
        for key in ("name", "note"):
            if key in data:
                fields[key] = str(data[key]).strip()
        if "direction" in data:
            fields["direction"] = data["direction"] or None
        if "active" in data:
            fields["active"] = bool(data["active"])
        try:
            ok = controller.store.update_camera(camera_id, **fields)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        if not ok:
            return jsonify({"error": "Kamera nicht gefunden"}), 404
        controller.cameras.invalidate()
        return jsonify({"ok": True})

    @app.route("/api/cameras/<int:camera_id>", methods=["DELETE"])
    @protected
    def delete_camera(camera_id: int):
        if not controller.store.delete_camera(camera_id):
            return jsonify({"error": "Kamera nicht gefunden"}), 404
        controller.cameras.invalidate()
        return jsonify({"ok": True})

    # -- Einstellungen und Inbetriebnahme -------------------------------- #

    @app.route("/api/settings")
    @protected
    def get_settings():
        cfg = controller.config
        # Passwoerter niemals zurueckgeben, auch nicht an angemeldete Nutzer -
        # die Oberflaeche braucht sie nicht, und sie landen sonst im Browser-Cache.
        return jsonify({
            "device": cfg.get("device", {}),
            "modules": cfg.get("modules", {}),
            "site": cfg.get("site", {}),
            "counting": cfg.get("counting", {}),
            "lights": cfg.get("lights", {}),
            "gate": cfg.get("gate", {}),
            "hardware": cfg.get("hardware", {}),
            "source": {"type": cfg.get("source", {}).get("type")},
            "mqtt": {k: v for k, v in cfg.get("mqtt", {}).items()
                     if k != "password"},
            "storage": {"retention_days":
                        cfg.get("storage", {}).get("retention_days")},
            "restart_required": sorted(controller.settings.pending_restart),
        })

    @app.route("/api/settings", methods=["POST"])
    @protected
    def post_settings():
        patch = request.get_json(silent=True) or {}
        if not isinstance(patch, dict):
            return jsonify({"error": "Erwartet wird ein JSON-Objekt"}), 400
        try:
            result = controller.apply_settings(patch)
        except (KeyError, TypeError, ValueError) as exc:
            return jsonify({"error": f"Ungueltiger Wert: {exc}"}), 400
        return jsonify(result)

    @app.route("/api/export")
    @protected
    def export_config():
        data = controller.settings.export()
        data["whitelist"] = [
            {k: v for k, v in row.items()
             if k not in {"id", "use_count", "last_used", "created_at"}}
            for row in controller.store.list_whitelist()
        ]
        return jsonify(data)

    @app.route("/api/import", methods=["POST"])
    @protected
    def import_config():
        payload = request.get_json(silent=True) or {}
        try:
            result = controller.settings.import_(payload)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

        imported = 0
        for row in payload.get("whitelist") or []:
            try:
                controller.store.add_whitelist(
                    plate=row.get("plate", ""),
                    label=row.get("label", ""),
                    note=row.get("note", ""),
                    active=bool(row.get("active", True)),
                    valid_from=parse_date(row.get("valid_from")),
                    valid_until=parse_date(row.get("valid_until")),
                )
                imported += 1
            except ValueError:
                continue
        controller.apply_settings({})
        result["whitelist_imported"] = imported
        return jsonify(result)

    @app.route("/api/reset", methods=["POST"])
    @protected
    def reset_data():
        data = request.get_json(silent=True) or {}
        scope = str(data.get("scope", ""))
        # Sicherheitsabfrage im Aufruf selbst: Ein versehentlicher POST auf
        # diesen Endpunkt soll nicht die ganze Anlage leeren.
        if data.get("confirm") is not True:
            return jsonify({"error": "Bestaetigung fehlt"}), 400
        try:
            removed = controller.reset(scope)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify({"ok": True, "scope": scope, "removed": removed})

    @app.route("/api/test/relay", methods=["POST"])
    @protected
    def test_relay():
        data = request.get_json(silent=True) or {}
        name = str(data.get("relay", ""))
        seconds = min(max(float(data.get("seconds", 1.0)), 0.1), 5.0)
        if name not in {"relay_signal", "relay_gate", "relay_spare"}:
            return jsonify({"error": "Unbekannter Relaiskanal"}), 400
        ok = controller.hardware.test_relay(name, seconds)
        return jsonify({"ok": ok, "relay": name, "seconds": seconds})

    @app.route("/api/button", methods=["POST"])
    @protected
    def press_button():
        """Taster aus der Oberflaeche ausloesen - fuer Tests ohne Hardware."""
        data = request.get_json(silent=True) or {}
        button = str(data.get("button", "")).lower()
        event = str(data.get("event", "press")).lower()
        if button not in {"a", "b", "both"} or event not in {"press", "hold"}:
            return jsonify({"error": "button muss a, b oder both sein, "
                                     "event press oder hold"}), 400
        controller.handle_button(button, event)
        return jsonify(controller.state())

    # -- Kamera-Empfang (nur bei source.type: http) ---------------------- #

    @app.route("/api/lpr", methods=["POST"])
    @app.route("/api/lpr/<path:camera>", methods=["POST"])
    def receive_lpr(camera: str = ""):
        """Nimmt Kennzeichenmeldungen der Kameras entgegen.

        Bewusst ohne Basic Auth: Kameras koennen meist nur eine URL hinterlegen.
        Die Absicherung laeuft ueber ein Token in der Adresse - genauso, wie es
        die Kamera schon fuer die Cloud macht.
        """
        source = getattr(controller, "source", None)
        if source is None or source.status().get("type") != "http":
            return jsonify({"error": "HTTP-Empfang ist nicht aktiv "
                                     "(source.type: http setzen)"}), 503

        token = (request.args.get("token")
                 or request.args.get("api-key")
                 or request.headers.get("X-Api-Key"))
        if not source.check_token(token):
            source.rejected += 1
            log.warning("Abgewiesener POST auf /api/lpr von %s",
                        request.remote_addr)
            return jsonify({"error": "Token ungueltig"}), 401

        payload = _read_payload(request, source)
        if payload is None:
            source.parse_failures += 1
            log.warning("Unlesbarer POST auf /api/lpr/%s von %s "
                        "(Content-Type: %s, %s Bytes)", camera,
                        request.remote_addr, request.content_type,
                        request.content_length)
            # Trotzdem 200: Sonst wiederholt die Kamera endlos und staut auf.
            # Das Problem steht im Log und in data/raw_events.jsonl.
            return jsonify({"ok": True, "received": 0, "accepted": 0,
                            "warning": "Nutzlast nicht lesbar"}), 200

        result = source.handle(payload, source=camera)
        # Immer 200 zurueckgeben, auch wenn nichts zugeordnet werden konnte -
        # sonst wiederholt die Kamera endlos.
        return jsonify({"ok": True, **result})

    def _read_payload(req, source):
        """Nutzlast der Kamera einlesen - moeglichst tolerant.

        ANPR-Kameras senden ihre Ergebnisse sehr unterschiedlich: als reines
        JSON, als multipart/form-data mit Bildern als Dateianhang, oder als
        Formularfeld mit JSON darin. Eine Kamera, deren POST wir ablehnen,
        wiederholt endlos und staut auf - deshalb hier mehrere Versuche.
        """
        # 1. Normalfall
        data = req.get_json(silent=True)
        if data is not None:
            return data

        # 2. multipart/form-data - typisch, wenn Bilder mitgeschickt werden.
        #    Das JSON steckt dann in einem der Formularfelder.
        if req.form:
            for key in ("json", "data", "result", "results", "payload",
                        "event", "meta"):
                if key in req.form:
                    try:
                        return json.loads(req.form[key])
                    except ValueError:
                        continue
            # Irgendein Feld, das nach JSON aussieht
            for value in req.form.values():
                text = value.strip()
                if text.startswith(("{", "[")):
                    try:
                        return json.loads(text)
                    except ValueError:
                        continue
            # Flaches Formular ohne JSON: Felder direkt uebernehmen, dann
            # koennen die konfigurierten Pfade darauf zugreifen.
            return dict(req.form)

        # 3. Roher Rumpf, notfalls mit falschem Content-Type
        raw = req.get_data(cache=False, as_text=True) or ""
        raw = raw.strip()
        if raw.startswith(("{", "[")):
            try:
                return json.loads(raw)
            except ValueError:
                pass

        # 4. Nichts brauchbar - Rohdaten trotzdem mitschreiben, damit sich das
        #    Format nachtraeglich bestimmen laesst.
        source._write_raw("unreadable", {
            "content_type": req.content_type,
            "content_length": req.content_length,
            "form_keys": list(req.form.keys()),
            "file_keys": list(req.files.keys()),
            "body_start": raw[:400],
        })
        return None

    @app.errorhandler(413)
    def too_large(exc):  # noqa: ARG001
        log.warning("POST abgewiesen: zu gross. web.max_upload_mb erhoehen "
                    "oder in der Kamera das Mitsenden von Bildern abschalten.")
        return jsonify({"ok": True, "received": 0, "accepted": 0,
                        "warning": "Nutzlast zu gross"}), 200

    @app.route("/healthz")
    def healthz():
        # Bewusst ohne Auth, damit Monitoring ohne Zugangsdaten pruefen kann.
        #
        # "ok" allein hat beim Kundengeraet eine Woche lang nichts verraten,
        # obwohl die Karte schon read-only war: die Steuerung lief weiter,
        # nur ohne zu speichern. Deshalb stehen hier jetzt die Werte, an denen
        # sich genau das erkennen laesst.
        health = controller.store.storage_health()
        source = controller.source.status() if controller.source else {}
        last_event = source.get("last_message")
        problems = []
        if health["write_error"]:
            problems.append("speicher")
        if health["free_mb"] is not None and health["free_mb"] < 50:
            problems.append("platz")
        if controller.hardware_fallback:
            problems.append("hardware")
        return jsonify({
            "status": "fehler" if problems else "ok",
            "problems": problems,
            "version": __version__,
            "build": __build__,
            "revision": __revision__,
            "occupancy": controller.occupancy.occupancy,
            "uptime_seconds": int((utcnow() - controller.started_at)
                                  .total_seconds()),
            "storage": health,
            "last_event": last_event,
            "hardware_fallback": controller.hardware_fallback,
        }), (503 if problems else 200)

    return app
