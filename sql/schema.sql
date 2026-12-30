-- Run this inside the break-tracking database (see README "Local PostgreSQL").
-- The worker and the daily job also run it automatically at start-up
-- (it is safe to run any number of times).
--
-- ONE table:
--   break_type SHORT_BREAK / LUNCH / DINNER -> a break      (start_time = break start, end_time = break end)
--   break_type WORK_SESSION        -> login/logout (start_time = login,       end_time = logout)
-- duration = end_time - start_time shown as text: '20 mins', '1 hr', '1 hr 15 mins'
-- (for WORK_SESSION = total login time). It is filled by the database itself.

CREATE TABLE IF NOT EXISTS employee_break_logs (
    id                BIGSERIAL PRIMARY KEY,
    employee_email    VARCHAR(255) NOT NULL,
    employee_name     VARCHAR(255),
    manager_cc_email  VARCHAR(255),
    break_type        VARCHAR(50)  NOT NULL
                      CONSTRAINT employee_break_logs_break_type_check
                      CHECK (break_type IN ('SHORT_BREAK', 'LUNCH', 'DINNER', 'WORK_SESSION')),
    shift_date        DATE         NOT NULL,
    start_time        TIMESTAMPTZ,
    end_time          TIMESTAMPTZ,
    status            VARCHAR(30)  NOT NULL
                      CONSTRAINT employee_break_logs_status_check
                      CHECK (status IN ('IN_PROGRESS', 'COMPLETED', 'MISSING_START', 'MISSING_END')),
    start_message_id  VARCHAR(255) UNIQUE,
    end_message_id    VARCHAR(255) UNIQUE,
    created_at        TIMESTAMPTZ DEFAULT NOW(),
    updated_at        TIMESTAMPTZ DEFAULT NOW()
);

-- A table created before login/logout or dinner support: allow WORK_SESSION and DINNER.
ALTER TABLE employee_break_logs DROP CONSTRAINT IF EXISTS employee_break_logs_break_type_check;
ALTER TABLE employee_break_logs ADD CONSTRAINT employee_break_logs_break_type_check
    CHECK (break_type IN ('SHORT_BREAK', 'LUNCH', 'DINNER', 'WORK_SESSION'));

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns
               WHERE table_name = 'employee_break_logs' AND column_name = 'duration_minutes') THEN
        ALTER TABLE employee_break_logs DROP COLUMN duration_minutes;
    END IF;
END $$;

ALTER TABLE employee_break_logs ADD COLUMN IF NOT EXISTS duration VARCHAR(30) GENERATED ALWAYS AS (
    CASE
        WHEN start_time IS NULL OR end_time IS NULL THEN NULL
        WHEN ROUND(EXTRACT(EPOCH FROM (end_time - start_time)) / 60)::int < 60 THEN
            ROUND(EXTRACT(EPOCH FROM (end_time - start_time)) / 60)::int::text
            || CASE WHEN ROUND(EXTRACT(EPOCH FROM (end_time - start_time)) / 60)::int = 1
                    THEN ' min' ELSE ' mins' END
        ELSE
            (ROUND(EXTRACT(EPOCH FROM (end_time - start_time)) / 60)::int / 60)::text
            || CASE WHEN ROUND(EXTRACT(EPOCH FROM (end_time - start_time)) / 60)::int / 60 = 1
                    THEN ' hr' ELSE ' hrs' END
            || CASE WHEN ROUND(EXTRACT(EPOCH FROM (end_time - start_time)) / 60)::int % 60 = 0 THEN ''
                    ELSE ' ' || (ROUND(EXTRACT(EPOCH FROM (end_time - start_time)) / 60)::int % 60)::text
                         || CASE WHEN ROUND(EXTRACT(EPOCH FROM (end_time - start_time)) / 60)::int % 60 = 1
                                 THEN ' min' ELSE ' mins' END
               END
    END
) STORED;

-- Older table: remove the old guessed ("estimated") times. A time that came from another
-- mail is not real, so it goes back to NULL and the row is marked MISSING_START / MISSING_END.
UPDATE employee_break_logs SET start_time = NULL, status = 'MISSING_START', updated_at = NOW()
 WHERE status = 'COMPLETED_ESTIMATED' AND start_message_id IS NULL;
UPDATE employee_break_logs SET end_time = NULL, status = 'MISSING_END', updated_at = NOW()
 WHERE status = 'COMPLETED_ESTIMATED' AND end_message_id IS NULL;
ALTER TABLE employee_break_logs DROP CONSTRAINT IF EXISTS employee_break_logs_status_check;
ALTER TABLE employee_break_logs ADD CONSTRAINT employee_break_logs_status_check
    CHECK (status IN ('IN_PROGRESS', 'COMPLETED', 'MISSING_START', 'MISSING_END'));

CREATE INDEX IF NOT EXISTS idx_break_open
    ON employee_break_logs (employee_email, break_type, start_time DESC)
    WHERE status = 'IN_PROGRESS';

CREATE INDEX IF NOT EXISTS idx_break_shift_date
    ON employee_break_logs (shift_date, employee_email);

-- ---------------------------------------------------------------------
-- Parent table: ONE row per employee per day, filled from employee_break_logs
-- by the daily job (break_repository.refresh_daily_summary) after the logs are saved.
--   total_time   = login to logout       (WORK_SESSION rows)
--   break_time   = short breaks + lunch + dinner
--   working_time = total_time - break_time
-- Only finished items count (a login without logout / a break without end is skipped).
-- ---------------------------------------------------------------------
CREATE OR REPLACE FUNCTION fmt_minutes(m INTEGER) RETURNS VARCHAR AS $$
    SELECT CASE
        WHEN m IS NULL THEN NULL
        WHEN m < 60 THEN m::text || CASE WHEN m = 1 THEN ' min' ELSE ' mins' END
        ELSE (m / 60)::text || CASE WHEN m / 60 = 1 THEN ' hr' ELSE ' hrs' END
             || CASE WHEN m % 60 = 0 THEN ''
                     ELSE ' ' || (m % 60)::text || CASE WHEN m % 60 = 1 THEN ' min' ELSE ' mins' END END
    END
$$ LANGUAGE sql IMMUTABLE;

CREATE TABLE IF NOT EXISTS employee_daily_summary (
    id              BIGSERIAL PRIMARY KEY,
    employee_email  VARCHAR(255) NOT NULL,
    employee_name   VARCHAR(255),
    shift_date      DATE         NOT NULL,
    total_time      VARCHAR(30),
    break_time      VARCHAR(30),
    working_time    VARCHAR(30),
    created_at      TIMESTAMPTZ DEFAULT NOW(),   -- when this day's row was first created
    updated_at      TIMESTAMPTZ DEFAULT NOW(),   -- last time it was recalculated
    UNIQUE (employee_email, shift_date)
);

-- Table created before created_at existed: add it (old rows get their updated_at).
ALTER TABLE employee_daily_summary ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ;
UPDATE employee_daily_summary SET created_at = updated_at WHERE created_at IS NULL;
ALTER TABLE employee_daily_summary ALTER COLUMN created_at SET DEFAULT NOW();