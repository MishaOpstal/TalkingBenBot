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

from . import audit, playback
from .audit import AuditWatcher
from .call import CallManager
from .sounds import Sounds

log = logging.getLogger("ben.revenge")

# Give up after this many comebacks in a row, so a determined admin can still get rid of him.
MAX_COMEBACKS = 3
COMEBACK_WINDOW = 5 * 60  # seconds
# How long py-cord gets to rejoin by itself before Ben counts as gone
RECONNECT_GRACE = 5.0


class Revenge:
    def __init__(self, calls: CallManager, sounds: Sounds, audit_log: AuditWatcher) -> None:
        self.calls = calls
        self.sounds = sounds
        self.audit = audit_log
        self._comebacks: dict[int, deque[float]] = {}
        self._tasks: set[asyncio.Task] = set()

    # ───────── coming back ─────────
    def _may_come_back(self, guild_id: int) -> bool:
        now = time.monotonic()
        recent = self._comebacks.setdefault(guild_id, deque())
        while recent and now - recent[0] > COMEBACK_WINDOW:
            recent.popleft()
        if len(recent) >= MAX_COMEBACKS:
            return False
        recent.append(now)
        return True

    def left_voice(self, guild: discord.Guild, channel: discord.abc.Connectable) -> None:
        """Ben dropped out of voice during a call without hanging up. Called from
        on_voice_state_update."""
        self.audit.something_happened(guild)
        task = asyncio.create_task(self._after_leaving(guild, channel), name=f"ben-revenge-{guild.id}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _after_leaving(self, guild: discord.Guild, channel) -> None:
        try:
            call = self.calls.calls.get(guild.id)
            # Look up who did it right away, while waiting to see if py-cord rejoins by itself
            # (it sometimes does even after a real kick, so being back proves nothing).
            who = None
            if audit.can_read(guild):
                who = asyncio.create_task(self.audit.who(guild, discord.AuditLogAction.member_disconnect))
            back = False
            waited = 0.0
            while waited < RECONNECT_GRACE:
                await asyncio.sleep(0.25)
                waited += 0.25
                if guild.me.voice is not None and guild.me.voice.channel is not None:
                    back = True
                    break
            culprit_id = await who if who is not None else None

            if call is None or self.calls.calls.get(guild.id) is not call:
                return  # a new call started meanwhile (/call, or Ben walking back after a drag)
            if culprit_id is None and (back or who is not None):
                if back:
                    log.info("Ben's voice connection in %s dropped and came back by itself", guild.name)
                    return
                await self.calls.end(guild.id, play_sound=False)
                await self._rejoin_quietly(guild, channel)
                return
            if who is None:
                log.warning("Someone kicked Ben out of a call in %s. Give him \"View Audit Log\" so he knows who.",
                            guild.name)
            # Kicked. Even if py-cord pulled him back in, start fresh: that connection is suspect.
            await self.calls.end(guild.id, play_sound=False)
            await self._come_back(guild, channel, culprit_id)
        except Exception:
            log.exception("Ben couldn't come back to %s", guild.name)

    async def _come_back(self, guild: discord.Guild, channel, culprit_id: int | None) -> None:

        channel = guild.get_channel(channel.id)  # gone if the channel was deleted
        if channel is None or not any(not m.bot for m in channel.members):
            return
        perms = channel.permissions_for(guild.me)
        if not (perms.connect and perms.speak):
            return
        if not self._may_come_back(guild.id):
            log.info("Kicked out of %s too often, Ben stays out", guild.name)
            return

        lock = self.calls.lock(guild.id)
        async with lock:
            if self.calls.get(guild.id) is not None:
                return  # someone /call'ed him back already
            log.info("Kicked out of %s / %s by %s, coming back", guild.name, channel.name, culprit_id)
            call = await self.calls.start(channel, ring=False)

        kicked = False
        async with call.talking():
            await playback.play_sequence(call.vc, self.sounds.ring_only())
            culprit = self._in_call(call, culprit_id)
            if culprit is not None:
                await playback.play(call.vc, self.sounds.find("no"))
                culprit = self._in_call(call, culprit_id)  # did they flee while he said no?
                if culprit is not None:
                    kicked = await self._kick(culprit)
            if not kicked:
                await playback.play(call.vc, self.sounds.find("argh") or self.sounds.find("no"))
        await self._announce(channel, culprit_id, kicked)

    async def _rejoin_quietly(self, guild: discord.Guild, channel) -> None:
        """Ben lost the connection, nobody kicked him: just get back in."""
        channel = guild.get_channel(channel.id)
        if channel is None or not any(not m.bot for m in channel.members):
            return
        perms = channel.permissions_for(guild.me)
        if not (perms.connect and perms.speak) or not self._may_come_back(guild.id):
            return
        async with self.calls.lock(guild.id):
            if self.calls.get(guild.id) is not None:
                return
            log.info("Ben lost the call in %s / %s (nobody kicked him), rejoining", guild.name, channel.name)
            await self.calls.start(channel, ring=False)

    @staticmethod
    def _in_call(call, user_id: int | None) -> discord.Member | None:
        if user_id is None or call.ended or call.vc.channel is None:
            return None
        return next((m for m in call.vc.channel.members if m.id == user_id), None)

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
    async def _announce(channel, culprit_id: int | None, kicked: bool) -> None:
        """A line in the voice channel's own chat, if Ben may write there."""
        if not channel.permissions_for(channel.guild.me).send_messages:
            return
        who = f"<@{culprit_id}>" if culprit_id else "Someone"
        text = f"📞 {who} kicked Ben out of the call. Ben came back. "
        text += "Ben did not like that. Bye." if kicked else "Argh."
        try:
            await channel.send(embed=discord.Embed(description=text, colour=discord.Colour.red()),
                               allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            pass
