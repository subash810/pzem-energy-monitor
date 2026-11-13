#!/bin/bash
# Third PZEM on UART3, and corrupted readings no longer cost good ones.
# Copy this folder to the Pi (e.g. ~/pzem_update3), then on the Pi:   sudo bash install_3meter.sh
#
# Steps: tests (nothing is changed if one fails) -> backup -> enable UART3 -> poller -> web page ->
# database comment -> restart the poller. The poller keeps running the whole time except for its restart,
# which saves its buffer first. UART3 (/dev/ttyAMA3) appears only after a reboot; until then the poller
# reads meters 1 and 2 and logs every 10 minutes that meter 3's port does not exist yet.
#
# Wiring of PZEM 3: Pi pin 24 (GPIO8, TX) -> PZEM RX, Pi pin 21 (GPIO9, RX) <- PZEM TX, 5 V and GND shared.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
if [ "$(id -u)" -ne 0 ]; then
    echo "Run it with sudo:  sudo bash install_3meter.sh" >&2
    exit 1
fi

U=pi5                                   # user the poller runs as (pzem-read.service User=)
CONFIG=/boot/firmware/config.txt
BK=/home/$U/pzem_backup_$(date +%F)_3meter
step() { printf '\n== %s ==\n' "$*"; }
trap 'systemctl start mariadb pzem-read >/dev/null 2>&1 || true' EXIT

step "1/7 checking the new files and running the tests"
for f in pzem_read.py pzem-read.service pzemWithGraph.php meter3_comment.sql test_3meter.py; do
    [ -f "$f" ] || { echo "missing $f" >&2; exit 1; }
done
php -l pzemWithGraph.php
python3 -B test_3meter.py              # as root: also tests saving into a temporary copy of the table

step "2/7 backup to $BK"
mkdir -p "$BK"
mariadb-dump --single-transaction --routines --events --databases myapp > "$BK/myapp_full.sql"
cp -p "/home/$U/pzem_read.py" /etc/systemd/system/pzem-read.service /var/www/html/pzemWithGraph.php "$CONFIG" "$BK/"
chown -R "$U:$U" "$BK"
chmod 700 "$BK"
chmod 600 "$BK"/*.sql
ls -la "$BK"

step "3/7 UART3 for the third PZEM"
NEED_REBOOT=0
if grep -qE '^\s*dtoverlay=uart3-pi5\b' "$CONFIG"; then
    echo "dtoverlay=uart3-pi5 is already in $CONFIG"
else
    # an overlay only applies to every Pi in an [all] section: add one unless the file already ends in it
    [ "$(grep -E '^\s*\[' "$CONFIG" | tail -n 1 | tr -d '[:space:]')" = "[all]" ] || printf '\n[all]\n' >> "$CONFIG"
    echo 'dtoverlay=uart3-pi5' >> "$CONFIG"
    echo "added dtoverlay=uart3-pi5 to $CONFIG (old copy in $BK)"
fi
if [ -e /dev/ttyAMA3 ]; then ls -l /dev/ttyAMA3; else NEED_REBOOT=1; echo "/dev/ttyAMA3 appears after a reboot"; fi

step "4/7 poller"
install -o "$U" -g "$U" -m 755 pzem_read.py "/home/$U/pzem_read.py"
install -o root -g root -m 644 pzem-read.service /etc/systemd/system/pzem-read.service
systemctl daemon-reload
grep '^ExecStart' /etc/systemd/system/pzem-read.service

step "5/7 web page"
install -o root -g root -m 644 pzemWithGraph.php /var/www/html/pzemWithGraph.php
install -o "$U" -g "$U" -m 644 pzemWithGraph.php "/home/$U/pzemWithGraph.php"  # ~/graphtest links to this copy

step "6/7 database: describe meter 3 in the meter column"
mariadb myapp < meter3_comment.sql

step "7/7 restart the poller"
systemctl restart pzem-read
echo "restarted, waiting 70 s for its first minute summary"
sleep 70
systemctl is-active pzem-read || true
journalctl -u pzem-read --since "-75 s" --no-pager -o cat | grep -vE 'no reply from meter' | tail -n 15 || true

step "done"
for s in mariadb pzem-read pzem-power.path apache2; do
    printf '%-18s %s\n' "$s" "$(systemctl is-active "$s")"
done
echo "Open: http://$(hostname -I | awk '{print $1}')/pzemWithGraph.php  (meter switch: Before / After / Meter 3)"
echo "Readings MariaDB refused before this update: python3 recover_rejected.py   (checks only; --apply loads them)"
if [ "$NEED_REBOOT" -eq 1 ]; then
    echo
    echo "REBOOT NEEDED for UART3:  sudo reboot"
    echo "then check:  ls -l /dev/ttyAMA3  and  journalctl -u pzem-read -f  (one line a minute per meter)"
fi
