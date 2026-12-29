# Delta Chat ↔ Telegram Bridge Bot

A bot that acts as a bridge between Delta Chat groups and Telegram groups. It relays messages sent in mapped Telegram groups to corresponding Delta Chat groups, and vice-versa.

Built using `deltabot-cli-py` and `python-telegram-bot` (`asyncio`).

## Key Features

- **Bidirectional Group Bridging**: Sync messages between Telegram groups and Delta Chat groups.
- **Bidirectional Deletion Sync**: Sync message deletions between both platforms with built-in safety guards. From Delta Chat to Telegram it covers messages written in Delta Chat.
- **Bidirectional Edit Handling**: Edits are synced in-place in both directions. Telegram → Delta Chat edits are processed via the message editing protocol (with delete-and-resend fallback), and Delta Chat → Telegram edits are synced using Telegram's API for editing text and captions.
- **Public Telegram Channels**: Bridge any public channel to a Delta Chat broadcast group.
- **Rich Text & Advanced Formatting Support**: Full conversion of Telegram's rich text formatting (bold `**text**`, italic `*text*`, underline `__text__`, strikethrough `~text~`, spoiler `||text||`, inline code `` `code` ``, code blocks ```` ```lang\ncode\n``` ````, blockquotes `> text`, expandable blockquotes, hyperlinks `[text](url)`, and headers) into native Delta Chat Markdown.
- **Telegram Paid Media & Extended Post Types**: Full support for relaying Telegram Paid Media (posts/photos/videos locked with Telegram Stars), Stories, Giveaways, Polls, Contacts, Invoices, and new Telegram post formats without skipping posts.
- **Stickers in Both Directions**: Telegram stickers arrive in Delta Chat as stickers, not pictures: static stickers as `.webp`, animated (`.tgs`) and video (`.webm`) stickers as moving stickers too, converted to animated WebP (see [Animated stickers](#animated-stickers)). Delta Chat stickers are sent to Telegram as real stickers (PNG/JPG converted to WEBP, static ones scaled so that the longer side is 512 px; converted are PNG, JPEG, GIF and WebP files up to 2 MB, 2048 px a side and 10:1), animated ones too (see [from Delta Chat to Telegram](#from-delta-chat-to-telegram)), followed by a silent reply with the sender's name, because Telegram stickers cannot have a caption. If Telegram rejects the sticker, it is sent as a photo (or, if it is not a picture, as a file).
- **Delta Chat Media**: Voice messages arrive in Telegram as voice messages, `.mp3`/`.m4a` audio as audio, pictures as photos and videos as videos; what Telegram will not take as such is sent as a file. A text too long for a caption (over 1024 characters) follows the file as a reply. An upload Telegram does not answer is not repeated, so that nothing arrives twice; the text is sent. A message whose file has not arrived holds its chat for 10 seconds at most.
- **Telegram RichMessage & Inline Media Support**: Native decoding and relay of posts created with Telegram's Rich Text Editor (featuring inline images, headings, blockquotes, code blocks, lists, and tables interleaved directly inside text, as introduced in Telegram MTProto Layer 229+). Downloads inline media directly via Telethon MTProto without relying on Telegram's web viewer.
- **Public Post Web Recovery & Unsupported Media Handling**: Automatic fallback extraction of public channel posts when Telegram MTProto returns unsupported media objects or rich post containers, preventing cryptic `[MessageMediaUnsupported]` placeholders and ensuring posts without displayable content fall back gracefully to Telegram web links instead of generating empty WebXDC packages.
- **Telegram Rich Post, Video & Album WebXDC Packaging**: Automatically packages long-form Telegram channel posts (with tables, spoilers, blockquotes), video posts, and multi-image albums into standalone, interactive WebXDC applications (`.xdc`). Apps feature offline reading and video playback:
  - **Inline Article Rendering**: Rich Telegram articles (created with Telegram's Rich Text Editor) are rendered as true articles inside the WebXDC app: inline images, figures, and captions appear embedded directly in the article body at the correct position, matching the original Telegram reading experience. All `PageBlock` types are fully supported (paragraphs, photos, collages, slideshows, videos, blockquotes, lists, code blocks, and expandable details — always shown fully expanded).
  - **Unified Gallery Lightbox**: All images in a post (both top gallery and inline article images) participate in a single shared gallery lightbox with previous/next navigation, thumbnail strip, caption, image counter, keyboard arrow keys (←/→/Esc), and touch-swipe gestures.
  - **Embedded Video Playback**: Direct HTML5 `<video controls playsinline preload="metadata">` playback inside the WebXDC app for videos up to 20 MB individually and up to 50 MB total cumulative budget across multiple videos. MP4 streams are stored without CPU-heavy re-encoding for instant packaging and smooth playback across mobile and desktop.
  - **Smart Overflow Handling**: Videos exceeding 20 MB, exceeding the 50 MB package budget, or marked as "Media is too big" by Telegram web embeds are rendered as elegant preview cards with duration badges, poster images, and a prominent «View all videos in Telegram ↗» button linking directly to the Telegram post.
  - **Image, UI & Title Formatting**: Bundles optimized WebP images (max 1280px, matching Telegram's native resolution), channel avatars (128x128 PNG icon extracted directly from local Delta Chat channel cache), dark/light theme (`prefers-color-scheme`), interactive spoilers, table wrapping, lightbox viewer, clear app card titles (`Channel Title #PostID`), and an attribution footer (`Post bridged at ... by Delta Chat Telegram Bridge`) linking to Telegram and source repository. Configurable via `/richmode` (`webxdc`, `split`, `both`, or `off`).
  - **Albums in Bridged Groups**: A photo/video album sent to a bridged Telegram group arrives in Delta Chat as one WebXDC gallery (one notification, one slot in the send queue) instead of one message per item, under `/richmode webxdc` or `both`. Items are collected until 2 seconds pass without a new one; if packaging fails they are relayed one by one, so nothing is lost. Albums of documents or audio stay separate messages.
  - **Author Avatar & Forwarded Messages**: The album gallery uses the sender's Telegram profile photo as its app icon and header avatar (the bot's avatar if the photo is hidden). A forwarded group message shows its original author in the sender name, e.g. `Alice (Fwd: Bob)`; for hidden accounts, chats and channels the name Telegram provides is used.
  - **Persistent Media Group Deduplication**: Media groups and multi-photo albums are tracked persistently in SQLite (`processed_media_groups`) with mapping of all individual album message IDs into `message_map`, preventing duplicates across restarts, delayed arrivals, and edit events.
- **Direct Telegram Post Link Previews & WebXDC Packaging**: Automatically intercepts direct Telegram post links (`https://t.me/{channel}/{post_id}` or `https://t.me/s/{channel}/{post_id}`) sent in Delta Chat groups and 1:1 direct chats. Posts are processed using the native MTProto / WebXDC pipeline according to `/richmode` (plain text for text-only posts, photo with caption for single-image posts, and interactive WebXDC `.xdc` apps for rich posts, multi-photo albums, and videos). Includes persistent SQLite caching (`telegram_post_cache`, 24h TTL) to ensure instantaneous 0ms responses on repeated links and prevent Telegram MTProto FloodWait rate limits.
- **Sticker Pack Link → WebXDC Sticker App**: A Delta Chat message that is *only* a link `t.me/addstickers/<name>` (optionally `https://`, nothing else in the message) is answered with one `.xdc` named after the set title. The userbot fetches the whole set; the app shows a numbered grid, a tap zooms the sticker and a long tap sends it to the chat the app is in: the bot sends it as a real Delta Chat sticker (2.42.0; a webxdc cannot send one itself), shown under the name of the person who tapped. The sticker comes from the bot, so the bot must be a member of that chat; in a group any member can tap, and the bot sends at most 8 stickers a minute into one chat (40 over all chats), because Delta Chat does not tell it who tapped. If the bot does not answer within 10 seconds, the app was forwarded (the bot answers such a tap with an error at once), the bot is not in the chat, or the pack has left the cache, the app falls back to `webxdc.sendToChat` and the user sends the sticker as a picture themselves (`sticker.webp`). The app is in Russian or English by the device language. The message gets a ⏳ reaction, and ☑️ only once the mail server has accepted the app (❌ with the reason if it refuses it); a conversion longer than a minute also shows a status message `⏳ converting (42/100)` that is edited once a minute and removed when done; a failure says why (❌ or ⛔ reaction and a reply). Static stickers are included as they are; animated (`.tgs`) and video (`.webm`) stickers move in the app and are sent as moving stickers (see [Animated stickers](#animated-stickers)). One that cannot be converted is shown as the still preview Telegram stores for it, and the reply says so. The app is at most `MAX_STICKER_PACK_SIZE_MB` (20 MB by default; the smaller of it and `MAX_ATTACHMENT_SIZE_MB`). Over that, the larger animations are reduced in quality, frame rate and size until the pack fits (they keep moving), still images are re-encoded at 256 px, and only then are the last stickers left out; the reply says what was done. A cached app built under another limit is built again. The finished app is cached in `data/cache/stickers/<name>/<set hash>/` (unused entries are deleted after 30 days, at most 1 GB, least recently used first; both limits are applied at the next pack build; `STICKER_PACK_CACHE_DAYS`, `STICKER_PACK_CACHE_MB`; only the newest build of a set is kept; a changed set has a new hash and is rebuilt; a cached pack is checked against Telegram at most every 10 minutes). Limits: 3 requests per contact per 10 minutes, 20 conversions an hour for strangers (the owner and sub-admins are exempt), 2 packs converted at a time, 10 waiting, 3 downloads at a time (shared with the channel relays), 60 Telegram lookups an hour, up to 200 stickers; concurrent requests for the same set share one conversion.
- **Live Name & Avatar Sync**: When a channel or group bridged via the Userbot changes its title or photo (or removes the photo), the Delta Chat chat is renamed / its avatar is updated right away. Other Telegram service events (pins, video chats, etc.) are not relayed.
- **Channel Sync Command (`/channelssync`)**: Force-refresh names and avatars of all bridged channels from Telegram (supports both Bot API and Userbot).
- **Historical Context**: Automatically pre-fills newly bridged channels with the last 3 historical posts.
- **Userbot Mode**: Bridge channels without needing administrator permissions.

- **Watchdog & Polling Timeout Optimization**: Automatic detection and recovery from both Userbot and Telegram Bot API polling connection hangs. Configured tuned `get_updates_request` HTTP timeouts (`read_timeout=60s`, `connect_timeout=30s`) and log filters to suppress transient `httpcore.ConnectTimeout` errors during polling restarts and graceful shutdowns.
- **Userbot and Bot API in the Same Group**: The userbot only handles channels it bridges itself; messages of groups bridged through the Bot API are left to the bot, even when the userbot is a member and sees them first.
- **Traceable Group Messages**: Every message from a bridged Telegram group gets one log line when it arrives (`Bot API: Received group msg …` with its type and whether it is forwarded) and one saying it was relayed or why it was skipped (duplicate, sent by a bot, rate limit, bot command, content filter, sending failed). Message types the bridge cannot show (e.g. a story without text) arrive as a short `[Unsupported Telegram message: …]` note instead of being dropped. A watchdog warns when a group message is still being processed after 2 minutes or when Telegram updates are waiting while nothing gets processed, and `/status` shows these counts.
- **Automatic Bridge Cleanup & Reconciliation Worker**: Automatic startup and daily background cleanup worker to detect and remove orphaned database records, purge empty duplicate bridges (`0 👤`) for the same Telegram chat, delete dead fallback ghost groups from Delta Chat, and reconcile broadcast channels.
- **Multiple Relays**: Link several mail relays to one account (`/addtransport`). The Delta Chat core picks the relay for sending, newest first, and moves to the next one when a relay is unreachable.
- **Relay Overview**: `/transports` shows which relay the Delta Chat core actually sends through (since core 2.61 that is the relay that last worked, not `configured_addr`), the core's send queue, and per relay the incoming connection status, when the last message arrived and mailbox storage usage.
- **Rate Limiting & Safety**: Global outgoing limit of 50 Delta Chat messages per minute, paced evenly (one every 1.2 s, bursts of at most 5) to stay under the chatmail relay limit (60/min, burst 10). Messages from bridged groups are sent first; broadcast channel posts wait in a second queue behind them. Channel posts are also only handed to Delta Chat core while it has fewer than 8 of the bridge's messages still waiting to go out, so command replies and group messages are never stuck behind a long channel backlog in the core's send queue and bulk-deletion protection with admin notifications. The owner is notified about the send limit only when a real backlog builds up (30+ posts waiting), at most every 15 minutes, with an estimate of how long sending will take.
- **Self-Healing Userbot**: Every 3 minutes all channels are checked for posts that never arrived live and those are fetched. Posts already waiting in the send queue are not fetched again. If missed posts keep turning up in several channels while no live post arrives for 15 minutes, Telegram's live update stream is considered stalled and the userbot restarts itself (the owner is notified). The check loop itself is supervised and restarted if it dies or hangs.
- **Automatic Updates**: Self-updating via a simple script and cron job.
- **Admin-Only Management**: Securely bridge channels and groups with restricted access.

## Animated stickers

Delta Chat (Android 9+, iOS, Desktop) plays an **animated WebP** sent as a sticker, and the core delivers it byte for byte. It does not animate `.tgs` (only some clients such as ArcaneChat do), shows `.webm` as a video, and APNG stands still on Android. So the bridge converts animated and video stickers, both relayed ones and those in [sticker packs](#key-features), to animated WebP of **at most 250 KB**:

- `.tgs` (gzipped Lottie) is rendered with [rlottie](https://github.com/laggykiller/rlottie-python) (`rlottie-python`, LGPL-2.1; rlottie itself is MIT).
- `.webm` (VP9 with an alpha plane) is decoded with the ffmpeg binary of `imageio-ffmpeg` (GPL-3, run as a separate program) using the `libvpx-vp9` decoder, which keeps the transparency.
- Pillow encodes the WebP. The quality ladder starts at 384 px, 24 frames/s and goes down (size and frame rate) until the file fits; a typical complex sticker ends around 256-320 px at 15-20 frames/s.

The files come from strangers and the decoders are large C and C++ libraries, so a flaw in one of them is assumed:

- The conversion runs in its own process (`sticker_worker.py`) that **confines itself** before it reads the file: with Linux **Landlock** it may read the Python installation and system libraries and write its own work directory, nothing else (not the database, the Telegram session, the core's accounts or `/proc` of the bot); a **seccomp** filter takes away sockets of every kind, io_uring, ptrace, the bot's memory, signals, priority and scheduling, truncate and chmod, and holds it in a process group that is killed when the conversion is over. It gets none of the bot's environment, 512 MB of memory, 18 s of CPU, 20 s of wall clock and a low CPU priority. The parent takes from it only a plain WebP file.
- The Docker image builds **rlottie from Samsung/rlottie** at a pinned commit (`build_rlottie.sh`): the library inside the `rlottie-python` wheel (August 2025) lacks the upstream fixes of 2026. It is built without threads and without the picture loader.
- A `.tgs` is inflated to 4 MB at most, rlottie gets the JSON that was checked (not the file), and a Lottie that refers to image files is refused. ffmpeg may only use its Matroska reader and VP9 decoder.

**Where the kernel cannot confine it** (no Landlock: older than Linux 5.13, or switched off; no seccomp), nothing is converted and the log says so once: stickers go out as they are. **Outside the Docker image** (a venv, the Home Assistant add-on) the library of the wheel is used unless `sh build_rlottie.sh` was run (needs git, cmake and g++); the log warns, and the confinement applies all the same. Development on macOS runs the converter unconfined.

At most 2 conversions run at once for the whole bot, one per sticker however many chats ask. Results are cached in `data/cache/sticker-anim/` (30 days unused, 200 MB at most), a sticker that cannot be converted is not tried again for a day, a timeout or a fault of the machine for 10 minutes. A relayed sticker goes ahead of pack stickers. Its message waits **5 seconds at most**, and not at all while other messages of the same chat are waiting behind it (or for a minute after that chat ran out of patience): then it goes out as before (`.tgs` as a sticker, `.webm` as a video) and the conversion fills the cache for the next time. A converted sticker sent from Delta Chat back to Telegram goes there as the original `.tgs` or `.webm`. `STICKER_ANIMATION=0` switches the conversion off. The image grows by about 130 MB (most of it ffmpeg).

### From Delta Chat to Telegram

A sticker that came from Telegram goes back as its original `.tgs` or `.webm`. Any other **animated WebP** sent as a sticker becomes a Telegram **video sticker**: `.webm`, VP9 with transparency, no audio, one side exactly 512 px, 30 frames/s, at most 3 seconds and 250 KB. An animation longer than 3 seconds plays up to twice as fast; what still does not fit (beyond 6 seconds of the original) is cut off. Pillow decodes it and the ffmpeg binary encodes it, inside the same confined process, queue, limits and cache as above (keyed by the SHA-256 of the file).

Taken are files of at most **2 MB**, 1024 px a side, 300 frames, 10 seconds, and 100 million pixels over all frames; this is read from the chunk headers before anything is decoded. A file over that, one that cannot be converted, one not ready in time or one Telegram refuses is sent as a photo (its first frame). Animated PNG and GIF stickers are sent as a still sticker.

So that one member of a group cannot keep the converter busy, these conversions get **one of its two places** (the other stays for Telegram stickers and sticker packs), at most 4 are running or waiting, one per Delta Chat chat, and a chat may start **6 new ones in 10 minutes**. None is started for a chat that has other messages waiting or that just ran out of patience. Such a sticker goes as a photo; nothing is remembered against it, and it is converted when it is sent again later.

## Prerequisites

- **Python 3.9+** (for local/venv setup)
- **Telegram Bot token** (create a new bot and obtain one from [@BotFather](https://t.me/BotFather))
- Optional: a **Delta Chat account** for the bot. Without one the bot creates its own chatmail account at first start; to choose it yourself, use an email account or one of the [public chatmail relays](https://chatmail.at/relays).

## Installation

1. **Clone or navigate** to this directory:

   ```bash
   cd deltachat_telegram_bridge
   ```

2. **Create a virtual environment and install dependencies**:

   ```bash
   python3 -m venv venv
   source venv/bin/activate
   pip install --require-hashes -r requirements.txt
   ```

## Setup and Running (Local / venv)

1. **Configure Email and Admin (Optional)**
   Skip the account step and the bot creates its account by itself at first `serve`: the Delta Chat core (2.62+) picks the fastest chatmail relay from its built-in list and later adds further relays in the background.

   To choose the account yourself, initialize it with your email and password, or with `DCACCOUNT:server.tld` for an account on a specific chatmail relay:

   ```bash
   venv/bin/python bot.py init dc YOUR_DELTA_CHAT_EMAIL YOUR_EMAIL_PASSWORD
   venv/bin/python bot.py init dc DCACCOUNT:server.tld
   ```

   Set the admin address on the server, or skip this and later send `/initadmin` to the bot in a private chat: the first sender becomes the admin, bound to their address and cryptographic fingerprint.

   ```bash
   venv/bin/python bot.py init admin_dc admin@yourdomain.com
   ```

   *The account configuration is saved locally, by default in your OS config directory under `tgbridge` (e.g. on linux it is located at `~/.config/tgbridge`, on macOS it is located at `~/Library/Application\ Support/tgbridge` etc).*

2. **Initialize the Telegram Token**
   Configure your bot's Telegram API token. You can pass it as an argument or enter it interactively to keep it out of your command history:

   ```bash
   venv/bin/python bot.py init tg
   ```

   *This saves the token locally in the `bridge.db` database.*

3. **Start the bridge bot**
   Once initialized, run the `serve` command to start the relay:

   ```bash
   venv/bin/python bot.py serve
   ```

## Setup with Docker Compose (Recommended)

> [!IMPORTANT]
> **Since 2.40.0 the bot does not run as root.** The container starts `entrypoint.sh` as root only to give `./data` to an unprivileged user (uid 10001) on the first start, and then drops every privilege. The root file system is read-only, all capabilities are dropped, and `./data` is owner-only (mode 700, files 600). On the host `./data` therefore belongs to uid 10001 afterwards (a one-time `chown`, done by the entrypoint). To run a command in a running container use `docker compose exec -u app bridge ...`; `docker compose run --rm bridge ...` already runs as the unprivileged user. Files made as root by a plain `exec` are handed back at the next start.
>
> **Breaking Change (June 2026):**
> All configuration and runtime data are centralized under a single `./data` directory on the host to make backups simpler and cleaner.
>
> If you are migrating from an older installation:
> 1. Stop the bot: `docker compose down`
> 2. Create the `./data` directory: `mkdir -p data`
> 3. Move your existing data to the new structure:
>    ```bash
>    mv bridge.db data/bridge.db
>    mv userbot_session.session data/userbot_session.session
>    # If you had account configuration in ~/.config/tgbridge:
>    mv ~/.config/tgbridge data/tgbridge
>    ```
> 4. Pull the latest code and start the bot: `./update.sh` (or `docker compose up -d --build`).

Instead of using a local virtual environment, you can run the bot using Docker Compose:

1. Save the Telegram token, and optionally choose the Delta Chat account and admin, using `docker compose run`:

   ```bash
   docker compose run --rm bridge python bot.py init tg
   # Optional: without an account the bot creates its own chatmail account at first start
   docker compose run --rm bridge python bot.py init dc me@example.com MyPassword
   docker compose run --rm bridge python bot.py init dc DCACCOUNT:server.tld
   # Optional: set the admin on the server, or skip it and send /initadmin to the bot in a private chat
   docker compose run --rm bridge python bot.py init admin_dc admin@yourdomain.com
   ```

2. Start the bridge:

   ```bash
   docker compose up -d
   ```

3. **To update the bot manually** after pulling new code:

   ```bash
   docker compose up -d --build
   ```

   *Your configuration and message history will be preserved since they are stored in the mounted `./data` directory.*


## Configuration (Environment Variables)

The bot supports customizing message retention and attachment size limits via environment variables. If you are using Docker Compose, you can define these in the `.env` file in the same directory as `docker-compose.yml`:

| Environment Variable | Description | Default Value |
|----------------------|-------------|---------------|
| `DELETE_DEVICE_AFTER` | Local message retention duration (in seconds). Delta Chat core automatically deletes messages older than this. | `604800` (7 days) |
| `MAX_ATTACHMENT_SIZE_MB` | Maximum size of attachments to download and relay (in megabytes). Files larger than this will be skipped. | `50` |
| `MAX_STICKER_PACK_SIZE_MB` | Largest sticker pack app (`t.me/addstickers`), in megabytes. Relays accept messages of different sizes (25 to 100 MB) and a larger one is never delivered. The smaller of this and `MAX_ATTACHMENT_SIZE_MB` counts. | `20` |
| `TG_CONCURRENT_UPDATES` | How many Telegram updates are handled at the same time (1-256). Messages of one chat are still handled in order; a slow download in one chat no longer holds up the other chats and the commands. | `16` |
| `PREVIEW_DAILY_MB` | Megabytes of files that link previews requested by strangers may deliver per day. The owner and sub-admins are exempt. Worst case on disk: this value times `DELETE_DEVICE_AFTER` in days (default 1 GB x 7 = about 7 GB) plus the 200 MB preview cache; the limit is exact (checked just before each send). | `1024` |
| `STICKER_ANIMATION` | Convert animated and video stickers to moving Delta Chat stickers ([Animated stickers](#animated-stickers)); `0` sends them as they are. | `1` |
| `STICKER_PACK_DAILY_MB` | Megabytes of sticker packs that strangers may be sent per day, counted apart from `PREVIEW_DAILY_MB`. The owner and sub-admins are exempt. | `500` |
| `STICKER_PACK_CACHE_DAYS` | Days a built sticker pack app is kept after its last use (1-3650); applied at the next pack build. When it has left the cache, apps already sent can only send its stickers as pictures. | `30` |
| `STICKER_PACK_CACHE_MB` | Most the cache of sticker pack apps may take on disk, in megabytes (at least 100); the least recently used go first. The pack just built is always kept. | `1024` |
| `DISPLAY_NAME`, `STATUS_TEXT` | Name and status text of the Delta Chat bot account, set at start (empty = the name saved by `init dc`, else "TG Bridge" for the name; the status text is left alone). | *(empty)* |

Every setting must also be listed in the `environment` section of `docker-compose.yml`, otherwise it never reaches the container (`tests/test_deploy_files.py` checks this). `.env.example` shows all of them.

### Setting Environment Variables

Create or edit the `.env` file in the project root:

```env
# Retain messages on device for 3 days (259200 seconds)
DELETE_DEVICE_AFTER=259200

# Set maximum attachment size limit to 20 MB
MAX_ATTACHMENT_SIZE_MB=20
```

Apply the changes by restarting the container:

```bash
docker compose down
docker compose up -d
```

*Note: The local message retention duration (`DELETE_DEVICE_AFTER`) is applied to all active Delta Chat accounts on startup.*

*Attachments over 64 KB are not downloaded automatically (`download_limit`). In bridged groups the bridge downloads a large attachment itself and relays the message to Telegram once the file is there (a few seconds later than its text arrived); if the download fails or takes over 2 minutes, the text goes with a note `📎 [attachment could not be downloaded]`. In groups that are not bridged (where the bot only expands Telegram links) large photos and videos are no longer downloaded: about 97 MB a day on the main instance.*


## Automatic Updates

The repository includes an `update.sh` script that deploys the newest release: the highest `vX.Y.Z` tag, from GitHub or, when GitHub is unreachable, from the Forgejo mirror. If it differs from the checked-out commit, the script switches to it, rebuilds the Docker container (`--build`) and cleans up old images; `-f` rebuilds the container without changes. Commits on `master` that are not released yet are not deployed.

Options in `.env.local` (next to `update.sh`):

- `VERIFY_TAGS=1` deploys only a release whose signature checks out (`git verify-tag`, or `git verify-commit` for a branch). **Recommended:** without it, anyone who can push a `vX.Y.Z` tag to GitHub (or to the mirror, while GitHub is unreachable) gets code run on the server within 15 minutes. Sign release tags with `git tag -s`. With an SSH signing key set `ALLOWED_SIGNERS=/path/to/allowed_signers` as well (the file lists the keys that may sign releases, `git help gitformat-signature`); GPG-signed tags are checked against the deploy user's keyring. The same check applies to whichever remote the tag came from.
- `UPDATE_REF=v2.30.0` stays on that release (to roll back; remove it to follow new releases again).
- `UPDATE_REF=master` follows the branch instead of releases.
- `MONITOR_URL=https://...` pings a healthcheck on start, success and failure.

### Releasing

Merge into `master`, then tag the merge commit: `git tag -a vX.Y.Z -m "..." <commit> && git push origin vX.Y.Z`. The tag must match `VERSION` in `dc_commands.py`. Pushing it publishes the GitHub release with that version's `CHANGELOG.md` section and notifies ntfy and the Home Assistant add-on repository.

### Setting up a Cron Job

To have the bot automatically check for updates every 15 minutes, you can set up a cron job:

1. Open your crontab:

   ```bash
   crontab -e
   ```

2. Add the following line (replace `/path/to/` with the actual absolute path to the project directory):

   ```cron
   */15 * * * * /path/to/deltachat_telegram_bridge/update.sh >> /path/to/deltachat_telegram_bridge/update.log 2>&1
   ```

> [!TIP]
> You can find the absolute path by running `realpath update.sh` inside the directory.

1. **Maintenance and Cleanup**:

   To stop the bot and remove containers:

   ```bash
   docker compose down
   ```

   To remove old, unused images (reclaim disk space):

   ```bash
   docker image prune -f
   ```

   To view logs in real-time:

   ```bash
   docker compose logs -f
   ```

## Usage: Bridging Groups

The bot needs to be added to the Telegram group. When you bridge from Telegram, the bot automatically creates the corresponding Delta Chat group.

> **Note:** By default, management commands (`/bridge`, `/unbridge`, `/id`) are restricted to **group admins**. However, if you configure a global admin using `init admin_dc` or `init admin_tg`, **only** the configured bot owner (and designated sub-admins) will be able to manage the bot. The bot's help message will indicate its current state as **Mode: Private (bot owner only)** or **Mode: Public (group admins only)**.
>
> **Important:** You must disable **Group Privacy** for your Telegram bot via @BotFather → Bot Settings → Group Privacy → Turn off. Otherwise the bot cannot read normal group messages. After changing this, re-add the bot to the group.

### From Telegram (recommended)

1. **Add your Telegram bot** to the target Telegram group.
2. **Send `/bridge`** in the group (admin only). The bot will automatically create a Delta Chat group with the same name and avatar, link them, and reply with an invite link to join the DC group.
3. **To remove the bridge**, send `/unbridge` in the Telegram group.

### From Delta Chat (advanced)

1. Get the Telegram Group ID by sending `/id` in the TG group.
2. Add your Delta Chat bot to the target Delta Chat group.
3. Send `/bridge -100123456789` in the DC group (owner only in private mode). Anyone but the owner has to add the Telegram bot to the Telegram group first.
4. To remove the bridge, send `/unbridge` in the DC group.

*Note: Group mappings are saved locally in the `bridge.db` SQLite file (or `data/bridge.db` when using Docker).*

> **Reactions:** For reaction bridging (TG → DC) to work, the bot must be an **administrator** in the Telegram group. No special permissions are needed — just the admin role. When a basic group is promoted, Telegram may migrate it to a supergroup (changing the chat ID). The bot detects this automatically and updates its stored mappings.

## Security Notes

- The `bridge.db` (or `data/bridge.db` when using Docker) file contains your **Telegram bot token** in plaintext. Protect it with appropriate file permissions (e.g. `chmod 600 data/bridge.db`).

- Management commands (`/bridge`, `/unbridge`, `/id`) are restricted to group admins or bot owner (see below). The full permission matrix is in [PERMISSIONS.md](PERMISSIONS.md).
- When an owner key (fingerprint) is configured, the owner is recognised by the key alone; the e-mail address is not compared as a fallback.
- Direct `t.me` link previews read only channels and supergroups through the userbot: at most 5 per sender per minute, 30 an hour and 300 a day in total (cache hits are free), at most 100 username lookups a day, a daily byte budget for strangers' previews (`PREVIEW_DAILY_MB`), at most 20 images and 3 videos fetched per post, and the preview cache on disk is capped at 200 MB (oldest files first).
- Delta Chat commands: at most 6 a minute per sender (more are dropped without an answer; the owner and sub-admins are exempt), all replies to others share a budget of 20 a minute, and every reply goes through the same send limiter as relayed messages without ever blocking the Delta Chat event thread. `/channels` is built once per 10 minutes and shared.
- Notices to the owner that outsiders can trigger (the bot made admin of a channel, bulk deletion blocked) are limited to one per channel per hour and 6 an hour per kind; an outsider can use that limit up for an hour, and the owner then misses those notices until it resets.
- A full userbot queue (500 events for one chat) drops new events; dropped new posts are fetched again by reconciliation, dropped edit and delete events are not recovered.
- Files: the process runs with `umask 077`; at start the Telegram session, the databases and the core's account directory are set to owner-only (`DATA_DIR`, set by the compose file). Dependencies are pinned with hashes (`requirements.txt`, generated from `requirements.in`).
- Messages are rate-limited to **30 messages per minute per chat**, at most 20 of them from one sender, to prevent flooding. A message that is not relayed gets a ⛔ reaction (Delta Chat) or a short reply (Telegram), not more than once a minute per sender.\n- Edits and reactions from Delta Chat reach Telegram at most once per message every 5 s and 20 per chat a minute; the rest is sent later with the latest state.
- **Global outgoing limit**: The bot enforces a global limit of **50 messages per minute** (one every 1.2 s, burst of 5; the relay allows 60) across all Delta Chat interactions to stay within chatmail server limits.
- **Deletion Safety Guard**: To prevent accidental data loss, the bot limits automatic deletion sync to **10 messages per 60 seconds**. Bulk deletions are blocked and reported to the admin. Note: technical deletions (like replacing an old message during an edit fallback) are exempt from this limit.
- Sender names are HTML-escaped before being sent to Telegram to prevent injection.
- Bot messages from both sides are filtered out to prevent echo loops.

## Logging and Admin Control

- **Set Global Admin (Telegram)**: Configures a Telegram user ID to receive bot error logs via direct message (similar errors are sent at most once per hour, with a count of suppressed repeats). (You can find your Telegram ID by sending `/start` to the bot in a private message).
  **Important Note:** Setting `admin_tg` locks the Telegram management commands so that *only* this user can manage the bot (the help text will dynamically change to **Mode: Private (bot owner only)**).
  
  ```bash
  docker compose exec -u app bridge python bot.py init admin_tg YOUR_TELEGRAM_ID
  ```

- **Set Global Admin (Delta Chat)**: Configures a Delta Chat email to receive bot error logs via direct message (similar errors are sent at most once per hour, with a count of suppressed repeats).
  **Important Note:** Setting `admin_dc` locks the `/bridge` and `/unbridge` commands so that *only* this user can use them (the help text will dynamically change to **Mode: Private (bot owner only)**).
  
  ```bash
  docker compose exec -u app bridge python bot.py init admin_dc admin@example.com
  ```

- **Add Backup Relay (Transport)**: Link multiple mail servers. Relay selection and failover are handled by the Delta Chat core (2.61+): it sends via the newest relay first and falls back to the next one if a relay is unreachable. The former `/setprimary` and `/resilient` commands are deprecated and only reply with this explanation.
  
  ```bash
  docker compose stop bridge
  docker compose run --rm bridge python bot.py init transport backup@example.com "PASSWORD"
  docker compose up -d
  ```

## Other Commands

Since the bot depends on `deltabot-cli-py`, you have access to a variety of other management commands. These commands do **not** require the `--telegram-token` argument.

If you are using **Docker**, run these commands using `docker compose exec -u app bridge python bot.py ...` (if the bot is running) or `docker compose run --rm bridge python bot.py ...` (if stopped).
If you are running **locally**, use `venv/bin/python bot.py ...`.

Here are the commands (shown for Docker, assuming the container is running):

- **Get Invite Link (QR Code data)**: Print the bot's invitation link so you can add it to Delta Chat groups.
  
  ```bash
  docker compose exec -u app bridge python bot.py link
  ```

- **List accounts**: View the IDs and addresses of configured Delta Chat accounts.
  
  ```bash
  docker compose exec -u app bridge python bot.py list
  ```

- **Config**: View or set configuration options for the bot account.
  
  ```bash
  docker compose exec -u app bridge python bot.py config
  ```

- **Remove account**: Remove a specific Delta Chat account if you accidentally created multiple. Replace `ID` with the account number (e.g. `2`).
  
  ```bash
  docker compose exec -u app bridge python bot.py --account ID remove
  ```

- **Admin**: Generates a setup QR code to join an Admin control group where you can manage the bot remotely.
  
  ```bash
  docker compose exec -u app bridge python bot.py admin
  ```

*For more details on management commands, see the [deltabot-cli-py repository](https://github.com/deltachat-bot/deltabot-cli-py).*

## Sub-Admins (Private Mode)

In private mode (`admin_tg` is set), the bot owner can designate **sub-admins** who can independently manage their own bridges and channels.

Sub-admins can:

- Use `/bridge` and `/unbridge` in Telegram groups
- Use `/channeladd` and `/channelremove` for channels
- View their own bridges via `/stats` and `/channels`

Sub-admins **cannot** see or manage resources created by the owner or other sub-admins.

| Command | Description |
|---------|-------------|
| `/adminadd <user_id or @username>` | Add a sub-admin (owner only, private chat); an @username is resolved through the userbot |
| `/adminremove <user_id or @username>` | Remove a sub-admin (owner only, private chat) |
| `/admins` | List all sub-admins (owner only, private chat) |

### Delta Chat sub-admins

A person can also be a sub-admin in **Delta Chat**, identified by their key fingerprint (no e-mail fallback). They can `/bridge <tg_group_id>` their own DC group (Telegram groups only, and not one that already has a bridge: only the owner may add a second DC group to it), `/unbridge` bridges **they created**, add channels with `/channeladd`, remove only channels **they added** with `/channelremove`, and see only their own bridges and channels in `/stats` and `/channels` (private chat). They get no other admin commands. `/subadmins` lists them as `name …last-8-of-key (latest address)`.

| Command | Description |
|---------|-------------|
| `/subadminadd <email>` | Add a DC sub-admin (owner only, private chat). The person must message the bot first so the bot knows their key. |
| contact card + caption `/subadminadd` | Same, but the key comes from the card, so the person does not have to write first |
| `/subadminremove <email or key tail>` | Remove a DC sub-admin; their existing bridges stay |
| `/subadmins` | List DC sub-admins |

## Channel Bridging (TG Channel → DC Broadcast)

The bot can bridge **Telegram channels** and **groups** to **Delta Chat broadcast channels** (one-way, read-only).

> **Note:** By default, the bot requires being an **administrator** in a Telegram channel to receive posts. If you cannot make the bot an admin, or you want to bridge a regular group in "stealth" read-only mode, you can enable **Userbot Mode**.

### Setup

1. **Add the bot** as an admin to the Telegram channel you want to bridge.  
   *Alternatively, if you cannot add the bot as admin, configure [Userbot Mode](#userbot-mode-bridging-without-admin-permissions) and use `/userbotjoin` first.*
2. **In a private chat** with the bot, use `/channeladd @channel_username` or `/channeladd -1001234567890` (numeric ID) to create the bridge.

   - *Tip:* When you add the bot as an administrator to a channel, it will automatically send a private message to the configured `admin_tg` with the channel's numeric ID and a ready-to-use bridging command.
   - *Tip:* If the bot is not an admin but Userbot is configured and has joined the channel, `/channeladd` will automatically fall back to Userbot mode.

3. The bot will create a DC broadcast channel (with the same name and avatar) and return an **invite link** for subscribing.

### Commands (private chat, admin/sub-admin)

| Command | Description |
|---------|-------------|
| `/channeladd <target>` | Create a bridge for a TG channel, group, or Bot (bot as admin, or Userbot) |
| `/channelremove <target>` | Remove a channel bridge (alias: `/channeldelete`) |
| `/channels` | List bridged channels (as admin, private chat) |
| `/channel N` | Get invite link for channel by its internal number |
| `/channelqr N` | Get QR code image for channel by its internal number |
| `/botsend <target> <text>` | Send command or message to a bridged TG bot (e.g. `/botsend @weather_bot /today`) |
| `/filters` | List active message filters (owner only) |
| `/filteradd <phrase>` | Add a keyword or phrase filter (e.g. `/filteradd #реклама`) |
| `/filterdel <target>` | Remove a filter by number or phrase (alias: `/filterremove`) |
| `/filterbot <name, e-mail or fingerprint>` | Stop relaying a bot's Delta Chat messages to Telegram (or send its contact card with this caption) |
| `/filterbotdel <target>` | Relay a filtered bot again (name, e-mail or the end of its fingerprint) |
| `/userbotjoin <link>` | Join a channel/group via Userbot (no admin needed) |
| `/groups` | List technical account's groups for easy bridging |
| `/cleanup` | Clean up stale, duplicate & orphaned bridges (owner only) |
| `/catchup` | Catch up missed channel posts on demand (optional `@channel`) (admin only) |
| `/initadmin` | Claim bot ownership in private chat (binds email & cryptographic fingerprint) |
| `/transports` | Show mail relays: the one used for sending, send queue, incoming status, last received, storage |
| `/addtransport <addr>` | Add a backup mail relay (private 1:1 chat only, chatmail URI or addr password) |
| `/rmtransport <addr>` | Remove a mail relay |
| `/richmode [mode]` | Configure rich post relay mode (`webxdc`, `split`, `both`, `off`) |
| `/status` | Show connection status and the Delta Chat send load: queue, core outbox, hourly/daily/weekly load against the send limit, busiest chats and a capacity verdict (admin only) |
| `/donate` | Support bot development ❤️ |

## Message & Post Content Filters

The bot includes unified keyword and phrase filtering for all bridged channels and group chats. When an incoming Telegram post, edit, or group message contains any filtered word or phrase (case-insensitive substring match), it is skipped and not relayed to Delta Chat. An album (several images in one post) is judged by the captions of all its images, so a filtered post is dropped completely.

- Filter commands are **owner-only** in both Telegram and Delta Chat.
- `/filters` — Show all active filters with their numbered IDs.
- `/filteradd <word or phrase>` — Add a filter (e.g. `/filteradd #реклама` or `/filteradd erid=`).
- `/filterdel <number or phrase>` — Remove a filter by its ID number from `/filters` or by exact text (alias `/filterremove`).
- `/filterbot <name, e-mail or fingerprint>` — Do not relay the Delta Chat messages of a bot (for example a link-preview bot whose cards Telegram already shows itself) to Telegram. Or send the bot's contact card with the caption `/filterbot`. The bot is recognised by its **key fingerprint**, which is looked up and saved, so a change of name or address does not matter. A name or e-mail must belong to a contact the bridge account knows (it shares a group with the bot); a fingerprint always works. `/filters` lists the filtered bots next to the word filters. Delta Chat only, owner only.
- `/filterbotdel <name, e-mail or fingerprint end>` — Relay that bot again.

## Delta Chat User Commands

Any Delta Chat user (not just admins) can use these commands in a private chat with the bot or in a group:

- `/channels` — List all available **public** Telegram channels (shows TG and DC stats).
- `/channelN` — Get the text invite link for channel #N (e.g., `/channel5`).
- `/channelNqr` — Get the QR code invite for channel #N.
- `/donate` — Support bot development ❤️

#### Management (Admin only)

- `/initadmin` — Claim bot ownership in private chat (binds email & cryptographic fingerprint).
- `/channeladd @username` — Bridge a new channel (admin email check).
- `/channelremove N` — Remove bridge for channel #N (alias `/channeldelete`).
- `/filters` — List active message filters.
- `/filteradd <phrase>` — Add a keyword/phrase filter.
- `/filterdel <id or phrase>` — Remove a message filter.
- `/catchup [@channel]` — Catch up missed posts for a channel or all channels. The report lists how many posts were queued per channel, channels whose history could not be fetched (retried automatically), and how long sending the backlog will take.
- `/userbotjoin <link>` — Join channel via Userbot (invite link support).
- `/channelNqr` — Get the QR code image for channel #N (for easy sharing/onboarding).
- `/cleanup` — Clean up stale, duplicate & orphaned bridges.
- `/stats` — Show bridge statistics for the current chat.
- `/status` — Show connection status and the Delta Chat send load (admin only). The **Group messages** line counts messages from bridged Telegram groups since the bot started: received, relayed, skipped (with the most common reasons), and ⚠️ problems (not relayed, stuck over 2 minutes, update queue blocked). The **Send load** section shows what is waiting right now, how many bridge messages the core has not sent yet, sends this hour / last 24h / last 7 days as a share of the send limit (50/min = 3000/h), how long posts waited at the limit, the largest backlog, and the busiest chats. Hourly statistics are kept for 30 days. The verdict at the end (🟢 / 🟡 / 🔴) is based on normal busy hours (the top 10% of hours, so a single catchup does not count) and on daily time spent at the limit: 🔴 means it is time to move channels to a second bot account. A second transport on the same account does not add capacity, because the core sends through one relay at a time.
- `/transports` — Show mail relays in the order the core tries them for sending. The first one is the relay the core currently sends through: it keeps using the relay that last worked and only moves to the next one when it cannot connect, so this can differ from the account's main address. Also shows the core's send queue (messages waiting and their retries; a message fails after 6 retries), and per relay the incoming connection status, when the last message arrived, mailbox storage usage and when it was added. The data comes from the core's connectivity report and a read-only look at the account database.
- `/addtransport <addr>` — Add backup mail relay (private 1:1 chat only).
- `/rmtransport <addr>` — Remove mail relay.
- `/richmode [mode]` — Configure rich post / album relay mode (`webxdc` for interactive WebXDC apps, `split` for separate follow-up images, `both` for WebXDC + extra images, or `off` for legacy fallback).
- `/help` — Show Delta Chat bot help.

#### Target-Specific Commands in Group Chats

In group chats where multiple bots are present, you can address this bot specifically to prevent other bots from responding. Append the `@tg` or `@tgbridge` suffix to any command, for example:
- `/help@tg` or `/help@tgbridge`
- `/stats@tg` or `/stats@tgbridge`

A plain `/help` sent in a group chat is answered in a private 1:1 chat with the sender, so several bots don't flood the group with help texts. Use `/help@tg` to show the help in the group itself.

## Userbot Mode (Bridging without Admin permissions)

If you want to bridge channels where you cannot add the bot as an administrator, you can configure **Userbot Mode**. This allows the bot daemon to act as a regular Telegram client using your personal account.

### 1. Obtain API Credentials

1. Go to [my.telegram.org](https://my.telegram.org) and log in.
2. Go to **API development tools**.
3. Create a new application (e.g., "DC-TG-Bridge").
4. Copy your **App api_id** and **App api_hash**.

### 2. Configure Credentials

Run these commands inside your environment (or via `docker compose exec -u app bridge python bot.py ...`):

```bash
python bot.py init api_id YOUR_API_ID
python bot.py init api_hash YOUR_API_HASH
```

### 3. Initialize Interactive Login

This step requires entering your phone number and the SMS/Telegram validation code. If using Docker, you must run it interactively:

```bash
docker compose exec -u app bridge python bot.py init userbot
```

> [!TIP]
> If Telegram sends a login code to your technical account itself, the bot will automatically capture it and forward it to you via Delta Chat and Telegram.

### 4. Security Risks
>
> [!CAUTION]
> Using your personal account for Userbot Mode comes with risks:
>
> - **Session Security:** A file named `userbot_session.session` will be created. This file is essentially a "master key" to your Telegram account. **Never share it.** Ensure your server has strict file permissions.
> - **Account Activity:** The bot will join channels on your behalf to read posts.
> - **API Limits:** While safe for moderate use, intensive API operations can theoretically lead to temporary rate limits or account flags from Telegram's anti-spam systems. It is recommended to use a dedicated "feeder" account if you plan to bridge a very large number of channels.

### 5. Bridge the Channel

Once the Userbot is configured and has joined the channel (via `/userbotjoin`):

1. In a private chat with the bot, use `/channeladd @channel_username` or `/channeladd -1001234567890`.
2. The bot will automatically use the Userbot to resolve the channel and relay messages — no admin rights needed.

> **Note:** `/channeladd` always tries the Bot API first. If the bot is not an admin and the Bot API fails, it falls back to the Userbot transparently. You don't need to specify which mode to use.

---

## Double Bridge Protection

If a channel is bridged via both the core bot (as admin) and Userbot Mode, the bridge will automatically deduplicate messages, ensuring Delta Chat users receive only one copy of each post.

## Development and Testing

The repository contains a unit test suite covering database operations, rate limits, and helper logic. Since native Delta Chat C-libraries and account setups are mocked, the tests can be run locally in any standard Python environment.

To run tests locally:
```bash
python -m unittest discover -s tests -p "test_*.py" -v
```

Tests are also executed automatically via GitHub Actions on every push to the `master` branch.

## License

MIT, see [LICENSE](LICENSE).

## Changelog

See [CHANGELOG.md](CHANGELOG.md) for a detailed history of changes.
