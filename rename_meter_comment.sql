-- The meter column's description, corrected: PZEM 1 is on the mains (before the stabiliser), PZEM 2 on
-- its output (after it, feeding the AC). Until 03-11-2026 it said the opposite. Only the description
-- changes; no reading is touched.
--
-- Run on the Pi:  sudo mariadb myapp < rename_meter_comment.sql
-- Undo: the same statement with COMMENT '1 = after the stabiliser, 2 = before it'

ALTER TABLE pzem_readings
  MODIFY meter TINYINT UNSIGNED NOT NULL DEFAULT 1 COMMENT '1 = before the stabiliser (mains), 2 = after it (to the AC)';

SELECT COLUMN_NAME, COLUMN_TYPE, COLUMN_COMMENT FROM information_schema.COLUMNS
 WHERE TABLE_SCHEMA = 'myapp' AND TABLE_NAME = 'pzem_readings' AND COLUMN_NAME = 'meter';
SELECT meter, COUNT(*) AS readings, MIN(recorded_at) AS first, MAX(recorded_at) AS last
  FROM pzem_readings GROUP BY meter;
