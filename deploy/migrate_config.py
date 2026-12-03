#!/usr/bin/env python3
"""Veraltete Feldpfade aus der config.yaml einer Anlage entfernen.

Warum es das gibt: ``install.sh`` kopiert ``config.example.yaml`` einmal nach
``config.yaml`` und fasst sie danach nie wieder an - zu Recht, dort stehen
Passwort, Stellplatzanzahl und Pin-Belegung der Anlage. Die alte Vorlage
enthielt aber auch die Feldzuordnung mit geratenen Allerweltspfaden
(``plate_path: "plate"``, ``mac_path: "mac"``). Die hat damit jedes Geraet
dauerhaft geerbt und ueberstimmt die Vorgabe aus ``addonunit/config.py`` bis
heute - kein Update konnte das heilen, und wer es nicht von Hand korrigiert
hatte, bekam eine Steuerung, die alles empfaengt und nichts zaehlt.

Dieses Skript loescht nichts und stellt nichts um. Es kommentiert
ausschliesslich Zeilen aus, die *genau* einen der bekannt geratenen Werte
tragen, und legt vorher eine Sicherung an. Ein individuell eingetragener Pfad
- eine Anlage mit einer anderen Kamera - bleibt unberuehrt: lieber eine
Anlage, die nach dem Update noch von Hand nachgezogen werden muss, als eine,
die stillschweigend auf Arvoo umgestellt wird.

Aufruf:  python3 -I deploy/migrate_config.py /opt/addonunit/config.yaml
"""

from __future__ import annotations

import shutil
import sys
from datetime import datetime
from pathlib import Path

# Nur diese Paare werden angefasst: Schluessel samt genau dem Wert, den die
# alte Vorlage mitbrachte. Alles andere hat jemand bewusst eingetragen.
VERALTET = {
    "plate_path": {"plate"},
    "mac_path": {"mac"},
    "confidence_path": {"confidence"},
    "direction_path": {"direction"},
}

HINWEIS = ("# von update.sh deaktiviert: geratener Wert aus der alten Vorlage,"
           " die Vorgabe aus config.py gilt")


def _value(line: str) -> str | None:
    """Wert einer einfachen ``schluessel: wert``-Zeile, ohne Kommentar."""
    if ":" not in line:
        return None
    raw = line.split(":", 1)[1]
    # Ein Kommentar hinter dem Wert gehoert nicht zum Wert. Anfuehrungszeichen
    # koennen ein '#' enthalten, deshalb erst abschneiden, wenn keines offen
    # ist - fuer die hier erwarteten Pfade genuegt die einfache Regel.
    if "#" in raw and raw.count('"') < 2 and raw.count("'") < 2:
        raw = raw.split("#", 1)[0]
    return raw.strip().strip('"').strip("'")


def migrate(path: Path) -> list[str]:
    """Gibt die deaktivierten Schluessel zurueck. Schreibt nur bei Bedarf."""
    if not path.exists():
        return []

    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    changed: list[str] = []
    out: list[str] = []

    for line in lines:
        stripped = line.strip()
        key = stripped.split(":", 1)[0] if ":" in stripped else ""
        if key in VERALTET and not stripped.startswith("#") \
                and _value(stripped) in VERALTET[key]:
            indent = line[:len(line) - len(line.lstrip())]
            out.append(f"{indent}{HINWEIS}\n")
            out.append(f"{indent}# {stripped}\n")
            changed.append(key)
        else:
            out.append(line)

    if not changed:
        # Datei unangetastet lassen - keine Sicherung, kein neuer Zeitstempel.
        return []

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = path.with_name(path.name + "." + stamp + ".bak")
    shutil.copy2(path, backup)
    path.write_text("".join(out), encoding="utf-8")
    print(f"   Feldzuordnung bereinigt: {', '.join(sorted(set(changed)))}")
    print(f"   Sicherung: {backup}")
    return changed


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__)
        return 2
    try:
        migrate(Path(argv[1]))
    except OSError as exc:
        # Eine Installation darf daran nicht scheitern: im schlimmsten Fall
        # bleibt die Anlage auf ihrer alten Zuordnung und meldet das selbst
        # in der Oberflaeche.
        print(f"   Konfiguration nicht bereinigt: {exc}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
