"""Ben calling in, and hanging up, by himself.

Every 10 minutes, per server (/settings on-his-own):

- Not in a call: every voice channel with people in it gets a roll at drop_in_chance (someone
  alone gets a lower chance than a group, and the longer people have been in there, the more
  he feels like joining, up to 3x). If a roll hits, Ben calls in like a normal /call
  (ring, "Ben") and says so in the channel's chat. He leaves people alone in the AFK channel,
  Stage channels, full channels and channels where everyone has deafened themselves.
- In a call for at least 10 minutes: a roll at hang_up_chance. If it hits he gets bored and
  hangs up (with the hang-up sound) and says so in the chat.

After any call ends (/hangup, nobody left, or him hanging up himself) he waits 30 minutes
before he calls in by himself again.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time

import discord

from .call import CallManager
from .guild_settings import SettingsStore
from .people import people_in

log = logging.getLogger("ben.dropin")

CHECK_EVERY = 10 * 60  # seconds between rolls
ALONE_FACTOR = 0.6  # someone alone gets this share of the normal chance
QUIET_AFTER_CALL = 30 * 60  # no dropping in this soon after a call in that server ended
MIN_CALL_AGE = CHECK_EVERY  # he doesn't get bored of a call younger than this
# The longer people have been in a channel, the more Ben feels like joining: the drop-in chance
# grows by this much per hour of call, up to URGE_MAX times the normal chance.
URGE_PER_HOUR = 0.5
URGE_MAX = 3.0


class CallLengths:
    """How long each voice channel has had people in it without a break.

    Ben can't know how long calls were going before he started, so those count from then.
    """

    def __init__(self) -> None:
        self._since: dict[int, float] = {}

    def update(self, channel) -> None:
        """Call this when someone joins or leaves `channel`."""
        if channel is None:
            return
        if people_in(channel):
            self._since.setdefault(channel.id, time.monotonic())
        else:
            self._since.pop(channel.id, None)

    def hours(self, channel) -> float:
        since = self._since.get(channel.id)
        return 0.0 if since is None else (time.monotonic() - since) / 3600


def urge(hours: float) -> float:
    """Drop-in chance multiplier for a call that's been going this long."""
    return min(1.0 + URGE_PER_HOUR * hours, URGE_MAX)


def listeners(channel) -> list[int]:
    """People in the channel who can actually hear Ben (not deafened)."""
    states = channel.voice_states
    return [uid for uid in people_in(channel) if not (states[uid].self_deaf or states[uid].deaf)]


def chance_for(channel, percent: int, hours: float = 0.0) -> float:
    """Chance (0..1) that Ben calls into this channel at one check, for a call `hours` long."""
    n = len(listeners(channel))
    if n == 0 or percent <= 0:
        return 0.0
    return min(1.0, percent / 100 * (ALONE_FACTOR if n == 1 else 1.0) * urge(hours))


def can_drop_into(channel, guild: discord.Guild) -> bool:
    if isinstance(channel, discord.StageChannel) or channel == guild.afk_channel:
        return False
    if channel.user_limit and len(channel.voice_states) >= channel.user_limit:
        return False
    perms = channel.permissions_for(guild.me)
    return perms.view_channel and perms.connect and perms.speak


def pick_channel(guild: discord.Guild, percent: int, rng: random.Random = random,
                 lengths: CallLengths | None = None):
    """The channel Ben feels like calling into right now, or None."""
    channels = [c for c in guild.voice_channels if can_drop_into(c, guild)]
    rng.shuffle(channels)
    for channel in channels:
        hours = lengths.hours(channel) if lengths is not None else 0.0
        if rng.random() < chance_for(channel, percent, hours):
            return channel
    return None


class DropIns:
    def __init__(self, bot: discord.Bot, calls: CallManager, store: SettingsStore) -> None:
        self.bot = bot
        self.calls = calls
        self.store = store
        self.lengths = CallLengths()
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="ben-drop-ins")

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(CHECK_EVERY)
            for guild in list(self.bot.guilds):
                try:
                    if guild.id in self.calls.calls:
                        await self.maybe_hang_up(guild)
                    else:
                        await self.maybe_drop_in(guild)
                except Exception:
                    log.exception("Calling in or hanging up by himself failed in %s", guild.name)

    async def maybe_hang_up(self, guild: discord.Guild, rng: random.Random = random) -> bool:
        """Roll for getting bored of the call in this server; returns True if Ben hung up."""
        settings = self.store.get(guild.id)
        call = self.calls.calls.get(guild.id)
        if call is None or settings.hang_up_chance <= 0:
            return False
        if time.monotonic() - call.started_at < MIN_CALL_AGE:
            return False
        if rng.random() >= settings.hang_up_chance / 100:
            return False
        async with self.calls.lock(guild.id):
            if self.calls.calls.get(guild.id) is not call:
                return False
            channel = call.current_channel()
            log.info("Ben got bored of the call in %s, hanging up", guild.name)
            await self.calls.end(guild.id, play_sound=True)
        if channel is not None:
            await self._say_in_chat(channel, "☎️ Ben got bored and hung up.")
        return True

    async def maybe_drop_in(self, guild: discord.Guild) -> bool:
        """Roll for this server; returns True if Ben called in."""
        settings = self.store.get(guild.id)
        percent = settings.drop_in_chance
        if percent <= 0 or guild.me is None:
            return False
        if guild.id in self.calls.calls or guild.voice_client is not None or (
            guild.me.voice is not None and guild.me.voice.channel is not None
        ):
            return False  # already on the phone
        if time.monotonic() - self.calls.last_ended.get(guild.id, float("-inf")) < QUIET_AFTER_CALL:
            return False

        channel = pick_channel(guild, percent, lengths=self.lengths)
        if channel is None:
            return False
        async with self.calls.lock(guild.id):
            if guild.id in self.calls.calls:
                return False
            log.info("Ben feels like calling into %s / %s", guild.name, channel.name)
            await self.calls.start(channel, ring=True)
        await self._announce(channel, settings)
        return True

    @classmethod
    async def _announce(cls, channel, settings) -> None:
        """A line in the voice channel's own chat, so people know why he's there."""
        if not settings.listening:
            how = "Ask him something with `/ask`"
        elif settings.wake_mode == "name":
            how = "Say **\"Ben\"** and ask him something"
        else:
            how = "Just ask him something"
        await cls._say_in_chat(channel, f"☎️ Ben felt like calling in. {how}, or `/hangup` if you're busy.")

    @staticmethod
    async def _say_in_chat(channel, text: str) -> None:
        """A line in the voice channel's own chat, if Ben may write there."""
        if not channel.permissions_for(channel.guild.me).send_messages:
            return
        try:
            await channel.send(embed=discord.Embed(description=text, colour=discord.Colour(0x8B5A2B)))
        except discord.HTTPException:
            pass
