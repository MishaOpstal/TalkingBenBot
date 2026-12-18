"""Ben doesn't like being server-muted or server-deafened.

When someone server-mutes or server-deafens him during a call, he undoes it straight away (says
"No"), finds out who did it from the audit log, and does the same to them for a minute (two
in a bad mood), then lifts it again. In a good mood he just undoes it and laughs.

A server mute sticks to someone even after they leave voice, and can only be lifted while
they're in voice: if they left before their minute was up, he lifts it when they come back.

Needs "Mute Members" and "Deafen Members" (to undo it and to pay them back), and "View Audit
Log" to know who did it.
"""

from __future__ import annotations

import asyncio
import logging

import discord

from . import audit, people
from .call import CallManager
from .sounds import Sounds

log = logging.getLogger("ben.muting")

PAYBACK_SECONDS = {"bad": 120.0}  # how long they get it; default below
PAYBACK_DEFAULT = 60.0
AUDIT_TRIES = 6
AUDIT_WAIT = 0.5
FRESH_SECONDS = 20  # an audit log entry older than this isn't about what just happened

WORDS = {"mute": "server-muted", "deafen": "server-deafened"}


class Muting:
    def __init__(self, calls: CallManager, sounds: Sounds) -> None:
        self.calls = calls
        self.sounds = sounds
        # (guild id, user id) -> what Ben still has to lift ({"mute": True, "deafen": True})
        self._to_lift: dict[tuple[int, int], dict[str, bool]] = {}
        self._tasks: set[asyncio.Task] = set()

    def _spawn(self, coro, name: str) -> None:
        task = asyncio.create_task(coro, name=name)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # ───────── voice events ─────────
    def ben_changed(self, guild: discord.Guild, before: discord.VoiceState, after: discord.VoiceState) -> None:
        """Ben's voice state changed: was he just server-muted or server-deafened?"""
        if after.channel is None or guild.id not in self.calls.calls:
            return
        done = {k: True for k, now, was in (("mute", after.mute, before.mute), ("deafen", after.deaf, before.deaf))
                if now and not was}
        if done:
            self._spawn(self._fight_back(guild, done), f"ben-unmute-{guild.id}")

    def member_joined_voice(self, member: discord.Member) -> None:
        """Someone joined voice: lift a payback mute they left with."""
        pending = self._to_lift.pop((member.guild.id, member.id), None)
        if pending:
            self._spawn(self._lift(member, pending), f"ben-lift-{member.id}")

    # ───────── fighting back ─────────
    async def _fight_back(self, guild: discord.Guild, done: dict[str, bool]) -> None:
        try:
            what = " and ".join(WORDS[k] for k in done)
            perms = guild.me.guild_permissions
            can_undo = (not done.get("mute") or perms.mute_members) and (not done.get("deafen") or perms.deafen_members)
            if not can_undo:
                log.info("Ben got %s in %s but may not undo it", what, guild.name)
                return
            await guild.me.edit(mute=False if "mute" in done else discord.utils.MISSING,
                                deafen=False if "deafen" in done else discord.utils.MISSING,
                                reason="Talking Ben doesn't like being " + what)
            culprit_id = await self._who(guild, done) if audit.can_read(guild) else None
            call = self.calls.calls.get(guild.id)
            channel = call.current_channel() if call is not None else None
            mood = self.calls.mood_for(guild.id, culprit_id)

            if mood == "good":
                if call is not None:
                    await call.say(self.sounds.find("hehehe") or self.sounds.find("hohoho"))
                await self._say(channel, f"🔊 {self._who_text(culprit_id)} {what} Ben. He undid it and "
                                         "laughed it off.")
                return
            if call is not None:
                await call.say(self.sounds.find("no"))

            paid_back = False
            if culprit_id is not None and people.voice_channel_of(guild, culprit_id) is not None:
                member = await people.member(guild, culprit_id)
                if member is not None:
                    paid_back = await self._pay_back(member, done, PAYBACK_SECONDS.get(mood, PAYBACK_DEFAULT))
            seconds = PAYBACK_SECONDS.get(mood, PAYBACK_DEFAULT)
            tail = (f" and {what} them for {seconds / 60:.0f} minute{'s' if seconds > 60 else ''}."
                    if paid_back else ".")
            await self._say(channel, f"🔇 {self._who_text(culprit_id)} {what} Ben. Ben undid it{tail}")
        except discord.HTTPException as exc:
            log.info("Couldn't fight back in %s: %s", guild.name, exc)
        except Exception:
            log.exception("Fighting back failed in %s", guild.name)

    async def _who(self, guild: discord.Guild, done: dict[str, bool]) -> int | None:
        """Who just server-muted/deafened Ben, from the audit log."""
        keys = {"mute": "mute", "deafen": "deaf"}
        for attempt in range(AUDIT_TRIES):
            if attempt:
                await asyncio.sleep(AUDIT_WAIT)
            try:
                entries = await guild.audit_logs(limit=10, action=discord.AuditLogAction.member_update).flatten()
            except discord.HTTPException as exc:
                log.info("Couldn't read the audit log of %s: %s", guild.name, exc)
                return None
            now = discord.utils.utcnow()
            for entry in entries:
                if getattr(entry.target, "id", None) != guild.me.id or entry.user is None:
                    continue
                if (now - entry.created_at).total_seconds() > FRESH_SECONDS:
                    continue
                if any(getattr(entry.changes.after, keys[k], None) is True for k in done):
                    return entry.user.id if entry.user.id != guild.me.id else None
        return None

    async def _pay_back(self, member: discord.Member, done: dict[str, bool], seconds: float) -> bool:
        perms = member.guild.me.guild_permissions
        do = {k: True for k in done if (perms.mute_members if k == "mute" else perms.deafen_members)}
        if not do:
            return False
        try:
            await member.edit(mute=True if "mute" in do else discord.utils.MISSING,
                              deafen=True if "deafen" in do else discord.utils.MISSING,
                              reason="Did the same to Talking Ben")
        except discord.HTTPException as exc:
            log.info("Couldn't pay %s back: %s", member, exc)
            return False
        log.info("Ben %s %s for %.0f s", " and ".join(WORDS[k] for k in do), member, seconds)
        self._spawn(self._lift_later(member, do, seconds), f"ben-payback-{member.id}")
        return True

    async def _lift_later(self, member: discord.Member, do: dict[str, bool], seconds: float) -> None:
        await asyncio.sleep(seconds)
        if people.voice_channel_of(member.guild, member.id) is None:
            # can only be lifted while they're in voice: do it when they come back
            self._to_lift[member.guild.id, member.id] = do
            return
        await self._lift(member, do)

    async def _lift(self, member: discord.Member, do: dict[str, bool]) -> None:
        try:
            await member.edit(mute=False if "mute" in do else discord.utils.MISSING,
                              deafen=False if "deafen" in do else discord.utils.MISSING,
                              reason="Talking Ben's payback is over")
        except discord.HTTPException as exc:
            log.info("Couldn't lift the payback for %s: %s", member, exc)
            self._to_lift[member.guild.id, member.id] = do

    @staticmethod
    def _who_text(culprit_id: int | None) -> str:
        return f"<@{culprit_id}>" if culprit_id else "Someone"

    @staticmethod
    async def _say(channel, text: str) -> None:
        if channel is None or not channel.permissions_for(channel.guild.me).send_messages:
            return
        try:
            await channel.send(embed=discord.Embed(description=text, colour=discord.Colour.red()),
                               allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            pass
