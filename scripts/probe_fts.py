import re
import sqlite3
import time

c = sqlite3.connect("file:data/decrypted/123456789/group_msg_fts.db?mode=ro", uri=True)
tables = [
    r[0]
    for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
]
print("tables", tables)
for t in tables:
    if t.startswith("sqlite_"):
        continue
    try:
        cols = [r[1] for r in c.execute(f'PRAGMA table_info("{t}")')]
        n = c.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
        print(t, n, cols[:12])
        if n and "fts" not in t.lower():
            print(" sample", c.execute(f'SELECT * FROM "{t}" LIMIT 1').fetchone()[:6])
    except Exception as e:
        print(t, "ERR", e)

# Try reading recent msgs from nt_msg without 40800, then per-rowid blob
msg_path = "data/decrypted/123456789/nt_msg.db"
since = int(time.time()) - 6 * 3600
meta = sqlite3.connect(f"file:{msg_path}?mode=ro", uri=True)
rows = meta.execute(
    'SELECT rowid, "40021", "40020", "40027", "40050", "40090" '
    'FROM group_msg_table WHERE CAST("40050" AS INTEGER) >= ? '
    'ORDER BY CAST("40050" AS INTEGER) DESC LIMIT 30',
    (since,),
).fetchall()
print("meta rows", len(rows))
ok = 0
for rowid, gid, sid, peer, ts, nick in rows:
    try:
        conn = sqlite3.connect(f"file:{msg_path}?mode=ro", uri=True)
        blob = conn.execute(
            'SELECT "40800" FROM group_msg_table WHERE rowid=?', (rowid,)
        ).fetchone()
        conn.close()
        data = bytes((blob or [b""])[0] or b"")
        texts = []
        for m in re.finditer(rb"[\x20-\x7e\xc2-\xf4][\x20-\x7e\x80-\xbf]{1,160}", data):
            try:
                t = m.group().decode("utf-8")
            except UnicodeDecodeError:
                continue
            if len(t) >= 2:
                texts.append(t)
        if texts:
            ok += 1
            print(gid, ts, nick, texts[:5])
    except Exception as e:
        print("fail", rowid, e)
print("ok", ok, "/", len(rows))
