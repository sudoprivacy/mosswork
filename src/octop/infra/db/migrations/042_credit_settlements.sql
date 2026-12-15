-- Preserve metering decisions independently of settlement and worker lifetimes.
ALTER TABLE usage_log ADD COLUMN gateway_call_id TEXT;
BEGIN IMMEDIATE;
CREATE UNIQUE INDEX IF NOT EXISTS idx_usage_log_call ON usage_log(user_id,thread_id,gateway_call_id);

ALTER TABLE phone_sms_sends ADD COLUMN campaign_id INTEGER REFERENCES promo_campaigns(id) ON DELETE SET NULL;
CREATE INDEX IF NOT EXISTS idx_sms_campaign_time ON phone_sms_sends(campaign_id, sent_at);

CREATE TABLE IF NOT EXISTS credit_usage_settlements (
  usage_log_id INTEGER PRIMARY KEY REFERENCES usage_log(id) ON DELETE RESTRICT,
  status TEXT NOT NULL CHECK (status IN ('pending','missing_price','legacy_review','settled')),
  model_ref TEXT NOT NULL,
  pricing_id INTEGER REFERENCES model_pricing(id) ON DELETE RESTRICT,
  input_rate INTEGER,
  cache_read_rate INTEGER,
  cache_write_rate INTEGER,
  output_rate INTEGER,
  cost_micro_cny INTEGER,
  charged_micro_cny INTEGER,
  settled_at INTEGER,
  attempts INTEGER NOT NULL DEFAULT 0,
  last_error TEXT,
  last_attempt_at INTEGER,
  CHECK (charged_micro_cny IS NULL OR (charged_micro_cny >= 0 AND charged_micro_cny <= cost_micro_cny))
);
CREATE INDEX IF NOT EXISTS idx_credit_usage_pending ON credit_usage_settlements(status, usage_log_id);

-- Older usage has no immutable price snapshot. Keep plausible unpaid rows
-- visible for explicit review and protect against repricing old paid rows.
INSERT INTO credit_usage_settlements(usage_log_id,status,model_ref)
SELECT u.id,'legacy_review',u.model FROM usage_log u
WHERE EXISTS (SELECT 1 FROM user_policies p WHERE p.user_id=u.user_id
              AND p.name='credit_billing' AND p.created_at <= u.ts)
  AND NOT EXISTS (SELECT 1 FROM credit_ledger l WHERE l.usage_log_id=u.id)
  AND NOT EXISTS (SELECT 1 FROM credit_usage_settlements s WHERE s.usage_log_id=u.id);

-- Attribute previously unscoped manual grants only when the owner had a
-- single identifiable campaign at the time the grant was made.
UPDATE credit_grants SET campaign_id = (
  SELECT MIN(v.campaign_id) FROM promo_vouchers v
  WHERE v.claimed_by_user_id=credit_grants.user_id AND v.claimed_at <= credit_grants.created_at
  HAVING COUNT(DISTINCT v.campaign_id)=1
) WHERE source='manual_adjust' AND campaign_id IS NULL;
UPDATE credit_ledger SET campaign_id = (
  SELECT g.campaign_id FROM credit_grants g WHERE g.id=credit_ledger.grant_id
) WHERE campaign_id IS NULL AND grant_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS credit_stream_leases (
  lease_id TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  expires_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_credit_stream_leases_user ON credit_stream_leases(user_id,expires_at);

CREATE TABLE IF NOT EXISTS credit_plugin_operations (
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
  operation_key TEXT NOT NULL,
  guard_token TEXT NOT NULL,
  plugin TEXT NOT NULL,
  request_hash TEXT NOT NULL,
  status TEXT NOT NULL CHECK(status IN ('reserved','completed','released','abandoned')),
  pricing_id INTEGER NOT NULL REFERENCES model_pricing(id) ON DELETE RESTRICT,
  amount_micro_cny INTEGER NOT NULL CHECK(amount_micro_cny >= 0),
  result_json TEXT,
  expires_at INTEGER NOT NULL,
  created_at INTEGER NOT NULL,
  PRIMARY KEY(user_id,operation_key)
);
CREATE INDEX IF NOT EXISTS idx_credit_plugin_deadline ON credit_plugin_operations(expires_at,user_id) WHERE status='reserved';
CREATE TABLE IF NOT EXISTS credit_plugin_allocations (
  user_id INTEGER NOT NULL,
  operation_key TEXT NOT NULL,
  grant_id INTEGER NOT NULL REFERENCES credit_grants(id) ON DELETE RESTRICT,
  amount_micro_cny INTEGER NOT NULL CHECK(amount_micro_cny > 0),
  PRIMARY KEY(user_id,operation_key,grant_id),
  FOREIGN KEY(user_id,operation_key) REFERENCES credit_plugin_operations(user_id,operation_key) ON DELETE RESTRICT
);
CREATE INDEX IF NOT EXISTS idx_credit_plugin_allocations_grant ON credit_plugin_allocations(grant_id);

UPDATE _schema_version SET version = 42;
COMMIT;
