FROM python:3.11-slim

WORKDIR /app

# The bot runs as an unprivileged user. entrypoint.sh starts as root only to fix the owner of the
# mounted ./data (older releases ran as root), then drops to this user.
RUN useradd --uid 10001 --user-group --create-home --home-dir /home/app --shell /usr/sbin/nologin app && \
    mkdir -p /app/data && chown app:app /app/data

# Dependencies are hash-locked: a changed or tampered package fails the build
COPY requirements.txt .
RUN pip install --no-cache-dir --require-hashes -r requirements.txt
COPY . .
RUN chmod 755 /app/entrypoint.sh

ENV HOME=/home/app
ENV PYTHONDONTWRITEBYTECODE=1
VOLUME /app/data

ENTRYPOINT ["/app/entrypoint.sh"]
# Run the unbuffered Python process
CMD ["python", "-u", "bot.py", "serve"]
