"""jubeat festo (L44 builds 2018-09-05 .. 2022-05-24): the requests of the service "local". The work is done by
JubeatGame (base.py); JubeatFestoGame below is what festo answers differently, and the version's settings are here.
Which profile a request gets is decided by the game version in its model (core_common: L44 2018-09-05 .. 2022-05-24
= 10). The service "lobby" is festo_lobby.py, "slocal" and "netlog" are festo_lab.py.

festo's modules have no suffix (gametop, not gametop_ave2). Apart from that it differs from beyond the Ave in the
nodes of the shop info and of the player data - jubeat.dll 2022-05-24: shop info parser sub_10164590, player parser
sub_100E84E0, gameend player sender sub_100EF8A0; the module tables (off_102BC5F0 gametop, off_102BC580 gameend,
off_102BC370 demodata, off_102BC710 lobby, off_102BC82C shopinfo, off_102BC7BC logger, off_102BC7F4 recommend,
off_102BC458 jbox, off_102BC2B0 lab) name the methods. No LIGHT CHAT; instead TUNE RUN courses, the festo dungeon, the
EMO shop, team battle, hike event, travel and stamp events. The scores (get_mdata, parser sub_100F2410), the save
(gameend.regist, tune sender sub_100EF040) and the lobby have the same nodes as beyond the Ave's. What bemaniutils'
festo serves - it runs on real cabinets - is the reference for which nodes are sent: like there, team_battle,
hike_event, travel, stamp and tip_list are served empty, which keeps those events off. The shop is below (SHOPS)."""
import datetime
import json
import os

from fastapi import APIRouter, Request

from core_common import E
from modules.jubeat.base import JubeatGame, _int, _weekly_music_node, music_db, official_news_node

# jubeat.dll registers every module but lobby (service "lobby") and lab (service "slocal") on the service "local"
router = APIRouter(prefix="/local", tags=["local"])
router.model_whitelist = ["L44"]

# The events of the version by type: whether the event is open. Type 15 is open in bemaniutils' festo too ("something
# to do with maintenance mode?"); none of the others is served here (they need event data this server does not have).
EVENTS = {5: False, 6: False, 15: True, 22: False, 23: False, 33: False, 101: False, 102: False, 103: False, 104: False, 105: False, 106: False, 107: False, 108: False, 109: False}
EVENT_STATUS_OPEN = 0x1  # the player's event state: 0x1 open, 0x2 completed

# jubility pickup songs: hot_music_list is 64 x s32 bit flags over music_info pos_index and the game rates the songs in
# it as "pick up" jubility, all others as "common". On the real network these are festo's own songs, so the list is
# built from data/10/music_db.json: every song that debuted in festo (version bit 14, music ids 90xxxxxx), by its
# pos_index. pos_index is numbered per data set - the Ultimix music_ulti.xml renumbers nearly every song - so the json
# has to be made from the music_info.xml the cabinets run (jubeat_l44_music_db.py takes the xml directly). A json
# without pos_index (an older file) falls back to bemaniutils' list, which fits the stock 2022-05-24 data only.
FESTO_DEBUT_VERSION = 14
HOT_MUSIC_LIST_STOCK = [0] * 37 + [-4194304, -2080769, -1, -17, -3, -33554433, -242, -268435473, 1073741823, -1073748992, 15] + [0] * 16
# Places among festo's own that its last music_info.xml leaves empty. A cabinet that has been given the songs of
# earlier years as well (omnimix) has 25 more songs of festo there: those that festo had and lost again, 90000025
# for one, which are not in the json. They are pick up songs too. The game takes the list only as far as it has the
# songs, so on the stock data these places count for nothing. (The places are those of the Rust server.)
FESTO_LOST_PLACES = (*range(1237, 1241), 1242, 1245, 1247, *range(1249, 1257), 1303, *range(1308, 1312), *range(1314, 1319))
_hot_music_cache = {}


def hot_music_list(game_version):
    """The 64 s32 of hot_music_list for the songs of data/<game version>/music_db.json."""
    cached = _hot_music_cache.get(game_version)
    if cached is None:
        bits, debut_at = [0] * 64, {}
        for song in music_db(game_version).values():
            if len(song) > 5 and song[5] is not None:
                debut_at[song[5]] = song[0]
                if song[0] == FESTO_DEBUT_VERSION and 0 <= song[5] < 64 * 32:
                    bits[song[5] // 32] |= 1 << (song[5] % 32)
        if not debut_at:
            bits = [bit & 0xFFFFFFFF for bit in HOT_MUSIC_LIST_STOCK]
        for place in FESTO_LOST_PLACES:
            # not where the json has a song of another version: then its places are not those of the stock data
            if debut_at.get(place, FESTO_DEBUT_VERSION) == FESTO_DEBUT_VERSION:
                bits[place // 32] |= 1 << (place % 32)
        cached = [bit - (1 << 32) if bit >= (1 << 31) else bit for bit in bits]
        _hot_music_cache[game_version] = cached
    return cached

# TUNE RUN courses: data/10/courses.json, the 52 courses of the 2022-05-24 data as bemaniutils' festo lists them
# ({id, name, course_type 1 permanent / 2 time based, clear_type 1 score per tune / 2 combined score / 3 hazard,
# difficulty, score, hard, hazard_type, music: 3 tunes, each a list of (music id, chart) the player picks from}).
# A time based course is always served as running until the end of next week.
COURSE_TYPE_TIME_BASED = 2
COURSE_STATUS_SEEN, COURSE_STATUS_PLAYED, COURSE_STATUS_CLEARED = 0x01, 0x02, 0x04
try:
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "10", "courses.json"), encoding="utf-8") as _f:
        COURSES = json.load(_f)
except (OSError, ValueError):
    COURSES = []


# The SHOP and emo, which is what its shops take. The game has no request of its own for them. It reads the shops and
# the kinds of emo from the info (shop info parser sub_10164590, each shop by sub_101665C0) and how much emo a player
# has from the player data (sub_100E84E0); when the play is over it says how much they have by then (sub_100DB6B0).
# Everything else is the game's own doing:
#   - After each tune it adds emo of the kind that its main shop takes (sub_1002D810): 5 for a clear, 1 more for the
#     first clear of a chart, 2 each for a full combo and an excellent. Somebody who has not played a tune yet gets 50
#     (sub_10059960). It counts up to 99,999. The main shop is the first one of type 1, else the first of type 2
#     (sub_100DBEE0).
#   - It takes the price from the purse and gives what was bought (sub_10042860, sub_100E34C0). What was bought comes
#     back with the save like everything else that the player has: the ticket below in info/bonus_tune_points.
#   - A shop that has nothing left for the player is shown dark and cannot be entered (sub_100412C0).
#   - Below the shops it has one of its own, emoSAPO, where emo of the kind of the type 2 shop can be given away
#     (sub_10166AE0). To the game that is the shop with the number 3, so no shop here may have that number.
# The game has room for 5 shops with 100 goods each and for 10 kinds of emo.
#
# Of the two shops that festo had from 2021-01-04 on, only emo MART is here, and all that it sells is the ticket for a
# BONUS TUNE: it adds 1000 to the BONUS TUNE gauge, which is one whole bonus tune, and can be bought again as long as
# the gauge is not above 20000 (sub_1003D980, sub_100E34C0). festo STORE, which sold songs, is left out.
EMO = 1  # the one kind of emo: the plain one. The game takes 0 for no kind at all and keeps a kind 3 of its own making.
EMO_PICTURE = 1  # EMO_01 in the game's tex_l44fo_emo_img.bin, the plain face
EMO_MOST = 99_999  # what the game counts up to
SHOP_TYPE_MART = 2  # the types as the game numbers them: 1 took the emo of the month, 3 events, 4 emoSAPO, 5 festo STORE
GOOD_TICKET = 7  # what can be bought (detail@type): 1 song, 2 title, 3 marker, 4 play background, 5 yubibell, 7 this ticket
SHOP_NEVER = 4_102_444_800_000  # when a shop closes, in ms: the first day of 2100
# Each shop: its number (never 3), its type, its sign (SPI_SHOP_002 in tex_l44fo_shop_img_00N.bin) and its goods:
# (number in that shop, what it is, which one - the game does not look at that for a ticket -, price in emo).
SHOPS = [
    {"id": 2, "type": SHOP_TYPE_MART, "picture": 2, "goods": [(1, GOOD_TICKET, 0, 200)]},
]


def _shop_nodes():
    # As sub_101665C0 reads them; the game refuses the whole info over a shop or a good with something missing.
    return [
        E.shop(
            E.tex_id(shop["picture"], __type="s32"),
            E("type", shop["type"], __type="u8"),
            E.emo_id(EMO, __type="s32"),
            E.priority(0, __type="s32"),
            E.etime(SHOP_NEVER, __type="u64"),
            E.item_list(
                *[
                    E.item(
                        E.priority(0, __type="s32"),
                        E.price(price, __type="s32"),
                        E.is_secret(False, __type="bool"),  # a good whose name and picture stay hidden until it is bought
                        E.detail(E.value(value, __type="s32"), type=str(sort)),
                        id=str(number),
                    )
                    for number, sort, value, price in shop["goods"]
                ]
            ),
            id=str(shop["id"]),
        )
        for shop in SHOPS
    ]


def _course_etime(course):
    """When a course ends, in ms: the end of next week for a time based one, 0 (never) for a permanent one."""
    if course["course_type"] != COURSE_TYPE_TIME_BASED:
        return 0
    today = datetime.date.today()
    end = datetime.datetime.combine(today - datetime.timedelta(days=today.weekday()) + datetime.timedelta(days=14), datetime.time())
    return int(end.timestamp()) * 1000


def _course_nodes():
    # shop info parser sub_10164590, course_list/course: the attributes and every child below are read
    return [
        E.course(
            E.difficulty(course["difficulty"], __type="s32"),
            E.etime(_course_etime(course), __type="u64"),
            E.name(course["name"], __type="str"),
            E.tune_list(
                *[
                    E.tune(
                        E.seq_list(
                            *[
                                E.seq(
                                    E.music_id(music_id, __type="s32"),
                                    E.difficulty(chart, __type="s32"),
                                    E.is_secret(False, __type="bool"),
                                )
                                for music_id, chart in charts
                            ]
                        ),
                        no=str(number),
                    )
                    for number, charts in enumerate(course["music"], start=1)
                ]
            ),
            E.clear(
                E.ex_option(
                    E.is_hard(bool(course.get("hard")), __type="bool"),
                    E.hazard_type(course.get("hazard_type", 0), __type="s32"),
                ),
                E.score(course.get("score", 0), __type="s32"),
                E.reward_list(),
                type=str(course["clear_type"]),
            ),
            release_code="2022052400",
            version_id="0",
            id=str(course["id"]),
            course_type=str(course["course_type"]),
        )
        for course in COURSES
    ]


class JubeatFestoGame(JubeatGame):
    """festo's answers where they differ from beyond the Ave's (JubeatGame)."""

    MODULE_SUFFIX = ""

    def global_info(self, game_version):
        # The lists are 64 x s32 bit flags over music_info pos_index (16 x s32 for markers and themes): every song,
        # marker and theme allowed, nothing censored, no song shared or added by the server.
        return E.info(
            E.event_info(*[E.event(E.state(1 if enabled else 0, __type="u8"), type=str(event_type)) for event_type, enabled in EVENTS.items()]),
            E.genre_def_music(),
            E.black_jacket_list([0] * 64, __type="s32"),
            E.white_music_list([-1] * 64, __type="s32"),
            E.white_marker_list([-1] * 16, __type="s32"),
            E.white_theme_list([-1] * 16, __type="s32"),
            E.open_music_list([0] * 64, __type="s32"),
            E.shareable_music_list([0] * 64, __type="s32"),
            E.hot_music_list(hot_music_list(game_version), __type="s32"),
            E.jbox(
                E.point(0, __type="s32"),
                E.emblem(E.normal(E.index(2, __type="s16")), E.premium(E.index(1, __type="s16"))),
            ),
            E.born(E.status(0, __type="s8"), E.year(0, __type="s16")),
            E.konami_logo_50th(E.is_available(True, __type="bool")),
            E.expert_option(E.is_available(True, __type="bool")),
            E.all_music_matching(E.is_available(True, __type="bool")),
            E.department(E.shop_list(*_shop_nodes())),
            E.question_list(),
            E.course_list(*_course_nodes()),
            E.share_music(),
            _weekly_music_node(game_version),
            E.add_default_music_list([0] * 64, __type="s32"),
            E.team_battle(),
            # The kinds of emo. Each needs its picture and is_exchange, which would keep the game from adding to a
            # kind and from taking from it (sub_100DAD90, sub_100DAD50).
            E.emo_list(E.emo(E.tex_id(EMO_PICTURE, __type="s32"), E.is_exchange(False, __type="bool"), id=str(EMO))),
            E.hike_event(),
            E.tip_list(),
            E.travel(),
            E.stamp(),
        )

    def shop_nodes(self):
        return [E.tax_phase(1, __type="u8")]  # read when present, 1..3 (shopinfo receiver sub_10162040)

    def player_event_nodes(self, profile):
        return [E.event(E.state(EVENT_STATUS_OPEN if enabled else 0, __type="u8"), type=str(event_type)) for event_type, enabled in EVENTS.items()]

    def player_nodes(self, profile):
        # The player parser (sub_100E84E0) reads these after the shared nodes. course_list carries the status of every
        # course (seen / played / cleared bits) and the category_list the categories of the TUNE RUN select.
        # emo_list is how much the player has of each kind of emo: the game refuses the login unless there is exactly
        # one entry for each kind that the info names. department has an is_new for every shop, which the game
        # insists on; it puts a mark on a shop of type 1 or 3 (sub_100412C0).
        dungeon = profile.get("festo_dungeon") or {}
        status = profile.get("course_status") or {}
        emo = profile.get("emo") or {}
        return [
            E.rivallist(),
            E.lab_edit_seq(count="0"),
            official_news_node(profile),
            E.history(count="0"),
            E.emo_list(E.emo(E.num(int(emo.get(str(EMO), 0)), __type="s32"), id=str(EMO))),
            E.course_list(
                *[E.course(E.status(int(status.get(str(course["id"]), 0)), __type="s8"), id=str(course["id"])) for course in COURSES],
                E.category_list(*[E.category(E.is_display(True, __type="bool"), id=str(category)) for category in range(1, 7)]),
            ),
            E.department(E.shop_list(*[E.shop(E.is_new(False, __type="bool"), id=str(shop["id"])) for shop in SHOPS])),
            E.stamp(E.sheet_list()),
            E.festo_dungeon(
                E.phase(int(dungeon.get("phase", 0)), __type="s32"),
                E.clear_flag(int(dungeon.get("clear_flag", 0)), __type="s32"),
            ),
        ]

    def save_player_nodes(self, profile, player):
        # gameend.regist's data/player: course_list/course@id/status (seen, played) and select_course@id/is_cleared
        # for the course of this credit, festo_dungeon/phase and clear_flag
        status = profile.setdefault("course_status", {})
        for course in player.findall("course_list/course"):
            if course.get("id") is not None:
                status[course.get("id")] = (int(status.get(course.get("id"), 0)) | _int(course, "status")) & 0x07
        select_course = player.find("select_course")
        if select_course is not None and select_course.get("id") is not None and _int(select_course, "is_cleared"):
            status[select_course.get("id")] = int(status.get(select_course.get("id"), 0)) | COURSE_STATUS_CLEARED
        dungeon = player.find("festo_dungeon")
        if dungeon is not None:
            profile["festo_dungeon"] = {"phase": _int(dungeon, "phase"), "clear_flag": _int(dungeon, "clear_flag")}
        # emo_list/emo@id/num: what is in the purse by now, earned and spent in this play included. The game does the
        # sums, and this is where they are kept. With it come lists of what was earned for what and spent on what
        # (get_list, use_list, department/item_list), which nothing here needs.
        for kind in player.findall("emo_list/emo"):
            if kind.find("num") is not None and (kind.get("id") or "").isdigit() and int(kind.get("id")) > 0:
                purse = profile.setdefault("emo", {})
                if str(int(kind.get("id"))) in purse or len(purse) < 10:
                    purse[str(int(kind.get("id")))] = min(max(_int(kind, "num"), 0), EMO_MOST)


game = JubeatFestoGame(lightchat_maps={})  # festo has no LIGHT CHAT


@router.post("/{gameinfo}/shopinfo/regist")
async def shopinfo_regist(request: Request):
    return await game.shopinfo_regist(request)


@router.post("/{gameinfo}/gametop/get_info")
async def gametop_get_info(request: Request):
    return await game.gametop_get_info(request)


@router.post("/{gameinfo}/gametop/regist")
async def gametop_regist(request: Request):
    return await game.gametop_regist(request)


@router.post("/{gameinfo}/gametop/get_pdata")
async def gametop_get_pdata(request: Request):
    return await game.gametop_get_pdata(request)


@router.post("/{gameinfo}/gametop/get_mdata")
async def gametop_get_mdata(request: Request):
    return await game.gametop_get_mdata(request)


@router.post("/{gameinfo}/gametop/get_meeting")
async def gametop_get_meeting(request: Request):
    return await game.gametop_get_meeting(request)


@router.post("/{gameinfo}/gameend/regist")
async def gameend_regist(request: Request):
    return await game.gameend_regist(request)


@router.post("/{gameinfo}/gameend/final")
async def gameend_final(request: Request):
    return await game.gameend_final(request)


@router.post("/{gameinfo}/recommend/get_recommend")
async def recommend_get_recommend(request: Request):
    return await game.recommend_get_recommend(request)


@router.post("/{gameinfo}/demodata/get_info")
async def demodata_get_info(request: Request):
    return await game.demodata_get_info(request)


@router.post("/{gameinfo}/demodata/get_jbox_list")
async def demodata_get_jbox_list(request: Request):
    return await game.demodata_get_jbox_list(request)


@router.post("/{gameinfo}/demodata/get_news")
async def demodata_get_news(request: Request):
    return await game.demodata_get_news(request)


@router.post("/{gameinfo}/demodata/get_data")
async def demodata_get_data(request: Request):
    return await game.demodata_get_data(request)


@router.post("/{gameinfo}/demodata/get_hitchart")
async def demodata_get_hitchart(request: Request):
    return await game.demodata_get_hitchart(request)


@router.post("/{gameinfo}/logger/report")
async def logger_report(request: Request):
    return await game.logger_report(request)


@router.post("/{gameinfo}/jbox/get_list")
async def jbox_get_list(request: Request):
    return await game.jbox_get_list(request)


@router.post("/{gameinfo}/jbox/get_agreement")
async def jbox_get_agreement(request: Request):
    return await game.jbox_get_agreement(request)
