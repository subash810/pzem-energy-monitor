-- Third PZEM: the meter column's description now names meter 3. Only the description changes; no reading
-- is touched, and the column (TINYINT UNSIGNED) and its index (meter, recorded_at) already take meter 3.
--
-- Run on the Pi (install_3meter.sh does it):  sudo mariadb myapp < meter3_comment.sql
-- Undo: the same statement with COMMENT '1 = before the stabiliser (mains), 2 = after it (to the AC)'

ALTER TABLE pzem_readings
  MODIFY meter TINYINT UNSIGNED NOT NULL DEFAULT 1
  COMMENT '1 = before the stabiliser (mains), 2 = after it (to the AC), 3 = third PZEM (UART3)';

SELECT COLUMN_NAME, COLUMN_TYPE, COLUMN_COMMENT FROM information_schema.COLUMNS
 WHERE TABLE_SCHEMA = 'myapp' AND TABLE_NAME = 'pzem_readings' AND COLUMN_NAME = 'meter';
