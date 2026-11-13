#!/usr/bin/env python3
"""Load the readings MariaDB refused before the three-meter update back into pzem_readings, at their own place.

Before the update, one corrupted reading (e.g. PF 39.73, too big for its column) made MariaDB refuse a whole
batch; after 10 minutes the batch went to a spool file, which was refused again and renamed *.csv.bad in
/var/lib/pzem/spool. 21 such files hold 77,180 readings of 3-10 Nov 2026, of which 47 are corrupted.

Every refused attempt used up ids that were never saved, so each file's time span has unused ids right where its
readings belong. This script gives each file's usable readings, in time order, the unused ids after the last
reading saved before them, so the table stays in time order (the pages list readings by id). A file is only
loaded when all of these hold:
  - no reading in the table falls inside the file's time span (nothing is there twice)
  - enough unused ids between the readings saved just before and just after the span
  - none of the ids it would take is used
Corrupted readings (above pzem_read.LIMITS) are left out. A loaded file is renamed *.csv.recovered (delete it
once you are happy); a file that does not fit is left as it is and the reason printed.

Run on the Pi as pi5, in the folder that holds this update's pzem_read.py:
  python3 recover_rejected.py            check only: what would be loaded where, nothing changes
  python3 recover_rejected.py --apply    load the files that fit (one transaction per file)
Safe to run twice: a loaded file is no longer *.csv.bad. Undo for one file: delete the ids it printed, e.g.
  sudo mariadb myapp -e "DELETE FROM pzem_readings WHERE id BETWEEN 139447 AND 143059"
The file of 10 Nov 09:04-09:15 (4,298 readings) has no unused ids at its place and is left as it is.
"""
import configparser
import glob
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pzem_read as P  # noqa: E402  (the update's version: read_spool leaves corrupted readings out)

COLS = "id, " + P.COLUMNS.replace(",", ", ")
INSERT = f"INSERT INTO pzem_readings ({COLS}) VALUES ({', '.join(['%s'] * (len(P.COLUMNS.split(',')) + 1))})"


def connect():
    import pymysql
    cfg = configparser.ConfigParser()
    if not cfg.read(P.INI) or "db" not in cfg:
        sys.exit(f"ERROR: cannot read {P.INI} (run as pi5)")
    d = cfg["db"]
    return pymysql.connect(host=d.get("host", "localhost"), user=d["user"], password=d["password"],
                           database=d["database"], autocommit=True)


def one(cur, sql, args=()):
    cur.execute(sql, args)
    row = cur.fetchone()
    return row[0] if row else None


def place(cur, meters, first, last, n):
    """(first id to use, None) when the n readings of [first, last] fit, else (None, why not)."""
    marks = ", ".join(str(m) for m in meters)
    inside = one(cur, f"SELECT COUNT(*) FROM pzem_readings WHERE meter IN ({marks}) "
                      "AND recorded_at BETWEEN %s AND %s", (first, last))
    if inside:
        return None, f"{inside} readings already in the table in this time span"
    # the (meter, recorded_at) index finds each meter's neighbours at once; the table's ids follow its times
    lo = hi = None
    for m in meters:
        before = one(cur, "SELECT id FROM pzem_readings WHERE meter = %s AND recorded_at < %s "
                          "ORDER BY recorded_at DESC LIMIT 1", (m, first))
        after = one(cur, "SELECT id FROM pzem_readings WHERE meter = %s AND recorded_at > %s "
                         "ORDER BY recorded_at LIMIT 1", (m, last))
        lo = before if lo is None or (before is not None and before > lo) else lo
        hi = after if hi is None or (after is not None and after < hi) else hi
    if lo is None or hi is None:
        return None, "no reading saved before or after it to place it between"
    if hi - lo - 1 < n:
        return None, f"only {hi - lo - 1} unused ids between id {lo} and id {hi}, {n} needed"
    used = one(cur, "SELECT COUNT(*) FROM pzem_readings WHERE id BETWEEN %s AND %s", (lo + 1, lo + n))
    if used:
        return None, f"{used} of ids {lo + 1}..{lo + n} already used"
    return lo + 1, None


def main():
    apply = "--apply" in sys.argv[1:]
    files = sorted(glob.glob(os.path.join(P.SPOOL_DIR, "*.csv.bad")))
    if not files:
        print(f"no refused spool files (*.csv.bad) in {P.SPOOL_DIR}: nothing to do")
        return
    conn = connect()
    meters = [1, 2, 3]
    total = loaded = left_out = 0
    skipped = []
    print(("LOADING" if apply else "CHECK ONLY (nothing changes; --apply loads)") + f": {len(files)} files\n")
    with conn.cursor() as cur:
        for path in files:
            name = os.path.basename(path)
            rows, bad = P.read_spool(path)
            rows.sort(key=lambda r: (r[0], r[-1]))  # time order, then meter
            total += len(rows)
            left_out += bad
            if not rows:
                print(f"{name}: no usable readings ({bad} corrupted)")
                continue
            first_id, why = place(cur, meters, rows[0][0], rows[-1][0], len(rows))
            span = f"{rows[0][0][:19]} .. {rows[-1][0][11:19]}"
            if why:
                skipped.append((name, len(rows), why))
                print(f"{name}: {span}, {len(rows)} readings: LEFT AS IT IS, {why}")
                continue
            ids = f"ids {first_id}..{first_id + len(rows) - 1}"
            if not apply:
                print(f"{name}: {span}, {len(rows)} readings ({bad} corrupted left out) -> {ids}")
                loaded += len(rows)
                continue
            try:
                conn.begin()
                cur.executemany(INSERT, [(first_id + i,) + r for i, r in enumerate(rows)])
                conn.commit()
            except Exception as exc:
                conn.rollback()
                skipped.append((name, len(rows), f"MariaDB refused it: {exc}"))
                print(f"{name}: NOT LOADED, MariaDB refused it ({exc}); nothing of it was saved")
                continue
            os.replace(path, path[:-len(".bad")] + ".recovered")
            loaded += len(rows)
            print(f"{name}: {span}, loaded {len(rows)} readings as {ids} ({bad} corrupted left out)")
    conn.close()

    print(f"\n{'loaded' if apply else 'would load'} {loaded} of {total} usable readings; "
          f"{left_out} corrupted readings left out")
    for name, n, why in skipped:
        print(f"not loaded: {name} ({n} readings): {why}")
    if not apply and loaded:
        print("\nTo load them:  python3 recover_rejected.py --apply")
    if apply and loaded:
        print("Loaded files were renamed *.csv.recovered; delete them once the readings look right on the page.")


if __name__ == "__main__":
    main()
