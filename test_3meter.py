#!/usr/bin/env python3
"""Tests of pzem_read.py for the three-meter update. Run on the Pi:  python3 -B test_3meter.py
Exits non-zero if a test fails; install_3meter.sh runs it first and changes nothing then.

Run as root (install_3meter.sh does), it also saves readings into a TEMPORARY copy of pzem_readings: a temporary
table hides the real one of the same name for its own connection only, and is gone when the test ends.
Every test row has a time in the year 2000; the test checks over a second connection that none reached the
real table."""
import collections
import glob
import os
import re
import struct
import sys
import tempfile
import threading

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pzem_read as P  # noqa: E402

FAILED = []


def check(name, ok, detail=""):
    print(("ok    " if ok else "FAIL  ") + name + (f"  ({detail})" if detail else ""))
    if not ok:
        FAILED.append(name)


def temporary_ddl(ddl):
    """SHOW CREATE TABLE's statement as one for a TEMPORARY table. A temporary table cannot have partitions, so
    the daily partitions pzem_archive.py makes (PARTITION BY ..., up to the end) are left out."""
    ddl = re.split(r"\s*(?:/\*!\d+\s*)?\bPARTITION BY\b", ddl, maxsplit=1)[0]
    return ddl.replace("CREATE TABLE", "CREATE TEMPORARY TABLE", 1)


def frame(addr, regs, nbytes=20, func=0x04):
    body = bytes([addr, func, nbytes]) + struct.pack(">10H", *regs)
    return body + P.crc16(body)


def regs(v=230.0, a=1.0, w=230.0, wh=5000, hz=50.0, pf=1.0):
    ia, iw = round(a * 1000), round(w * 10)
    return [round(v * 10), ia & 0xFFFF, ia >> 16, iw & 0xFFFF, iw >> 16, wh & 0xFFFF, wh >> 16,
            round(hz * 10), round(pf * 100), 0]


def reading(v, a, w, wh, hz, pf):
    return {"voltage": v, "current": a, "power": w, "energy_wh": wh, "frequency": hz, "pf": pf, "alarm": False}


def test_arguments():
    meters, interval = P.parse_args(["x", "0.3", "1=/dev/ttyAMA0", "2=/dev/ttyAMA2", "3=/dev/ttyAMA3"])
    check("three meters from the service's ExecStart",
          meters == [(1, "/dev/ttyAMA0", 1), (2, "/dev/ttyAMA2", 1), (3, "/dev/ttyAMA3", 1)] and interval == 0.3,
          f"{meters} {interval}")
    try:
        P.parse_args(["x", "0.3", "1=/dev/ttyAMA0", "3=/dev/ttyAMA0"])
        check("two meters on one port refused", False, "accepted")
    except SystemExit:
        check("two meters on one port refused", True)


def test_replies():
    good = frame(0x01, regs())
    check("good reply accepted", P.reply_ok(good, 0x01))
    r = P.decode(good)
    check("good reply decoded", r["voltage"] == 230.0 and r["current"] == 1.0 and r["power"] == 230.0
          and r["energy_wh"] == 5000 and r["frequency"] == 50.0 and r["pf"] == 1.0, str(r))
    check("reply from another address refused", not P.reply_ok(frame(0x02, regs()), 0x01))
    check("general address 0xF8 takes any meter's reply", P.reply_ok(frame(0x02, regs()), 0xF8))
    check("wrong byte count refused (CRC correct)", not P.reply_ok(frame(0x01, regs(), nbytes=18), 0x01))
    check("corrupted byte refused (CRC)", not P.reply_ok(good[:5] + bytes([good[5] ^ 1]) + good[6:], 0x01))
    check("explains a reply from another address",
          "address 0x02" in P.explain_bad_reply(frame(0x02, regs()), 0x01))


def test_limits():
    check("normal reading kept", P.implausible(reading(230.1, 8.5, 1981.3, 3783, 50.0, 0.91)) is None)
    # real readings while the mains switches off (2 Nov, meter 1): odd frequency, must be kept
    check("switch-off reading 185.1 V 278.2 Hz kept", P.implausible(reading(185.1, 0.179, 30.3, 5999, 278.2, 0.91)) is None)
    check("0 V reading kept", P.implausible(reading(0.0, 0.0, 0.0, 5999, 170.0, 0.0)) is None)
    check("33.1 Hz reading kept", P.implausible(reading(255.0, 8.51, 1981.3, 3783, 33.1, 0.91)) is None)
    # corrupted replies of 3 Nov (meter 2), which made MariaDB refuse whole batches
    why = P.implausible(reading(6080.9, 2799639.261, 424054997.1, 1287620276, 3720.7, 39.73))
    check("corrupted reading of 3 Nov dropped", bool(why), why or "kept")
    check("PF 1.01 dropped", bool(P.implausible(reading(230.0, 1.0, 230.0, 5000, 50.0, 1.01))))


def test_spool_file():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "t.csv")
        with open(path, "w") as f:
            f.write("# " + P.COLUMNS + "\n"
                    "2026-11-03 10:40:52.244,243.6,0.166,24.3,9823,49.9,0.6,0,1\n"
                    "2026-11-03 10:41:49.838,6080.9,2799639.261,424054997.1,1287620276,3720.7,39.73,0,2\n"
                    "2026-11-03 10:41:50.100,243.6,0.166,24.3,9823,49.9,0.6,0,3\n"
                    "2026-10-31 15:00:00,230.0,1.0,230.0,5000,50.0,1.0,0\n"   # before the meter column: meter 1
                    "2026-11-03 10:41:50.400,243.6,0.1\n")                    # cut off by a power cut
        rows, bad = P.read_spool(path)
    check("spool file: corrupted and cut-off lines skipped, meter 3 and old lines kept",
          len(rows) == 3 and bad == 2 and [r[-1] for r in rows] == [1, 3, 1], f"{len(rows)} rows, {bad} bad")


def test_refused_files_here():
    files = sorted(glob.glob(os.path.join(P.SPOOL_DIR, "*.csv.bad")))
    if not files:
        print("skip  no refused spool files on this Pi")
        return
    kept = dropped = 0
    for path in files:
        try:
            rows, bad = P.read_spool(path)
        except OSError as exc:
            print(f"skip  cannot read {path}: {exc}")
            return
        kept += len(rows)
        dropped += bad
        if any(P.implausible(dict(zip(("voltage", "current", "power", "energy_wh", "frequency", "pf"), r[1:7])))
               for r in rows):
            check("refused spool files: no impossible reading kept", False, os.path.basename(path))
            return
    check(f"refused spool files: {kept} readings usable, {dropped} corrupted dropped", dropped < 100)


def test_database():
    """As root only: insert_rows / insert_each / Writer.save into a TEMPORARY pzem_readings."""
    if os.geteuid() != 0:
        print("skip  database test (run as root, e.g. by install_3meter.sh)")
        return
    import pymysql
    try:
        conn = pymysql.connect(unix_socket="/run/mysqld/mysqld.sock", user="root", database="myapp", autocommit=True)
        real = pymysql.connect(unix_socket="/run/mysqld/mysqld.sock", user="root", database="myapp", autocommit=True)
    except Exception as exc:
        print(f"skip  database test: cannot log in to MariaDB as root over its socket ({exc})")
        return
    with conn.cursor() as cur:
        # the real table's own definition (same columns and limits) as a temporary table of the same name;
        # "CREATE TEMPORARY TABLE pzem_readings LIKE pzem_readings" is refused by MariaDB (error 1066)
        cur.execute("SHOW CREATE TABLE myapp.pzem_readings")
        ddl = cur.fetchone()[1]
        if not ddl.startswith("CREATE TABLE `pzem_readings`"):
            check("database test: definition of pzem_readings as expected", False, ddl[:60])
            return
        cur.execute(temporary_ddl(ddl))
        cur.execute("SELECT COUNT(*) FROM pzem_readings")
        if cur.fetchone()[0] != 0:  # never write unless this connection surely sees the empty temporary table
            check("database test uses an empty temporary table", False)
            return

    def count():
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM pzem_readings")
            return cur.fetchone()[0]

    good = [("2000-01-01 00:00:0%d.000" % i, 230.0, 1.0, 230.0, 5000, 50.0, 1.0, 0, 3) for i in range(1, 4)]
    bad = ("2000-01-01 00:00:05.000", 230.0, 1.0, 230.0, 5000, 50.0, 39.73, 0, 2)  # PF too big for its column
    batch = [good[0], bad, good[1]]
    check("MariaDB refuses a batch holding one bad row", P.insert_rows(conn, batch) == "data" and count() == 0)
    done = P.insert_each(conn, batch)
    check("one by one: the good rows saved, only the bad one refused",
          done is not None and done[0] == [bad] and count() == 2, f"{done and len(done[0])} refused, {count()} saved")

    with tempfile.TemporaryDirectory() as d:
        spool, P.SPOOL_DIR = P.SPOOL_DIR, d
        try:
            stats = {"lock": threading.Lock(), "meters": {}}
            w = P.Writer(collections.deque(), stats)
            w.conn = conn
            w.connect = lambda: True  # never reconnect: a new connection would not see the temporary table
            result = w.save([good[2], bad])
            refused = glob.glob(os.path.join(d, "*.refused"))
            check("Writer.save: good row saved, refused row set aside in a .refused file",
                  result == "ok" and count() == 3 and len(refused) == 1 and P.read_spool(refused[0])[1] == 1,
                  f"result {result}, {count()} saved, {len(refused)} .refused files")
        finally:
            P.SPOOL_DIR = spool

    with real.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM pzem_readings WHERE meter IN (1, 2, 3) AND recorded_at < '2001-01-01'")
        check("no test row reached the real table", cur.fetchone()[0] == 0)
    conn.close()
    real.close()


if __name__ == "__main__":
    P.setup_logging()
    for t in (test_arguments, test_replies, test_limits, test_spool_file, test_refused_files_here, test_database):
        try:
            t()
        except Exception as exc:  # a crash is a failure too, with its reason
            check(t.__name__, False, f"{type(exc).__name__}: {exc}")
    if FAILED:
        print(f"\n{len(FAILED)} TEST(S) FAILED: " + "; ".join(FAILED))
        sys.exit(1)
    print("\nall tests passed")
