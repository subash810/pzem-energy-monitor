#!/bin/bash
# Daily partitions of pzem_readings, a copy of every day in Amazon S3, days older than 3 months dropped from the
# Pi once S3 holds an exact copy (pzem_archive.py). NOT RUN YET: run it on the Pi when you are ready.
# Copy this folder to the Pi (e.g. ~/pzem_archive), then on the Pi:   sudo bash install_archive.sh
#
# Steps: packages -> tests on scratch databases (nothing is changed if one fails) -> backup -> program and settings
# -> table converted to daily partitions (the poller is stopped for that, a minute or two, and saves its buffer
# first) -> MariaDB login for the job -> hourly timer.
# Until /etc/pzem_s3.ini has region and bucket, the timer only adds partitions: nothing is uploaded or dropped.
#
# Before running it, check on the Pi:  timedatectl    -> "Time zone: Asia/Kolkata (IST, +0530)" and
# "System clock synchronized: yes". The conversion refuses to run otherwise (see README section 8).
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
if [ "$(id -u)" -ne 0 ]; then
    echo "Run it with sudo:  sudo bash install_archive.sh" >&2
    exit 1
fi

U=pi5                                   # user the poller runs as
BK=/home/$U/pzem_backup_$(date +%F)_archive
VENV=/opt/pzem-archive                  # Python for the job: Debian's packages plus pyarrow
LIB=/usr/local/lib/pzem
step() { printf '\n== %s ==\n' "$*"; }
trap 'systemctl start mariadb pzem-read >/dev/null 2>&1 || true' EXIT

step "1/8 checking the files"
for f in pzem_archive.py test_archive.py test_3meter.py pzem_read.py pzem-archive.service pzem-archive.timer \
         pzem_s3.ini.example; do
    [ -f "$f" ] || { echo "missing $f" >&2; exit 1; }
done

step "2/8 Python packages"
apt-get install -y python3-venv python3-pymysql python3-boto3 tzdata
apt-get install -y python3-pyarrow 2>/dev/null || echo "python3-pyarrow is not in this Debian release: pip installs it into $VENV"
[ -x "$VENV/bin/python3" ] || python3 -m venv --system-site-packages "$VENV"
"$VENV/bin/python3" -c 'import pyarrow' 2>/dev/null || "$VENV/bin/pip" install --no-cache-dir 'pyarrow>=15'
"$VENV/bin/python3" -c 'import pyarrow, boto3, pymysql; print("pyarrow", pyarrow.__version__, "| boto3", boto3.__version__, "| pymysql", pymysql.__version__)'

step "3/8 tests (scratch databases pzem_archive_test*, created and dropped again; myapp is not touched)"
"$VENV/bin/python3" -B test_archive.py --mariadb

step "4/8 backup to $BK"
mkdir -p "$BK"
mariadb-dump --single-transaction --routines --events --databases myapp > "$BK/myapp_full.sql"
chown -R "$U:$U" "$BK"
chmod 700 "$BK"
chmod 600 "$BK"/*.sql
ls -la "$BK"

step "5/8 program, settings, user pzem-archive"
id pzem-archive >/dev/null 2>&1 || useradd --system --no-create-home --home-dir /nonexistent \
    --shell /usr/sbin/nologin pzem-archive
install -d -m 755 "$LIB"
install -o root -g root -m 644 pzem_archive.py "$LIB/pzem_archive.py"
cat > /usr/local/sbin/pzem-archive <<EOF
#!/bin/sh
# sudo pzem-archive check | status | run --dry-run | restore YYYY-MM-DD    (the timer runs it as user pzem-archive)
exec $VENV/bin/python3 -u $LIB/pzem_archive.py "\$@"
EOF
chmod 755 /usr/local/sbin/pzem-archive
if [ -f /etc/pzem_s3.ini ]; then
    echo "/etc/pzem_s3.ini exists, kept as it is"
else
    install -o root -g pzem-archive -m 640 pzem_s3.ini.example /etc/pzem_s3.ini
    echo "made /etc/pzem_s3.ini: fill in [s3] (region, bucket, keys) later"
fi

step "6/8 the table: daily partitions"
STATUS=$(pzem-archive status 2>&1 || true)
if grep -q "not partitioned yet" <<<"$STATUS"; then
    pzem-archive convert                         # shows the plan and checks clock, time zone and free space
    systemctl stop pzem-read                     # saves its buffer first
    pzem-archive convert --apply
    systemctl start pzem-read
    python3 -B test_3meter.py                    # the poller's saves, into a temporary copy of the new table
else
    echo "already partitioned"
    pzem-archive convert --apply                 # only makes table pzem_archive if it is missing
fi

step "7/8 MariaDB login for the job (user pzem-archive, over the socket, no password)"
mariadb myapp <<'SQL'
CREATE USER IF NOT EXISTS 'pzem-archive'@'localhost' IDENTIFIED VIA unix_socket;
-- ALTER TABLE needs ALTER, CREATE and INSERT; dropping a partition needs DROP
GRANT SELECT, INSERT, CREATE, ALTER, DROP ON myapp.pzem_readings TO 'pzem-archive'@'localhost';
GRANT SELECT, INSERT, UPDATE ON myapp.pzem_archive TO 'pzem-archive'@'localhost';
GRANT LOCK TABLES ON myapp.* TO 'pzem-archive'@'localhost';
SQL
mariadb -e "SHOW GRANTS FOR 'pzem-archive'@'localhost'"

step "8/8 hourly timer"
install -o root -g root -m 644 pzem-archive.service pzem-archive.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now pzem-archive.timer
systemctl start pzem-archive.service || true    # one run now (as user pzem-archive)
journalctl -u pzem-archive --since "-2 min" --no-pager -o cat | tail -n 20 || true

step "done"
pzem-archive check || true
systemctl list-timers pzem-archive.timer --no-pager
echo
echo "Next: fill in [s3] in /etc/pzem_s3.ini (region, bucket, access key), then:  sudo pzem-archive check"
echo "See what it does:  sudo pzem-archive status     journalctl -u pzem-archive -f"
