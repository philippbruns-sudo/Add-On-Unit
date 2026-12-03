#!/usr/bin/env bash
# Einrichtung auf Raspberry Pi OS Lite (64-bit).
# Aufruf:  sudo bash deploy/install.sh
#
# Aufbau: Erst alles, was der Dienst zwingend braucht, danach das Optionale.
# Ein fehlschlagender MQTT-Broker darf die Installation nicht abbrechen -
# ohne Broker laeuft die Anlage im Simulatorbetrieb weiter, ohne systemd-Unit
# gar nicht.
set -euo pipefail

TARGET=/opt/addonunit
SERVICE_USER=addonunit
WARNINGS=()

warn() { WARNINGS+=("$1"); echo "   !! $1"; }

if [[ $EUID -ne 0 ]]; then
  echo "Bitte mit sudo starten." >&2
  exit 1
fi

# ===================================================================== #
#  Pflichtteil
# ===================================================================== #

echo ">> Systempakete"
apt-get update
apt-get install -y python3-venv python3-dev i2c-tools \
  python3-gpiozero python3-lgpio rsync git

echo ">> I2C aktivieren"
raspi-config nonint do_i2c 0

echo ">> Dienstbenutzer $SERVICE_USER"
id -u "$SERVICE_USER" &>/dev/null || \
  useradd --system --no-create-home --shell /usr/sbin/nologin "$SERVICE_USER"
usermod -aG gpio,i2c "$SERVICE_USER"

echo ">> Dateien nach $TARGET"
mkdir -p "$TARGET"
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# config.yaml ausschliessen: Eine Konfiguration im Arbeitsverzeichnis darf
# niemals die der Anlage ueberschreiben. .git gehoert nicht in die Installation.
rsync -a --exclude='.venv' --exclude='data' --exclude='__pycache__' \
  --exclude='.git' --exclude='config.yaml' --exclude='REVISION' "$SRC/" "$TARGET/"

# Git-Stand festhalten, damit im Log steht, welcher Code laeuft
rm -f "$TARGET/REVISION"
if git -C "$SRC" rev-parse --short HEAD &>/dev/null; then
  REV="$(git -C "$SRC" rev-parse --short HEAD)"
  if [[ -n "$(git -C "$SRC" status --porcelain 2>/dev/null)" ]]; then
    REV="$REV+lokal-geaendert"
  fi
  echo "$REV" > "$TARGET/REVISION"
  echo "   Stand: $REV"
fi
mkdir -p "$TARGET/data"

echo ">> Virtuelle Umgebung"
# --system-site-packages ist Pflicht: gpiozero braucht einen Pin-Treiber.
# Ohne den Schalter sieht die venv die apt-Pakete nicht, gpiozero faellt auf
# die experimentelle NativeFactory zurueck, die scheitert - und der Dienst
# laeuft still im Mock-Modus weiter, mit dunklem Display.
python3 -m venv --system-site-packages "$TARGET/.venv"
# Ein frueherer venv-Aufruf ohne den Schalter setzt die Einstellung in
# pyvenv.cfg auf false zurueck. Erneutes Anlegen mit Schalter korrigiert das
# zwar, aber wir pruefen es, weil davon der Pin-Treiber abhaengt.
sed -i 's/^include-system-site-packages = false/include-system-site-packages = true/' \
  "$TARGET/.venv/pyvenv.cfg"
"$TARGET/.venv/bin/pip" install --upgrade pip
"$TARGET/.venv/bin/pip" install -r "$TARGET/requirements.txt"

echo ">> Kontrolle: Pin-Treiber fuer gpiozero"
if ! "$TARGET/.venv/bin/python" -c "import lgpio" 2>/dev/null; then
  # Normalerweise kommt lgpio aus dem Systempaket und ist ueber
  # --system-site-packages sichtbar. Ist es das nicht, bleibt nur der Bau aus
  # dem Quelltext - und der braucht swig und Header, die auf Lite fehlen.
  echo "   lgpio nicht sichtbar - Bauwerkzeuge nachinstallieren und uebersetzen"
  apt-get install -y swig liblgpio-dev || true
  "$TARGET/.venv/bin/pip" install lgpio || true
fi
"$TARGET/.venv/bin/python" -c "import lgpio" \
  || { echo "FEHLER: lgpio laesst sich nicht laden. Der Dienst wuerde im" \
            "Mock-Modus laufen (dunkles Display, tote Relais)." >&2; exit 1; }
echo "   lgpio vorhanden"

if [[ ! -f "$TARGET/config.yaml" ]]; then
  cp "$TARGET/config.example.yaml" "$TARGET/config.yaml"
  echo "   $TARGET/config.yaml angelegt - driver, lcd_address und Passwort setzen!"
fi

# Geratene Feldpfade aus alten Vorlagen deaktivieren. Sie ueberstimmen sonst
# die Vorgabe aus config.py fuer die Lebensdauer des Geraets, weil
# config.yaml oben bewusst nicht ueberschrieben wird - eine Anlage empfaengt
# dann alles und zaehlt nichts. Legt eine Sicherung an und laesst individuell
# eingetragene Pfade unberuehrt; darf die Installation nicht abbrechen.
python3 -I "$TARGET/deploy/migrate_config.py" "$TARGET/config.yaml" || true

chown -R "$SERVICE_USER":"$SERVICE_USER" "$TARGET"
chmod 640 "$TARGET/config.yaml"

echo ">> GPIO-Grundzustand im Bootloader"
CONFIG=/boot/firmware/config.txt
[[ -f $CONFIG ]] || CONFIG=/boot/config.txt
if ! grep -q "^gpio=20,21,26=op,dh" "$CONFIG"; then
  {
    echo ""
    echo "# Add-On-Unit: Relais beim Booten stromlos halten (Ampel bleibt rot)"
    echo "gpio=20,21,26=op,dh"
    echo "# WLAN und Bluetooth werden nicht gebraucht - spart rund 1 W"
    echo "dtoverlay=disable-wifi"
    echo "dtoverlay=disable-bt"
  } >> "$CONFIG"
  echo "   $CONFIG ergaenzt - Neustart noetig"
fi

echo ">> systemd"
install -m 644 "$TARGET/deploy/addonunit.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable addonunit

# ===================================================================== #
#  Optionaler Teil - darf nicht abbrechen
# ===================================================================== #

echo ">> MQTT-Broker (optional, nur fuer den Kamerabetrieb)"
setup_mosquitto() {
  apt-get install -y mosquitto mosquitto-clients || return 1

  # Seit Mosquitto 2.0 hoert der Broker nur auf localhost. Fuer die Kameras
  # braucht es einen Listener auf allen Schnittstellen. Definiert die
  # Hauptkonfiguration bereits einen, wuerde ein zweiter auf demselben Port
  # mit "Address already in use" scheitern - deshalb vorher nachsehen.
  if grep -rqE "^[[:space:]]*listener[[:space:]]+1883" \
       /etc/mosquitto/mosquitto.conf /etc/mosquitto/conf.d/ 2>/dev/null; then
    echo "   Listener auf 1883 ist bereits konfiguriert - unveraendert gelassen"
  else
    cat > /etc/mosquitto/conf.d/addonunit.conf <<'EOF'
# Der Broker muss nur fuer die Kameras im LAN erreichbar sein.
listener 1883
allow_anonymous true
EOF
  fi

  systemctl restart mosquitto || return 1
  systemctl enable mosquitto || return 1
  echo "   Mosquitto laeuft"
}

if ! setup_mosquitto; then
  rm -f /etc/mosquitto/conf.d/addonunit.conf
  systemctl restart mosquitto 2>/dev/null || true
  warn "Mosquitto konnte nicht eingerichtet werden. Ursache ansehen mit:
        journalctl -xeu mosquitto
      Die Anlage laeuft ohne Broker im Simulatorbetrieb weiter; fuer den
      Kamerabetrieb muss das nachgeholt werden."
fi

# ===================================================================== #

VERSION=$("$TARGET/.venv/bin/python" -c \
  "import sys; sys.path.insert(0,'$TARGET'); from addonunit import version_string; print(version_string())" \
  2>/dev/null || echo "unbekannt")

echo
echo "Installierter Softwarestand: $VERSION"
if ((${#WARNINGS[@]})); then
  echo "Installation abgeschlossen, mit Hinweisen:"
  for w in "${WARNINGS[@]}"; do echo " - $w"; done
  echo
else
  echo "Installation abgeschlossen."
fi

cat <<EOF
Naechste Schritte:

  1. i2cdetect -y 1                    Adresse des Displays ablesen
  2. sudo nano $TARGET/config.yaml     driver: pi, lcd_address, Passwort
  3. sudo reboot                       damit die GPIO-Vorgaben greifen
  4. systemctl start addonunit
  5. journalctl -u addonunit -f        mitlesen

Erwartet im Log:  "Pi-Hardware bereit"  -  NICHT "Mock-Hardware aktiv".

Weboberflaeche:  http://\$(hostname -I | awk '{print \$1}'):8080
EOF
