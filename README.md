# Discord music bot (Docker)

Stage 1: local `test.mp3`.  
Stage 3: YouTube URL or song-name search, streamed through FFmpeg (not downloaded first).

Self-hosted for a private server. YouTube's terms restrict unauthorised download/redistribution; this project is a learning / personal setup, not a public music service.

## Run

```bash
cp .env.example .env
# set DISCORD_TOKEN=...

docker compose up --build
```

Rebuild is required after this update (`--build`) because the image now includes yt-dlp and Deno.

## Commands

| Command | What it does |
|---|---|
| `/join` | Join your voice channel |
| `/leave` | Stop, clear queue, disconnect |
| `/playfile` | Play `media/test.mp3` (sanity check) |
| `/play never gonna give you up` | Search YouTube and stream the first result |
| `/play https://www.youtube.com/watch?v=...` | Stream that URL |
| `/skip` `/pause` `/resume` `/stop` | Playback controls |
| `/queue` `/nowplaying` | Queue status |

First `/play` often takes 2–5 seconds (search + extract). That is normal. 20+ seconds means it is downloading again — it should not.

## If /play fails

```bash
docker compose exec bot yt-dlp --version
docker compose exec bot deno --version
docker compose exec bot yt-dlp -f bestaudio --no-download "ytsearch1:never gonna give you up"
```

403 or empty formats: yt-dlp/YouTube changed; update the image with `docker compose build --no-cache && docker compose up`.
