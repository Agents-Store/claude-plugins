import sqlite3

conn = sqlite3.connect(":memory:")
cur = conn.cursor()
user_id = "1"
cur.execute("SELECT 1 WHERE id = ?", (user_id,))
