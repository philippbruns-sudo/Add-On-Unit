"""Add-On-Unit - Parkraumsteuerung fuer Raspberry Pi.

Die Versionskennung steht hier bewusst an einer einzigen Stelle. Sie wird
beim Start ins Log geschrieben, in der Weboberflaeche angezeigt und ueber
/healthz ausgeliefert - damit ohne Ratespiel feststellbar ist, welcher Stand
auf einem Geraet laeuft.

Seit der Umstellung auf Git kommt der Commit dazu. Die Versionsnummer sagt,
welche Freigabe gemeint ist; der Commit sagt, welcher Code tatsaechlich
installiert wurde - auch zwischen zwei Freigaben.
"""

from pathlib import Path as _Path

__version__ = "1.0.0"
__build__ = "2026-09-21"


def _revision() -> str:
    """Git-Stand ermitteln.

    Die installierte Kopie unter /opt hat kein .git - deshalb schreibt
    install.sh den Stand in die Datei REVISION. In einem Arbeitsverzeichnis
    mit .git wird er direkt abgefragt.
    """
    root = _Path(__file__).resolve().parent.parent
    stamp = root / "REVISION"
    if stamp.exists():
        return stamp.read_text(encoding="utf-8").strip()
    try:
        import subprocess
        return subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=3).stdout.strip()
    except Exception:  # noqa: BLE001
        return ""


__revision__ = _revision()


def version_string() -> str:
    rev = f", git {__revision__}" if __revision__ else ""
    return f"{__version__} ({__build__}{rev})"
