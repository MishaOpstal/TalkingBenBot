"""Finding and picking Ben's sound files.

assets/sounds/
  telephone/call/      played in name order when Ben joins (1_..., 2_..., 3_...). The last
                       one is Ben's greeting; when he comes back after being kicked out of
                       a call he plays the others and says something grumpier instead.
  telephone/hang_up/   one random file when Ben leaves
  answers/yes.mp3      "Yes"
  answers/no.mp3       "No"
  yapping/             everything else Ben can say (ho ho ho, ugh, ...)

The text Ben shows in chat for a sound comes from its file name: "hohoho.mp3" shows
"Hohoho". Put text in square brackets to choose it yourself: "snore [Zzz...].mp3".
"""

from __future__ import annotations

import random
import re
from pathlib import Path

from .guild_settings import GuildSettings

AUDIO_EXTENSIONS = {".mp3", ".ogg", ".wav", ".m4a", ".flac"}
KINDS = ("yes", "no", "yapping")

# Ben's mood (mood.py) makes some answers likelier: by sound name (file name without the
# [text] part), how much more or less likely each answer gets in a good or bad mood.
POSITIVE = {"yes", "hehehe", "hohoho"}  # yes, and laughing
NEGATIVE = {"no", "argh", "nananana"}
MOOD_BOOST = 2.5
MOOD_DAMP = 0.4


def sound_name(path: Path) -> str:
    """ "argh [Argh!].mp3" -> "argh" """
    return re.sub(r"\s*\[.*?\]", "", path.stem).strip().lower()


def mood_factor(mood: str, path: Path) -> float:
    name = sound_name(path)
    if mood == "good":
        return MOOD_BOOST if name in POSITIVE else MOOD_DAMP if name in NEGATIVE else 1.0
    if mood == "bad":
        return MOOD_BOOST if name in NEGATIVE else MOOD_DAMP if name in POSITIVE else 1.0
    return 1.0


def label(path: Path) -> str:
    """Chat text for a sound file."""
    match = re.search(r"\[(.+?)\]", path.stem)
    if match:
        return match.group(1)
    name = re.sub(r"[_\-]+", " ", path.stem).strip()
    return name[:1].upper() + name[1:]


class Sounds:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.call_dir = root / "telephone" / "call"
        self.hang_up_dir = root / "telephone" / "hang_up"
        self.answers_dir = root / "answers"
        self.yapping_dir = root / "yapping"

    @staticmethod
    def _list(folder: Path) -> list[Path]:
        if not folder.is_dir():
            return []
        return sorted(p for p in folder.iterdir() if p.suffix.lower() in AUDIO_EXTENSIONS)

    def _named(self, folder: Path, name: str) -> Path | None:
        # "yes.mp3" or "yes [Yes!].mp3"
        for path in self._list(folder):
            if re.sub(r"\s*\[.*?\]", "", path.stem).lower() == name:
                return path
        return None

    def _answer(self, name: str) -> Path | None:
        return self._named(self.answers_dir, name)

    def find(self, name: str) -> Path | None:
        """A sound by file name, answers first, then yapping: find("argh")."""
        return self._answer(name) or self._named(self.yapping_dir, name)

    def call_sequence(self) -> list[Path]:
        return self._list(self.call_dir)

    def ring_only(self) -> list[Path]:
        """The call sounds without Ben's greeting at the end (ring + pick up)."""
        sounds = self.call_sequence()
        return sounds[:-1] if len(sounds) > 1 else sounds

    def hang_up(self) -> Path | None:
        files = self._list(self.hang_up_dir)
        return random.choice(files) if files else None

    def yapping(self) -> list[Path]:
        return self._list(self.yapping_dir)

    def pick(self, kind: str) -> Path | None:
        """A sound of one kind: "yes", "no" or "yapping" (random one)."""
        if kind == "yapping":
            yaps = self.yapping()
            return random.choice(yaps) if yaps else None
        return self._answer(kind)

    def pick_answer(self, settings: GuildSettings, mood: str = "neutral") -> tuple[str, Path] | None:
        """Returns ("yes" | "no" | "yapping", file) using the server's chances, tilted by Ben's mood."""
        options: list[tuple[str, Path, float]] = []
        for kind, weight in (("yes", settings.chance_yes), ("no", settings.chance_no)):
            path = self._answer(kind)
            if weight > 0 and path is not None:
                options.append((kind, path, float(weight)))
        yaps = self.yapping()
        if settings.chance_yapping > 0 and yaps:
            options += [("yapping", path, settings.chance_yapping / len(yaps)) for path in yaps]
        options = [(kind, path, w * mood_factor(mood, path)) for kind, path, w in options]
        if not options:
            return None
        kind, path, _ = random.choices(options, weights=[w for _, _, w in options])[0]
        return kind, path

    def check(self) -> list[str]:
        """Human readable problems with the sound folder, empty list if all good."""
        problems = []
        if not self.call_sequence():
            problems.append(f"no call sounds in {self.call_dir}")
        if not self._list(self.hang_up_dir):
            problems.append(f"no hang up sounds in {self.hang_up_dir}")
        if not self._answer("yes") or not self._answer("no"):
            problems.append(f"yes/no answers missing in {self.answers_dir}")
        return problems
