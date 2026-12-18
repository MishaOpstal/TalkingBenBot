"""Slash commands and chat replies.

/call /hangup              everyone, in servers Ben is in
/ask /say /invite          everyone, everywhere: servers, Ben's DMs, and (when added to
                           your account) DMs and group chats with friends
/settings ...              people with "Manage Server"
@Ben, replies to Ben, DMs  Ben answers in chat
"""

from __future__ import annotations

import asyncio
import logging
import random
from pathlib import Path

import discord
from discord.ext import commands

from . import people, playback
from .ben_grammar import guess as meant_for_ben
from .call import IGNORED, CallManager
from .friends import ROLE_NAME as FRIEND_ROLE, is_friend, role_on_top
from .mood import LONG_TEXT
from .guild_settings import STRICTNESS, WAKE_MODES, GuildSettings, SettingsStore
from .invite import (CALL_REQUIRED, CHAT_REQUIRED, link_view, missing, missing_permissions_message,
                     server_invite_url, user_install_url)
from .sounds import Sounds, label

log = logging.getLogger("ben.commands")

Ctx = discord.InteractionContextType
Install = discord.IntegrationType
# Needs Ben in the server (voice, settings).
SERVER_ONLY = {"contexts": {Ctx.guild}, "integration_types": {Install.guild_install}}
# Works anywhere: in servers, in DMs with Ben, and, once someone adds Ben to their own
# account ("user install"), in their DMs and group chats with friends too.
EVERYWHERE = {
    "contexts": {Ctx.guild, Ctx.bot_dm, Ctx.private_channel},
    "integration_types": {Install.guild_install, Install.user_install},
}
FAKE_HANGUP_SHARE = 1 / 3  # of failed /hangups: he fakes it and calls back (the rest: No + kick)
CHAT_MESSAGE_TYPES = {discord.MessageType.default, discord.MessageType.reply}

GREEN = discord.Colour.green()
RED = discord.Colour.red()
ORANGE = discord.Colour.orange()
BROWN = discord.Colour(0x8B5A2B)


def answer_text(kind: str, path: Path) -> str:
    if kind == "yes":
        return f"🟢 {label(path)}."
    if kind == "no":
        return f"🔴 {label(path)}."
    return f"💬 *{label(path)}*"


def every_summary(percent: int) -> str:
    """ "about once every 3 hours" for a chance per 10 minutes."""
    minutes = 10 * 100 / percent
    every = f"{minutes / 60:.0f} hours" if minutes >= 90 else f"{minutes:.0f} minutes"
    return f"about once every {every}"


def settings_embed(s: GuildSettings, guild: discord.Guild) -> discord.Embed:
    yes, no, yap = s.chances_percent()
    e = discord.Embed(title="☎️ Talking Ben settings", colour=BROWN)
    e.add_field(
        name="👂 Listening",
        value=("**On**: Ben listens in calls." if s.listening else "**Off**: Ben only answers `/ask`.")
        + "\n`/settings listening`",
        inline=False,
    )
    e.add_field(
        name="🗣️ When Ben answers",
        value=f"**{s.wake_mode}**: {WAKE_MODES[s.wake_mode]}\n`/settings mode`",
        inline=False,
    )
    if s.wake_mode == "name":
        e.add_field(
            name="🎯 Hearing his name",
            value=f"**{s.strictness}**: {STRICTNESS[s.strictness]}\n`/settings strictness`",
            inline=False,
        )
    e.add_field(
        name="⏱️ Answer delay",
        value=f"**{s.answer_delay:.1f}s** of silence after your question\n`/settings answer-delay`",
        inline=False,
    )
    e.add_field(
        name="🎲 Answers",
        value=f"🟢 Yes **{yes:.0f}%** · 🔴 No **{no:.0f}%** · 💬 Yapping **{yap:.0f}%**\n`/settings answers`",
        inline=False,
    )
    e.add_field(
        name="💬 Chat",
        value=("**On**: answers when you @mention him or reply to him." if s.chat else "**Off**")
        + "\n`/settings chat`",
        inline=False,
    )
    e.add_field(
        name="📵 Moody phone",
        value=f"Ignores a `/call`: **{s.ignore_call_chance}%** · "
        f"`/hangup` works: **{s.hangup_success}%** (**always** for the {FRIEND_ROLE} role)\n`/settings phone`",
        inline=False,
    )
    drop_in = (f"**{s.drop_in_chance}%** every 10 min ({every_summary(s.drop_in_chance)} while people are in voice)"
               if s.drop_in_chance else "**never**")
    hang_up = (f"**{s.hang_up_chance}%** every 10 min ({every_summary(s.hang_up_chance)} of calling)"
               if s.hang_up_chance else "**never**")
    e.add_field(
        name="🎲 On his own",
        value=f"Calls in: {drop_in}\nHangs up: {hang_up}\nAfter a call ends he waits 30 min before calling in "
        "again.\n`/settings on-his-own`",
        inline=False,
    )
    e.add_field(
        name="🎭 Mood swings",
        value=("**On**: every few hours his mood can turn good or bad." if s.mood_swings else "**Off**")
        + "\n`/mood swings:`",
        inline=False,
    )
    if getattr(guild, "me", None) is not None and not role_on_top(guild):
        e.add_field(
            name="⚠️ Ben's role isn't at the top",
            value=f"Drag **{guild.me.top_role.name}** to the top in Server Settings → Roles, so lower roles "
            "can't kick or ban Ben from the server. Ben can't move his own role: the owner has to.",
            inline=False,
        )
    e.set_footer(text=guild.name)
    return e


class BenCommands(commands.Cog):
    settings_group = discord.SlashCommandGroup(
        "settings",
        "Change how Talking Ben behaves in this server",
        default_member_permissions=discord.Permissions(manage_guild=True),
        **SERVER_ONLY,
    )

    def __init__(
        self,
        bot: discord.Bot,
        calls: CallManager,
        store: SettingsStore,
        sounds: Sounds,
        *,
        read_chat: bool = False,
        moods=None,
        revenge=None,
    ):
        self.bot = bot
        self.calls = calls
        self.store = store
        self.sounds = sounds
        self.read_chat = read_chat
        self.moods = moods  # mood.Moods, or None for no moods
        self.revenge = revenge  # revenge.Revenge: calls back after a fake hang-up
        self._call_backs: set = set()
        # Set at startup from the developer portal settings (bot.py)
        self.user_install_enabled = False

    # ───────── helpers ─────────
    def _settings(self, guild_id: int | None) -> GuildSettings:
        # Only servers Ben is actually in have settings. Elsewhere (DMs, or a server where
        # someone uses Ben from their own account) he uses the defaults.
        if guild_id and self.bot.get_guild(guild_id) is not None:
            return self.store.get(guild_id)
        return GuildSettings()

    def _home(self, guild_id: int | None) -> int | None:
        """The server whose mood and settings count here: None in DMs and in servers Ben
        isn't in (then it's the person's own)."""
        return guild_id if guild_id and self.bot.get_guild(guild_id) is not None else None

    def _answered(self, guild_id: int | None, user_id: int, channel_id: int | None, in_bot_dm: bool) -> None:
        """Remember where Ben answered, for announcing his mood there later."""
        if self.moods is None:
            return
        home = self._home(guild_id)
        can_post = home is not None or in_bot_dm
        self.moods.answered_in(home, user_id, channel_id if can_post else None)

    def _hangup_gamble(self, ctx: discord.ApplicationContext) -> str:
        """For someone who isn't a Friend of Ben: "works", "refuses" (No + kick) or "fakes"
        (hangs up, then calls right back angry)."""
        works = self._settings(ctx.guild_id).hangup_success
        if self.moods is not None:
            works = self.moods.hangup_works(self._home(ctx.guild_id), ctx.author.id, works)
        if random.random() * 100 < works:
            return "works"
        return "fakes" if self.revenge is not None and random.random() < FAKE_HANGUP_SHARE else "refuses"

    def _moody(self, ctx: discord.ApplicationContext, percent: int) -> float:
        """A moody-phone chance, much smaller when Ben is in a good mood."""
        if self.moods is None:
            return float(percent)
        return self.moods.moody_chance(self._home(ctx.guild_id), ctx.author.id, percent)

    @property
    def app_id(self) -> int:
        return self.bot.application_id or self.bot.user.id

    async def _tell_missing(self, ctx: discord.ApplicationContext, lacking: list[str], *,
                            channel=None, what: str | None = None) -> None:
        embed, view = missing_permissions_message(self.app_id, ctx.guild, lacking, channel=channel, what=what)
        kwargs = {"embed": embed, "ephemeral": True}
        if view is not None:
            kwargs["view"] = view
        if ctx.response.is_done():
            await ctx.followup.send(**kwargs)
        else:
            await ctx.respond(**kwargs)

    def _embed(self, text: str, colour: discord.Colour = BROWN) -> discord.Embed:
        e = discord.Embed(description=text, colour=colour)
        me = self.bot.user
        e.set_author(name="Talking Ben", icon_url=me.display_avatar.url if me else None)
        return e

    @staticmethod
    def _rolled(percent: float) -> bool:
        return percent > 0 and random.random() * 100 < percent

    # ───────── calls ─────────
    @discord.slash_command(description="Call Talking Ben into your voice channel, or another one", **SERVER_ONLY)
    @discord.option("channel", discord.SlashCommandOptionType.channel,
                    channel_types=[discord.ChannelType.voice, discord.ChannelType.stage_voice],
                    description="Voice channel to call Ben into. Leave empty for the one you're in.",
                    required=False)
    async def call(self, ctx: discord.ApplicationContext,
                   channel: discord.VoiceChannel | discord.StageChannel | None = None):
        voice = ctx.author.voice if isinstance(ctx.author, discord.Member) else None
        mine = voice.channel if voice is not None else None
        target = channel or mine
        if target is None:
            await ctx.respond("Join a voice channel first, or pick one: `/call channel:`", ephemeral=True)
            return

        if channel is not None and channel != mine:
            # Only into channels you could join yourself: no dropping Ben into private rooms.
            yours = channel.permissions_for(ctx.author)
            if not (yours.view_channel and yours.connect):
                await ctx.respond(f"You can't join {channel.mention} yourself, so you can't call Ben in there "
                                  f"either.", ephemeral=True)
                return

        current = self.calls.get(ctx.guild_id)
        if current and current.vc.channel == target:
            await ctx.respond("Ben is already on the phone with you." if target == mine
                              else f"Ben is already on the phone in {target.mention}.", ephemeral=True)
            return

        perms = target.permissions_for(ctx.guild.me)
        lacking = missing(perms, CALL_REQUIRED)
        if lacking:
            await self._tell_missing(ctx, lacking, channel=target, what=f"join {target.mention}")
            return

        lock = self.calls.lock(ctx.guild_id)
        if lock.locked():
            await ctx.respond("Ben is busy with the phone, try again in a second.", ephemeral=True)
            return

        s = self._settings(ctx.guild_id)
        if self._rolled(self._moody(ctx, s.ignore_call_chance)):
            await ctx.respond(embed=self._embed(
                f"📵 {ctx.author.mention} tried to call Ben, but he didn't pick up.", RED))
            return

        await ctx.defer()
        async with lock:
            try:
                await self.calls.start(target)
            except Exception as exc:
                log.exception("Call failed")
                await ctx.followup.send(f"📵 Couldn't call Ben: `{exc}`", ephemeral=True)
                return

        if not s.listening:
            how = "He isn't listening to voice right now (`/settings listening`), use `/ask`."
        elif s.wake_mode == "name":
            how = "Say **\"Ben\"** and ask him something."
        else:
            how = "Just ask him something."
        where = "" if target == mine else f" into {target.mention}"
        if not people.has_people(target):
            how = "Nobody's in there yet: if nobody joins within 2 minutes he hangs up."
        await ctx.followup.send(embed=self._embed(f"📞 {ctx.author.mention} called Ben{where}! {how}", GREEN))

        if isinstance(target, discord.StageChannel) and not perms.mute_members:
            await self._tell_missing(ctx, ["mute_members"], channel=target,
                                     what="make himself a speaker (until then someone has to invite him up)")

    @discord.slash_command(description="Hang up on Talking Ben", **SERVER_ONLY)
    async def hangup(self, ctx: discord.ApplicationContext):
        call = self.calls.get(ctx.guild_id)
        if call is None:
            if ctx.guild.voice_client:  # Ben is in a channel we lost track of
                await playback.disconnect(ctx.guild.voice_client)
                await ctx.respond("☎️ Ben hung up.", ephemeral=True)
            else:
                await ctx.respond("Ben isn't on a call.", ephemeral=True)
            return

        lock = self.calls.lock(ctx.guild_id)
        if lock.locked():
            await ctx.respond("Ben is busy with the phone, try again in a second.", ephemeral=True)
            return

        await ctx.defer()
        friend = is_friend(ctx.author, self.store)
        outcome = "works" if friend else self._hangup_gamble(ctx)
        async with lock:
            if outcome == "refuses":
                await call.say(self.sounds.pick("no"))
                text = f"📞 {ctx.author.mention} tried to hang up on Ben. Ben did not like that."
                voice = ctx.author.voice if isinstance(ctx.author, discord.Member) else None
                if voice and voice.channel == call.vc.channel and ctx.guild.me.guild_permissions.move_members:
                    try:
                        await ctx.author.move_to(None, reason="Tried to hang up on Ben")
                        text += " Bye."
                    except discord.HTTPException:
                        pass
                await ctx.followup.send(embed=self._embed(text, RED))
                return

            channel = call.current_channel()
            await self.calls.end(ctx.guild_id)

        if outcome == "fakes" and channel is not None:
            # he doesn't want to feel left out: he calls right back, angry
            await ctx.followup.send(embed=self._embed(f"☎️ {ctx.author.mention} hung up on Ben...", ORANGE))
            task = asyncio.create_task(self.revenge.call_back(ctx.guild, channel, ctx.author.id))
            self._call_backs.add(task)
            task.add_done_callback(self._call_backs.discard)
            return
        extra = f" (they're a **{FRIEND_ROLE}**)" if friend else " Lucky."
        await ctx.followup.send(embed=self._embed(f"☎️ {ctx.author.mention} hung up on Ben.{extra}", ORANGE))

    # ───────── answers ─────────
    async def _reply_with(self, ctx: discord.ApplicationContext, kind: str, path: Path, question: str | None):
        text = answer_text(kind, path)
        if question:
            # in Ben's own DMs it's obvious who asked, everywhere else say who
            who = "" if ctx.interaction.context == Ctx.bot_dm else f"{ctx.author.mention}: "
            text = f"{who}**{question}**\n\n{text}"

        call = self.calls.get(ctx.guild_id)
        if call:
            await ctx.defer()
            await call.say(path)
            await ctx.followup.send(embed=self._embed(text))
        else:
            # not in a call: send the sound along so you can still hear him
            await ctx.respond(embed=self._embed(text), file=discord.File(path))

    @discord.slash_command(description="Ask Talking Ben a question", **EVERYWHERE)
    @discord.option("question", str, description="What do you want to ask Ben?", max_length=200)
    async def ask(self, ctx: discord.ApplicationContext, question: str):
        in_bot_dm = ctx.interaction.context == Ctx.bot_dm
        self._answered(ctx.guild_id, ctx.author.id, ctx.channel_id, in_bot_dm)
        if self.moods is not None and await self.moods.text_question(self._home(ctx.guild_id), ctx.author.id):
            who = "" if in_bot_dm else f"{ctx.author.mention}: "
            await ctx.respond(embed=self._embed(f"{who}**{question}**\n\n🙉 *Nananana.* Ben is done with your "
                                                "questions.", RED))
            return
        picked = self.calls.pick_answer(self._home(ctx.guild_id), ctx.author.id, self._settings(ctx.guild_id),
                                        long=len(question) > LONG_TEXT)
        if picked is None:
            await ctx.respond("Ben has no sounds to answer with.", ephemeral=True)
            return
        if picked[0] == IGNORED:
            who = "" if in_bot_dm else f"{ctx.author.mention}: "
            await ctx.respond(embed=self._embed(f"{who}**{question}**\n\n🙉 *Ben ignored you.*", RED))
            return
        await self._reply_with(ctx, *picked, question)

    @discord.slash_command(description="Make Talking Ben say something specific", **EVERYWHERE)
    @discord.option("what", str, description="What Ben says", choices=["yes", "no", "yapping"])
    async def say(self, ctx: discord.ApplicationContext, what: str):
        path = self.sounds.pick(what)
        if path is None:
            await ctx.respond(f"Ben has no '{what}' sound.", ephemeral=True)
            return
        await self._reply_with(ctx, what, path, None)

    # ───────── invite ─────────
    @discord.slash_command(description="Get a link to add Talking Ben to a server or to your account",
                           **EVERYWHERE)
    async def invite(self, ctx: discord.ApplicationContext):
        guild = self.bot.get_guild(ctx.guild_id) if ctx.guild_id else None
        embed = self._embed("☎️ Take Ben with you!")
        embed.add_field(
            name="➕ Add to a server",
            value="Ben joins the server: `/call` him in voice, chat with him, change `/settings`.",
            inline=False,
        )
        buttons = [("Add to server", "➕", server_invite_url(self.app_id))]

        if ctx.guild_id and guild is None:
            # used from someone's account in a server Ben isn't in (yet)
            embed.add_field(name="🏠 This server", value="Ben isn't in this server yet. "
                            "Someone with **Manage Server** can add him here.", inline=False)
            buttons.insert(0, ("Add to this server", "🏠", server_invite_url(self.app_id, guild_id=ctx.guild_id)))

        if self.user_install_enabled:
            embed.add_field(
                name="👤 Add to my apps",
                value="Use `/ask`, `/say` and `/invite` anywhere: in DMs and group chats with friends, "
                "and in servers Ben isn't in.",
                inline=False,
            )
            buttons.append(("Add to my apps", "👤", user_install_url(self.app_id)))

        lacking = missing(guild.me.guild_permissions) if guild is not None and guild.me else []
        if lacking:
            embed.add_field(
                name="🔒 Missing here",
                value="Ben is missing " + ", ".join(f"**{p.replace('_', ' ').title()}**" for p in lacking)
                + " in this server. **Grant permissions** fixes that.",
                inline=False,
            )
            buttons.insert(0, ("Grant permissions", "🔑", server_invite_url(self.app_id, guild_id=guild.id)))

        await ctx.respond(embed=embed, view=link_view(*buttons[:5]), ephemeral=True)

    # ───────── chat ─────────
    async def _is_reply_to_me(self, message: discord.Message) -> bool:
        ref = message.reference
        if ref is None or ref.message_id is None:
            return False
        author = getattr(ref.resolved, "author", None)  # resolved can also be a deleted message
        if author is None and ref.resolved is None:
            try:
                author = (await message.channel.fetch_message(ref.message_id)).author
            except discord.HTTPException:
                return False
        return author is not None and author.id == self.bot.user.id

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or message.type not in CHAT_MESSAGE_TYPES:
            return

        if message.guild is not None:
            s = self.store.get(message.guild.id)
            if not s.chat:
                return
            perms = message.channel.permissions_for(message.guild.me)
            if missing(perms, CHAT_REQUIRED):
                return  # he can't say anything here, not even that he's missing something
            talking_to_ben = (
                self.bot.user in message.mentions
                or (self.read_chat and meant_for_ben(message.content or ""))
                or await self._is_reply_to_me(message)
            )
            if not talking_to_ben:
                return
        else:
            s = GuildSettings()  # DMs: always answer, default chances

        guild_id = message.guild.id if message.guild else None
        self._answered(guild_id, message.author.id, message.channel.id, in_bot_dm=message.guild is None)
        if self.moods is not None and await self.moods.text_question(guild_id, message.author.id):
            try:
                await message.reply("🙉 *Nananana.*", mention_author=False)
            except discord.Forbidden:
                await message.channel.send("🙉 *Nananana.*")
            return
        picked = self.calls.pick_answer(guild_id, message.author.id, s,
                                        long=len(message.content or "") > LONG_TEXT)
        if picked is None:
            return
        kind, path = picked

        text = "🙉 *Ben ignored you.*" if kind == IGNORED else answer_text(kind, path)
        try:
            await message.reply(text, mention_author=False)
        except discord.Forbidden:
            # replying needs Read Message History; a plain message still works without it
            await message.channel.send(text)
        call = self.calls.get(message.guild.id) if message.guild else None
        if call and path is not None:
            await call.say(path)

    # ───────── mood ─────────
    @discord.slash_command(description="See or change Talking Ben's mood", **EVERYWHERE)
    @discord.option("set", str, required=False, choices=["good", "bad", "neutral"],
                    description="Put Ben in this mood until his next mood swing")
    @discord.option("who_can_set", str, required=False, choices=["friends", "everyone"],
                    description=f"Servers: who may use set (only people with the {FRIEND_ROLE} role decide)")
    @discord.option("swings", bool, required=False,
                    description="On: his mood changes every few hours. Off: always neutral. (Servers: Manage Server)")
    async def mood(self, ctx: discord.ApplicationContext, set: str | None = None,
                   who_can_set: str | None = None, swings: bool | None = None):
        if self.moods is None:
            await ctx.respond("Ben has no moods here.", ephemeral=True)
            return
        home = self._home(ctx.guild_id)
        where = "in this server" if home is not None else "in your DMs with him"
        friend = home is not None and is_friend(ctx.author, self.store)
        notes = []

        if swings is not None:
            if home is not None and not (isinstance(ctx.author, discord.Member)
                                         and ctx.author.guild_permissions.manage_guild):
                await ctx.respond("Only people with **Manage Server** can turn mood swings on or off here.",
                                  ephemeral=True)
                return
            self.moods.set_swings(home, ctx.author.id, swings)

        if who_can_set is not None:
            if home is None:
                notes.append("(`who_can_set` is for servers: in your DMs only you can set his mood anyway.)")
            elif not friend:
                await ctx.respond(f"Only people with the **{FRIEND_ROLE}** role decide that.", ephemeral=True)
                return
            else:
                self.store.update(home, mood_setters=who_can_set)

        on = self.moods.enabled(("guild", home) if home is not None else ("user", ctx.author.id))
        if set is not None:
            setters = self.store.get(home).mood_setters if home is not None else "everyone"
            if home is not None and setters == "friends" and not friend:
                await ctx.respond(f"Only people with the **{FRIEND_ROLE}** role can change Ben's mood here.",
                                  ephemeral=True)
                return
            if not on:
                await ctx.respond(f"Mood swings are off {where}, so Ben stays neutral (`/mood swings:True`).",
                                  ephemeral=True)
                return
            if not await self.moods.set_mood(home, ctx.author.id, set):
                notes.append(f"Ben already was in a {set} mood.")

        current = self.moods.mood(home, ctx.author.id)
        face = {"good": "😄 Ben is in a **good** mood", "bad": "😠 Ben is in a **bad** mood"}.get(
            current, "😐 Ben is in a **normal** mood")
        lines = [f"{face} {where}.",
                 f"Mood swings {where}: **{'on' if on else 'off'}** "
                 f"(`/mood swings:{'False' if on else 'True'}` to turn them {'off' if on else 'on'})."]
        if home is not None:
            setters = self.store.get(home).mood_setters
            lines.append(f"`/mood set` here: **{'everyone' if setters == 'everyone' else f'{FRIEND_ROLE} only'}**.")
        await ctx.respond(embed=self._embed("\n".join(lines + notes)), ephemeral=True)

    # ───────── settings ─────────
    async def _show(self, ctx: discord.ApplicationContext, s: GuildSettings, note: str | None = None):
        await ctx.respond(note, embed=settings_embed(s, ctx.guild), ephemeral=True)

    @settings_group.command(name="show", description="Show all Talking Ben settings")
    async def settings_show(self, ctx: discord.ApplicationContext):
        await self._show(ctx, self.store.get(ctx.guild_id))

    @settings_group.command(name="listening", description="Turn voice listening on or off")
    @discord.option("enabled", bool, description="On: Ben listens in calls. Off: only /ask works.")
    async def settings_listening(self, ctx: discord.ApplicationContext, enabled: bool):
        s = self.store.update(ctx.guild_id, listening=enabled)
        await self._show(ctx, s, f"✅ Listening is now **{'on' if enabled else 'off'}**.")

    @settings_group.command(name="mode", description="When does Ben answer?")
    @discord.option(
        "mode",
        str,
        description="How Ben decides someone is talking to him",
        choices=[discord.OptionChoice(f"{k}: {v}"[:100], k) for k, v in WAKE_MODES.items()],
    )
    async def settings_mode(self, ctx: discord.ApplicationContext, mode: str):
        s = self.store.update(ctx.guild_id, wake_mode=mode)
        await self._show(ctx, s, f"✅ Mode is now **{mode}**.")

    @settings_group.command(name="strictness", description="How picky Ben is about hearing his name")
    @discord.option(
        "level",
        str,
        description="Ben doesn't hear you: go looser. Ben answers random stuff: go stricter.",
        choices=[discord.OptionChoice(f"{k}: {v}"[:100], k) for k, v in STRICTNESS.items()],
    )
    async def settings_strictness(self, ctx: discord.ApplicationContext, level: str):
        s = self.store.update(ctx.guild_id, strictness=level)
        await self._show(ctx, s, f"✅ Strictness is now **{level}**.")

    @settings_group.command(name="answer-delay", description="How long Ben waits after you stop talking")
    @discord.option("seconds", float, description="Default 0.8. Lower = snappier, higher = lets you pause",
                    min_value=0.3, max_value=3.0)
    async def settings_answer_delay(self, ctx: discord.ApplicationContext, seconds: float):
        s = self.store.update(ctx.guild_id, answer_delay=round(seconds, 2))
        await self._show(ctx, s, f"✅ Ben now waits **{seconds:.1f}s**.")

    @settings_group.command(name="answers", description="How often Ben says yes, no or yaps")
    @discord.option("yes", int, description="Chance of 'yes' (default 40)", min_value=0, max_value=100, required=False)
    @discord.option("no", int, description="Chance of 'no' (default 40)", min_value=0, max_value=100, required=False)
    @discord.option("yapping", int, description="Chance of ho-ho-ho, ugh and friends (default 20)",
                    min_value=0, max_value=100, required=False)
    async def settings_answers(self, ctx: discord.ApplicationContext,
                               yes: int | None = None, no: int | None = None, yapping: int | None = None):
        current = self.store.get(ctx.guild_id)
        new = {
            "chance_yes": current.chance_yes if yes is None else yes,
            "chance_no": current.chance_no if no is None else no,
            "chance_yapping": current.chance_yapping if yapping is None else yapping,
        }
        if sum(new.values()) == 0:
            await ctx.respond("At least one of them has to be above 0.", ephemeral=True)
            return
        s = self.store.update(ctx.guild_id, **new)
        note = "✅ Updated."
        if sum(new.values()) != 100:
            note += " (They don't add up to 100, so they're scaled: what you see below is what you get.)"
        await self._show(ctx, s, note)

    @settings_group.command(name="chat", description="Should Ben answer in text chat?")
    @discord.option("enabled", bool, description="On: Ben answers when you @mention him or reply to him")
    async def settings_chat(self, ctx: discord.ApplicationContext, enabled: bool):
        s = self.store.update(ctx.guild_id, chat=enabled)
        await self._show(ctx, s, f"✅ Chat answers are now **{'on' if enabled else 'off'}**.")

    @settings_group.command(name="phone", description="How moody Ben is about the phone")
    @discord.option("ignore_calls", int, description="% chance Ben doesn't pick up a /call (default 5)",
                    min_value=0, max_value=100, required=False)
    @discord.option("hangups", int,
                    description=f"% chance /hangup works for people without the {FRIEND_ROLE} role (default 33)",
                    min_value=0, max_value=100, required=False)
    async def settings_phone(self, ctx: discord.ApplicationContext,
                             ignore_calls: int | None = None, hangups: int | None = None):
        changes = {}
        if ignore_calls is not None:
            changes["ignore_call_chance"] = ignore_calls
        if hangups is not None:
            changes["hangup_success"] = hangups
        s = self.store.update(ctx.guild_id, **changes) if changes else self.store.get(ctx.guild_id)
        await self._show(ctx, s, "✅ Updated.")
        lacking = [p for p in ("move_members", "manage_roles") if not getattr(ctx.guild.me.guild_permissions, p)]
        if s.hangup_success < 100 and lacking:
            await self._tell_missing(ctx, lacking, what="kick people who hang up on him, or make the "
                                     f"{FRIEND_ROLE} role")

    @settings_group.command(name="on-his-own", description="How often Ben calls in or hangs up by himself")
    @discord.option("drop_in", int, description="% chance per 10 min he calls into a voice channel (default 5, less if alone). 0 = never", min_value=0, max_value=100, required=False)
    @discord.option("hang_up", int, description="% chance per 10 min of a call he gets bored and hangs up (default 2). 0 = never", min_value=0, max_value=100, required=False)
    async def settings_on_his_own(self, ctx: discord.ApplicationContext,
                                  drop_in: int | None = None, hang_up: int | None = None):
        changes = {}
        if drop_in is not None:
            changes["drop_in_chance"] = drop_in
        if hang_up is not None:
            changes["hang_up_chance"] = hang_up
        s = self.store.update(ctx.guild_id, **changes) if changes else self.store.get(ctx.guild_id)
        await self._show(ctx, s, "✅ Updated." if changes else None)

    @settings_group.command(name="reset", description="Put every setting back to default")
    async def settings_reset(self, ctx: discord.ApplicationContext):
        s = self.store.reset(ctx.guild_id)
        await self._show(ctx, s, "✅ Back to defaults.")

    # ───────── errors ─────────
    @commands.Cog.listener()
    async def on_application_command_error(self, ctx: discord.ApplicationContext, error: discord.DiscordException):
        original = getattr(error, "original", error)
        if isinstance(original, discord.Forbidden) and ctx.guild is not None and ctx.guild.me is not None:
            channel = ctx.channel if isinstance(ctx.channel, discord.abc.GuildChannel) else None
            have = channel.permissions_for(ctx.guild.me) if channel else ctx.guild.me.guild_permissions
            lacking = missing(have) or ["view_channel"]
            log.warning("/%s in %s: missing permissions %s (%s)", ctx.command, ctx.guild.name, lacking, original)
            try:
                await self._tell_missing(ctx, lacking, channel=channel, what=f"do `/{ctx.command}`")
            except discord.HTTPException:
                pass
            return

        log.error("/%s failed", ctx.command, exc_info=original)
        try:
            msg = "📵 Something went wrong, try again."
            if ctx.response.is_done():
                await ctx.followup.send(msg, ephemeral=True)
            else:
                await ctx.respond(msg, ephemeral=True)
        except discord.HTTPException:
            pass
