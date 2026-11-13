-- Second PZEM: every reading says which meter it came from.
--   meter 1 = after the stabiliser  (the existing PZEM, /dev/ttyAMA0) - every row so far
--   meter 2 = before the stabiliser (the new PZEM,      /dev/ttyAMA2)
-- The index on recorded_at becomes one on (meter, recorded_at): every query of the page picks one meter.
--
-- Run on the Pi BEFORE installing the two-meter poller and pages:
--   sudo mariadb myapp < add_meter_column.sql
-- Undo (only once meter 2 rows are deleted or no longer wanted):
--   ALTER TABLE pzem_readings DROP INDEX idx_meter_time, ADD INDEX idx_recorded_at (recorded_at), DROP COLUMN meter;

ALTER TABLE pzem_readings
  ADD COLUMN meter TINYINT UNSIGNED NOT NULL DEFAULT 1 COMMENT '1 = after the stabiliser, 2 = before it' AFTER id,
  ADD INDEX idx_meter_time (meter, recorded_at),
  DROP INDEX idx_recorded_at;

SHOW CREATE TABLE pzem_readings\G
SELECT meter, COUNT(*) AS readings, MIN(recorded_at) AS first, MAX(recorded_at) AS last
  FROM pzem_readings GROUP BY meter;
