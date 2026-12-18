"""Ben doesn't like being kicked out of a call.

When someone disconnects him, he calls back in (ring, pick up), and instead of his usual
greeting he says "No" and kicks out whoever did it. If they're already gone by then, or
leave before he can kick them, he goes "Argh" instead. Who did it comes from the audit log
(audit.py); without "View Audit Log" he still comes back, but it's just "Argh".

Not every time Ben drops out of voice is a kick: py-cord sometimes repairs the voice
connection by leaving and rejoining (after a move, for example). So he first waits a few
seconds to see if he's back by himself, and if he was gone without anyone kicking him he
just rejoins quietly.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque

import discord

from . import audit, people, playback
from .audit import AuditWatcher
from .call import CallManager
from .sounds import Sounds

log = logging.getLogger("ben.revenge")

# Ben always comes back. Kicked: straight away, and if connecting fails he tries again
# quickly. Dropped by accident: when that keeps happening, each rejoin waits a bit longer, so
# a broken voice connection doesn't hammer Discord.
KICK_RETRY_DELAYS = (0.0, 1.0, 1.0, 2.0)  # seconds; the last one repeats
RETRY_DELAYS = (0.0, 2.0, 5.0, 10.0, 30.0)  # seconds; the last one repeats
RETRY_MEMORY = 2 * 60  # drops further apart than this start from the first delay again
# How long py-cord gets to rejoin by itself before Ben counts as gone
RECONNECT_GRACE = 5.0


class Revenge:
    def __init__(self, calls: CallManager, sounds: Sounds, audit_log: AuditWatcher) -> None:
        self.calls = calls
        self.sounds = sounds
        self.audit = audit_log
        self._rejoins: dict[int, deque[float]] = {}
        self._tasks: set[asyncio.Task] = set()

    # ───────── coming back ─────────
    def _rejoin_delay(self, guild_id: int) -> float:
        """How long to wait before this rejoin: longer the more often it happened lately."""
        now = time.monotonic()
        recent = self._rejoins.setdefault(guild_id, deque())
        while recent and now - recent[0] > RETRY_MEMORY:
            recent.popleft()
        delay = RETRY_DELAYS[min(len(recent), len(RETRY_DELAYS) - 1)]
        recent.append(now)
        return delay

    def _where_to(self, guild: discord.Guild, channel_ids: list[int]):
        """Where Ben comes back to: the first channel with people in it of these, then of
        his trail this session (from where he is to where he began), then the busiest other
        voice channel (not AFK). None only when nobody he may join is in voice at all."""
        busiest = sorted((c for c in guild.voice_channels if c != guild.afk_channel),
                         key=lambda c: len(people.people_in(c)), reverse=True)
        candidates = [guild.get_channel(i) for i in [*channel_ids, *self.calls.trail.back_to_front(guild.id)]]
        candidates += busiest
        for channel in candidates:
            if channel is None or not people.has_people(channel):
                continue
            perms = channel.permissions_for(guild.me)
            if perms.connect and perms.speak:
                return channel
        return None

    async def _connect(self, guild: discord.Guild, channel_ids: list[int], *, why: str, first_delay: float = 0.0,
                       retry_delays: tuple[float, ...] = RETRY_DELAYS):
        """Get Ben into the first of these channels with people in it, retrying (with
        growing waits) until it works. Gives up only when there's no point anymore: none
        has people in it (or Ben may not join it), or someone already started a call.
        Returns the new call or None."""
        attempt = 0
        delay = first_delay
        while True:
            if delay:
                log.info("Waiting %.0f s before getting back into the call in %s", delay, guild.name)
                await asyncio.sleep(delay)
            channel = self._where_to(guild, channel_ids)
            if channel is None:
                log.info("Nobody left to come back to in %s", guild.name)
                return None
            async with self.calls.lock(guild.id):
                if self.calls.get(guild.id) is not None:
                    return None  # someone /call'ed him back already
                try:
                    log.info("%s in %s / %s", why, guild.name, channel.name)
                    return await self.calls.start(channel, ring=False)
                except Exception as exc:
                    # connecting can fail when the voice connection is in a mess: just try again
                    log.warning("Couldn't get back into the call in %s, trying again (%s: %s)", guild.name,
                                type(exc).__name__, exc)
            attempt += 1
            delay = retry_delays[min(attempt, len(retry_delays) - 1)] or 1.0

    def left_voice(self, guild: discord.Guild, channel: discord.abc.Connectable, drag=None) -> None:
        """Ben dropped out of voice during a call without hanging up. Called from
        on_voice_state_update. `drag`: the drag (drags.py) he was still deciding about, if any."""
        self.audit.something_happened(guild)
        channels = [channel.id] + ([drag.home.id] if drag is not None and drag.home.id != channel.id else [])
        task = asyncio.create_task(self._after_leaving(guild, channels, drag), name=f"ben-revenge-{guild.id}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _after_leaving(self, guild: discord.Guild, channels: list[int], drag=None) -> None:
        try:
            call = self.calls.calls.get(guild.id)
            started = time.monotonic()
            # First: did someone kick him? Then there's nothing to wait for. (py-cord sometimes
            # pulls him back in even after a real kick, so being back proves nothing.)
            can_tell = audit.can_read(guild)
            culprit_id = None
            if can_tell:
                culprit_id = await self.audit.who(guild, discord.AuditLogAction.member_disconnect)
            dragging = drag is not None and drag.task is not None and not drag.task.done()
            if culprit_id is not None and dragging:
                drag.task.cancel()  # a real kick: that's what he reacts to, not the drag
                dragging = False
            if culprit_id is None and dragging:
                # py-cord lost him while he was being dragged around: the drag check finishes
                # its job (back home with "Hmm", or stay where there's company) on a fresh connection
                log.info("Ben dropped out during a drag in %s: the drag check takes it from here", guild.name)
                drag.not_kicked.set()
                return
            back = False
            if culprit_id is None:
                # Nobody did (or he can't tell): give py-cord the rest of the grace to rejoin
                back = await self._wait_until_back(guild, RECONNECT_GRACE - (time.monotonic() - started))

            if call is None or self.calls.calls.get(guild.id) is not call:
                return  # a new call started meanwhile (/call, or Ben walking back after a drag)
            if culprit_id is None and (back or can_tell):
                if back:
                    log.info("Ben's voice connection in %s dropped and came back by itself", guild.name)
                    return
                await self.calls.end(guild.id, play_sound=False)
                await self._rejoin_quietly(guild, channels)
                return
            if not can_tell:
                log.warning("Someone kicked Ben out of a call in %s. Give him \"View Audit Log\" so he knows who.",
                            guild.name)
            # Kicked. Even if py-cord pulled him back in, start fresh: that connection is suspect.
            await self.calls.end(guild.id, play_sound=False)
            await self._come_back(guild, channels, culprit_id)
        except Exception:
            log.exception("Ben couldn't come back to %s", guild.name)

    @staticmethod
    async def _wait_until_back(guild: discord.Guild, seconds: float) -> bool:
        """Is Ben back in a voice channel within `seconds`?"""
        deadline = time.monotonic() + max(seconds, 0.0)
        while True:
            if guild.me.voice is not None and guild.me.voice.channel is not None:
                return True
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(0.25)

    async def rescue(self, guild: discord.Guild, channel_ids: list[int]) -> None:
        """Getting Ben (back) into a call failed, or he vanished while no call was set up
        (walking back after a drag, a stuck connection). Someone may have disconnected him
        just then: if so, he comes back for them like after any kick; otherwise he just keeps
        trying until he's back. Called from drags.py and CallManager."""
        self.audit.something_happened(guild)
        try:
            culprit_id = None
            if audit.can_read(guild):
                culprit_id = await self.audit.who(guild, discord.AuditLogAction.member_disconnect)
            if culprit_id is not None:
                await self._come_back(guild, channel_ids, culprit_id)
            else:
                await self._connect(guild, channel_ids, why="Getting back into the call",
                                    retry_delays=KICK_RETRY_DELAYS)
        except Exception:
            log.exception("Ben couldn't get back into the call in %s", guild.name)

    def rescue_soon(self, guild: discord.Guild, channel_ids: list[int]) -> None:
        task = asyncio.create_task(self.rescue(guild, channel_ids), name=f"ben-rescue-{guild.id}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def call_back(self, guild: discord.Guild, channel, culprit_id: int, delay: float = 3.0) -> None:
        """Someone (not a friend) hung up on Ben: he pretends to go, then calls right back,
        like after a kick. Called from /hangup."""
        await asyncio.sleep(delay)
        try:
            await self._come_back(guild, [channel.id], culprit_id, what="hung up on Ben")
        except Exception:
            log.exception("Ben couldn't call back in %s", guild.name)

    async def _come_back(self, guild: discord.Guild, channel_ids: list[int], culprit_id: int | None,
                         what: str = "kicked Ben out of the call") -> None:
        # Back where he was, or else where he was dragged from, or else wherever the culprit is
        culprit_channel = people.voice_channel_of(guild, culprit_id) if culprit_id is not None else None
        if culprit_channel is not None and culprit_channel.id not in channel_ids:
            channel_ids = [*channel_ids, culprit_channel.id]
        call = await self._connect(guild, channel_ids, why=f"Kicked out by {culprit_id}, coming back",
                                   retry_delays=KICK_RETRY_DELAYS)
        if call is None:
            return
        channel = call.current_channel()

        kicked = False
        if self.calls.mood_for(guild.id, culprit_id) == "good":
            # good mood: no hard feelings, he comes back laughing
            async with call.talking():
                await playback.play_sequence(call.vc, self.sounds.ring_only())
                await playback.play(call.vc, self.sounds.find("hohoho") or self.sounds.find("hehehe"))
            await self._announce(channel, culprit_id, kicked, laughing=True, what=what)
            return
        async with call.talking():
            await playback.play_sequence(call.vc, self.sounds.ring_only())
            if self._in_call(call, culprit_id):
                await playback.play(call.vc, self.sounds.find("no"))
                if self._in_call(call, culprit_id):  # did they flee while he said no?
                    culprit = await people.member(guild, culprit_id)
                    kicked = culprit is not None and await self._kick(culprit)
            if not kicked:
                await playback.play(call.vc, self.sounds.find("argh") or self.sounds.find("no"))
        await self._announce(channel, culprit_id, kicked, what=what)

    async def _rejoin_quietly(self, guild: discord.Guild, channel_ids: list[int]) -> None:
        """Ben lost the connection, nobody kicked him: just get back in."""
        await self._connect(guild, channel_ids, why="Lost the connection (nobody kicked him), rejoining",
                            first_delay=self._rejoin_delay(guild.id))

    @staticmethod
    def _in_call(call, user_id: int | None) -> bool:
        return not call.ended and people.is_in(call.current_channel(), user_id)

    @staticmethod
    async def _kick(member: discord.Member) -> bool:
        if not member.guild.me.guild_permissions.move_members:
            log.info("Ben wants to kick %s but has no \"Move Members\"", member)
            return False
        try:
            await member.move_to(None, reason="Kicked Talking Ben out of the call")
            return True
        except discord.HTTPException as exc:
            log.info("Couldn't kick %s: %s", member, exc)
            return False

    @staticmethod
    async def _announce(channel, culprit_id: int | None, kicked: bool, laughing: bool = False,
                        what: str = "kicked Ben out of the call") -> None:
        """A line in the voice channel's own chat, if Ben may write there."""
        if channel is None or not channel.permissions_for(channel.guild.me).send_messages:
            return
        who = f"<@{culprit_id}>" if culprit_id else "Someone"
        text = f"📞 {who} {what}. Ben came back. "
        if laughing:
            text += "He's in too good a mood to care. Hohoho."
        else:
            text += "Ben did not like that. Bye." if kicked else "Argh."
        try:
            await channel.send(embed=discord.Embed(description=text, colour=discord.Colour.red()),
                               allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            pass
