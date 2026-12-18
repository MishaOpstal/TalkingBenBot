# Talking Ben Bot

Talking Ben in your Discord voice channel. `/call` him, say "Ben", ask a question, get a "Yes.", "No.", "Ho ho ho" or "Ugh". He also answers in text chat.

## Setup

1. **Make the bot** at <https://discord.com/developers/applications>: New Application → **Bot** → **Reset Token**, copy it. No privileged intents needed.
   For DMs with friends: **Installation** → Installation Contexts → tick **User Install** (Ben warns in the log when it's off).
2. **Configure**: copy `.env.example` to `.env` and paste the token after `DISCORD_TOKEN=`.
3. **Run** it, either way:
   - Docker: `docker compose up -d --build`
   - Python 3.10 to 3.14 with git and ffmpeg installed: `pip install -r requirements.txt` then `python bot.py`
4. **Invite** Ben with the link printed in the log on startup, or `/invite` once he's somewhere. The link is built from the permissions Ben actually uses (`ben/invite.py`).

The speech model (~40 MB) downloads by itself the first time.

## Commands

| Command | Who | What |
|---|---|---|
| `/call [channel]` | everyone | Ben joins your voice channel, or the one you pick (any you could join yourself), unless he's not in the mood |
| `/hangup` | everyone | Ben leaves. Always works for the **Friend of Ben** role; for everyone else it's a gamble (see below) |
| `/ask question` | everyone, everywhere | Ben answers out loud in the call, or with a sound file if he isn't in one |
| `/say yes/no/yapping` | everyone, everywhere | Make Ben say that |
| `/mood [set] [who_can_set] [swings]` | everyone, everywhere | See Ben's mood. `set:` changes it until his next mood swing (servers: Friends of Ben, or everyone if they allow it with `who_can_set:`). `swings:False` turns mood swings off (servers: Manage Server; DMs: your own) |
| `/invite` | everyone, everywhere | Links to add Ben to a server or to your own account, plus a "Grant permissions" button when he's missing any |
| `/settings show` | Manage Server | See everything below |
| `/settings listening` | Manage Server | Voice on/off. Off = only `/ask` works |
| `/settings mode` | Manage Server | `name`: say "Ben" first. `always`: answers whatever anyone says, like the app |
| `/settings strictness` | Manage Server | How picky he is about hearing "Ben" (see below) |
| `/settings answer-delay` | Manage Server | Seconds of silence before he answers (default 0.8) |
| `/settings answers` | Manage Server | Chances for yes / no / yapping (default 40 / 40 / 20) |
| `/settings chat` | Manage Server | Text chat answers on/off |
| `/settings phone` | Manage Server | % chance he ignores a `/call` (default 5), and % chance `/hangup` works for people without the Friend of Ben role (default 33) |
| `/settings on-his-own` | Manage Server | % chance every 10 minutes that he calls into a voice channel by himself (default 5, about once every 3 hours) and that he gets bored and hangs up (default 2). 0 = never |
| `/settings reset` | Manage Server | Back to defaults |

### DMs

- **DM Ben himself**: just type, he answers every message. `/ask` and `/say` work there too.
- **DMs and group chats with friends**: press **Add to my apps** in `/invite`. Then `/ask`, `/say` and `/invite` show up in every chat, like Wordle does. Ben can't read those chats, so it's slash commands only there.
- Commands don't show up in any DM while `DEV_GUILD_ID` is set: Discord only allows server-only commands in that server.

### Missing permissions

When Ben can't do something because a permission is missing, he tells whoever tried, which permission it is, and gives a **Grant permissions** button (it re-adds Ben to the same server with the missing permissions, without kicking him). If his role has it but a channel blocks it, he says that instead.

### Chat

In text chat Ben answers when you @mention him, reply to one of his messages, or DM him. With `READ_CHAT=true` he also answers messages that talk to him without a ping ("ben denk jij dat...", "dat vindt ben ook toch ben?"), while "ik ben moe" or "ben je thuis?" leave him alone. A set of Dutch grammar rules decides that in a few microseconds (`ben/ben_grammar.py`).

Ben hangs up by himself once nobody has been in his channel for 2 minutes (anyone joining in time keeps him there), and picks the call back up by himself after a restart.

**Hanging up on Ben is a gamble.** Ben makes a **Friend of Ben** role in every server (needs **Manage Roles**); admins hand it out, and friends can always `/hangup`. For anyone else `/hangup` works 33% of the time (`/settings phone hangups:`), 67% when he's in a good mood and only 1% in a bad one. The rest of the time he either refuses, says "No" and disconnects you, or hangs up and calls right back a few seconds later to say "No" and disconnect you anyway.

**Don't kick Ben out of a call.** If someone disconnects him, he calls right back (ring, pick up), says "No" instead of "Ben" and kicks them out of the call. Already gone, or fled while he said no? Then it's "Argh". He finds out who did it from the audit log, so he needs **View Audit Log** (without it he still comes back, but just goes "Argh"), and **Move Members** to kick. He always comes back, however often you kick him: to the first channel with people on his trail this session (the last 10 channels he was in, from where he is back to where he began; a session ends after 10 minutes out of voice), or else the busiest other voice channel. Only when nobody he can join is in voice at all does he stay gone; only `/hangup` (if he lets you) or 2 minutes without anyone in the call make him leave. If he just lost the connection (nobody kicked him), he quietly rejoins instead, waiting a little longer each time if it keeps happening.

**Ben has a mind of his own.** Every 10 minutes each voice channel with people in it has a small chance (`/settings on-his-own`, default 5%; someone alone gets 60% of that, and the longer the call has been going the more he wants in: up to 3x after 4 hours) that he rings in like a normal `/call`, with a line in the channel's chat. He skips the AFK channel, Stage channels, full channels and channels where everyone is deafened, and never calls in while he's already in a call in that server. In a call that's been going for at least 10 minutes he can also get bored and hang up (default 2% every 10 minutes). After any call ends, `/hangup` or his own, he waits 30 minutes before calling in by himself again.

**Ben has moods.** Every 1 to 3 hours his mood can swing, per server and per person for DMs, and he says so in the voice channel's chat and the last text channel he answered in. Moods calm down again after a while (2 to 3 hours on average).

- 😄 **Good**: more "Yes", "Hehehe" and "Hohoho". He's forgiving: far less likely to ignore a `/call`, more likely to let a `/hangup` work, dragging him around doesn't count against you, and after a kick he comes back laughing.
- 😠 **Bad**: more "No", "Argh" and "Nananana". Long questions (over 80 characters, or 6 seconds of talking) may get you ignored, a "No" or a "Nananana". Ask him 2 to 4 questions within 4 minutes (voice, `/ask` and chat all count) and he's done with you: "Nananana", and he disconnects you or throws you into a random other voice channel (or just "Nananana" if you're not in his call).

`/mood` shows his mood and `/mood set:` changes it until his next swing (he announces it like a swing of his own, without saying who did it): in a server only Friends of Ben can, unless they open it up with `/mood who_can_set:everyone`; in DMs you always can. `/mood swings:False` turns mood swings off (a server needs Manage Server; in DMs it's your own setting).

**Put Ben's role at the top** of Server Settings → Roles (only the owner, or someone above it, can drag it there; Ben can't move his own role). Then nobody with a lower role can kick or ban him from the server. Ben warns in the log and in `/settings show` when it isn't. Role order doesn't protect anyone in voice, though: disconnecting, moving or server-muting him only needs the permission, which is why he fights back instead.

**Don't mute Ben either.** Server-mute or server-deafen him and he undoes it right away, says "No", looks up who did it in the audit log and does the same to them for a minute (two in a bad mood; in a good mood he just laughs it off). Needs **Mute Members** and **Deafen Members**.

**Dragging Ben to another channel** is fine if someone is there, or joins within 5 seconds: "Uhh". Leave him alone there for 5 seconds and he walks back to where he was: "Hmm". Do that 3 times in a row (each drag less than a minute after your last), and on the 3rd he goes "Argh" and drags *you* into that empty channel. Come back and he sends you off again ("Argh"), twice. The 3rd time you come back he gives up with a "Hehehe"... but the next thing he answers you is "Nananana". He keeps count per person, and like kicking, he needs **View Audit Log** to know who dragged him (without it he just walks back with a "Hmm").

### Ben doesn't hear you, or hears things that aren't there

`/settings strictness`:

- `strict`: "Ben" has to be the first word ("Ben, ...", "Hey Ben, ..."). Fewest false alarms.
- `normal` (default): "Ben" has to be one of the first two words, and "ik ben" never counts.
- `relaxed`: also answers when he only *thinks* he heard Ben. Hears almost everything, but in a busy call he'll butt in now and then.

Speaking Dutch? Keep `SPEECH_MODEL=nl`. "Ik **ben** moe" rarely sets him off, but "**Ben** je gek?" will, since that's a question starting with Ben. Talking Ben will gladly answer it.

Want to check how well he understands *your* voice? Record yourself a few times and run `python testing/simulate_call.py clip1.wav clip2.wav` (add `--strictness relaxed` etc. to compare). `LOG_LEVEL=DEBUG` also logs what Ben thinks everyone said.

## .env options

| Name | Default | |
|---|---|---|
| `DISCORD_TOKEN` | | required |
| `SPEECH_MODEL` | `nl` | `nl`, `en`, or a path to a Vosk model folder |
| `DEV_GUILD_ID` | | Test server ID: command changes show up there instantly |
| `READ_CHAT` | `false` | `true`: also answer messages talking to Ben without a ping. Needs **Message Content Intent** on in the developer portal |
| `LOG_LEVEL` | `INFO` | `DEBUG` for more detail |

## Sounds

`assets/sounds/`: `telephone/call/` plays in name order on `/call` (the last file is Ben's greeting, skipped when he comes back after being kicked), one random `telephone/hang_up/` file on hang up, `answers/yes.mp3` + `answers/no.mp3`, and anything in `yapping/`. Drop in more yapping files whenever; with Docker the folder is mounted, so a restart is enough.

The chat text for a sound is its file name (`hohoho.mp3` shows "Hohoho"). Want different text? Put it in square brackets: `sleeping [Zzz...].mp3`.

## How it works

- **Voice receive**: Discord made every call end-to-end encrypted (DAVE) in March 2026. py-cord 2.8.1 can send audio in those calls but not receive it. The fix (#3159) and a keep-alive fix (#3436) are merged but not released, so `requirements.txt` pins the py-cord master commit with both. Swap back to `py-cord[voice]>=2.9` once it's out.
- **Voice hiccups**: py-cord sometimes rebuilds Ben's voice connection on its own (you see his icon flicker). If that gets stuck for about 12 seconds, Ben connects again from scratch. Getting kicked is always checked in the audit log, even when py-cord pulls him back in by itself.
- **Quiet logs**: py-cord prints a lot of tracebacks while it reconnects voice, nearly all harmless. `ben/logs.py` turns those into single lines, or hides them unless `LOG_LEVEL=DEBUG`; Ben's own unexpected errors keep their tracebacks.
- **Not talking over joiners**: after anyone joins Ben's channel (Ben included), he waits a second before he says anything. Their client still has to connect and get the call's encryption keys, and anything said before that gets cut off for them.
- **Hearing "Ben"**: [Vosk](https://alphacephei.com/vosk/) small model with a tiny grammar: "ben", a few greetings, ~40 common short words (ik, je, dan, the, you...) and "unknown". It only has to decide "Ben or not" instead of transcribing everything, which is far more accurate and light. Everyone gets their own recognizer (the old version fed everybody's audio into one, which garbled it).
- **Tested** on ~650 synthetic clips with Dutch accents pushed through Opus like Discord does: the default (`nl`, `normal`) hears 89% of "Ben"s with about 6% false alarms. The old setup heard 62% with 16% false alarms.
- **Memory**: about 200-250 MB in total. The old setup most likely used the big English model (1.8 GB download, gigabytes in RAM), which explains the 2 GB.
