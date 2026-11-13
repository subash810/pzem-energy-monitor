-- Move readings saved with a wrong time after a power cut to their real time (433 rows).
--
-- The Pi has no RTC battery: after a power cut it starts with the last time it saved and jumps to the
-- right time once it reaches a time server, 20-40 s later. Readings taken in between were saved with the
-- old time. Each run below is followed by such a jump; the readings on both sides of it are 0.3 s apart
-- (identical values), so each run is moved forward by the jump.
-- From 02-11-2026 the poller holds readings until the clock is set, so this cannot happen again.
--
-- Run on the Pi:  sudo mariadb myapp < fix_clock_jumps.sql
-- Safe to run twice: each UPDATE only touches rows that still have their wrong time.
-- Undo: the same UPDATEs with "-" instead of "+" and the new times in the second condition.

START TRANSACTION;

-- 31-10 15:42:19 .. 15:42:42  ->  02-11 09:22:06 .. 09:22:29   (Pi off for 41 h, clock restarted at the old time)
UPDATE pzem_readings SET recorded_at = recorded_at + INTERVAL 149987 SECOND
 WHERE id BETWEEN 9180 AND 9257 AND recorded_at BETWEEN '2026-10-31 15:42:19' AND '2026-10-31 15:42:42';

-- 02-11 09:56:17 .. 09:56:54  ->  10:39:54 .. 10:40:31
UPDATE pzem_readings SET recorded_at = recorded_at + INTERVAL 2617 SECOND
 WHERE id BETWEEN 13611 AND 13735 AND recorded_at BETWEEN '2026-11-02 09:56:17' AND '2026-11-02 09:56:54';

-- 02-11 15:28:46 .. 15:29:12  ->  15:33:46 .. 15:34:12
UPDATE pzem_readings SET recorded_at = recorded_at + INTERVAL 300 SECOND
 WHERE id BETWEEN 71623 AND 71709 AND recorded_at BETWEEN '2026-11-02 15:28:46' AND '2026-11-02 15:29:12';

-- 02-11 15:38:06 .. 15:38:29  ->  15:57:38 .. 15:58:01
UPDATE pzem_readings SET recorded_at = recorded_at + INTERVAL 1172 SECOND
 WHERE id BETWEEN 72624 AND 72699 AND recorded_at BETWEEN '2026-11-02 15:38:06' AND '2026-11-02 15:38:29';

-- 02-11 16:19:49.624 .. 16:20:09.426  ->  16:30:01.452 .. 16:30:21.254   (milliseconds kept)
-- (the first run on 02-11 had 611828 here, i.e. 0.611 s; the second UPDATE below moved those rows the rest)
UPDATE pzem_readings SET recorded_at = recorded_at + INTERVAL 611828000 MICROSECOND
 WHERE id BETWEEN 75239 AND 75305 AND recorded_at BETWEEN '2026-11-02 16:19:49.624' AND '2026-11-02 16:20:09.426';
UPDATE pzem_readings SET recorded_at = recorded_at + INTERVAL 611217000 MICROSECOND
 WHERE id BETWEEN 75239 AND 75305 AND recorded_at BETWEEN '2026-11-02 16:19:50.235' AND '2026-11-02 16:20:10.037';

COMMIT;

-- Check: every reading is now later than the one before it, except one row of the old Pi 3 on 30-10
-- (id 2224, a once-a-minute reading whose real time is not known closely enough to move it).
SELECT id, recorded_at, gap_s AS 'time going backwards (s)'
  FROM (SELECT id, recorded_at,
               TIMESTAMPDIFF(MICROSECOND, LAG(recorded_at) OVER (ORDER BY id), recorded_at) / 1e6 AS gap_s
          FROM pzem_readings) g
 WHERE gap_s < 0;
