# rlottie (renders .tgs stickers) from a pinned upstream commit: see build_rlottie.sh. Only the built
# library goes into the image below, no compiler.
FROM python:3.11-slim@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34 AS rlottie
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates cmake g++ git make && \
    rm -rf /var/lib/apt/lists/*
COPY build_rlottie.sh /tmp/
RUN sh /tmp/build_rlottie.sh /out

# Pinned by digest (the multi-arch index of python:3.11-slim, 2026-11-30). To update, pull the new
# index digest with `docker buildx imagetools inspect python:3.11-slim`, build and test first.
FROM python:3.11-slim@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34

WORKDIR /app

# The bot runs as an unprivileged user. entrypoint.sh starts as root only to fix the owner of the
# mounted ./data (older releases ran as root), then drops to this user.
RUN useradd --uid 10001 --user-group --create-home --home-dir /home/app --shell /usr/sbin/nologin app && \
    mkdir -p /app/data && chown app:app /app/data

# Dependencies are hash-locked: a changed or tampered package fails the build. The build tools for
# the source-only packages (pyaes, pypng) are hash-locked too and used without build isolation, so
# nothing is fetched at build time without a hash.
COPY build-requirements.txt requirements.txt ./
RUN pip install --no-cache-dir --require-hashes -r build-requirements.txt && \
    pip install --no-cache-dir --require-hashes --no-build-isolation -r requirements.txt
# the library of the wheel and its copies give way to the one built above
RUN rm -f /usr/local/lib/python3.11/site-packages/rlottie_python/librlottie.so*
COPY --from=rlottie /out/ /usr/local/lib/python3.11/site-packages/rlottie_python/
COPY . .
RUN chmod 755 /app/entrypoint.sh

ENV HOME=/home/app
ENV PYTHONDONTWRITEBYTECODE=1
VOLUME /app/data

ENTRYPOINT ["/app/entrypoint.sh"]
# Run the unbuffered Python process
CMD ["python", "-u", "bot.py", "serve"]
