import sqlite3
import time
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
c = sqlite3.connect("file:data/decrypted/123456789/nt_msg.db?mode=ro", uri=True)
since = int(time.time()) - 24 * 3600
n = c.execute(
    'SELECT COUNT(*) FROM group_msg_table WHERE CAST("40050" AS INTEGER) >= ?',
    (since,),
).fetchone()[0]
g = c.execute(
    'SELECT COUNT(DISTINCT "40021") FROM group_msg_table WHERE CAST("40050" AS INTEGER) >= ?',
    (since,),
).fetchone()[0]
print("24h msgs", n, "groups", g)

# quick extract one message
import re
from pathlib import Path

row = c.execute(
    'SELECT rowid, "40021", "40090", "40050" FROM group_msg_table '
    'WHERE CAST("40050" AS INTEGER) >= ? ORDER BY CAST("40050" AS INTEGER) DESC LIMIT 1',
    (since,),
).fetchone()
print("meta", row)
conn = sqlite3.connect("file:data/decrypted/123456789/nt_msg.db?mode=ro", uri=True)
blob = conn.execute(
    'SELECT "40800" FROM group_msg_table WHERE rowid=?', (row[0],)
).fetchone()[0]
texts = []
for m in re.finditer(rb"[\x20-\x7e\xc2-\xf4][\x20-\x7e\x80-\xbf]{1,160}", bytes(blob)):
    try:
        t = m.group().decode("utf-8")
    except UnicodeDecodeError:
        continue
    if len(t) >= 2:
        texts.append(t)
print("texts", texts[:10])

gi = sqlite3.connect("file:data/decrypted/123456789/group_info.db?mode=ro", uri=True)
name = gi.execute(
    'SELECT "60007" FROM group_list WHERE CAST("60001" AS TEXT)=?', (str(row[1]),)
).fetchone()
print("group name", name)
