-- Structure of myapp.pzem_readings with daily partitions (pzem_archive.py), no rows. New Pi:  sudo mariadb < schema.sql
-- Then the poller and page user (password of your choice, also in /etc/pzem_db.ini):
--   CREATE USER pzem@localhost IDENTIFIED BY '<new password>';
--   GRANT SELECT, INSERT ON myapp.pzem_readings TO pzem@localhost;
-- and install_archive.sh for the hourly job: it adds the daily partitions (p20261113 holds 13-11-2026) in front of
-- pmax, copies finished days to S3 and drops days older than 3 months once S3 holds an exact copy.
--
-- Until 16-11-2026 the table had PRIMARY KEY (id) and no partitions: an existing table is converted by
--   sudo pzem-archive convert --apply
-- A partitioned table needs the partitioning column in every unique key, so the primary key is (id, recorded_at);
-- id is still AUTO_INCREMENT and the pages still sort by it.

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
  PRIMARY KEY (`id`,`recorded_at`),
  KEY `idx_meter_time` (`meter`,`recorded_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci
  PARTITION BY RANGE (TO_DAYS(`recorded_at`)) (PARTITION `pmax` VALUES LESS THAN MAXVALUE);

-- Which daily partitions are in S3 (pzem_archive.py keeps it; S3 itself is checked again before every drop).
CREATE TABLE IF NOT EXISTS `pzem_archive` (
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
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='pzem_archive.py: daily partitions of pzem_readings copied to S3';
