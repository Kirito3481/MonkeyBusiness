"""Players for jubeat's online matching who are not real.

The game has none. But once the server has told cabinets about each other, they talk directly over UDP, and nothing
there is secret. So the server can join a room as a guest just like any cabinet would, and the game does not notice
a difference. No game file is changed.

- the packets:   the format of what the cabinets send each other
- Link:          the connection to the host of a room
- Member:        what players in a room share with each other
- Performer:     how a CPU plays
- invite():      sends CPUs to a room when its host has waited long enough for real players

A CPU plays the song and the chart of the host. The server does not have the charts: whenever the host tells that it
has dealt with a note, the CPU plays the same note with a timing of its own. So its notes show up slightly after the
host's, and when the host leaves, the CPU leaves too.

Each CPU has a thread of its own while it is in a room. What belongs to the lobby (who may still come, when to start)
stays in base.py and is reached through the `lobby` object that invite() is given.
"""
import os
import socket
import struct
import threading
import time
from collections import namedtuple

_M64 = (1 << 64) - 1


class Dice:
    """A series of random numbers that only depends on where it starts (xorshift64*)."""

    def __init__(self, seed):
        self.state = (seed | 1) & _M64

    def roll(self, sides):
        """Returns a number below `sides`."""
        state = self.state
        state ^= state >> 12
        state ^= (state << 25) & _M64
        state ^= state >> 27
        self.state = state
        return ((((state * 0x2545F4914F6CDD1D) & _M64) >> 32) * sides) >> 32


def random_number():
    return int.from_bytes(os.urandom(8), "little")


# ====================================================================================================
# the packets that jubeat's cabinets send each other over UDP
# ====================================================================================================
# Each starts with a header of 24 bytes. Numbers are little-endian unless stated otherwise:
#    0  "L44" and a zero
#    4  length of the whole packet, big-endian
#    6  checksum over the packet with zeros here, big-endian
#    8  address and port that the packet is for
#   14  1
#   15  lane
#   16  address and port of the sender
#   22  sequence number, for each receiver of the sender's
# Cabinets believe the sender's address in the header, not the one that the packet really came from.
# An address is (ip as text, port) everywhere in this file, and a time (`now`) or a time span is in milliseconds.
PACKET_MAGIC = b"L44\0"
PACKET_VERSION = 1
PACKET_HEADER = 24
LOOSE = 0x80  # set in the lane of packets that belong to no connection; the rest of the lane is the player's number


def _checksum(data):
    """CRC-16 as in X.25."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0x8408 if crc & 1 else 0)
    return crc ^ 0xFFFF


def _address_bytes(address):
    return socket.inet_aton(address[0]) + struct.pack("<H", address[1])


def write_packet(sender, to, lane, sequence, payload):
    length = PACKET_HEADER + len(payload)
    packet = bytearray(PACKET_MAGIC)
    packet += struct.pack(">HH", length, 0)
    packet += _address_bytes(to)
    packet += bytes((PACKET_VERSION, lane))
    packet += _address_bytes(sender)
    packet += struct.pack("<H", sequence)
    packet += payload
    packet[6:8] = struct.pack(">H", _checksum(packet))
    return bytes(packet)


def read_packet(packet):
    """Returns (sender, lane, payload), or None for packets that are damaged or not from jubeat."""
    if len(packet) < PACKET_HEADER:
        return None
    header = packet[:PACKET_HEADER]
    if not header.startswith(PACKET_MAGIC) or struct.unpack(">H", header[4:6])[0] != len(packet) or header[14] != PACKET_VERSION:
        return None
    blank = bytearray(packet)
    blank[6:8] = b"\0\0"
    if struct.pack(">H", _checksum(blank)) != header[6:8]:
        return None
    sender = (socket.inet_ntoa(header[16:20]), struct.unpack("<H", header[20:22])[0])
    return sender, header[15], bytes(packet[PACKET_HEADER:])


# ====================================================================================================
# Link: the connection between a guest and the host of a room, from the side of the guest
# ====================================================================================================
# It carries a stream of bytes both ways. Only one packet is under way in each direction until the other side has
# confirmed it. The payload of its packets starts with their kind. At 4 is their length (u16), and either the key of
# the room (12 bytes) is at 8 with a number (u32) at 20, or there is a sequence number (u16) at 6.
LINK_CONNECT = 0x90
LINK_REFUSED = 0x91
LINK_ACCEPTED = 0x92  # with the number that the host has given to the guest
LINK_ESTABLISHED = 0x93
LINK_CONFIRM = 0x94
LINK_DATA = 0x95  # with the length of the data that follows, or zero to see whether the other side is still there
LINK_DATA_RECEIVED = 0x96
LINK_CLOSE = 0x97

LINK_DATA_START = 24
LINK_DATA_MAX = 456  # most data in one packet

LINK_RESEND = 500
LINK_GIVE_UP = 8000  # the game itself already gives up after 2.5 seconds
LINK_IDLE = 4000  # how long a connection may be silent before making sure that the host is still there

CONNECTING, ACCEPTED, ESTABLISHED, CLOSED = range(4)


class Link:
    def __init__(self, key, now):
        self.key = bytes(key)
        self.state = CONNECTING
        self.number = 0  # given by the host
        self.unanswered = None  # something that the host has to react to: [payload, first sent, last sent]
        self.queue = bytearray()  # data that still has to be sent
        self.sent = 0
        self.received = 0
        self.incoming = bytearray()  # data that nobody has taken yet
        self.last_heard = now
        self.outgoing = []  # packets that are ready to be sent
        self._request(self._control(LINK_CONNECT), now)

    def send(self, data):
        self.queue += data

    def close(self):
        if self.state != CLOSED:
            self.outgoing.append(self._control(LINK_CLOSE))
            self.state = CLOSED

    def receive(self, payload, now):
        """Takes a packet from the host."""
        if not payload:
            return
        kind = payload[0]
        if kind == LINK_REFUSED and self.state == CONNECTING:
            self.state = CLOSED
        elif kind == LINK_ACCEPTED and self.state == CONNECTING and len(payload) > 20:
            self.number = payload[20]
            self.state = ACCEPTED
            self._request(self._control(LINK_CONFIRM), now)
        elif kind == LINK_ESTABLISHED and self.state == ACCEPTED:
            self.state = ESTABLISHED
            self.unanswered = None
            self.last_heard = now
        elif kind == LINK_DATA and self.state == ESTABLISHED:
            self._receive_data(payload, now)
        elif kind == LINK_DATA_RECEIVED and self.state == ESTABLISHED and len(payload) >= 8 and payload[6:8] == struct.pack("<H", self.sent):
            self.unanswered = None
            self.last_heard = now
        elif kind == LINK_CLOSE and len(payload) >= 20 and payload[8:20] == self.key:
            self.state = CLOSED

    def _receive_data(self, payload, now):
        if len(payload) < LINK_DATA_START:
            return
        sequence = struct.unpack("<H", payload[6:8])[0]
        length = struct.unpack("<I", payload[20:24])[0]
        if sequence == (self.received + 1) & 0xFFFF:
            data = payload[LINK_DATA_START:]
            if len(data) < length:
                return
            self.incoming += data[:length]
            self.received = sequence
        self.last_heard = now
        # If it is an old one, the host has missed the last confirmation.
        if sequence == self.received:
            confirmation = bytearray(16)
            confirmation[0] = LINK_DATA_RECEIVED
            confirmation[4] = 16
            confirmation[6:8] = struct.pack("<H", sequence)
            self.outgoing.append(bytes(confirmation))

    def poll(self, now):
        """Returns the packets that should be sent by now."""
        if self.state == ESTABLISHED and self.unanswered is None:
            if self.queue or now - self.last_heard > LINK_IDLE:
                self._request(self._next_data(), now)
        if self.state != CLOSED and self.unanswered is not None:
            if now - self.unanswered[1] > LINK_GIVE_UP:
                self.close()
            elif now - self.unanswered[2] > LINK_RESEND:
                self.unanswered[2] = now
                self.outgoing.append(self.unanswered[0])
        outgoing, self.outgoing = self.outgoing, []
        return outgoing

    def _next_data(self):
        length = min(len(self.queue), LINK_DATA_MAX)
        packet = bytearray(self._control(LINK_DATA))
        size = max(-(-(LINK_DATA_START + length) // 16) * 16, 32)
        packet += bytes(size - len(packet))
        packet[4:6] = struct.pack("<H", size)
        self.sent = (self.sent + 1) & 0xFFFF
        packet[6:8] = struct.pack("<H", self.sent)
        packet[20:24] = struct.pack("<I", length)
        packet[LINK_DATA_START:LINK_DATA_START + length] = self.queue[:length]
        del self.queue[:length]
        return bytes(packet)

    def _request(self, payload, now):
        self.outgoing.append(payload)
        self.unanswered = [payload, now, now]

    def _control(self, kind):
        payload = bytearray(32)
        payload[0] = kind
        payload[4] = 32
        payload[8:20] = self.key
        return bytes(payload)


# ====================================================================================================
# Performer: how a CPU plays a song
# ====================================================================================================
# While playing, everybody keeps telling the others which notes they have just hit and how well. This is all that a
# CPU gets to know about the song. So it goes by the host: it plays each note right after the host, with a timing of
# its own. On the other screens, it shows up as if somebody was really playing.
#
# What players tell each other about their performance (PERFORMANCE_LENGTH bytes):
#    0  1 (u32)
#    4  score without the bonus (u32), up to 900000
#    8  gauge (u16), up to 1024. At the end, it is worth a bonus of up to 100000.
#   10  combo (u16)
#   12  panels that were pressed, one bit for each
#   14  bell that the player rings while waiting for the song (u16)
#   16  the last eight notes that were judged, each replacing the oldest one: the position in the chart, the timing
#       and the kind (all i16)
PERFORMANCE_LENGTH = 64
CHARTS = 3  # BASIC, ADVANCED and EXTREME
NOTES = 8
MAX_SCORE = 900_000
MAX_BONUS = 100_000
MAX_GAUGE = 1024
USUAL_NOTES = (250, 450, 800)  # how many notes a song has if there is no way to tell, for each of its charts

# A note is (position, timing, kind). The timing is how late it was hit, in 1/300 of a second; for the end of a long
# note, how long it was held.
SHORT = 0
LONG_MISSED = 1  # the start of a long note that was missed
LONG_START = 2
LONG_END = 3
NO_NOTE = (0, 0, 0)
NOTHING = (-1, 0, 0)  # not a note

MISS, POOR, GOOD, GREAT, PERFECT = range(5)
# What each judgement adds to the score, in tenths of a perfect note.
WORTH = (0, 1, 4, 7, 10)

# From when until when a note gets each judgement, in 1/300 of a second. With HARD MODE, all of these are half as
# large. This is the table of the game (sub_10196440 of its jubeat.dll), which it also goes by for what others tell
# about their notes (sub_100A0A40).
WINDOWS = ((-12, 12, PERFECT), (-24, 24, GREAT), (-48, 48, GOOD), (-155, 85, POOR))
# How late a note with each judgement may be (a poor one not as late as it could be).
LATE = {PERFECT: (0, 12), GREAT: (12, 24), GOOD: (24, 48), POOR: (48, 81)}

MAX_HISTORY = 4096  # no chart has this many notes
# How many notes before the end a CPU that wants a number of points stops making bad mistakes, at least. A miss takes
# four good notes to make up for.
LAST_NOTES = 16

# The least number of points for each rank at the end of a song.
RANKS = (
    (MAX_SCORE + MAX_BONUS, "EXC"),
    (980_000, "SSS"),
    (950_000, "SS"),
    (900_000, "S"),
    (850_000, "A"),
    (800_000, "B"),
    (700_000, "C"),
    (500_000, "D"),
    (0, "E"),
)

# How well a CPU plays is its skill:
#   ("record", [miss, poor, good, great, perfect])   like a play that has been saved, given how many of its notes got
#       each judgement. It starts over once that many were played. So a song with as many notes goes as well as that
#       time, and any other one about as well.
#   ("points", number)   well enough for this number of points in the end
RECORD, POINTS = "record", "points"


def _truncated(number, part):
    """Division that rounds towards zero."""
    return -(-number // part) if number < 0 else number // part


def judgement_of(timing, hard):
    part = 2 if hard else 1
    for start, end, judgement in WINDOWS:
        if _truncated(start, part) <= timing < _truncated(end, part):
            return judgement
    return MISS


def _late_range(judgement, hard):
    """How late a note with this judgement may be: (from, to), both included."""
    if judgement == MISS:
        return 90, 90
    start, end = LATE[judgement]
    part = 2 if hard else 1
    return start // part, end // part - 1


def _rank_index(points):
    for index, (least, _) in enumerate(RANKS):
        if points >= least:
            return index
    return len(RANKS) - 1


def rank(points):
    """The rank that a number of points is worth at the end of a song."""
    return RANKS[_rank_index(points)][1]


def same_rank(points):
    """All the points that are worth the same rank: (from, to), both included."""
    index = _rank_index(points)
    most = RANKS[index - 1][0] - 1 if index > 0 else RANKS[index][0]
    return RANKS[index][0], most


def skill_points(skill, seed):
    """About how many points a skill leads to. For a saved play, mistakes near the end cost a part of the bonus, and
    the seed decides where they are. The number is right if the song has as many notes as that play and none of them
    is long."""
    if skill[0] == POINTS:
        return skill[1]
    performer = Performer(skill, seed)
    for _ in range(sum(skill[1])):
        performer.play(NO_NOTE)
    performer.finish()
    return performer.points_with_bonus()


def _next_mistake(dice):
    """What a CPU that wants a number of points gets wrong next. Most of the time, it is only slightly off."""
    roll = dice.roll(19)
    if roll < 14:
        return GREAT
    if roll < 17:
        return GOOD
    return POOR if roll == 17 else MISS


def ring(performance, bell, panels):
    """Rings a bell in what a player tells the others. It takes pressing some panels, and the game sends the bell only
    as long as they are pressed. So the next time, it is gone again."""
    return performance[:12] + struct.pack("<HH", panels, bell) + performance[16:]


class Performer:
    def __init__(self, skill, seed, hard=False):
        self.skill = skill
        # Whether it plays with HARD MODE (the others judge what they hear of each note by that, so the timing has
        # to fit), and whether the host does. One has nothing to do with the other.
        self.hard = hard
        self.host_is_hard = False
        self.left = list(skill[1]) if skill[0] == RECORD else [0] * 5  # what is left of a saved play until it starts over
        self.dice = Dice(seed)
        self.mistake = _next_mistake(self.dice)  # the next mistake on the way to a number of points
        self.chart = 0  # which chart the host plays, and so does the CPU
        self.heard = [NO_NOTE] * NOTES  # what was last heard from the host
        self.host_value = 0  # what the host's notes were worth so far
        self.total = None  # how many notes the song has, going by the host
        self.played = 0
        self.value = 0
        self.score = 0
        self.gauge = 0
        self.combo = 0
        self.best_combo = 0
        self.history = []  # how each note went so far
        self.notes = [NO_NOTE] * NOTES

    def play_chart(self, chart):
        """Plays the same chart as the host, who may still change it until the song starts."""
        if self.played == 0:
            self.chart = chart

    def follow(self, host):
        """Catches up with the host's performance and returns its own."""
        news = []
        for slot in range(NOTES):
            note = struct.unpack_from("<hhh", host, 16 + 6 * slot)
            if note != self.heard[slot] and note != NO_NOTE:
                self.heard[slot] = note
                news.append((slot, note))
        return self._describe(self._imitate(news, host))

    def _imitate(self, news, host):
        """Plays the same notes as the host and returns which panels that takes."""
        for slot, note in news:
            kind = note[2]
            if kind in (SHORT, LONG_START):
                self.host_value += WORTH[judgement_of(note[1], self.host_is_hard)]
            elif kind == LONG_END:
                self.host_value += WORTH[PERFECT]  # there is no telling how long it should have been
            self.notes[slot] = self.play(note)
        # The host's score shows how many notes there are. It may come later than the notes, though.
        score = struct.unpack_from("<I", host, 4)[0]
        if score > 0 and (not news or self.total is None):
            scale = MAX_SCORE // WORTH[PERFECT]
            self.total = min((scale * self.host_value + score // 2) // score, 0xFFFFFFFF)
        if not news:
            return 0
        return struct.unpack_from("<H", host, 12)[0]

    def _describe(self, pressed):
        """Writes down what others get to know."""
        # The score must not fall when the number of notes turns out to be larger than it seemed.
        self.score = max(self.score, self.points())
        own = struct.pack("<IIHHHH", 1, self.score, self.gauge, self.combo, pressed, 0)
        for note in self.notes:
            own += struct.pack("<hhh", *note)
        return own

    def play(self, note):
        position, _, kind = note
        if kind in (SHORT, LONG_START):
            # The host still reports the end of a long note, so there has to be a start.
            judgement = self._judge(GOOD if kind == LONG_START else MISS)
            return position, self._timing(judgement), kind
        if kind == LONG_END:
            self._hold()
            return note
        if kind == LONG_MISSED:
            # The host does not say when it would have ended, so there is nothing to show. But both the start and
            # the end are notes of the song, and the CPU does not miss them.
            self._judge(GOOD)
            self._hold()
        return NOTHING

    def _judge(self, least):
        """Decides how well a note goes, but not worse than `least`."""
        judgement = self._repeat(least) if self.skill[0] == RECORD else self._steer(self.skill[1], least)
        self._add(judgement)
        return judgement

    def _repeat(self, least):
        """Takes a judgement out of what is left of a saved play."""
        total = sum(self.left[least:])
        if total == 0:
            for index, count in enumerate(self.skill[1]):
                self.left[index] += count
            total = sum(self.left[least:])
        roll = self.dice.roll(total)
        for choice in range(least, 5):
            if roll < self.left[choice]:
                self.left[choice] -= 1
                return choice
            roll -= self.left[choice]
        return least

    def _steer(self, points, least):
        """Makes the mistakes that it takes to end up with a number of points, spread over the song. The CPU does not
        know how long the song is. So it only makes a mistake when the notes so far allow it, and gets a few more
        points than it wants, but not fewer."""
        # The gauge is full in the end, so all of this is lost on notes.
        unwanted = max(MAX_SCORE + MAX_BONUS - points, 0)
        # In tenths of a note, like what the judgements are worth.
        perfect = WORTH[PERFECT]
        allowed = unwanted * (self.played + 1) * perfect // MAX_SCORE
        room = max(allowed - (self.played * perfect - self.value), 0)

        def fits(judgement):
            return judgement >= least and perfect - WORTH[judgement] <= room

        if not self._can_miss():
            # Nothing that empties the gauge. And the song may be over at any time, so there is no waiting until a
            # larger mistake is allowed.
            for judgement in (GOOD, GREAT):
                if fits(judgement):
                    return judgement
            return PERFECT
        if not fits(self.mistake):
            return PERFECT
        mistake, self.mistake = self.mistake, _next_mistake(self.dice)
        return mistake

    def _can_miss(self):
        """Whether the gauge would be full again in the end after a miss. That takes a song that is known to go on for
        a while: twice as long as with perfect notes only. And the last third does not count, as the end is only an
        estimate: if the host lets go of long notes too early, the song seems longer than it is."""
        if self.total is None:
            return False
        left = self.total - self.played - max(self.total // 3, LAST_NOTES)
        missing = MAX_GAUGE - max(self.gauge + self._step(MISS), 0)
        return missing * 2 <= self._step(PERFECT) * left

    def _hold(self):
        """Holds a long note until its end, which always goes well."""
        self.left[PERFECT] = max(self.left[PERFECT] - 1, 0)
        self._add(PERFECT)

    def _timing(self, judgement):
        """Returns how late a note with this judgement was hit."""
        start, end = _late_range(judgement, self.hard)
        late = start + self.dice.roll(end - start + 1)
        # Nobody can miss a note by being too early.
        if judgement != MISS and self.dice.roll(2) == 0:
            return -1 - late
        return late

    def _step(self, judgement):
        """How much a judgement moves the gauge."""
        total = min(self._total(), 0x7FFFFFFF)
        if judgement <= POOR:
            return min(-(8192 // total), -8)
        if judgement == GOOD:
            return max(1024 // total, 1)
        return max(2048 // total, 2)

    def _add(self, judgement):
        """Does the same as the game's score.dll."""
        step = self._step(judgement)
        self.played += 1
        self.value += WORTH[judgement]
        self.gauge = min(max(self.gauge + step, 0), MAX_GAUGE)
        self.combo = min(self.combo + 1, 0xFFFF) if judgement >= GOOD else 0
        self.best_combo = max(self.best_combo, self.combo)
        if len(self.history) < MAX_HISTORY:
            self.history.append(judgement)

    def finish(self):
        """Returns how it went: the score without the bonus (u32), the gauge, the combo and the longest combo (all
        u16). The host asks for it when its song is over."""
        if self.played > 0 and self.total != self.played:
            # The CPU has played every note that the host has told about. So this is how many there are, and not
            # an estimate any more.
            self.total = self.played
            if len(self.history) == self.played:
                # Each note moves the gauge the more, the fewer there are.
                gauge = 0
                for judgement in self.history:
                    gauge = min(max(gauge + self._step(judgement), 0), MAX_GAUGE)
                self.gauge = gauge
        self.score = self.points()
        return struct.pack("<IHHH", self.score, self.gauge, self.combo, self.best_combo)

    def _total(self):
        if self.total is not None:
            usual = self.total
        elif self.skill[0] == RECORD:
            usual = sum(self.skill[1])  # as long as the host plays the same chart as that time
        else:
            usual = USUAL_NOTES[min(self.chart, CHARTS - 1)]
        return max(usual, self.played, 1)

    def points_with_bonus(self):
        return self.points() + MAX_BONUS * self.gauge // MAX_GAUGE

    def points(self):
        """Rounds in the same way as the game."""
        return (100_000 * self.value // self._total()) * 9 // 10


# ====================================================================================================
# Member: a CPU as a guest in a room
# ====================================================================================================
# Players have numbers within a room, and the host is number 0. They share some blocks of data with each other, and
# every player owns one part of each:
#    0  (88 bytes)  who is in the room, all from the host
#    2  (96)        the player's cabinet
#    3  (96)        the player, and the song that they have chosen
#    4  (8)         1 and the step that the player has reached
#    5  (64)        what the player has decided on, and the result
#   16  (20)        which of the blocks below 16 the player wants to exchange
#   18  (64)        the player's performance, or the bell that they ring
# Blocks below 16 go through the connection to the host. The host collects everybody's part, whether they want to
# change it or not, and then hands out all of them together. The others go to each player directly and may get lost.
#
# The game waits at some points until all have reached the same step. A CPU is always ready to go on, so it repeats
# what the host says.
ROOM = 0
CABINET = 2
PLAYER = 3
STEP = 4
OUTCOME = 5
WISHES = 16
PERFORMANCE = 18
EXCHANGED = 16  # blocks below this are exchanged through the host

# The host asks for a guest's part, the guest sends it and the host hands out all.
ASK = 0x43
PART = 0x40
ALL_PARTS = 0x41
DIRECT = 0x10  # anything that does not go through the connection

# Every message starts with its kind, the block and who it is from, its length (u16), and how often each player has
# changed their part (u8 each).
MESSAGE_HEADER = 8
READY = struct.pack("<I", 2)  # parts of the blocks that the game sets up itself start with this number; elsewhere it is zero

REMIND = 130  # how often to remind the host that there is something to exchange
# How long it may take until everybody knows a member. The host does not start before that, so it is better to leave
# if it does not work out.
SETTLE = 10_000
# From when a member has seen that everybody knows it until it says that it is there. The host itself may be the last
# one to notice.
MARGIN = 500

# The title of players without a card, and the words it consists of.
TITLE = 3001
TITLE_WORDS = 10001
# The emblem of players without a card, as the game sets it up. Its five places are the background, the main part,
# the ornament, the effect and the balloon, in that order, and the game puts a part into the place of its own kind:
# the usual main part goes into the second one. With nothing in any place, there is no picture at all.
EMBLEM = (0, 823, 0, 0, 0)

# The bells that a CPU says hello with: (number in the game's list, panels to press). Others see "Hi!" and
# "Hello :)". Their games do not ask whether the sender owns a bell, and only the first one comes without a card.
GREETINGS = ((1, 0x1112), (2, 0x8884))
GREETING = 300  # how long after it has shown up a CPU says hello: at least this, and up to GREETING_SPREAD more
GREETING_SPREAD = 500
# How long a bell rings at most. The game tells every 8 frames what it rings, so the host usually asks before that,
# and the answer ends it.
RING = 200

# What a player has switched on, at 46 of what others get to know. With this bit, it is HARD MODE (sub_100E28E0 of the
# game's jubeat.dll), and the others judge the player's notes by half the usual timing.
HARD_MODE = 1 << 1
# The team in a team battle (two bits), whether the player has joined one (one bit) and the class in it, which starts
# at 1. This is what a player without a card has.
NO_TEAM = 1 << 4

LIFETIME = 15 * 60 * 1000  # no song takes longer than this, including all the waiting

# Who a CPU pretends to be: a name of four letters at most (others see it with the rank that the CPU is going to get,
# like CPU1-SSS, and a name has eight letters), the number of its cabinet, and the name of the shop it plays at.
Character = namedtuple("Character", "name cabinet shop")
# How a CPU is going to play: its skill, whether it plays with HARD MODE (which others get to see; the host's choice
# does not matter for that), the seed that decides on which notes mistakes happen, and about how many points that
# leads to.
Plan = namedtuple("Plan", "skill hard seed points")


class _Part:
    """A CPU's own part of a block."""

    def __init__(self):
        self.data = b""
        self.changes = 0
        self.is_new = False  # the host does not have the latest version yet


def _block_size(block):
    """How much space a player's part takes up, including the number in front."""
    if block == ROOM:
        return 96
    if block == 1:
        return 16
    return 32 if block == WISHES else 112


def _message_header(kind, block, number, changes, size):
    all_changes = bytearray(4)
    all_changes[number % 4] = changes
    return bytes((kind, (block | number << 5) & 0xFF)) + struct.pack("<H", MESSAGE_HEADER + size) + bytes(all_changes)


def pack_emblem(parts):
    """Five numbers of twelve bits each, the first one in the lowest bits."""
    packed = 0
    for part in reversed(parts):
        packed = packed << 12 | (part & 0xFFF)
    return struct.pack("<Q", packed)


def _text(text, length):
    """The rest is filled with zeros."""
    return text.encode("ascii", "replace")[:length].ljust(length, b"\0")


class Member:
    def __init__(self, address, host, key, character, plan, now):
        """Connects to a host, who lets in everybody with the right key."""
        self.address = address
        self.host = host
        self.link = Link(key, now)
        self.character = character
        # Players who come from the same cabinet have this in common.
        self.group = struct.pack("<QI", plan.seed & _M64, character.cabinet)
        self.plan = plan
        self.is_decided = False  # the host has told which chart it plays in the end
        self.performer = Performer(plan.skill, plan.seed, plan.hard)
        self.parts = [_Part() for _ in range(EXCHANGED)]
        self.others = []  # the other players; nobody is here until the host has told
        self.started = now
        self.known = None  # since when everybody has had this member's part of PLAYER
        self.joined = None  # since when the cabinet has shown up
        # Not the numbers that decide how it plays.
        dice = Dice(((plan.seed << 32) | (plan.seed >> 32)) & _M64)
        bell = GREETINGS[dice.roll(len(GREETINGS))]
        # The bell to say hello with, and how long after showing up. Nothing once it has rung.
        self.greeting = (bell, GREETING + dice.roll(GREETING_SPREAD + 1))
        self.ringing = None  # since when a bell has been ringing, and what to tell when it is over
        self.last_wish = None
        self.wishes = 0  # how often this member wanted to exchange something, and what it was the last times
        self.wished = [0] * 8
        self.performances = 0
        self.sequence = 0
        self.outgoing = []

    def is_gone(self):
        return self.link.state == CLOSED

    def has_joined(self):
        """Whether this member has said that it is there. From now on, the host may start at any time."""
        return self.joined is not None

    def _is_listed(self):
        """Whether the host has told who is in the room, including this member."""
        return bool(self.others)

    def receive(self, packet, now):
        """Takes a packet from anybody."""
        packet = read_packet(packet)
        if packet is None:
            return
        sender, _, payload = packet
        if sender != self.host:
            return  # the other guests have nothing to say that matters to a CPU
        if payload[:1] == bytes((DIRECT,)):
            self._receive_direct(payload, now)
            return
        was_established = self.link.state == ESTABLISHED
        self.link.receive(payload, now)
        if not was_established and self.link.state == ESTABLISHED:
            self._introduce()
        while True:
            message = self._next_message()
            if message is None:
                break
            self._receive_message(message, now)

    def poll(self, now):
        """Returns the packets that should be sent by now, and to whom."""
        if now - self.started > (LIFETIME if self.has_joined() else SETTLE):
            self.link.close()
        if not self.has_joined() and self.known is not None and now - self.known >= MARGIN:
            self.joined = now
            self._change(CABINET, self._cabinet(b""))
        if self.ringing is not None and now - self.ringing[0] >= RING:
            # The host has stopped listening and does not ask. But it keeps what it has heard last, and it would
            # show the same bell again later.
            self._tell(self.ringing[1])
        if self._is_listed() and not self.is_gone() and (self.last_wish is None or now - self.last_wish >= REMIND):
            self._wish(now)
        for payload in self.link.poll(now):
            self.outgoing.append((self.host, write_packet(self.address, self.host, self.link.number, 0, payload)))
        outgoing, self.outgoing = self.outgoing, []
        return outgoing

    def _introduce(self):
        """Tells the host how others can reach this member."""
        ip, port = socket.inet_aton(self.address[0]), struct.pack("<H", self.address[1])
        self._change(ROOM, ip + ip + port + port + struct.pack("<I", self.link.number))
        # There is nothing else to tell yet. But the host may ask at any time, and starts over if a part is not
        # ready.
        for block in (CABINET, PLAYER, STEP, OUTCOME):
            self._change(block, b"")

    def _next_message(self):
        incoming = self.link.incoming
        if len(incoming) < 4:
            return None
        length = max(struct.unpack_from("<H", incoming, 2)[0], MESSAGE_HEADER)
        if len(incoming) < length:
            return None
        message = bytes(incoming[:length])
        del incoming[:length]
        return message

    def _receive_message(self, message, now):
        block = message[1] & 0x1F
        if message[0] == ASK and block < EXCHANGED:
            self._send_part(block)
        elif message[0] == ALL_PARTS:
            parts = message[MESSAGE_HEADER:]
            if block == ROOM:
                self._enter_room(parts[4:])
            else:
                # The host's part is the first one.
                self._react(block, parts[: len(parts) // 4])
                if block == PLAYER and self._is_known(parts) and self.known is None:
                    self.known = now

    def _send_part(self, block):
        part = self.parts[block]
        part.is_new = False
        size = _block_size(block)
        message = _message_header(PART, block, self.link.number, part.changes, size) + part.data
        self.link.send(message[: MESSAGE_HEADER + size].ljust(MESSAGE_HEADER + size, b"\0"))

    def _enter_room(self, room):
        """The host has told who is in the room: up to four players with private and global address, both ports and
        number, then where to find each number, how many there are, whether nobody else may come, and who has left."""
        if len(room) < 82:
            return
        players = [room[16 * index: 16 * index + 16] for index in range(min(room[80], 4))]
        own_number = self.link.number
        self.others = []
        if not any(player[12] == own_number for player in players):
            return  # the host would not know yet whom a direct message is from
        for player in players:
            number = player[12]
            if number == own_number:
                continue
            private = (socket.inet_ntoa(player[0:4]), struct.unpack_from("<H", player, 8)[0])
            global_ = (socket.inet_ntoa(player[4:8]), struct.unpack_from("<H", player, 10)[0])
            if number == 0:
                address = self.host
            elif player[0:3] == socket.inet_aton(self.address[0])[:3]:
                address = private
            else:
                address = global_
            self.others.append(address)

    def _react(self, block, part):
        """The host has changed its part of a block."""
        if len(part) < 4 or part[:4] != READY:
            return
        host = part[4:]
        if block == CABINET and len(host) >= 96 and self.has_joined():
            self._change(CABINET, self._cabinet(host))
        elif block == PLAYER and len(host) >= 96 and host[0] == 1:
            # The host hands this out again whenever somebody changes something. By then, it may have told the
            # chart that it really plays, and this one may be older.
            if not self.is_decided:
                self._choose_chart(host[2])
            self.performer.host_is_hard = host[46] & HARD_MODE != 0
            self._change(PLAYER, self._player(host))
        elif block == STEP and len(host) >= 8:
            self._change(STEP, host[:8])
        elif block == OUTCOME and len(host) >= 64:
            self._change(OUTCOME, self._outcome(host))

    def _is_known(self, parts):
        """Whether everybody has got to know the player, given all parts of PLAYER.

        The cabinet must not show up before that: once there are four, the host starts at once, even if it does not
        know yet who plays there. Then it finds that somebody is missing, and looks for others."""
        own = self.parts[PLAYER].data
        size = _block_size(PLAYER)
        known = parts[size * self.link.number: size * (self.link.number + 1)]
        return own[4:5] == b"\x01" and bool(known) and known.startswith(own)

    def _cabinet(self, host):
        """What others get to know about the cabinet."""
        ip, port = socket.inet_aton(self.address[0]), struct.pack("<H", self.address[1])
        number = struct.pack("<I", self.character.cabinet)
        cabinet = bytearray(96)
        cabinet[0] = 1
        # At 4: whether this is the host.
        cabinet[8:20] = ip + ip + port + port
        cabinet[20] = 2  # a MAC address that is not from any manufacturer
        cabinet[22:26] = number
        cabinet[28:32] = number
        # At 32: the location ID. The others do not use it.
        cabinet[41:82] = _text(str(self.character.cabinet), 41)
        if len(host) >= 89:
            # As soon as four players are there, the host does not wait any longer. All have to agree.
            cabinet[84:89] = host[84:89]
        return bytes(cabinet)

    def _choose_chart(self, host):
        """Gets ready to play the same chart as the host."""
        if host < CHARTS:
            self.performer.play_chart(host)

    def name(self):
        """Who it is and how well it is going to play. The game lets players write their names with capital letters,
        digits and .-*&"""
        return f"{self.character.name}-{rank(self.plan.points)}"

    def _player(self, host):
        """What others get to know about the player. The song (at 16) and its chart are the same as the host's. The
        title and the emblem are those of a player without a card. The marker (at 1) and the settings are the host's,
        except for HARD MODE: nobody has to play with it because the host does."""
        player = bytearray(host[:96])
        player[2] = self.performer.chart
        player[4:8] = struct.pack("<HH", TITLE, TITLE_WORDS)
        player[8:16] = pack_emblem(EMBLEM)
        player[20:24] = bytes(4)  # the player's ID
        # Who came together, and how many. The game goes back if anybody of them is missing.
        player[24:36] = self.group
        player[36] = 1
        player[37:45] = _text(self.name(), 8)
        player[46] &= ~HARD_MODE & 0xFF
        if self.plan.hard:
            player[46] |= HARD_MODE
        player[47] = NO_TEAM
        player[48:52] = bytes(4)
        player[52:56] = struct.pack("<I", self.character.cabinet)
        player[64:96] = _text(self.character.shop, 32)
        return bytes(player)

    def _outcome(self, host):
        """What others get to know before and after the song. At both times, the game does not go on until it knows
        this from everybody, or until it has waited for a long time."""
        outcome = bytearray(64)
        self.is_decided = host[24] == 1
        if self.is_decided:
            # The chart (u32). Until now, the host could still change it.
            self._choose_chart(host[28])
            outcome[24] = 1
            outcome[28] = self.performer.chart
        if host[32] == 1:
            outcome[32] = 1
            outcome[36:46] = self.performer.finish()
            # At 46: whether the player goes on with another game.
            outcome[47] = self.character.cabinet & 0xFF
        return bytes(outcome)

    def _change(self, block, content):
        data = (bytes(4) if block == ROOM else READY) + content
        part = self.parts[block]
        if part.data != data:
            part.data = data
            part.changes = (part.changes + 1) & 0xFF
            part.is_new = True

    def _wish(self, now):
        """Asks the host to exchange the blocks that have changed. It knows by itself when to exchange the list of
        players."""
        blocks = sum(1 << block for block in range(EXCHANGED) if self.parts[block].is_new) & ~(1 << ROOM)
        if blocks == 0:
            return
        self.last_wish = now
        self.wished[self.wishes % 8] = blocks
        self.wishes += 1
        content = struct.pack("<I8H", self.wishes & 0xFFFFFFFF, *self.wished)
        self._send_direct(WISHES, self.wishes & 0xFF, content, self.host)

    def _receive_direct(self, payload, now):
        """The host has sent its performance."""
        if len(payload) < 14 + PERFORMANCE_LENGTH:
            return
        block = payload[3] & 0x1F
        host = payload[14: 14 + PERFORMANCE_LENGTH]
        if block != PERFORMANCE or not self._is_listed() or host[0] != 1:
            return
        quiet = self.performer.follow(host)
        bell = self._greet(now)
        self._tell(ring(quiet, *bell) if bell else quiet)
        self.ringing = (now, quiet) if bell else None

    def _tell(self, performance):
        """Tells everybody how the CPU plays. Any bell that has been ringing is over with that."""
        self.ringing = None
        self.performances = (self.performances + 1) & 0xFF
        for to in self.others:
            self._send_direct(PERFORMANCE, self.performances, performance, to)

    def _greet(self, now):
        """Returns the bell to ring now. That happens once, some time after the CPU has shown up.

        While waiting for the song, a game keeps telling the others which bell its player rings, and shows theirs. It
        does neither from when the fourth player connects until nobody else may come, and a bell that arrives then is
        never shown. So a CPU rings as an answer to the host, who has just been listening."""
        if self.greeting is None or self.joined is None or now - self.joined < self.greeting[1]:
            return None
        bell, self.greeting = self.greeting[0], None
        return bell

    def _send_direct(self, block, changes, content, to):
        number = self.link.number
        size = _block_size(block)
        header = _message_header(DIRECT, block, number, changes, size)
        # The kind is followed by the length of the payload and the kind again.
        length = -(-(2 + MESSAGE_HEADER + size) // 16) * 16
        payload = header[:1] + bytes((length & 0xFF, DIRECT)) + header[1:] + bytes(4) + content
        payload = payload[:length].ljust(length, b"\0")
        self.sequence = (self.sequence + 1) & 0xFFFF
        self.outgoing.append((to, write_packet(self.address, to, LOOSE | number, self.sequence, payload)))


# ====================================================================================================
# sending CPUs to a room
# ====================================================================================================
# In the order in which they join: one that repeats the best play that has been saved of the host's chart (if nobody
# has played the chart yet, it stays out of the room), one that gets every note right (EXC), and one with the rank
# below that (SSS). Each is (name, number of its cabinet, the points it picks from or None for the saved play).
PLAYERS = (
    ("CPU1", 990_001, None),
    ("CPU2", 990_002, (1_000_000, 1_000_000)),
    ("CPU3", 990_003, (980_000, 999_999)),
)
MAX_CPUS = len(PLAYERS)

# How far from the next rank and from the one below a CPU picks its points. In the end, it has slightly more than it
# wanted: up to this many in a song with as few as 54 notes. So the rank is the same.
HEADROOM = 5_000
FOOTROOM = 1_000

CHART_NAMES = ("BASIC", "ADVANCED", "EXTREME")
INTERVAL = 2.0  # seconds that each CPU joins later than the one before
TICK = 50  # between two looks at what there is to send
BUFFER = 2048  # larger than any packet
SHOP = "MONKEY"  # the shop that the others see a CPU play at
# How many rooms may wait for their CPUs at the same time. Each takes a thread from when it opens until its CPUs have
# been sent, and nobody has this many cabinets: whoever opens more rooms than this only wants to keep the server busy.
# A room beyond that gets no CPU.
MAX_ROOMS = 64
_free_rooms = threading.BoundedSemaphore(MAX_ROOMS)

# A room that CPUs may join: its id, the host's song and chart, the address that the request of the host came from,
# and the key and the two addresses ("ip:port") that guests reach the host by.
# ip: where the request for the room came from. guests: the computers that its guests are at (guest_ip), a set that
# base.py keeps adding to.
Room = namedtuple("Room", "id song chart ip key private global_ guests")


def aim(points, dice):
    """Picks a number of points from a range (from, to). The rank that it is worth is the one that the CPU gets in the
    end."""
    def draw(start, end):
        return start + dice.roll(end - start + 1)

    drawn = draw(*points)
    lowest, highest = same_rank(drawn)
    least = max(lowest + FOOTROOM, points[0])
    most = min(max(highest - HEADROOM, 0), points[1])
    return drawn if least > most else draw(least, most)


def within_rank(points):
    """The same number of points, or a few less if it is right below the next rank: a CPU that wants a number of
    points ends up with slightly more."""
    lowest, highest = same_rank(points)
    return points if lowest == highest else max(lowest, min(points, highest - HEADROOM))


def make_plan(way, best):
    """Decides how well a CPU plays, unless it has nothing to go by. `best` is what has been saved of the host's
    chart: (skill, whether it was a play with HARD MODE), or None.

    HARD MODE is not the host's choice: a CPU has it only if it repeats a play that was one with HARD MODE."""
    seed = random_number()
    if way is None:
        if best is None:
            return None
        skill, hard = best
    else:
        skill, hard = (POINTS, aim(way, Dice(random_number()))), False
    return Plan(skill, hard, seed, skill_points(skill, seed))


def _parse_address(text):
    ip, _, port = text.rpartition(":")
    return socket.inet_ntoa(socket.inet_aton(ip)), int(port)


# The addresses of a room are whatever its cabinets tell, in the request for the room and later to each other. A CPU
# only sends to the computers that a request of the room has come from: otherwise anybody who can ask for a room
# could have the server send packets to any computer. A game on this computer itself is taken at its word. True
# takes this limit away, for cabinets that ask the server from another address than the one they play at (two lines
# to the internet, a relay in between).
SEND_ANYWHERE = False

# Where the CPUs of this server listen right now. They are players of a room like the others.
_cpu_addresses = set()


def _same_computer(ip, other):
    try:
        return socket.inet_aton(ip) == socket.inet_aton(other)
    except (OSError, TypeError):
        return False


def host_address(room):
    """Where the server can reach the host, or None if the host has not told an address that can be used: it has to
    be where its request came from (see SEND_ANYWHERE), unless that was this computer itself."""
    try:
        private, global_ = _parse_address(room.private), _parse_address(room.global_)
    except (OSError, ValueError):
        return None
    if (room.ip or "").startswith("127.") or _same_computer(room.ip, private[0]):
        address = private
    elif SEND_ANYWHERE or _same_computer(room.ip, global_[0]):
        address = global_
    else:
        return None
    return address if address[1] and address[0] != "0.0.0.0" else None


def guest_ip(ip, private):
    """The computer that a guest of a room is at, for Room.guests: where its request came from, or what it tells
    itself if that was this computer. None if there is no telling."""
    try:
        if (ip or "").startswith("127."):
            ip = _parse_address(private)[0]
        return socket.inet_ntoa(socket.inet_aton(ip))
    except (OSError, TypeError, ValueError):
        return None


def _may_send(to, host, guests):
    """Whether a CPU sends a packet to an address that its host has told: to the computer of the host, to another
    CPU, and to a guest whose request the server has seen (see SEND_ANYWHERE)."""
    return SEND_ANYWHERE or to[0] == host[0] or to in _cpu_addresses or to[0] in guests


def _own_ip(host):
    """The address that this computer has in the network of the host."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(host)  # this does not send anything
        return probe.getsockname()[0]
    finally:
        probe.close()


def _log(text):
    # At once, also where the output of the server goes to a file or a journal.
    print(f"{time.strftime('%H:%M:%S')} jubeat lobby: {text}", flush=True)


def _start(name, task):
    """Runs something beside everything else, in a thread with a name."""
    threading.Thread(target=task, name=name, daemon=True).start()


def _now():
    return time.monotonic() * 1000


def play(host, key, character, plan, on_arrival, guests=()):
    """Plays a song with a host. Returns whether it has let the CPU in, which `on_arrival` tells as soon as it
    happens. guests: the addresses of the room's other players as the server knows them (Room.guests)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    own = None
    try:
        sock.bind((_own_ip(host), 0))
        own = sock.getsockname()
        _cpu_addresses.add(own)
        member = Member(own, host, key, character, plan, _now())
        has_joined = False
        # When to look at what there is to send even if nothing has come. The first time is at once.
        tick = _now()
        while True:
            try:
                sock.settimeout(max(tick - _now(), 1) / 1000)
                packet = sock.recvfrom(BUFFER)[0]
                member.receive(packet, _now())
            except socket.timeout:
                tick = _now() + TICK
            except ConnectionResetError:
                # On Windows, a reset says that nobody has received an earlier packet. The host may still come.
                tick = _now() + TICK
            for to, packet in member.poll(_now()):
                if not _may_send(to, host, guests):
                    continue
                try:
                    sock.sendto(packet, to)
                except OSError:
                    pass  # other guests may be out of reach, but that is no reason to give up
            if member.has_joined() and not has_joined:
                has_joined = True
                _log(f"{character.name} has joined the room of {host[0]}:{host[1]}")
                on_arrival()
            if member.is_gone():
                return has_joined
    finally:
        _cpu_addresses.discard(own)
        sock.close()


def invite(lobby, room, count, best):
    """Sends CPUs to a room later on, if nobody else comes. Returns whether any is going to ask for a seat there. If
    not (none is wanted, or too many rooms are waiting for theirs already), `lobby.done` is not called either.

    lobby: what base.py knows about the room, by its id:
        wait(id)       seconds until the host has waited long enough for real players, or None if the room is gone
        is_open(id)    whether a CPU can still come
        reserve(id)    takes a seat for a CPU, unless there is none or nobody is let in any more
        arrived(id)    a CPU with a seat is in the room now, or has given up on it
        done(id)       every CPU that wanted a seat has asked for one: the players only wait for those on the way
    best(song, chart): what has been saved of a chart, see make_plan()"""
    if count <= 0 or not _free_rooms.acquire(blocking=False):
        return False
    try:
        _start("jubeat CPUs", lambda: _fill(lobby, room, min(count, MAX_CPUS), best))
    except RuntimeError:  # the computer has no thread left
        _free_rooms.release()
        return False
    return True


def _fill(lobby, room, count, best):
    """Sends CPUs to a room, one after another, as long as there are free seats. Then the players are no longer kept
    waiting for more."""
    try:
        while True:
            left = lobby.wait(room.id)
            if left is None:
                return
            if left <= 0:
                break
            time.sleep(min(left, 1.0))
        address = host_address(room)
        if address is None:
            _log(
                f"no CPU joins room {room.id}: its host has told no address that the server can use "
                f"({room.private}, {room.global_}; its request came from {room.ip})"
            )
            return
        song = f"{room.song} {CHART_NAMES[room.chart % CHARTS]}"
        has_come = False
        for name, cabinet, way in PLAYERS[:count]:
            try:
                plan = make_plan(way, best(room.song, room.chart) if way is None else None)
            except Exception as error:
                _log(f"cannot read how {song} was played: {error!r}")
                plan = None
            if plan is None:
                if lobby.is_open(room.id):
                    _log(f"{name} stays out: no play of {song} has been saved yet")
                continue
            if has_come:
                time.sleep(INTERVAL)
            if not lobby.reserve(room.id):
                break
            has_come = True
            like = ""
            if way is None:
                like = "like the best play so far, with HARD MODE, " if plan.hard else "like the best play so far, "
            _log(f"{name} is going to play {song} {like}for about {plan.points} points ({rank(plan.points)})")
            _start(f"jubeat {name}", lambda name=name, cabinet=cabinet, plan=plan: _take_seat(lobby, room, address, Character(name, cabinet, SHOP), plan))
    finally:
        lobby.done(room.id)
        _free_rooms.release()


def _take_seat(lobby, room, address, character, plan):
    # The seat is given up when the CPU is in the room, and also if it never gets there.
    seat = [True]

    def give_up_seat():
        if seat[0]:
            seat[0] = False
            lobby.arrived(room.id)

    where = f"{address[0]}:{address[1]}"
    try:
        if play(address, room.key, character, plan, give_up_seat, room.guests):
            _log(f"{character.name} has left the room of {where}")
        else:
            _log(f"{character.name} cannot reach the cabinet at {where} over UDP")
    except Exception as error:
        _log(f"{character.name} cannot join the cabinet at {where}: {error!r}")
    finally:
        give_up_seat()
