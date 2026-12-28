import argparse
import sys
from os import path, stat

sys.path.insert(0, path.join(path.dirname(path.abspath(__file__)), "..", ".."))

from core_database import DB_FILE, get_db, where


def delete_scores(user_id, game):
    for scores in (f"{game}_scores_best", f"{game}_scores", f"{game}_profile"):
        if db.table(scores).search((where(f"{game}_id") == user_id)):
            db.table(scores).remove((where(f"{game}_id") == user_id))


# special case
def delete_gitadora_scores(user_id):
    for scores in (
        "guitarfreaks_scores_best",
        "drummania_scores_best",
        "guitarfreaks_scores",
        "drummania_scores",
        "gitadora_profile",
    ):
        if db.table(scores).search((where("gitadora_id") == user_id)):
            db.table(scores).remove((where("gitadora_id") == user_id))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("-g", "--game", help="ex: ddr, gitadora, iidx", required=True)
    parser.add_argument("-i", "--user_id", help="ex: 12345678", required=True)
    args = parser.parse_args()

    infile = DB_FILE

    db = get_db()
    print("Backup written to", db.backup())

    db.compact()  # so that the sizes below only differ by what is removed
    start_size = stat(infile).st_size

    game = args.game.lower()
    user_id = int(args.user_id.replace("-", ""))
    if game == "gitadora":
        delete_gitadora_scores(user_id)
    else:
        delete_scores(user_id, game)

    db.compact()
    db.close()

    end_size = stat(infile).st_size

    print(f"{infile} {round((start_size - end_size) / 1024 / 1024, 2)} MiB trimmed")
