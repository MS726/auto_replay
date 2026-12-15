import json
import sqlite3

BROADCASTS_SCHEMA = """
    CREATE TABLE IF NOT EXISTS broadcasts (
        id TEXT PRIMARY KEY, channel TEXT NOT NULL, live_id INTEGER NOT NULL,
        data TEXT NOT NULL, folder TEXT NOT NULL, state TEXT NOT NULL,
        ended TEXT, error TEXT, take INTEGER NOT NULL DEFAULT 1,
        history_hidden INTEGER NOT NULL DEFAULT 0,
        UNIQUE(channel, live_id, take));
"""

class Database:
    def __init__(self, path):
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS channels (
            id TEXT PRIMARY KEY, data TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS uploads (
            broadcast TEXT NOT NULL, part INTEGER NOT NULL, file TEXT NOT NULL,
            size INTEGER NOT NULL, mtime INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'queued',
            video TEXT, retries INTEGER NOT NULL DEFAULT 0, ready REAL NOT NULL DEFAULT 0,
            error TEXT, attempted INTEGER NOT NULL DEFAULT 0,
            history_hidden INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(broadcast, part));
        """)
        self.conn.execute(BROADCASTS_SCHEMA)
        broadcast_columns = {row["name"] for row in self.conn.execute("PRAGMA table_info(broadcasts)")}
        if "take" not in broadcast_columns:
            with self.conn:
                self.conn.execute("BEGIN IMMEDIATE")
                self.conn.execute("ALTER TABLE broadcasts RENAME TO broadcasts_legacy")
                self.conn.execute(BROADCASTS_SCHEMA)
                columns = "rowid,id,channel,live_id,data,folder,state,ended,error"
                self.conn.execute(f"INSERT INTO broadcasts({columns}) SELECT {columns} FROM broadcasts_legacy")
                self.conn.execute("DROP TABLE broadcasts_legacy")
        elif "history_hidden" not in broadcast_columns:
            with self.conn:
                self.conn.execute("ALTER TABLE broadcasts ADD COLUMN history_hidden INTEGER NOT NULL DEFAULT 0")
        upload_columns = {row["name"] for row in self.conn.execute("PRAGMA table_info(uploads)")}
        if "history_hidden" not in upload_columns:
            with self.conn:
                self.conn.execute("ALTER TABLE uploads ADD COLUMN history_hidden INTEGER NOT NULL DEFAULT 0")

    def execute(self, sql, parameters=()):
        with self.conn:
            return self.conn.execute(sql, parameters)

    def channels(self):
        return {row["id"]: json.loads(row["data"])
                for row in self.conn.execute("SELECT * FROM channels")}

    def latest_recording(self, channel, live_id):
        return self.conn.execute(
            "SELECT * FROM broadcasts WHERE channel=? AND live_id=? ORDER BY take DESC LIMIT 1",
            (channel, live_id)).fetchone()

    def vod_registration(self, live_id):
        return self.conn.execute(
            "SELECT COALESCE(MAX(take),0)+1 AS next_take, MAX(history_hidden=0) AS visible "
            "FROM broadcasts WHERE live_id=?",
            (live_id,)).fetchone()
