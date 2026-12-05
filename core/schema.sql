CREATE TABLE IF NOT EXISTS mandates (
    mandate_id TEXT PRIMARY KEY,
    mandate_json TEXT NOT NULL,
    trusted_owner TEXT NOT NULL,
    endpoint_payees_json TEXT NOT NULL,
    endpoint_providers_json TEXT,
    trusted_gateway TEXT,
    session_cap INTEGER NOT NULL CHECK (session_cap > 0),
    admission_cap INTEGER NOT NULL CHECK (admission_cap > 0 AND admission_cap <= session_cap),
    expires_at INTEGER NOT NULL,
    revoked INTEGER NOT NULL DEFAULT 0 CHECK (revoked IN (0, 1))
);

CREATE TABLE IF NOT EXISTS batches (
    batch_id TEXT PRIMARY KEY,
    mandate_id TEXT NOT NULL REFERENCES mandates(mandate_id),
    total_amount INTEGER NOT NULL CHECK (total_amount > 0),
    status TEXT NOT NULL CHECK (status IN ('Batched', 'Submitted', 'Settled', 'Failed')),
    records_digest TEXT NOT NULL,
    provider_id TEXT,
    provider_payee TEXT,
    tx_hash TEXT
);

CREATE TABLE IF NOT EXISTS payments (
    intent_id TEXT PRIMARY KEY,
    mandate_id TEXT NOT NULL REFERENCES mandates(mandate_id),
    idempotency_key TEXT NOT NULL UNIQUE,
    request_payload TEXT NOT NULL,
    protocol_version TEXT NOT NULL DEFAULT 'interim' CHECK (protocol_version IN ('interim', 'v3')),
    endpoint TEXT NOT NULL,
    payee TEXT NOT NULL,
    amount INTEGER NOT NULL CHECK (amount > 0),
    state TEXT NOT NULL CHECK (state IN ('Reserved', 'DeliveryUncertain', 'Cancelled', 'Payable', 'Batched', 'Submitted', 'Settled')),
    batch_id TEXT REFERENCES batches(batch_id),
    created_at INTEGER NOT NULL,
    payable_at REAL
);

CREATE INDEX IF NOT EXISTS payments_mandate_state ON payments(mandate_id, state);

CREATE TABLE IF NOT EXISTS payment_evidence (
    intent_id TEXT PRIMARY KEY REFERENCES payments(intent_id),
    intent_json TEXT NOT NULL,
    quote_json TEXT NOT NULL,
    acceptance_json TEXT,
    receipt_json TEXT,
    result_json TEXT,
    result_digest TEXT
);

CREATE TABLE IF NOT EXISTS settlement_windows (
    window_id TEXT PRIMARY KEY,
    mandate_id TEXT NOT NULL REFERENCES mandates(mandate_id),
    records_digest TEXT NOT NULL,
    total_amount INTEGER NOT NULL CHECK (total_amount > 0),
    status TEXT NOT NULL CHECK (status IN ('Batched', 'Submitted', 'Settled')),
    tx_hash TEXT,
    chain_receipt_json TEXT
);

CREATE TABLE IF NOT EXISTS window_groups (
    window_id TEXT NOT NULL REFERENCES settlement_windows(window_id),
    payee TEXT NOT NULL,
    amount INTEGER NOT NULL CHECK (amount > 0),
    event_index INTEGER NOT NULL,
    PRIMARY KEY (window_id, payee),
    UNIQUE (window_id, event_index)
);

CREATE TABLE IF NOT EXISTS window_batches (
    window_id TEXT NOT NULL REFERENCES settlement_windows(window_id),
    batch_id TEXT NOT NULL UNIQUE REFERENCES batches(batch_id),
    PRIMARY KEY (window_id, batch_id)
);

CREATE TABLE IF NOT EXISTS window_items (
    intent_id TEXT PRIMARY KEY REFERENCES payments(intent_id),
    window_id TEXT NOT NULL REFERENCES settlement_windows(window_id),
    batch_id TEXT NOT NULL REFERENCES batches(batch_id),
    provider_id TEXT NOT NULL,
    payee TEXT NOT NULL,
    amount INTEGER NOT NULL CHECK (amount > 0),
    receipt_hash TEXT NOT NULL,
    FOREIGN KEY (window_id, payee) REFERENCES window_groups(window_id, payee)
);

CREATE INDEX IF NOT EXISTS window_items_window ON window_items(window_id);

CREATE TABLE IF NOT EXISTS window_tx_attempts (
    tx_hash TEXT PRIMARY KEY,
    window_id TEXT NOT NULL REFERENCES settlement_windows(window_id),
    attempt_no INTEGER NOT NULL,
    chain_id INTEGER NOT NULL,
    contract_address TEXT NOT NULL,
    gateway_address TEXT NOT NULL,
    nonce INTEGER NOT NULL,
    raw_tx TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('Prepared', 'Broadcast', 'Pending', 'Failed', 'Confirmed')),
    error TEXT,
    created_at INTEGER NOT NULL,
    UNIQUE (window_id, attempt_no)
);

CREATE INDEX IF NOT EXISTS window_tx_attempts_window ON window_tx_attempts(window_id, attempt_no);
CREATE UNIQUE INDEX IF NOT EXISTS window_tx_attempts_nonce
    ON window_tx_attempts(chain_id, gateway_address, nonce);

CREATE TABLE IF NOT EXISTS recovery_claims (
    record_key TEXT PRIMARY KEY,
    holder TEXT NOT NULL,
    expires_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS recovery_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    record_key TEXT NOT NULL,
    action TEXT NOT NULL,
    outcome TEXT NOT NULL,
    detail_json TEXT NOT NULL,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS scheduler_decisions (
    decision_id INTEGER PRIMARY KEY AUTOINCREMENT,
    mandate_id TEXT NOT NULL REFERENCES mandates(mandate_id),
    decided_at REAL NOT NULL,
    snapshot_json TEXT NOT NULL,
    submit INTEGER NOT NULL CHECK (submit IN (0, 1)),
    reason TEXT NOT NULL,
    target_count INTEGER NOT NULL,
    actual_count INTEGER NOT NULL,
    selected_ids_json TEXT NOT NULL,
    window_id TEXT REFERENCES settlement_windows(window_id)
);

CREATE INDEX IF NOT EXISTS scheduler_decisions_mandate
    ON scheduler_decisions(mandate_id, decision_id);

CREATE TABLE IF NOT EXISTS settlement_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    intent_id TEXT NOT NULL REFERENCES payments(intent_id),
    from_state TEXT,
    to_state TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
