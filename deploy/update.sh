#!/usr/bin/env bash
# Add-On-Unit aktualisieren: neuesten Stand aus GitHub holen und installieren.
#
# Aufruf im Arbeitsverzeichnis (dem git-Klon):
#   bash deploy/update.sh
#
# Konfiguration und Datenbank unter /opt/addonunit bleiben unangetastet.
set -euo pipefail

REPO_URL="https://github.com/philippbruns-sudo/Add-On-Unit.git"
TARGET=/opt/addonunit

cd "$(dirname "${BASH_SOURCE[0]}")/.."

if [[ ! -d .git ]]; then
  # Haeufigster Fall: in /opt/addonunit aufgerufen. Dort liegt der
  # installierte Stand - install.sh kopiert ohne .git. Die alte Meldung sagte
  # nur, was fehlt, nicht was zu tun ist.
  echo "Kein git-Klon: $(pwd)" >&2
  echo >&2
  if [[ "$(pwd)" == "/opt/addonunit" ]]; then
    echo "/opt/addonunit ist das Installationsziel, nicht der Arbeitsstand." >&2
    echo "Aktualisiert wird aus dem Klon." >&2
  fi
  echo >&2
  echo "Klon anlegen und von dort installieren:" >&2
  echo "  cd ~ && git clone $REPO_URL add-on-unit" >&2
  echo "  cd ~/add-on-unit && sudo bash deploy/update.sh" >&2
  exit 1
fi

if [[ -n "$(git status --porcelain)" ]]; then
  echo "Es gibt lokale Aenderungen im Arbeitsverzeichnis:"
  git status --short
  echo
  echo "Abgebrochen, damit nichts verloren geht. Entweder committen oder"
  echo "verwerfen mit:  git checkout -- ."
  exit 1
fi

OLD="$(git rev-parse --short HEAD)"
echo ">> Hole neuesten Stand"
git pull --ff-only
NEW="$(git rev-parse --short HEAD)"

INSTALLED=""
[[ -f "$TARGET/REVISION" ]] && INSTALLED="$(cat "$TARGET/REVISION")"

if [[ "$OLD" == "$NEW" ]]; then
  # Nicht "nichts zu tun": entscheidend ist, was INSTALLIERT ist, nicht was
  # der Klon geholt hat. Ein frisch geklontes Verzeichnis ist immer schon
  # aktuell - mit dieser Pruefung allein haette das Geraet weiter alten Code
  # ausgefuehrt und das Skript haette Erfolg gemeldet.
  if [[ "$INSTALLED" == "$NEW" ]]; then
    echo "   Bereits aktuell ($NEW), auch installiert - nichts zu tun."
    exit 0
  fi
  echo "   Klon ist aktuell ($NEW), installiert ist aber '${INSTALLED:-unbekannt}'."
  echo "   Wird installiert."
fi

if [[ "$OLD" != "$NEW" ]]; then
  echo ">> Aenderungen $OLD -> $NEW:"
  git log --oneline "$OLD..$NEW" | sed 's/^/   /'
fi

echo ">> Tests"
# Mit dem Interpreter der Installation - das System-Python hat kein Flask.
PY="$TARGET/.venv/bin/python"
[[ -x "$PY" ]] || PY=python3
if ! "$PY" -m unittest discover -s tests -q; then
  echo "FEHLER: Tests schlagen fehl. Installation abgebrochen, der laufende" >&2
  echo "Dienst bleibt auf $OLD. Zurueck mit:  git reset --hard $OLD" >&2
  exit 1
fi

echo ">> Installieren"
sudo systemctl stop addonunit
sudo bash deploy/install.sh
sudo systemctl start addonunit

sleep 3
if systemctl is-active --quiet addonunit; then
  echo
  echo "Aktualisiert auf $NEW. Im Log pruefen:"
  echo "  journalctl -u addonunit -n 20 --no-pager | grep -E 'Add-On-Unit|Pi-Hardware|Mock'"
else
  echo "WARNUNG: Dienst laeuft nicht. Zurueck zum alten Stand:" >&2
  echo "  git reset --hard $OLD && sudo bash deploy/install.sh && sudo systemctl start addonunit" >&2
  exit 1
fi
