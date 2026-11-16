# PZEM energy monitor on a Raspberry Pi 5 (three meters)

Three PZEM-004T v3 energy meters, read every 0.3 s by a Raspberry Pi 5, stored in MariaDB and shown on a
web dashboard (Live, History, Aggregation, Graph). Meter 1 is on the mains ahead of a voltage stabiliser,
meter 2 on the stabiliser's output (to the AC), meter 3 is a third PZEM added on 12-11-2026.

This folder is a **complete backup taken on 13-11-2026**: the code exactly as it runs on the Pi (every file
checked against the Pi by checksum), the database structure and migrations, the wiring, and the notes on what
was optimised and why the SD card is the critical part. A **full dump of the readings** was taken at the same
time; it is kept on the PC only, not in the Git repository (section 2).

| Read this | For |
|---|---|
| [`OPTIMISATION_SD_CARD_MEMORY_STORAGE.txt`](OPTIMISATION_SD_CARD_MEMORY_STORAGE.txt) | **What we optimised, the memory and storage figures, and the SD card problems (critical)** |
| [`WIRING.txt`](WIRING.txt) | Which wire goes on which Pi pin, for all three meters |
| this README | The system, the files, how to install, restore and back up |

**Not included on purpose:** passwords. `/etc/pzem_db.ini` (the database login) and `/etc/pzem_power.ini`
(the hash of the admin buttons' password) stay on the Pi; section 6 shows how to make new ones.

---

## 1. The system

| Part | Details |
|---|---|
| Computer | Raspberry Pi 5, 8 GB RAM, host name `peace-fair`, user `pi5`, Debian 13 (trixie), 64-bit |
| Storage | 32 GB micro SD card (29.7 GB usable), ext4 mounted `noatime`; no SSD |
| Meters | 3 × PZEM-004T v3 (Modbus-RTU, 9600 8N1, address `0x01`), each on its own Pi UART |
| Serial ports | meter 1 `/dev/ttyAMA0` (UART0), meter 2 `/dev/ttyAMA2` (UART2), meter 3 `/dev/ttyAMA3` (UART3) |
| Database | MariaDB 11.8, database `myapp`, one table `pzem_readings` |
| Web | Apache 2.4 + PHP 8.4, page `http://<pi address>/pzemWithGraph.php` (`?admin` adds the services bar) |

### How the data flows

```
PZEM 1 --UART0--> reader thread 1 -\
PZEM 2 --UART2--> reader thread 2 ---> RAM buffer --every 60 s, 1 transaction--> MariaDB myapp.pzem_readings
PZEM 3 --UART3--> reader thread 3 -/        |                                        ^
                  (each every 0.3 s)        | MariaDB down: after 10 min             | loaded back, oldest first,
                                            v                                        | as soon as MariaDB answers
                                  /var/lib/pzem/spool/*.csv  ------------------------+

browser --HTTP--> Apache + pzemWithGraph.php --SELECT--> MariaDB
browser (?admin) --password--> pzemWithGraph.php --request file--> pzem-power.path --> pzem-power (root)
                                                                   stop reading / shut down / restart / start
```

About 201 readings a minute per meter, about 600 a minute in all, saved with **one database write a minute**.

### The dashboard (`pzemWithGraph.php`)

- **Live:** the latest reading of the chosen meter, a one-minute power trend, state of the services.
- **History:** every stored reading, 10 a page, newest first, with a **Meter** column. **All meters** shows the
  three meters' readings together.
- **Aggregation:** lowest, highest and average of each value over the last hour, day, week or all time.
- **Graph:** power, voltage, current, energy, frequency and power factor over any period, zoomable down to
  single readings. **All meters** draws the three meters together (before, after, meter 3) and adds the
  stabiliser's **loss** and **efficiency** (meter 1 against meter 2).
- **Meter switch** (top right): which meter Live, History, Aggregation and Graph show.
- **`?admin`:** a services bar with Stop reading, Shut down (safe to switch off afterwards), Restart / Start,
  and a database backup (one day or the whole table, as a `.sql.gz` download). The buttons need a password.

---

## 2. Files

All code files sit side by side on purpose: the installers expect them in their own folder.

| File | Installed on the Pi as | What it is |
|---|---|---|
| `pzem_read.py` | `/home/pi5/pzem_read.py` | The poller: reads the 3 meters every 0.3 s, saves once a minute, spools while MariaDB is down, drops corrupted readings |
| `pzem-read.service` | `/etc/systemd/system/` | Starts the poller at boot: meters 1-3 on ttyAMA0/2/3; restarts it on a crash; 30 s to save on stop |
| `pzemWithGraph.php` | `/var/www/html/` (copy in `/home/pi5/`) | The dashboard described above |
| `pzem.php` | `/var/www/html/` | Older simple page, newest reading of meter 1 |
| `pzemWithAggr.php` | `/var/www/html/` | Older page with aggregation, meter 1 only |
| `pzem-power` | `/usr/local/sbin/` | Root helper: carries out the page's Stop reading / Shut down / Restart / Start, nothing else |
| `pzem-passwd` | `/usr/local/sbin/` | `sudo pzem-passwd`: sets or resets the admin buttons' password |
| `pzem-power.path` | `/etc/systemd/system/` | Watches `/run/pzem-ctl` for requests from the page |
| `pzem-power.service` | `/etc/systemd/system/` | Runs `pzem-power` once per request |
| `pzem-ctl.conf` | `/etc/tmpfiles.d/` | Creates `/run/pzem-ctl` (root:www-data, 0770) at every boot |
| `config.txt` | `/boot/firmware/config.txt` | Pi boot configuration; the 3 UART lines are at the end |
| `schema.sql` | database `myapp` | Tables `pzem_readings` (daily partitions) and `pzem_archive`, structure only |
| `pzem_archive.py` | `/usr/local/lib/pzem/` (command `pzem-archive`) | Daily partitions, a copy of every day in S3 (Parquet), days older than 3 months dropped after checking S3 (section 8). **Not installed yet** |
| `pzem-archive.service`, `pzem-archive.timer` | `/etc/systemd/system/` | Run `pzem_archive.py run` every hour |
| `pzem_s3.ini.example` | `/etc/pzem_s3.ini` | Its settings: S3 region, bucket, key; 3 months; time zone; time servers |
| `install_archive.sh` | run on the Pi | Installer of the archive: packages, tests, backup, conversion to partitions, timer |
| `test_archive.py` | | Tests of `pzem_archive.py`; `--mariadb` also against MariaDB, in scratch databases |
| `add_meter_column.sql` | | Applied 03-11-2026: column `meter` (second PZEM) |
| `rename_meter_comment.sql` | | Applied 03-11-2026: meter 1 = before the stabiliser, 2 = after |
| `fix_clock_jumps.sql` | | Applied 02-11-2026: one-off fix of reading times after power cuts |
| `meter3_comment.sql` | | Applied 12-11-2026: meter 3 in the column comment |
| `install.sh` | run on the Pi | Installer of 31-10-2026: poller, services bar, self-test, button password |
| `install_3meter.sh` | run on the Pi | Installer of 12-11-2026: UART3, three-meter poller, page, column comment |
| `test_3meter.py` | | Tests `install_3meter.sh` runs before it changes anything |
| `recover_rejected.py` | | Loads the readings MariaDB refused on 3-10 Nov back in (**not run yet**, see the optimisation notes) |
| `db/pzem_full_2026-11-13_1054.sql.gz` | | **Full database dump**: table structure + all 858,926 readings. **On the PC only, not in Git** (`db/` is in `.gitignore`) |
| `WIRING.txt` | | Wiring of the three meters |
| `OPTIMISATION_SD_CARD_MEMORY_STORAGE.txt` | | Optimisation, memory, storage and SD card notes |
| `MD5SUMS` | | Checksums of every file in the repository: `md5sum -c MD5SUMS` (the dump has its own, `db/MD5SUMS`) |

### The database dump

Kept **outside the Git repository on purpose** (the readings are private): it sits in `github_backup/db/` on
the PC that made this backup, with its checksum in `db/MD5SUMS`. Copy it to a second place (USB drive,
another PC): one copy is not a backup.

| Meter | Readings | First | Last |
|---|---|---|---|
| 1, before the stabiliser (mains) | 469,865 | 2026-10-27 18:08:21 | 2026-11-13 10:53:47 |
| 2, after the stabiliser (to the AC) | 352,455 | 2026-11-02 17:28:00 | 2026-11-13 10:53:47 |
| 3, third PZEM | 36,606 | 2026-11-12 15:38:36 | 2026-11-13 10:53:47 |
| **All** | **858,926** | | |

7.3 MB compressed, 63 MB as SQL. Made by `mariadb-dump --single-transaction` through the page's own backup
(`pzemWithGraph.php?backup=full`). It holds `DROP TABLE` + `CREATE TABLE` + the rows: **loading it replaces the
table**, so every reading newer than the dump is lost. Load it only into an empty or a new database.

---

## 3. Install on a new Pi

1. **Packages**
   ```bash
   sudo apt install apache2 mariadb-server php libapache2-mod-php php-mysql python3-serial python3-pymysql
   ```
2. **Database and its user** (pick a new password; it never goes into this repository)
   ```bash
   sudo mariadb -e "CREATE DATABASE IF NOT EXISTS myapp"
   sudo mariadb myapp < schema.sql            # empty table, or instead: gunzip -c db/pzem_full_*.sql.gz | sudo mariadb myapp
   sudo mariadb -e "CREATE USER pzem@localhost IDENTIFIED BY '<new password>';
                    GRANT SELECT, INSERT ON myapp.pzem_readings TO pzem@localhost;"
   ```
3. **`/etc/pzem_db.ini`** (owner `pi5`, group `www-data`, mode `640`)
   ```ini
   [db]
   host = localhost
   user = pzem
   password = <new password>
   database = myapp
   ```
4. **Serial ports:** add the three UART lines at the end of `config.txt` to `/boot/firmware/config.txt`
   (`dtparam=uart0=on`, `dtoverlay=uart2-pi5`, `dtoverlay=uart3-pi5`), make sure `pi5` is in the `dialout`
   group, reboot. Wire the meters as in `WIRING.txt`; each PZEM also needs mains on its L/N screws.
5. **Code**, from a folder holding these files:
   ```bash
   sudo bash install.sh          # poller + services bar; asks for the admin buttons' password
   sudo bash install_3meter.sh   # three meters, page, column comment (runs test_3meter.py first)
   ```
6. **Check:** open `http://<pi address>/pzemWithGraph.php`, and watch the poller's one line a minute:
   `journalctl -u pzem-read -f` (about 200 readings per meter, 0 bad replies).

## 4. Restore the code on the same Pi

MariaDB, the readings and `/etc/pzem_db.ini` stay as they are.

```bash
md5sum -c MD5SUMS
sudo install -o pi5 -g pi5 -m 755 pzem_read.py /home/pi5/
sudo install -m 644 pzem-read.service pzem-power.path pzem-power.service /etc/systemd/system/
sudo install -m 755 pzem-power pzem-passwd /usr/local/sbin/
sudo install -m 644 pzem-ctl.conf /etc/tmpfiles.d/
sudo install -m 644 pzemWithGraph.php pzem.php pzemWithAggr.php /var/www/html/
sudo systemctl daemon-reload && sudo systemctl restart pzem-read
```

`config.txt`: only check that its last lines are in `/boot/firmware/config.txt`; a change there needs a reboot.

## 5. Back up the database

- **From the page:** `http://<pi address>/pzemWithGraph.php?admin` → Backup → one day (data only, safe to load
  twice) or the whole table (replaces the table when loaded).
- **From a PC:** `curl -o pzem_full.sql.gz "http://<pi address>/pzemWithGraph.php?backup=full"`
- Keep backups **off the SD card**: the card is the part most likely to fail (see the optimisation notes).

## 6. Security notes

- No password, password hash or database login is in this repository. Make new ones as in section 3, and
  set the admin buttons' password with `sudo pzem-passwd`.
- The page uses plain `http` on the local network: the admin password crosses the network unencrypted, so do
  not reuse an important password for it.
- The page's backup address (`?backup=full`) needs no password: anyone who can open the page on the network
  can download every reading. Fine on a home network; put a password on it before the page is reachable
  from outside.

## 7. Daily use

| To | Do |
|---|---|
| See the poller | `journalctl -u pzem-read -f` |
| Switch off the Pi safely | Page `?admin` → **Shut down**, wait for "Safe to switch off the power", then switch off |
| Restart reading | Page `?admin` → **Restart**, or `sudo systemctl restart pzem-read` |
| Check the SD card's free space | `df -h /` (see the optimisation notes for what to do when it gets low) |
| Forgot the admin password | `sudo pzem-passwd` |
| See the partitions and what is in S3 (once installed) | `sudo pzem-archive status` |
| Check settings, clock, S3 access | `sudo pzem-archive check` |

## 8. Daily partitions and the S3 archive (written 16-11-2026, not installed yet)

`pzem_archive.py` keeps the SD card from filling up (see the optimisation notes): readings stay on the Pi for
3 months, every day is also copied to Amazon S3, and a day is dropped from the Pi only once S3 holds an exact copy.
Install it with `sudo bash install_archive.sh` when you are ready. Until `[s3]` in `/etc/pzem_s3.ini` is filled
in, it only adds partitions.

**Partitions, one per day.** `p20261113` holds 13-11-2026; `pmax` at the end catches anything later. Each hour the
job keeps partitions ready for the next 31 days, always adding the day after the last one, so no day is skipped and
no partition ever holds two days. Dropping a partition deletes its file at once, so the space really comes back
(a `DELETE` would not free it). Queries for a period (Graph, Aggregation, one-day backup) only read the days they
need. The primary key becomes `(id, recorded_at)`: MariaDB requires it, and `id` stays `AUTO_INCREMENT`, so the pages
work as before.

**The copy in S3: one Parquet file per day,** e.g.
`s3://<bucket>/pzem/peace-fair/pzem_readings/year=2026/month=11/day=13/pzem_readings_2026-11-13.parquet`.
Parquet keeps every column's exact type (DECIMAL stays decimal, times to the millisecond), is compressed (zstd),
and can be read without loading it into MariaDB: DuckDB on a PC
(`SELECT * FROM 'pzem_readings_2026-11-13.parquet'`), Python pandas, or Amazon Athena straight from S3 (the
`year=/month=/day=` folders let it read only the days asked for). The file also carries its partition, number of
readings and fingerprint; S3 keeps its SHA-256.

**The clock is checked before anything is changed.** The Pi has no RTC battery and starts with an old time after a
power cut. Nothing at all is done (no partition added, nothing uploaded, nothing dropped) unless:
- `systemd-timesyncd` has set the clock since boot;
- a time server asked directly (NTP, `in.pool.ntp.org`, `time.google.com`, `time.cloudflare.com`) agrees within
  60 s. This is Python's standard library (`socket`); no extra package such as `ntplib` is needed;
- the Pi's time zone is **Asia/Kolkata** (India, UTC+05:30, checked with Python's built-in `zoneinfo`). The poller
  stamps readings in the Pi's local time, so this is what makes each partition an Indian day;
- no reading is later than the clock, and the date is not before 14-11-2026.

Uploads and drops also need S3's own clock to agree within 5 minutes: a third check, through a different route.
Just after boot, "clock not set yet" is normal: the job waits for the next hour.

**A drop, one day at a time** (at most one per hourly run): only the oldest partition, and only when it is more than
3 months older than today *and* than the newest reading (a Pi left off for months keeps its last 3 months). Before
the drop the file is downloaded from S3, its SHA-256 checked, and every row compared with the partition. Then, with
the table locked for a second or two (the poller's next save just waits), the partition is checked once more and
dropped. A file that is missing, damaged or out of date is uploaded again first; any difference, and nothing is
dropped. Days changed after their upload (readings loaded late from a spool file, or a fix like
`fix_clock_jumps.sql`) are uploaded again: the last 7 days automatically, all of them with
`sudo pzem-archive run --recheck-all`.

**Before installing:**
1. On the Pi, `timedatectl` must show `Time zone: Asia/Kolkata (IST, +0530)`. If it shows another zone, say so
   before changing it: the readings so far carry that zone's time, and changing it shifts every new reading by the
   difference.
2. Run `recover_rejected.py --apply` first if those readings of 3-10 Nov are wanted, so they are in the first upload.
3. The S3 bucket (AWS console): Block Public Access on (the default), **versioning on** (an upload made again keeps
   the earlier copy), and an IAM user for the Pi with only this policy (put your bucket and folder in):
   ```json
   {"Version": "2012-10-17", "Statement": [
     {"Effect": "Allow", "Action": ["s3:PutObject", "s3:GetObject"],
      "Resource": "arn:aws:s3:::YOUR-BUCKET/pzem/peace-fair/*"},
     {"Effect": "Allow", "Action": "s3:ListBucket", "Resource": "arn:aws:s3:::YOUR-BUCKET",
      "Condition": {"StringLike": {"s3:prefix": "pzem/peace-fair/*"}}}]}
   ```
   No `s3:DeleteObject`: even someone who gets into the Pi cannot delete the archive. Put its access key, the region
   and the bucket (name, `s3://` address or the console link) in `/etc/pzem_s3.ini`, then `sudo pzem-archive check`.

**Get a day back:** `sudo pzem-archive restore 2026-11-13` loads it into table `pzem_restored` (never into
`pzem_readings`); or download the file and open it with DuckDB.

Size in S3: a few MB a day, so a few GB a year.
