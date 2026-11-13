#!/bin/bash
# Installs the 0.3 s poller (RAM buffer + spool folder) and the services bar of pzemWithGraph.php.
# Copy this folder's files to the Pi (e.g. ~/pzem_update), then on the Pi:   sudo bash install.sh
#
# Steps: check the files -> full database backup -> install -> restart the poller -> self-test
# (MariaDB stopped for a few seconds: readings must go to a spool file and come back) -> set the
# password of the web page's buttons. Whatever happens, MariaDB and the poller are started again at the end.
set -euo pipefail
shopt -s nullglob
cd "$(dirname "$(readlink -f "$0")")"
if [ "$(id -u)" -ne 0 ]; then
    echo "Run it with sudo:  sudo bash install.sh" >&2
    exit 1
fi

U=pi5                                   # user the poller runs as (pzem-read.service User=)
SPOOL=/var/lib/pzem/spool
BK=/home/$U/pzem_backup_$(date +%F)
step() { printf '\n== %s ==\n' "$*"; }
rows() { mariadb -N -e "SELECT COUNT(*) FROM myapp.pzem_readings"; }
spool_count() { local f=("$SPOOL"/*.csv); echo "${#f[@]}"; }
trap 'systemctl start mariadb pzem-read >/dev/null 2>&1 || true' EXIT

step "1/7 checking the new files"
for f in pzem_read.py pzem-read.service pzemWithGraph.php pzem-power pzem-power.path pzem-power.service \
         pzem-passwd pzem-ctl.conf; do
    [ -f "$f" ] || { echo "missing $f" >&2; exit 1; }
done
python3 -c 'import ast, sys; ast.parse(open(sys.argv[1]).read())' pzem_read.py
php -l pzemWithGraph.php
bash -n pzem-power
bash -n pzem-passwd
echo "all files present and free of syntax errors"

step "2/7 full database backup to $BK"
mkdir -p "$BK"
mariadb-dump --single-transaction --routines --events --databases myapp > "$BK/myapp_full.sql"
mariadb-dump --system=users > "$BK/db_users_grants.sql"
chown -R "$U:$U" "$BK"
chmod 700 "$BK"
chmod 600 "$BK"/*.sql
ls -la "$BK"

step "3/7 poller"
install -o "$U" -g "$U" -m 755 pzem_read.py "/home/$U/pzem_read.py"
install -o root -g root -m 644 pzem-read.service /etc/systemd/system/pzem-read.service

step "4/7 services bar helpers"
install -o root -g root -m 755 pzem-power /usr/local/sbin/pzem-power
install -o root -g root -m 755 pzem-passwd /usr/local/sbin/pzem-passwd
install -o root -g root -m 644 pzem-power.path pzem-power.service /etc/systemd/system/
install -o root -g root -m 644 pzem-ctl.conf /etc/tmpfiles.d/pzem-ctl.conf
systemd-tmpfiles --create /etc/tmpfiles.d/pzem-ctl.conf
systemctl daemon-reload
systemctl enable --now pzem-power.path
ls -ld /run/pzem-ctl

step "5/7 web page"
install -o root -g root -m 644 pzemWithGraph.php /var/www/html/pzemWithGraph.php
install -o "$U" -g "$U" -m 644 pzemWithGraph.php "/home/$U/pzemWithGraph.php"  # ~/graphtest links to this copy

step "6/7 restart the poller, then self-test"
systemctl restart pzem-read
echo "poller restarted, collecting readings for 15 s"
sleep 15
systemctl is-active pzem-read
before=$(rows)
echo "self-test: MariaDB stopped for a few seconds; the poller must keep its readings and spool them"
systemctl stop mariadb
sleep 5
systemctl stop pzem-read            # database down, so its buffer has to go to a spool file
spooled=$(spool_count)
echo "spool files written: $spooled"
systemctl start mariadb
systemctl start pzem-read           # loads the spool file(s) before anything else
sleep 8
left=$(spool_count)
after=$(rows)
journalctl -u pzem-read --since "-40 s" --no-pager -o cat | tail -n 12
if [ "$spooled" -ge 1 ] && [ "$left" -eq 0 ] && [ "$after" -gt "$before" ]; then
    echo "SELF-TEST PASSED: $spooled spool file(s) written while MariaDB was down, $((after - before)) readings loaded back"
else
    echo "SELF-TEST FAILED: spooled=$spooled left=$left rows before=$before after=$after (see the log above)"
fi

step "7/7 password for the Shut down / Restart / Start buttons"
if [ -f /etc/pzem_power.ini ]; then
    echo "a password is already set (change it on the page, or reset it with: sudo pzem-passwd)"
else
    /usr/local/sbin/pzem-passwd || echo "no password set yet; set it later with: sudo pzem-passwd"
fi

step "done"
for s in mariadb pzem-read pzem-power.path apache2; do
    printf '%-18s %s\n' "$s" "$(systemctl is-active "$s")"
done
echo "Open: http://$(hostname -I | awk '{print $1}')/pzemWithGraph.php"
