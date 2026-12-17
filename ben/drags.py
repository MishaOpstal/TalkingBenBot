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

from . import playback
from .audit import AuditWatcher
from .call import CallManager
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


@dataclass
class Banished:
    dest_id: int
    send_backs: int  # times Ben still sends them off when they come back
    until: float


def has_company(channel) -> bool:
    return any(not m.bot for m in channel.members)


class Drags:
    def __init__(self, calls: CallManager, sounds: Sounds, audit_log: AuditWatcher) -> None:
        self.calls = calls
        self.sounds = sounds
        self.audit = audit_log
        self._pending: dict[int, Drag] = {}
        self._own_move: dict[int, int] = {}  # guild id -> channel Ben is moving himself to
        self._strikes: dict[tuple[int, int], tuple[int, float]] = {}  # (guild, user) -> (count, last drag)
        self._banished: dict[tuple[int, int], Banished] = {}
        self._teased: set[tuple[int, int]] = set()  # (guild, user) whose next answer is "nananana"
        self._tasks: set[asyncio.Task] = set()

    def _spawn(self, coro, name: str) -> asyncio.Task:
        task = asyncio.create_task(coro, name=name)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    # ───────── for the rest of Ben ─────────
    def judging(self, guild_id: int) -> bool:
        """Ben was just dragged and is waiting to see if anyone joins him: don't hang up yet."""
        return guild_id in self._pending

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
        """Ben's channel changed while he stayed connected."""
        if self._own_move.pop(guild.id, None) == after.id:
            return  # he walked there himself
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

    def member_moved(self, member: discord.Member, before, after) -> None:
        """Someone else's voice channel changed."""
        if member.bot or after is None or before == after:
            return
        guild = member.guild
        drag = self._pending.get(guild.id)
        if drag is not None and after.id == drag.dest.id:
            drag.company.set()

        call = self.calls.get(guild.id)
        if call is not None and call.vc.channel is not None and after.id == call.vc.channel.id:
            self._came_back(guild, member)

    # ───────── being dragged ─────────
    async def _judge(self, guild: discord.Guild, drag: Drag) -> None:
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
            call = await self._connected_call(guild.id)
            if call is None:
                return
            if has_company(call.vc.channel):
                log.info("Dragged to %s in %s, and there's company", drag.dest.name, guild.name)
                await call.say(self.sounds.find("uhh"))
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

    async def _go_home(self, guild: discord.Guild, call, drag: Drag, mover_id: int | None) -> None:
        strikes = self._strike(guild.id, mover_id) if mover_id else 0
        log.info("Dragged to an empty channel in %s by %s (strike %d), going back", guild.name, mover_id, strikes)

        home = guild.get_channel(drag.home.id)
        perms = home.permissions_for(guild.me) if home is not None else None
        if home is None or not (perms.connect and perms.speak) or not has_company(home):
            await self.calls.end(guild.id, play_sound=False)  # nowhere (or nobody) to go back to
            return

        self._own_move[guild.id] = home.id
        await call.vc.move_to(home)
        if isinstance(home, discord.StageChannel):
            await playback.become_speaker(guild)
        call = await self._connected_call(guild.id)  # py-cord may reconnect after the move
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
        member = guild.get_member(mover_id)
        if member is None or member.voice is None or member.voice.channel is None:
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

        call = self.calls.get(guild.id)
        if banished.send_backs > 0:
            banished.send_backs -= 1
            banished.until = time.monotonic() + BANISH_MEMORY

            async def send_off_again():
                await call.say(self.sounds.find("argh"))
                await self._send_off(member, dest)

            self._spawn(send_off_again(), f"ben-banish-{guild.id}")
        else:
            del self._banished[key]
            self._teased.add(key)
            log.info("%s came back to %s for the 3rd time, Ben gives up", member, guild.name)
            self._spawn(call.say(self.sounds.find("hehehe")), f"ben-hehehe-{guild.id}")
