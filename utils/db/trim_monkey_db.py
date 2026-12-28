import sys
from os import path, stat

sys.path.insert(0, path.join(path.dirname(path.abspath(__file__)), "..", ".."))

from core_database import DB_FILE, get_db

db = get_db()

print("Backup written to", db.backup())

db.compact()  # so that the sizes below only differ by what is dropped
start_size = stat(DB_FILE).st_size

# Non-best tables for GITADORA and IIDX are not used in game
for table in ("guitarfreaks_scores", "drummania_scores", "iidx_scores"):
    db.drop_table(table)
    print("Dropped", table)

db.compact()
db.close()

end_size = stat(DB_FILE).st_size

print(f"{DB_FILE} {round((start_size - end_size) / 1024 / 1024, 2)} MiB trimmed")
