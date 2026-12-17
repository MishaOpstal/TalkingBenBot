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
# After something happens to Ben, no snapshots for this long (or while a lookup runs): one
# taken now could already contain it, which would hide who did it.
FREEZE_SECONDS = 20


def can_read(guild: discord.Guild) -> bool:
    return bool(guild.me and guild.me.guild_permissions.view_audit_log)


class AuditWatcher:
    def __init__(self) -> None:
        # (guild id, action) -> {entry id: count}
        self._seen: dict[tuple[int, discord.AuditLogAction], dict[int, int]] = {}
        self._frozen_until: dict[int, float] = {}
        self._lookups: dict[int, int] = {}  # guild id -> lookups running
        self._tasks: set[asyncio.Task] = set()

    @staticmethod
    async def _entries(guild: discord.Guild, action: discord.AuditLogAction) -> list[discord.AuditLogEntry]:
        return await guild.audit_logs(limit=10, action=action).flatten()

    async def remember(self, guild: discord.Guild, delay: float = 0.0) -> None:
        """Take a snapshot of who moved and disconnected whom so far."""
        if delay:
            await asyncio.sleep(delay)
        if not can_read(guild) or self._frozen(guild.id):
            return
        snapshot = {}
        try:
            for action in ACTIONS:
                snapshot[action] = {e.id: e.extra.count for e in await self._entries(guild, action)}
        except discord.HTTPException as exc:
            log.debug("Couldn't read the audit log of %s: %s", guild.name, exc)
            return
        if self._frozen(guild.id):
            return  # something happened while reading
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
        self._frozen_until[guild.id] = time.monotonic() + FREEZE_SECONDS

    def _frozen(self, guild_id: int) -> bool:
        return self._lookups.get(guild_id, 0) > 0 or time.monotonic() < self._frozen_until.get(guild_id, 0.0)

    async def who(
        self,
        guild: discord.Guild,
        action: discord.AuditLogAction,
        match: Callable[[discord.AuditLogEntry], bool] = lambda entry: True,
    ) -> int | None:
        """The ID of whoever just did `action` (to Ben), or None if it can't be found."""
        if not can_read(guild):
            return None
        self._lookups[guild.id] = self._lookups.get(guild.id, 0) + 1
        try:
            return await self._who(guild, action, match)
        finally:
            self._lookups[guild.id] -= 1

    async def _who(self, guild, action, match) -> int | None:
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
