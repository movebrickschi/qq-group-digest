import re
import sqlite3
import time
from pathlib import Path

p = Path("data/decrypted/123456789/nt_msg.db")
conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
conn.row_factory = sqlite3.Row

now = int(time.time() * 1000)
since = now - 24 * 3600 * 1000

rows = conn.execute(
    'SELECT "40021","40020","40027","40050","40090", length("40800") AS L '
    'FROM group_msg_table WHERE CAST("40050" AS INTEGER) >= ? '
    'ORDER BY CAST("40050" AS INTEGER) DESC LIMIT 5',
    (since,),
).fetchall()
print("recent sample:")
for r in rows:
    print(dict(r))

n = conn.execute(
    'SELECT COUNT(*) FROM group_msg_table WHERE CAST("40050" AS INTEGER) >= ?',
    (since,),
).fetchone()[0]
print("msgs in 24h", n)

g = conn.execute(
    'SELECT COUNT(DISTINCT "40021") FROM group_msg_table WHERE CAST("40050" AS INTEGER) >= ?',
    (since,),
).fetchone()[0]
print("groups in 24h", g)

cols = [r[1] for r in conn.execute("PRAGMA table_info(recent_contact_v3_table)")]
print("recent cols", cols)
for r in conn.execute(
    'SELECT "40021","40030","40027","40090","40010","40055" FROM recent_contact_v3_table LIMIT 10'
):
    print(r)

for (blob,) in conn.execute(
    'SELECT "40800" FROM group_msg_table WHERE CAST("40050" AS INTEGER) >= ? '
    'ORDER BY CAST("40050" AS INTEGER) DESC LIMIT 5',
    (since,),
):
    if not blob:
        print("empty")
        continue
    data = bytes(blob)
    texts = []
    for m in re.finditer(
        rb"[\x20-\x7e\xc2-\xf4][\x20-\x7e\x80-\xbf]{1,120}", data
    ):
        try:
            t = m.group().decode("utf-8")
        except UnicodeDecodeError:
            continue
        if len(t) >= 2:
            texts.append(t)
    print("extracted", texts[:10])

# group_info without loading fts
gi = Path("data/decrypted/123456789/group_info.db")
gconn = sqlite3.connect(f"file:{gi}?mode=ro", uri=True)
tables = [
    r[0]
    for r in gconn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
    )
]
print("group_info tables", tables)
for t in tables:
    if "fts" in t.lower() or t.startswith("sqlite_"):
        continue
    try:
        cols = [r[1] for r in gconn.execute(f'PRAGMA table_info("{t}")')]
        n = gconn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
        print(f"  {t}: {n} cols={cols[:15]}")
        if n:
            print("   sample", gconn.execute(f'SELECT * FROM "{t}" LIMIT 1').fetchone()[:8])
    except Exception as e:
        print(f"  {t}: ERR {e}")
