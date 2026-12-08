import sqlite3
import time
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

c = sqlite3.connect("file:data/decrypted/123456789/nt_msg.db?mode=ro", uri=True)
since = int(time.time()) - 3600
rows = c.execute(
    'SELECT rowid, "40021", "40090", "40050", length("40800") FROM group_msg_table '
    'WHERE CAST("40050" AS INTEGER) >= ? AND length("40800") > 80 '
    'ORDER BY CAST("40050" AS INTEGER) DESC LIMIT 5',
    (since,),
).fetchall()

out = Path("data/probe_blobs")
out.mkdir(parents=True, exist_ok=True)
for i, (rowid, gid, nick, ts, L) in enumerate(rows):
    blob = c.execute(
        'SELECT "40800" FROM group_msg_table WHERE rowid=?', (rowid,)
    ).fetchone()[0]
    data = bytes(blob)
    (out / f"blob_{i}.bin").write_bytes(data)
    print(i, "gid", gid, "nick", nick, "ts", ts, "len", L)
    print("hex", data[:80].hex())
    # printable utf-8 runs
    import re

    for m in re.finditer(rb"(?:[\x20-\x7e]{4,}|[\xe4-\xe9][\x80-\xbf]{2}(?:[\xe4-\xe9][\x80-\xbf]{2})+)", data):
        try:
            print("  str:", m.group().decode("utf-8"))
        except Exception:
            pass
