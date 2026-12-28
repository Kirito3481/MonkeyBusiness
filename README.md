# MonkeyBusiness

Experimental e-amuse server intended for testing hacks, also usable by players

## Usage

Run [start.bat (Windows)](start.bat) or [start.sh (Linux, MacOS)](start.sh)

[web interface](https://github.com/drmext/BounceTrippy/releases), [score import](utils/db)

The web interface and the web api of the games show every player's card number and PIN. They answer the computer the server runs on; other computers are listed in `web_allowed` in [config.py](config.py).

Player data is saved in `db.sqlite3`. A `db.json` from an older version is imported automatically on the first start and kept as a backup ([details and tools](utils/db)).

## Playable Games
- IIDX 18-20, 29-33 (Online Arena/BPL support)
- DDR A20P, A3, WORLD (OmniMIX/GF, BPL, and [Fake PFREE](https://github.com/drmext/BemaniPatcher/blob/nopr/ddra3.html#L133) support)
- GD 6-10 DELTA (Battle Mode support)
- DRS
- Nostalgia Op.3
- SOUND VOLTEX EXCEED GEAR
- pop'n music Jam & Fizz
- jubeat festo
- jubeat beyond the Ave.

**Note**: Playable means settings/scores *should* save and load. Events are not implemented.

## Troubleshooting

- Delete [or fix](start.bat#L9) `/.venv` if the server folder is moved or python is upgraded

- DRS, GD, NOST, and SDVX require mdb xml files copied to the server folder

- **URL Slash 1 (On)** [may still be required in rare cases](modules/__init__.py#L46)

- **URL Slash 0 (Off)** may be required in other cases

- When initially creating a DDR profile, complete an entire credit without pfree hacks
