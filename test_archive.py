#!/usr/bin/env python3
"""Tests of pzem_archive.py.

  python3 -B test_archive.py
      without a server: dates, settings, bucket links, partition plans, clock checks, the NTP query (against a
      stand-in time server on 127.0.0.1), Parquet files, and whole runs against an in-memory stand-in of the
      table and of S3. Needs pyarrow only.
  sudo python3 -B test_archive.py --mariadb [--socket /run/mysqld/mysqld.sock] [--s3-endpoint http://127.0.0.1:5000]
      also every SQL statement against a real MariaDB, in the scratch databases pzem_archive_test and
      pzem_archive_test2 (created and dropped again; myapp is never touched). With --s3-endpoint the real S3 code
      (boto3) is used against an S3 emulator such as moto_server; without it, the in-memory S3.
Exits non-zero if a test fails.
"""
import argparse
import base64
import contextlib
import getpass
import hashlib
import io
import os
import re
import socket
import struct
import sys
import tempfile
import threading
import time
import types
import zlib
from datetime import date, datetime, time as dtime, timedelta
from decimal import Decimal

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pzem_archive as A  # noqa: E402

FAILED = []
IST = timedelta(hours=5, minutes=30)


def check(name, ok, detail=""):
    print(("ok    " if ok else "FAIL  ") + name + (f"  ({detail})" if detail else ""))
    if not ok:
        FAILED.append(name)


def raises(exc_type, fn, *args, **kw):
    try:
        fn(*args, **kw)
    except exc_type as exc:
        return str(exc) or True
    return False


# ------------------------------------------------------------- test data ----
def make_rows(next_id, day, per_meter=4, meters=(1, 2, 3)):
    """Rows of one day in COLUMNS order, with values of every scale; (rows, next id)."""
    rows = []
    for k in range(per_meter):
        for m in meters:
            i = next_id
            t = datetime.combine(day, dtime()) + timedelta(seconds=k * 86400 // per_meter + 7, milliseconds=111 * m)
            rows.append((i, m, t, Decimal(f"{220 + i % 30}.{i % 10}"), Decimal(f"{i % 20}.{i % 1000:03d}"),
                         Decimal(f"{i % 5000}.{i % 7}"), 5000 + i, Decimal(f"{49 + i % 2}.{i % 10}"),
                         Decimal(f"0.{i % 100:02d}"), i % 2))
            next_id += 1
    return rows, next_id


class FakeDb:
    """In-memory stand-in of the partitioned table and of pzem_archive, with the methods Archiver uses."""
    database = "myapp"

    def __init__(self, days):
        self.days = list(days)
        self.data = {A.part_name(d): {} for d in self.days}
        self.data["pmax"] = {}
        self.archive = {}
        self.dropped = []
        self.before_lock = None   # called in drop_if_unchanged before its check: a write that comes in late

    def part_for(self, t):
        for d in self.days:
            if t.date() <= d:
                return A.part_name(d)
        return "pmax"

    def insert(self, rows):
        for r in rows:
            self.data[self.part_for(r[2])][r[0]] = r

    def update(self, row_id, **changes):
        for part in self.data.values():
            if row_id in part:
                r = list(part[row_id])
                for k, v in changes.items():
                    r[A.COLUMNS.index(k)] = v
                part[row_id] = tuple(r)
                return
        raise KeyError(row_id)

    def everything(self):
        return [r for part in self.data.values() for r in part.values()]

    def partitions(self):
        rows = [(A.part_name(d), "RANGE", "to_days(`recorded_at`)", str(A.to_days(d + A.ONE_DAY)),
                 len(self.data[A.part_name(d)])) for d in self.days]
        rows.append(("pmax", "RANGE", "to_days(`recorded_at`)", "MAXVALUE", len(self.data["pmax"])))
        return A.parse_layout(rows)

    def columns(self):
        return {"id": "int(10) unsigned", "meter": "tinyint(3) unsigned", "recorded_at": "datetime(3)",
                "voltage": "decimal(6,1)", "current": "decimal(8,3)", "power": "decimal(9,1)",
                "energy_wh": "int(10) unsigned", "frequency": "decimal(4,1)", "pf": "decimal(3,2)",
                "alarm": "tinyint(1)"}

    def reading_range(self):
        times = [r[2] for r in self.everything()]
        return (min(times), max(times)) if times else (None, None)

    def fingerprint(self, name):
        rows = list(self.data[name].values())
        ids = [r[0] for r in rows]
        crc = sum(zlib.crc32("|".join(map(str, r)).encode()) for r in rows)
        return f"{len(rows)}:{min(ids, default=0)}:{max(ids, default=0)}:{sum(ids)}:{crc}"

    @contextlib.contextmanager
    def snapshot(self):
        yield

    def rows(self, name):
        for i in sorted(self.data[name]):
            yield self.data[name][i]

    def add_partitions(self, days):
        moved = list(self.data["pmax"].values())
        self.data["pmax"] = {}
        for d in days:
            self.days.append(d)
            self.data[A.part_name(d)] = {}
        self.insert(moved)

    def drop_if_unchanged(self, name, fp):
        if self.before_lock:
            self.before_lock()
            self.before_lock = None
        now = self.fingerprint(name)
        if now != fp:
            return False, now
        self.days.remove(A.part_day(name))
        del self.data[name]
        self.dropped.append(name)
        return True, now

    def archive_table_exists(self):
        return True

    def archive_all(self):
        return {k: dict(v) for k, v in self.archive.items()}

    def archive_save(self, rec):
        self.archive[rec["part_name"]] = dict(rec)

    def archive_mark(self, name, **fields):
        self.archive[name].update(fields)


class FakeS3:
    """In-memory stand-in of the S3 class: same methods, refuses a body whose SHA-256 is not the one given."""

    def __init__(self, prefix="pzem/test"):
        self.bucket, self.prefix, self.objects, self.puts, self.skew = "test-bucket", prefix, {}, [], 0.4

    def key(self, day):
        return A.object_key(self.prefix, day)

    def url(self, key):
        return f"s3://{self.bucket}/{key}"

    def clock_skew(self):
        return self.skew

    def head(self, key):
        o = self.objects.get(key)
        if o is None:
            return None
        return {"size": len(o["body"]), "metadata": dict(o["metadata"]), "checksum_sha256": o["checksum"],
                "version": str(o["version"])}

    def put(self, key, body, sha256_hex, metadata):
        if hashlib.sha256(body).hexdigest() != sha256_hex:
            raise A.S3Error("BadDigest")
        self.puts.append(key)
        self.objects[key] = {"body": body, "metadata": {k: str(v) for k, v in metadata.items()},
                             "checksum": base64.b64encode(bytes.fromhex(sha256_hex)).decode(),
                             "version": len(self.puts)}
        return str(len(self.puts))

    def get(self, key):
        if key not in self.objects:
            raise A.S3Error(f"downloading {key}: NoSuchKey")
        return self.objects[key]["body"]


def file_rows(s3, day):
    return list(A.parquet_rows(s3.get(s3.key(day))))


# -------------------------------------------------------- pure functions ----
def test_dates():
    check("TO_DAYS as MariaDB", A.to_days(date(2007, 10, 7)) == 733321 and A.to_days(date(1970, 1, 1)) == 719528)
    cases = [((date(2026, 11, 30), -3), date(2026, 8, 30)), ((date(2027, 5, 31), -3), date(2027, 2, 28)),
             ((date(2028, 5, 31), -3), date(2028, 2, 29)), ((date(2026, 1, 15), -3), date(2025, 10, 15)),
             ((date(2026, 11, 14), 3), date(2027, 2, 14))]
    bad = [(a, A.add_months(*a), want) for a, want in cases if A.add_months(*a) != want]
    check("add_months, month ends and leap years", not bad, str(bad))
    check("partition names", A.part_name(date(2026, 11, 3)) == "p20261103"
          and A.part_day("p20261103") == date(2026, 11, 3)
          and A.part_day("p20261340") is None and A.part_day("pmax") is None and A.part_day(None) is None)
    check("drop cutoff: 3 months before today", A.drop_cutoff(date(2027, 3, 1), datetime(2027, 3, 1, 9), 3)
          == date(2026, 12, 1))
    check("drop cutoff: 3 months before the newest reading when the Pi was off",
          A.drop_cutoff(date(2027, 6, 1), datetime(2026, 12, 15, 9), 3) == date(2026, 9, 15))
    check("drop cutoff: an empty table counts from today", A.drop_cutoff(date(2027, 3, 1), None, 3) == date(2026, 12, 1))
    sql = A.convert_sql([date(2026, 10, 27), date(2026, 10, 28)])
    check("convert statement", "ADD PRIMARY KEY (`id`, `recorded_at`)" in sql
          and "PARTITION `p20261027` VALUES LESS THAN (TO_DAYS('2026-10-28'))" in sql
          and sql.rstrip().endswith("PARTITION `pmax` VALUES LESS THAN MAXVALUE)"), sql)
    check("partition-adding statement", A.reorganize_sql([date(2026, 12, 1)]).startswith(
        "ALTER TABLE `pzem_readings` REORGANIZE PARTITION `pmax` INTO (\n    PARTITION `p20261201`"))
    check("object key, Hive-style", A.object_key("pzem/pi", date(2026, 11, 3)) ==
          "pzem/pi/pzem_readings/year=2026/month=11/day=03/pzem_readings_2026-11-03.parquet"
          and A.object_key("", date(2026, 11, 3)).startswith("pzem_readings/year=2026/"))


def layout(days, pmax=True, **change):
    rows = [(A.part_name(d), "RANGE", "to_days(`recorded_at`)", str(A.to_days(d + A.ONE_DAY)), 0) for d in days]
    if pmax:
        rows.append(("pmax", "RANGE", "to_days(`recorded_at`)", "MAXVALUE", 0))
    for i, row in change.items():
        rows[int(i[1:])] = row
    return rows


def test_layout():
    d0 = date(2026, 11, 1)
    days = [d0 + timedelta(days=i) for i in range(5)]
    parts = A.parse_layout(layout(days))
    check("layout: five days and pmax", [p.name for p in parts] == [A.part_name(d) for d in days] + ["pmax"]
          and parts[-1].day is None)
    check("layout: not partitioned", A.parse_layout([(None, None, None, None, 100)]) is None)
    check("layout: table missing", raises(A.LayoutError, A.parse_layout, []))
    check("layout: a gap between days refused",
          raises(A.LayoutError, A.parse_layout, layout(days[:2] + days[3:])))
    check("layout: a partition ending at the wrong day refused", raises(A.LayoutError, A.parse_layout, layout(
        days, i1=(A.part_name(days[1]), "RANGE", "to_days(`recorded_at`)", str(A.to_days(days[1])), 0))))
    check("layout: no pmax refused", raises(A.LayoutError, A.parse_layout, layout(days, pmax=False)))
    check("layout: other partitioning refused", raises(A.LayoutError, A.parse_layout, [
        ("p0", "HASH", "`meter`", None, 0), ("p1", "HASH", "`meter`", None, 0)]))
    check("layout: a name not pYYYYMMDD refused", raises(A.LayoutError, A.parse_layout, layout(
        days, i0=("old", "RANGE", "to_days(`recorded_at`)", str(A.to_days(days[1])), 0))))

    today = date(2026, 11, 20)
    parts = A.parse_layout(layout([today + timedelta(days=i) for i in range(-3, 30)]))
    add = A.days_to_add(parts, today, None)
    check("days to add: the next days after the last partition, to today + 31",
          add == [today + timedelta(days=30), today + timedelta(days=31)], str(add))
    check("days to add: none when the clock is behind",
          A.days_to_add(parts, today - timedelta(days=10), None) == [])
    add = A.days_to_add(A.parse_layout(layout([])), today, datetime(2026, 10, 27, 18, 8))
    check("days to add: a table with only pmax starts at the first reading",
          add[0] == date(2026, 10, 27) and add[-1] == today + timedelta(days=31))
    add = A.days_to_add([], today, datetime(2000, 1, 1))
    check("days to add: a reading with a wrong year gets no partition of its own",
          add[0] == today - timedelta(days=A.FIRST_DAY_LIMIT), str(add[0]))
    old = A.parse_layout(layout([date(2025, 1, 1)]))
    check("days to add: more than 400 at once refused (wrong date)", raises(A.LayoutError, A.days_to_add,
                                                                           old, today, None))


def test_columns():
    check("columns of the table accepted", A.column_problems(FakeDb([]).columns()) == [])
    cols = FakeDb([]).columns()
    cols["voltage"] = "decimal(7,1)"
    cols["extra"] = "int(11)"
    del cols["pf"]
    problems = A.column_problems(cols)
    check("changed, extra and missing columns found", len(problems) == 3, "; ".join(problems))


def test_bucket_links():
    cases = {
        "my-bucket": ("my-bucket", "", None),
        "s3://my-bucket/pzem/pi/": ("my-bucket", "pzem/pi", None),
        "arn:aws:s3:::my-bucket/x": ("my-bucket", "x", None),
        "https://my-bucket.s3.ap-south-1.amazonaws.com/pzem/": ("my-bucket", "pzem", "ap-south-1"),
        "https://my.bucket.s3.ap-south-1.amazonaws.com": ("my.bucket", "", "ap-south-1"),
        "https://my-bucket.s3-ap-south-1.amazonaws.com/a/b": ("my-bucket", "a/b", "ap-south-1"),
        "https://my-bucket.s3.amazonaws.com/": ("my-bucket", "", None),
        "https://s3.ap-south-1.amazonaws.com/my-bucket/pzem": ("my-bucket", "pzem", "ap-south-1"),
        "https://ap-south-1.console.aws.amazon.com/s3/buckets/my-bucket?region=ap-south-1&prefix=pzem/peace-fair/"
        "&showversions=false": ("my-bucket", "pzem/peace-fair", "ap-south-1"),
    }
    bad = [(v, A.parse_bucket(v), want) for v, want in cases.items() if A.parse_bucket(v) != want]
    check(f"bucket given in {len(cases)} ways", not bad, str(bad))
    for v in ("https://example.com/x", "My_Bucket", "s3://ab", "s3://my-bucket/a/../b"):
        check(f"bucket refused: {v}", raises(A.ConfigError, A.parse_bucket, v))


def write_ini(text):
    f = tempfile.NamedTemporaryFile("w", suffix=".ini", delete=False)
    f.write(text)
    f.close()
    os.chmod(f.name, 0o600)
    return f.name


def test_settings():
    s = A.load_settings("/nonexistent/pzem_s3.ini")
    check("no settings file: defaults, S3 not set up", not s.s3_ready and s.keep_months == 3 and s.drops_per_run == 1
          and s.timezone == "Asia/Kolkata" and s.ntp_servers == A.NTP_SERVERS)
    path = write_ini("[s3]\nregion = ap-south-1\nbucket = s3://my-bucket/pzem/peace-fair  ; comment\n"
                     "access_key_id = AKIAEXAMPLE\nsecret_access_key = abc/def+ghi\n"
                     "[archive]\nkeep_months = 3\ndrops_per_run = 2\nntp_servers = time.google.com, in.pool.ntp.org\n")
    try:
        s = A.load_settings(path)
        check("settings read", s.s3_ready and (s.bucket, s.prefix, s.region) == ("my-bucket", "pzem/peace-fair",
              "ap-south-1") and s.drops_per_run == 2 and s.secret_access_key == "abc/def+ghi"
              and s.ntp_servers == ("time.google.com", "in.pool.ntp.org"), str(s))
    finally:
        os.unlink(path)
    path = write_ini("[s3]\nbucket = https://ap-south-1.console.aws.amazon.com/s3/buckets/b-1?region=ap-south-1"
                     "&prefix=pzem%2Fpi%2F\n[archive]\nntp_servers = off\n")
    try:
        s = A.load_settings(path)
        check("region and folder taken from a console link with %2F in it; NTP check off",
              s.region == "ap-south-1" and s.prefix == "pzem/pi" and s.ntp_servers == (), str(s))
    finally:
        os.unlink(path)
    for text, what in (("[s3]\nregion = us-east-1\nbucket = https://b-1.s3.ap-south-1.amazonaws.com\n",
                        "region not the link's"),
                       ("[s3]\nbucket = my-bucket\n", "region missing"),
                       ("[s3]\nregion = ap-south-1\nbucket = b-1\naccess_key_id = AKIA\n", "secret key missing"),
                       ("[archive]\nkeep_months = 0\n", "keep_months 0"),
                       ("[archive]\ndrops_per_run = x\n", "drops_per_run not a number"),
                       ("[archive]\ntimezone = Asia/Kolkata; DROP\n", "time zone with odd characters"),
                       ("[db]\ndatabase = myapp; DROP TABLE x\n", "database name with odd characters")):
        path = write_ini(text)
        try:
            check(f"settings refused: {what}", raises(A.ConfigError, A.load_settings, path))
        finally:
            os.unlink(path)


def test_clock():
    s = A.Settings()
    now = datetime(2026, 11, 20, 10, 0)
    good = dict(synced=True, newest=now - timedelta(seconds=30), ntp=("t", 0.02, None), local_offset=IST,
                zone_offset=IST)

    def problems(**change):
        a = {**good, **change}
        return A.clock_problems(s, a.pop("now", now), **a)

    check("clock: all good", problems() == [])
    p = problems(synced=False, newest=now + timedelta(hours=2), now=datetime(2026, 11, 13, 9))
    check("clock: just after boot (not set yet, old time): waiting, not an error",
          len(p) == 3 and not any(serious for _, serious in p), str(p))
    check("clock: no time server answers: waiting", problems(ntp=(None, None, "timeout"))[0][1] is False)
    check("clock: 400 s off the time server: error", problems(ntp=("t", 400.0, None))[0][1] is True)
    check("clock: NTP check switched off", problems(ntp=None) == [])
    p = problems(local_offset=timedelta(0))
    check("clock: Pi not on India time: error", p and p[0][1] and "Asia/Kolkata" in p[0][0], str(p))
    check("clock: time zone unknown here: error", problems(zone_offset=None)[0][1] is True)
    check("clock: a reading later than the clock: error", problems(newest=now + timedelta(hours=1))[0][1] is True)
    check("clock: a date before this script with the time server's blessing: error",
          problems(now=datetime(2026, 1, 1), newest=None)[0][1] is True)
    check("S3 clock: agrees", A.s3_clock_problem(-12.0) is None)
    check("S3 clock: 1000 s apart or no answer", A.s3_clock_problem(1000.0) and A.s3_clock_problem(None))
    check("time zone of India known here (tzdata)", A.zone_utc_offset("Asia/Kolkata") == IST,
          str(A.zone_utc_offset("Asia/Kolkata")))
    check("UTC offsets written as UTC+05:30", A.fmt_offset(IST) == "UTC+05:30"
          and A.fmt_offset(timedelta(hours=-3, minutes=-30)) == "UTC-03:30")


def fake_ntp_server(offset, echo=True, mode=4, stratum=2):
    """A time server on 127.0.0.1 whose clock is offset seconds ahead; answers once. Returns its port."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))

    def ntp(t):
        return struct.pack("!II", int(t) + A.NTP_EPOCH & 0xFFFFFFFF, int((t % 1) * 2**32))

    def serve():
        data, addr = sock.recvfrom(512)
        t = time.time() + offset
        reply = (bytes([0x24 if mode == 4 else (0x20 | mode), stratum, 6, 0xEC]) + 12 * b"\0"
                 + ntp(t) + (data[40:48] if echo else 8 * b"\1") + ntp(t) + ntp(t))
        sock.sendto(reply, addr)
        sock.close()

    threading.Thread(target=serve, daemon=True).start()
    return sock.getsockname()[1]


def test_ntp():
    for t in (time.time(), 2_100_000_000.25):   # now, and a time after NTP's 2036 roll-over
        sec = int(t) + A.NTP_EPOCH & 0xFFFFFFFF
        back = A._ntp_seconds(struct.pack("!II", sec, int((t % 1) * 2**32)))
        check(f"NTP time stamps both ways ({datetime.fromtimestamp(t):%Y})", abs(back - t) < 1e-6, str(back - t))
    off = A.ntp_offset("127.0.0.1", port=fake_ntp_server(+100.0))
    check("NTP: a server 100 s ahead is seen 100 s ahead", abs(off - 100.0) < 0.5, f"{off:.3f}")
    off = A.ntp_offset("127.0.0.1", port=fake_ntp_server(-3600.0))
    check("NTP: a server an hour behind", abs(off + 3600.0) < 0.5, f"{off:.3f}")
    check("NTP: an answer to another question refused",
          raises(OSError, A.ntp_offset, "127.0.0.1", port=fake_ntp_server(0, echo=False)))
    check("NTP: a 'kiss of death' answer (stratum 0) refused",
          raises(OSError, A.ntp_offset, "127.0.0.1", port=fake_ntp_server(0, stratum=0)))
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))   # never answers
    try:
        check("NTP: no answer is an error after the timeout",
              raises(OSError, A.ntp_offset, "127.0.0.1", timeout=0.3, port=sock.getsockname()[1]))
    finally:
        sock.close()
    check("NTP: no server answering", A.ntp_check(())[1] is None)


# ------------------------------------------------------------------ parquet ----
def test_parquet():
    edge = [(4294967295, 255, datetime(2026, 11, 13, 23, 59, 59, 999000), Decimal("99999.9"), Decimal("99999.999"),
             Decimal("99999999.9"), 4294967295, Decimal("999.9"), Decimal("-9.99"), 1),
            (1, 1, datetime(2026, 11, 13, 0, 0, 0, 1000), Decimal("0.0"), Decimal("0.000"), Decimal("0.0"), 0,
             Decimal("0.0"), Decimal("0.00"), 0)]
    rows, _ = make_rows(10, date(2026, 11, 13), per_meter=50)
    rows = sorted(rows + edge)
    body = A.write_parquet(iter(rows), {"partition": "p20261113", "rows": len(rows)})
    _, meta = A.open_parquet(body)
    back = list(A.parquet_rows(body))
    check("Parquet: every value comes back exactly (largest and smallest of each column)", back == rows,
          next((f"{a} != {b}" for a, b in zip(rows, back) if a != b), f"{len(back)} rows"))
    check("Parquet: the file describes itself", meta == {"partition": "p20261113", "rows": str(len(rows))}, str(meta))
    check("compare_rows: same rows", A.compare_rows(iter(rows), A.parquet_rows(body)) == len(rows))
    changed = list(rows)
    changed[5] = changed[5][:3] + (changed[5][3] + Decimal("0.1"),) + changed[5][4:]
    check("compare_rows: one value changed", raises(A.VerifyError, A.compare_rows, iter(changed), A.parquet_rows(body)))
    check("compare_rows: one row missing in the file",
          raises(A.VerifyError, A.compare_rows, iter(rows + [rows[0]]), A.parquet_rows(body)))
    check("compare_rows: one row more in the file",
          raises(A.VerifyError, A.compare_rows, iter(rows[:-1]), A.parquet_rows(body)))
    empty = A.write_parquet(iter([]), {"partition": "p20261114", "rows": 0})
    check("Parquet: an empty day", list(A.parquet_rows(empty)) == [] and A.open_parquet(empty)[1]["rows"] == "0")
    import pyarrow as pa
    import pyarrow.parquet as pq
    sink = pa.BufferOutputStream()
    pq.write_table(pa.table({"id": [1], "voltage": [230.0]}), sink)
    check("Parquet: a file with other columns refused", raises(A.VerifyError, A.open_parquet,
                                                               sink.getvalue().to_pybytes()))
    check("Parquet: not a Parquet file refused", raises(A.VerifyError, A.open_parquet, b"PAR1 nonsense"))
    print(f"      (Parquet size: {len(body)} bytes for {len(rows)} readings)")


# ---------------------------------------------------- whole runs (stand-ins) ----
class World:
    """A table with readings from `first` to `last`, partitioned as convert makes it, an S3, and a clock."""

    def __init__(self, today=date(2027, 3, 1), first=date(2026, 11, 1), last=None, per_meter=4, converted_on=None,
                 **settings):
        self.today = today
        self.now = datetime.combine(today, dtime(12, 0))
        self.db = FakeDb(A.days_to_add([], converted_on or today, datetime.combine(first, dtime())))
        self.next_id = 1
        d = first
        while d <= (last or today):
            rows, self.next_id = make_rows(self.next_id, d, per_meter)
            self.db.insert([r for r in rows if r[2] <= self.now])
            d += A.ONE_DAY
        self.s3 = FakeS3()
        self.synced, self.ntp, self.offsets = True, ("test", 0.01, None), (IST, IST)
        self.s = A.Settings(**{"keep_months": 3, "drops_per_run": 1, **settings})

    def archiver(self, dry_run=False, s3=True):
        return A.Archiver(self.s, self.db, self.s3 if s3 else None, now=lambda: self.now,
                          clock_synced=lambda: self.synced, ntp=lambda: self.ntp, offsets=lambda: self.offsets,
                          dry_run=dry_run, host="testpi")

    def run(self, **kw):
        s3 = kw.pop("s3", True)
        return self.archiver(s3=s3, dry_run=kw.pop("dry_run", False)).run(**kw)

    def state(self):
        return (list(self.db.days), len(self.s3.puts), list(self.db.dropped))


def test_runs():
    saved = A.MAX_UPLOADS_PER_RUN
    A.MAX_UPLOADS_PER_RUN = 10_000
    A.log.setLevel("CRITICAL")  # the tests check the outcomes; the job's own (expected) errors would only confuse
    try:
        _test_runs()
    finally:
        A.MAX_UPLOADS_PER_RUN = saved
        A.log.setLevel("INFO")


def _test_runs():
    # nothing at all happens while the clock is not trusted
    for what, change, code in (("clock not set by a time server yet", {"synced": False}, 0),
                               ("no time server answers", {"ntp": (None, None, "timeout")}, 0),
                               ("400 s off the time server", {"ntp": ("t", 400.0, None)}, 1),
                               ("Pi not on India time", {"offsets": (timedelta(0), IST)}, 1)):
        w = World()
        w.now += timedelta(days=5)          # partitions would be due if anything were done
        before = w.state()
        for k, v in change.items():
            setattr(w, k, v)
        rc = w.run()
        check(f"run, {what}: nothing done, exit {code}", rc == code and w.state() == before, f"exit {rc}")
    w = World()
    w.db.insert([(w.next_id, 1, w.now + timedelta(hours=3)) + make_rows(1, w.today)[0][0][3:]])
    before = w.state()
    check("run, a reading later than the clock: nothing done, exit 1", w.run() == 1 and w.state() == before)

    w = World()
    w.now += timedelta(days=2)
    rc = w.run(s3=False)
    check("run, S3 not set up: partitions added, nothing uploaded", rc == 0 and w.db.days[-1] ==
          w.now.date() + timedelta(days=A.DAYS_AHEAD) and not w.s3.puts)
    w = World()
    w.s3.skew = 1000.0
    rc = w.run()
    check("run, S3's clock 1000 s off: nothing uploaded or dropped, exit 1", rc == 1 and not w.s3.puts
          and not w.db.dropped)

    w = World()
    before = w.state()
    check("dry run changes nothing", w.run(dry_run=True) == 0 and w.state() == before and not w.db.archive)

    # a normal first run: every finished day uploaded, the oldest due day dropped
    w = World()
    first_day = w.db.days[0]
    original = list(w.db.rows(A.part_name(first_day)))
    finished = [d for d in w.db.days if d < w.today]
    rc = w.run()
    check("first run: every finished day uploaded, today not", rc == 0 and sorted(set(w.s3.puts)) ==
          sorted(w.s3.key(d) for d in finished) and w.s3.key(w.today) not in w.s3.objects,
          f"exit {rc}, {len(set(w.s3.puts))} uploaded, {len(finished)} finished days")
    check("first run: one day dropped, the oldest", w.db.dropped == [A.part_name(first_day)], str(w.db.dropped))
    check("the dropped day's file holds exactly its readings", file_rows(w.s3, first_day) == original)
    rec = w.db.archive[A.part_name(first_day)]
    check("the drop is recorded", rec["dropped_at"] and rec["verified_at"] and rec["row_count"] == len(original))
    puts = len(w.s3.puts)
    check("second run: the next day dropped, nothing uploaded again", w.run() == 0 and len(w.s3.puts) == puts
          and w.db.dropped[-1] == A.part_name(first_day + A.ONE_DAY))

    # the copy in S3 has gone: uploaded again, checked, then dropped
    nxt = w.db.days[0]
    del w.s3.objects[w.s3.key(nxt)]
    check("file missing in S3: uploaded again, then dropped", w.run() == 0 and w.db.dropped[-1] == A.part_name(nxt)
          and w.s3.puts[-1] == w.s3.key(nxt))

    # the copy in S3 is damaged: not dropped
    nxt = w.db.days[0]
    o = w.s3.objects[w.s3.key(nxt)]
    o["body"] = o["body"][:-20] + bytes(20)
    n = len(w.db.dropped)
    check("file damaged in S3: NOT dropped, exit 1", w.run() == 1 and len(w.db.dropped) == n
          and A.part_name(nxt) in w.db.data)
    del w.s3.objects[w.s3.key(nxt)]
    check("... once it is uploaded again, dropped", w.run() == 0 and w.db.dropped[-1] == A.part_name(nxt))

    # a reading changed after the upload (like fix_clock_jumps.sql): uploaded again with the change, then dropped
    nxt = w.db.days[0]
    row_id = next(iter(w.db.data[A.part_name(nxt)]))
    w.db.update(row_id, voltage=Decimal("111.1"))
    check("reading changed after the upload: uploaded again, then dropped", w.run() == 0
          and w.db.dropped[-1] == A.part_name(nxt) and any(r[0] == row_id and r[3] == Decimal("111.1")
                                                           for r in file_rows(w.s3, nxt)))

    # a reading arrives while the partition is locked for the drop: not dropped; next run takes it along
    nxt = w.db.days[0]
    late = (w.next_id, 2, datetime.combine(nxt, dtime(23, 0))) + make_rows(1, nxt)[0][0][3:]
    w.next_id += 1
    w.db.before_lock = lambda: w.db.insert([late])
    n = len(w.db.dropped)
    check("reading added during the final check: NOT dropped, exit 1", w.run() == 1 and len(w.db.dropped) == n)
    check("... next run: uploaded again with it, then dropped", w.run() == 0 and w.db.dropped[-1] ==
          A.part_name(nxt) and late in file_rows(w.s3, nxt))

    # readings of a recent day loaded late (spool file): that day uploaded again
    recent = w.today - timedelta(days=2)
    extra = (w.next_id, 3, datetime.combine(recent, dtime(20, 0))) + make_rows(1, recent)[0][0][3:]
    w.next_id += 1
    w.db.insert([extra])
    w.now += timedelta(days=1)
    w.run()
    check("readings loaded late into a recent day: that day uploaded again", extra in file_rows(w.s3, recent))

    w.s.drops_per_run = 0
    n = len(w.db.dropped)
    w.run()
    check("drops_per_run = 0: nothing dropped", len(w.db.dropped) == n)
    w.s.drops_per_run = 31
    w.run()
    left = w.db.days[0]
    check("31 per run: every due day dropped, none too young",
          left == A.drop_cutoff(w.now.date(), w.db.reading_range()[1], 3), f"first left: {left}")

    # the Pi was off for months: its last 3 months of readings stay
    w = World(today=date(2027, 6, 1), first=date(2026, 11, 1), last=date(2026, 12, 15),
              converted_on=date(2026, 12, 15), drops_per_run=31)
    added = len(w.db.days)
    rc = w.run()
    check("Pi off for months (readings end 15-12, today 01-06): nothing dropped, the 3 months before its newest "
          "reading stay", rc == 0 and not w.db.dropped, str(w.db.dropped[:3]))
    check("Pi off for months: the missing partitions added up to today + 31, without a gap",
          w.db.days[-1] == date(2027, 6, 1) + timedelta(days=31) and len(w.db.days) - added == 168
          and w.db.partitions(), f"{len(w.db.days) - added} added")

    # readings that went into pmax (no partitions made for a while) move into their days
    w = World()
    w.now += timedelta(days=40)
    rows, w.next_id = make_rows(w.next_id, w.today + timedelta(days=35))
    w.db.insert(rows)
    in_pmax = len(w.db.data["pmax"])
    w.run()
    moved = A.part_name(w.today + timedelta(days=35))
    check("readings in pmax moved into their own day's partition", in_pmax == len(rows)
          and len(w.db.data[moved]) == len(rows) and not w.db.data["pmax"])

    # never the last daily partition, never pmax
    w = World()
    w.db.days = [w.db.days[0]]
    w.db.data = {A.part_name(w.db.days[0]): w.db.data[A.part_name(w.db.days[0])], "pmax": {}}
    ok = w.archiver().drop_days(w.today, w.db.reading_range()[1])
    check("the only daily partition is never dropped", ok and not w.db.dropped)


# ---------------------------------------------------------- real MariaDB ----
ORIGINAL_DDL = """CREATE TABLE `pzem_readings` (
  `id` int(10) unsigned NOT NULL AUTO_INCREMENT,
  `meter` tinyint(3) unsigned NOT NULL DEFAULT 1,
  `voltage` decimal(6,1) NOT NULL COMMENT 'V',
  `current` decimal(8,3) NOT NULL COMMENT 'A',
  `power` decimal(9,1) NOT NULL COMMENT 'W',
  `energy_wh` int(10) unsigned NOT NULL COMMENT 'Wh total since reset',
  `frequency` decimal(4,1) NOT NULL COMMENT 'Hz',
  `pf` decimal(3,2) NOT NULL COMMENT 'power factor',
  `alarm` tinyint(1) NOT NULL DEFAULT 0,
  `recorded_at` datetime(3) NOT NULL DEFAULT current_timestamp(3),
  PRIMARY KEY (`id`),
  KEY `idx_meter_time` (`meter`,`recorded_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"""
INSERT = f"INSERT INTO pzem_readings ({A.COLS_SQL}) VALUES ({', '.join(['%s'] * len(A.COLUMNS))})"


def scratch_db(conn_args, name, rows):
    import pymysql
    root = pymysql.connect(**conn_args, autocommit=True)
    with root.cursor() as cur:
        cur.execute(f"DROP DATABASE IF EXISTS `{name}`")
        cur.execute(f"CREATE DATABASE `{name}`")
    root.close()
    conn = pymysql.connect(**conn_args, database=name, autocommit=True)
    with conn.cursor() as cur:
        cur.execute(ORIGINAL_DDL)
        for i in range(0, len(rows), 5000):
            cur.executemany(INSERT, rows[i:i + 5000])
    return conn


def q(conn, sql, args=None):
    with conn.cursor() as cur:
        cur.execute(sql, args)
        return cur.fetchall()


def pruned_to(conn, sql):
    """Partitions MariaDB reads for a query, from EXPLAIN PARTITIONS (or its JSON plan)."""
    import pymysql
    try:
        with conn.cursor() as cur:
            cur.execute("EXPLAIN PARTITIONS " + sql)
            names = [d[0] for d in cur.description]
            return [p for r in cur.fetchall() for p in str(r[names.index("partitions")]).split(",")]
    except pymysql.err.ProgrammingError:
        plan = q(conn, "EXPLAIN FORMAT=JSON " + sql)[0][0]
        return re.findall(r'"(p\d{8}|pmax)"', "".join(re.findall(r'"partitions":\s*\[[^\]]*\]', plan)))


def test_mariadb(sock, endpoint):
    import pymysql
    conn_args = {"unix_socket": sock, "user": getpass.getuser(), "charset": "utf8mb4"}
    version = q(pymysql.connect(**conn_args), "SELECT VERSION()")[0][0]
    print(f"      MariaDB {version}")
    DB = "pzem_archive_test"
    today = date(2027, 3, 1)
    first = date(2026, 10, 27)
    rows, next_id, d = [], 1, first
    while d <= today:
        day_rows, next_id = make_rows(next_id, d, per_meter=20)
        rows += day_rows
        d += A.ONE_DAY
    conn = scratch_db(conn_args, DB, rows)
    db = A.Db(conn, DB)
    try:
        _test_mariadb(conn_args, conn, db, rows, today, first, endpoint)
    finally:
        conn.close()
        root = pymysql.connect(**conn_args, autocommit=True)
        with root.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS `{DB}`")
            cur.execute("DROP DATABASE IF EXISTS `pzem_archive_test2`")
        root.close()


def _test_mariadb(conn_args, conn, db, rows, today, first, endpoint):
    import pymysql
    check("MariaDB: columns as expected", A.column_problems(db.columns()) == [], str(db.columns()))
    check("MariaDB: not partitioned yet, primary key (id)", db.partitions() is None and db.primary_key() == ["id"])
    rng = db.reading_range()
    check("MariaDB: first and newest reading", rng == (rows[0][2], rows[-1][2]), str(rng))
    before = db.count_all()
    days = A.days_to_add([], today, rng[0])
    db.create_archive_table()
    t = time.monotonic()
    db.convert(days)
    parts = db.partitions()
    check(f"MariaDB: converted to {len(parts)} partitions in {time.monotonic() - t:.1f} s, no reading lost",
          len(parts) == len(days) + 1 and parts[0].day == first and parts[-1].name == "pmax"
          and db.count_all() == before == len(rows))
    check("MariaDB: primary key now (id, recorded_at)", db.primary_key() == ["id", "recorded_at"])
    used = pruned_to(conn, "SELECT COUNT(*) FROM pzem_readings WHERE meter = 1 "
                           "AND recorded_at >= '2026-11-05' AND recorded_at < '2026-11-06'")
    check("MariaDB: a one-day query reads only that day's partition", used == ["p20261105"], str(used))
    p = A.part_name(date(2026, 11, 5))
    fp = db.fingerprint(p)
    check("MariaDB: fingerprint", A.fp_rows(fp) == 60 and fp == db.fingerprint(p), fp)
    with db.snapshot():
        got = list(db.rows(p))
    want = [r for r in rows if r[2].date() == date(2026, 11, 5)]
    check("MariaDB: a partition's rows come back exactly as inserted", got == want,
          next((f"{a} != {b}" for a, b in zip(want, got) if a != b), f"{len(got)} rows"))

    # every query of the page still works on the partitioned table
    latest = {m: q(conn, "SELECT id FROM pzem_readings WHERE meter = %s ORDER BY id DESC LIMIT 1", (m,))[0][0]
              for m in (1, 2, 3)}
    want = {m: max(r[0] for r in rows if r[1] == m) for m in (1, 2, 3)}
    check("page: newest reading of each meter", latest == want, f"{latest} {want}")
    since = q(conn, "SELECT * FROM (SELECT id FROM pzem_readings WHERE meter = 1 AND id > %s ORDER BY id DESC "
                    "LIMIT 200) t ORDER BY id", (want[1] - 30,))
    check("page: rows after an id", [r[0] for r in since] == sorted(r[0] for r in rows if r[1] == 1
                                                                      and r[0] > want[1] - 30))
    hist = q(conn, "SELECT id FROM pzem_readings ORDER BY id DESC LIMIT 10 OFFSET 20")
    check("page: history page", [r[0] for r in hist] == list(range(len(rows) - 20, len(rows) - 30, -1)))
    agg = q(conn, "SELECT COUNT(*), MIN(voltage), MAX(power), AVG(pf) FROM pzem_readings WHERE meter = 2 AND "
                  "(recorded_at >= '2027-02-22' AND recorded_at < '2027-03-01')")[0]
    check("page: aggregation over 7 days", agg[0] == 7 * 20, str(agg))
    graph = q(conn, "SELECT FLOOR((ts + 19800) / 3600) AS b, COUNT(*), SUM(IF(gap <= 60, IF(d < 0, energy_wh, d), 0)) "
                    "FROM (SELECT energy_wh, UNIX_TIMESTAMP(recorded_at) AS ts, CAST(energy_wh AS SIGNED) - "
                    "LAG(CAST(energy_wh AS SIGNED)) OVER (ORDER BY id) AS d, UNIX_TIMESTAMP(recorded_at) - "
                    "UNIX_TIMESTAMP(LAG(recorded_at) OVER (ORDER BY id)) AS gap FROM pzem_readings WHERE meter = 3 "
                    "AND recorded_at >= '2026-11-28' AND recorded_at < '2026-12-03') r GROUP BY b ORDER BY b")
    check("page: graph across several partitions", sum(r[1] for r in graph) == 5 * 20, f"{len(graph)} buckets")
    backup = q(conn, "SELECT meter, COUNT(*) FROM pzem_readings WHERE meter IN (1,2,3) AND recorded_at >= "
                     "'2026-11-05 00:00:00' AND recorded_at < '2026-11-06 00:00:00' GROUP BY meter ORDER BY meter")
    check("page: one-day backup plan", backup == ((1, 20), (2, 20), (3, 20)), str(backup))

    # test_3meter.py copies the table's definition into a temporary table: partitions must be left out
    try:
        import test_3meter
        ddl = q(conn, "SHOW CREATE TABLE pzem_readings")[0][1]
        tmp = pymysql.connect(**conn_args, database=db.database, autocommit=True)
        q(tmp, test_3meter.temporary_ddl(ddl))
        check("test_3meter: temporary copy of the partitioned table",
              q(tmp, "SELECT COUNT(*) FROM pzem_readings")[0][0] == 0)
        tmp.close()
    except ImportError as exc:
        print(f"skip  test_3meter's temporary table ({exc})")

    # S3: the real code against an emulator, or the in-memory stand-in
    if endpoint:
        import boto3
        s = A.Settings(database=db.database, region="us-east-1", bucket="pzem-test", prefix="pzem/test",
                       access_key_id="test", secret_access_key="test", endpoint_url=endpoint)
        boto3.client("s3", region_name="us-east-1", endpoint_url=endpoint, aws_access_key_id="test",
                     aws_secret_access_key="test").create_bucket(Bucket="pzem-test")
        s3 = A.S3(s)
        skew = s3.clock_skew()
        check(f"S3 emulator answers, its clock read ({skew:+.1f} s)", skew is not None and abs(skew) < 5)
        check("S3: a missing file is reported missing", s3.head("pzem/test/nothing.parquet") is None)
    else:
        s = A.Settings(database=db.database)
        s3 = FakeS3()
    s.keep_months, s.drops_per_run, s.ntp_servers = 3, 3, ()
    clock = {"now": datetime.combine(today, dtime(12, 0))}

    def archiver():
        return A.Archiver(s, db, s3, now=lambda: clock["now"], clock_synced=lambda: True,
                          ntp=lambda: ("test", 0.0, None), offsets=lambda: (IST, IST), host="testpi")

    saved = A.MAX_UPLOADS_PER_RUN
    A.MAX_UPLOADS_PER_RUN = 10_000
    try:
        due = [p for p in db.partitions() if p.day and p.day < A.drop_cutoff(today, rng[1], 3)]
        by_day = {p.day: [r for r in rows if r[2].date() == p.day] for p in due}
        t = time.monotonic()
        rc = archiver().run()
        parts = db.partitions()
        dropped = [p.name for p in due if p.name not in {x.name for x in parts}]
        check(f"MariaDB run ({time.monotonic() - t:.1f} s): exit 0, the 3 oldest days dropped", rc == 0
              and dropped == [p.name for p in due[:3]], f"exit {rc}, dropped {dropped}")
        check("MariaDB run: partitions added up to today + 31",
              parts[-2].day == today + timedelta(days=A.DAYS_AHEAD))
        check("MariaDB run: the dropped days' files hold exactly their readings",
              all(list(A.parquet_rows(s3.get(s3.key(p.day)))) == by_day[p.day] for p in due[:3]))
        rec = db.archive_all()
        check("MariaDB: pzem_archive records uploads and drops", len(rec) == len([d for d in days if d < today])
              and sum(1 for r in rec.values() if r["dropped_at"]) == 3, f"{len(rec)} records")

        # a reading that comes in while the final check runs is never lost: drop refused
        nxt = db.partitions()[0]
        fp = db.fingerprint(nxt.name)
        check("MariaDB: drop refused when the partition changed", db.drop_if_unchanged(nxt.name, "0:0:0:0:0")[0]
              is False and db.partitions()[0].name == nxt.name)
        other = pymysql.connect(**conn_args, database=db.database, autocommit=True, read_timeout=10)
        q(other, INSERT, (next_id, 2, datetime.combine(nxt.day, dtime(23, 30, 0, 500000)), Decimal("231.5"),
                          Decimal("1.000"), Decimal("231.5"), 9, Decimal("50.0"), Decimal("1.00"), 0))
        check("MariaDB: the table is unlocked again (another connection can write)", db.fingerprint(nxt.name) != fp)
        # a reading with a time older than every partition goes into the first one, and is archived with it
        q(other, INSERT, (next_id + 1, 3, datetime(2000, 1, 1, 0, 0, 1), Decimal("230.0"), Decimal("1.000"),
                          Decimal("230.0"), 10, Decimal("50.0"), Decimal("1.00"), 0))
        s.drops_per_run = 1
        rc = archiver().run()
        f = list(A.parquet_rows(s3.get(s3.key(nxt.day))))
        check("MariaDB: a partition changed after its upload is uploaded again, then dropped", rc == 0
              and db.partitions()[0].name != nxt.name and len(f) == 62 and f[-1][0] == next_id + 1, f"{len(f)} rows")

        # LOCK TABLES really keeps the poller's write out until the drop is done
        q(other, "SET SESSION lock_wait_timeout = 5")
        db.execute("LOCK TABLES `pzem_readings` WRITE")
        t = time.monotonic()
        blocked = raises(pymysql.err.OperationalError, q, other, INSERT, (next_id + 2, 1, datetime.combine(
            today, dtime(13)), Decimal("230.0"), Decimal("1.000"), Decimal("230.0"), 11, Decimal("50.0"),
            Decimal("1.00"), 0))
        db.execute("UNLOCK TABLES")
        check("MariaDB: a write waits while the table is locked", blocked and time.monotonic() - t >= 4)

        # readings in pmax (no partition made for a while) move into their day
        clock["now"] += timedelta(days=40)
        far = today + timedelta(days=35)
        q(other, INSERT, (next_id + 3, 1, datetime.combine(far, dtime(8)), Decimal("230.0"), Decimal("1.000"),
                          Decimal("230.0"), 12, Decimal("50.0"), Decimal("1.00"), 0))
        in_pmax = q(conn, "SELECT COUNT(*) FROM pzem_readings PARTITION (pmax)")[0][0]
        s.drops_per_run = 0
        rc = archiver().run()
        moved = q(conn, f"SELECT COUNT(*) FROM pzem_readings PARTITION ({A.part_name(far)})")[0][0]
        check("MariaDB: a reading in pmax moves to its day's partition when it is added", rc == 0 and in_pmax == 1
              and moved == 1 and q(conn, "SELECT COUNT(*) FROM pzem_readings PARTITION (pmax)")[0][0] == 0)
        other.close()

        # restore a dropped day into pzem_restored
        day = due[0].day
        args = types.SimpleNamespace(day=day.isoformat(), into=A.RESTORED)
        rc = A.cmd_restore(s, db, s3, args)
        back = q(conn, f"SELECT {A.COLS_SQL} FROM {A.RESTORED} ORDER BY id")
        check("restore: a dropped day comes back exactly, into pzem_restored", rc == 0 and list(back) == by_day[day])
        part = q(conn, "SELECT CREATE_OPTIONS FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE() "
                       "AND TABLE_NAME = %s", (A.RESTORED,))[0][0] or ""
        A.cmd_restore(s, db, s3, args)
        check("restore: pzem_restored is not partitioned; loading twice adds nothing",
              "partitioned" not in part and q(conn, f"SELECT COUNT(*) FROM {A.RESTORED}")[0][0] == len(by_day[day]))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = A.cmd_status(s, db, s3, None)
        text = out.getvalue()
        check("status lists the partitions and the dropped days", rc == 0 and "pmax" in text
              and "Dropped after the S3 check: 4 days" in text, text[-300:])
    finally:
        A.MAX_UPLOADS_PER_RUN = saved

    # convert as the command does it, on a second scratch database with readings up to now
    zone = A.local_zone_name()
    if A.zone_utc_offset(zone) is None:
        print(f"skip  convert command (this machine's time zone {zone} is not in tzdata)")
        return
    now = datetime.now()
    small, nid = [], 1
    for k in range(5, -1, -1):
        r, nid = make_rows(nid, now.date() - timedelta(days=k), per_meter=2)
        small += [x for x in r if x[2] <= now]
    conn2 = scratch_db(conn_args, "pzem_archive_test2", small)
    db2 = A.Db(conn2, "pzem_archive_test2")
    s2 = A.Settings(database="pzem_archive_test2", timezone=zone, ntp_servers=())
    synced = tempfile.NamedTemporaryFile(delete=False)
    saved_clock, A.CLOCK_SYNCED = A.CLOCK_SYNCED, synced.name
    try:
        rc = A.cmd_convert(s2, db2, None, types.SimpleNamespace(apply=False))
        check("convert without --apply changes nothing", rc == 0 and db2.partitions() is None)
        rc = A.cmd_convert(s2, db2, None, types.SimpleNamespace(apply=True))
        p2 = db2.partitions()
        check("convert --apply: daily partitions from the first reading to today + 31, readings kept",
              rc == 0 and p2[0].day == small[0][2].date() and p2[-2].day == now.date() + timedelta(days=A.DAYS_AHEAD)
              and db2.count_all() == len(small) and db2.archive_table_exists())
        check("convert again: nothing to do", A.cmd_convert(s2, db2, None, types.SimpleNamespace(apply=True)) == 0)
    finally:
        A.CLOCK_SYNCED = saved_clock
        os.unlink(synced.name)
        conn2.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--mariadb", action="store_true", help="also test against a real MariaDB (scratch databases)")
    ap.add_argument("--socket", default="/run/mysqld/mysqld.sock")
    ap.add_argument("--s3-endpoint", help="S3 emulator for the --mariadb tests, e.g. http://127.0.0.1:5000")
    opts = ap.parse_args()
    A.setup_logging()
    tests = [test_dates, test_layout, test_columns, test_bucket_links, test_settings, test_clock, test_ntp,
             test_parquet, test_runs]
    if opts.mariadb:
        tests.append(lambda: test_mariadb(opts.socket, opts.s3_endpoint))
    for t in tests:
        try:
            t()
        except Exception as exc:  # a crash is a failure too, with its reason
            import traceback
            traceback.print_exc()
            check(getattr(t, "__name__", "test"), False, f"{type(exc).__name__}: {exc}")
    if FAILED:
        print(f"\n{len(FAILED)} TEST(S) FAILED: " + "; ".join(FAILED))
        sys.exit(1)
    print("\nall tests passed")
