-- Run once as LIFEOS_APP in FREEPDB1. DDL commits implicitly.
-- The Python runner strips statement terminators before cursor.execute.
CREATE TABLE projects (
    project_id VARCHAR2(36) PRIMARY KEY,
    title VARCHAR2(500 CHAR) NOT NULL,
    goal_audience CLOB NOT NULL,
    next_decision CLOB NOT NULL,
    still_unknown CLOB NOT NULL,
    status VARCHAR2(80 CHAR) DEFAULT 'active' NOT NULL,
    version NUMBER(10) DEFAULT 0 NOT NULL CHECK (version >= 0),
    created_at TIMESTAMP WITH TIME ZONE DEFAULT SYSTIMESTAMP NOT NULL
);
CREATE TABLE decisions (
    decision_id VARCHAR2(36) PRIMARY KEY,
    project_id VARCHAR2(36) NOT NULL REFERENCES projects(project_id),
    decision_text CLOB NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT SYSTIMESTAMP NOT NULL
);
CREATE INDEX decisions_project_idx ON decisions(project_id);
CREATE TABLE change_proposals (
    proposal_id VARCHAR2(36) PRIMARY KEY,
    project_id VARCHAR2(36) NOT NULL REFERENCES projects(project_id),
    expected_version NUMBER(10) NOT NULL CHECK (expected_version >= 0),
    kind VARCHAR2(10) DEFAULT 'change' NOT NULL CHECK (kind IN ('change', 'merge')),
    changes CLOB NOT NULL CHECK (changes IS JSON),
    status VARCHAR2(10) DEFAULT 'pending' NOT NULL
        CHECK (status IN ('pending', 'approved', 'applied', 'rejected', 'stale')),
    created_at TIMESTAMP WITH TIME ZONE DEFAULT SYSTIMESTAMP NOT NULL
);
CREATE INDEX proposals_project_idx ON change_proposals(project_id);
CREATE TABLE audit_log (
    audit_id VARCHAR2(36) PRIMARY KEY,
    project_id VARCHAR2(36) NOT NULL REFERENCES projects(project_id),
    action VARCHAR2(80 CHAR) NOT NULL,
    details CLOB NOT NULL CHECK (details IS JSON),
    created_at TIMESTAMP WITH TIME ZONE DEFAULT SYSTIMESTAMP NOT NULL
);
CREATE INDEX audit_project_idx ON audit_log(project_id);
