def recover(db):
    with db.conn:
        db.conn.execute("UPDATE broadcasts SET state='ended' WHERE state='processing'")
        db.conn.execute("UPDATE broadcasts SET state='vod_queued' WHERE state='vod_downloading'")
        db.conn.execute("UPDATE uploads SET state='queued' WHERE state='uploading'")
