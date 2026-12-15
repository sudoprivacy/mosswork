BEGIN IMMEDIATE;
ALTER TABLE promo_vouchers ADD COLUMN grant_role_id TEXT;
ALTER TABLE users ADD COLUMN promo_registered INTEGER NOT NULL DEFAULT 0;
ALTER TABLE user_role ADD COLUMN promo_managed INTEGER NOT NULL DEFAULT 0;
ALTER TABLE promo_handoff_tokens ADD COLUMN browser_hash TEXT;

UPDATE promo_vouchers SET grant_role_id = (
  SELECT COALESCE(grant_role_id, 'external_event_user') FROM promo_campaigns WHERE id = promo_vouchers.campaign_id
) WHERE grant_role_id IS NULL;
-- Older server startups added the credential default even to this immutable role.
UPDATE user_role SET permissions = '[]'
  WHERE user_role_id = 'external_event_user' AND permissions = '["credentials"]';
UPDATE users SET promo_registered = 1,
  permissions = (SELECT permissions FROM user_role WHERE user_role_id = 'external_event_user'),
  role_name = (SELECT user_role_name FROM user_role WHERE user_role_id = 'external_event_user')
  WHERE role = 'external_event_user' AND CAST(id AS TEXT) IN (
    SELECT actor FROM audit_log WHERE action = 'promo.voucher.claim' AND payload LIKE '%"is_new_user": true%'
  ) AND EXISTS (SELECT 1 FROM user_role WHERE user_role_id = 'external_event_user');
CREATE INDEX IF NOT EXISTS idx_promo_open_voucher_role ON promo_vouchers(grant_role_id, campaign_id) WHERE status = 'unclaimed';
CREATE TRIGGER IF NOT EXISTS promo_snapshot_role AFTER INSERT ON promo_vouchers
BEGIN
  UPDATE promo_vouchers SET grant_role_id = (
    SELECT COALESCE(grant_role_id, 'external_event_user') FROM promo_campaigns WHERE id = NEW.campaign_id
  ) WHERE id = NEW.id;
END;

UPDATE _schema_version SET version = 44;
COMMIT;
