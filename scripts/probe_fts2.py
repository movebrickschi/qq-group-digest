import sqlite3
import time
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

c = sqlite3.connect("file:data/decrypted/123456789/group_msg_fts.db?mode=ro", uri=True)
c.row_factory = sqlite3.Row
since = int(time.time()) - 6 * 3600
rows = c.execute(
    'SELECT * FROM group_msg_fts WHERE CAST("40050" AS INTEGER) >= ? '
    'ORDER BY CAST("40050" AS INTEGER) DESC LIMIT 8',
    (since,),
).fetchall()
print("cols", rows[0].keys() if rows else None)
for r in rows:
    d = dict(r)
    print({k: d[k] for k in d if d[k] not in (None, "", 0)})
