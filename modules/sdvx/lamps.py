"""The clear lamps of SOUND VOLTEX: what the numbers of EXCEED GEAR and NABLA stand for, and the repair of the kept ones.

Nothing here needs the web server: utils/db/fix_sdvx_clear_lamps.py loads this file alone, with whatever Python is
at hand, so it imports the database and nothing else of the server. base.py takes what it needs from here.
"""
import math

from core_database import get_db, where

# clear_type as the game sends it in sv_save_m and reads it in sv_load_m: 1 played, 2 clear, 3 excessive clear, then
#   EXCEED GEAR  4 UC, 5 PUC, 6 MAXXIVE clear   (MAXXIVE came in 2025 and took the next free number)
#   NABLA        4 MAXXIVE clear, 5 UC, 6 PUC
# so in EXCEED GEAR the higher number is not always the better lamp: MAXXIVE is below UC. (Known from what other
# servers for the two versions write about it, not read out of soundvoltex.dll.)
# Below a lamp is counted by its place from the lowest, which is NABLA's number for it.
MAXXIVE, UC, PUC = 4, 5, 6
CLEAR_ORDER = {6: (0, 1, 2, 3, 6, 4, 5)}  # game version -> its numbers from the lowest lamp to the highest
MAX_SCORE = 10000000  # the score of a PUC and of nothing else


def clear_rank(number, game_version):
    """The lamp of a clear_type number of that game version."""
    order = CLEAR_ORDER.get(game_version)
    return order.index(number) if order is not None and number in order else number


def clear_number(lamp, game_version):
    """The clear_type number that game version has for a lamp."""
    order = CLEAR_ORDER.get(game_version)
    return order[lamp] if order is not None and 0 <= lamp < len(order) else lamp


def better_clear(a, b, game_version):
    """The better lamp of two clear_type numbers of that game version."""
    return max(a, b, key=lambda number: clear_rank(number, game_version))


# Not every score kept for version 6 is in EXCEED GEAR's numbers. Until 2026-09 NABLA counted as version 6 too and
# its plays were kept there in its own numbers, and the best lamp was the higher number whatever it stood for, so
# that the MAXXIVE clear of EXCEED GEAR (6) stood over a UC and a PUC. Scores carried over to version 7 took those
# numbers along as they were. What a number stands for can still be told:
#   a play of the log (sdvx_scores)      by what was played: a PUC has the full score, a UC no error
#   a kept best score (sdvx_scores_best) by its score and, where that leaves two readings, by the plays behind it
# The carry-over reads the lamps of version 6 so, and repair_clear_lamps sets right what is kept already.


def played_clear(play):
    """The lamp a play of the log earned. None when it fits neither game's numbers, or does not tell."""
    number, game_version = play["clear_type"], play["game_version"]
    if game_version != 6 or not MAXXIVE <= number <= PUC:
        return number  # NABLA's numbers are the lamps, and so are the numbers below MAXXIVE in both games
    errors = play.get("error")
    if play["score"] >= MAX_SCORE:
        return PUC if number != 4 else None  # 5 in EXCEED GEAR, 6 in NABLA
    if number == 5:
        return UC if not errors else None  # NABLA's: the PUC of EXCEED GEAR has the full score
    if number == 6:
        return MAXXIVE if errors != 0 else None  # EXCEED GEAR's: the PUC of NABLA has the full score
    if errors is None:
        return None
    return UC if errors == 0 else MAXXIVE  # 4: the UC of EXCEED GEAR or the MAXXIVE clear of NABLA


def best_played_clears(plays):
    """{(music_id, music_type): the best lamp among these plays of the log}"""
    best = {}
    for play in plays:
        lamp = played_clear(play)
        if lamp is not None:
            chart = (play["music_id"], play["music_type"])
            best[chart] = max(best.get(chart, 0), lamp)
    return best


def kept_clear(row, proof):
    """The lamp a kept best score of version 6 or 7 stands for. proof: the best lamp of the plays behind it as the
    log has them (best_played_clears), None when the log has none."""
    number, game_version = row["clear_type"], row["game_version"]
    if not MAXXIVE <= number <= PUC:
        return number
    if row["score"] >= MAX_SCORE:
        return PUC
    if number == 5:
        return UC  # NABLA's: the PUC of EXCEED GEAR has the full score
    # 4 is the MAXXIVE clear of NABLA or the UC of EXCEED GEAR. 6 is the MAXXIVE clear of EXCEED GEAR, which the
    # old comparison let stand over a UC. The log decides; where it cannot, the number is read as its version's
    # (a 6 of NABLA without the full score is no PUC: it was carried over from EXCEED GEAR).
    if proof in (MAXXIVE, UC):
        return proof
    return UC if (game_version, number) == (6, 4) else MAXXIVE


def _fits_no_numbers(play):
    """A play of the log with a lamp from MAXXIVE up that cannot be what its number says in either game."""
    if play["game_version"] == 6:
        return played_clear(play) is None
    number, errors, full = play["clear_type"], play.get("error"), play["score"] >= MAX_SCORE
    return (number == MAXXIVE and errors == 0) or (number == UC and (bool(errors) or full)) or (number == PUC and not full)


def repair_clear_lamps(apply=False, log=print):
    """Set the lamps of the kept best scores of versions 6 and 7 right: those that are in the other game's numbers
    and those that hide a better lamp (see above). Nothing but clear_type changes, and nothing at all without
    apply. Returns the number of best scores whose lamp is (or would be) changed, None when it refuses to apply."""
    db = get_db()
    best, played = db.table("sdvx_scores_best"), db.table("sdvx_scores")
    rows_of = {}
    for row in best.search(where("game_version").one_of([6, 7])):
        rows_of.setdefault(row["sdvx_id"], []).append(row)

    changes, telling, odd = [], 0, 0
    for sdvx_id, rows in rows_of.items():
        plays = [play for play in played.search(where("sdvx_id") == sdvx_id) if play.get("game_version") in (6, 7)]
        for play in plays:
            if MAXXIVE <= play["clear_type"] <= PUC:
                telling += 1
                odd += _fits_no_numbers(play)
        # Version 7 holds what was played in it and what the card brought along from version 6: what it had played
        # there until it came to version 7. (For a card that has no play in version 7 that moment is not known:
        # all its plays of version 6 count.)
        arrival = min((play.get("timestamp", 0) for play in plays if play["game_version"] == 7), default=math.inf)
        proof = {
            6: best_played_clears(play for play in plays if play["game_version"] == 6),
            7: best_played_clears(
                play for play in plays if play["game_version"] == 7 or play.get("timestamp", 0) < arrival
            ),
        }
        for row in rows:
            game_version = row["game_version"]
            lamp = kept_clear(row, proof[game_version].get((row["music_id"], row["music_type"])))
            number = clear_number(lamp, game_version)
            if number != row["clear_type"]:
                changes.append((row, number))

    log(f"{sum(map(len, rows_of.values()))} best scores of versions 6 and 7, of {len(rows_of)} players")
    log(f"{telling} plays in the log with a lamp from MAXXIVE up, {odd} of them fit neither game's numbers")
    for game_version in (6, 7):
        kinds = {}
        for row, number in changes:
            if row["game_version"] == game_version:
                kinds[row["clear_type"], number] = kinds.get((row["clear_type"], number), 0) + 1
        detail = ", ".join(f"{old} to {new}: {count}" for (old, new), count in sorted(kinds.items()))
        log(f"version {game_version}: {sum(kinds.values())} lamps to change" + (f" ({detail})" if detail else ""))

    if not apply:
        return len(changes)
    if odd > max(5, telling // 50):
        # the log is the proof for every change: when it does not fit what is known of the numbers, that is wrong
        log("Too many plays fit neither game's numbers: nothing was changed.")
        return None
    with db.transaction():
        for row, number in changes:
            best.update({"clear_type": number}, doc_ids=[row.doc_id])
    return len(changes)
