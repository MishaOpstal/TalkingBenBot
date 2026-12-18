"""One phone call with Ben in one server: joining, listening, answering, hanging up."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import discord

from . import playback
from .people import has_people
from .guild_settings import SettingsStore
from .listener import BenListener, Conversation
from .sounds import Sounds
from .speech import SpeechModel

log = logging.getLogger("ben.call")

# (guild id, user id) -> ("yes" | "no" | "yapping", file) to answer that person with instead
# of a random answer, or None to answer normally
SpecialAnswer = Callable[[int | None, int], "tuple[str, Path] | None"]
# What pick_answer returns as the kind when Ben ignores someone (no sound then)
IGNORED = "ignored"

WATCHDOG_SECONDS = 3.0
# Someone who just joined can't hear Ben yet: their client still has to connect to the voice
# server and get the call's new encryption keys, so anything he says right away gets cut off.
# Ben waits this long after anyone (him included) joins before he says anything.
JOIN_SETTLE_SECONDS = 1.0
# Ben hangs up after his channel has had nobody (human) in it for this long.
EMPTY_HANGUP_SECONDS = 120.0
# py-cord sometimes gets stuck rebuilding a voice connection: Ben looks present but can't
# hear or talk. After this long without a working connection he connects again from scratch.
STUCK_SECONDS = 12.0




class Call:
    def __init__(
        self,
        vc: discord.VoiceClient,
        speech: SpeechModel,
        settings: SettingsStore,
        sounds: Sounds,
        pick: Callable[[int, int | None], "tuple[str, Path | None] | None"] | None = None,
        voice_hook: Callable[["Call", int, float], Awaitable[bool]] | None = None,
    ) -> None:
        self.vc = vc
        # (guild id, user id) -> what Ben answers; set by CallManager
        self.pick = pick
        # Gets a voice question first (call, user id, seconds) and returns True if it dealt
        # with it itself (mood.py: ignoring or disconnecting someone)
        self.voice_hook = voice_hook
        self.guild_id = vc.guild.id
        self.settings = settings
        self.sounds = sounds
        self.loop = asyncio.get_running_loop()
        self.conversation = Conversation(
            speech, lambda: settings.get(self.guild_id), self._answer_from_thread
        )
        self.listener: BenListener | None = None
        self._secret_key: bytes | None = None
        self._watchdog: asyncio.Task | None = None
        # Called when the voice connection stays down (set by CallManager)
        self.on_stuck: Callable[[Call], None] | None = None
        self._talk_lock = asyncio.Lock()
        self._quiet_until = time.monotonic() + JOIN_SETTLE_SECONDS  # Ben himself just joined
        self.started_at = time.monotonic()
        self.ended = False

    def someone_joined(self) -> None:
        """Someone (or Ben, after being moved) just joined Ben's channel: give them a second."""
        self._quiet_until = max(self._quiet_until, time.monotonic() + JOIN_SETTLE_SECONDS)

    def current_channel(self):
        """The channel Ben is in according to Discord, or else according to py-cord."""
        me = self.vc.guild.me
        return (me.voice.channel if me is not None and me.voice is not None else None) or self.vc.channel

    # ───────── lifecycle ─────────
    async def start(self, *, ring: bool = True) -> None:
        if ring:
            async with self.talking():
                await playback.play_sequence(self.vc, self.sounds.call_sequence())
        self.start_listening()
        self._watchdog = asyncio.create_task(self._watch(), name=f"ben-watchdog-{self.guild_id}")

    async def hang_up(self, *, play_sound: bool = True) -> None:
        if self.ended:
            return
        self.ended = True
        if self._watchdog:
            self._watchdog.cancel()
        self.stop_listening()
        if play_sound and self.vc.is_connected():
            async with self._talk_lock:
                await playback.play(self.vc, self.sounds.hang_up())
        await playback.disconnect(self.vc)

    # ───────── listening ─────────
    def start_listening(self) -> None:
        if self.ended or not self.vc.is_connected():
            return
        self.stop_listening()
        self.conversation.reset()
        self.listener = BenListener(self.conversation)
        try:
            self.vc.start_recording(self.listener)
            self._secret_key = bytes(self.vc.secret_key or [])
            log.info("Listening in %s / %s", self.vc.guild.name, self.vc.channel)
        except Exception:
            log.exception("Could not start listening")
            self.listener.stop()
            self.listener = None

    def stop_listening(self) -> None:
        if self.listener is not None:
            self.listener.stop()
            self.listener = None
        try:
            if self.vc.is_recording():
                self.vc.stop_recording()
        except Exception:
            pass

    async def _watch(self) -> None:
        """Restart listening if py-cord's receiver died or the voice connection was renewed,
        and report a voice connection that stays down."""
        down_since: float | None = None
        while not self.ended:
            await asyncio.sleep(WATCHDOG_SECONDS)
            if not self.vc.is_connected():
                down_since = down_since or time.monotonic()
                if time.monotonic() - down_since >= STUCK_SECONDS and self.on_stuck is not None:
                    log.warning("Voice connection in %s has been down for %.0f s", self.vc.guild.name,
                                time.monotonic() - down_since)
                    self.on_stuck(self)
                    return
                continue
            down_since = None
            key = bytes(self.vc.secret_key or [])
            if not self.vc.is_recording() or (self._secret_key and key != self._secret_key):
                log.info("Voice receiver stopped or reconnected, restarting it")
                self.start_listening()

    # ───────── answering ─────────
    def _answer_from_thread(self, user_id: int, seconds: float = 0.0) -> None:
        # called from the listener thread
        self.loop.call_soon_threadsafe(lambda: asyncio.create_task(self.answer(user_id, seconds)))

    async def answer(self, user_id: int | None = None, seconds: float = 0.0) -> tuple[str, Path] | None:
        """Ben answers `user_id` (who asked a question `seconds` long), normally at random.
        Returns ("yes" | "no" | "yapping", file), or None if he didn't say anything."""
        if user_id is not None and self.voice_hook is not None:
            try:
                handled = await self.voice_hook(self, user_id, seconds)
            except Exception:
                log.exception("Mood hook failed")
                handled = False
            if handled:
                self.conversation.ben_done_talking()
                return None
        if self.pick is not None:
            picked = self.pick(self.guild_id, user_id)
        else:
            picked = self.sounds.pick_answer(self.settings.get(self.guild_id))
        if picked is not None and picked[1] is not None:
            await self.say(picked[1])
            return picked
        self.conversation.ben_done_talking()
        return None

    @asynccontextmanager
    async def talking(self) -> AsyncIterator[None]:
        """Everything played inside this block is one turn of Ben talking: nobody can call
        his name meanwhile, and other sounds wait until he's done."""
        async with self._talk_lock:
            self.conversation.busy = True
            try:
                wait = self._quiet_until - time.monotonic()
                if wait > 0:  # someone just joined, let them connect first
                    await asyncio.sleep(wait)
                yield
            finally:
                self.conversation.ben_done_talking()

    async def say(self, path: Path | None) -> None:
        """Ben plays one sound."""
        if self.ended or path is None:
            return
        async with self.talking():
            await playback.play(self.vc, path)


TRAIL_LENGTH = 10  # channels remembered per session
SESSION_GAP = 10 * 60  # out of voice this long (seconds) and the session (and its trail) is over


class Trail:
    """The voice channels Ben has been in during his current session in each server, newest
    last. When he has to find his way back (kicked, connection lost), he retraces it from
    where he is now to where he began. A session ends once he's been out of voice for 10
    minutes; the next time he joins, a new one starts."""

    def __init__(self) -> None:
        self._channels: dict[int, list[int]] = {}
        self._left_at: dict[int, float] = {}

    def _expire(self, guild_id: int) -> None:
        left = self._left_at.get(guild_id)
        if left is not None and time.monotonic() - left > SESSION_GAP:
            self._channels.pop(guild_id, None)
            self._left_at.pop(guild_id, None)

    def visit(self, guild_id: int, channel_id: int) -> None:
        """Ben is now in this channel."""
        self._expire(guild_id)
        self._left_at.pop(guild_id, None)
        trail = self._channels.setdefault(guild_id, [])
        if channel_id in trail:
            trail.remove(channel_id)
        trail.append(channel_id)
        del trail[:-TRAIL_LENGTH]

    def left(self, guild_id: int) -> None:
        """Ben is out of voice now (the session ends if he stays out)."""
        self._left_at.setdefault(guild_id, time.monotonic())

    def back_to_front(self, guild_id: int) -> list[int]:
        """The channels of this session, from where he is (or was last) to where he began."""
        self._expire(guild_id)
        return list(reversed(self._channels.get(guild_id, [])))


class CallManager:
    """All active calls, one per server."""

    def __init__(self, speech: SpeechModel, settings: SettingsStore, sounds: Sounds) -> None:
        self.speech = speech
        self.settings = settings
        self.sounds = sounds
        self.calls: dict[int, Call] = {}
        self._locks: dict[int, asyncio.Lock] = {}
        self._empty_timers: dict[int, asyncio.Task] = {}
        self.last_ended: dict[int, float] = {}  # guild id -> when its last call ended (monotonic)
        self.trail = Trail()  # the channels Ben has been in this session (bot.py keeps it up to date)
        self._revivals: set[asyncio.Task] = set()
        # (guild, channel ids) -> None: gets Ben back in when he vanished (revenge.rescue_soon)
        self.on_lost: Callable[[discord.Guild, list[int]], None] | None = None
        # Hooks, set in bot.py:
        # someone gets a different answer than usual (drags.py: "nananana")
        self.special_answer: SpecialAnswer = lambda guild_id, user_id: None
        # (guild id, user id, long request?) -> None, IGNORED, or a sound name (mood.py)
        self.annoyance: Callable[[int | None, int | None, bool], str | None] = lambda g, u, long: None
        # (guild id, user id) -> "neutral" | "good" | "bad" (mood.py)
        self.mood_for: Callable[[int | None, int | None], str] = lambda g, u: "neutral"
        # see Call.voice_hook
        self.voice_hook: Callable[[Call, int, float], Awaitable[bool]] | None = None

    def pick_answer(self, guild_id: int | None, user_id: int | None, settings,
                    long: bool = False) -> tuple[str, Path | None] | None:
        """What Ben answers this person: a special answer, an annoyed one (bad mood, long
        request), or else a random one tilted by his mood. (IGNORED, None) means he ignores them.
        guild_id is None for DMs, and for servers Ben isn't in."""
        if user_id is not None:
            special = self.special_answer(guild_id, user_id)
            if special is not None:
                return special
        annoyed = self.annoyance(guild_id, user_id, long)
        if annoyed == IGNORED:
            return IGNORED, None
        if annoyed:
            path = self.sounds.find(annoyed)
            if path is not None:
                return ("no" if annoyed == "no" else "yapping"), path
        return self.sounds.pick_answer(settings, self.mood_for(guild_id, user_id))

    async def _voice_hook(self, call: Call, user_id: int, seconds: float) -> bool:
        return await self.voice_hook(call, user_id, seconds) if self.voice_hook is not None else False

    def lock(self, guild_id: int) -> asyncio.Lock:
        """Held while Ben is joining or leaving, so two /call's can't trip over each other."""
        return self._locks.setdefault(guild_id, asyncio.Lock())

    def get(self, guild_id: int | None) -> Call | None:
        call = self.calls.get(guild_id) if guild_id else None
        if call and (call.ended or not call.vc.is_connected()):
            return None
        return call

    async def start(self, channel: discord.VoiceChannel | discord.StageChannel, *, ring: bool = True) -> Call:
        guild = channel.guild
        await self.end(guild.id, play_sound=False)

        vc = guild.voice_client
        if vc is not None:  # leftover/ghost connection
            await playback.disconnect(vc)

        vc = await channel.connect(reconnect=True, timeout=20)
        if isinstance(channel, discord.StageChannel):
            await asyncio.sleep(0.5)
            await playback.become_speaker(guild)

        call = self.calls[guild.id] = Call(
            vc, self.speech, self.settings, self.sounds,
            pick=lambda gid, uid: self.pick_answer(gid, uid, self.settings.get(gid)),
            voice_hook=lambda c, uid, seconds: self._voice_hook(c, uid, seconds),
        )
        call.on_stuck = lambda stuck: self._spawn_revive(guild.id, stuck)
        self.watch_empty(guild.id)
        await call.start(ring=ring)
        return call

    # ───────── stuck connections ─────────
    def _spawn_revive(self, guild_id: int, call: Call) -> None:
        task = asyncio.create_task(self._revive(guild_id, call), name=f"ben-revive-{guild_id}")
        self._revivals.add(task)
        task.add_done_callback(self._revivals.discard)

    async def _revive(self, guild_id: int, call: Call) -> None:
        """Replace a call whose voice connection got stuck with a fresh one, same channel."""
        try:
            async with self.lock(guild_id):
                if self.calls.get(guild_id) is not call or call.ended:
                    return
                me = call.vc.guild.me
                channel = me.voice.channel if me is not None and me.voice is not None else None
                if channel is None:
                    log.info("Voice connection stuck in %s and Ben isn't in a channel: getting back in",
                             call.vc.guild.name)
                    last = call.vc.channel
                    await self.end(guild_id, play_sound=False)
                    if self.on_lost is not None and last is not None:
                        self.on_lost(call.vc.guild, [last.id])
                    return
                log.warning("Voice connection stuck in %s / %s, connecting again", call.vc.guild.name, channel.name)
                await self.start(channel, ring=False)
        except Exception:
            log.exception("Couldn't reconnect the stuck call in guild %s", guild_id)

    # ───────── hanging up when nobody's there ─────────
    def watch_empty(self, guild_id: int) -> None:
        """Call this whenever people come or go: starts the hang-up countdown when Ben's
        channel is empty, and stops it when someone's there."""
        call = self.calls.get(guild_id)
        timer = self._empty_timers.get(guild_id)
        if call is None or has_people(call.current_channel()):
            if timer is not None:
                timer.cancel()
                del self._empty_timers[guild_id]
            return
        if timer is None or timer.done():
            self._empty_timers[guild_id] = asyncio.create_task(
                self._hang_up_when_still_empty(guild_id, call), name=f"ben-empty-{guild_id}")

    async def _hang_up_when_still_empty(self, guild_id: int, call: Call) -> None:
        await asyncio.sleep(EMPTY_HANGUP_SECONDS)
        if self.calls.get(guild_id) is not call or has_people(call.current_channel()):
            return
        log.info("Nobody in the call in %s for %.0f s, hanging up", call.vc.guild.name, EMPTY_HANGUP_SECONDS)
        await self.end(guild_id, play_sound=False)

    async def end(self, guild_id: int, *, play_sound: bool = True) -> bool:
        timer = self._empty_timers.pop(guild_id, None)
        if timer is not None and timer is not asyncio.current_task():
            timer.cancel()
        call = self.calls.pop(guild_id, None)
        if call is None:
            return False
        self.last_ended[guild_id] = time.monotonic()
        await call.hang_up(play_sound=play_sound)
        return True

    async def end_all(self) -> None:
        for gid in list(self.calls):
            await self.end(gid, play_sound=False)
