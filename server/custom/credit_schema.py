"""Additive schema. Keep the original table, column and bootstrap marker."""
import sqlite3

LIMIT_COLUMN = ('api_keys', 'daily_quota_credit', 'REAL NOT NULL DEFAULT 0')
SCHEMA = """
CREATE TABLE IF NOT EXISTS credit_inflight (
  id TEXT PRIMARY KEY,
  key_id INTEGER NOT NULL,
  amount REAL NOT NULL CHECK(amount > 0),
  expires INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS credit_inflight_key ON credit_inflight(key_id);
-- 独立的每日积分账本；清理日志或重置累计额度不会恢复当天额度。
CREATE TABLE IF NOT EXISTS api_key_daily_credit (
  key_id INTEGER NOT NULL,
  day TEXT NOT NULL,
  used_credit REAL NOT NULL DEFAULT 0 CHECK (used_credit >= 0),
  PRIMARY KEY (key_id, day)
);
"""


def seed_once(conn: sqlite3.Connection) -> None:
    conn.execute('CREATE INDEX IF NOT EXISTS idx_recent_credit ON request_logs(key_id, id DESC) WHERE credit>0')
    # 仅首次升级从已有日统计接续；不能在重启时重复累计或覆盖新账本。
    seeded = conn.execute("SELECT value FROM settings WHERE key='daily_credit_seeded_v1'").fetchone()
    if seeded is None:
        conn.execute('''INSERT OR IGNORE INTO api_key_daily_credit(key_id, day, used_credit)
            SELECT key_id, day, MAX(0, COALESCE(SUM(credit), 0))
            FROM usage_daily WHERE key_id IS NOT NULL GROUP BY key_id, day''')
        conn.execute("INSERT INTO settings(key,value) VALUES('daily_credit_seeded_v1','true')")
