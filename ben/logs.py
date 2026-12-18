"""Keeping py-cord's voice noise out of the log.

py-cord logs a lot of things during voice reconnects with full tracebacks, even though it (or
Ben) handles them: a closed connection it was about to write to, the first audio packets after
a reconnect that can't be decrypted or decoded yet, retries. This filter turns the harmless
ones into DEBUG lines (shown only with LOG_LEVEL=DEBUG) and the ones worth seeing into a single
line without the traceback. Ben's own unexpected errors keep their tracebacks.
"""

from __future__ import annotations

import logging

# (logger name starts with, message starts with) -> what to do
#   "debug":   harmless: only with LOG_LEVEL=DEBUG
#   "info":    worth a line: one line, no traceback, as INFO
#   "warning": worth a line: one line, no traceback, as WARNING
RULES: list[tuple[str, str, str]] = [
    ("discord.player", "Speaking call in player failed", "debug"),
    ("discord.opus", "Opus decode failed", "debug"),
    ("discord.voice.receive", "Critical error at AEAD", "debug"),
    ("discord.voice.receive", "CryptoError while decoding a voice packet", "debug"),
    ("discord.voice.client", "Skipping member referencing ID", "debug"),
    ("discord.voice.state", "Socket reader", "debug"),
    ("discord.voice.gateway", "Identifying ourselves", "debug"),  # contains a voice token
    ("discord.voice.gateway", "Upgrading to DAVE connection", "debug"),
    ("discord.voice.gateway", "Preparing to upgrade to a DAVE connection", "debug"),
    ("discord.voice.state", "Disconnected from voice... Reconnecting", "info"),
    ("discord.voice.state", "Failed to connect to voice... Retrying", "info"),
    ("discord.voice.state", "Error while connecting to voice", "warning"),
]
LEVELS = {"debug": logging.DEBUG, "info": logging.INFO, "warning": logging.WARNING}


def _short(exc: BaseException) -> str:
    code = getattr(exc, "code", None)
    text = f"code {code}" if code is not None else str(exc)
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


class QuietVoiceNoise(logging.Filter):
    def __init__(self, level: int) -> None:
        super().__init__()
        self.level = level  # the LOG_LEVEL in use

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        for prefix, start, action in RULES:
            if record.name.startswith(prefix) and message.startswith(start):
                level = LEVELS[action]
                if level < self.level:
                    return False
                if record.exc_info and record.exc_info[1] is not None:
                    message = f"{message} ({_short(record.exc_info[1])})"
                record.msg, record.args = message, ()
                record.exc_info, record.exc_text = None, None
                record.levelno, record.levelname = level, logging.getLevelName(level)
                return True
        return True


def install(level_name: str) -> None:
    """Put the filter on every handler of the root logger (call after logging.basicConfig)."""
    level = logging.getLevelName(level_name)
    level = level if isinstance(level, int) else logging.INFO
    for handler in logging.getLogger().handlers:
        handler.addFilter(QuietVoiceNoise(level))
