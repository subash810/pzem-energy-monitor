#!/usr/bin/env python3
"""Daily partitions of myapp.pzem_readings, a copy of every day in Amazon S3 (Parquet), and days older than
3 months dropped from the Pi, one at a time, only after S3 holds an exact copy.

  sudo pzem-archive check                settings, clock, MariaDB rights and S3 access; changes nothing
  sudo pzem-archive status               every partition: readings, in S3 or not, when it is due; changes nothing
  sudo pzem-archive convert [--apply]    once: make the table daily-partitioned (without --apply: the plan only)
  sudo pzem-archive run [--dry-run] [--recheck-all]
                                         the job pzem-archive.timer runs every hour
  sudo pzem-archive restore YYYY-MM-DD   load one archived day from S3 into table pzem_restored

What one run does, in this order. A step that fails stops everything after it.
  1. Table: partitioned the way this script makes it. p20261113 holds 13-11-2026, the partitions follow each other
     day by day, and the last one, pmax, catches anything later. Any other layout: nothing is done.
  2. Clock (the Pi has no RTC battery and starts with an old time after a power cut): systemd-timesyncd must have
     set the clock since boot; a time server asked directly (NTP) must agree within NTP_MAX_OFFSET seconds; the
     Pi's time zone must be the one in the settings (Asia/Kolkata: readings are stamped in the Pi's local time,
     so this is what makes a partition an Indian day); the date must not be earlier than this script; and no
     reading may be later than now. Otherwise NOTHING is done: no partition added, nothing uploaded, nothing
     dropped.
  3. Partitions for the next DAYS_AHEAD days are added, always starting the day after the last one, so a day is
     never skipped and every partition holds exactly its own day.
  4. S3 must be set up in /etc/pzem_s3.ini, and S3's clock must agree with the Pi's within MAX_SKEW seconds:
     a second, independent check of the date before anything is uploaded or dropped.
  5. Every finished day goes to S3 as one Parquet file. It is read back and compared with the database row by row
     before it is uploaded. The last RECHECK_DAYS days are checked again once a day; a day that changed
     (readings loaded late from a spool file) is uploaded again.
  6. Days older than keep_months are dropped, the oldest first, at most drops_per_run per run. Before a drop the
     file is downloaded from S3, its SHA-256 checked, and every row compared with the partition; then, with the
     table locked, the partition is checked once more and dropped. Any difference: nothing is dropped, and the
     day is uploaded again and checked at the next run.

The dates in the file names and partitions are the Pi's local dates, the same time as recorded_at.
Settings: /etc/pzem_s3.ini (example: pzem_s3.ini.example). MariaDB login: over its socket as the user running this
script (unix_socket), so no password is stored: user pzem-archive for the timer, root for sudo.
"""
from __future__ import annotations

import argparse
import base64
import calendar
import configparser
import hashlib
import itertools
import logging
import os
import re
import shutil
import socket
import struct
import sys
import time
import traceback
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qs, unquote, urlparse

log = logging.getLogger("pzem-archive")

# ----------------------------------------------------------------- config ----
CONFIG = "/etc/pzem_s3.ini"
TABLE = "pzem_readings"
ARCHIVE = "pzem_archive"          # which partitions are in S3 (a log; S3 itself is checked before every drop)
RESTORED = "pzem_restored"        # restore loads archived days here, never into pzem_readings
CLOCK_SYNCED = "/run/systemd/timesync/synchronized"  # made by systemd-timesyncd once it set the clock (gone at boot)
EARLIEST_DATE = date(2026, 11, 14)  # a clock earlier than the day this script was written is wrong
TIMEZONE = "Asia/Kolkata"         # the Pi's time zone must be this one (India, UTC+05:30, no summer time)
NTP_SERVERS = ("in.pool.ntp.org", "time.google.com", "time.cloudflare.com")  # asked in turn until one answers
NTP_MAX_OFFSET = 60               # seconds the Pi's clock may differ from the time server's
NTP_EPOCH = 2208988800            # seconds from 1900-01-01 (NTP's start) to 1970-01-01 (Unix time's start)
MAX_SKEW = 300                    # seconds the Pi's clock may differ from S3's (S3 itself refuses beyond 900 s)
FUTURE_SLACK = timedelta(minutes=10)  # a reading this much later than the clock means the clock went back
DAYS_AHEAD = 31                   # partitions kept ready for the days to come (a month without time server is fine)
FIRST_DAY_LIMIT = 300             # convert: at most this many days back get their own partition, older rows go
                                  # into the first one
MAX_NEW_PARTITIONS = 400          # more at once means a wrong date: refused
RECHECK_DAYS = 7                  # uploaded days checked again once a day for readings loaded late
MAX_UPLOADS_PER_RUN = 40
LOCK_WAIT = 20                    # seconds to wait for a table lock; the poller gives up on MariaDB after 30 s
CHUNK = 100_000                   # rows per read from MariaDB and per Parquet row group
FORMAT_VERSION = "1"
ONE_DAY = timedelta(days=1)
PART_RE = re.compile(r"^p(\d{8})$")

COLUMNS = ("id", "meter", "recorded_at", "voltage", "current", "power", "energy_wh", "frequency", "pf", "alarm")
# what the table must hold (display widths of integers left out); anything else and nothing is archived, so a
# column can never be dropped from the Pi without being in S3
COLUMN_TYPES = {"id": "int unsigned", "meter": "tinyint unsigned", "recorded_at": "datetime(3)",
                "voltage": "decimal(6,1)", "current": "decimal(8,3)", "power": "decimal(9,1)",
                "energy_wh": "int unsigned", "frequency": "decimal(4,1)", "pf": "decimal(3,2)", "alarm": "tinyint"}
COLS_SQL = ", ".join(f"`{c}`" for c in COLUMNS)
# Fingerprint of a partition: readings, lowest / highest / sum of ids, and the sum of a CRC32 of every row.
# Any reading added, removed or changed changes it. Only ever compared with another fingerprint made by MariaDB.
FP_SQL = ("SELECT COUNT(*), COALESCE(MIN(`id`), 0), COALESCE(MAX(`id`), 0), COALESCE(SUM(`id`), 0), "
          "COALESCE(SUM(CRC32(CONCAT_WS('|', " + COLS_SQL + "))), 0) FROM `" + TABLE + "` PARTITION (`{part}`)")

ARCHIVE_DDL = f"""CREATE TABLE IF NOT EXISTS `{ARCHIVE}` (
  `part_name` varchar(16) NOT NULL COMMENT 'partition of pzem_readings, pYYYYMMDD',
  `day` date NOT NULL,
  `row_count` int(10) unsigned NOT NULL,
  `sql_fp` varchar(100) NOT NULL COMMENT 'fingerprint of the partition when it was uploaded',
  `sha256` char(64) NOT NULL COMMENT 'of the Parquet file',
  `bytes` int(10) unsigned NOT NULL,
  `s3_key` varchar(400) NOT NULL,
  `s3_version` varchar(200) DEFAULT NULL,
  `uploaded_at` datetime NOT NULL,
  `checked_on` date DEFAULT NULL COMMENT 'last day the partition was compared with its upload',
  `verified_at` datetime DEFAULT NULL COMMENT 'S3 copy downloaded and compared row by row',
  `dropped_at` datetime DEFAULT NULL,
  PRIMARY KEY (`part_name`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='pzem_archive.py: daily partitions of pzem_readings copied to S3'"""
ARCHIVE_FIELDS = ("part_name", "day", "row_count", "sql_fp", "sha256", "bytes", "s3_key", "s3_version",
                  "uploaded_at", "checked_on", "verified_at", "dropped_at")


class ConfigError(Exception):
    """Something wrong in /etc/pzem_s3.ini."""


class LayoutError(Exception):
    """The table is not as this script expects (partitions, columns): nothing is done."""


class VerifyError(Exception):
    """A copy does not match the database: nothing is dropped."""


class S3Error(Exception):
    """S3 could not be reached or refused a request."""


def setup_logging():
    # Under systemd the journal adds its own timestamp, so only print one when run by hand.
    fmt = "%(levelname)s: %(message)s" if os.environ.get("INVOCATION_ID") else "%(asctime)s %(levelname)s: %(message)s"
    logging.basicConfig(level=logging.INFO, format=fmt, datefmt="%H:%M:%S", stream=sys.stdout)


# ------------------------------------------------------------------ dates ----
def to_days(d: date) -> int:
    """MariaDB's TO_DAYS()."""
    return d.toordinal() + 365


def add_months(d: date, months: int) -> date:
    """d moved by whole months; the 31st becomes the last day of a shorter month."""
    y, m = divmod(d.month - 1 + months, 12)
    y, m = d.year + y, m + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def part_name(d: date) -> str:
    return "p" + d.strftime("%Y%m%d")


def part_day(name) -> date | None:
    m = PART_RE.match(name or "")
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1), "%Y%m%d").date()
    except ValueError:
        return None


def part_sql(d: date) -> str:
    return f"PARTITION `{part_name(d)}` VALUES LESS THAN (TO_DAYS('{d + ONE_DAY}'))"


PMAX_SQL = "PARTITION `pmax` VALUES LESS THAN MAXVALUE"


def convert_sql(days) -> str:
    defs = ",\n    ".join([part_sql(d) for d in days] + [PMAX_SQL])
    # every unique key must hold the partitioning column: the primary key becomes (id, recorded_at); id stays
    # AUTO_INCREMENT, so the pages that sort by id work as before
    return (f"ALTER TABLE `{TABLE}`\n  DROP PRIMARY KEY, ADD PRIMARY KEY (`id`, `recorded_at`)\n"
            f"  PARTITION BY RANGE (TO_DAYS(`recorded_at`)) (\n    {defs})")


def reorganize_sql(days) -> str:
    defs = ",\n    ".join([part_sql(d) for d in days] + [PMAX_SQL])
    return f"ALTER TABLE `{TABLE}` REORGANIZE PARTITION `pmax` INTO (\n    {defs})"


@dataclass(frozen=True)
class Part:
    name: str
    day: date | None    # None for pmax
    rows: int           # MariaDB's estimate (information_schema), shown by status only


def parse_layout(rows):
    """Partitions from information_schema.PARTITIONS rows (name, method, expression, description, table_rows) in
    order: a list of Part, the daily ones then pmax; None if the table is not partitioned. LayoutError for any
    other layout than the one this script makes."""
    if not rows:
        raise LayoutError(f"table {TABLE} not found, or no right to see it")
    if len(rows) == 1 and rows[0][0] is None:
        return None
    parts = []
    for i, (name, method, expr, desc, n) in enumerate(rows):
        if (method or "").upper() != "RANGE" or re.sub(r"[`\s]", "", expr or "").lower() != "to_days(recorded_at)":
            raise LayoutError(f"{TABLE} is partitioned by {method} ({expr}), not by RANGE (TO_DAYS(recorded_at))")
        if i == len(rows) - 1:
            if name != "pmax" or str(desc).upper() != "MAXVALUE":
                raise LayoutError(f"the last partition must be pmax VALUES LESS THAN MAXVALUE, found {name} {desc}")
            parts.append(Part(name, None, int(n or 0)))
            continue
        day = part_day(name)
        if day is None:
            raise LayoutError(f"partition {name}: the name is not pYYYYMMDD")
        if str(desc).strip() != str(to_days(day + ONE_DAY)):
            raise LayoutError(f"partition {name} ends at TO_DAYS {desc}, not at the start of the next day "
                              f"({to_days(day + ONE_DAY)})")
        if parts and day != parts[-1].day + ONE_DAY:
            raise LayoutError(f"partition {name} does not follow {parts[-1].name}: the days must follow each other")
        parts.append(Part(name, day, int(n or 0)))
    return parts


def first_day(first_reading: datetime | None, today: date) -> date:
    """First day to get its own partition when a table is converted: the first reading's, at most FIRST_DAY_LIMIT
    days back (older readings, e.g. one with a wrong year, go into the first partition: it has no lower limit)."""
    start = min(first_reading.date(), today) if first_reading else today
    return max(start, today - timedelta(days=FIRST_DAY_LIMIT))


def days_to_add(parts, today: date, first_reading: datetime | None):
    """Days that need a partition so they reach today + DAYS_AHEAD: always the day after the last daily partition,
    so a wrong date can never leave a gap (a partition that would hold several days)."""
    daily = [p for p in parts if p.day]
    start = daily[-1].day + ONE_DAY if daily else first_day(first_reading, today)
    end = today + timedelta(days=DAYS_AHEAD)
    days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    if len(days) > MAX_NEW_PARTITIONS:
        raise LayoutError(f"{len(days)} new partitions would be needed ({days[0]} .. {days[-1]}), more than "
                          f"{MAX_NEW_PARTITIONS}: the date ({today}) or the last partition looks wrong")
    return days


def drop_cutoff(today: date, newest: datetime | None, keep_months: int) -> date:
    """Partitions of days before this date may be dropped: keep_months before today, or before the newest reading
    when that is earlier (a Pi that was off for months keeps its last months of readings)."""
    ref = min(today, newest.date()) if newest else today
    return add_months(ref, -keep_months)


def due_date(day: date, keep_months: int) -> date:
    """About when a day's partition becomes old enough to drop (status only)."""
    return add_months(day + ONE_DAY, keep_months)


# ------------------------------------------------------------------ clock ----
def _ntp_seconds(b: bytes) -> float:
    sec, frac = struct.unpack("!II", b)
    if sec < 2**31:            # NTP's seconds roll over on 2036-02-07: from then on the counter starts again at 0
        sec += 2**32
    return sec - NTP_EPOCH + frac / 2**32


def ntp_offset(server: str, timeout: float = 3.0, port: int = 123) -> float:
    """Seconds the server's clock is ahead of the Pi's, by one SNTP query (RFC 4330) over UDP port 123, with the
    standard library only. OSError when the server does not answer properly."""
    family, _, _, _, addr = socket.getaddrinfo(server, port, type=socket.SOCK_DGRAM)[0]
    with socket.socket(family, socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout)
        t0 = time.time()
        sent = struct.pack("!II", int(t0) + NTP_EPOCH & 0xFFFFFFFF, int((t0 % 1) * 2**32))
        sock.sendto(b"\x23" + 39 * b"\0" + sent, addr)   # version 4, mode 3 (client); our time as transmit time
        data, _ = sock.recvfrom(512)
        t3 = time.time()
    if len(data) < 48:
        raise OSError(f"{server}: short answer")
    mode, stratum = data[0] & 7, data[1]
    if mode != 4 or not 1 <= stratum <= 15:
        raise OSError(f"{server}: not a usable time answer (mode {mode}, stratum {stratum})")
    if data[24:32] != sent:    # the server must echo our transmit time: an answer to our own question
        raise OSError(f"{server}: the answer is not to this question")
    t1, t2 = _ntp_seconds(data[32:40]), _ntp_seconds(data[40:48])
    return ((t1 - t0) + (t2 - t3)) / 2


def ntp_check(servers):
    """(server, offset in seconds, None) from the first server that answers, or (None, None, why none did)."""
    errors = []
    for server in servers:
        try:
            return server, ntp_offset(server), None
        except OSError as exc:
            errors.append(f"{server}: {exc}")
    return None, None, "; ".join(errors) or "no server set"


def local_utc_offset() -> timedelta:
    """The Pi's own time zone's offset from UTC now (the one the poller stamps readings in)."""
    return datetime.now().astimezone().utcoffset()


def zone_utc_offset(name: str) -> timedelta | None:
    """The named time zone's offset from UTC now; None if the zone is unknown (tzdata missing)."""
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo(name)).utcoffset()
    except Exception:
        return None


def local_zone_name() -> str:
    try:
        return os.path.realpath("/etc/localtime").split("zoneinfo/", 1)[1]
    except (OSError, IndexError):
        return time.strftime("%Z")


def fmt_offset(td: timedelta) -> str:
    minutes = int(td.total_seconds() // 60)
    return f"UTC{'+' if minutes >= 0 else '-'}{abs(minutes) // 60:02d}:{abs(minutes) % 60:02d}"


def clock_problems(s, now: datetime, synced: bool, newest: datetime | None, ntp, local_offset, zone_offset):
    """Reasons not to trust the clock: [(text, serious)], empty when it looks right. Not serious = only waiting
    for the time server, normal for a few minutes after boot on a Pi without RTC battery.
    ntp: ntp_check's answer, or None when the NTP check is switched off."""
    out = []
    if not synced:
        out.append((f"the clock has not been set by a time server since boot ({CLOCK_SYNCED} is missing)", False))
    if ntp is not None:
        server, offset, error = ntp
        if offset is None:
            out.append((f"no time server answered ({error})", False))
        elif abs(offset) > NTP_MAX_OFFSET:
            out.append((f"the clock is {abs(offset):.0f} s {'behind' if offset > 0 else 'ahead of'} the time "
                        f"server {server} (at most {NTP_MAX_OFFSET} s is accepted)", True))
    if zone_offset is None:
        out.append((f"time zone {s.timezone} is not known here (is the tzdata package installed?)", True))
    elif local_offset != zone_offset:
        out.append((f"the Pi's time zone is {local_zone_name()} ({fmt_offset(local_offset)}), not {s.timezone} "
                    f"({fmt_offset(zone_offset)}): readings carry the Pi's local time, so the partitions would not "
                    f"be {s.timezone} days. Check with: timedatectl", True))
    if now.date() < EARLIEST_DATE:
        out.append((f"the clock says {now:%Y-%m-%d %H:%M}, earlier than {EARLIEST_DATE}", synced))
    if newest and newest > now + FUTURE_SLACK:
        out.append((f"the newest reading ({newest:%Y-%m-%d %H:%M:%S}) is later than the clock "
                    f"({now:%Y-%m-%d %H:%M:%S}): the clock went back, or a reading has a wrong time", synced))
    return out


def s3_clock_problem(skew: float | None):
    """skew: seconds S3's clock is ahead of the Pi's (None: S3 did not answer)."""
    if skew is None:
        return "S3 did not answer, so the clock could not be compared with S3's"
    if abs(skew) > MAX_SKEW:
        return (f"the Pi's clock is {abs(skew):.0f} s {'behind' if skew > 0 else 'ahead of'} S3's clock "
                f"(at most {MAX_SKEW} s is accepted)")
    return None


# --------------------------------------------------------------- settings ----
BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
REGION = r"[a-z]{2}(?:-[a-z]+)+-\d+"
VHOST_RE = re.compile(rf"^(?P<bucket>[a-z0-9][a-z0-9.-]*?)\.s3(?:[.-](?P<region>{REGION}))?\.amazonaws\.com$")
PATH_HOST_RE = re.compile(rf"^s3(?:[.-](?P<region>{REGION}))?\.amazonaws\.com$")


def parse_bucket(value: str):
    """(bucket, prefix, region or None) from a bucket name, s3://bucket/folder, arn:aws:s3:::bucket/folder, or an
    https link: https://bucket.s3.REGION.amazonaws.com/folder, https://s3.REGION.amazonaws.com/bucket/folder, or
    the S3 console's https://REGION.console.aws.amazon.com/s3/buckets/bucket?region=REGION&prefix=folder/"""
    v = value.strip()
    bucket, prefix, region = None, "", None
    if v.startswith("s3://"):
        bucket, _, prefix = v[5:].partition("/")
    elif v.startswith("arn:aws:s3:::"):
        bucket, _, prefix = v[13:].partition("/")
    elif v.startswith(("https://", "http://")):
        u = urlparse(v)
        host, path = (u.hostname or "").lower(), unquote(u.path)
        query = parse_qs(u.query)
        if host.endswith("console.aws.amazon.com"):
            m = re.match(r"^/s3/(?:buckets|object)/([^/]+)/?(.*)$", path)
            if not m:
                raise ConfigError(f"bucket: cannot find the bucket in the console link {v}")
            bucket = m.group(1)
            prefix = query.get("prefix", [m.group(2)])[0]
            region = query.get("region", [None])[0]
        elif (m := VHOST_RE.match(host)):
            bucket, region, prefix = m.group("bucket"), m.group("region"), path.lstrip("/")
        elif (m := PATH_HOST_RE.match(host)):
            bucket, _, prefix = path.lstrip("/").partition("/")
            region = m.group("region")
        else:
            raise ConfigError(f"bucket: {v} is not an Amazon S3 link")
    else:
        bucket = v
    prefix = prefix.strip("/")
    if not BUCKET_RE.match(bucket or ""):
        raise ConfigError(f"bucket: '{bucket}' (from '{v}') is not a valid S3 bucket name")
    if ".." in prefix.split("/"):
        raise ConfigError(f"bucket: the folder '{prefix}' may not hold '..'")
    return bucket, prefix, region


@dataclass
class Settings:
    database: str = "myapp"
    unix_socket: str = "/run/mysqld/mysqld.sock"
    keep_months: int = 3
    drops_per_run: int = 1
    timezone: str = TIMEZONE
    ntp_servers: tuple = NTP_SERVERS   # empty: the NTP check is switched off
    region: str = ""
    bucket: str = ""
    prefix: str = ""
    access_key_id: str = ""
    secret_access_key: str = ""
    endpoint_url: str = ""   # only for tests against an S3 emulator

    @property
    def s3_ready(self):
        return bool(self.bucket)

    def s3_url(self):
        return f"s3://{self.bucket}/{self.prefix}".rstrip("/") + f" ({self.region})"


def load_settings(path=CONFIG) -> Settings:
    """Settings from the ini file. A missing file is not an error: no S3 then, partitions only."""
    # no interpolation: links copied from the S3 console hold % signs (%2F for /)
    cfg = configparser.ConfigParser(inline_comment_prefixes=(";", "#"), interpolation=None)
    try:
        cfg.read(path)
    except configparser.Error as exc:
        raise ConfigError(f"{path}: {exc}")
    s = Settings()
    get = lambda sec, key, default="": cfg.get(sec, key, fallback=default).strip()  # noqa: E731
    s.database = get("db", "database", s.database)
    s.unix_socket = get("db", "unix_socket", s.unix_socket)
    if not re.match(r"^\w+$", s.database):
        raise ConfigError(f"{path} [db] database: '{s.database}' is not a plain database name")
    try:
        s.keep_months = int(get("archive", "keep_months", "3"))
        s.drops_per_run = int(get("archive", "drops_per_run", "1"))
    except ValueError as exc:
        raise ConfigError(f"{path} [archive]: {exc}")
    if not 1 <= s.keep_months <= 120:
        raise ConfigError(f"{path} [archive] keep_months must be 1 to 120, not {s.keep_months}")
    if not 0 <= s.drops_per_run <= 31:
        raise ConfigError(f"{path} [archive] drops_per_run must be 0 (never drop) to 31, not {s.drops_per_run}")
    s.timezone = get("archive", "timezone") or TIMEZONE
    if not re.match(r"^[A-Za-z0-9_+-]+(/[A-Za-z0-9_+-]+)*$", s.timezone):
        raise ConfigError(f"{path} [archive] timezone: '{s.timezone}' is not a time zone name such as Asia/Kolkata")
    servers = get("archive", "ntp_servers")
    if servers.lower() in ("off", "none", "no"):
        s.ntp_servers = ()
    elif servers:
        s.ntp_servers = tuple(x for x in re.split(r"[\s,]+", servers) if x)

    link = get("s3", "bucket")
    if link:
        s.bucket, link_prefix, link_region = parse_bucket(link)
        s.region = get("s3", "region")
        if link_region and s.region and link_region != s.region:
            raise ConfigError(f"{path} [s3]: region is {s.region} but the bucket link says {link_region}")
        s.region = s.region or link_region or ""
        if not re.match(rf"^{REGION}$", s.region):
            raise ConfigError(f"{path} [s3] region: '{s.region}' is not an AWS region such as ap-south-1")
        prefix = get("s3", "prefix").strip("/")
        if prefix and link_prefix and prefix != link_prefix:
            raise ConfigError(f"{path} [s3]: prefix is '{prefix}' but the bucket link has the folder '{link_prefix}'")
        s.prefix = prefix or link_prefix
        s.access_key_id = get("s3", "access_key_id")
        s.secret_access_key = get("s3", "secret_access_key")
        s.endpoint_url = get("s3", "endpoint_url")
        if bool(s.access_key_id) != bool(s.secret_access_key):
            raise ConfigError(f"{path} [s3]: give both access_key_id and secret_access_key, or neither")
        if s.secret_access_key and os.path.exists(path) and os.stat(path).st_mode & 0o004:
            log.warning("%s holds an S3 secret key and anyone on the Pi can read it: sudo chmod 640 %s", path, path)
    return s


# ---------------------------------------------------------------- parquet ----
def arrow_schema():
    import pyarrow as pa
    return pa.schema([
        pa.field("id", pa.uint32(), False),
        pa.field("meter", pa.uint8(), False),
        pa.field("recorded_at", pa.timestamp("ms"), False),   # the Pi's local time, as in the table
        pa.field("voltage", pa.decimal128(6, 1), False),
        pa.field("current", pa.decimal128(8, 3), False),
        pa.field("power", pa.decimal128(9, 1), False),
        pa.field("energy_wh", pa.uint32(), False),
        pa.field("frequency", pa.decimal128(4, 1), False),
        pa.field("pf", pa.decimal128(3, 2), False),
        pa.field("alarm", pa.int8(), False),
    ])


def _batch(rows, schema):
    import pyarrow as pa
    cols = list(zip(*rows))
    return pa.RecordBatch.from_arrays([pa.array(list(c), type=f.type) for c, f in zip(cols, schema)], schema=schema)


def write_parquet(rows, meta: dict) -> bytes:
    """One Parquet file (zstd) in memory from rows in COLUMNS order; meta is stored in the file as pzem.* keys."""
    import pyarrow as pa
    import pyarrow.parquet as pq
    schema = arrow_schema().with_metadata({f"pzem.{k}": str(v) for k, v in meta.items()})
    sink = pa.BufferOutputStream()
    try:
        with pq.ParquetWriter(sink, schema, compression="zstd") as writer:
            chunk = []
            for row in rows:
                chunk.append(row)
                if len(chunk) >= CHUNK:
                    writer.write_batch(_batch(chunk, schema))
                    chunk = []
            if chunk:
                writer.write_batch(_batch(chunk, schema))
    finally:
        if hasattr(rows, "close"):  # a half-read MariaDB result must be closed before the next query
            rows.close()
    return sink.getvalue().to_pybytes()


def open_parquet(body: bytes):
    """(ParquetFile, its pzem.* description) of a file made by write_parquet; VerifyError for anything else."""
    import pyarrow as pa
    import pyarrow.parquet as pq
    try:
        pf = pq.ParquetFile(pa.BufferReader(body))
    except Exception as exc:
        raise VerifyError(f"not a readable Parquet file: {exc}")
    if not pf.schema_arrow.remove_metadata().equals(arrow_schema()):
        raise VerifyError(f"the file's columns are not the expected ones: {pf.schema_arrow.remove_metadata()}")
    meta = {k.decode()[5:]: v.decode() for k, v in (pf.schema_arrow.metadata or {}).items()
            if k.startswith(b"pzem.")}
    return pf, meta


def parquet_rows(body: bytes):
    """The rows of a file made by write_parquet, as tuples in COLUMNS order."""
    pf, _ = open_parquet(body)
    for batch in pf.iter_batches(batch_size=CHUNK):
        yield from zip(*(c.to_pylist() for c in batch.columns))


def compare_rows(db_rows, file_rows) -> int:
    """Number of rows when both give exactly the same rows in the same order; VerifyError at the first difference."""
    n = 0
    try:
        for a, b in itertools.zip_longest(db_rows, file_rows):
            if a is None:
                raise VerifyError(f"the file has more rows than the partition (row {n + 1}: {b})")
            if b is None:
                raise VerifyError(f"the file ends after {n} rows but the partition has more (next: {a})")
            if tuple(a) != tuple(b):
                raise VerifyError(f"row {n + 1} differs: database {tuple(a)}, file {tuple(b)}")
            n += 1
    finally:
        for it in (db_rows, file_rows):  # a half-read MariaDB result must be closed before the next query
            if hasattr(it, "close"):
                it.close()
    return n


def fp_rows(fp: str) -> int:
    return int(fp.split(":")[0])


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return str(n)


# --------------------------------------------------------------------- S3 ----
def object_key(prefix: str, day: date) -> str:
    """Where a day's file goes: Hive-style folders, so Athena or DuckDB can read the files by date from S3."""
    k = (f"pzem_readings/year={day.year}/month={day.month:02d}/day={day.day:02d}/"
         f"pzem_readings_{day.isoformat()}.parquet")
    return f"{prefix}/{k}" if prefix else k


class S3:
    """The few S3 calls this script makes. The Pi's IAM user needs only PutObject and GetObject under the folder
    (plus ListBucket, so a missing file is reported as missing rather than as access denied); no delete."""

    def __init__(self, s: Settings):
        import boto3
        from botocore.config import Config
        keys = {}
        if s.access_key_id:
            keys = {"aws_access_key_id": s.access_key_id, "aws_secret_access_key": s.secret_access_key}
        self.client = boto3.session.Session(region_name=s.region, **keys).client(
            "s3", endpoint_url=s.endpoint_url or None,
            config=Config(retries={"max_attempts": 5, "mode": "standard"}, connect_timeout=10, read_timeout=120))
        self.bucket, self.prefix = s.bucket, s.prefix

    def key(self, day: date) -> str:
        return object_key(self.prefix, day)

    def url(self, key):
        return f"s3://{self.bucket}/{key}"

    def _call(self, what, fn, **kw):
        from botocore.exceptions import BotoCoreError, ClientError
        try:
            return fn(Bucket=self.bucket, **kw)
        except ClientError as exc:
            err = exc.response.get("Error", {})
            raise S3Error(f"{what}: {err.get('Code', '?')} {err.get('Message', '')}".strip())
        except BotoCoreError as exc:
            raise S3Error(f"{what}: {exc}")

    def clock_skew(self) -> float | None:
        """Seconds S3's clock is ahead of the Pi's, from the Date header of any answer (even an error, such as the
        RequestTimeTooSkewed S3 sends when the clock is far off). None when S3 does not answer at all."""
        from email.utils import parsedate_to_datetime
        from botocore.exceptions import BotoCoreError, ClientError
        try:
            headers = self.client.head_bucket(Bucket=self.bucket)["ResponseMetadata"]["HTTPHeaders"]
        except ClientError as exc:
            headers = exc.response.get("ResponseMetadata", {}).get("HTTPHeaders", {})
        except BotoCoreError as exc:
            log.warning("S3 does not answer: %s", exc)
            return None
        if not headers.get("date"):
            return None
        return (parsedate_to_datetime(headers["date"]) - datetime.now(timezone.utc)).total_seconds()

    def head(self, key):
        """{size, metadata, checksum_sha256, version} of an object, or None if it does not exist."""
        from botocore.exceptions import BotoCoreError, ClientError
        try:
            r = self.client.head_object(Bucket=self.bucket, Key=key, ChecksumMode="ENABLED")
        except ClientError as exc:
            code = str(exc.response.get("Error", {}).get("Code", ""))
            if code in ("404", "NoSuchKey", "NotFound"):
                return None
            raise S3Error(f"looking up {self.url(key)}: {code} {exc.response.get('Error', {}).get('Message', '')}")
        except BotoCoreError as exc:
            raise S3Error(f"looking up {self.url(key)}: {exc}")
        return {"size": r["ContentLength"],
                "metadata": {k.replace("-", "_"): v for k, v in r.get("Metadata", {}).items()},
                "checksum_sha256": r.get("ChecksumSHA256"), "version": r.get("VersionId")}

    def put(self, key, body: bytes, sha256_hex: str, metadata: dict):
        """Upload; S3 refuses it unless the bytes it received have this SHA-256. Returns the version id (if any).
        Metadata names go with - instead of _ (they travel as HTTP headers, and some proxies drop names with _)."""
        r = self._call(f"uploading {self.url(key)}", self.client.put_object, Key=key, Body=body,
                       ChecksumSHA256=base64.b64encode(bytes.fromhex(sha256_hex)).decode(),
                       ContentType="application/vnd.apache.parquet",
                       Metadata={k.replace("_", "-"): str(v) for k, v in metadata.items()})
        return r.get("VersionId")

    def get(self, key) -> bytes:
        r = self._call(f"downloading {self.url(key)}", self.client.get_object, Key=key, ChecksumMode="ENABLED")
        try:
            return r["Body"].read()
        except Exception as exc:  # includes a checksum that does not match while reading
            raise S3Error(f"downloading {self.url(key)}: {exc}")


# --------------------------------------------------------------- MariaDB ----
class Db:
    """Every SQL statement of this script. Partition names are only ever used after parse_layout checked them."""

    def __init__(self, conn, database):
        self.conn, self.database = conn, database
        self.execute(f"SET SESSION lock_wait_timeout = {LOCK_WAIT}")

    @classmethod
    def connect(cls, s: Settings):
        import pwd
        import pymysql
        user = pwd.getpwuid(os.geteuid()).pw_name
        try:
            conn = pymysql.connect(unix_socket=s.unix_socket, user=user, database=s.database, autocommit=True,
                                   connect_timeout=5, read_timeout=900, write_timeout=900, charset="utf8mb4")
        except pymysql.err.OperationalError as exc:
            code = exc.args[0] if exc.args else 0
            if code in (1045, 1698):
                raise ConfigError(f"MariaDB has no login for user '{user}' over its socket "
                                  f"(run as root with sudo, or see install_archive.sh): {exc}")
            if code == 1049:
                raise ConfigError(f"MariaDB database '{s.database}' does not exist")
            if code in (2002, 2003):
                raise ConfigError(f"MariaDB is not running ({s.unix_socket}): systemctl status mariadb")
            raise
        return cls(conn, s.database)

    def execute(self, sql, args=None):
        with self.conn.cursor() as cur:
            cur.execute(sql, args)
            return cur.rowcount

    def all(self, sql, args=None):
        with self.conn.cursor() as cur:
            cur.execute(sql, args)
            return cur.fetchall()

    def one(self, sql, args=None):
        rows = self.all(sql, args)
        return rows[0] if rows else None

    def try_lock(self) -> bool:
        """Only one pzem-archive at a time (the timer and a manual run). Released when the connection ends."""
        return self.one("SELECT GET_LOCK(%s, 0)", (f"pzem_archive.{self.database}",))[0] == 1

    def partitions(self):
        return parse_layout(self.all(
            "SELECT PARTITION_NAME, PARTITION_METHOD, PARTITION_EXPRESSION, PARTITION_DESCRIPTION, TABLE_ROWS "
            "FROM information_schema.PARTITIONS WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s "
            "ORDER BY PARTITION_ORDINAL_POSITION", (self.database, TABLE)))

    def columns(self) -> dict:
        return dict(self.all("SELECT COLUMN_NAME, COLUMN_TYPE FROM information_schema.COLUMNS "
                             "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s", (self.database, TABLE)))

    def primary_key(self):
        return [r[0] for r in self.all(
            "SELECT COLUMN_NAME FROM information_schema.STATISTICS WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s "
            "AND INDEX_NAME = 'PRIMARY' ORDER BY SEQ_IN_INDEX", (self.database, TABLE))]

    def reading_range(self):
        """(first, newest) recorded_at of all readings, None if there are none. One look per meter in the
        (meter, recorded_at) index, not a scan of the table."""
        return tuple(self.one(f"SELECT MIN(f), MAX(l) FROM (SELECT MIN(`recorded_at`) f, MAX(`recorded_at`) l "
                              f"FROM `{TABLE}` GROUP BY `meter`) t"))

    def fingerprint(self, part) -> str:
        return ":".join(str(int(v)) for v in self.one(FP_SQL.format(part=part)))

    @contextmanager
    def snapshot(self):
        """Every query inside sees the table as it was at the start (InnoDB consistent snapshot)."""
        self.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY")
        try:
            yield
        finally:
            self.execute("ROLLBACK")  # read only: nothing to keep

    def rows(self, part):
        """The partition's rows in COLUMNS order, by id, read in chunks so a day never sits in memory at once."""
        import pymysql.cursors
        cur = self.conn.cursor(pymysql.cursors.SSCursor)
        try:
            cur.execute(f"SELECT {COLS_SQL} FROM `{TABLE}` PARTITION (`{part}`) ORDER BY `id`")
            while True:
                chunk = cur.fetchmany(CHUNK)
                if not chunk:
                    break
                yield from chunk
        finally:
            cur.close()

    def add_partitions(self, days):
        self.execute(reorganize_sql(days))

    def convert(self, days):
        self.execute(convert_sql(days))

    def drop_if_unchanged(self, part, fp):
        """With the table locked against every write: drop the partition if its fingerprint is still fp.
        (dropped, fingerprint found). The poller's save waits for the lock, a few seconds at most."""
        self.execute(f"LOCK TABLES `{TABLE}` WRITE")
        try:
            now = self.fingerprint(part)
            if now != fp:
                return False, now
            self.execute(f"ALTER TABLE `{TABLE}` DROP PARTITION `{part}`")
            return True, now
        finally:
            self.execute("UNLOCK TABLES")

    def archive_table_exists(self) -> bool:
        return bool(self.one("SELECT COUNT(*) FROM information_schema.TABLES WHERE TABLE_SCHEMA = %s "
                             "AND TABLE_NAME = %s", (self.database, ARCHIVE))[0])

    def create_archive_table(self):
        self.execute(ARCHIVE_DDL)

    def archive_all(self) -> dict:
        rows = self.all(f"SELECT {', '.join(ARCHIVE_FIELDS)} FROM `{ARCHIVE}`")
        return {r[0]: dict(zip(ARCHIVE_FIELDS, r)) for r in rows}

    def archive_save(self, rec: dict):
        cols = ", ".join(ARCHIVE_FIELDS)
        marks = ", ".join(["%s"] * len(ARCHIVE_FIELDS))
        upd = ", ".join(f"{f} = VALUES({f})" for f in ARCHIVE_FIELDS[1:])
        self.execute(f"INSERT INTO `{ARCHIVE}` ({cols}) VALUES ({marks}) ON DUPLICATE KEY UPDATE {upd}",
                     tuple(rec.get(f) for f in ARCHIVE_FIELDS))

    def archive_mark(self, name, **fields):
        bad = set(fields) - set(ARCHIVE_FIELDS[1:])
        if bad:
            raise ValueError(f"unknown fields {bad}")
        sets = ", ".join(f"{f} = %s" for f in fields)
        self.execute(f"UPDATE `{ARCHIVE}` SET {sets} WHERE part_name = %s", (*fields.values(), name))

    def table_bytes(self) -> int:
        r = self.one("SELECT DATA_LENGTH + INDEX_LENGTH FROM information_schema.TABLES "
                     "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s", (self.database, TABLE))
        return int(r[0] or 0) if r else 0

    def free_bytes(self):
        """Free space where MariaDB keeps its files (the parent folder: the data folder itself is closed to
        other users)."""
        datadir = self.one("SELECT @@datadir")[0]
        try:
            return shutil.disk_usage(os.path.dirname(datadir.rstrip("/")) or "/").free
        except OSError:
            return None

    def count_all(self) -> int:
        return int(self.one(f"SELECT COUNT(*) FROM `{TABLE}`")[0])

    def grants(self):
        return [r[0] for r in self.all("SHOW GRANTS")]

    def ensure_restore_table(self, table):
        if not self.one("SELECT COUNT(*) FROM information_schema.TABLES WHERE TABLE_SCHEMA = %s "
                        "AND TABLE_NAME = %s", (self.database, table))[0]:
            self.execute(f"CREATE TABLE `{table}` LIKE `{TABLE}`")
            options = self.one("SELECT CREATE_OPTIONS FROM information_schema.TABLES WHERE TABLE_SCHEMA = %s "
                               "AND TABLE_NAME = %s", (self.database, table))[0] or ""
            if "partitioned" in options:
                self.execute(f"ALTER TABLE `{table}` REMOVE PARTITIONING")

    def insert_ignore(self, table, rows) -> int:
        sql = f"INSERT IGNORE INTO `{table}` ({COLS_SQL}) VALUES ({', '.join(['%s'] * len(COLUMNS))})"
        added = 0
        for chunk in iter(lambda it=iter(rows): list(itertools.islice(it, 5000)), []):
            self.conn.begin()
            with self.conn.cursor() as cur:
                added += cur.executemany(sql, chunk) or 0
            self.conn.commit()
        return added


def normalize_type(t: str) -> str:
    return re.sub(r"\b(tinyint|smallint|mediumint|int|bigint)\(\d+\)", r"\1", t.lower()).strip()


def column_problems(cols: dict):
    have = {k: normalize_type(v) for k, v in cols.items()}
    problems = [f"column {c} is missing" for c in COLUMN_TYPES if c not in have]
    problems += [f"column {c} ({have[c]}) is not archived by this script" for c in have if c not in COLUMN_TYPES]
    problems += [f"column {c} is {have[c]}, expected {t}" for c, t in COLUMN_TYPES.items()
                 if c in have and have[c] != t]
    return problems


# --------------------------------------------------------------- the job ----
class Archiver:
    """The steps of a run. db and s3 are passed in, so the tests can give stand-ins; so are the clock and the
    time-server check."""

    def __init__(self, s: Settings, db, s3=None, now=datetime.now, clock_synced=None, ntp=None, offsets=None,
                 dry_run=False, host=None):
        self.s, self.db, self.s3, self.now, self.dry_run = s, db, s3, now, dry_run
        self.clock_synced = clock_synced or (lambda: os.path.exists(CLOCK_SYNCED))
        self.ntp = ntp or (lambda: ntp_check(s.ntp_servers) if s.ntp_servers else None)
        self.offsets = offsets or (lambda: (local_utc_offset(), zone_utc_offset(s.timezone)))
        self.host = host or socket.gethostname()

    def clock_problems(self, now, newest):
        return clock_problems(self.s, now, self.clock_synced(), newest, self.ntp(), *self.offsets())

    # --- checks
    def table_parts(self):
        problems = column_problems(self.db.columns())
        if problems:
            raise LayoutError("; ".join(problems))
        parts = self.db.partitions()
        if parts is None:
            raise LayoutError(f"{TABLE} is not partitioned yet: run  sudo pzem-archive convert")
        return parts

    # --- the hourly run
    def run(self, recheck_all=False) -> int:
        """0 when everything due was done (or the clock is not set yet, normal just after boot), 1 otherwise."""
        parts = self.table_parts()
        if not self.db.archive_table_exists():
            raise LayoutError(f"table {ARCHIVE} is missing: run  sudo pzem-archive convert --apply")
        now = self.now()
        today = now.date()
        first, newest = self.db.reading_range()
        problems = self.clock_problems(now, newest)
        if problems:
            for text, _ in problems:
                log.warning("nothing done: %s", text)
            # waiting for the time server is normal after boot; anything else needs a look
            return 1 if any(serious for _, serious in problems) else 0

        parts = self.ensure_partitions(parts, today, first)
        if self.s3 is None:
            log.info("S3 is not set up in %s yet: nothing uploaded, nothing dropped", CONFIG)
            return 0
        problem = s3_clock_problem(self.s3.clock_skew())
        if problem:
            log.error("nothing uploaded or dropped: %s", problem)
            return 1
        ok = self.upload_days(parts, today, recheck_all)
        ok = self.drop_days(today, newest) and ok
        return 0 if ok else 1

    def ensure_partitions(self, parts, today, first):
        days = days_to_add(parts, today, first)
        if not days:
            return parts
        if self.dry_run:
            log.info("would add %d daily partitions, %s .. %s", len(days), part_name(days[0]), part_name(days[-1]))
            return parts
        t = time.monotonic()
        self.db.add_partitions(days)
        log.info("added %d daily partitions, %s .. %s (%.1f s)", len(days), part_name(days[0]),
                 part_name(days[-1]), time.monotonic() - t)
        return self.db.partitions()

    def upload_days(self, parts, today, recheck_all=False) -> bool:
        records = self.db.archive_all()
        ok, uploads = True, 0
        for p in parts:
            if p.day is None or p.day >= today:     # pmax, today and the days to come are not finished
                continue
            rec = records.get(p.name)
            try:
                if rec is None or rec["dropped_at"]:
                    reason = "finished day"
                elif recheck_all or (p.day >= today - timedelta(days=RECHECK_DAYS)
                                     and (rec["checked_on"] or date.min) < today):
                    fp = self.db.fingerprint(p.name)
                    if fp == rec["sql_fp"]:
                        if not self.dry_run:
                            self.db.archive_mark(p.name, checked_on=today)
                        continue
                    reason = f"changed since its upload: {rec['row_count']} -> {fp_rows(fp)} readings"
                else:
                    continue
                if uploads >= MAX_UPLOADS_PER_RUN:
                    log.info("%d days uploaded in this run, the others follow in the next runs", uploads)
                    break
                if self.dry_run:
                    log.info("would upload %s (%s)", p.name, reason)
                    continue
                log.info("uploading %s (%s)", p.name, reason)
                self.export(p, today)
                uploads += 1
            except (S3Error, VerifyError) as exc:
                log.error("%s NOT uploaded: %s", p.name, exc)
                ok = False
        return ok

    def export(self, p: Part, today: date):
        """The partition as a Parquet file, compared row by row with the database, uploaded, recorded."""
        meta = {"partition": p.name, "day": p.day.isoformat(), "table": f"{self.db.database}.{TABLE}",
                "host": self.host, "format": FORMAT_VERSION, "timezone": self.s.timezone,
                "utc_offset": fmt_offset(self.offsets()[0]),
                "exported_at": self.now().isoformat(timespec="seconds")}
        with self.db.snapshot():  # the fingerprint and both reads see the same rows
            fp = self.db.fingerprint(p.name)
            meta.update(sql_fp=fp, rows=str(fp_rows(fp)))
            body = write_parquet(self.db.rows(p.name), meta)
            n = compare_rows(self.db.rows(p.name), parquet_rows(body))
        if n != fp_rows(fp):
            raise VerifyError(f"{n} rows read, the fingerprint says {fp_rows(fp)}")
        sha = hashlib.sha256(body).hexdigest()
        key = self.s3.key(p.day)
        version = self.s3.put(key, body, sha, {**meta, "sha256": sha})
        head = self.s3.head(key)
        if head is None or head["size"] != len(body) or head["metadata"].get("sha256") != sha:
            raise VerifyError(f"S3 does not show {self.s3.url(key)} as just uploaded: {head}")
        self.db.archive_save({"part_name": p.name, "day": p.day, "row_count": n, "sql_fp": fp, "sha256": sha,
                              "bytes": len(body), "s3_key": key, "s3_version": version or head.get("version"),
                              "uploaded_at": self.now().replace(microsecond=0), "checked_on": today,
                              "verified_at": None, "dropped_at": None})
        log.info("uploaded %s: %d readings, %s, %s", p.name, n, human(len(body)), self.s3.url(key))
        return fp

    def drop_days(self, today, newest) -> bool:
        cutoff = drop_cutoff(today, newest, self.s.keep_months)
        for _ in range(self.s.drops_per_run):
            parts = self.db.partitions()
            first = parts[0]
            if first.day is None or first.day >= cutoff:
                return True                       # nothing old enough
            if sum(1 for p in parts if p.day) < 2:
                return True                       # never the last daily partition
            if self.dry_run:
                log.info("would check %s against S3 and drop it (days before %s may go)", first.name, cutoff)
                return True
            try:
                self.verify_and_drop(first, today, cutoff)
            except (S3Error, VerifyError) as exc:
                log.error("%s NOT dropped: %s", first.name, exc)
                return False
        return True

    def verify_and_drop(self, p: Part, today: date, cutoff: date):
        if p.day is None or p.day >= cutoff or p.day >= add_months(today, -self.s.keep_months):
            raise VerifyError(f"{p.name} is not older than {self.s.keep_months} months")  # never reached; a guard
        key = self.s3.key(p.day)
        head = self.s3.head(key)
        fp = self.db.fingerprint(p.name)
        if head is None or head["metadata"].get("sql_fp") != fp or head["metadata"].get("partition") != p.name:
            log.warning("%s: %s; uploading it again before the drop", p.name,
                        "not in S3" if head is None else "the copy in S3 is not of the partition as it is now")
            self.export(p, today)
            head = self.s3.head(key)
            if head is None:
                raise VerifyError(f"{self.s3.url(key)} still missing after the upload")
        md = head["metadata"]

        body = self.s3.get(key)
        sha = hashlib.sha256(body).hexdigest()
        if sha != md.get("sha256"):
            raise VerifyError(f"the downloaded file's SHA-256 is {sha[:16]}.., S3 lists {md.get('sha256', '?')[:16]}..")
        if head.get("checksum_sha256") and head["checksum_sha256"] != base64.b64encode(bytes.fromhex(sha)).decode():
            raise VerifyError("the downloaded file does not match the checksum S3 keeps for it")
        _, file_meta = open_parquet(body)
        if file_meta.get("partition") != p.name or file_meta.get("sql_fp") != md.get("sql_fp"):
            raise VerifyError(f"the file describes itself as {file_meta.get('partition')} "
                              f"{file_meta.get('sql_fp')}, expected {p.name} {md.get('sql_fp')}")
        with self.db.snapshot():
            fp = self.db.fingerprint(p.name)
            if fp != md.get("sql_fp"):
                raise VerifyError("the partition changed after the file was uploaded; it is uploaded again and "
                                  "checked at the next run")
            n = compare_rows(self.db.rows(p.name), parquet_rows(body))

        dropped, found = self.db.drop_if_unchanged(p.name, fp)
        if not dropped:
            raise VerifyError(f"readings were added or changed while it was checked ({fp_rows(fp)} -> "
                              f"{fp_rows(found)}); it is uploaded again and checked at the next run")
        when = self.now().replace(microsecond=0)
        self.db.archive_mark(p.name, verified_at=when, dropped_at=when)
        log.info("dropped %s: its %d readings are in %s (downloaded, SHA-256 and every row checked)",
                 p.name, n, self.s3.url(key))


# --------------------------------------------------------------- commands ----
def cmd_run(s, db, s3, args) -> int:
    return Archiver(s, db, s3, dry_run=args.dry_run).run(recheck_all=args.recheck_all)


def cmd_status(s, db, s3, args) -> int:
    now = datetime.now()
    parts = db.partitions()
    first, newest = db.reading_range()
    print(f"Table {db.database}.{TABLE}: readings from {first} to {newest}")
    arch = Archiver(s, db, s3)
    ntp = arch.ntp()
    print(f"Clock: {now:%Y-%m-%d %H:%M:%S} {local_zone_name()} ({fmt_offset(local_utc_offset())}), "
          f"{'set by a time server' if arch.clock_synced() else 'NOT set by a time server yet'}"
          + (f"; {ntp[0]} says {ntp[1]:+.3f} s" if ntp and ntp[1] is not None else ""))
    for text, _ in arch.clock_problems(now, newest):
        print(f"  problem: {text}")
    print(f"S3: {s.s3_url() if s.s3_ready else 'not set up in ' + CONFIG}")
    if parts is None:
        print(f"\n{TABLE} is not partitioned yet: sudo pzem-archive convert")
        return 0
    records = db.archive_all() if db.archive_table_exists() else {}
    cutoff = drop_cutoff(now.date(), newest, s.keep_months)
    print(f"Kept: {s.keep_months} months; days before {cutoff} are dropped once S3 has them "
          f"({s.drops_per_run} per run)\n")
    print(f"  {'partition':<11} {'readings':>10}  {'in S3 (uploaded, size)':<28} drop")
    for p in parts:
        rec = records.get(p.name)
        s3txt = f"{rec['uploaded_at']:%Y-%m-%d %H:%M}, {human(rec['bytes'])}" if rec and not rec["dropped_at"] else "-"
        if p.day is None:
            drop = "never (catches later readings)"
        elif p.day < cutoff:
            drop = "due now"
        else:
            drop = f"from {due_date(p.day, s.keep_months)}"
        print(f"  {p.name:<11} {p.rows:>10,}  {s3txt:<28} {drop}")
    gone = sorted(r["part_name"] for r in records.values() if r["dropped_at"])
    if gone:
        print(f"\nDropped after the S3 check: {len(gone)} days, {gone[0]} .. {gone[-1]}")
    print("\n(readings: MariaDB's estimate; 'in S3' from table pzem_archive. Before every drop S3 itself is checked.)")
    return 0


def cmd_convert(s, db, s3, args) -> int:
    parts = db.partitions()
    if parts is not None:
        print(f"{TABLE} is already partitioned by day ({len(parts)} partitions); nothing to convert")
        if args.apply and not db.archive_table_exists():
            db.create_archive_table()
            print(f"created table {ARCHIVE}")
        return 0
    problems = column_problems(db.columns())
    if problems:
        raise LayoutError("; ".join(problems))
    pk = db.primary_key()
    if pk != ["id"]:
        raise LayoutError(f"the primary key is ({', '.join(pk)}), expected (id)")
    now = datetime.now()
    first, newest = db.reading_range()
    problems = Archiver(s, db).clock_problems(now, newest)
    if problems:
        raise LayoutError("the partitions depend on today's date: " + "; ".join(t for t, _ in problems))
    days = days_to_add([], now.date(), first)
    size, free = db.table_bytes(), db.free_bytes()
    print(f"Readings {first} .. {newest}; table {human(size)}, free space {human(free) if free else '?'}")
    print(f"Plan: {len(days)} daily partitions {part_name(days[0])} .. {part_name(days[-1])} and pmax; "
          f"primary key (id) -> (id, recorded_at)\n")
    sql = convert_sql(days).split("\n")
    print("\n".join(sql[:5] + (["    ..."] + sql[-2:] if len(sql) > 7 else sql[5:])) + "\n")
    need = 2 * size + 2**30
    if free is not None and free < need:
        raise LayoutError(f"the rebuild needs about {human(need)} free (a full copy of the table and room to "
                          f"spare), only {human(free)} is free")
    if not args.apply:
        print("Nothing changed. To do it: stop the poller (it saves its buffer), convert, start it again:\n"
              "  sudo systemctl stop pzem-read && sudo pzem-archive convert --apply; sudo systemctl start pzem-read")
        return 0
    if not db.try_lock():
        raise LayoutError("another pzem-archive is running")
    before = db.count_all()
    t = time.monotonic()
    db.create_archive_table()
    db.convert(days)
    after = db.count_all()
    print(f"converted in {time.monotonic() - t:.0f} s: {len(db.partitions())} partitions, "
          f"{after:,} readings (before: {before:,})")
    if after != before:
        log.error("the number of readings changed during the conversion: was the poller still running?")
        return 1
    return 0


def cmd_restore(s, db, s3, args) -> int:
    day = date.fromisoformat(args.day)
    if s3 is None:
        raise ConfigError(f"S3 is not set up in {CONFIG}")
    key = s3.key(day)
    head = s3.head(key)
    if head is None:
        raise S3Error(f"{s3.url(key)} does not exist")
    body = s3.get(key)
    if hashlib.sha256(body).hexdigest() != head["metadata"].get("sha256"):
        raise VerifyError("the downloaded file's SHA-256 does not match the one stored with it")
    _, meta = open_parquet(body)
    db.ensure_restore_table(args.into)
    added = db.insert_ignore(args.into, parquet_rows(body))
    print(f"{s3.url(key)}: {meta.get('rows')} readings, {added} added to table {args.into} "
          f"(the others were there already)")
    return 0


def cmd_check(s, db, s3, args) -> int:
    failed = []

    def check(name, ok, detail=""):
        print(("ok    " if ok else "FAIL  ") + name + (f"  ({detail})" if detail else ""))
        if not ok:
            failed.append(name)

    for mod in ("pymysql", "pyarrow", "boto3"):
        try:
            m = __import__(mod)
            check(f"python module {mod}", True, getattr(m, "__version__", ""))
        except ImportError as exc:
            check(f"python module {mod}", False, str(exc))
    problems = column_problems(db.columns())
    check("columns of pzem_readings as expected", not problems, "; ".join(problems))
    try:
        parts = db.partitions()
        check("pzem_readings partitioned by day", parts is not None,
              f"{len(parts)} partitions, {parts[0].name} .. {parts[-1].name}" if parts else "run convert")
    except LayoutError as exc:
        check("pzem_readings partitioned by day", False, str(exc))
    check(f"table {ARCHIVE} exists", db.archive_table_exists())
    print("      MariaDB rights: " + " | ".join(db.grants()))
    first, newest = db.reading_range()
    now = datetime.now()
    arch = Archiver(s, db, s3)
    ntp = arch.ntp()
    if ntp is None:
        print("      NTP check switched off ([archive] ntp_servers = off)")
    else:
        check("a time server answers and agrees", ntp[1] is not None and abs(ntp[1]) <= NTP_MAX_OFFSET,
              f"{ntp[0]}: {ntp[1]:+.3f} s" if ntp[1] is not None else ntp[2])
    local, zone = arch.offsets()
    check(f"time zone {s.timezone}", zone is not None and local == zone,
          f"the Pi: {local_zone_name()} {fmt_offset(local)}" + (f", {s.timezone}: {fmt_offset(zone)}" if zone else ""))
    problems = clock_problems(s, now, arch.clock_synced(), newest, ntp, local, zone)
    check(f"clock {now:%Y-%m-%d %H:%M:%S} trusted", not problems, "; ".join(t for t, _ in problems))
    if s3 is None:
        check(f"S3 set up in {CONFIG}", False, "region and bucket are empty")
    else:
        try:
            problem = s3_clock_problem(s3.clock_skew())
            check(f"S3 {s.s3_url()} answers, clocks agree", problem is None, problem or "")
            key = f"{s.prefix}/_check/{socket.gethostname()}.txt".lstrip("/")
            body = f"pzem-archive check {now:%Y-%m-%d %H:%M:%S}\n".encode()
            sha = hashlib.sha256(body).hexdigest()
            s3.put(key, body, sha, {"sha256": sha})
            check("S3: upload and download a small test file", s3.get(key) == body, s3.url(key))
        except S3Error as exc:
            check("S3: upload and download a small test file", False, str(exc))
    print(f"\n{len(failed)} problem(s)" if failed else "\nall checks passed")
    return 1 if failed else 0


def main(argv=None) -> int:
    setup_logging()
    ap = argparse.ArgumentParser(prog="pzem-archive", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="partitions, uploads, drops (what the timer runs)")
    r.add_argument("--dry-run", action="store_true", help="show what would be done, change nothing")
    r.add_argument("--recheck-all", action="store_true",
                   help="compare every uploaded day with the database, upload again those that changed")
    sub.add_parser("status", help="partitions and what is in S3; changes nothing")
    c = sub.add_parser("convert", help="make the table daily-partitioned (once)")
    c.add_argument("--apply", action="store_true", help="do it (without: show the plan only)")
    sub.add_parser("check", help="settings, clock, MariaDB rights, S3 access")
    rs = sub.add_parser("restore", help="load one day from S3 into a separate table")
    rs.add_argument("day", help="YYYY-MM-DD")
    rs.add_argument("--into", default=RESTORED, help=f"table to load into (default {RESTORED}; never {TABLE})")
    args = ap.parse_args(argv)
    if args.cmd == "restore" and args.into == TABLE:
        ap.error(f"restore never loads into {TABLE}")
    try:
        s = load_settings()
        db = Db.connect(s)
        if args.cmd in ("run", "restore") and not db.try_lock():
            log.warning("another pzem-archive is running; nothing done")
            return 0
        s3 = S3(s) if s.s3_ready else None
        return {"run": cmd_run, "status": cmd_status, "convert": cmd_convert, "check": cmd_check,
                "restore": cmd_restore}[args.cmd](s, db, s3, args)
    except (ConfigError, LayoutError, S3Error, VerifyError) as exc:
        log.error("%s", exc)
        return 1
    except Exception as exc:
        log.error("unexpected error: %s: %s\n%s", type(exc).__name__, exc, traceback.format_exc())
        return 2


if __name__ == "__main__":
    sys.exit(main())
