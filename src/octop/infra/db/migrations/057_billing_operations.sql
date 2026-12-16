CREATE TABLE IF NOT EXISTS billing_month_closes (
    month TEXT PRIMARY KEY,
    locked_by INTEGER NOT NULL REFERENCES users(id),
    locked_at INTEGER NOT NULL,
    totals_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS billing_statements (
    user_id INTEGER NOT NULL REFERENCES users(id),
    month TEXT NOT NULL REFERENCES billing_month_closes(month),
    snapshot_json TEXT NOT NULL,
    PRIMARY KEY (user_id, month)
);
CREATE TABLE IF NOT EXISTS credit_invoice_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER NOT NULL REFERENCES recharge_orders(id),
    user_id INTEGER NOT NULL REFERENCES users(id),
    mode TEXT NOT NULL CHECK (mode IN ('A','B')),
    month TEXT,
    title TEXT NOT NULL,
    tax_id TEXT NOT NULL,
    amount_micro_cny INTEGER NOT NULL CHECK (amount_micro_cny > 0),
    status TEXT NOT NULL CHECK (status IN ('requested','issued','mailed','rejected')),
    created_at INTEGER NOT NULL,
    reviewed_by INTEGER REFERENCES users(id),
    reviewed_at INTEGER,
    reference TEXT
);
CREATE INDEX IF NOT EXISTS idx_invoice_order ON credit_invoice_requests(order_id, status);
CREATE TABLE IF NOT EXISTS billing_alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_key TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    user_id INTEGER REFERENCES users(id),
    model_ref TEXT,
    amount_micro_cny INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    resolved_at INTEGER,
    resolved_by INTEGER REFERENCES users(id)
);
CREATE TABLE IF NOT EXISTS model_budgets (
    model_ref TEXT PRIMARY KEY,
    daily_micro_cny INTEGER NOT NULL CHECK (daily_micro_cny > 0),
    updated_by INTEGER NOT NULL REFERENCES users(id),
    updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS billing_alert_rules (
    user_id INTEGER PRIMARY KEY REFERENCES users(id),
    hourly_micro_cny INTEGER NOT NULL CHECK (hourly_micro_cny > 0),
    freeze_on_spike INTEGER NOT NULL DEFAULT 0 CHECK (freeze_on_spike IN (0,1))
);
CREATE TABLE IF NOT EXISTS credit_notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    event_key TEXT NOT NULL,
    kind TEXT NOT NULL,
    amount_micro_cny INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    UNIQUE(user_id, event_key)
);
CREATE TABLE IF NOT EXISTS billing_imports (id INTEGER PRIMARY KEY AUTOINCREMENT,batch_no TEXT NOT NULL UNIQUE,source_csv TEXT NOT NULL,result_json TEXT NOT NULL,created_by INTEGER NOT NULL REFERENCES users(id));
ALTER TABLE recharge_orders ADD COLUMN import_id INTEGER REFERENCES billing_imports(id);
CREATE TABLE IF NOT EXISTS billing_channel_reports (
    day TEXT NOT NULL,
    provider TEXT NOT NULL,
    source_hash TEXT NOT NULL,
    result_json TEXT NOT NULL,
    imported_by INTEGER NOT NULL REFERENCES users(id),
    imported_at INTEGER NOT NULL,
    PRIMARY KEY(day,provider)
);
UPDATE _schema_version SET version = 57;
