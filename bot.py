"""
Discord music bot: stream from YouTube or Bilibili URLs, playlists, or search queries.

download=False means yt-dlp extracts a stream URL and headers on demand,
and FFmpeg streams PCM audio directly into Discord's voice client.
"""

from __future__ import annotations

import asyncio
import os
import re
import shlex
import subprocess
from collections import defaultdict, deque
from dataclasses import dataclass
from pathlib import Path

import discord
import yt_dlp
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")
GUILD_ID = os.getenv("DISCORD_GUILD_ID")
MEDIA_FILE = Path("/app/media/test.mp3")
POT_PROVIDER_URL = os.getenv("BGUTIL_POT_URL", "http://host.docker.internal:4416")

YDL_OPTIONS = {
    "format": "bestaudio/best",
    "quiet": True,
    "no_warnings": True,
    "noplaylist": True,
    "default_search": "ytsearch",
    "source_address": "0.0.0.0",
    "extractor_args": {
        "youtube": {
            "player_client": ["default", "-tv_samsung"],
        },
        "youtubepot-bgutilhttp": {
            "base_url": [POT_PROVIDER_URL],
        },
    },
}

YDL_PLAYLIST_OPTIONS = {
    "quiet": True,
    "no_warnings": True,
    "noplaylist": False,
    "extract_flat": "in_playlist",
    "source_address": "0.0.0.0",
    "extractor_args": {
        "youtube": {
            "player_client": ["default", "-tv_samsung"],
        },
        "youtubepot-bgutilhttp": {
            "base_url": [POT_PROVIDER_URL],
        },
    },
}

MAX_PLAYLIST_TRACKS = 50
MAX_FFMPEG_RETRIES = 3
FFMPEG_RETRY_DELAY = 1.5

PLAYLIST_RE = re.compile(
    r"("
    r"youtube\.com/playlist\?|youtube\.com/watch\?[^\s]*list=|youtu\.be/[^\s]*list=|"
    r"music\.youtube\.com/playlist|"
    r"bilibili\.com/(medialist|list|favlist|watchlater)|"
    r"space\.bilibili\.com"
    r")",
    re.IGNORECASE,
)
BILI_HOST_RE = re.compile(r"(bilibili\.com|b23\.tv)", re.IGNORECASE)
BILI_SEARCH_RE = re.compile(r"^(bili|bilibili|b站)\s*[:：]\s*", re.IGNORECASE)
URL_RE = re.compile(r"^https?://", re.IGNORECASE)

FFMPEG_BASE_BEFORE = "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


class MusicBot(commands.Bot):
    async def setup_hook(self) -> None:
        if GUILD_ID:
            guild = discord.Object(id=int(GUILD_ID))
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
            print(f"Synced {len(synced)} commands to guild {GUILD_ID}: {[c.name for c in synced]}")
        else:
            synced = await self.tree.sync()
            print(f"Synced {len(synced)} global commands: {[c.name for c in synced]}")


intents = discord.Intents.default()
bot = MusicBot(command_prefix="!", intents=intents)


class TrackedFFmpegPCMAudio(discord.FFmpegPCMAudio):
    """FFmpegPCMAudio subclass that tracks elapsed audio time and exit code safely."""

    def __init__(self, source: str, **kwargs) -> None:
        super().__init__(source, **kwargs)
        self.frames_read: int = 0
        self.returncode: int | None = None

    @property
    def elapsed_seconds(self) -> float:
        return self.frames_read * 0.02

    def _capture_returncode(self, *, wait: bool = False) -> None:
        proc = getattr(self, "_process", None)
        if proc is None or self.returncode is not None:
            return
        if wait and hasattr(proc, "wait"):
            try:
                self.returncode = proc.wait(timeout=1.0)
                return
            except subprocess.TimeoutExpired:
                pass
        if hasattr(proc, "poll"):
            code = proc.poll()
            if code is not None:
                self.returncode = code

    def read(self) -> bytes:
        data = super().read()
        if data:
            self.frames_read += 1
            return data
        self._capture_returncode(wait=True)
        return b""

    def cleanup(self) -> None:
        self._capture_returncode(wait=False)
        super().cleanup()


@dataclass
class Track:
    title: str
    page_url: str
    requester: str
    stream_url: str | None = None
    stream_headers: dict[str, str] | None = None
    retries: int = 0
    resume_offset: float = 0.0


queues: dict[int, deque[Track]] = defaultdict(deque)
now_playing: dict[int, Track | None] = {}
loop_mode: dict[int, str] = defaultdict(lambda: "off")
force_skip: dict[int, bool] = defaultdict(bool)
play_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
play_generation: dict[int, int] = defaultdict(int)


async def safe_defer(interaction: discord.Interaction, *, ephemeral: bool = False) -> bool:
    try:
        await interaction.response.defer(ephemeral=ephemeral)
        return True
    except discord.NotFound:
        return False


async def safe_send(
    interaction: discord.Interaction,
    content: str,
    *,
    ephemeral: bool = False,
) -> None:
    try:
        await interaction.response.send_message(content, ephemeral=ephemeral)
    except discord.NotFound:
        pass


def user_voice_channel(interaction: discord.Interaction):
    if interaction.user is None or not isinstance(interaction.user, discord.Member):
        return None
    if interaction.user.voice is None:
        return None
    return interaction.user.voice.channel


def _watch_url(video_id: str, fallback: str) -> str:
    vid = str(video_id)
    if vid.startswith("BV") or vid.startswith("av") or vid.startswith("AV"):
        return f"https://www.bilibili.com/video/{vid}"
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", vid):
        return f"https://www.youtube.com/watch?v={vid}"
    return fallback


def _page_url_from_entry(entry: dict, fallback: str) -> str:
    page = entry.get("webpage_url") or entry.get("original_url") or entry.get("url")
    if page and not str(page).startswith("http"):
        page = _watch_url(page, fallback)
    if (not page or not str(page).startswith("http")) and entry.get("id"):
        page = _watch_url(str(entry["id"]), fallback)
    return page or fallback


def _tracks_from_entries(entries: list, fallback: str) -> list[Track]:
    tracks: list[Track] = []
    for entry in entries:
        if not entry:
            continue
        title = entry.get("title") or "Unknown title"
        if title in ("[Deleted video]", "[Private video]"):
            continue
        tracks.append(
            Track(
                title=title,
                page_url=_page_url_from_entry(entry, fallback),
                requester="",
            )
        )
        if len(tracks) >= MAX_PLAYLIST_TRACKS:
            break
    return tracks


def pick_audio_stream(info: dict) -> tuple[str, dict[str, str]]:
    headers = dict(info.get("http_headers") or {})

    if (
        info.get("url")
        and info.get("protocol") in ("https", "http")
        and info.get("acodec") not in (None, "none")
        and info.get("vcodec") in (None, "none")
    ):
        return info["url"], headers

    formats = [f for f in (info.get("formats") or []) if f and f.get("url")]
    audio = [
        f
        for f in formats
        if f.get("acodec") not in (None, "none") and f.get("vcodec") in (None, "none")
    ]
    if audio:
        audio.sort(
            key=lambda f: (
                f.get("protocol") in ("https", "http"),
                f.get("abr") or f.get("tbr") or 0,
            ),
            reverse=True,
        )
        chosen = audio[0]
        headers.update(chosen.get("http_headers") or {})
        return chosen["url"], headers

    if info.get("url"):
        return info["url"], headers

    if formats:
        formats.sort(
            key=lambda f: (
                f.get("protocol") in ("https", "http"),
                f.get("tbr") or f.get("abr") or 0,
            ),
            reverse=True,
        )
        chosen = formats[0]
        headers.update(chosen.get("http_headers") or {})
        return chosen["url"], headers

    raise RuntimeError("yt-dlp returned no audio URL.")


def extract_tracks(query: str) -> tuple[list[Track], str | None]:
    raw = query.strip()
    if PLAYLIST_RE.search(raw):
        with yt_dlp.YoutubeDL(YDL_PLAYLIST_OPTIONS) as ydl:
            info = ydl.extract_info(raw, download=False)
        if info is None:
            raise RuntimeError("Could not read that playlist.")
        tracks = _tracks_from_entries(list(info.get("entries") or []), raw)
        if not tracks:
            raise RuntimeError("Playlist had no playable videos.")
        return tracks, info.get("title")

    if BILI_SEARCH_RE.match(raw):
        target = "bilisearch1:" + BILI_SEARCH_RE.sub("", raw).strip()
    elif URL_RE.match(raw):
        target = raw
    else:
        target = f"ytsearch1:{raw}"

    opts = dict(YDL_OPTIONS)
    if BILI_HOST_RE.search(target) or target.startswith("bilisearch"):
        opts["noplaylist"] = False

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(target, download=False)
    if info is None:
        raise RuntimeError("No result from yt-dlp.")

    if info.get("entries"):
        entries = [e for e in info["entries"] if e]
        if not entries:
            raise RuntimeError("Search returned no videos.")
        if len(entries) > 1 or target.startswith("bilisearch"):
            tracks = _tracks_from_entries(entries, raw)
            if not tracks:
                raise RuntimeError("No playable videos.")
            title = info.get("title") if len(tracks) > 1 else None
            return tracks, title
        info = entries[0]

    title = info.get("title") or "Unknown title"
    page_url = info.get("webpage_url") or info.get("original_url") or raw
    try:
        stream_url, stream_headers = pick_audio_stream(info)
    except RuntimeError:
        stream_url, stream_headers = None, None

    return [
        Track(
            title=title,
            page_url=page_url,
            requester="",
            stream_url=stream_url,
            stream_headers=stream_headers,
        )
    ], None


def ffmpeg_options(
    page_url: str,
    headers: dict[str, str] | None = None,
    seek_seconds: float = 0.0,
) -> dict[str, str]:
    headers = dict(headers or {})
    referer = next((v for k, v in headers.items() if k.lower() == "referer"), "")
    if BILI_HOST_RE.search(page_url or "") or "bilivideo.com" in referer:
        if not referer:
            headers["Referer"] = "https://www.bilibili.com/"

    ua = BROWSER_UA
    for k in list(headers.keys()):
        if k.lower() == "user-agent":
            ua = headers.pop(k)

    parts = [FFMPEG_BASE_BEFORE]
    if seek_seconds > 1.0:
        parts.extend(["-ss", f"{seek_seconds:.2f}"])
    parts.extend(["-user_agent", shlex.quote(ua)])
    if headers:
        header_blob = "".join(f"{k}: {v}\r\n" for k, v in headers.items())
        parts.extend(["-headers", shlex.quote(header_blob)])
    return {"before_options": " ".join(parts), "options": "-vn"}


def extract_stream_url(page_url: str) -> tuple[str, dict[str, str]]:
    with yt_dlp.YoutubeDL(YDL_OPTIONS) as ydl:
        info = ydl.extract_info(page_url, download=False)
    if info is None:
        raise RuntimeError("Could not extract stream URL.")
    if "entries" in info:
        info = next((e for e in info["entries"] if e), None)
        if info is None:
            raise RuntimeError("Could not extract stream URL.")
    return pick_audio_stream(info)


async def ensure_connected(interaction: discord.Interaction) -> discord.VoiceClient | None:
    channel = user_voice_channel(interaction)
    if channel is None:
        await interaction.followup.send("Join a voice channel first.", ephemeral=True)
        return None

    vc = interaction.guild.voice_client
    if vc is not None:
        if vc.is_connected():
            if vc.channel != channel:
                await vc.move_to(channel)
            return vc
        await vc.disconnect(force=True)
    return await channel.connect(timeout=20.0)


async def start_next(
    guild: discord.Guild,
    *,
    from_after: bool = False,
    expected_gen: int | None = None,
    play_error: Exception | None = None,
    returncode: int | None = None,
    elapsed_seconds: float = 0.0,
) -> None:
    gid = guild.id
    loop = asyncio.get_running_loop()

    async with play_locks[gid]:
        if from_after:
            if expected_gen is not None and play_generation[gid] != expected_gen:
                return

            finished = now_playing.get(gid)
            skipped = force_skip[gid]
            force_skip[gid] = False
            crashed = (not skipped) and (
                play_error is not None or (returncode is not None and returncode != 0)
            )

            if finished and crashed and finished.retries < MAX_FFMPEG_RETRIES:
                finished.retries += 1
                finished.resume_offset = max(0.0, finished.resume_offset + elapsed_seconds)
                finished.stream_url = None
                finished.stream_headers = None
                print(
                    f"FFmpeg exited unexpectedly (code={returncode}, error={play_error}) "
                    f"at {finished.resume_offset:.1f}s for '{finished.title}'. "
                    f"Restarting ({finished.retries}/{MAX_FFMPEG_RETRIES})..."
                )
                queues[gid].appendleft(finished)
                now_playing[gid] = None
                await asyncio.sleep(FFMPEG_RETRY_DELAY)
                if expected_gen is not None and play_generation[gid] != expected_gen:
                    return
            else:
                if finished:
                    if crashed:
                        print(
                            f"FFmpeg failed {MAX_FFMPEG_RETRIES} times for '{finished.title}' "
                            f"(last code={returncode}, error={play_error}); skipping."
                        )
                    finished.stream_url = None
                    finished.stream_headers = None
                    finished.retries = 0
                    finished.resume_offset = 0.0
                    mode = loop_mode[gid]
                    if mode == "one" and not skipped:
                        queues[gid].appendleft(finished)
                    elif mode == "all":
                        queues[gid].append(finished)
                now_playing[gid] = None
        else:
            vc = guild.voice_client
            if (vc and (vc.is_playing() or vc.is_paused())) or now_playing.get(gid) is not None:
                return

        while queues[gid]:
            vc = guild.voice_client
            if vc is None or not vc.is_connected():
                return

            gen = play_generation[gid]
            track = queues[gid].popleft()
            now_playing[gid] = track

            if track.stream_url:
                stream_url = track.stream_url
                headers = track.stream_headers or {}
                track.stream_url = None
                track.stream_headers = None
            else:
                try:
                    stream_url, headers = await asyncio.to_thread(
                        extract_stream_url, track.page_url
                    )
                except Exception as exc:
                    print(f"Failed to extract {track.page_url}: {exc}")
                    now_playing[gid] = None
                    continue

            vc = guild.voice_client
            if play_generation[gid] != gen or vc is None or not vc.is_connected():
                now_playing[gid] = None
                return

            source = TrackedFFmpegPCMAudio(
                stream_url,
                **ffmpeg_options(track.page_url, headers, seek_seconds=track.resume_offset),
            )

            def after_play(
                error: Exception | None,
                guild_id: int = gid,
                track_gen: int = gen,
                audio_source: TrackedFFmpegPCMAudio = source,
            ) -> None:
                if error:
                    print(f"Player error in guild {guild_id}: {error}")
                asyncio.run_coroutine_threadsafe(
                    start_next_by_id(
                        guild_id,
                        track_gen,
                        play_error=error,
                        returncode=audio_source.returncode,
                        elapsed_seconds=audio_source.elapsed_seconds,
                    ),
                    loop,
                )

            try:
                vc.play(source, after=after_play)
                return
            except Exception as exc:
                print(f"Failed to start playback for {track.page_url}: {exc}")
                now_playing[gid] = None


async def start_next_by_id(
    guild_id: int,
    expected_gen: int,
    *,
    play_error: Exception | None = None,
    returncode: int | None = None,
    elapsed_seconds: float = 0.0,
) -> None:
    guild = bot.get_guild(guild_id)
    if guild is None:
        return
    await start_next(
        guild,
        from_after=True,
        expected_gen=expected_gen,
        play_error=play_error,
        returncode=returncode,
        elapsed_seconds=elapsed_seconds,
    )


@bot.event
async def on_ready():
    print(f"Logged in as {bot.user} (id={bot.user.id})")


@bot.tree.command(name="join", description="Join your current voice channel")
@app_commands.guild_only()
async def join(interaction: discord.Interaction):
    channel = user_voice_channel(interaction)
    if channel is None:
        await safe_send(
            interaction, "Join a voice channel first, then run /join.", ephemeral=True
        )
        return

    if not await safe_defer(interaction):
        return

    vc = interaction.guild.voice_client
    try:
        if vc is not None:
            if vc.is_connected():
                if vc.channel != channel:
                    await vc.move_to(channel)
            else:
                await vc.disconnect(force=True)
                await channel.connect(timeout=20.0)
        else:
            await channel.connect(timeout=20.0)
    except Exception as exc:
        await interaction.followup.send(f"Failed to join voice channel: `{exc}`")
        return

    await interaction.followup.send(f"Joined **{channel.name}**.")


@bot.tree.command(name="leave", description="Stop and leave the voice channel")
@app_commands.guild_only()
async def leave(interaction: discord.Interaction):
    vc = interaction.guild.voice_client
    if vc is None or not vc.is_connected():
        await safe_send(interaction, "I am not in a voice channel.", ephemeral=True)
        return

    if not await safe_defer(interaction):
        return

    gid = interaction.guild.id
    play_generation[gid] += 1
    force_skip[gid] = True
    queues[gid].clear()
    now_playing[gid] = None
    await vc.disconnect()
    await interaction.followup.send("Left the voice channel.")


@bot.tree.command(name="playfile", description="Play media/test.mp3 (local file test)")
@app_commands.guild_only()
async def playfile(interaction: discord.Interaction):
    vc = interaction.guild.voice_client
    if vc is None or not vc.is_connected():
        await safe_send(
            interaction, "I am not in a voice channel. Use /join first.", ephemeral=True
        )
        return

    if not MEDIA_FILE.is_file():
        await safe_send(interaction, "No file at `/app/media/test.mp3`.", ephemeral=True)
        return

    gid = interaction.guild.id
    play_generation[gid] += 1
    now_playing[gid] = None
    if vc.is_playing() or vc.is_paused():
        vc.stop()

    source = TrackedFFmpegPCMAudio(str(MEDIA_FILE))
    vc.play(source)
    await safe_send(interaction, f"Playing `{MEDIA_FILE.name}`.")


@bot.tree.command(name="play", description="Play YouTube / Bilibili URL, playlist, or search")
@app_commands.guild_only()
@app_commands.describe(query="Song name, bili:name, or YouTube/Bilibili URL")
async def play(interaction: discord.Interaction, query: str):
    if not await safe_defer(interaction):
        return

    try:
        vc = await ensure_connected(interaction)
    except Exception as exc:
        await interaction.followup.send(f"Could not connect to voice: `{exc}`")
        return
    if vc is None:
        return

    try:
        tracks, playlist_title = await asyncio.to_thread(extract_tracks, query.strip())
    except Exception as exc:
        await interaction.followup.send(f"Could not find that track: `{exc}`")
        return

    gid = interaction.guild.id
    already_busy = bool(
        vc.is_playing() or vc.is_paused() or now_playing.get(gid) or queues[gid]
    )
    requester = interaction.user.display_name
    for idx, track in enumerate(tracks):
        track.requester = requester
        if already_busy or idx > 0:
            track.stream_url = None
            track.stream_headers = None
        queues[gid].append(track)

    if playlist_title:
        extra = ""
        if len(tracks) >= MAX_PLAYLIST_TRACKS:
            extra = f" (queued first {MAX_PLAYLIST_TRACKS})"
        await interaction.followup.send(
            f"Queued **{len(tracks)}** tracks from **{playlist_title}**{extra}."
        )
    elif already_busy:
        position = len(queues[gid])
        await interaction.followup.send(
            f"Queued **{tracks[0].title}** (#{position})\n{tracks[0].page_url}"
        )
    else:
        await interaction.followup.send(f"Playing **{tracks[0].title}**\n{tracks[0].page_url}")

    if not already_busy:
        await start_next(interaction.guild)


@bot.tree.command(name="skip", description="Skip the current song")
@app_commands.guild_only()
async def skip(interaction: discord.Interaction):
    vc = interaction.guild.voice_client
    if vc is None or not (vc.is_playing() or vc.is_paused()):
        await safe_send(interaction, "Nothing is playing.", ephemeral=True)
        return
    force_skip[interaction.guild.id] = True
    vc.stop()
    await safe_send(interaction, "Skipped.")


@bot.tree.command(name="stop", description="Stop playback and clear the queue")
@app_commands.guild_only()
async def stop(interaction: discord.Interaction):
    vc = interaction.guild.voice_client
    gid = interaction.guild.id
    play_generation[gid] += 1
    force_skip[gid] = True
    queues[gid].clear()
    now_playing[gid] = None
    if vc and (vc.is_playing() or vc.is_paused()):
        vc.stop()
    await safe_send(interaction, "Stopped and cleared the queue.")


@bot.tree.command(name="pause", description="Pause playback")
@app_commands.guild_only()
async def pause(interaction: discord.Interaction):
    vc = interaction.guild.voice_client
    if vc is None or not vc.is_playing():
        await safe_send(interaction, "Nothing is playing.", ephemeral=True)
        return
    vc.pause()
    await safe_send(interaction, "Paused.")


@bot.tree.command(name="resume", description="Resume playback")
@app_commands.guild_only()
async def resume(interaction: discord.Interaction):
    vc = interaction.guild.voice_client
    if vc is None or not vc.is_paused():
        await safe_send(interaction, "Nothing is paused.", ephemeral=True)
        return
    vc.resume()
    await safe_send(interaction, "Resumed.")


@bot.tree.command(name="queue", description="Show the upcoming songs")
@app_commands.guild_only()
async def show_queue(interaction: discord.Interaction):
    current = now_playing.get(interaction.guild.id)
    upcoming = list(queues[interaction.guild.id])
    if current is None and not upcoming:
        await safe_send(interaction, "Queue is empty.", ephemeral=True)
        return

    lines = [f"Loop: **{loop_mode[interaction.guild.id]}**"]
    if current:
        lines.append(f"**Now:** {current.title}")
    for i, track in enumerate(upcoming[:10], start=1):
        lines.append(f"`{i}.` {track.title}")
    extra = len(upcoming) - 10
    if extra > 0:
        lines.append(f"...and {extra} more")
    await safe_send(interaction, "\n".join(lines))


@bot.tree.command(name="nowplaying", description="Show the current song")
@app_commands.guild_only()
async def nowplaying_cmd(interaction: discord.Interaction):
    current = now_playing.get(interaction.guild.id)
    if current is None:
        await safe_send(interaction, "Nothing is playing.", ephemeral=True)
        return
    await safe_send(
        interaction,
        f"**{current.title}**\n{current.page_url}\n"
        f"requested by {current.requester} · loop **{loop_mode[interaction.guild.id]}**",
    )


@bot.tree.command(name="loop", description="Repeat one song, the whole queue, or turn looping off")
@app_commands.guild_only()
@app_commands.describe(mode="off = play once, one = repeat this song, all = repeat the queue")
@app_commands.choices(
    mode=[
        app_commands.Choice(name="off (play once)", value="off"),
        app_commands.Choice(name="one (repeat current song)", value="one"),
        app_commands.Choice(name="all (repeat the song list)", value="all"),
    ]
)
async def loop_cmd(interaction: discord.Interaction, mode: app_commands.Choice[str]):
    gid = interaction.guild.id
    loop_mode[gid] = mode.value
    labels = {
        "off": "Loop off. Each song plays once.",
        "one": "Looping the current song.",
        "all": "Looping the whole queue.",
    }
    await safe_send(interaction, labels[mode.value])


if not TOKEN:
    raise SystemExit("DISCORD_TOKEN is missing. Copy .env.example to .env and paste your token.")

bot.run(TOKEN)
