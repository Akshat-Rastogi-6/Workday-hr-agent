CREATE TABLE IF NOT EXISTS proposals (
    proposal_id TEXT PRIMARY KEY,
    incident_id TEXT NOT NULL,
    action TEXT NOT NULL,
    target TEXT NOT NULL,
    reason TEXT,
    hash TEXT NOT NULL,
    proposed_by TEXT NOT NULL,
    decided_by TEXT,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'rejected', 'applied')),
    change JSONB NOT NULL,
    result JSONB,
    proposed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    decided_at TIMESTAMPTZ,
    applied_at TIMESTAMPTZ
);


CREATE TABLE IF NOT EXISTS write_attempts (
    id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    proposal_id TEXT NOT NULL,                 -- no FK: refusals for unknown IDs must still be logged
    at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    outcome     TEXT NOT NULL CHECK (outcome IN ('applied', 'refused')),
    approved    BOOLEAN NOT NULL,
    reason      TEXT
);

CREATE INDEX IF NOT EXISTS idx_write_attempts_proposal ON write_attempts (proposal_id);