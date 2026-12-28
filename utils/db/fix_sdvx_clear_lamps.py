"""Set the clear lamps of the SOUND VOLTEX best scores right (EXCEED GEAR and NABLA).

The two games number the lamps differently, and scores of both were kept under the other's numbers: NABLA's
under version 6 while it still counted as that, and EXCEED GEAR's under version 7 when a card was carried over.
A MAXXIVE clear of EXCEED GEAR also stood over a UC or a PUC. modules/sdvx/lamps.py has the details; the work is
done by its repair_clear_lamps.

    python utils/db/fix_sdvx_clear_lamps.py            what would change, nothing is written
    python utils/db/fix_sdvx_clear_lamps.py --apply    backup, then change

Only the lamp (clear_type) of a best score changes. Running it again changes nothing more.
"""
import argparse
import sys
from importlib import util
from os import path

ROOT = path.join(path.dirname(path.abspath(__file__)), "..", "..")
sys.path.insert(0, ROOT)

from core_database import DB_FILE, get_db


def sdvx():
    # the file alone: importing it as modules.sdvx.lamps would load every game of the server first, and those need
    # the packages of the server (its .venv). This file needs none, so any Python 3 runs it.
    spec = util.spec_from_file_location("sdvx_lamps", path.join(ROOT, "modules", "sdvx", "lamps.py"))
    module = util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="change the lamps (a backup is written first)")
    args = parser.parse_args()

    if not path.exists(DB_FILE):
        raise SystemExit(f"ERROR: {DB_FILE} not found (run this from the server folder)")

    if args.apply:
        print("Backup written to", get_db().backup())
    changed = sdvx().repair_clear_lamps(apply=args.apply)
    if not args.apply:
        print("Nothing was changed. Run again with --apply to change them." if changed else "Nothing to change.")
    elif changed is not None:
        print(f"{changed} lamps changed.")
