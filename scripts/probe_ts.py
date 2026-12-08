import sqlite3
import time
from pathlib import Path

p = Path("data/decrypted/123456789/nt_msg.db")
c = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
mx, mn, cnt = c.execute(
    'SELECT MAX(CAST("40050" AS INTEGER)), MIN(CAST("40050" AS INTEGER)), COUNT(*) FROM group_msg_table'
).fetchone()
print("count", cnt, "min", mn, "max", mx)
print("now_s", int(time.time()), "now_ms", int(time.time() * 1000))
ts = mx if mx < 1e11 else mx / 1000
print("max as date", time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)))

for r in c.execute(
    'SELECT "40021","40020","40027","40050", typeof("40050"), length("40800") '
    'FROM group_msg_table ORDER BY CAST("40050" AS INTEGER) DESC LIMIT 5'
):
    print(r)

gi = sqlite3.connect("file:data/decrypted/123456789/group_info.db?mode=ro", uri=True)
for r in gi.execute('SELECT "60001","60007" FROM group_list LIMIT 8'):
    print("group", r)

# extract text from latest blobs
import re

for (blob,) in c.execute(
    'SELECT "40800" FROM group_msg_table ORDER BY CAST("40050" AS INTEGER) DESC LIMIT 3'
):
    data = bytes(blob or b"")
    texts = []
    for m in re.finditer(rb"[\x20-\x7e\xc2-\xf4][\x20-\x7e\x80-\xbf]{1,120}", data):
        try:
            t = m.group().decode("utf-8")
        except UnicodeDecodeError:
            continue
        if len(t) >= 2:
            texts.append(t)
    print("text", texts[:12])
