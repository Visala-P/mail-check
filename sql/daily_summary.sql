-- 1) helper: minutes -> '20 mins' / '1 hr' / '1 hr 15 mins'
CREATE OR REPLACE FUNCTION fmt_minutes(m INTEGER) RETURNS VARCHAR AS $$
    SELECT CASE
        WHEN m IS NULL THEN NULL
        WHEN m < 60 THEN m::text || CASE WHEN m = 1 THEN ' min' ELSE ' mins' END
        ELSE (m / 60)::text || CASE WHEN m / 60 = 1 THEN ' hr' ELSE ' hrs' END
             || CASE WHEN m % 60 = 0 THEN ''
                     ELSE ' ' || (m % 60)::text || CASE WHEN m % 60 = 1 THEN ' min' ELSE ' mins' END END
    END
$$ LANGUAGE sql IMMUTABLE;

-- 2) the new parent table: one row per employee per day
CREATE TABLE IF NOT EXISTS employee_daily_summary (
    id              BIGSERIAL PRIMARY KEY,
    employee_email  VARCHAR(255) NOT NULL,
    employee_name   VARCHAR(255),
    shift_date      DATE         NOT NULL,
    login_time      TIMESTAMPTZ,
    logout_time     TIMESTAMPTZ,
    total_time      VARCHAR(30),      -- login to logout, e.g. '9 hrs'
    break_time      VARCHAR(30),      -- short breaks + lunch + dinner, e.g. '1 hr 15 mins'
    working_time    VARCHAR(30),      -- total_time - break_time
    updated_at      TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE (employee_email, shift_date)
);

-- 3) fill / refresh it from employee_break_logs (safe to run again and again)
INSERT INTO employee_daily_summary
    (employee_email, employee_name, shift_date, login_time, logout_time,
     total_time, break_time, working_time, updated_at)
SELECT s.employee_email, s.employee_name, s.shift_date, s.login_time, s.logout_time,
       fmt_minutes(s.total_min),
       fmt_minutes(COALESCE(b.break_min, 0)),
       fmt_minutes(GREATEST(s.total_min - COALESCE(b.break_min, 0), 0)),
       NOW()
FROM (
    SELECT employee_email, MAX(employee_name) AS employee_name, shift_date,
           MIN(start_time) AS login_time, MAX(end_time) AS logout_time,
           SUM(ROUND(EXTRACT(EPOCH FROM (end_time - start_time)) / 60))::int AS total_min
    FROM employee_break_logs
    WHERE break_type = 'WORK_SESSION' AND end_time IS NOT NULL
    GROUP BY employee_email, shift_date
) s
LEFT JOIN (
    SELECT employee_email, shift_date,
           SUM(ROUND(EXTRACT(EPOCH FROM (end_time - start_time)) / 60))::int AS break_min
    FROM employee_break_logs
    WHERE break_type IN ('SHORT_BREAK', 'LUNCH', 'DINNER') AND end_time IS NOT NULL
    GROUP BY employee_email, shift_date
) b ON b.employee_email = s.employee_email AND b.shift_date = s.shift_date
ON CONFLICT (employee_email, shift_date) DO UPDATE SET
    employee_name = EXCLUDED.employee_name, login_time = EXCLUDED.login_time,
    logout_time   = EXCLUDED.logout_time,   total_time = EXCLUDED.total_time,
    break_time    = EXCLUDED.break_time,    working_time = EXCLUDED.working_time,
    updated_at    = NOW();