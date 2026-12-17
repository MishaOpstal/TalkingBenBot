"""Who is in which voice channel, without needing every member cached.

Ben runs without the "Server Members" intent, so py-cord only knows members it happened to
see. channel.members silently leaves out everyone else (py-cord logs "Skipping member
referencing ID ..."), which made Ben think a voice channel was emptier than it was.
Voice states are always complete, so presence is read from those, and a member is fetched
from Discord when Ben actually needs one (to move or kick them).
"""

from __future__ import annotations

import logging

import discord

log = logging.getLogger("ben.people")


def people_in(channel) -> list[int]:
    """IDs of the people (not Ben, not other bots we know of) in a voice channel."""
    if channel is None:
        return []
    guild = channel.guild
    me_id = guild.me.id if guild.me is not None else None
    ids = []
    for user_id in channel.voice_states:
        if user_id == me_id:
            continue
        member = guild.get_member(user_id)
        if member is not None and member.bot:
            continue
        ids.append(user_id)
    return ids


def has_people(channel) -> bool:
    return bool(people_in(channel))


def is_in(channel, user_id: int | None) -> bool:
    return channel is not None and user_id is not None and user_id in channel.voice_states


def voice_channel_of(guild: discord.Guild, user_id: int):
    """The voice or stage channel someone is in, or None."""
    for channel in [*guild.voice_channels, *guild.stage_channels]:
        if user_id in channel.voice_states:
            return channel
    return None


async def member(guild: discord.Guild, user_id: int) -> discord.Member | None:
    """A member, from the cache or else from Discord."""
    found = guild.get_member(user_id)
    if found is not None:
        return found
    try:
        return await guild.fetch_member(user_id)
    except discord.HTTPException as exc:
        log.info("Couldn't fetch member %s in %s: %s", user_id, guild.name, exc)
        return None
