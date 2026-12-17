"""Ben doesn't like being kicked out of a call.

When someone disconnects him, he calls back in (ring, pick up), and instead of his usual
greeting he says "No" and kicks out whoever did it. If they're already gone by then, or
leave before he can kick them, he goes "Argh" instead.

Discord doesn't say who disconnected someone, only the audit log does, and even there the
"disconnected a member" entry has no target and repeats by the same person just bump its
count. So during a call Ben remembers those entries, and when he gets kicked he looks for
the one that is new or counted up. That needs "View Audit Log"; without it he still comes
back, but can't know who to blame, so it's just "Argh".
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque

import discord

from . import playback
from .call import CallManager
from .sounds import Sounds

log = logging.getLogger("ben.revenge")

# Give up after this many comebacks in a row, so a determined admin can still get rid of him.
MAX_COMEBACKS = 3
COMEBACK_WINDOW = 5 * 60  # seconds
# The audit log entry shows up a moment after the disconnect itself.
AUDIT_LOG_TRIES = 6
AUDIT_LOG_WAIT = 0.5
# Without a snapshot, only entries this fresh can be the one.
FRESH_SECONDS = 15


def can_read_audit_log(guild: discord.Guild) -> bool:
    return bool(guild.me and guild.me.guild_permissions.view_audit_log)


class Revenge:
    def __init__(self, calls: CallManager, sounds: Sounds) -> None:
        self.calls = calls
        self.sounds = sounds
        # guild id -> {audit log entry id: count} of "disconnected a member" entries
        self._seen: dict[int, dict[int, int]] = {}
        self._comebacks: dict[int, deque[float]] = {}
        self._last_kick: dict[int, float] = {}
        self._tasks: set[asyncio.Task] = set()

    def _spawn(self, coro, name: str) -> None:
        task = asyncio.create_task(coro, name=name)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # ───────── remembering the audit log ─────────
    async def _disconnect_entries(self, guild: discord.Guild) -> list[discord.AuditLogEntry]:
        return await guild.audit_logs(limit=10, action=discord.AuditLogAction.member_disconnect).flatten()

    async def remember(self, guild: discord.Guild, delay: float = 0.0) -> None:
        """Take a snapshot of who disconnected whom so far."""
        if delay:
            await asyncio.sleep(delay)
        if not can_read_audit_log(guild):
            return
        started = time.monotonic()
        try:
            entries = await self._disconnect_entries(guild)
        except discord.HTTPException as exc:
            log.debug("Couldn't read the audit log of %s: %s", guild.name, exc)
            return
        if self._last_kick.get(guild.id, float("-inf")) > started - 2:
            return  # this snapshot may already contain Ben's own kick, which would hide who did it
        self._seen[guild.id] = {e.id: e.extra.count for e in entries}

    def remember_soon(self, guild: discord.Guild, delay: float = 1.5) -> None:
        """Snapshot after something happened in the call (someone joined or left), so an
        unrelated disconnect earlier isn't blamed on someone later."""
        self._spawn(self.remember(guild, delay), f"ben-audit-{guild.id}")

    async def find_culprit(self, guild: discord.Guild) -> int | None:
        """The ID of whoever just disconnected Ben, or None if it can't be found."""
        seen = self._seen.get(guild.id)
        for attempt in range(AUDIT_LOG_TRIES):
            if attempt:
                await asyncio.sleep(AUDIT_LOG_WAIT)
            try:
                entries = await self._disconnect_entries(guild)
            except discord.HTTPException as exc:
                log.info("Couldn't read the audit log of %s: %s", guild.name, exc)
                return None
            now = discord.utils.utcnow()
            for entry in entries:  # newest first
                if seen is not None and entry.id in seen:
                    changed = entry.extra.count > seen[entry.id]
                else:
                    changed = (now - entry.created_at).total_seconds() < FRESH_SECONDS
                user_id = entry.user.id if entry.user else None
                if changed and user_id and user_id != guild.me.id:
                    self._seen[guild.id] = {e.id: e.extra.count for e in entries}
                    return user_id
        return None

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

    def kicked(self, guild: discord.Guild, channel: discord.abc.Connectable) -> None:
        """Ben got disconnected from `channel` by someone. Called from on_voice_state_update."""
        self._last_kick[guild.id] = time.monotonic()
        self._spawn(self._come_back(guild, channel), f"ben-revenge-{guild.id}")

    async def _come_back(self, guild: discord.Guild, channel) -> None:
        try:
            await self._come_back_inner(guild, channel)
        except Exception:
            log.exception("Ben couldn't come back to %s", guild.name)

    async def _come_back_inner(self, guild: discord.Guild, channel) -> None:
        if can_read_audit_log(guild):
            culprit_id = await self.find_culprit(guild)
            if culprit_id is None:
                log.info("Ben left the call in %s, but nobody kicked him: not coming back", guild.name)
                return
        else:
            log.warning("Someone kicked Ben out of a call in %s. Give him \"View Audit Log\" so he knows who.",
                        guild.name)
            culprit_id = None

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
