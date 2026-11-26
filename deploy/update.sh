#!/usr/bin/env bash
# Add-On-Unit aktualisieren: neuesten Stand aus GitHub holen und installieren.
#
# Aufruf im Arbeitsverzeichnis (dem git-Klon):
#   bash deploy/update.sh
#
# Konfiguration und Datenbank unter /opt/addonunit bleiben unangetastet.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."

if [[ ! -d .git ]]; then
  echo "Kein git-Klon - bitte mit 'git clone' angelegtes Verzeichnis verwenden." >&2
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

if [[ "$OLD" == "$NEW" ]]; then
  echo "   Bereits aktuell ($NEW) - nichts zu tun."
  exit 0
fi

echo ">> Aenderungen $OLD -> $NEW:"
git log --oneline "$OLD..$NEW" | sed 's/^/   /'

echo ">> Tests"
# Mit dem Interpreter der Installation - das System-Python hat kein Flask.
PY=/opt/addonunit/.venv/bin/python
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
