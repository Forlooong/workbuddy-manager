"""Durable per-day accounting. Transaction boundaries belong to the caller."""
import sqlite3

from .. import db


def used(key_id: int, day: str) -> float:
    row = db.query_one('SELECT used_credit FROM api_key_daily_credit WHERE key_id=? AND day=?',
                       (key_id, day))
    return float(row['used_credit']) if row else 0.0


def add(conn: sqlite3.Connection, key_id: int, day: str, charge: float) -> None:
    conn.execute('''INSERT INTO api_key_daily_credit(key_id,day,used_credit) VALUES(?,?,?)
                    ON CONFLICT(key_id,day) DO UPDATE SET used_credit=used_credit+excluded.used_credit''',
                 (key_id, day, charge))


def remove(key_id: int) -> None:
    db.execute('DELETE FROM api_key_daily_credit WHERE key_id = ?', (key_id,))
