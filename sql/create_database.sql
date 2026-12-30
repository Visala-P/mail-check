-- Run once as the postgres superuser, connected to the default "postgres" database:
--   psql -U postgres -f sql/create_database.sql
-- BEFORE running, replace CHANGE_ME with a password you choose.

CREATE ROLE break_app LOGIN PASSWORD 'CHANGE_ME';
CREATE DATABASE breaks_db OWNER break_app;
