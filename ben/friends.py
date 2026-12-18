"""The "Friend of Ben" role.

Ben makes this role in every server he's in (needs "Manage Roles"). Admins hand it out: Ben's
friends can always /hangup on him. Everyone else gambles (commands.py).
"""

from __future__ import annotations

import logging

import discord

from .guild_settings import SettingsStore

log = logging.getLogger("ben.friends")

ROLE_NAME = "Friend of Ben"
ROLE_COLOUR = discord.Colour(0x8B5A2B)


def friend_role(guild: discord.Guild, store: SettingsStore) -> discord.Role | None:
    """The server's Friend of Ben role: the one Ben made, or else one with that name."""
    role_id = store.get(guild.id).friend_role_id
    role = guild.get_role(role_id) if role_id else None
    return role or discord.utils.get(guild.roles, name=ROLE_NAME)


async def ensure_role(guild: discord.Guild, store: SettingsStore) -> discord.Role | None:
    """Make sure the server has the role; returns it, or None if Ben may not create it."""
    role = friend_role(guild, store)
    if role is None:
        if guild.me is None or not guild.me.guild_permissions.manage_roles:
            log.info("No \"Manage Roles\" in %s, so no %s role there", guild.name, ROLE_NAME)
            return None
        try:
            role = await guild.create_role(
                name=ROLE_NAME, colour=ROLE_COLOUR, mentionable=False,
                reason="Talking Ben: people with this role can always /hangup on him",
            )
            log.info("Made the %s role in %s", ROLE_NAME, guild.name)
        except discord.HTTPException as exc:
            log.warning("Couldn't make the %s role in %s: %s", ROLE_NAME, guild.name, exc)
            return None
    if store.get(guild.id).friend_role_id != role.id:
        store.update(guild.id, friend_role_id=role.id)
    return role


def role_on_top(guild: discord.Guild) -> bool:
    """Is Ben's own role the highest one in the server? Only then can nobody with a lower
    role kick or ban him from the server (role order doesn't cover voice: disconnecting,
    moving or muting him there only needs the permission). Ben can't move his own role up:
    someone above it (the owner) has to drag it to the top in Server Settings -> Roles."""
    me = guild.me
    if me is None:
        return True
    highest = max(guild.roles, key=lambda r: r.position, default=None)
    return highest is None or me.top_role.position >= highest.position


def is_friend(member, store: SettingsStore) -> bool:
    """Does this member have the Friend of Ben role?"""
    if not isinstance(member, discord.Member):
        return False
    role = friend_role(member.guild, store)
    return role is not None and any(r.id == role.id for r in member.roles)
