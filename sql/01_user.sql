-- Run as SYSTEM connected to FREEPDB1, never CDB$ROOT.
-- bootstrap_container.py replaces the password token in memory without printing it.
-- A 100 MB quota bounds starter storage; increase deliberately if needed.
CREATE USER lifeos_app IDENTIFIED BY "__LIFEOS_APP_PASSWORD__"
    DEFAULT TABLESPACE users QUOTA 100M ON users;
GRANT CREATE SESSION, CREATE TABLE TO lifeos_app;
