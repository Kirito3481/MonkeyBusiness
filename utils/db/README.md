# Database Utilities

Player data is stored in `db.sqlite3` in the server folder.

A `db.json` from an older version is imported automatically when the server starts and there is no `db.sqlite3` yet
(or only one without any record). Every record keeps its id and is compared with the json after the import.
The json file is not changed and not read again afterwards; keep it as a backup.

- Backup or move the data: stop the server and copy `db.sqlite3`. If there is a `db.sqlite3-wal` next to it, the
  server was not shut down but killed: copy that file too, or start and stop the server once first.

- Start over: remove `db.sqlite3` and `db.json` (a `db.json` left in the folder would be imported again).

**Stop the server and backup db.sqlite3 before using these scripts**

Run them from the server folder, as in the examples.

## Look at or edit the data

### [core_database.py](../../core_database.py)

- `python core_database.py info` lists the tables and how many records each holds

- `python core_database.py export db_export.json` writes everything as a json file (the old db.json layout)

- `python core_database.py import db_export.json` rebuilds db.sqlite3 from such a file (the previous db.sqlite3 is kept as `db.sqlite3.<time>.bak`)

To fix a record by hand: export, edit the json file, import.

## Shrink DB

### [trim_monkey_db.py](trim_monkey_db.py) 

This deletes unused Gitadora and IIDX non-best scores, which can drastically reduce the size of db.sqlite3 in a multiuser environment. A backup (`db_<time>.sqlite3`) is written first.

Example:
`python utils\db\trim_monkey_db.py`

## Score Import

Instructions:

1. Enable `EA Automap` and `EA Netdump` in spicecfg

1. Boot the game on the source network to export

1. Card in on the source profile to export (all the way to music select menu)

1. Exit the game

1. Disable `EA Automap` and `EA Netdump` in spicecfg

1. Run the corresponding import script

### [import_ddr_spice_automap.py](import_ddr_spice_automap.py)

Example: `python utils\db\import_ddr_spice_automap.py --automap_xml automap_0.xml --version 3 --monkey_db db.sqlite3 --ddr_id 12345678`

- `--version` 1 for A20P, 2 for A3, 3 for WORLD (automap source version, not destination)

- `--ddr_id` destination profile in db.sqlite3

### [import_iidx_spice_automap.py](import_iidx_spice_automap.py)

Example: `python utils\db\import_iidx_spice_automap.py --automap_xml automap_0.xml --version 30 --monkey_db db.sqlite3 --iidx_id 12345678`

- `--version` must match the source export version (27+ supported)

- `--iidx_id` destination profile in db.sqlite3