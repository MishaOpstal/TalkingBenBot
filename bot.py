"""Talking Ben for Discord. Start with:  python bot.py   (or: docker compose up -d)"""

from __future__ import annotations

import asyncio
import ctypes.util
import logging
import sys

import discord

from ben.audit import AuditWatcher
from ben.call import CallManager
from ben.commands import BenCommands
from ben.config import ConfigError, load_config
from ben.drags import Drags
from ben.friends import ensure_role, role_on_top
from ben.dropin import DropIns
from ben.guild_settings import SettingsStore, UserSettings
from ben.invite import server_invite_url, user_install_url
from ben.logs import install as install_log_filter
from ben.mood import Moods
from ben.muting import Muting
from ben.playback import become_speaker
from ben.revenge import Revenge
from ben.sounds import Sounds
from ben.speech import SpeechModel, resolve_model_path

log = logging.getLogger("ben")


async def user_install_enabled(bot: discord.Bot) -> bool:
    """Is "User Install" switched on in the developer portal (Installation page)?"""
    try:
        data = await bot.http.application_info()
    except discord.HTTPException:
        log.warning("Couldn't read the app's install settings, assuming User Install is on")
        return True
    config = data.get("integration_types_config") or {}
    return "1" in config or 1 in config


def load_opus() -> None:
    # py-cord's own loader: the bundled DLL on Windows, the system libopus elsewhere
    if discord.opus.is_loaded() or discord.opus._load_default():
        return
    for name in (ctypes.util.find_library("opus"), "libopus.so.0", "libopus.so", "opus"):
        if not name:
            continue
        try:
            discord.opus.load_opus(name)
            return
        except OSError:
            continue
    raise ConfigError("Opus isn't installed. Docker has it built in; on Linux: apt install libopus0.")


def main() -> int:
    try:
        config = load_config()
    except ConfigError as exc:
        print(f"Config problem: {exc}", file=sys.stderr)
        return 1

    logging.basicConfig(
        level=config.log_level,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    logging.getLogger("discord").setLevel(max(logging.WARNING, logging.getLevelName(config.log_level)))
    # py-cord's voice connection logs (reconnects, moves) help explain odd voice behaviour,
    # minus the harmless tracebacks it prints during reconnects (ben/logs.py)
    logging.getLogger("discord.voice").setLevel(config.log_level)
    for name in ("discord.player", "discord.opus"):
        logging.getLogger(name).setLevel(config.log_level)
    install_log_filter(config.log_level)

    try:
        load_opus()
        speech = SpeechModel(resolve_model_path(config.speech_model, config.models_dir))
    except ConfigError as exc:
        log.error("%s", exc)
        return 1

    sounds = Sounds(config.sounds_dir)
    for problem in sounds.check():
        log.warning("Sounds: %s", problem)

    store = SettingsStore(config.data_dir)
    calls = CallManager(speech, store, sounds)
    audit_log = AuditWatcher()
    revenge = Revenge(calls, sounds, audit_log)  # kicked out of a call
    drags = Drags(calls, sounds, audit_log)  # dragged to another channel
    muting = Muting(calls, sounds)  # server-muted or server-deafened
    drags.rescue = revenge.rescue  # walking back failed: maybe someone kicked him meanwhile
    calls.on_lost = revenge.rescue_soon  # a stuck call found Ben gone
    calls.special_answer = drags.special_answer

    intents = discord.Intents.default()  # guilds, voice states, messages; no privileged intents needed
    # READ_CHAT=true: also answer any message saying "Ben". Needs "Message Content Intent"
    # switched on in the developer portal (Bot page).
    intents.message_content = config.read_chat

    bot = discord.Bot(
        intents=intents,
        debug_guilds=[config.dev_guild_id] if config.dev_guild_id else None,
        activity=discord.CustomActivity("☎️ /call me"),
    )
    user_store = SettingsStore(config.data_dir, "users.json", UserSettings)  # DM settings per person
    moods = Moods(bot, calls, sounds, store, user_store)
    calls.mood_for = moods.mood
    calls.annoyance = moods.annoyance
    calls.voice_hook = moods.voice_question
    cog = BenCommands(bot, calls, store, sounds, read_chat=config.read_chat, moods=moods, revenge=revenge)
    bot.add_cog(cog)
    drop_ins = DropIns(bot, calls, store)  # Ben calling in by himself now and then

    @bot.event
    async def on_connect():
        # Replaces py-cord's own on_connect, which only syncs the commands. Before syncing,
        # check whether the app can be added to people's accounts: if not, the commands
        # are registered for servers only, so Discord doesn't refuse them.
        cog.user_install_enabled = await user_install_enabled(bot)
        if not cog.user_install_enabled:
            for command in bot.pending_application_commands:
                if command.integration_types:
                    command.integration_types = command.integration_types - {discord.IntegrationType.user_install}
        await bot.sync_commands()

    @bot.event
    async def on_ready():
        app_id = bot.application_id or bot.user.id
        log.info("Logged in as %s in %d server(s)", bot.user, len(bot.guilds))
        for guild in bot.guilds:  # calls going on already count from now
            for channel in guild.voice_channels:
                drop_ins.lengths.update(channel)
        drop_ins.start()
        moods.start()
        for guild in bot.guilds:  # the Friend of Ben role (friends can always /hangup)
            await ensure_role(guild, store)
            if not role_on_top(guild):
                log.warning("In %s, Ben's role \"%s\" isn't at the top of the role list: lower roles can kick "
                            "or ban him from the server. The owner can drag it to the top in Server Settings -> Roles.",
                            guild.name, guild.me.top_role.name)
        log.info("Add Ben to a server: %s", server_invite_url(app_id))
        if cog.user_install_enabled:
            log.info("Add Ben to your account (DMs with friends): %s", user_install_url(app_id))
        else:
            log.warning(
                "Ben can't be used in DMs with friends yet. In the developer portal, open your app -> "
                "Installation -> Installation Contexts and tick \"User Install\", then restart Ben."
            )
        if config.dev_guild_id:
            log.warning("DEV_GUILD_ID is set, so the commands only exist in that server: they don't show up "
                        "in DMs. Leave DEV_GUILD_ID empty when running for real.")
        # After a restart Ben may still be sitting in a channel: pick the call back up quietly
        # (if nobody's there, the 2-minute empty timer hangs up)
        for guild in bot.guilds:
            channel = guild.me.voice.channel if guild.me and guild.me.voice else None
            if channel is None or calls.get(guild.id) is not None:
                continue
            async with calls.lock(guild.id):
                try:
                    await calls.start(channel, ring=False)
                    log.info("Rejoined call in %s / %s", guild.name, channel.name)
                except Exception:
                    log.exception("Couldn't rejoin the call in %s", guild.name)

    @bot.event
    async def on_guild_join(guild: discord.Guild):
        await ensure_role(guild, store)

    @bot.event
    async def on_voice_state_update(member: discord.Member, before, after):
        guild = member.guild
        registered = calls.calls.get(guild.id)  # also while its connection is reconnecting

        if member.id == bot.user.id:
            muting.ben_changed(guild, before, after)
            if after.channel is not None:  # his trail this session, to find his way back
                calls.trail.visit(guild.id, after.channel.id)
            else:
                calls.trail.left(guild.id)
            if before.channel is None and after.channel is not None:
                audit_log.remember_soon(guild)  # who kicked/dragged whom so far, to compare with later
                calls.watch_empty(guild.id)
            elif before.channel and after.channel and before.channel != after.channel and registered:
                registered.someone_joined()  # Ben is new in this channel: let it settle before he talks
                drags.ben_moved(guild, before.channel, after.channel)
                calls.watch_empty(guild.id)
            if after.channel is None and guild.id in calls.calls:
                # Ben dropped out of voice while he didn't hang up himself: kicked, channel
                # deleted, or py-cord reconnecting. revenge waits a moment to see which, then
                # ends the call, comes back for whoever kicked him, or quietly rejoins.
                drag = drags.ben_left(guild)  # dropped out during a drag?
                if before.channel is not None:
                    revenge.left_voice(guild, before.channel, drag=drag)
                else:
                    await calls.end(guild.id, play_sound=False)
            elif (
                isinstance(after.channel, discord.StageChannel)
                and after.suppress
                and (not before.suppress or before.channel != after.channel)
            ):
                # moved to the audience: try to get back on stage (only once per demotion)
                await asyncio.sleep(0.3)
                await become_speaker(guild)
            return

        ben_channel = registered.current_channel() if registered else None
        if ben_channel is not None and before.channel != after.channel:
            if before.channel == ben_channel:
                audit_log.remember_soon(guild)  # someone left Ben's call, maybe kicked: not Ben's business
            if after.channel == ben_channel and not member.bot:
                registered.someone_joined()  # give their client a second to connect before Ben talks
        drags.member_moved(member, before.channel, after.channel)
        if before.channel is None and after.channel is not None:
            muting.member_joined_voice(member)  # lift a payback mute they left with
        if before.channel != after.channel:  # how long each channel's call has been going
            drop_ins.lengths.update(before.channel)
            drop_ins.lengths.update(after.channel)

        # Nobody (human) left in Ben's channel? He hangs up after 2 minutes, unless someone comes.
        calls.watch_empty(guild.id)

    try:
        bot.run(config.token)
    except discord.LoginFailure:
        log.error("Discord rejected DISCORD_TOKEN. Reset the token in the developer portal and paste the new one.")
        return 1
    except discord.PrivilegedIntentsRequired:
        log.error("READ_CHAT=true needs \"Message Content Intent\" switched on in the developer portal "
                  "(your app -> Bot). Switch it on or set READ_CHAT=false.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
