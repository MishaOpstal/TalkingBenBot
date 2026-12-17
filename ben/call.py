"""One phone call with Ben in one server: joining, listening, answering, hanging up."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import discord

from . import playback
from .guild_settings import SettingsStore
from .listener import BenListener, Conversation
from .sounds import Sounds
from .speech import SpeechModel

log = logging.getLogger("ben.call")

# (guild id, user id) -> ("yes" | "no" | "yapping", file) to answer that person with instead
# of a random answer, or None to answer normally
SpecialAnswer = Callable[[int | None, int], "tuple[str, Path] | None"]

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


def has_people(channel) -> bool:
    return channel is not None and any(not m.bot for m in channel.members)


class Call:
    def __init__(
        self,
        vc: discord.VoiceClient,
        speech: SpeechModel,
        settings: SettingsStore,
        sounds: Sounds,
        special_answer: SpecialAnswer | None = None,
    ) -> None:
        self.vc = vc
        self.special_answer = special_answer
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
        try:
            await self.vc.disconnect(force=True)
        except Exception:
            pass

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
    def _answer_from_thread(self, user_id: int) -> None:
        # called from the listener thread
        self.loop.call_soon_threadsafe(lambda: asyncio.create_task(self.answer(user_id)))

    async def answer(self, user_id: int | None = None) -> tuple[str, Path] | None:
        """Ben answers `user_id`, normally at random. Returns ("yes" | "no" | "yapping", file)."""
        picked = None
        if user_id is not None and self.special_answer is not None:
            picked = self.special_answer(self.guild_id, user_id)
        if picked is None:
            picked = self.sounds.pick_answer(self.settings.get(self.guild_id))
        if picked is not None:
            await self.say(picked[1])
        else:
            self.conversation.ben_done_talking()
        return picked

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


class CallManager:
    """All active calls, one per server."""

    def __init__(self, speech: SpeechModel, settings: SettingsStore, sounds: Sounds) -> None:
        self.speech = speech
        self.settings = settings
        self.sounds = sounds
        self.calls: dict[int, Call] = {}
        self._locks: dict[int, asyncio.Lock] = {}
        self._empty_timers: dict[int, asyncio.Task] = {}
        self._revivals: set[asyncio.Task] = set()
        # Lets someone get a different answer than usual (see drags.py)
        self.special_answer: SpecialAnswer = lambda guild_id, user_id: None

    def pick_answer(self, guild_id: int | None, user_id: int, settings) -> tuple[str, Path] | None:
        """What Ben answers this person: special_answer, or else a random one."""
        return self.special_answer(guild_id, user_id) or self.sounds.pick_answer(settings)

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
            try:
                await vc.disconnect(force=True)
            except Exception:
                pass

        vc = await channel.connect(reconnect=True, timeout=20)
        if isinstance(channel, discord.StageChannel):
            await asyncio.sleep(0.5)
            await playback.become_speaker(guild)

        call = self.calls[guild.id] = Call(vc, self.speech, self.settings, self.sounds,
                                           lambda gid, uid: self.special_answer(gid, uid))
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
                    log.info("Voice connection stuck in %s and Ben isn't in a channel: hanging up",
                             call.vc.guild.name)
                    await self.end(guild_id, play_sound=False)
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
        await call.hang_up(play_sound=play_sound)
        return True

    async def end_all(self) -> None:
        for gid in list(self.calls):
            await self.end(gid, play_sound=False)
