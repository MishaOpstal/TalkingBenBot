"""Finding out who kicked Ben out of a call or dragged him to another channel.

Discord's voice events don't say who moved or disconnected someone, only the audit log
does, and even there those entries have no target, and repeats by the same person just
bump the entry's count. So during a call Ben keeps a snapshot of those entries, and when
something happens to him he looks for the entry that is new or counted up.

Needs "View Audit Log". Without it nobody can be blamed.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable

import discord

log = logging.getLogger("ben.audit")

ACTIONS = (discord.AuditLogAction.member_disconnect, discord.AuditLogAction.member_move)
# The audit log entry shows up a moment after the event itself.
TRIES = 6
WAIT = 0.5
# Without a snapshot, only entries this fresh can be the one.
FRESH_SECONDS = 15


def can_read(guild: discord.Guild) -> bool:
    return bool(guild.me and guild.me.guild_permissions.view_audit_log)


class AuditWatcher:
    def __init__(self) -> None:
        # (guild id, action) -> {entry id: count}
        self._seen: dict[tuple[int, discord.AuditLogAction], dict[int, int]] = {}
        # When something last happened to Ben: snapshots from around then may already
        # contain it, which would hide who did it.
        self._last_event: dict[int, float] = {}
        self._tasks: set[asyncio.Task] = set()

    @staticmethod
    async def _entries(guild: discord.Guild, action: discord.AuditLogAction) -> list[discord.AuditLogEntry]:
        return await guild.audit_logs(limit=10, action=action).flatten()

    async def remember(self, guild: discord.Guild, delay: float = 0.0) -> None:
        """Take a snapshot of who moved and disconnected whom so far."""
        if delay:
            await asyncio.sleep(delay)
        if not can_read(guild):
            return
        started = time.monotonic()
        snapshot = {}
        try:
            for action in ACTIONS:
                snapshot[action] = {e.id: e.extra.count for e in await self._entries(guild, action)}
        except discord.HTTPException as exc:
            log.debug("Couldn't read the audit log of %s: %s", guild.name, exc)
            return
        if self._last_event.get(guild.id, float("-inf")) > started - 2:
            return
        for action, seen in snapshot.items():
            self._seen[guild.id, action] = seen

    def remember_soon(self, guild: discord.Guild, delay: float = 1.5) -> None:
        """Snapshot after something happened in the call (someone joined or left), so an
        unrelated move or disconnect earlier isn't blamed on someone later."""
        task = asyncio.create_task(self.remember(guild, delay), name=f"ben-audit-{guild.id}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def something_happened(self, guild: discord.Guild) -> None:
        """Call this right when Ben gets kicked or dragged, before looking up who did it."""
        self._last_event[guild.id] = time.monotonic()

    async def who(
        self,
        guild: discord.Guild,
        action: discord.AuditLogAction,
        match: Callable[[discord.AuditLogEntry], bool] = lambda entry: True,
    ) -> int | None:
        """The ID of whoever just did `action` (to Ben), or None if it can't be found."""
        if not can_read(guild):
            return None
        seen = self._seen.get((guild.id, action))
        for attempt in range(TRIES):
            if attempt:
                await asyncio.sleep(WAIT)
            try:
                entries = await self._entries(guild, action)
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
                if changed and user_id and user_id != guild.me.id and match(entry):
                    self._seen[guild.id, action] = {e.id: e.extra.count for e in entries}
                    return user_id
        return None
