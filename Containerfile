# Multi-stage build (PLAN.md §9). Secrets are passed at runtime, never baked in.
FROM python:3.12-slim AS build
RUN python -m venv /venv
COPY pyproject.toml README.md /src/
COPY src /src/src
RUN /venv/bin/pip install --no-cache-dir /src

FROM python:3.12-slim
# ffmpeg turns the user's own GIFs and videos into animated WebP (PLAN.md §15.2).
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
RUN useradd --create-home --uid 1000 bot && mkdir /data && chown bot:bot /data
COPY --from=build /venv /venv
ENV PATH=/venv/bin:$PATH PYTHONUNBUFFERED=1 DATA_DIR=/data
USER bot
WORKDIR /home/bot
VOLUME /data
CMD ["python", "-m", "anki_bot"]
