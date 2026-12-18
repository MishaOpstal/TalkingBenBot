"""Which Discord permissions Ben needs, invite links, and telling people when one is missing.

Every permission Ben asks for is listed once, in NEEDS, with the feature it is for. The
invite link and the "Ben is missing a permission" messages are both built from that list,
so adding a feature means adding one line here.
"""

from __future__ import annotations

from urllib.parse import urlencode

import discord

AUTHORIZE_URL = "https://discord.com/oauth2/authorize"

# permission name (as in discord.Permissions) -> what Ben uses it for
NEEDS: dict[str, str] = {
    # text chat
    "view_channel": "see the channel",
    "send_messages": "answer in chat",
    "send_messages_in_threads": "answer in threads",
    "read_message_history": "reply to your message",
    "embed_links": "show his answers as cards",
    "attach_files": "send his voice as a sound file",
    # voice
    "connect": "join your voice channel",
    "speak": "talk in the call",
    "use_voice_activation": "talk without push-to-talk",
    "request_to_speak": "raise his hand in Stage channels",
    "mute_members": "make himself a speaker in Stage channels, undo being server-muted and mute whoever did it",
    "deafen_members": "undo being server-deafened and deafen whoever did it",
    "move_members": "kick people who hang up on him (/settings phone), kick him out of a call or drag him around",
    "view_audit_log": "see who kicked him out of a call or dragged him around",
    "manage_roles": "make the \"Friend of Ben\" role (friends can always /hangup)",
}

ALL_PERMISSIONS = discord.Permissions(**dict.fromkeys(NEEDS, True))

# What each feature can't work without. The rest of NEEDS only makes things nicer.
CALL_REQUIRED = discord.Permissions(view_channel=True, connect=True, speak=True)
CHAT_REQUIRED = discord.Permissions(view_channel=True, send_messages=True)


def missing(have: discord.Permissions, want: discord.Permissions = ALL_PERMISSIONS) -> list[str]:
    """Names of the permissions in `want` that `have` lacks."""
    if have.administrator:
        return []
    return [name for name, on in want if on and not getattr(have, name)]


def pretty(name: str) -> str:
    # "read_message_history" -> "Read Message History"
    return name.replace("_", " ").title().replace("In Threads", "in Threads")


def server_invite_url(
    app_id: int,
    *,
    guild_id: int | None = None,
    permissions: discord.Permissions = ALL_PERMISSIONS,
) -> str:
    """Add Ben to a server. With guild_id the server is picked already: opening the link
    again for a server Ben is in gives his role any permissions it is missing."""
    params: dict[str, str | int] = {
        "client_id": app_id,
        "permissions": permissions.value,
        "integration_type": 0,  # guild install
        "scope": "bot applications.commands",
    }
    if guild_id:
        params["guild_id"] = guild_id
        params["disable_guild_select"] = "true"
    return f"{AUTHORIZE_URL}?{urlencode(params)}"


def user_install_url(app_id: int) -> str:
    """Add Ben to your own account, so /ask and friends work in any DM or group chat."""
    params = {"client_id": app_id, "integration_type": 1, "scope": "applications.commands"}
    return f"{AUTHORIZE_URL}?{urlencode(params)}"


def link_view(*buttons: tuple[str, str, str]) -> discord.ui.View:
    """A row of link buttons: (label, emoji, url)."""
    view = discord.ui.View(timeout=None)
    for label, emoji, url in buttons:
        view.add_item(discord.ui.Button(label=label, emoji=emoji, url=url))
    return view


def missing_permissions_message(
    app_id: int,
    guild: discord.Guild,
    lacking: list[str],
    *,
    channel: discord.abc.GuildChannel | None = None,
    what: str | None = None,
) -> tuple[discord.Embed, discord.ui.View | None]:
    """Explain which permissions Ben lacks and how to fix it.

    If Ben's role has the permission but the channel blocks it, a new invite won't help,
    so then the message points at the channel's settings instead of giving a link.
    """
    lines = [f"• **{pretty(p)}**: to {NEEDS.get(p, p.replace('_', ' '))}" for p in lacking]
    head = f"Ben can't {what} because he's missing:" if what else "Ben is missing some permissions:"
    embed = discord.Embed(title="🔒 Missing permissions", colour=discord.Colour.orange(),
                          description=head + "\n" + "\n".join(lines))

    me = guild.me
    role_lacks = missing(me.guild_permissions, discord.Permissions(**dict.fromkeys(lacking, True))) if me else lacking
    if not role_lacks and channel is not None:
        embed.add_field(
            name="How to fix",
            value=f"Ben's role has these, but {channel.mention} blocks them. Someone with **Manage Channels** "
            f"can allow Ben in the channel's settings → Permissions.",
            inline=False,
        )
        return embed, None

    embed.add_field(
        name="How to fix",
        value="Someone with **Manage Server** can press the button below: it adds what's missing to Ben's role "
        "without kicking him."
        + (f" (Also check that {channel.mention} doesn't block Ben.)" if channel is not None else ""),
        inline=False,
    )
    view = link_view(("Grant permissions", "🔑", server_invite_url(app_id, guild_id=guild.id)))
    return embed, view
