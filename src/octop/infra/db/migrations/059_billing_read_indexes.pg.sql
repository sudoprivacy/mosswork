CREATE INDEX IF NOT EXISTS idx_ledger_refund_restore ON credit_ledger(refund_id)
    WHERE kind='refund' AND delta_micro_cny>0;
CREATE INDEX IF NOT EXISTS idx_refunds_order ON credit_refunds(order_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_refunds_user ON credit_refunds(user_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_orders_user_id ON recharge_orders(user_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_cards_redeemed_user ON prepaid_cards(redeemed_by_user_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_grants_available ON credit_grants(user_id, expires_at, id)
    WHERE expired_at IS NULL AND remaining_micro_cny>0;
CREATE INDEX IF NOT EXISTS idx_holds_unsettled ON credit_holds(created_at, id)
    WHERE status='settlement_failed';
CREATE INDEX IF NOT EXISTS idx_approvals_status_page ON credit_approval_requests(status, created_at DESC, id DESC);
UPDATE _schema_version SET version = 59;
