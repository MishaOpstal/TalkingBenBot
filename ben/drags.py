"""Dragging Ben to another voice channel.

Fine, as long as he isn't alone there: if someone is already in the new channel, or joins
within 5 seconds, he says "uhh" and carries on.

Left alone for 5 seconds, he goes back to where he was and says "hmm", and remembers who
dragged him (from the audit log, see audit.py). The 3rd time the same person does that,
with less than a minute between each drag, he goes "Argh" and moves *them* into that
empty channel instead. The next 2 times they come back he sends them off again ("Argh");
the 3rd time they come back he gives up with a "hehehe", but the next answer that person
gets from him (voice, /ask or chat) is "nananana".
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path

import discord

from .audit import AuditWatcher
from . import people
from .call import CallManager
from .people import has_people
from .sounds import Sounds

log = logging.getLogger("ben.drags")

COMPANY_WAIT = 5.0  # seconds someone has to show up in the new channel
STRIKE_WINDOW = 60.0  # seconds between drags for them to add up
STRIKES_TO_BANISH = 3
SEND_BACKS = 2  # after the first banishment, how often he sends them off again
BANISH_MEMORY = 10 * 60  # forget about a banishment after this long without them coming back


@dataclass
class Drag:
    """A drag Ben is still making his mind up about."""
    home: discord.abc.Connectable
    dest: discord.abc.Connectable
    company: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task | None = None
    # py-cord lost the connection during the drag (drag him around fast and it can't keep up)
    dropped: bool = False
    # set by revenge.py once it's sure nobody kicked him (if someone did, it cancels the drag)
    not_kicked: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass
class Banished:
    dest_id: int
    send_backs: int  # times Ben still sends them off when they come back
    until: float


def has_company(channel) -> bool:
    return has_people(channel)


class Drags:
    def __init__(self, calls: CallManager, sounds: Sounds, audit_log: AuditWatcher) -> None:
        self.calls = calls
        self.sounds = sounds
        self.audit = audit_log
        self._pending: dict[int, Drag] = {}
        self._strikes: dict[tuple[int, int], tuple[int, float]] = {}  # (guild, user) -> (count, last drag)
        self._banished: dict[tuple[int, int], Banished] = {}
        self._teased: set[tuple[int, int]] = set()  # (guild, user) whose next answer is "nananana"
        self._tasks: set[asyncio.Task] = set()
        # (guild, channel ids) -> None: gets Ben back in when walking back failed (revenge.rescue)
        self.rescue = None

    def _spawn(self, coro, name: str) -> asyncio.Task:
        task = asyncio.create_task(coro, name=name)
        self._tasks.add(task)
        task.add_done_callback(self._done)
        return task

    def _done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.error("%s failed", task.get_name(), exc_info=task.exception())

    # ───────── for the rest of Ben ─────────
    def special_answer(self, guild_id: int | None, user_id: int) -> tuple[str, Path] | None:
        """ "nananana" for someone Ben is teasing, once. None means answer normally."""
        key = (guild_id, user_id)
        if key not in self._teased:
            return None
        path = self.sounds.find("nananana")
        self._teased.discard(key)
        return ("yapping", path) if path else None

    # ───────── voice events ─────────
    def ben_moved(self, guild: discord.Guild, before, after) -> None:
        """Someone moved Ben to another channel. (Ben never moves himself: he walks back
        by leaving and joining, which doesn't count as a move.)"""
        self.audit.something_happened(guild)
        previous = self._pending.pop(guild.id, None)
        home = before
        if previous is not None:  # dragged on again before he made up his mind
            home = previous.home
            if previous.task:
                previous.task.cancel()
        drag = Drag(home=home, dest=after)
        self._pending[guild.id] = drag
        drag.task = self._spawn(self._judge(guild, drag), f"ben-drag-{guild.id}")

    def ben_left(self, guild: discord.Guild) -> Drag | None:
        """Ben dropped out of voice. Returns the drag he was still deciding about, if any:
        unless revenge.py finds out someone kicked him (then it cancels the drag), the drag
        check finishes its job with a fresh connection."""
        drag = self._pending.get(guild.id)
        if drag is not None:
            drag.dropped = True
        return drag

    def member_moved(self, member: discord.Member, before, after) -> None:
        """Someone else's voice channel changed."""
        if member.bot or after is None or before == after:
            return
        guild = member.guild
        drag = self._pending.get(guild.id)
        if drag is not None and after.id == drag.dest.id:
            drag.company.set()

        # the registered call, also while its connection is reconnecting
        call = self.calls.calls.get(guild.id)
        ben_channel = call.current_channel() if call is not None else None
        if ben_channel is not None and after.id == ben_channel.id:
            self._came_back(guild, member)

    # ───────── being dragged ─────────
    @staticmethod
    async def _where_is_ben(guild: discord.Guild, wait: float = 5.0):
        """Ben's voice channel according to Discord. Right after a drag py-cord may be
        rejoining for a moment, so give it a few seconds."""
        for _ in range(max(int(wait / 0.25), 1)):
            voice = guild.me.voice
            if voice is not None and voice.channel is not None:
                return voice.channel
            await asyncio.sleep(0.25)
        return None

    async def _reconnect(self, guild: discord.Guild, old_call, channel):
        """A fresh connection in `channel` (like /call). Returns the new call, or None if
        another call took over meanwhile or it failed (then revenge.rescue takes over)."""
        failed = False
        async with self.calls.lock(guild.id):
            if self.calls.calls.get(guild.id) is not old_call:
                return None  # someone /call'ed, hung up, or a kick comeback took over meanwhile
            try:
                return await self.calls.start(channel, ring=False)
            except Exception as exc:
                # e.g. someone disconnected him right while he was connecting
                log.warning("Connecting to %s in %s failed (%s: %s)", channel.name, guild.name,
                            type(exc).__name__, exc)
                failed = True
        if failed and self.rescue is not None:
            await self.rescue(guild, [channel.id])
        return None

    async def _judge(self, guild: discord.Guild, drag: Drag) -> None:
        call = self.calls.calls.get(guild.id)
        dest_id = drag.dest.id
        mover = self._spawn(
            self.audit.who(guild, discord.AuditLogAction.member_move,
                           match=lambda e: getattr(e.extra.channel, "id", None) == dest_id),
            f"ben-drag-who-{guild.id}",
        )
        try:
            if not has_company(drag.dest):
                try:
                    await asyncio.wait_for(drag.company.wait(), COMPANY_WAIT)
                except asyncio.TimeoutError:
                    pass
            if call is None or self.calls.calls.get(guild.id) is not call:
                log.info("Dragged in %s, but the call ended meanwhile", guild.name)
                return
            here = await self._where_is_ben(guild, wait=0 if drag.dropped else 5.0)
            if here is None:
                # py-cord lost him during the drag: do what the drag deserves, on a fresh connection.
                # First let revenge.py check nobody kicked him (then it cancels this instead).
                try:
                    await asyncio.wait_for(drag.not_kicked.wait(), 5.0)
                except asyncio.TimeoutError:
                    pass
                if self.calls.calls.get(guild.id) is not call:
                    return
                if has_company(drag.dest):
                    log.info("Lost during a drag to %s in %s, where there's company: rejoining there",
                             drag.dest.name, guild.name)
                    live = await self._reconnect(guild, call, drag.dest)
                    if live is not None:
                        await live.say(self.sounds.find("uhh"))
                    return
                await self._go_home(guild, call, drag, await mover)
                return
            if here.id == drag.home.id:
                log.info("Dragged in %s, but he's back home already", guild.name)
                return
            if has_company(here):
                log.info("Dragged to %s in %s, and there's company", here.name, guild.name)
                live = await self._connected_call(guild.id)
                if live is not None:
                    await live.say(self.sounds.find("uhh"))
                return
            await self._go_home(guild, call, drag, await mover)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Ben couldn't deal with being dragged in %s", guild.name)
        finally:
            if not mover.done():
                mover.cancel()
            if self._pending.get(guild.id) is drag:
                del self._pending[guild.id]

    async def _connected_call(self, guild_id: int, wait: float = 5.0):
        """The call, once its voice connection is up (it can be reconnecting right after a move)."""
        for _ in range(int(wait / 0.25)):
            call = self.calls.get(guild_id)
            if call is not None or guild_id not in self.calls.calls:
                return call
            await asyncio.sleep(0.25)
        return self.calls.get(guild_id)

    def _strike(self, guild_id: int, user_id: int) -> int:
        now = time.monotonic()
        count, last = self._strikes.get((guild_id, user_id), (0, 0.0))
        if now - last > STRIKE_WINDOW:
            count = 0
        count += 1
        self._strikes[guild_id, user_id] = (count, now)
        return count

    async def _go_home(self, guild: discord.Guild, old_call, drag: Drag, mover_id: int | None) -> None:
        good_mood = self.calls.mood_for(guild.id, mover_id) == "good"
        strikes = self._strike(guild.id, mover_id) if mover_id and not good_mood else 0  # good mood: forgiven
        log.info("Dragged to an empty channel in %s by %s (strike %d), going back", guild.name, mover_id, strikes)

        home = guild.get_channel(drag.home.id)
        perms = home.permissions_for(guild.me) if home is not None else None
        if home is None or not (perms.connect and perms.speak):
            return  # nowhere to go back to: he stays (and hangs up after 2 minutes alone)

        # Walk back by hanging up here and joining there: a fresh connection, like /call.
        # (Moving the existing connection makes py-cord reconnect in ways that can lose him.)
        call = await self._reconnect(guild, old_call, home)
        if call is None:
            return

        if strikes < STRIKES_TO_BANISH:
            await call.say(self.sounds.find("hmm"))
            return

        self._strikes.pop((guild.id, mover_id), None)
        await call.say(self.sounds.find("argh"))
        dest = guild.get_channel(drag.dest.id)
        if dest is None or not guild.me.guild_permissions.move_members:
            return
        # Not in voice right now? Then he gets sent off as soon as he joins Ben.
        banished = Banished(dest.id, SEND_BACKS, time.monotonic() + BANISH_MEMORY)
        member = await people.member(guild, mover_id) if people.voice_channel_of(guild, mover_id) else None
        if member is None:
            banished.send_backs += 1
        else:
            await self._send_off(member, dest)
        self._banished[guild.id, mover_id] = banished

    # ───────── the one who dragged him ─────────
    @staticmethod
    async def _send_off(member: discord.Member, dest) -> bool:
        try:
            await member.move_to(dest, reason="Kept dragging Talking Ben around")
            log.info("Sent %s off to %s", member, dest.name)
            return True
        except discord.HTTPException as exc:
            log.info("Couldn't move %s: %s", member, exc)
            return False

    def _came_back(self, guild: discord.Guild, member: discord.Member) -> None:
        key = (guild.id, member.id)
        banished = self._banished.get(key)
        if banished is None:
            return
        dest = guild.get_channel(banished.dest_id)
        if time.monotonic() > banished.until or dest is None:
            del self._banished[key]
            return

        if banished.send_backs > 0:
            banished.send_backs -= 1
            banished.until = time.monotonic() + BANISH_MEMORY
            log.info("%s came back to %s while banished, sending them off again", member, guild.name)
            self._spawn(self._say_then(guild, "argh", self._send_off(member, dest)), f"ben-banish-{guild.id}")
        else:
            del self._banished[key]
            self._teased.add(key)
            log.info("%s came back to %s for the 3rd time, Ben gives up", member, guild.name)
            self._spawn(self._say_then(guild, "hehehe"), f"ben-hehehe-{guild.id}")

    async def _say_then(self, guild: discord.Guild, sound: str, then=None) -> None:
        """Say `sound` once Ben's voice connection works (it may be reconnecting), then do `then`.
        `then` happens even if he couldn't say it."""
        try:
            call = await self._connected_call(guild.id, wait=15.0)
            if call is not None:
                await call.say(self.sounds.find(sound))
            else:
                log.info("Couldn't say %s in %s: no voice connection", sound, guild.name)
        finally:
            if then is not None:
                await then
