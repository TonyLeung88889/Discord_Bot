FROM python:3.12-slim-bookworm

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ffmpeg \
        ca-certificates \
        curl \
        unzip \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir bgutil-ytdlp-pot-provider
# Deno: JavaScript runtime yt-dlp uses to solve YouTube player challenges.
# Without it, YouTube extraction often returns 403 or no audio URL.
RUN set -eux; \
    arch="$(uname -m)"; \
    case "$arch" in \
      x86_64) deno_arch="x86_64-unknown-linux-gnu" ;; \
      aarch64) deno_arch="aarch64-unknown-linux-gnu" ;; \
      *) echo "Unsupported arch: $arch" >&2; exit 1 ;; \
    esac; \
    curl -fsSL "https://github.com/denoland/deno/releases/latest/download/deno-${deno_arch}.zip" -o /tmp/deno.zip; \
    unzip /tmp/deno.zip -d /usr/local/bin; \
    chmod +x /usr/local/bin/deno; \
    rm /tmp/deno.zip; \
    deno --version

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY bot.py .

CMD ["python", "-u", "bot.py"]
