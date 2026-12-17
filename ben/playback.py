"""Playing sounds in a voice channel, including the Stage channel speaker dance."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import discord

log = logging.getLogger("ben.playback")


async def become_speaker(guild: discord.Guild) -> bool:
    """Make sure Ben is a speaker (not audience) when he is in a Stage channel.

    Needs the "Mute Members" permission (or a Stage moderator role) to promote himself.
    Without it Ben raises his hand and someone has to invite him to speak.
    """
    me = guild.me
    if not me.voice or not isinstance(me.voice.channel, discord.StageChannel):
        return True
    if not me.voice.suppress:
        return True

    try:
        await me.edit(suppress=False)
    except discord.Forbidden:
        log.info("No permission to become speaker in %s, raising hand instead", guild.name)
        try:
            await me.request_to_speak()
        except discord.HTTPException:
            pass
        return False
    except discord.HTTPException as exc:
        log.warning("Could not become speaker in %s: %s", guild.name, exc)
        return False

    for _ in range(30):
        if guild.me.voice and not guild.me.voice.suppress:
            return True
        await asyncio.sleep(0.1)
    return False


def _stop_reconnecting(vc: discord.VoiceClient) -> None:
    """py-cord's disconnect() leaves its own reconnect loop running. If that loop was retrying
    (after a dropped connection), it would later drag Ben back into the channel on a
    connection nobody uses anymore. Stop it first."""
    connection = getattr(vc, "_connection", None)
    for name in ("_runner", "_connector"):
        task = getattr(connection, name, None)
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            setattr(connection, name, None)


async def disconnect(vc: discord.VoiceClient) -> None:
    """Leave voice without stalling.

    py-cord's disconnect() waits until Discord confirms Ben left, for as long as the connect
    timeout (20 s). When Ben is already out of voice (kicked, connection lost) that
    confirmation never comes, so it would always sit out the full 20 s. Then only the
    connection is closed, and otherwise the wait is capped.
    """
    me = vc.guild.me
    in_voice = me is not None and me.voice is not None and me.voice.channel is not None
    _stop_reconnecting(vc)
    try:
        if in_voice:
            await asyncio.wait_for(vc.disconnect(force=True), timeout=3)
        else:
            vc.stop()
            await vc._connection.disconnect(force=True, wait=False)
    except Exception:
        log.debug("Ignoring a problem while leaving voice", exc_info=True)
    finally:
        vc.cleanup()  # forget the connection, so Ben can connect again right away


async def play(vc: discord.VoiceClient, path: Path | None) -> None:
    """Play one file and wait until it is done."""
    if path is None or not vc.is_connected():
        return

    if isinstance(vc.channel, discord.StageChannel):
        await become_speaker(vc.guild)

    if vc.is_playing():
        vc.stop()

    try:
        source = discord.FFmpegOpusAudio(str(path), options="-loglevel error")
        await vc.play(source, wait_finish=True)
    except discord.ClientException as exc:
        log.warning("Could not play %s: %s", path.name, exc)


async def play_sequence(vc: discord.VoiceClient, paths: list[Path], gap: float = 0.15) -> None:
    for path in paths:
        await play(vc, path)
        await asyncio.sleep(gap)
