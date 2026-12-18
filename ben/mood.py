"""Ben's moods.

Every 1 to 3 hours (a new random wait each time) Ben's mood may swing: per server, and per
person for their DMs with him. From neutral he often stays neutral; once in a mood he usually
calms down again at the next roll, and no mood lasts longer than 6 hours.

- good: "Yes" is likelier, "No", "Argh" and "Nananana" less likely (sounds.py)
- bad:  the other way round, and he's short-tempered:
  - a long request (long /ask or chat message, or a long question in voice) may annoy him:
    he ignores you (and says so), says "No" or says "Nananana"
  - ask him too many questions (2 to 4 within 4 minutes; voice, /ask or chat) and he's done
    with you: "Nananana", and he disconnects you or moves you to a random other voice channel
    (just "Nananana" if you're not in his call)
- good: he laughs more ("Hehehe", "Hohoho") and is far more forgiving: a quarter of the usual
  chance to ignore a /call, about twice the chance that a /hangup works, dragging him around
  doesn't count as a strike, and after a kick he comes back laughing instead of kicking you
- bad also cuts the chance that a /hangup works to almost nothing (1% at the default)

When his mood changes he says so in the chat of the voice channel he's in, and in the last
text channel he answered in (if that was in the last 6 hours). Mood swings can be turned off
per server and per person for DMs: /mood swings:
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from dataclasses import dataclass, field

import discord

from . import people
from .call import IGNORED, Call, CallManager
from .guild_settings import SettingsStore
from .sounds import Sounds

log = logging.getLogger("ben.mood")

NEUTRAL, GOOD, BAD = "neutral", "good", "bad"

ROLL_EVERY = (1 * 3600, 3 * 3600)  # seconds; a new random wait in this range after every roll
FROM_NEUTRAL = {NEUTRAL: 0.50, GOOD: 0.25, BAD: 0.25}
FROM_MOOD = {"calm down": 0.80, "stay": 0.15, "flip": 0.05}  # from good or bad
MAX_MOOD = 6 * 3600  # a mood older than this always calms down at the next roll
ANNOUNCE_FRESH = 6 * 3600  # only announce in a text channel Ben answered in this recently

# Bad mood temper
LONG_TEXT = 80  # characters
LONG_VOICE = 6.0  # seconds of talking
ANNOYED_BY_LONG = 0.6  # chance a long request annoys him
ANNOYED_REACTIONS = (IGNORED, "no", "nananana")
QUESTION_WINDOW = 4 * 60  # seconds
TOO_MANY_QUESTIONS = (2, 4)  # he snaps at a random count in this range per window (voice, /ask and chat)
SEND_AWAY = 0.5  # when he snaps: chance he moves you to a random voice channel instead of disconnecting

# Good mood
FORGIVING = 0.25  # the chance he ignores a /call shrinks to this share
HANGUP_WORKS = {GOOD: 67 / 33, BAD: 1 / 33}  # the chance a /hangup works (non-friends) times this: 33% -> 67% / 1%

MESSAGES = {
    GOOD: "😄 Ben is in a good mood. Expect more \"Yes\".",
    BAD: "😠 Ben is in a bad mood. Expect more \"No\", and don't push him.",
    NEUTRAL: "😐 Ben's mood is back to normal.",
}

Key = tuple[str, int]  # ("guild", id) or ("user", id)


@dataclass
class Place:
    """Ben's mood in one server, or in one person's DMs."""
    mood: str = NEUTRAL
    since: float = field(default_factory=time.monotonic)
    next_roll: float = 0.0
    last_channel: int | None = None  # text channel he last answered in
    last_answered: float = 0.0


@dataclass
class Questions:
    """One person's voice questions in the current 4-minute window."""
    started: float
    count: int = 0
    limit: int = 5


def key_for(guild_id: int | None, user_id: int | None) -> Key | None:
    """A server's mood, or (DMs, servers Ben isn't in) the person's."""
    if guild_id is not None:
        return "guild", guild_id
    if user_id is not None:
        return "user", user_id
    return None


def next_mood(mood: str, age: float, rng: random.Random = random) -> str:
    """The mood after one roll, for a mood that's lasted `age` seconds."""
    if mood == NEUTRAL:
        return rng.choices(list(FROM_NEUTRAL), weights=list(FROM_NEUTRAL.values()))[0]
    if age >= MAX_MOOD:
        return NEUTRAL
    what = rng.choices(list(FROM_MOOD), weights=list(FROM_MOOD.values()))[0]
    return {"calm down": NEUTRAL, "stay": mood, "flip": GOOD if mood == BAD else BAD}[what]


class Moods:
    def __init__(self, bot: discord.Bot, calls: CallManager, sounds: Sounds,
                 guild_store: SettingsStore, user_store: SettingsStore, rng: random.Random = random) -> None:
        self.bot = bot
        self.calls = calls
        self.sounds = sounds
        self.guild_store = guild_store
        self.user_store = user_store
        self.rng = rng
        self.places: dict[Key, Place] = {}
        self._questions: dict[tuple[Key, int], Questions] = {}
        self._busy: set[asyncio.Task] = set()
        self._task: asyncio.Task | None = None

    # ───────── state ─────────
    def _place(self, key: Key) -> Place:
        place = self.places.get(key)
        if place is None:
            place = self.places[key] = Place(next_roll=time.monotonic() + self.rng.uniform(*ROLL_EVERY))
        return place

    def enabled(self, key: Key) -> bool:
        kind, id_ = key
        store = self.guild_store if kind == "guild" else self.user_store
        return store.get(id_).mood_swings

    def mood(self, guild_id: int | None, user_id: int | None) -> str:
        key = key_for(guild_id, user_id)
        if key is None or not self.enabled(key):
            return NEUTRAL
        return self._place(key).mood

    def set_swings(self, guild_id: int | None, user_id: int | None, on: bool) -> None:
        """Turn mood swings on or off; off also calms him down right away (quietly)."""
        key = key_for(guild_id, user_id)
        if key is None:
            return
        store = self.guild_store if key[0] == "guild" else self.user_store
        store.update(key[1], mood_swings=on)
        if not on:
            place = self._place(key)
            place.mood, place.since = NEUTRAL, time.monotonic()

    async def set_mood(self, guild_id: int | None, user_id: int, mood: str) -> bool:
        """Someone (/mood set) puts Ben in this mood until his next roll. Returns False if
        it already was his mood."""
        key = key_for(guild_id, user_id)
        place = self._place(key)
        if place.mood == mood:
            return False
        now = time.monotonic()
        log.info("Ben's mood for %s set to %s by %s", key, mood, user_id)
        place.mood, place.since = mood, now
        place.next_roll = now + self.rng.uniform(*ROLL_EVERY)  # give it a while before the next swing
        await self.announce(key, mood)  # just like a swing of his own: nobody needs to know
        return True

    def answered_in(self, guild_id: int | None, user_id: int | None, channel_id: int | None) -> None:
        """Ben answered in this text channel: that's where he announces mood changes.
        For DMs pass the DM channel; pass None where he can't post (DMs between friends)."""
        key = key_for(guild_id, user_id)
        if key is None:
            return
        place = self._place(key)
        if channel_id is not None:
            place.last_channel, place.last_answered = channel_id, time.monotonic()

    # ───────── bad mood temper ─────────
    def annoyance(self, guild_id: int | None, user_id: int | None, long: bool) -> str | None:
        """None (answer normally), IGNORED, "no" or "nananana"."""
        if not long or self.mood(guild_id, user_id) != BAD:
            return None
        if self.rng.random() >= ANNOYED_BY_LONG:
            return None
        return self.rng.choice(ANNOYED_REACTIONS)

    def _too_many_questions(self, key: Key, user_id: int) -> bool:
        """Count a question (voice, /ask or chat); True when this one is one too many (bad mood only)."""
        now = time.monotonic()
        q = self._questions.get((key, user_id))
        if q is None or now - q.started > QUESTION_WINDOW:
            q = self._questions[key, user_id] = Questions(started=now, limit=self.rng.randint(*TOO_MANY_QUESTIONS))
        q.count += 1
        if q.count >= q.limit and self.enabled(key) and self._place(key).mood == BAD:
            del self._questions[key, user_id]
            return True
        return False

    async def _done_with(self, call: Call, user_id: int) -> bool:
        """Ben has had it with this person's questions: "Nananana", then out they go (if
        they're in his call). Returns True if they were in his call."""
        guild = call.vc.guild
        channel = call.current_channel()
        if not people.is_in(channel, user_id):
            return False
        log.info("Ben is done with %s's questions in %s", user_id, guild.name)
        await call.say(self.sounds.find("nananana") or self.sounds.find("no"))
        member = await people.member(guild, user_id)
        if member is not None and guild.me.guild_permissions.move_members:
            away = self._somewhere_else(guild, member, channel) if self.rng.random() < SEND_AWAY else None
            try:
                await member.move_to(away, reason="Asked Talking Ben too many questions")
                where = f" and sent them to {away.mention}" if away is not None else ". Bye"
                await self._say(channel, f"😠 Ben got sick of <@{user_id}>'s questions{where}.")
            except discord.HTTPException as exc:
                log.info("Couldn't move %s: %s", user_id, exc)
        return True

    async def text_question(self, guild_id: int | None, user_id: int) -> bool:
        """Someone asked Ben something in text (/ask or chat). True when he's done with
        them: then don't answer, reply "Nananana" (and if they're in his call, out they go)."""
        key = key_for(guild_id, user_id)
        if key is None or not self._too_many_questions(key, user_id):
            return False
        call = self.calls.calls.get(guild_id) if guild_id is not None else None
        if call is not None:
            # in the background: the text reply shouldn't wait for him to finish talking
            task = asyncio.create_task(self._done_with(call, user_id), name=f"ben-done-with-{user_id}")
            self._busy.add(task)
            task.add_done_callback(self._busy.discard)
        else:
            log.info("Ben is done with %s's questions (%s)", user_id, key)
        return True

    async def voice_question(self, call: Call, user_id: int, seconds: float) -> bool:
        """Call.voice_hook: returns True if Ben's temper dealt with this question."""
        guild = call.vc.guild
        key = ("guild", guild.id)
        if self._too_many_questions(key, user_id) and await self._done_with(call, user_id):
            return True

        reaction = self.annoyance(guild.id, user_id, seconds >= LONG_VOICE)
        if reaction == IGNORED:
            await self._say(call.current_channel(), f"🙉 Ben ignored <@{user_id}>.")
            return True
        if reaction:
            await call.say(self.sounds.find(reaction))
            return True
        return False

    def _somewhere_else(self, guild: discord.Guild, member, current):
        """A random voice channel (not this one, not a Stage) both Ben and they may be in."""
        options = []
        for channel in guild.voice_channels:
            if channel == current:
                continue
            if channel.user_limit and len(channel.voice_states) >= channel.user_limit:
                continue
            if channel.permissions_for(guild.me).connect and channel.permissions_for(member).connect:
                options.append(channel)
        return self.rng.choice(options) if options else None

    # ───────── good mood ─────────
    def forgiving(self, guild_id: int | None, user_id: int | None) -> bool:
        return self.mood(guild_id, user_id) == GOOD

    def moody_chance(self, guild_id: int | None, user_id: int | None, percent: int) -> float:
        """The chance he ignores a /call, much smaller in a good mood."""
        return percent * FORGIVING if self.forgiving(guild_id, user_id) else float(percent)

    def hangup_works(self, guild_id: int | None, user_id: int | None, percent: int) -> float:
        """The chance a /hangup works for someone who isn't a Friend of Ben, after his mood."""
        return min(100.0, percent * HANGUP_WORKS.get(self.mood(guild_id, user_id), 1.0))

    # ───────── mood swings ─────────
    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="ben-moods")

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(60)
            for guild in list(self.bot.guilds):
                self._place(("guild", guild.id))
            for key in list(self.places):
                try:
                    await self.tick(key)
                except Exception:
                    log.exception("Mood roll failed for %s", key)

    async def tick(self, key: Key, now: float | None = None) -> str | None:
        """Roll if it's time; returns the new mood if it changed."""
        now = time.monotonic() if now is None else now
        place = self._place(key)
        if now < place.next_roll:
            return None
        place.next_roll = now + self.rng.uniform(*ROLL_EVERY)
        if not self.enabled(key):
            return None
        new = next_mood(place.mood, now - place.since, self.rng)
        if new == place.mood:
            return None
        log.info("Ben's mood for %s: %s -> %s", key, place.mood, new)
        place.mood, place.since = new, now
        await self.announce(key, new)
        return new

    async def announce(self, key: Key, mood: str) -> None:
        text = MESSAGES[mood]
        place = self._place(key)
        fresh = place.last_channel is not None and time.monotonic() - place.last_answered < ANNOUNCE_FRESH
        kind, id_ = key
        if kind == "user":
            if fresh:
                user = self.bot.get_user(id_)
                try:
                    user = user or await self.bot.fetch_user(id_)
                    await user.send(embed=discord.Embed(description=text, colour=_colour(mood)))
                except discord.HTTPException as exc:
                    log.info("Couldn't DM %s about Ben's mood: %s", id_, exc)
            return

        guild = self.bot.get_guild(id_)
        if guild is None:
            return
        channels = []
        call = self.calls.calls.get(id_)
        if call is not None and call.current_channel() is not None:
            channels.append(call.current_channel())
        if fresh:
            channel = guild.get_channel_or_thread(place.last_channel)
            if channel is not None and channel not in channels:
                channels.append(channel)
        for channel in channels:
            await self._say(channel, text, _colour(mood))

    @staticmethod
    async def _say(channel, text: str, colour: discord.Colour | None = None) -> None:
        """A line in a text (or voice channel's) chat, if Ben may write there."""
        if channel is None or not channel.permissions_for(channel.guild.me).send_messages:
            return
        try:
            await channel.send(embed=discord.Embed(description=text, colour=colour or discord.Colour.red()),
                               allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            pass


def _colour(mood: str) -> discord.Colour:
    return {GOOD: discord.Colour.green(), BAD: discord.Colour.red()}.get(mood, discord.Colour(0x8B5A2B))
