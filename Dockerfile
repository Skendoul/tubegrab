FROM python:3.12-slim

# ffmpeg for merging/converting; curl+unzip to install deno
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg curl unzip ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Deno (yt-dlp uses it as a JS runtime for full YouTube support)
RUN curl -fsSL https://deno.land/install.sh | DENO_INSTALL=/usr/local sh
ENV PATH="/usr/local/bin:${PATH}"

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

ENV HOST=0.0.0.0
ENV NO_BROWSER=1
EXPOSE 5000

CMD ["python", "app.py"]
