import sqlite3
from pathlib import Path

msg = sqlite3.connect("file:data/decrypted/123456789/nt_msg.db?mode=ro", uri=True)
gi = sqlite3.connect("file:data/decrypted/123456789/group_info.db?mode=ro", uri=True)

cols = [r[1] for r in gi.execute('PRAGMA table_info("group_list")')]
print("group_list cols", cols)
for r in gi.execute('SELECT * FROM group_list LIMIT 3'):
    print(r[:12])

# Is 40021 a group code present in group_list?
for gid in ["1105749440", "480214827", "6294412", "208294412"]:
    n = gi.execute('SELECT COUNT(*) FROM group_list WHERE CAST("60001" AS TEXT)=?', (gid,)).fetchone()[0]
    n2 = gi.execute('SELECT COUNT(*) FROM group_list WHERE CAST("60221" AS TEXT)=?', (gid,)).fetchone()[0]
    print(f"gid {gid}: in 60001={n}, in 60221={n2}")

# recent contact peer fields
for r in msg.execute(
    'SELECT "40021","40030","40027","40090","40010","40055" FROM recent_contact_v3_table LIMIT 15'
):
    print("rc", tuple(r))

# try read one 40800 carefully with rowid
import re

for rowid, blob in msg.execute(
    'SELECT rowid, "40800" FROM group_msg_table ORDER BY CAST("40050" AS INTEGER) DESC LIMIT 20'
):
    try:
        data = bytes(blob or b"")
    except Exception as e:
        print("bad", rowid, e)
        continue
    texts = []
    for m in re.finditer(rb"[\x20-\x7e\xc2-\xf4][\x20-\x7e\x80-\xbf]{1,160}", data):
        try:
            t = m.group().decode("utf-8")
        except UnicodeDecodeError:
            continue
        if len(t) >= 2:
            texts.append(t)
    if texts:
        print("ok", rowid, texts[:8])
