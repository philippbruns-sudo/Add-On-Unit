"""Aufbereitung der 4x20 Zeichen des LCD.

Der HD44780-Zeichensatz enthaelt keine verlaesslichen Umlaute - je nach
ROM-Variante erscheint statt "ü" ein griechischer Buchstabe. Alle Texte hier
sind deshalb bewusst ASCII: "GRUEN", "Plaetze", "ueberfaellig".
"""

from __future__ import annotations

from datetime import datetime

from .models import Mode, Signal

WIDTH = 20
ROWS = 4


def _fit(text: str) -> str:
    return text[:WIDTH].ljust(WIDTH)


def _pair(left: str, right: str) -> str:
    """Links buendig, rechts buendig, auf 20 Zeichen."""
    space = WIDTH - len(left) - len(right)
    if space < 1:
        return _fit(f"{left} {right}")
    return f"{left}{' ' * space}{right}"


def render_status(
    site: str,
    occupancy: int,
    capacity: int,
    free: int,
    signal: Signal,
    mode: Mode,
    now: datetime | None = None,
    online: bool = True,
    simulated: bool = False,
) -> list[str]:
    now = now or datetime.now()
    # Im Simulatorbetrieb ersetzt ein Warnhinweis den Anlagennamen - wer vor
    # dem Geraet steht, soll nicht erfundene Zahlen fuer echte halten.
    head = _pair("*SIMULATION*" if simulated else site[:13], now.strftime("%H:%M"))

    signal_text = "GRUEN" if signal is Signal.GREEN else "ROT"
    if mode is not Mode.AUTO:
        signal_text += " *"  # Sternchen = von Hand erzwungen

    return [
        _fit(head),
        _fit(f"Belegt: {occupancy:>4} /{capacity:>4}"),
        _fit(f"Frei:   {free:>4}" + ("" if online else "   KEIN LINK")),
        _fit(f"Signal: {signal_text}"),
    ]


def render_setup(value: int) -> list[str]:
    """Einrichtmodus. Nur noch die Stellplatzanzahl - der Fahrzeugbestand
    wird ausserhalb des Menues direkt mit + und - korrigiert, weil das die
    weitaus haeufigere Handlung ist."""
    return [
        _fit("--- EINRICHTEN -----"),
        _fit("Anzahl Stellplaetze:"),
        _fit(f"{value:>9}"),
        _fit("+/- aendern, warten"),
    ]


def render_boot(message: str = "Starte...") -> list[str]:
    return [_fit("ADD-ON-UNIT"), _fit(message), _fit(""), _fit("")]


def render_gate_only(site: str, opens: int, last, enabled: bool,
                     now: datetime | None = None) -> list[str]:
    """Anzeige fuer Anlagen ohne Einfahrtkontrolle.

    Ohne Belegungszaehlung waeren drei der vier Zeilen leer - hier steht
    stattdessen, was den Monteur vor Ort interessiert: laeuft die
    Torsteuerung, und was ist zuletzt passiert.
    """
    now = now or datetime.now()
    state = "aktiv" if enabled else "AUS"
    if last is None:
        detail = "bereit"
    elif last.opened:
        detail = (last.plate or "manuell")[:20]
    else:
        detail = f"abgew.: {last.reason}"
    return [
        _fit(_pair(site[:13], now.strftime("%H:%M"))),
        _fit(f"Torsteuerung: {state}"),
        _fit(f"Freigaben:{opens:>7}"),
        _fit(f"Zuletzt: {detail}"[:20]),
    ]


def render_gate_opening(plate: str = "",
                        now: datetime | None = None) -> list[str]:
    """Anzeige waehrend einer Toroeffnung.

    Verdraengt die Normalanzeige nur fuer wenige Sekunden: Dauerhaft wuerde
    sie die Belegung verdecken, die im Betrieb die wichtigere Information ist.
    """
    now = now or datetime.now()
    return [
        _fit("--------------------"),
        _fit("  Fahrzeug erkannt"),
        _fit("    Tor oeffnet"),
        _fit(_pair(plate[:13], now.strftime("%H:%M"))),
    ]


def render_write_error(occupancy: int = 0, capacity: int = 0,
                       now: datetime | None = None) -> list[str]:
    """Anzeige bei Schreibfehlern in der Datenbank.

    Eine sterbende SD-Karte mountet das Dateisystem read-only. Die Steuerung
    laeuft dann weiter, verliert aber jede Aenderung beim naechsten Neustart.
    Das muss vor Ort sichtbar sein, nicht nur im Protokoll - sonst merkt es
    wieder niemand eine Woche lang. Belegung bleibt in Zeile 3, damit die
    Anlage weiter bedienbar ist.
    """
    now = now or datetime.now()
    return [
        _fit("!! STOERUNG !!"),
        _fit("SPEICHER DEFEKT"),
        _fit(_pair("Bestand %d/%d" % (occupancy, capacity),
                   now.strftime("%H:%M"))),
        _fit("SD-Karte pruefen"),
    ]


def render_stopped(site: str, now: datetime | None = None) -> list[str]:
    """Anzeige beim geordneten Beenden.

    Ein leergeraeumtes, dunkles Display sieht exakt aus wie ein Geraet ohne
    Strom. Wer davorsteht, prueft dann erst die Sicherung, statt auf die Idee
    zu kommen, dass nur der Dienst steht. Deshalb bleibt eine Meldung stehen.
    """
    now = now or datetime.now()
    return [
        _fit("ADD-ON-UNIT"),
        _fit("Dienst gestoppt"),
        _fit(now.strftime("seit %d.%m. %H:%M")),
        _fit("Steuerung inaktiv"),
    ]
