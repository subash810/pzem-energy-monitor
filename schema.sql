-- Structure of myapp.pzem_readings on 12-11-2026, no rows. New Pi:  sudo mariadb < schema.sql
-- Then the poller and page user (password of your choice, also in /etc/pzem_db.ini):
--   CREATE USER pzem@localhost IDENTIFIED BY '<new password>';
--   GRANT SELECT, INSERT ON myapp.pzem_readings TO pzem@localhost;

CREATE DATABASE IF NOT EXISTS myapp;
USE myapp;

CREATE TABLE IF NOT EXISTS `pzem_readings` (
  `id` int(10) unsigned NOT NULL AUTO_INCREMENT,
  `meter` tinyint(3) unsigned NOT NULL DEFAULT 1 COMMENT '1 = before the stabiliser (mains), 2 = after it (to the AC), 3 = third PZEM (UART3)',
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
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;
