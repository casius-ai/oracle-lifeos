-- OPT-IN ONLY. Run as SYSTEM in FREEPDB1, never CDB$ROOT.
-- Not executed by bootstrap or lifeos_db.py init. Never grant these to LIFEOS_APP.
-- Replace the token locally in memory with a strong dedicated password, never in logs.
-- Managed owner privileges documented for oracleagentmemory 26.11:
-- https://docs.oracle.com/en/database/oracle/agent-memory/26.11/guide/get-started.html
-- Use this owner only for reviewed schema lifecycle work. Keep runtime grants separate.
CREATE USER lifeos_memory IDENTIFIED BY "__LIFEOS_MEMORY_PASSWORD__"
    DEFAULT TABLESPACE users QUOTA 1G ON users;
GRANT CREATE SESSION, CREATE TABLE, CREATE SEQUENCE, CREATE VIEW,
      CREATE PROCEDURE, CREATE TRIGGER, CREATE PROPERTY GRAPH TO lifeos_memory;
-- Keyword search needs Oracle Text. CTXAPP permits Text preference administration;
-- the direct package grant also permits calls from owner PL/SQL.
GRANT CTXAPP TO lifeos_memory;
GRANT EXECUTE ON CTXSYS.CTX_DDL TO lifeos_memory;
-- Optional, deliberately not granted: CREATE JOB for scheduled expiry cleanup.
-- Without it, the SDK warns and filters expired records without scheduled deletion.
