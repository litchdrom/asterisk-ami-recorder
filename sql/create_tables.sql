-- =====================================================================
--  Asterisk -> MANGO OFFICE recorder: MySQL schema
--  schema "asterisk", table "detectionm"  -> the channels to monitor
--                    table "detectionm_calls" -> the monitored calls
-- =====================================================================
--
-- The schema and the table names are configuration (mysql.database,
-- mysql.table, calls.database, calls.table).  Replace "asterisk" below
-- with your own schema name before running this file.
--

CREATE DATABASE IF NOT EXISTS `asterisk`
  DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci;

-- ---------------------------------------------------------------------
-- 1. the channels that must be recorded
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `asterisk`.`detectionm` (
  `id`        BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  `channel`   VARCHAR(191)     NOT NULL
    COMMENT 'channel or pattern: PJSIP/7001, Local/8001@detection, PJSIP/trunk-*',
  `extension` VARCHAR(64)      NULL
    COMMENT 'optional: the extension of the employee behind the channel (the peer 00607 belongs to 307)',
  `crmid`     INT              NOT NULL
    COMMENT 'MANGO OFFICE user_id (subscriber id) of this channel',
  `direction` ENUM('IN','OUT') NULL
    COMMENT 'optional: fixed direction, overrides the AMI analysis; NULL = derive from AMI',
  `member_id` INT              NULL
    COMMENT 'optional: MANGO member_id (deprecated employee id)',
  `enabled`   TINYINT(1)       NOT NULL DEFAULT 1,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_channel` (`channel`),
  KEY `idx_crmid` (`crmid`),
  KEY `idx_extension` (`extension`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- ---------------------------------------------------------------------
-- 2. the history of the monitored calls
--    a call is inserted as "pending" before the upload, so a failed
--    upload can be retried instead of losing the recording
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `asterisk`.`detectionm_calls` (
  `id`               BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  `channel`          VARCHAR(255)    NOT NULL COMMENT 'the described channel',
  `uniqueid`         VARCHAR(64)     NULL COMMENT 'Asterisk uniqueid of the channel',
  `linkedid`         VARCHAR(64)     NULL COMMENT 'Asterisk linkedid: every leg of a call shares it',
  `leg`              INT             NOT NULL DEFAULT 1 COMMENT 'the leg of the call, a transfer starts a new one',
  `crmid`            INT             NOT NULL COMMENT 'from detectionm.crmid',
  `member_id`        INT             NULL,
  `direction`        VARCHAR(4)      NULL COMMENT 'IN | OUT',
  `direction_source` VARCHAR(64)     NULL COMMENT 'db | ami:origin:network | ami:origin:internal | default',
  `from_number`      VARCHAR(64)     NULL,
  `to_number`        VARCHAR(64)     NULL,
  `started_at`       DATETIME        NULL COMMENT 'UTC, when the recording started',
  `stopped_at`       DATETIME        NULL COMMENT 'UTC, when the call ended',
  `duration_s`       DECIMAL(10,3)   NULL,
  `wav_file`         VARCHAR(255)    NULL COMMENT 'file name in the monitor spool dir',
  `status`           ENUM('pending','done','failed','skipped') NOT NULL DEFAULT 'pending',
  `payload`          LONGTEXT        NULL COMMENT 'the exact JSON body that was signed and sent',
  `mango_result`     INT             NULL COMMENT '1000 = accepted',
  `request_id`       BIGINT          NULL COMMENT 'MANGO request id of the recognition job',
  `http_status`      INT             NULL,
  `error`            VARCHAR(512)    NULL,
  `attempts`         INT             NOT NULL DEFAULT 0,
  `created_at`       DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at`       DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  KEY `idx_status` (`status`),
  KEY `idx_started_at` (`started_at`),
  KEY `idx_uniqueid` (`uniqueid`),
  KEY `idx_linkedid` (`linkedid`),
  KEY `idx_crmid` (`crmid`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- ---------------------------------------------------------------------
-- 3. the account of the recorder (reads the channels, writes the calls)
-- ---------------------------------------------------------------------
CREATE USER IF NOT EXISTS 'mango'@'127.0.0.1' IDENTIFIED BY 'change-me';
GRANT SELECT              ON `asterisk`.`detectionm`      TO 'mango'@'127.0.0.1';
GRANT SELECT, INSERT, UPDATE ON `asterisk`.`detectionm_calls` TO 'mango'@'127.0.0.1';
FLUSH PRIVILEGES;

-- ---------------------------------------------------------------------
-- 4. sample data + the queries you will actually use
-- ---------------------------------------------------------------------
-- the channels that must be recorded
--   channel    the channel or a pattern of it
--   extension  the extension of the employee behind the channel; it is not
--              always the number in the channel name (the peer 00607
--              belongs to the employee 307)
--   crmid      the MANGO OFFICE user_id of that employee
INSERT INTO `asterisk`.`detectionm` (`channel`, `extension`, `crmid`) VALUES
  ('PJSIP/7001',           '7001',     10090397),
  ('Local/8001@detection', '8001',     10090398),
  ('SIP/00607',           '307',      10090399);

-- what was recorded, and did MANGO accept it?
SELECT `id`, `started_at`, `stopped_at`, `duration_s`, `channel`, `crmid`,
       `direction`, `direction_source`, `from_number`, `to_number`,
       `status`, `mango_result`, `request_id`, `attempts`, `error`
  FROM `asterisk`.`detectionm_calls`
 ORDER BY `id` DESC
 LIMIT 50;

-- the calls that still have to be uploaded
SELECT `id`, `channel`, `crmid`, `attempts`, `error`
  FROM `asterisk`.`detectionm_calls`
 WHERE `status` IN ('pending', 'failed')
 ORDER BY `id`;

-- the calls of one CRM id
SELECT * FROM `asterisk`.`detectionm_calls` WHERE `crmid` = 10090397;
