# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [2.45.0] - 2026-12-29

### Added
- **Animated WebP stickers from Delta Chat move in Telegram**: they become video stickers (`.webm`, VP9 with alpha, no audio, one side 512 px, 30 frames/s, at most 3 s and 250 KB). Longer than 3 s: played up to twice as fast, then cut (so up to 6 s are kept whole). A sticker that came from Telegram still goes back as its original `.tgs`/`.webm`. Taken are files up to 2 MB, 1024 px a side, 300 frames, 10 s and 100 million pixels over all frames, checked from the chunk headers before decoding; anything else, a failed or slow conversion and a refusal by Telegram go as a photo. `STICKER_ANIMATION=0` switches this off too. These conversions use one of the converter's two places, at most 4 wait, one per Delta Chat chat, 6 new ones per chat in 10 minutes, none for a chat that is busy.

### Fixed
- **The type of a Delta Chat message was never read** (`viewtype` instead of the snapshot's `view_type`), so stickers went to Telegram as photos. The same mistake (`isInfo`, `hasHtml`, `viewType`) in the edit of a Telegram message is fixed.
- A text too long for a media caption (over 1024 characters) no longer costs the file: it goes without a caption and the text follows as a reply.
- Failure markers of the sticker converter are removed by the cache sweep (after a day, at most 2000), which now also runs after a failed conversion.

### Changed
What follows from reading the type, Delta Chat → Telegram:
- A sticker is a real Telegram sticker followed by a silent reply with the sender's name: two messages in Telegram, and reactions and deletion apply to both. A static sticker is scaled so that its longer side is 512 px. Converted are PNG, JPEG, GIF and WebP files up to 2 MB, 2048 px a side and 10:1; others go as a photo or file.
- A voice message is a voice message (was a file). Audio in `.mp3`/`.m4a` is sent as audio (was a file); other audio stays a file.
- A picture or video is sent as a photo or video whatever its file name ends with (`.bmp`, `.webm` ... were files).
- What Telegram refuses as photo, video, voice or audio is sent as a file, at once (before, such a message ended up as text only).
- An upload is tried again only if it never left (no connection). One without an answer may have arrived: no second copy of the file is sent, in any form, only the text.
- A media message whose file is not there yet holds its chat for 10 s at most; a download that is over (failed, or done without a file) is not waited for.

Telegram → Delta Chat:
- An edit of a message whose copy in Delta Chat is an info message, has HTML or is a call replaces the copy instead of asking for an edit.

### Load
- What runs how often: nothing new on a timer, no database or config read. Per sticker sent from Delta Chat: reading the file (≤ 2 MB), its header and two SHA-256 in worker threads (0.7 ms CPU for a 1.9 MB file). The message waits 5 s at most for a conversion.
  - A static sticker that is not already 512 px is decoded inside the bot, in a worker thread, 2 at once: PNG, JPEG, GIF or WebP, ≤ 2 MB, ≤ 2048 px a side, ≤ 10:1, checked before decoding. The worst within that: 0.14 s and 116 MB (Apple M4 Max, outside the container).
  - An animated WebP that is not in the cache is one converter process, one per file however often it is sent; a failure is cached too (a day; 10 minutes for a timeout). For all of Delta Chat: 1 at a time (of the converter's 2 places), 4 running or waiting. Per Delta Chat chat: 1 at a time, 6 new ones in 10 minutes, none while others of its messages wait or within a minute after it ran out of patience. At most one core is busy with them.
- Measured in the release image, confined, `--cpus 2 --memory 2g`, no network, on an Apple M4 Max (arm64; **not** measured on the production x86 host). Inputs are generated, the heavy ones noise near the bounds:

  | input | wall | CPU | peak memory (cgroup) | result |
  |---|---|---|---|---|
  | 512x512, 30 frames, 2 s, 74 KB | 0.3 s | 0.3 s | 204 MB | 24 KB |
  | 1024x1024, 95 frames, 9.5 s, 1.6 MB | 4.8 s | 4.9 s | 241 MB | 247 KB |
  | 512x512, 90 frames, 3 s, 1.9 MB | 4.2 s | 4.3 s | 276 MB | 194 KB |
  | 576x576, 300 frames, 9.9 s, 1.9 MB | 2.0 s | 2.0 s | 274 MB | 228 KB |
  | over the bounds | no converter | | | photo, as before |

  The heaviest of these are close to the 5 s a message waits; on a slower machine such a sticker goes as a photo the first time and as a sticker from then on.

## [2.44.2] - 2026-12-23

### Changed
- Deletion sync from Delta Chat to Telegram covers messages written in Delta Chat. The bot's copy of a Telegram message that disappears in Delta Chat stays in Telegram. Messages relayed before this update count as written in Telegram. New column `message_map.from_dc`, added at the first start.
- A channel is matched to its bridge by the numeric ID; the @username is used only for a row that has no ID yet. The stored @username follows the channel (rename, removal). A channel that was deleted and created anew under the same name has to be added again.
- `/bridge` in Delta Chat by a sub-admin, or by a group creator when the bot has no owner, takes Telegram groups only, and the bot has to be in the group already; it asks Telegram what the ID is first. The owner is not limited.
- One sender can use 20 of a chat's 30 relayed messages a minute. A message that is not relayed gets a ⛔ reaction in Delta Chat or a short reply in Telegram (once a minute per sender, at most 3 per chat).
- Edits and reactions going to Telegram: once per message every 5 s, 20 calls per chat a minute. What comes earlier is sent later, with the latest state (a restart, or more than 500 messages waiting, loses what is held).
- Sender names before Delta Chat messages in Telegram are one line of at most 64 characters; a name set on the message itself is shown as `~Name`.
- Telegram login codes go to a Delta Chat admin only when the admin's key is bound (`/initadmin` or `set_admin.py --fingerprint`).
- `/botsend <channel number>` addresses the bridged chat by its numeric ID.
- A live Telegram event with a user ID no longer matches a channel whose ID has the same digits.

### Load
- What runs how often: nothing new on a timer. A held edit or reaction is one entry in the existing timeout thread (at most 500 waiting); while the chat has no room, its wake-up costs no core request and no query. Channel posts: one database read per channel after a start, then one per new @username. Channel statistics (hourly per channel) read the channel row once more. `/bridge` by a non-owner: one `getChat`.
- Before → after (Apple M4 Max, 200 channels, 10,000 mappings; **not** measured on the production host):

  | | database calls | core RPCs | Telegram calls | CPU |
  |---|---|---|---|---|
  | 100 edits of one message | 600 → 11 | 201 → 4 | 100 → 1 now, 1 later | 8 → 1 ms |
  | 100 reaction events on one message | 500 → 9 | 201 → 5 | 100 → 1 now, 1 later | 7 → 1 ms |
  | deletion of a 10-item Telegram album | 31 → 2 | 71 → 1 | 10 → 0 | 1 → 0 ms |
  | 200 posts of one channel | 802 → 803 | | 200 sends | 47 → 33 ms |
  | 30,000 rate limit checks | 0 → 0 | | | 22 → 28 ms |

## [2.44.1] - 2026-12-23

### Changed
- Link previews check what a link resolved to before reading a post through the userbot.
- The link preview cache is emptied once, at the first start after the update; posts are fetched again when asked for.

### Load
- The first start: one `DELETE` statement and one pass over the preview cache directory (at most 200 MB of files). Later starts: one config read. With 2,000 cached entries: 106 ms CPU and 3 database calls on the first start, 1 call on later ones (Apple M4 Max; not measured on the production host). Per preview: no new request, query or config read, only a comparison of names already fetched.

## [2.44.0] - 2026-12-23

### Added
- `STICKER_PACK_CACHE_DAYS` and `STICKER_PACK_CACHE_MB`: how long a built sticker pack app is kept after its last use, and how much disk the cache of packs may take.

### Changed
- The sticker pack cache now keeps unused packs for **30 days** (was 3) and up to **1 GB** (was 300 MB). A pack that had left the cache could no longer send a real sticker from the apps already in chats, because a rebuild is a new build. The data directory may therefore grow by about 700 MB more than before. The per-sticker converted cache is unchanged.

### Fixed
- Older builds of an updated set are removed when the new one is stored; they could never be served again but took room in the cache.
- The cache sweep removes `.work-*` directories older than an hour (left by a restart) and the directory of a set whose last build is gone, and an entry that vanishes mid-sweep no longer ends the sweep.

## [2.43.0] - 2026-12-23

### Added
- **Animated and video stickers move in Delta Chat.** `.tgs` (Lottie) and `.webm` (VP9) stickers, both relayed ones (bridged groups, channel posts, userbot) and those of a sticker pack app, are converted to animated WebP of at most 250 KB and sent with viewtype Sticker; before, `.tgs` went out as it is (only some clients animate it), `.webm` as a video, and packs held a still preview. A sticker that cannot be converted goes out as before. Checked on a real chatmail relay with core 2.71.0: WebP, GIF and APNG sent as Sticker all arrive as Sticker, byte for byte (core does not recode that viewtype); WebP is chosen because it is the smallest and Android does not animate APNG.
- `sticker_worker.py` (converter, one process per sticker) and `sticker_anim.py` (2 slots for the whole bot, relayed stickers first, one conversion per sticker id, cache in `data/cache/sticker-anim/`: 30 days, 200 MB; a sticker that cannot be converted is not tried again for a day, a timeout or a fault of the machine for 10 minutes).
- `STICKER_PACK_DAILY_MB` (default 500): sticker packs sent to strangers have a daily budget of their own and no longer use up `PREVIEW_DAILY_MB`.
- A converted sticker sent from Delta Chat back to Telegram goes there as the original `.tgs` or `.webm` (kept beside the cache, found by the SHA-256 of the WebP).

### Security
- The converter is **confined** before it reads anything: Landlock (read the Python installation and system libraries, write its own work directory, nothing else; no TCP, and no signals on kernels with ABI 6) and a seccomp filter (no sockets of any kind, no io_uring, ptrace, process memory, signals to others or changes of their limits, priority, scheduler, CPU set or I/O class, no truncate or chmod, no leaving its process group, which the parent kills when the conversion is over). Where either is missing nothing is converted. Also: 512 MB of memory, 18 s CPU, 20 s wall clock, `nice`, no environment of the bot; the parent accepts only a plain WebP file from it (no link to the database can be planted).
- The image builds **rlottie from Samsung/rlottie** `ea06d2f29b` (`build_rlottie.sh`), in place of the library of the `rlottie-python` wheel, which lacks the upstream fixes of 2026 (heap and stack overflows, self-referencing compositions, nesting limits). One upstream limit is raised: the content budget of `34465a9` (15000) silently left parts of 144 of 322 real Telegram animations undrawn; with 4000000 the 322 render as with the old library (compared frames: 320 byte for byte, 2 differ by one colour byte in one frame). An upstream bug is fixed in the build: an outline of more than 32767 points left the render waiting for itself until the timeout (a 270 byte sticker with a dash of 0.01). No render threads and no picture loader. **The Home Assistant add-on still uses the library of the wheel** until its Dockerfile runs `build_rlottie.sh`.
- rlottie gets the JSON that was checked, re-serialised: a repeated key could smuggle an image past the check. A `.tgs` is inflated to 4 MB at most; ffmpeg may only use its Matroska reader and VP9 decoder.
- Dependencies, hash-locked: `rlottie-python==1.3.8` (LGPL-2.1; rlottie is MIT) and `imageio-ffmpeg==0.8.2` (an ffmpeg 9.0 binary, GPL-3, run as a separate program; libvpx 1.17.0). Image: 258 MB -> 385 MB unpacked (+127 MB, mostly ffmpeg). The Dockerfile gets a build stage for rlottie.
- `STICKER_ANIMATION=0` switches the conversion off.
- `MAX_STICKER_PACK_SIZE_MB` (default 20): the size limit of a sticker pack app, separate from `MAX_ATTACHMENT_SIZE_MB` (other attachments are not affected; the smaller of the two counts). Relays accept messages of very different sizes and a larger one is never delivered.

### Changed
- `APP_FORMAT` 5: cached sticker packs are rebuilt on the next request. A cached app is also rebuilt when the pack limit it was built under differs from the current one, so an app built under a larger limit is never served.
- A sticker pack counts as sent (☑️) only when the core reports the message delivered; if the mail server refuses it the reaction is ❌ with the reason, and after 10 minutes without an answer the sender is told. The message state is read with growing pauses, about 45 reads at the very most per pack sent.
- A relayed sticker waits 5 s at most for its conversion, and not at all while other messages of its chat wait behind it (or for a minute after that chat ran out of patience): one chat's stickers cannot fill the Telegram update pool and stop the other chats. A relayed sticker that a pack already has queued moves up.
- Over the limit, only the animations larger than their share of it are re-encoded (lower quality, frame rate and size, still moving, timing kept), so that all of them fit; before, a pack over the attachment limit lost its animation to a 256 px still or lost stickers. Stickers are left out only when that is not enough. The reply says how many were reduced.

### Load
- What runs how often: one converter process per animated or video sticker that is not in the cache (a relayed message or a pack entry), at most 2 at a time for the whole bot, one conversion per sticker id however many ask; a cache hit is one file lookup and copy. No timer, no database or config read in the path; the cache is swept at most every 10 minutes, after a conversion. A test with 150 stickers and 600 requests makes 150 conversions, never more than 2 at once; a 150-sticker pack costs 150 downloads, 150 conversions and no preview download, a rebuilt one none of either.
- Measured in the release image with `--cpus 2 --memory 2g`, no network, on an Apple M4 Max (arm64; **not** measured on the production x86 host), stickers from real Telegram animations (tdesktop, Telegram-iOS), 120 per pack:

  | | wall | CPU of converters | peak converter RSS | result |
  |---|---|---|---|---|
  | one `.tgs` (median / largest file) | 0.5 / 0.5 s | 0.5 / 0.5 s | 73 MB | 218 / 248 KB |
  | one `.webm` (median / largest file) | 0.6 / 0.6 s | 0.6 / 0.7 s | 91 MB | 236 / 249 KB |
  | pack of 120 `.tgs` | 28 s | 54.5 s | 80 MB | 24.7 MB, p50 215 KB, max 248 KB, no still previews |
  | pack of 120 `.webm` | 36 s | 69.1 s | 91 MB | 24.9 MB, p50 210 KB, max 249 KB, no still previews |
  | the same pack again, stickers cached | 0.0 s | 0 s | | |

  Before (previews only, `STICKER_ANIMATION=0`): 0.1 s and no converter for the pack of 120, nothing for a relayed sticker. The event loop's worst lag during conversion was 22 ms. Measured again with the confinement, the built rlottie and the 512 MB limit: the same output sizes, no sticker failed, peak converter RSS 94 MB.
- At the default pack limit of 20 MB (same setup, 120 stickers): the 120 `.tgs` pack is 18.4 MB with all 120 stickers, 98 of them reduced (p50 153 KB, max 179 KB; mostly 256-384 px at 12-15 frames/s, 7 at the lowest 192 px / 10), 47 s wall and 92 s of converter CPU (without a limit: 24.7 MB, 28 s, 55 s). The 120 `.webm` pack: 18.5 MB, all 120, 96 reduced, 53 s, 103 s.

## [2.42.4] - 2026-12-19

### Changed
- **Delta Chat Core 2.71.0**: `deltachat-rpc-server` is pinned to 2.71.0 (was 2.66.0); `requirements.in` and the hash-locked `requirements.txt` (recompiled with the documented `uv pip compile` command; only this package changed). 2.42.3 already made the bot work without `Contact.is_key_contact`, which 2.71 removes; the bridge reads none of the other removed fields (`show_padlock`, `is_encrypted`, `ChatType.Mailinglist`). Core 2.71 migrates old address-only contacts and unencrypted chats; back up the account directory before the first start on the new core (a rollback of the binary works at DB level, renamed chats stay renamed).
- Checked on the real 2.71.0 wheel (hash-locked install, Python 3.12): all 626 unit tests pass, and `deltachat-rpc-server` starts, reports `v2.71.0` and creates an account over JSON-RPC.
- Not changed: the Home Assistant add-on in its own repository still has its own core pin.

### Load
- None: a dependency pin; no code change.

## [2.42.3] - 2026-12-18

### Fixed
- **Compatibility with chatmail core 2.71, still on the 2.66 pin.** Core 2.71 removes `Contact.is_key_contact` (also `Message.show_padlock`, `is_encrypted` of the chat info, `ChatType.Mailinglist`). The bot read `is_key_contact` with the default `False`, so on 2.71 every contact would be skipped: `/subadminadd` by name or address, the fingerprint lookup of an address and of a contact card, and the admin contact choice would all find nobody (the admin notice then falls back to `lookup_contact_id_by_addr`, without the fingerprint preference). The default is now `True`: core 2.71 only has key contacts (address-only contacts are hidden and rejected), and on 2.66 the key is still present, so an address-only contact (`False`) is skipped as before. The bridge reads none of the other removed fields (checked with grep).

### Tests
- `tests/test_core_271_compat.py`: contacts as real `deltachat2` `AttrDict`s built from core-shaped JSON, with and without `isKeyContact` (True, False, absent), through the four lookups. The absent-key tests fail on 2.42.2.

### Load
- None: the default of a dict read in existing lookups; no timer, no new call.

## [2.42.2] - 2026-12-08

### Fixed
- **Every tap on a sticker app was rejected with "msg N is not a webxdc message".** The bot read the type of the app message as `msg.viewtype`. A message snapshot from core has no such field: core sends `viewType`, and deltachat2's `Message` (an `AttrDict`) snake-cases the keys to `view_type`; `viewtype` is only the name of the input field of `MsgData`. The lookup fell back to `None`, so the check failed for a real, freshly sent app (seen on de2: msgs 465082 and 465087, 2.42.1). Now `msg.view_type` is compared with `MessageViewtype.WEBXDC`. The rest of the tap path was re-read against the real types (`from_id` of the bot is `SpecialContactId.SELF` = 1, `msg.file` is the path in the account's blob dir, `pack.json` is read from that zip, the sticker goes out as `MsgData(viewtype=STICKER, override_sender_name=...)`, the ack is a `send_webxdc_status_update`).

### Tests
- Why the tests missed it: the fake RPC answered with `SimpleNamespace(viewtype="Webxdc", ...)`, a name the real object does not have, so the handler and the fake agreed with each other and nothing else. `tests/test_sticker_tap.py` now returns a real `deltachat2.types.Message` built from core-shaped JSON (`viewType`, `fromId`, `chatId`) and has a test that pins the field name.
- `tests/e2e_sticker_tap.py`: an end-to-end check against a real core and a real chatmail relay (two throwaway accounts, securejoin, the real sticker app, the bridge's real handler). Skipped unless `TGB_E2E_RELAY` is set; not part of the normal run. See the file header.

### Load
- None: one attribute name changed in a per-tap path; no timer, no loop.

## [2.42.1] - 2026-12-07

### Fixed
- **A long tap in a forwarded sticker app waited 20 s on "Sending…" and then fell back to a picture.** The owner's tap in a chat where the app was not the bot's own message (a forwarded copy) was dropped silently: 2.42.0 returned without a reply or a log line when the app message was not sent by the bot, so the app waited for its whole timeout. The security rule is unchanged (the bot still serves only an app it sent itself), but a request from a sticker app of this bot's format that the bot did not send is now answered at once with `{k:'err', r:'foreign'}` (once per request id), and the app, including apps already sent, falls back to `sendToChat` in about a second. An app that is not a sticker app (no `pack.json`) still gets no answer. The tap is the only thing in the update the bot reads; it now also opens `pack.json` of a foreign copy (4 KB at most) before refusing.
- The wait for the bot is 10 s instead of 20 s (`ACK_TIMEOUT_MS`), the last resort for a bot that is offline or not in the chat. `APP_FORMAT` 4: a cached pack is rebuilt on its next request so that the new app carries the shorter wait; apps already sent keep 20 s (they still get the fast error above).

### Added
- INFO log lines for every step of the tap path, ids only (no names, files or paths): `Webxdc update event: msg M serial S` (also for ignored or rate-limited events), `Sticker tap: msg M serial S request R sticker #N`, the rejection reason (`not a webxdc message`, `not a sticker app`, `request already handled`, `not sent by the bot ... answering err/foreign`, `rate limit`, the pack error), `sticker <pack>#N sent to chat C`, `ack sent on msg M`; a failed answer is a WARNING. Updates that are not sticker requests (the bot's own acks) are logged at DEBUG only.
- Tests: the foreign copy is answered but never served and only once; non-sticker foreign apps stay silent; each step is logged without the tapper's name; the core event fields (`msgId`, `statusUpdateSerial`) reach the handler as `msg_id`, `status_update_serial`; the app does not take the echo of its own request for an answer.

### Load
- One extra `send_webxdc_status_update` per foreign-copy tap, bounded by the same event limit (120 a minute) and the request-id LRU. One log line per update event at INFO (at most 120 a minute, the existing limit). No timer, no loop.

## [2.42.0] - 2026-12-07

### Changed
- **A long tap on a sticker in the sticker app now makes the bot send a real Sticker message.** A webxdc cannot send one itself: Delta Chat desktop always asks core for a plain file, core turns an image file into an Image, and only the Sticker viewtype (the `Chat-Content: sticker` header) makes the other side show a sticker (`sendToChat` can only name a file and its bytes). So the app now sends the bot a status update `{k:'sticker', id, i, n}` (`webxdc.sendUpdate`, no info message) and shows "Sending…"; the bot answers with an update `{k:'ack', id}` (the app says "Sent") or `{k:'err', id}`. The sticker comes from the bot, in the same chat, under the tapper's name (`override_sender_name`, because a sticker has no caption). If no answer arrives within `ACK_TIMEOUT_MS` (20 s: chatmail delivery is normally 1-5 s a hop, and there are two hops plus the bot's send slot) or the answer is an error, the app falls back to the 2.41.1 `sendToChat`, which sends a picture the user sends themselves, with a toast saying so. That is also what happens when the bot is not in the chat the app was forwarded to. A client without `sendUpdate` goes straight to `sendToChat`. Tap to zoom is unchanged.
- The bot trusts nothing in the update but a request id, an index and a display name. It acts only when the app message was sent by the bot itself in that chat and is a sticker app (the app carries a `pack.json` naming its cache entry and build id); the stickers are read from the cached `.xdc`, so a pack evicted from the cache or rebuilt since the app was sent answers an error and the app falls back. The index must be an integer inside the pack; a request id is acted on once (a bounded LRU of 1024 ids); the sticker is sent with `send_msg` and viewtype Sticker (the deprecated `send_sticker` is not used).
- Limits: at most 8 stickers a minute into one chat and 40 a minute over all chats, then `{k:'err'}` and the app offers the picture. **Delta Chat does not tell the bot who sent a status update, so there is no per-sender limit and no check of who is tapping:** in a group any member can tap, and the per-chat cap is what bounds a burst. For the same reason the name on the sticker is the one the tapper's client reports (`webxdc.selfName`, cleaned of control and bidirectional characters, cut to 64); a member could claim another member's name. If the request has no name the sticker shows the bot's own name.
- `APP_FORMAT` 3: apps cached by 2.41.x have no `pack.json` and are rebuilt on the next request. Apps already sent keep working through `sendToChat` (they never ask the bot, and the bot ignores updates from apps without `pack.json`).

### Load (what runs how often)
- Per tap: one status update in, one `get_webxdc_status_updates` and one `get_message` RPC, one zip read of one member, one `send_msg` and one ack update out, each in a worker thread; no loop over stickers or members, no database or config read. Nothing is stored per request but the 1024-entry request-id LRU and the rate counters.
- Every status update of every app in the account reaches the handler (including the bot's own acks): one counter check, at most 120 a minute examined (`TAP_EVENTS_PER_MIN`), the rest dropped before any RPC. No new timer.
- Each tap adds two status updates (request and answer) to the app message's history on every member's device; they are small and only grow with taps.

## [2.41.1] - 2026-12-07

### Added
- The sticker app has a footer like the post apps: "Stickers bridged at 2026-12-07 12:37 GMT by Delta Chat Telegram Bridge" (build time, UTC, to the minute; the project name is a link, opened the same way as in the post apps).

### Fixed
- **The sticker app could not send a sticker ("This app cannot send to a chat").** The generated `index.html` did not load `webxdc.js`, so the Delta Chat client never injected `window.webxdc` and the long tap always took the "cannot send" branch. `index.html` now loads `webxdc.js` (provided by the client, not packed into the `.xdc`) before `data.js` and `app.js`. The `sendToChat({file:{name, base64}})` payload and the `sticker.webp` file name are unchanged; a test pins the script order. Packs already cached by 2.41.0 would have kept being served without `webxdc.js`, so cache entries now carry an app-format number (`APP_FORMAT`, 2); an entry with another or no number is a miss and the pack is rebuilt (the old directory is removed by the normal sweep).

## [2.41.0] - 2026-12-07

### Added
- **A message that is only a sticker pack link (`t.me/addstickers/<name>`, optionally `https://`, nothing else in the message) is answered with a WebXDC sticker app.** No command is needed, and a link inside other text does nothing. The userbot fetches the whole set (`GetStickerSetRequest`), downloads every sticker and sends one `.xdc` named after the set title. The app shows a numbered grid titled "Стикерпак" / "Sticker pack" (Russian or English by the device language); a tap zooms the sticker, a long tap sends it to a chat with `webxdc.sendToChat` as `sticker.webp`. The long-tap send needs a Delta Chat client that implements `sendToChat`; the app says so when it does not.
- Progress: the message gets a ⏳ reaction at once, then ☑️ when done, ⛔ when a limit refused it and ❌ when it failed (a reply says why: set not found, userbot offline, Telegram flood wait, nothing could be downloaded). A conversion that takes over a minute also shows one status message `⏳ converting (42/100)`, edited once a minute and removed when the file is sent (a reaction cannot carry text).
- Static stickers are included unchanged. Animated (`.tgs`) and video (`.webm`) stickers are not rendered, because that needs a Lottie player in every app; the still preview Telegram keeps for them is used instead and the reply says how many. A sticker that cannot be downloaded is skipped and counted. A set is cut at 200 stickers.
- Size: if the app would exceed `MAX_ATTACHMENT_SIZE_MB` the stickers are re-encoded at 256 px, then the last ones are left out; the reply says which happened.
- Cache: the finished app is kept in `data/cache/stickers/<name>/<set hash>/`. A cached pack is checked against Telegram at most every 10 minutes with `GetStickerSetRequest(hash=...)`, which answers "not modified" for an unchanged set; an updated set has a new hash and is rebuilt. Entries unused for 3 days are deleted, and the directory is capped at 300 MB. Several requests for the same set at the same time share one conversion.
- Telegram-supplied titles are cleaned (control and bidirectional characters removed), shown in the app only as text, escaped in `data.js` and `manifest.toml`, and reduced to letters, digits, spaces and `-()` for the file name.

### Load (what runs how often)
- Per request: one regex, one per-contact check (3 per 10 minutes; the owner and sub-admins are exempt; the sender's privilege comes from the one-minute cache, no RPC per message) and, on a cache hit, nothing else for up to 10 minutes, then one `GetStickerSet` call. Strangers also share the existing reply budget and the `PREVIEW_DAILY_MB` byte budget, both checked before any Telegram call, and 60 `GetStickerSet` calls an hour; a set that does not exist is remembered for 10 minutes; at most 5 requests wait on one job.
- Per cache miss: one `GetStickerSet`, one download per sticker (never one per requester), at most 3 downloads at a time, the same semaphore the userbot's channel relays use (`rpc_proxy`), so a pack and the relays share one budget, 2 packs converted at a time and 10 waiting (more are refused), 20 conversions an hour for strangers, files sent to strangers count against the existing `PREVIEW_DAILY_MB` budget. Image checks and zipping run in one worker thread per job. No database or config read in the per-sticker path. No new timer.
- Measured with a generated 120-sticker pack and a fake client: 1 `GetStickerSet`, 120 downloads, 0.04 s CPU for checking and zipping. `tests/test_sticker_packs.py` uses 150 stickers and asserts these counts and the concurrency bound; with the bound removed it fails.

- The app's icon is the sticker set's own thumbnail (the one Telegram shows in its sticker list), downloaded with the set: one extra download per build, through the same semaphore, timeout and pixel limits. A set without a thumbnail, an animated or video set (its thumbnail is not a still), or a failed download uses the first sticker as before. No new cache key: the thumbnail version belongs to the set, whose hash already decides the rebuild.

### Changed after the pre-merge audit (Gemini Neon security and load passes, findings verified by hand)
- The scratch directory is created inside the cache directory (a build moved the finished file with `os.replace` from `TMPDIR`, which fails across file systems outside the compose setup); the sweep after a build now protects the new entry (it compared a directory with a file path) and sweeps one at a time.
- `meta.json` is data on disk: the file it names must be a regular, non-symlink file inside the cache, otherwise the entry is ignored.
- Images: `imaging.check_pixels` and a 2048 px side limit before decoding; the icon is shrunk before its canvas is made (a 1 x 30000 image used to need a 3.6 GB canvas); a sticker whose document size is over 1 MB is not downloaded; file reads and deletes no longer run on the event loop, and neither do the reactions.
- Download and set timeouts are 90 s and 75 s, above Telethon's 60 s FloodWait sleep, and a job with 4 timeouts stops instead of retrying every sticker.
- A pack with missing stickers is stored so that Telegram's hash never matches (it is rebuilt after 10 minutes), not kept as current for days.
- An owner joining a stranger's job lifts its limits; a link with a Unicode look-alike letter (Kelvin sign, long s, dotted I) no longer matches; a job cancelled before it started no longer holds a queue slot; status edits are paced by the global send limiter and skipped when the text did not change.


## [2.40.2] - 2026-12-03

Patch release for two bugs seen in production on 2026-12-03: the link bug has been there since 2.39.0, the avatar bug since 2.40.0.

### Fixed
- **`/channeladd https://t.me/retra/` (a trailing slash) answered `Failed to resolve chat/bot (Userbot error): Cannot find any entity corresponding to ""`.** The link was cut with `split('/')[-1]`, which is empty after a trailing slash, and the empty name was looked up. All channel and chat references now go through one parser, `formatting.parse_tg_target`: `@name`, `name`, `t.me/name`, `http(s)://`, `www.`, `telegram.me`, a trailing slash, `?query`, `#fragment`, the `t.me/s/name` web preview, a `t.me/name/123` post link and numeric IDs. The result is checked against Telegram's username rules (3-32 characters of letters, digits and `_`, starting with a letter, not ending in `_`). An empty or invalid reference gets a usage reply and is never looked up.
- The parser is used by `/channeladd` (Delta Chat and Telegram), `/userbotjoin` (both; invite links `t.me/+hash` and `t.me/joinchat/hash` still go to the invite path), `/botsend` (both), `/catchup` and `/reconcile` (both), and `/bridge` on Delta Chat (numeric chat ID only, as before). `/catchup` and `/botsend` now also accept a `t.me` link. `/channeladd` with an invite link now says to use `/userbotjoin` first instead of looking up the hash as a name.
- **Delta Chat replies showed `&quot;` for a quote.** The reply is built as HTML and converted for Delta Chat, which converted `&lt;`, `&gt;` and `&amp;` but not `&quot;` or `&#x27;`. `to_dc_markdown` now converts all of them, in one pass and only after the tags are replaced, so text that was escaped (user or Telegram text) stays literal text: `&lt;b&gt;` becomes the characters `<b>`, never bold, and `&amp;lt;` becomes `&lt;`, not `<`.

- **A new channel got no avatar: `Could not copy avatar for ...: [Errno 30] Read-only file system: 'tmp_avatar_-100....jpg'`.** Since the read-only root file system of 2.40.0, `/channeladd` wrote the downloaded channel photo to a relative path in `/app`. It now goes to the bot's temp directory (`TMPDIR`, `data/tmp`) and is removed afterwards, also on an error. The userbot fallback called Telethon's `download_profile_photo` without `file=`, which saves into the working directory too; it now gets a temp file as well. The same two fixes are in `/channelssync` (`async_update_channels_dc`), which also left its temp file behind when an error came before the compare step; and `restore_channels.py` (a manual recovery script) now uses the system temp directory. Every other file write was checked (list in the pull request) and already used `TMPDIR` or `data/`.
- A channel added while this bug was live (for example "r/ретранслятор") keeps no avatar until `/channelssync N` (N is the channel number from `/channels`; also `/channelssyncN`) is sent once by the admin in Delta Chat. Nothing re-syncs avatars on restart or on a timer; only a Telegram photo change in the channel (userbot service message) updates it, and that is future changes only.

No new settings, no new timers, no per-item network or database work (a regex per command call; one local `mkstemp` and `unlink` per channel that has an avatar, in the manual `/channelssync` loop that already makes several Telegram calls per channel).

## [2.40.1] - 2026-12-01

Hotfix for a regression in 2.40.0.

### Fixed
- **A Telegram group album arrived in Delta Chat as an album with empty photos** (and without its videos and the sender's icon). Since 2.40.0 (deployed 2026-12-01 09:21 UTC) the album builder passed the bot's own downloaded files (`data/tmp/tmp*.jpg`) to the image and video helpers, which since the fix for audit finding M1 only accepted local files inside the rich-post input directory; every other path was treated as a URL and logged as `SSRF guard: Rejected unsafe image URL: /app/data/tmp/...`. Albums posted in that window were sent without images; they are not re-sent.
- The bot's own downloads are now marked by origin: `formatting.LocalFile`, a path type that only the album download code creates (Bot API and userbot fallback items, and the sender's avatar). A file of that type is embedded directly if it still resolves, symlinks followed, to a regular file inside the bot's temp directory. A string scraped from Telegram or web content is a plain `str` and still never counts as a local path (M1 stays closed), and an oversized image (`ImageTooLarge`) is still refused.
- Channel posts, single photos, stickers, videos and link previews were not affected (checked one by one; list in the pull request).

No new settings. No new timers or per-item work (one `realpath` and `isfile` per album file).

## [2.40.0] - 2026-11-30

Security and load release: all 15 findings of the 2026-11-30 audit of v2.39.0 (3 high, 8 medium, 4 low). Production size when checked (2026-11-30): 67 channels, 12 bridges, 10,000 `message_map` rows, 17 polls. The tests use 250 channels and 12,000 rows.

### Deploy notes (read before updating)
- **First: run this image against a copy of de2's `./data` before the tag goes live** (`cp -a data data-canary`, a different container name, no published ports, `docker compose` file with `./data-canary`), and watch that it stays up, relays a message and reconnects the userbot. The tag deploys through root cron with no further step, and the read-only root file system has not run with a live account. `update.sh` now waits 60 s after a deploy and reports a failure to the healthcheck when the container is not running or restarts, but that only tells you afterwards.
- **The container no longer runs as root.** On the first start `entrypoint.sh` changes the owner of `./data` to uid 10001 (a one-time `chown -R` on the host directory; it takes a moment per thousand files), sets `./data` to mode 700 and drops its privileges. The Telegram session and the core's account files become owner-only. Use `docker compose exec -u app bridge ...` for commands in a running container.
- The compose file now sets `read_only: true`, `cap_drop: ALL` (it keeps CHOWN, DAC_OVERRIDE, FOWNER, SETUID and SETGID for the entrypoint, which loses all of them when it drops privileges), `no-new-privileges` and a `pids` limit. Scratch files go to `./data/tmp` (emptied at each start), not to RAM.
- New settings `TG_CONCURRENT_UPDATES` (default 16) and `PREVIEW_DAILY_MB` (default 1024), plus `DISPLAY_NAME` and `STATUS_TEXT` passed through (the code already read them, but the compose file never forwarded them).
- Dependencies are now installed with `--require-hashes` from `requirements.txt` (generated from `requirements.in`). The first rebuild installs the exact versions in the lock (for example Pillow 13.0.0, Telethon 1.46.0, anyio 4.16.0); the suite passes on them.
- Optional but recommended (the owner's step): `VERIFY_TAGS=1` and `ALLOWED_SIGNERS=` (a file outside the repository) in `.env.local`, then sign release tags with `git tag -s`. With GPG, `verify-tag` accepts a good signature from any key in the deploy user's keyring: keep that keyring to the release key. One unsigned higher tag blocks later deploys until it is removed (fail-closed; the healthcheck reports it).
- **An address-only DC owner must send `/initadmin` once after the update.** An owner set by address only (`admin_dc_email`, no `admin_dc_fingerprint`; a Telegram owner may be set as well) is no longer recognised by the address, so all Delta Chat admin commands are refused until `/initadmin` is sent once from that address; it binds the key. Check the `config` rows first (on de2 the fingerprint is already set).
- The base image is pinned by digest and the build tools for the two source-only packages are hash-locked (`build-requirements.txt`).

### Security
- **M1** Strings scraped from the t.me embed page are never used as local paths: only `https://` URLs are kept, and the image and video helpers accept a local file only inside the rich-post input directory (symlinks resolved). Before, an existing file with that name (the database, the Telegram session) would have been packed into the `.xdc` that is sent back.
- **M2** Delta Chat `/bridge` and `/unbridge` are for the owner and DC sub-admins as soon as the bot has an owner of any kind (key, address or Telegram owner id). The "first contact of the group" fallback is only for a bot without an owner.
- **M3** The 25 MP pixel limit is set once at import and checked from the header before `convert()`; an oversized sticker or image is refused and no longer stored raw, also above 50 MP, where Pillow itself raises `DecompressionBombError` inside `Image.open` (that is turned into the same refusal). Pillow work, zip packaging and the DNS lookup of the URL check run in worker threads, not on the event loop.
- **M7** `update.sh` can verify signatures (`VERIFY_TAGS=1`, the same check for GitHub and the mirror). Dependencies are pinned with hashes. Not fixable in code: who may push tags, and signing the releases (see the PR notes).
- **M8** `umask 077`; at start the session file, the databases and the whole data directory (core account directory) are set to owner-only (symbolic links are skipped, never followed), also when an earlier release created them as 644; non-root container user, read-only root file system, dropped capabilities. `init tg <token>` warns that a token on the command line stays in the shell history.
- **L2** `/initadmin` is refused while the sender's key is not known, and an owner is never matched by an address alone any more (an address-only owner binds the key once with `/initadmin` from that address).

### Load (the owner's gate; numbers from `tests/test_audit_load.py`, v2.39.0 versus this release)
| Path (size) | Before | After |
|---|---|---|
| **H3** reconcile pass, 250 channels, 5 with new posts: Telegram requests | 505 | 8 (3 dialog pages + 5 history fetches) |
| **H3** quiet pass, 250 channels | 500 | 3 |
| **H3** 20 dead channels, requests in the second pass | 270 | 0 (backoff 3 min up to 1 h) |
| **H3** stats refresh (`GetFullChannel`) | all channels in a burst every hour | at most ceil(N/20) per pass, each channel once an hour |
| **H1** `/channels` x1000 requests, 250 channels, 12,000 rows | 751,000 RPCs, 250,000 `COUNT` queries, 10.8 s CPU | 3,501 RPCs: 501 for the one shared list pass plus about 3 per request for the admin, sub-admin and chat-type checks; 1 grouped query, 44 ms CPU |
| **H1** 40 `/donate` from 40 contacts on the one Delta Chat handler thread | every reply sent at once, no limit (60 of 60 in the first second) | the thread never waits (busy 1 ms); 20 replies a minute for non-privileged senders, then dropped; 5 sent in the first second |
| **H2** 500 link previews of one channel | 500 username lookups, 500 fetches | 1 lookup, 30 fetches (global budget); at most 100 lookups a day |
| **H2** post with 100 photos | 100 downloads | 20 |
| **M5** outbox check, 300 tracked messages, 5 checks | 1,500 `get_message` RPCs | 40 |
| **M6** channel post queued behind 40 group messages | sent 41st | sent 5th |
| **L4** 1000 `MsgsChanged` of one own message | 1,000 RPCs + 1,000 queries | 1 RPC, 0 queries |
| **L4** pruning 10,005 rows to 10,000 | 150,100 SQLite VM steps, every minute | 100 steps, every hour |
| **L4** 300 waiting attachments | 300 timer threads | 1 thread |

CPU time is process CPU with a zero-latency fake Telegram, so it shows the bridge's own cost, not network time.

### Fixed / changed
- **H1** Command replies (all `/commands`, `/channelN`, the greeting) are handed to the main loop and take a token from the global send limiter; the Delta Chat event thread never waits for a reply. A per-sender limit of 6 commands a minute applies to every Delta Chat command, and all replies to non-privileged senders share a budget of 20 a minute (at most 100 waiting; a reply that gets no slot within 60 s is dropped). The owner and sub-admins are exempt from both limits and are never dropped for them. `/channels` is built once per 10 minutes per view (one grouped count query, one RPC pass), not per request.
- **H2** Link previews: global budget (30 an hour, 300 a day for work that is not a cache hit; the owner and sub-admins are exempt), a daily byte budget for previews that strangers ask for (`PREVIEW_DAILY_MB`, default 1024; every delivered file also stays in the core's blob directory for `DELETE_DEVICE_AFTER`, so the worst case on disk is about 1 GB x 7 days plus the 200 MB cache: the bytes of a file are checked and counted in one step just before it is sent, so concurrent previews cannot overshoot), resolved usernames are cached (1 h, failures 10 min), looked up through the session cache first, with at most 100 lookups a day (then the public web embed is used), the preview cache directory is capped at 200 MB (oldest first), uncached preview files are deleted after sending, a rich post fetches at most 20 images and 3 videos.
- **H3** Reconciliation reads the dialog list once per pass (100 dialogs per request, each with the newest message id) and fetches history only for channels with new posts; a channel that fails is retried with backoff; the hourly membership sync no longer resolves every channel; subscriber counts are refreshed a few channels per pass.
- **M4** Telegram updates are handled concurrently (`TG_CONCURRENT_UPDATES`); the messages, edits, polls and reactions of one chat still go through one at a time, in order (a lock that has a waiter is never evicted).
- **M5** The outbox check asks for at most 8 messages (the oldest first) instead of every tracked one; the tracking list is capped at 200.
- **M6** Every fifth send goes to a waiting channel post even while groups keep sending (a waiter cancelled while the dispatcher checks the core's outbox no longer stops the dispatcher); the sends that skipped the limiter (Bot API channel posts, polls, edits, alerts) now go through it.
- **L1** The six private-chat checks use the real `chat_type` field. The first-contact greeting, `/stats` and `/channels` in a private chat, and the group-only check of `/bridge` and `/unbridge` work now. The greeted contacts are one bounded list in `config`, not a row each.
- **L3** `polls` are pruned after 30 days; userbot queues hold at most 500 events per chat (a dropped new post is fetched again by reconciliation, which restarts below the lowest dropped id once the queue has drained; dropped edit and delete events are not recovered); the admin-alert dicts are bounded; the "bot made admin of a channel" and "bulk deletion blocked" notices are throttled (one per channel an hour, 6 an hour per kind; an outsider can use that limit up for an hour, and the owner then misses those notices until it resets).
- **Round-2 review fixes:** `/channelNqr` delivers its QR code again (the reply is queued, so the temporary file is now deleted by the queued reply after the send, or when it is dropped, times out or fails); replies to one chat keep their order; the owner and sub-admins are recognised for every reply (privilege cached for a minute), and a command dropped by the per-sender limit costs no RPC; `/initadmin` migrates an address-only owner even when a Telegram owner is set; `update.sh` checks the container on every run (not running, restarting, or restart count grown since the last run, state in `.update_health_state`) so a crash loop is not reported as success by the next cron run; a post dropped from the userbot queue during a recovery fetch keeps the gap open (per-chat drop counter); cached previews for strangers draw from the reply budget; CI installs like the Dockerfile.
- **Reconcile log:** one line per pass says how many dialogs were read and about how many `GetDialogs` requests that took. `update.sh` checks the container after a deploy (`HEALTH_WAIT`, default 60 s) and reports a failure instead of success when it is not running, is restarting or has restarted.
- **L4** `MsgsChanged` of our own messages is ignored after the first look; the row cap is pruned hourly with a range delete; no attachment download is requested for a chat that is over its rate limit; one thread runs all pending-download timeouts.

## [2.39.0] - 2026-11-28

### Added
- **`/filterbot` keeps chosen bots out of Telegram**: a link-preview bot in a bridged group answered every link, and the bridge relayed its card to Telegram, which already shows its own preview. `/filterbot <name, e-mail or fingerprint>`, or a contact card sent with the caption `/filterbot` (like `/subadminadd`), saves the bot's key fingerprint; its messages are then no longer relayed, and its attachments are not even downloaded. Matching is by fingerprint, so a renamed bot or a new address is still recognised. `/filterbotdel` removes an entry, and `/filters` (Delta Chat and Telegram) lists the filtered bots. Owner only.
- Load: nothing is checked while the list is empty; otherwise one encryption-info lookup per sender per 10 minutes (1 minute for a sender without a key), not one per message.

## [2.38.1] - 2026-11-23

### Fixed
- **Own key fingerprint is read once per account**: every admin or sub-admin check, and every contact in an admin listing, asked the Delta Chat core for a new invite link just to read our own fingerprint, and each call creates an invite token that the core never removes. Now the fingerprint is cached for the life of the process (a failed lookup is not cached). Load, measured with a fake RPC: 1,000 messages to a private-channel command went from 2,000 invite-link calls to 1; an admin listing over 200 contacts from 200 to 1; the admin-notification contact lookup from 1 call per contact to 1 in total. The change is `dc_fingerprint.py`, shared with the other bots; no behaviour change for users.

## [2.38.0] - 2026-11-12

Security and reliability release: the fixes of two code audits (one by Codex, one independent by Gemini).

### Security
- **Owner by key only**: when an owner fingerprint is configured, the owner is recognised by that key alone. The e-mail is no longer compared as a fallback, so a sender without a key who writes from the owner's address is not the owner. Admin notices and userbot login codes also no longer go to another key of the same address.
- **Sub-admin boundaries**: `/unbridge` removes only the pairs a sub-admin created (the owner removes all); private channel invite links are given only in a private chat; Telegram `/status` and the message filters (`/filters`, `/filteradd`, `/filterdel`) are owner-only; `/invite` and `/inviteqr` give a sub-admin only the invites of their own bridges; a sub-admin can no longer bridge a Telegram group that already has a bridge.
- **`/initadmin`** is closed when the bot already has a Telegram owner.
- **Link previews** read only channels and supergroups through the userbot, never private dialogs with people. A bridged bot can be previewed only when the owner sends the link, and such answers are not cached. Previews are limited to 5 per sender per minute and 3 at a time.
- **Downloads**: redirects are followed manually (at most 3) and checked on every hop; images and embeds are read as a stream with a hard size limit; images above 25 megapixels are refused.
- **WebXDC pages**: only http(s), mailto and tg links are kept, and the code language is escaped.
- **Docker image** excludes `.env*`, session files, databases and keys. Sub-admin key removal no longer accepts wildcard characters, and sub-admin keys of 40 and 64 hex digits are accepted.

### Fixed
- **`/subadminadd <email>`** failed since 2.37.0 (the contact lookup returned the wrong value); sending a contact card worked. Fixed.
- **Cleanup no longer deletes on doubt**: a Delta Chat RPC error is not proof that a chat is gone. Automatic cleanup deletes only after two separate explicit "not found" answers at least 10 minutes apart, and stops when three answers in a row are unknown. The manual `/cleanup` still deletes at once on an explicit answer.
- **Migration of the old `message_map` table** runs in one transaction and rolls back with a clear error instead of silently losing data.
- **Edits of userbot posts** within two minutes of the post are no longer dropped as duplicates; live locations are kept per chat (two chats with the same message number no longer overwrite each other) and expire; `/unbridge` in Telegram no longer says "not bridged" for a bridge without messages; restoring bridges keeps their creators; temporary files of rich posts are removed.
- **A private legacy Telegram group** bridged by ID was listed as public.
- **Userbot restarts** wait until the old client has really disconnected and its session is closed, back off after failures (30 s up to 5 min) and wait up to 30 s for the session database, which ends the "database is locked" restart storms seen during Telegram outages.
- **Delta Chat RPC calls no longer run on the event loop**, so a slow send cannot freeze Telegram polling and keepalives. Userbot events of chats that are not bridged no longer allocate queues.

## [2.37.1] - 2026-11-11

### Fixed
- **`/bridge` in Telegram when the command message is deleted**: If something (for example a moderation bot) deleted the `/bridge` message while the bridge was being set up, the bridge was created but the confirmation with the invite link failed with "Message to be replied not found" and the log said "Failed to create TG bridge". The bot now sends its replies to the chat directly when the command message is gone.

## [2.37.0] - 2026-11-11

### Added
- **Channels for Delta Chat sub-admins**: A DC sub-admin can now use `/channeladd`, `/channelremove` (only channels they added) and `/channels` in a private chat (public channels plus their own) and open their own private channels with `/channelN`. Channels now record the key of the sub-admin who added them.
- **Readable `/subadmins`**: The list shows the name, the last 8 characters of the key and, in brackets, the latest address the person wrote from. The address and name are refreshed whenever a sub-admin uses the bot. `/subadminremove` also accepts the last 8+ characters of the key.

## [2.36.2] - 2026-11-11

### Added
- **`/subadminadd` by contact card**: Send the bot the person's contact card (vCard) with the caption `/subadminadd`. The bot takes the address and the key from the card, so the person does not have to write to the bot first. A card without a key is refused with a hint; `/subadminadd <email>` still works for people the bot already knows.

## [2.36.1] - 2026-11-11

### Added
- **`/adminadd @username` in Telegram**: `/adminadd` and `/adminremove` accept an @username as well as a numeric ID. The username is looked up through the userbot, so it works for regular accounts with a public username while the userbot is connected. Channels, bots and unknown names are refused with a clear message.

## [2.36.0] - 2026-11-11

### Added
- **Sub-admins in Delta Chat**: The owner can let a person manage their own groups without full admin access. `/subadminadd <email>`, `/subadminremove <email>` and `/subadmins` (owner only, private chat). A sub-admin is matched by key fingerprint only. They can use `/bridge`, `/unbridge` (only bridges they created) and `/stats` in a private chat (only their own bridges); every other admin command stays owner-only. DC bridges now record their creator.

## [2.35.3] - 2026-11-05

### Changed
- **Current Chrome User-Agent**: The browser User-Agent the bridge sends now says Chrome 158 instead of Chrome 120, which had gone stale.

## [2.35.2] - 2026-11-03

### Fixed
- **Attachments Kept Their File Names**: A file bridged from Telegram arrived in Delta Chat under the name of the bridge's temp file (`tmp6_dbmamo.json`), and a file sent from Delta Chat reached Telegram under the hashed name of the DC blob (`42f8ee8e….zip`). Both directions now carry the original name (`log-windows-2.json`, `passage-iroh.zip`).

## [2.35.1] - 2026-10-29

### Fixed
- **Album Gallery Kept the Bot's Icon**: The Bot API returns no profile photo for a user whose privacy settings hide it from bots, so the gallery of such a sender (2.35.0) kept the bot's avatar. The userbot, a normal member of the group, is now asked next and reads the photo through the sender of the message. Every step of the lookup is logged, so a missing avatar can be explained.

## [2.35.0] - 2026-10-29

### Added
- **Forwarded Messages Show the Original Author**: A forwarded message in a bridged group arrived under the name of whoever forwarded it, with nothing to tell it was forwarded. The sender name now carries the origin: `Alice (Fwd: Bob)`. It works for users, hidden accounts (the name Telegram gives), chats and channels, and for new messages, edits and albums.

### Changed
- **Album Gallery Uses the Sender's Avatar**: The WebXDC gallery of an album in a bridged group got the bot's own avatar as app icon. It now takes the sender's current Telegram profile photo (icon and header); without one (hidden from non-contacts, or a download error) the bot's avatar stays as the fallback.

## [2.34.0] - 2026-10-28

### Changed
- **Delta Chat Core 2.66.0**: `deltachat-rpc-server` is pinned to 2.66.0 (was 2.65.0). Core 2.66 removes the `configured_addr` config: `get_config("configured_addr")` now fails with "unknown key", and `addr` has been empty since core 2.61. The bot's own address now comes from its self contact (`dc_fingerprint.get_self_addr()`), which the core fills from the primary relay; this also works on older cores.
- **`cleanup_db.py` Finds the Accounts Again**: It read `addr`, empty since core 2.61, and skipped every account.
- **README**: the old bot-side relay failover description is replaced by how the core picks relays.

## [2.33.1] - 2026-10-28

### Security
- **Admin Check No Longer Fooled by a Display Name**: The contact's key fingerprint was found by searching the whole `get_contact_encryption_info()` text for hex strings, including the line with the contact's display name, so a contact named `x<admin fingerprint>x` passed the admin check. The fingerprint is now read only from the lines under each key header, and the bot's own key is recognised by the fingerprint in its invite link instead of by its address. When the keys cannot be told apart the check fails instead of guessing. The code is in `dc_fingerprint.py`, shared verbatim between the bots.

### Changed
- **Ready for the Core 2.66 Fingerprint Format**: Core 2.66 prints `Me:` instead of `Me (address):` and sorts the key blocks by fingerprint, so finding a key block by address stops working. The new parser handles both formats.
- **Core Pinned to 2.65.0**: `deltachat-rpc-server` was `>=2.62.0`, so any image rebuild pulled core 2.66.0, which removes the `configured_addr` option the bot still reads. Core upgrades are now made on purpose, after reading the core changelog.

## [2.33.0] - 2026-10-28

### Changed
- **Albums in Bridged Groups Arrive as One WebXDC Gallery**: A photo/video album sent to a bridged Telegram group was relayed as a separate Delta Chat message per item: a burst of notifications that also filled the send queue. With `/richmode webxdc` or `both` the Bot API items of one album (`media_group_id`) are now collected (until 2 s pass without a new item, at most 20 s) and sent as a single WebXDC gallery with the caption, the sender name and an item count; every item of the album maps to that one message, so replies and reactions still find it. Videos up to 20 MB are embedded, larger ones become a link card. The rate limit counts an album once, and the filters judge the captions of the whole album. If packaging or sending fails, the items are relayed one by one as before, so nothing is lost. `split` and `off` keep the old behavior; albums of documents or audio stay separate messages.

## [2.32.2] - 2026-10-28

### Fixed
- **Filtered Album Leaked One Image**: A Telegram album arrives as one message per image and only one of them carries the caption. The first message claimed the whole album, so the filter only saw its own (empty) text: a captionless image of a post with `#реклама` was relayed while the captioned message was dropped as "already processed". The userbot now filters on the captions of the whole album (read from its sibling messages) and drops all of it. The Bot API also checks the caption on the public post page, remembers a filtered album, and if the captioned message arrives after an image was already relayed, deletes that Delta Chat message.

## [2.32.1] - 2026-10-26

### Fixed
- **Large Attachments in Bridged Groups Were Not Relayed at All**: The Delta Chat core does not report a pre-message to bots as a new message - only with `MsgsChanged`, and as new once the file (post-message) is downloaded. With the 64 KB limit of 2.32.0 the file was never downloaded, so the bridge never saw the message: a photo sent to a bridged group did not reach Telegram. Pre-messages are now caught in `MsgsChanged`: in a bridged group the file is requested and the full message, reported as new when it arrives, is relayed as usual (or with the "could not be downloaded" note after a failure or 2 minutes); in other groups the text is handled right away, so Telegram links in a caption of a large photo are still expanded.

## [2.32.0] - 2026-10-26

### Changed
- **Large Attachments Are Downloaded Only for Bridged Groups**: The bridge downloaded every attachment in every group it is in, though in most of them it only expands Telegram links: in one day ~97 MB in groups that are not bridged, 0.5 MB in bridged ones. Now `download_limit` is 64 KB: a large attachment (sent by current clients as a pre-message with the text and a post-message with the file) is not downloaded automatically. In a bridged group the bridge requests the file (`download_full_message`) and relays the message to Telegram when the core reports it complete (`MsgsChanged`); if the download fails or takes longer than 2 minutes, the text is relayed with `📎 [attachment could not be downloaded]`, so no message is lost. Waiting messages are kept in the database (`pending_downloads`) and resumed after a restart. Small attachments, and attachments from older clients sent in one message, arrive as before.

### Fixed
- **Channel Post With a Link Preview Relayed as a Sticker**: A channel post whose link preview the userbot downloaded as a photo went to Delta Chat named `sticker.webp` with the Sticker viewtype (since v2.30.0): Telethon's `msg.sticker` also looks at the document of a link preview. A message is now only a sticker when its own media is a document.

## [2.31.0] - 2026-10-24

### Added
- **Automatic Account Creation**: `serve` without a configured Delta Chat account no longer exits with "There are no configured accounts to serve". The bot asks the core (`init_transports`, core 2.62+) to create an account on the fastest chatmail relay of its built-in list; the core adds further relays in the background. The new address is logged. If creation fails, the error is logged and the bridge now exits so that the container restart tries again (before, the Telegram side kept running without Delta Chat whenever the Delta Chat bot could not start). `bot.py init dc <addr> <password>` and `bot.py init dc DCACCOUNT:server.tld` still choose the account explicitly.

### Changed
- **The server runs releases, not the tip of `master`.** `update.sh` deploys the newest `vX.Y.Z` tag, so a merge into `master` reaches the server only once it is released; several PRs can go out together. `UPDATE_REF` in `.env.local` pins a release (`UPDATE_REF=v2.30.0` - a rollback; empty again = newest) or follows a branch as before (`UPDATE_REF=master`). A release tag moved on GitHub or Forgejo makes the update fail instead of deploying the changed code. Errors that stopped the script with a message (both remotes unreachable, an unknown `UPDATE_REF`) now also ping the healthcheck's `/fail`, not only failed commands. The script now runs as one function, so the `git reset` that rewrites `update.sh` cannot confuse the running copy.
- **Releases are published by a tag** (new `.github/workflows/release.yml`): pushing `vX.Y.Z` checks that `dc_commands.py` has that version, creates the GitHub release with the version's section of this file as its notes (an existing release is left alone), then sends the ntfy notification and the `bot-updated` dispatch to `hass-addons-deltachat` (now with `"version"` in the payload). Both used to go out on every push to `master` (`tg-bridge-changelog.yml`, removed), so Home Assistant users got unreleased code.
- Releasing: merge, then `git tag -a vX.Y.Z -m "..." <commit> && git push origin vX.Y.Z`.
- **Upgrading:** tag `v2.31.0` right after merging this. Until then the new `update.sh` would deploy `v2.30.0`, which still has the old script that follows `master` - and the server would switch back and forth on every run.

### Fixed
- **`bot.py init dc DCACCOUNT:server.tld`**: It asked for a password, and leaving it empty passed a broken argument list to the account setup, which then failed. A `DCACCOUNT:` URI no longer asks for a password.

## [2.30.0] - 2026-10-23
- **Telegram Stickers Arrive as Stickers**: Stickers from Telegram were sent to Delta Chat without a message type, so the core guessed from the `.webp` suffix and sent them as plain images. They are now sent as stickers (Bot API groups and channels, and the userbot). Animated stickers used to be saved as `sticker.webp` although they are Lottie files and arrived as broken images; they are now sent as `.tgs` stickers, which clients with Lottie support (ArcaneChat) can play. Video stickers are sent as `.webm` video, since receiving cores turn only images into stickers.
- **Delta Chat Stickers Sent as Telegram Stickers**: Stickers from Delta Chat went to Telegram as photos (losing transparency; `.tgs` stickers failed and only the name arrived). They are now sent with `send_sticker`; PNG/JPG stickers are converted to WEBP (max 512×512). A sticker cannot have a caption, so the sender name (and text, if any) follows as a silent reply to the sticker; both messages are mapped to the Delta Chat message, so deleting it in Delta Chat removes both. If Telegram rejects the sticker, it is sent as a photo as before.

## [2.29.5] - 2026-10-21
- **Fix: Error Reports to the Admin in Delta Chat Were Never Delivered**: Errors forwarded to the admin's Delta Chat went to a chat opened with `create_contact(admin address)`, the address-only contact, which current cores cannot send to (`e2e encryption unavailable`). The failure was swallowed silently, and the chat was not even cached (a missing `global`), so every report tried again and failed. Reports now go to the admin's contact with their key: the one with the fingerprint saved by `/initadmin`, otherwise the most recently seen key contact of the admin address. The chat is cached and resolved again after a failure; a report that still cannot be sent is written to stderr (`docker logs`) instead of disappearing.

## [2.29.4] - 2026-10-21
- **Fix: Photos From Telegram Groups Arrived as Empty Messages**: When the Bot API connection blipped (`httpx.ConnectError`), the media download failed at once because only the file transfer was retried, not the `get_file` call before it. The message was then relayed with neither the file nor any text, so it showed up empty in Delta Chat. Now `get_file` and the download are retried together; if the Bot API still fails, the bridge tries the userbot. If that also fails, the message says `[Failed to download media: <name> - download error]` instead of arriving empty.

## [2.29.3] - 2026-10-18
- **Fix: `/bridge` Failed With "no column named created_at"**: The database migration that adds `created_at` to the `bridges` table used a non-constant default (`strftime('%s','now')`), which SQLite does not allow in `ALTER TABLE ADD COLUMN`. The error was silently ignored, the column was never created, and creating a bridge failed. The column is now added with a constant default and existing bridges are backfilled with the current time; new databases create it directly.

## [2.29.2] - 2026-10-15
- **Fix: Group Messages Dropped as "Duplicate"**: The userbot is often a member of Bot API-bridged groups too. It marked every message it saw as processed before checking whether the chat was one of its bridged channels, and that mark is shared with the Bot API handlers. When the userbot saw a group message first (it usually does), the Bot API handler skipped it as a duplicate, so only some messages of a burst reached Delta Chat. The userbot now marks only messages of channels it actually relays.
- **Fix: Whole Bridge Froze Waiting for Delta Chat Events**: All Delta Chat RPC calls shared one lock, and the Delta Chat event thread held it while waiting for the next core event (`get_next_event`, a long poll). Every RPC call from the main loop (sending a message, chat lookups) then blocked the whole bridge until some unrelated Delta Chat event arrived. Group messages took 30–110 s, downloads stalled and the Bot API and userbot health checks timed out and restarted both clients. Long-poll calls no longer take the lock (the RPC transport itself is thread-safe); other calls are still serialized.

## [2.29.1] - 2026-10-15
- **Lost Group Messages Can Be Traced**: Messages from a bridged Telegram group could disappear without a single log line: several checks in the group handler (duplicate, sent by a bot, rate limit, empty message) returned silently, and the handler filter only accepted a fixed list of message types, so others never reached it. Now every group message is logged when it arrives (with its type and whether it is forwarded) and again when it is relayed or skipped, with the reason. Log lines for relayed and failed messages include the Telegram message ID.
- **More Message Types From Groups**: All new group messages except service messages (joins, pins, title changes) reach the handler. Dice and games are shown as text; anything the bridge cannot show arrives as `[Unsupported Telegram message: <type>]` instead of being dropped.
- **Watchdog for Group Message Processing**: The bot warns in the log when a group message is still being processed after 2 minutes, when no handler relayed it, or when Telegram updates are waiting while nothing gets processed. `/status` shows a new **Group messages** line with received / relayed / skipped counts since start and these problems.
- **Clearer Health Check Log**: "Telegram Bot health check failed" now names the error type (it was empty for timeouts).
- **License**: The project is now MIT licensed (`LICENSE`).

## [2.29.0] - 2026-10-14
- **Channel Name and Avatar Changes Are Synced**: When a Telegram channel (or a group bridged via the Userbot) changes its title or photo, the bridge used to relay the service message as a post. It had no text or media, so subscribers got an empty message with only the `t.me` link. Now a new title renames the Delta Chat chat, a new photo replaces its avatar and a removed photo clears it, and the Delta Chat core shows its usual "name/image changed" notice. Other service messages (pinned posts, video chats, etc.) are skipped instead of arriving as empty links.

## [2.28.0] - 2026-10-14
- **`/transports` Shows the Relay Actually Used for Sending**: Since core 2.61 the core sends through the relay that last worked and switches only when it cannot connect, so the main address (`configured_addr`) says nothing about where mail goes out. `/transports` now reads the sending order from the core (`smtp_success`) and lists the current sending relay first, shows the core's send queue (waiting messages and retries) and the outgoing status, and per relay the incoming status, when the last message arrived, mailbox storage usage (⚠️ from 80%) and when it was added. The core database is opened read-only.
- **Removed Misleading Per-Relay Sent/Received Counters**: They attributed every message to `configured_addr`, so the numbers and "last sent" dates were wrong once the core sent through another relay. Counting them also cost two extra RPC calls per message. The `transport_stats` table is left in place but no longer updated.
- **Clearer Log Line**: "Successfully sent msg_id …" is now "Queued msg_id … for sending", since the message is only handed to the core's send queue at that point.

## [2.27.1] - 2026-10-14
- **`/status` Busiest Chats**: Channel names are now shown even when chat details can't be read from the core, and shares are computed against all messages relayed in the last 24 hours instead of only the top 5.

## [2.27.0] - 2026-10-14
- **`/status` Shows Send Load for Capacity Planning**: A new **Send load** section replaces the queue worker list and the list of all channels (only the channel/group counts remain). It shows what is waiting right now (group messages, channel events, ETA), how many bridge messages the Delta Chat core has not sent yet and whether channel posts are held back, sends this hour / last 24h (group vs channel) / last 7 days as a share of the send limit, time spent waiting at the limit, the largest backlog, the busiest chats, and a 🟢/🟡/🔴 verdict on whether the bot is running out of capacity.
- **Hourly Send Statistics**: Sent group/channel messages, time at the rate limit, time channel posts were held for the core, and the largest backlog are stored per hour in a new `send_stats_hourly` table (flushed every minute, kept 30 days), so the history survives restarts.

## [2.26.3] - 2026-10-14
- **Fix: Command Replies Delayed Behind Channel Posts**: The bot hands every message to the Delta Chat core, which sends its SMTP queue strictly in order and, after a relay rejection, pauses the whole queue. With a channel backlog in that queue, replies to `/status` or `/transports` were logged as "Successfully sent" but arrived many minutes later. Channel posts are now only handed to the core while fewer than 8 of the bridge's messages are still pending there; group messages and command replies are never held back. A message the core keeps pending for over 10 minutes no longer blocks channel posts.

## [2.26.2] - 2026-10-14
- **Fix: Relays Rejected Bridge Sends ("450 4.7.1 Too much mail")**: chatmail relays limit each sender to 60 messages per minute with a burst of at most 10. The bridge allowed 60 messages per 60-second window, so after a pause it sent up to 60 at once and both chatmail.uk and chat.gluek.info rejected everything after the 10th, leaving the core to retry. Sends are now paced by a token bucket: 50 per minute (one every 1.2 s), at most 5 back-to-back, leaving headroom for the core's own messages.
- **Bridged Groups Before Channels**: Outgoing Delta Chat messages wait in two queues. Messages from bridged groups always go first, broadcast channel posts (including catchup backlogs) are sent when no group message is waiting. Order within each queue is kept.

## [2.26.1] - 2026-10-14
- **Fix: Live Channel Posts Stopped Arriving**: Telethon's live update stream could stop while the connection itself stayed healthy, so the watchdog (which only checked `GetState`) never restarted the userbot and posts only arrived through `/catchup`. The watchdog now also checks that the update loop task is still running, and the reconciliation loop restarts the userbot when old missed posts turn up in 3+ channels while no live post arrived for 15 minutes (at most once per 30 minutes, the owner gets a notice).
- **Fix: Reconciliation Loop Died Silently**: The 3-minute missed-post check was started with a bare `create_task()` and could vanish or hang without a log line. It is now supervised by the watchdog (restarted when the task ends or makes no progress for 20 minutes), and each channel check is limited to 120 s.
- **No Duplicate Queueing During a Backlog**: While posts waited for the Delta Chat rate limit, the watermark lagged behind, and every reconciliation pass or `/catchup` queued the same posts again. Posts already in a channel's queue are now skipped; once the queue has drained, posts whose relay failed are fetched again as before.
- **One Stuck Post No Longer Blocks a Channel**: Processing a single queued event is limited to 15 minutes.
- **Quieter Rate-Limit Notice**: The "Global DC Rate Limit Enforced" message came every minute, often with "waiting 0.0s" and "queue: 0" because it did not see the per-channel queues. It is now sent only when 30+ posts are waiting, at most every 15 minutes, and shows the real backlog and an ETA.
- **Clearer `/catchup` Report**: Shows queued posts per channel (and how many more come next pass when over the 100-post limit), names the error for channels whose history fetch failed instead of "N posts missed, but 0 queued", and gives an ETA for the send backlog. The history fetch timeout was raised from 20 s to 45 s.
- **Fewer Flood Waits**: Reconciliation no longer requests full channel info for every channel on every pass; stats are refreshed by the hourly sync and after a join.

## [2.26.0] - 2026-09-28
- **Bot-Side Relay Failover Removed**: Removed the `MSG_FAILED` failover handler and the resilient-send `send_msg` patch (`resilience.py`). Both switched `configured_addr` and called `resend_messages`, but since Delta Chat core 2.61 the SMTP relay is no longer chosen by `configured_addr`: the core tries the newest relay first and falls back to the next one if a relay is unreachable. The old logic could no longer switch relays and only caused delayed duplicate resends.
- **`/setprimary` and `/resilient` Deprecated**: Both commands are disabled and only reply with an explanation of how the core picks relays now. They are removed from `/help` and the README.
- **`/transports` Sending Order**: Relays are listed newest first, in the order the core tries them for sending, instead of marking `configured_addr` as "Used for sending".
- **Core Requirement**: `requirements.txt` now requires `deltachat-rpc-server>=2.62.0`.

## [2.25.10] - 2026-09-25
- **Forum Topic Names on Relayed Group Messages**: A Telegram group with topics added as a channel sent every topic into one Delta Chat chat with no hint which topic a message came from. The topic name is now appended to the sender's name, e.g. `Gluek in Soft` (`… in General` for the General topic). Topic titles are looked up through the userbot and cached for an hour.

## [2.25.9] - 2026-09-24
- **`update.sh` Deployed the Wrong Branch**: Branch detection took the first remote branch in alphabetical order, so a leftover PR branch such as `origin/claude/...` sorted before `origin/master` and was deployed instead (and new `master` commits were reported as "Already up to date"). It now follows the checked-out branch, falling back to `main`/`master`.

## [2.25.8] - 2026-09-24
- **Private `/help` in Groups**: A plain `/help` sent in a group chat is now answered in a private 1:1 chat with the sender instead of the group, so several bots don't flood it with help texts (the reply ends with a note on how to show it in the group). Addressed `/help@tg` is still answered in the group. Previously a plain `/help` was answered in the group, or silently ignored when other bots were present.

## [2.25.7] - 2026-09-23
- **Fix: Custom Emoji in Rich Posts Shown as `TextCustomEmoji(...)`**:
  - In Telegram rich/article posts (e.g. `@surffun/7725`), a premium custom emoji arrived in both the Delta Chat text and the WebXDC as `TextCustomEmoji(document_id=..., alt='🤖')`. The RichText converters had no case for it and fell back to the object's repr. Custom emoji are now replaced by their regular emoji (`alt`). Inline `TextImage` nodes are dropped, `TextMath` is shown as code, and any other unknown node without text now renders as nothing instead of its repr.

## [2.25.6] - 2026-09-23
- **Fix: Editing a Telegram Command Re-Ran It and Crashed**:
  - `CommandHandler` also matches edited messages by default, so editing e.g. `/channelremove 5` ran the command a second time, and replying then raised `AttributeError: 'NoneType' object has no attribute 'reply_text'` because `update.message` is `None` for an edit. Telegram commands now react to new messages only, and command replies use `update.effective_message`. Ported from PR #2.
- **Fix: DC→TG Messages Arriving Out of Order**:
  - Each Delta Chat message was sent to Telegram as its own independent task, so a text sent right after a photo could reach Telegram first while the photo was still downloading or uploading. Sends to the same Telegram chat now go one at a time, in the order they arrived from Delta Chat; different chats still send in parallel. Idea from PR #2 (TG→DC was already ordered).

## [2.25.5] - 2026-09-23
- **Fix: Forwarded Bridge Posts Re-Posted by the Bot**:
  - Forwarding a relayed post from a bridged channel into a Delta Chat chat made the bot pick up its own `🔗 t.me/channel/123` footer as a post link and send the post again. Post-link previews now ignore any message carrying that footer, and only react to full links (`https://t.me/channel/123`, as copied from Telegram); bare `t.me/channel/123` text no longer triggers a preview.

## [2.25.4] - 2026-09-22
- **Hotfix: Crash Loop on Startup Under Python 3.11**:
  - v2.25.3's `_admin_alert_key()` put `re.sub(r'\d+', ...)` inside an f-string expression. Backslashes there are only allowed from Python 3.12; the container runs 3.11, so `logging_setup.py` failed to import and the bot crash-looped. Moved the call out of the f-string. Verified all modules compile under `python:3.11-slim`.

## [2.25.3] - 2026-09-22
- **Admin Alerts for Rich-Post Failures**:
  - Crashes while extracting a Telegram rich/article post (`Failed to extract Telethon RichMessage`, e.g. the `NameError`/`TypeError` bugs fixed in v2.24.x) and a partial rich message with no peer to fetch the full version now log at ERROR, so `AdminLogHandler` forwards them to the admin over Telegram and Delta Chat. Previously they were WARNING and only visible in container logs.
  - When images from a rich post fail to download, one ERROR summary per post (`Post @channel/id: N of M images failed to download`) is logged, rather than alerting on each per-photo warning.
- **Admin Alert Throttling**:
  - `AdminLogHandler` now sends each kind of error at most once per hour. Errors are grouped by logger, exception type, and message with numbers (post/chat IDs, sizes) normalized away; the next alert after the window includes a count of suppressed repeats.

## [2.25.2] - 2026-09-22
- **Fix: Article Images Dropped When Largest Size Is Progressive**:
  - The v2.25.1 warnings showed all 4 photos in `@artjockey/3424` "downloaded empty" instantly. v2.24.11 passed the chosen size *object* as `download_media(..., thumb=...)`, but Telethon's `_get_thumb()` only accepts `PhotoSize`/`PhotoCachedSize`/`PhotoStrippedSize`/`VideoSize` instances and returns `None` for a `PhotoSizeProgressive`, so the download was skipped entirely. `@artjockey/3402` only had plain `PhotoSize` entries, which is why it worked there.
  - All three inline-photo download sites now pass the size's `.type` string instead, which Telethon matches for every size class.

## [2.25.1] - 2026-09-22
- **Fix: Relayed Rich Posts Arriving With No Images**:
  - A relayed channel post (`@artjockey/3424`) arrived as a WebXDC with its full text but zero images. When a `RichMessage` is partial (`part=True`), `_extract_telethon_rich_message()` fetches the full version via `GetRichMessageRequest`, which needs a peer taken from `entity or msg.chat`. Neither caller passes `entity`, and live relay event messages don't always have `.chat` populated, so the full fetch could be skipped without any log and the partial message packaged instead. It now falls back to `msg.get_input_chat()`, and warns if no peer can be found.
  - `PageBlockPhoto`/`PageBlockCollage` dropped a photo without logging when its `photo_id` wasn't in `RichMessage.photos` or the download came back empty. Both cases now log a warning, so a missing image can always be traced.
- **Fix: Undefined Names Left Over From the v2.25.0 Module Split**:
  - `tg_events.py` used `LIVE_LOCATIONS` and `_edit_timestamps` without importing them, raising `NameError` on live-location posts/edits and on edited channel/group messages. Imported both from `live_locations.py` and `security.py` (shared dicts, mutated in place).
  - `tg_commands.py` used `io.BytesIO()` for the channel invite QR code without `import io`.

## [2.25.0] - 2026-09-22
- **Refactor: Split the 10,452-line bot.py into 16 focused modules**:
  - `bot.py` had grown into a single 10,452-line file mixing two bot frameworks (deltabot-cli for Delta Chat, python-telegram-bot for Telegram, plus Telethon for the userbot relay) with caching, rate limiting, logging, RPC proxying, rich-text formatting, and media handling all in one place — the highest-churn, hardest-to-navigate file across all of my bots. Split it into `runtime_patches.py`, `formatting.py`, `security.py`, `caching.py`, `live_locations.py`, `rpc_proxy.py`, `relay.py`, `dc_helpers.py`, `media.py`, `logging_setup.py`, `resilience.py`, `userbot.py`, `tg_events.py`, `tg_commands.py`, `dc_events.py`, and `dc_commands.py`. `bot.py` itself is now 1,138 lines, holding only re-exports, the handful of pervasive shared singletons, lifecycle hooks, the periodic maintenance loops, and the CLI entrypoint.
  - Pure move: no intentional behavior change. Verified after every extraction step with the full test suite (126 tests) and a live `bot.py serve` run.
  - Fixed one real bug along the way that predates this refactor: `_add_channel_bridge` was writing `_history_cooldowns[dc_chat_id]` directly instead of through an accessor, which the module split surfaced as a `NameError` once the dict moved — now goes through `caching.mark_history_cooldown()`.
  - Fixed a second bug the refactor itself would otherwise have introduced: `python bot.py serve` runs this file's top-level code twice per process (once as `__main__`, then again as `bot` via a self-reimport needed so every module's `import bot` resolves to the actual running instance). Once `dc_cli` moved into its own module and became a genuinely shared object across both runs, its `on_init`/`on_start`/event-handler registrations were being added twice, so `on_init` fired twice on every boot. Fixed by registering everything once, from an idempotency-guarded `_register_dc_cli_hooks()` called from `run_cli()`, instead of via top-level `@dc_cli.on(...)` decorators.

## [2.24.12] - 2026-09-21
- **Fix: Startup Cleanup Starving Foreground Requests**:
  - Observed on production: the startup "stale/orphaned bridges" cleanup (`cleanup_stale_bridges()`, runs once ~10s after every boot) took ~8 minutes end-to-end, and a direct post link request submitted during that window sat queued the whole time before timing out — because its "is this ghost bridge's TG chat still accessible?" check calls `tg_app.bot.get_chat()` / `userbot_client.get_entity()` for every candidate stale bridge with no timeout and no pacing, so a bad run can hammer Telegram's rate limits and hold up the shared userbot connection for a long time.
  - Added a 10s `asyncio.wait_for()` timeout to both calls and a 0.3s yield between each candidate check, so a single slow/failing lookup can't stall the whole cleanup indefinitely and other coroutines (like direct post links) get more chances to interleave. The cleanup itself already runs as a background `asyncio.create_task()`; this doesn't move it to a separate connection, so heavy contention can still slow other userbot requests during a large cleanup run — just far less severely.

## [2.24.11] - 2026-09-21
- **Fix: Root Cause of Micro/Blurry Inline Article Images**:
  - v2.24.10's diagnostics confirmed it: for `@artjockey/3402`'s photos, Telethon's own `_get_thumb(sizes, None)` picked the 40x32 `PhotoStrippedSize` blur placeholder over real `PhotoSize` entries up to 1546x1260 that were right there in the same list. Telethon's default "largest thumb" selection sorts by each size's *reported byte count* (`PhotoSize.size`), and RichMessage-sourced photos apparently report a bogus/zero byte size on their real entries, so the placeholder (whose tiny-but-nonzero stub byte count) sorted as "largest" instead.
  - Added `_largest_real_photo_size()`, which picks the largest size by pixel area (`w * h`) instead of trusting the byte-count field, and passes it explicitly via `download_media(..., thumb=best_size)` at all three inline-photo download sites (`PageBlockPhoto`, `PageBlockCollage`, and the leftover-photos loop). Falls back to Telethon's default (`thumb=None`) only when no real (non-stub) size exists at all.
  - This is the actual fix for the original "micro images" bug from v2.24.0/v2.24.1 — the earlier sibling-photo lookup only helped grouped albums; this fixes standalone inline article images directly, which is what turned out to be broken here.

## [2.24.10] - 2026-09-21
- **Diagnostics: Log Telethon's Actual Selected Photo Size**:
  - v2.24.9 showed `@artjockey/3402`'s photos have real large `PhotoSize` entries (up to ~1546x1260), yet inspecting the actual generated `.xdc` on the server showed every embedded image was only 40x32px — the exact dimensions of Telegram's `PhotoStrippedSize` blur placeholder — meaning `download_media()` is picking the stub despite larger sizes being listed. A synthetic reproduction of Telethon's `_get_thumb()` sort with equivalent fake data picked the large size correctly, so something differs for the real object.
  - Added a call to Telethon's own `_get_thumb()` against the real `Photo.sizes` (+ `video_sizes`) in the diagnostic log, to see exactly what it selects for these specific photos and narrow down why.

## [2.24.9] - 2026-09-21
- **Diagnostics: Log RichMessage Photo Dimensions**:
  - v2.24.8's logging showed all 6 photos in `@artjockey/3402` have `grouped_id=None` (confirming the v2.24.1 sibling fix doesn't apply here) but, surprisingly, each carries 4 real `PhotoSize` entries alongside the `PhotoStrippedSize` stub — so the "stub-only" theory is wrong for this post; Telethon's `download_media()` should already be picking the largest real size.
  - Extended the log line to include each size's actual `w x h`, to check whether the largest available real size is simply too small for the width these charts are rendered at in the article layout (in which case this is a quality/upscaling issue, not a stub-selection bug).

## [2.24.8] - 2026-09-21
- **Diagnostics: Log RichMessage Photo Size Types**:
  - `@artjockey/3402` still showed blurry, stretched-to-full-width chart images inline in the article body after the v2.24.1 sibling-photo fix, which only helps when the post has a `grouped_id` (a classic media-group album). This post's inline chart images are standalone `PageBlockPhoto` entries with no `grouped_id`, so that fix is a no-op here and the root cause is still unconfirmed.
  - Added INFO-level logging in `_extract_telethon_rich_message()`: for each `RichMessage` photo, logs its Telethon size-type list (e.g. `PhotoStrippedSize`, `PhotoSize`, `PhotoCachedSize`) plus the post's `grouped_id`, and how many full-res sibling photos (if any) were resolved. No behavior change — this is purely to capture real data on the next reproduction before attempting another fix.

## [2.24.7] - 2026-09-21
- **Fix: Local Temp File Path Leaking Into Visible Post Teaser**:
  - `_process_page_blocks()`'s `PageBlockPhoto` handling built its markdown representation as `` ![caption](p_path) ``, where `p_path` is the local temp file path the photo was downloaded to (e.g. `/tmp/tmpdo6xj60t.jpg`). Delta Chat doesn't render Markdown images, so this raw tag — local path included — showed up verbatim in the WebXDC delivery's caption/teaser text.
  - Changed it to `[📷 Photo N]` plus the optional caption, matching the style already used for collages and videos; no path is ever embedded in user-facing text.

## [2.24.6] - 2026-09-21
- **Fix: Delayed ⏳ Reaction on Direct Post Links**:
  - Confirmed on production (`de2`) that direct post link handling actually completes (e.g. `@artjockey/3421` delivered as WebXDC after ~3m19s) rather than hanging, but the v2.24.2 `⏳` reaction was set from inside `_async_handle_direct_tg_post()`, which is dispatched onto the shared userbot asyncio event loop via `run_coroutine_threadsafe()` — if that loop is busy with other periodic work (channel sync, deletion-sync checks), the task can sit queued for over a minute before it gets to run its own reaction, making the bot look unresponsive even though it registered the link instantly.
  - Moved the `⏳` reaction to fire synchronously in `handle_dc_message()` at the moment the link is detected, before the async task is even scheduled, so feedback is immediate regardless of event-loop load.

## [2.24.5] - 2026-09-21
- **Fix: TypeError Crashing Rich Article Extraction on Inline Videos**:
  - `_process_page_blocks()`'s `PageBlockVideo` handling constructed `TelegramRichVideo(..., is_playable=...)`, but the `TelegramRichVideo` dataclass has no `is_playable` field (only `video_url`, `poster_url`, `duration`, `is_too_big`) — another leftover from the v2.24.0 rewrite. Every rich post with an inline video block raised `TypeError` right after downloading it, discarding the whole post.
  - Dropped the invalid `is_playable` kwarg from both call sites; playability is already fully expressed by `video_url` being set and `is_too_big` being false.

## [2.24.4] - 2026-09-21
- **Fix: Direct Post Links Hanging Silently After Detection**:
  - `_process_page_blocks()`'s `PageBlockPhoto`/`PageBlockCollage`/`PageBlockVideo` handlers, the "remaining photos" download loop, and the channel-avatar `download_profile_photo()` call in `_extract_telethon_rich_message()` (all added/touched in the v2.24.0 article rendering rewrite) called `userbot_client.download_media()`/`download_profile_photo()` with no timeout, unlike every other download call site in the file. A slow or stalled Telegram media fetch (e.g. after the v2.24.3 `NameError` fix let a real video download attempt through) could hang the whole request indefinitely with no error logged, appearing as "detects the link, then nothing happens."
  - Wrapped all of these in `asyncio.wait_for()` (60s for photos, 90s for inline videos, 30s for the avatar), matching the timeout convention already used elsewhere (e.g. the 60s single-image and 300s general-media download paths).
  - Also added the same 15s timeout guard to the new `_resolve_full_res_photos_for_group()` sibling-photo lookup from v2.24.1.

## [2.24.3] - 2026-09-21
- **Fix: NameError Crashing Rich Article Extraction**:
  - `_process_page_blocks()`'s `PageBlockVideo` handling referenced `TG_WEBXDC_VIDEO_MAX_BYTES`, a constant that was never defined (a leftover from the v2.24.0 inline article rendering rewrite), causing every rich post containing an inline video block to fail extraction with `NameError`.
  - Defined `TG_WEBXDC_VIDEO_MAX_BYTES = 20 * 1024 * 1024` (20 MB), matching the existing `MAX_SINGLE_VIDEO_BYTES` cap used in `_package_tg_post_webxdc`.

## [2.24.2] - 2026-09-21
- **Direct Post Link Progress Feedback**:
  - Added `_react()` helper and wired it into `_async_handle_direct_tg_post()`: reacts with ⏳ on the triggering DC message as soon as a direct Telegram post link is detected, ☑️ once the post is delivered (cache hit, WebXDC, photo, or text), and ❌ if extraction fails or errors out — matching the feedback pattern already used by `deltachat_yt` and `deltachat_webpreview`.

## [2.24.1] - 2026-09-21
- **Fix: Micro-sized Images in Rich Article WebXDC Posts**:
  - `RichMessage.photos` from Telegram sometimes only carries a low-res `PhotoStrippedSize` preview stub for photos that belong to an album, resulting in near-invisible thumbnails in the WebXDC gallery/lightbox.
  - Added `_resolve_full_res_photos_for_group()`: for posts with a `grouped_id`, looks up sibling messages in the same media group and swaps in their full-resolution attached photo (matched by Telegram's global `photo.id`) before `_process_page_blocks()` downloads images for `PageBlockPhoto`/`PageBlockCollage`.
  - Falls back silently to prior behavior when there's no `grouped_id` or no matching sibling is found.

## [2.24.0] - 2026-09-18
- **Inline Article Rendering for Rich Telegram Posts**:
  - Completely redesigned WebXDC article layout: inline images are now embedded directly inside the post body as `<figure>` elements with optional captions, matching the original Telegram article reading experience.
  - Added `_process_page_blocks()` — a new recursive async function that fully handles all Telegram MTProto `PageBlock` types: `PageBlockParagraph`, `PageBlockPhoto`, `PageBlockCollage`, `PageBlockSlideshow`, `PageBlockVideo`, `PageBlockDetails`, `PageBlockBlockquote`, `PageBlockList`/`PageBlockOrderedList`, `PageBlockCover`, `PageBlockFooter`, `PageBlockEmbedPost`, and `PageBlockPreformatted` (code blocks).
  - `PageBlockDetails` (expandable/collapsible) sections are now rendered fully expanded inline — no folding inside WebXDC.
  - Full `GetRichMessageRequest` fetch for partitioned (`part=True`) rich messages, ensuring complete content is always retrieved rather than truncated previews.
- **Unified Gallery Lightbox**:
  - Replaced single-image lightbox with a full multi-image gallery lightbox supporting previous/next navigation, thumbnail strip, caption display, image counter, keyboard arrow keys, and touch-swipe gestures.
  - All images in a post (both top gallery and inline article images) are collected into a single shared `galleryImages[]` array, so clicking any image opens the unified lightbox and allows paging through all post images.
- **Bot Avatar Fallback**:
  - `_get_channel_avatar_path()` now correctly fetches the channel's own avatar from Telegram (not the requesting user's avatar), preventing copyright / avatar leakage issues.
  - Added `_get_bot_self_avatar_path()`: uses the bot's own Delta Chat selfavatar as fallback icon when no channel avatar is available.
  - Added `_generate_fallback_bridge_icon()`: generates a neutral SVG speech-bubble icon (bridge logo, no Telegram trademarks) as last-resort fallback.
- **Paragraph & Formatting Fixes**:
  - Added `_format_paragraph_html()`: properly converts double-newline paragraph boundaries to `<p>` tags and single newlines to `<br/>`, fixing broken paragraph spacing in article posts.
  - Fixed word-break, line-height, and margin CSS for `.post-content p` elements.

## [2.23.1] - 2026-09-18
- **Anti-Loop Defense Hardening**:
  - Excluded messages starting with card and relay prefixes (`📰`, `📷`, `💬`, `🌐`, `🤖`, `/`) from direct Telegram link processing.
  - Hardened bot sender detection: checks `msg.from_id == 1` (standard DC self contact ID) as well as strict boolean verification of `msg.is_bot is True` and `contact.is_bot is True` to ensure the bridge never echoes or re-processes bot cards or its own messages.
  - Added unit test coverage for loop prevention (`test_handle_dc_message_skips_bot_card_prefixes`, `test_handle_dc_message_skips_bot_sender_and_self`).

## [2.23.0] - 2026-09-18
- **Direct Telegram Post Link Previews & WebXDC Delivery**:
  - Added direct Telegram post link detection (`TG_POST_URL_RE`) in `handle_dc_message` for both group chats and 1:1 direct chats.
  - Implemented `_async_handle_direct_tg_post` with native MTProto userbot extraction (Layer 229+ `RichMessage`, media groups, polls, and photos) and fallback to public embed rich extraction (`_extract_public_tg_post_rich`).
  - Delivered posts strictly aligned with `/richmode`: plain text for text-only posts, photo with caption for single-image posts, and interactive standalone WebXDC apps (`.xdc`) for rich posts, multi-photo albums, and videos.
- **SQLite Post Caching**:
  - Created `telegram_post_cache` table and helper functions (`get_cached_tg_post`, `add_cached_tg_post`, `clear_expired_tg_post_cache`) with 24-hour default TTL and persistent on-disk file verification, enabling instant 0ms responses on repeated links and preventing Telegram MTProto FloodWait rate limits.
- **Unit Tests (`tests/test_post_preview.py`)**:
  - Added unit test suite covering post cache round-tripping, missing file invalidation, TTL cleanup, URL regex matching, cache hit delivery, and WebXDC/photo/text delivery dispatching.

## [2.22.1] - 2026-09-16
- **Security & Media Protection**:
  - Enhanced SSRF guard (`_is_safe_telegram_url`) with DNS resolution to block domains resolving to loopback, private, link-local, multicast, or cloud metadata IP ranges, plus rejection of raw IP literals and `.lan` hostnames.
  - Added strict input validation for Telegram channel usernames and post IDs in `_extract_public_tg_post_rich`, preventing directory traversal and malformed embed URLs.
  - Enforced a 20 MB download size cap on remote images in `_download_image_to_file` and `_download_image_url`.
- **Dependency Hardening**:
  - Pinned `telethon`, `qrcode`, `Pillow`, and `httpx` to secure version ranges in `requirements.txt`.

## [2.22.0] - 2026-09-14
- **Security & Authorization Hardening**:
  - Closed fail-open authorization vulnerabilities in `/id`, `/bridge`, `/unbridge`, and channel administrative commands. Permission checks now strictly fail-closed when API lookups fail or user permissions cannot be verified.
  - Restricted Telegram `/bridge`, `/unbridge`, and channel management to private chats with the configured bot owner, disallowing unauthorized configuration attempts in private chats when `admin_tg_id` is unset.
  - Masked internal technical IDs in channel addition confirmation messages and sanitized exception messages returned to users across channel bridging and catchup commands.
  - Hardened WebXDC HTML sanitizer (`_clean_html_for_webxdc`): disarmed `iframe`, `object`, `embed`, and `applet` tags, stripped inline event handlers (`on*`), and blocked dangerous URI schemes (`javascript:`, `data:`, `vbscript:`).
  - Added SSRF protection (`_is_safe_telegram_url`) for remote media downloads in `_download_image_to_file`, `_download_image_url`, and `_download_video_with_limit`, restricting remote targets to verified Telegram and CDN domains (including `telegram-cdn.org`). Added fallback raw-byte saving if image re-encoding fails.
  - Added permission validation for `/userbotjoin` and `/userbotsync` commands, preventing non-admins from triggering background syncs.
- **Performance & Concurrency Optimization**:
  - Implemented persistent SQLite connection management with thread safety (`_SharedConnectionProxy`) to eliminate expensive per-query file re-opening and lock contention across high-throughput operations.
  - Replaced unthrottled thread creation in `AdminLogHandler` with a dedicated asynchronous queue worker and 60-second duplicate message TTL cache, preventing thread exhaustion during error storms.
  - Pre-compiled message filter patterns into a unified case-insensitive regular expression (`_filter_regex`) for O(1) keyword filtering.
  - Added in-memory channel ID caching (`_get_cached_dc_channel_chat_id`) with thread-safe invalidation to reduce database reads on incoming posts and edits.
  - Offloaded blocking Delta Chat JSON-RPC calls (`send_msg`, `send_edit_request`, `send_reaction`) inside `async` handlers to worker threads via `asyncio.to_thread`, keeping the asyncio event loop responsive.
- **UI/UX & Localization**:
  - Translated Russian WebXDC video overflow button text to English: «View all videos in Telegram ↗».
  - Cleaned up `/help` command output in Delta Chat: removed duplicate `/catchup` documentation, added `/locupdate` documentation, and clarified private chat command requirements.
  - Truncated long channel titles in `/channels` listings on both Delta Chat and Telegram sides to 40 characters to prevent message layout wrapping.
  - Standardized feedback emoji in `/resilient` disabled response to `ℹ️`.
  - Added completion notifications when `/userbotsync` finishes synchronizing channels.

## [2.21.4] - 2026-09-14
- **Clean In-Place Post Edits for Broadcast Channels**:
  - Restored `send_edit_request` in-place message updates for Delta Chat broadcast channels and groups. When an existing post is edited in Telegram, the message text in Delta Chat is updated in-place on the existing message bubble with native Delta Chat `Edited` status.
  - Stripped `✏️ [Edited]` prefix when editing in-place to prevent nested blockquotes or clutter on edited posts.
  - Guaranteed zero duplicate messages: for existing messages in broadcast channels, if in-place edit request fails or cannot be applied (e.g. attachment modification), the bridge gracefully logs a warning, updates the content hash and watermark, and **never** falls through to `send_msg`.
  - Optimized media handling during edits: skips re-downloading media files or re-packaging WebXDC when editing existing posts in-place, conserving network bandwidth and CPU.
  - Added unit test suite covering in-place broadcast channel edits, clean text assertions, and failure resilience.

## [2.21.3] - 2026-09-14
- **Channel Post De-duplication & Broadcast Channel Edit Suppression**:
  - Normalized Telegram channel and chat IDs with and without `-100` prefix across all database queries (`_normalize_tg_id_variants`) and memory caches. Resolves ID representation mismatches between Telethon (`3408...`), Telegram Bot API (`-1003408...`), and database records.
  - Suppressed in-place edit requests (`send_edit_request`) and duplicate message re-sends for broadcast channels in Delta Chat. In Delta Chat, broadcast channels are SMTP mailing lists where calling `send_edit_request` generates an email quoting the original post (`> ...`) and appending modified text. For broadcast channels, existing posts now update content hashes in SQLite and advance the channel watermark silently without re-sending duplicate emails.
  - If an edit event arrives for a channel post that was never relayed before, it is now cleanly relayed as a fresh post without `[Edited]` prefix.
  - Added direct `message_map` verification in `_process_userbot_event_internal`, `handle_tg_channel_post`, and `reconcile_channel` to ensure already relayed Telegram messages are never re-sent as new messages even if `last_msg_id` was lagging.
  - Ensured channel watermark (`last_msg_id`) unconditionally advances upon relaying channel posts, preventing startup reconciliation and catchup sweeps from re-forwarding delivered posts across bot restarts.
  - Added unit test suite covering Telegram ID normalization, cross-format database lookups, broadcast channel edit suppression, and reconciliation de-duplication.

## [2.21.2] - 2026-09-14
- **Sanitize Poll Questions and Options Formatting**:
  - Added `_format_poll_text` helper to safely handle Telegram polls where questions or options are represented as `TextWithEntities` objects (introduced in MTProto Layer 229+ / Telethon 1.45+).
  - Extracted formatted text and mapped Telegram inline entities (`MessageEntity*`) into Delta Chat Markdown, preventing raw `TextWithEntities(text='...', entities=[])` string representations from leaking into messages.
  - Applied sanitized poll formatting across all poll handlers: userbot relay (`MessageMediaPoll`), channel posts (`handle_tg_channel_post`), incoming messages (`handle_tg_message`), and poll closure results (`handle_tg_poll`).
  - Added non-file media check in userbot media handler and `_get_media_size` to prevent unnecessary media download attempts for poll objects.
  - Added unit test suite covering `_format_poll_text` and userbot poll forwarding with `TextWithEntities`.

## [2.21.1] - 2026-09-14
- **Fix SyntaxError on Python < 3.12**:
  - Fixed nested single quote within single-quoted f-string in `_rich_text_to_html` (`TextSpoiler` handler) to maintain backward compatibility with Python 3.9, 3.10, and 3.11 runtimes in Docker containers.

## [2.21.0] - 2026-09-14
- **Native Telegram RichMessage & Inline Media Support**:
  - Upgraded `telethon` dependency to `>=1.45.0` (raising the MTProto protocol layer to Layer 229). This unlocks native support for Telegram's Rich Text Editor and inline media messages without falling back to MTProto's downgraded `MessageMediaUnsupported` placeholder.
  - Implemented `TypeRichText` decoders (`_rich_text_to_markdown` and `_rich_text_to_html`) supporting formatted text components: `TextBold`, `TextItalic`, `TextUnderline`, `TextStrike`, `TextFixed`, `TextSpoiler`, `TextUrl`, and `TextConcat`.
  - Added native block parser `_extract_telethon_rich_message` to extract and format `PageBlock` structures into rich post content:
    - `PageBlockParagraph` for text paragraphs.
    - `PageBlockHeader`, `PageBlockSubheader`, and `PageBlockHeading1`..`6` for hierarchical section headings.
    - `PageBlockBlockquote` and `PageBlockPullquote` for blockquotes.
    - `PageBlockPreformatted` for code blocks with language highlighting.
    - `PageBlockList` and `PageBlockOrderedList` for bulleted and numbered lists.
    - `PageBlockDivider` for thematic breaks.
    - `PageBlockTable` for tables with wrapped layout.
    - `PageBlockPhoto` and `PageBlockVideo` for inline media downloaded directly via Telethon MTProto client without relying on Telegram's web widget.
  - Extended `_download_image_to_file`, `_download_video_with_limit`, and `_download_image_url` to seamlessly handle local file paths downloaded by Telethon.
  - Seamlessly relayed `RichMessage` posts via WebXDC apps (with interleaved text and embedded images) in `webxdc` mode, or as photo messages with full formatted captions in `split` / standard mode.
  - Added full test coverage for `TypeRichText` AST formatting, `RichMessage` block extraction, and Userbot relay in both WebXDC and split modes.

## [2.20.2] - 2026-09-11
- **Prevent Empty WebXDC Applications on Unsupported Media**:
  - Added strict displayable content check (`has_displayable_content`) to `_package_tg_post_webxdc`: immediately rejects creating WebXDC packages when posts contain 0 text, 0 images, and 0 videos.
  - Fixed false-positive `is_rich = True` detection in `_extract_public_tg_post_rich`: removed `text_not_supported_wrap` from the rich heuristic, since Telegram applies this class when the web widget itself cannot display the media (e.g. Stories, Gifts, live streams, or widget-unsupported objects like `qwerty_live/8889`).
  - Guaranteed that unsupported media posts with no displayable content smoothly trigger the standard Telegram fallback card (`[📰 Post with rich formatting / unsupported media — open in Telegram to view: https://t.me/...]`) instead of an empty WebXDC card.
  - Added dedicated unit tests for empty post rejection, embed markup validation, and unsupported media fallback messaging.

## [2.20.1] - 2026-09-11
- **Persistent Media Group Deduplication & Album Mapping**:
  - Added persistent SQLite table `processed_media_groups` and index `idx_pmg_created` to store media group / album IDs across bot restarts and beyond the initial in-memory window.
  - Automatically extracts all album message IDs (`?single` links) in public post embeds (`album_post_ids`) and maps every individual post ID to the forwarded Delta Chat message ID in `message_map`.
  - Enforced monotonic updates for channel `last_msg_id` via `MAX(COALESCE(last_msg_id, 0), ?)` in SQLite to prevent out-of-order album messages from rewinding the channel watermark.
  - Expanded `message_map` composite primary key to `(dc_msg_id, dc_chat_id, tg_msg_id, tg_chat_id)` with automatic schema migration, allowing multiple Telegram album post IDs to be associated with a single WebXDC Delta Chat message.
  - Suppressed duplicate messages for edit events on posts belonging to already processed albums or mapped in broadcast channels when in-place edits are not possible.
  - Fixed missing `✏️ [Edited]` prefix on newly relayed edited posts.
- **WebXDC App Title Formatting**:
  - Formatted WebXDC application card title (`manifest.toml` `name` and HTML `<title>`) as `Channel Title #PostID` (e.g. `Фото и путешествия #1629` or `QWERTY #8888`) instead of truncating the post text teaser.

## [2.20.0] - 2026-09-11
- **Telegram Video Post & Album WebXDC Packaging**:
  - Full support for embedding MP4 videos into standalone offline WebXDC applications (`.xdc`).
  - Added responsive HTML5 `<video controls playsinline preload="metadata">` player with dark/light mode support, play/pause controls, and duration badges.
  - Implemented smart size limits & budgeting:
    - **Per-video cap**: Videos up to **20 MB** individually are downloaded and embedded directly into the WebXDC app.
    - **Total budget**: Direct embedding of videos up to a cumulative package budget of **50 MB**.
    - **Fast packaging**: Stored MP4 files uncompressed (`ZIP_STORED`) to prevent redundant CPU-heavy re-compression and ensure instant `.xdc` creation.
  - **Smart Overflow Cards**: Videos exceeding 20 MB individually, exceeding the 50 MB cumulative budget, or flagged as "Media is too big" by Telegram web embeds are rendered as elegant preview cards with duration badges, optimized WebP posters (`images/vid_poster_{idx}.webp`), and a prominent «Смотреть все видео в Telegram ↗» button pointing to the original Telegram post.
  - **Public Embed Video Extraction**: Extracted video streams (`.mp4`), thumbnail posters, durations, and status directly from Telegram public embed cards (`tgme_widget_message_video_player`).
  - **Poster De-duplication**: Filtered out video poster images from the photo gallery (`image_urls`) to eliminate duplicate image previews.
  - **Streaming Guard (`_download_video_with_limit`)**: Added HTTP `HEAD` early-rejection check and chunk-counting streaming downloader to prevent downloading oversize media beyond allowable byte budgets.
  - **Unit Tests**: Added comprehensive test coverage for video extraction, budgeting limits, overflow fallback, and streaming download guards.

## [2.19.3] - 2026-09-11
- **Local Channel Avatar Integration for WebXDC**:
  - Prioritized existing local channel avatars from Delta Chat core (`profile_image`) when packaging WebXDC apps.
  - Automatically crops and resizes the channel's avatar to a 128x128 square PNG (`icon.png`, ~5–8 KB) matching the channel's authentic avatar in the chat list.
  - Eliminates external network requests and CDN blocking (e.g. 403 Forbidden) for avatar retrieval, ensuring the WebXDC card always renders the channel's official logo.
  - Fixed `tempfile.mkdtemp` typo in Userbot rich mode fallback.

## [2.19.2] - 2026-09-11
- **Native 1280px Resolution Alignment**:
  - Aligned WebXDC maximum image bounding dimension to `1280px` to match Telegram's standard native photo delivery size (`y` size box 1280x1280).
  - Bypasses unnecessary image downsampling/interpolation overhead for native Telegram photos, reducing CPU usage during packaging while preserving crisp 1:1 original clarity.
  - Still automatically caps oversize images (e.g., 2560px `w` size) down to 1280px.

## [2.19.1] - 2026-09-11
- **WebP Image Compression for WebXDC**:
  - Switched bundled WebXDC post images from JPEG to WebP (`format="WEBP"`, `quality=80`, `method=3`).
  - Optimized maximum image bounding box dimension from 1600px to 1200px (retina-sharp on mobile/desktop readers while reducing file size by ~60% compared to uncompressed JPEGs and cutting encoding time in half).
  - Significantly reduced `.xdc` package sizes, saving server bandwidth and speeding up downloads on mobile networks.

## [2.19.0] - 2026-09-11
- **Telegram Rich Post & Album WebXDC Packaging**:
  - Full support for converting Telegram long-form rich posts (posts with tables, spoilers, blockquotes, inline formatting, and multi-image photo albums) into standalone offline WebXDC applications (`.xdc`).
  - WebXDC container includes complete responsive reader interface with Telegram Instant View styling, dark/light theme support (`prefers-color-scheme`), clickable spoiler reveal, horizontally scrollable table wrapper, image lightbox viewer, and an attribution footer (`Post bridged at ... by Delta Chat Telegram Bridge` linking to `https://git.gluek.info/gluek/deltachat_telegram_bridge`).
  - Bundles high-resolution images locally into `images/` directory inside `.xdc` ZIP archive with PIL optimization (capped at 1600px, JPEG 85%).
  - Automatically generates tailored square 128x128 icon from channel author avatar or custom vector Telegram icon fallback.
- **Media Group (Album) Deduplication**:
  - Implemented `_is_media_group_processed` tracking `media_group_id` (Bot API) and `grouped_id` (Userbot) to prevent spamming duplicate events when Telegram delivers multi-photo albums as individual message updates.
- **Configurable Relay Modes (`/richmode`)**:
  - Added `/richmode [webxdc|split|both|off]` command for administrators to configure relay strategy:
    - `webxdc` (default): Package rich posts and multi-photo albums into interactive WebXDC app.
    - `split`: Send first photo with text, then send remaining photos sequentially as captioned follow-up messages (`[2/N]`, `[3/N]`).
    - `both`: Send interactive WebXDC package AND send individual follow-up images.
    - `off`: Legacy behavior with fallback text notifications.
  - Added persistent DB storage via `get_rich_mode()` and `set_rich_mode()` in `database.py`.
- **Public Embed Rich Post Parser (`_extract_public_tg_post_rich`)**:
  - Extracts author name, avatar, text HTML, formatted markdown, all image URLs, view count, published date, and detects rich post characteristics (tables, albums, long-form content).
- **Dependencies & CI Pipeline**:
  - Added explicit `Pillow>=10.0.0` and `httpx>=0.25.0` dependencies to `requirements.txt` to fix CI unit test runs and image manipulation on lean environments.
  - Added graceful import fallbacks in `tests/test_rich_posts.py`.
- **Unit Testing**:
  - Added `tests/test_rich_posts.py` with comprehensive unit tests covering rich mode database config, media group deduplication, HTML cleaning, teaser generation, public post extraction, WebXDC archive packaging, and `/richmode` command authorization.

## [2.18.7] - 2026-09-09
- **Security & Authorization Hardening**:
  - Implemented missing `/initadmin` command handler to claim bot ownership securely in private 1:1 chat with email and cryptographic fingerprint binding.
  - Enforced private 1:1 chat requirement on `/addtransport` to prevent credential exposure in shared groups.
  - Sanitized user-facing error messages across all mail relay and admin commands (`/transports`, `/addtransport`, `/rmtransport`, `/setprimary`, `/resilient`), logging full exception traces while returning clean status messages to users.
  - Deduplicated redundant `/rmtransport` command registration in `bot.py`.
- **Database Concurrency & Performance**:
  - Added `_connect()` helper enforcing SQLite WAL PRAGMAs (`journal_mode = WAL`, `synchronous = NORMAL`, `busy_timeout = 5000`) and 5.0s connection timeouts.
  - Wrapped all database operations in strict `try...finally: conn.close()` blocks, eliminating unclosed connection leaks and ResourceWarnings.
  - Implemented thread-safe in-memory buffering for transport message statistics (`_transport_stats_buffer`) with automatic 30s batch flushing to minimize database disk writes.
  - Added background cleanup & flush worker (`_bg_cleanup_worker`) in `on_start` to periodically flush stats and prune old message mappings via `cleanup_old_records`.
- **Testing & Verification**:
  - Added comprehensive unit tests in `tests/test_database.py` and `tests/test_transport_commands.py` covering admin binding, sender authorization, stats buffering, resilient mode toggling, and command error sanitization.

## [2.18.6] - 2026-09-07
- **Configurable Display Name & Status Text**:
  - `on_init` now checks `DISPLAY_NAME` and `STATUS_TEXT` environment variables with `/data/options.json` fallback instead of overwriting display name and status text with static strings.

## [2.18.5] - 2026-09-07
- **Fixed Telethon Infinite Reconnection Loop on NoneType Connection**:
  - Monkey-patched `MTProtoSender._reconnect` (`_safe_telethon_reconnect`) to immediately abort reconnection attempts when `_connection` is `None` (sender was already disconnected or abandoned), preventing infinite loop crashes (`AttributeError: 'NoneType' object has no attribute 'connect'`).
  - Changed `connection_retries` from `None` (unbounded infinite attempts) to `5` in `TelegramClient`, allowing dead senders to terminate cleanly so the userbot watchdog can re-initialize a fresh session.
  - Added `telethon.network.mtprotosender` to `PollingErrorFilter`.

## [2.18.4] - 2026-09-04
- **Suppressed Unraisablehook Telethon Finalizer GeneratorExit**:
  - Configured `sys.unraisablehook` (`_custom_unraisablehook`) to filter `RuntimeError: coroutine ignored GeneratorExit` emitted during garbage collection of Telethon's internal connection tasks (`Connection._recv_loop` / `_send_loop`).

## [2.18.3] - 2026-09-03
- **Resilient Userbot Connection & Telethon GC Noise Filter**:
  - Added custom asyncio exception handler (`_asyncio_exception_handler`) on the main loop to filter cosmetic `Task was destroyed but it is pending` / `coroutine ignored GeneratorExit` messages caused by Telethon's internal garbage collection of disconnected DC connections during media downloads.
  - Configured resilient connection parameters for `TelegramClient` (`connection_retries=None`, `auto_reconnect=True`, `flood_sleep_threshold=60`, `retry_delay=1`).

## [2.18.2] - 2026-09-03
- **Fixed Delta Chat Channel Reaction Handling**:
  - Fixed `NameError: name 'tg_channel_id' is not defined` in `handle_dc_reaction`.
  - Prevented attempting to relay reactions back to Telegram for one-way broadcast channels and bridged bots via Bot API (reactions by DC subscribers are now tracked locally in DB statistics).

## [2.18.1] - 2026-09-03
- **Fixed Reverse Edit Sync for Channels & Bots and Reconcile Auto-Join**:
  - Prevented `handle_dc_message_changed` from erroneously attempting to edit messages on Telegram for one-way broadcast channels and bridged bots (which caused `Chat not found` Bot API errors).
  - Fixed `reconcile_channel` and `userbot_sync_channels` attempting to execute `JoinChannelRequest` on bot/user entities (`Cannot cast InputPeerUser to any kind of InputChannel`).
  - Added human-readable channel / bot names to relay and edit error logs (`_get_tg_chat_desc`).

## [2.18.0] - 2026-09-03
- **Telegram Bot Bridging as Channels via Userbot & `/botsend` Command**:
  - Added support for bridging Telegram Bots as Delta Chat broadcast channels via `/channeladd @bot_username`.
  - When bridging a bot, the Userbot automatically starts the dialogue with `/start`, pulls the bot's name and avatar, and mirrors all incoming posts, feeds, alerts, and updates from the bot directly into the Delta Chat channel.
  - Added `/botsend <@bot or channel_id> <message>` command (in Delta Chat and Telegram) allowing administrators to interact with the bot (send commands, queries, and configure settings) on behalf of the Userbot.
  - Filtered out outgoing Userbot messages (`msg.out == True`) to avoid echo feedback into the broadcast channel.

## [2.17.2] - 2026-09-03
- **Removed Obsolete 1MB Media File Size Edit Limit**:
  - Removed legacy 1MB media file size check on post and message edits in Bot API handlers.
  - Edits to captions of photo, video, and document posts now propagate seamlessly via in-place `send_edit_request` without media re-downloading.

## [2.17.1] - 2026-09-03
- **Removed Obsolete 10,000 Subscriber Edit Limit**:
  - Removed legacy hardcoded 10,000 subscriber limit on post and message edits across Bot API and Userbot pipelines.
  - Channels with large audiences (e.g. >10k subscribers) now properly receive in-place post edits, fully safeguarded by content hashing (`_get_content_hash`), 60-second debouncing, and 7-day message age guards.

## [2.17.0] - 2026-09-03
- **In-Place Message Editing & Duplicate Edit Prevention**:
  - Implemented in-place message editing via `send_edit_request` in the Userbot pipeline, updating the original message in-place for all subscribers without creating duplicate messages.
  - Eliminated local message deletion on edit relay which previously prevented in-place editing and caused repeated `✏️ [Edited]` message spam.
  - Added message age guard (> 7 days) and subscriber threshold (> 10,000) to Userbot edit processing.
  - Fixed Telethon `_get_content_hash` resolution to correctly read `msg.message` and `msg.raw_text`.
  - Prevented broadcast channels from sending duplicate messages on edits when in-place editing is not possible.

## [2.16.1] - 2026-09-02
- **Channel List Formatting & Privacy Improvements (`/channels`)**:
  - Formatted channel names in `/channels` output as clickable Markdown/HTML links (e.g. `[42 секунды](https://t.me/ftsec)`).
  - Removed redundant `/channelssyncN` suffixes from the channel listing.
  - Restricted private channels (channels without a public username) to 1:1 direct chats with the bot only. When an administrator requests `/channels` inside a group chat, only public channels are displayed.

## [2.16.0] - 2026-09-02
- **Unified Message & Post Keyword Filters**:
  - Implemented global keyword and phrase filtering for all bridged channels and group chats across Bot API and Userbot pipelines.
  - Messages and channel posts (including media captions and edits) containing any configured filter pattern (case-insensitive substring match) are automatically skipped and not relayed to Delta Chat.
  - Channel post de-duplication cache (`cached_last_msg_id`) is properly updated on skipped posts to prevent reconciliation loops from re-processing filtered messages.
  - **Administrator Commands**:
    - `/filters`: List active filters with numbered IDs.
    - `/filteradd <phrase>`: Add a filter word or phrase (quotes optional, e.g. `/filteradd #реклама`, `/filteradd erid=`).
    - `/filterdel <id or phrase>`: Remove a filter by its ID number or by pattern text (alias `/filterremove`).
  - Added SQLite `message_filters` table and an in-memory synchronized filter cache (`_filter_cache`) for zero-latency message inspection.

## [2.15.0] - 2026-09-02
- **Channel Unbridge Notification to Broadcast Channel**:
  - Automatically sends a farewell notice (`⚠️ Channel Disconnected: This broadcast channel has been unbridged from Telegram by the administrator and will no longer receive updates.`) directly into the Delta Chat broadcast channel whenever `/channelremove` or `/channeldelete` is executed.
  - Added `/channeldelete` command alias in both Delta Chat and Telegram.
  - Unified channel unbridging pipeline (`_notify_and_remove_channel_bridge`): ensures cache invalidation and Userbot leave routines execute consistently across Delta Chat and Telegram command handlers.

## [2.14.0] - 2026-09-02
- **Automatic Inaccessible & Banned Channel Detection & Alerts**:
  - Implemented `TelethonBanLogHandler` and exception interceptors in `reconcile_channel` to detect when the Userbot account is banned, removed, or loses access to a Telegram channel (`Account is now banned in ...`, `UserBannedInChannelError`, `ChannelPrivateError`).
  - **Broadcast Channel Alert**: Automatically posts an informative alert directly into the Delta Chat broadcast channel notifying subscribers that message forwarding has been paused due to channel access loss.
  - **Administrator Direct Notification**: Alerts the administrator in Telegram and Delta Chat with channel details and ready-to-run `/channelremove <id>` command.
  - **Flexible Channel Lookup (`find_channel_by_any_id`)**: Added database lookup supporting raw integer IDs, `-100` prefix variations, and usernames.

## [2.13.0] - 2026-09-02
- **Channel Reconciliation & Catchup Improvements**:
  - **Robust Entity Resolution with Fallbacks**: Added `_resolve_userbot_entity` that attempts resolution via numeric Telegram ID, then falls back to `@username`, and finally to invite links. Resolves entity lookup failures for channels not previously cached in the session database.
  - **Automatic Channel Auto-Joining**: Added auto-join check in `reconcile_channel` to automatically subscribe the Userbot (`JoinChannelRequest`) to bridged channels if `left=True`, restoring MTProto real-time push update delivery.
  - **Chronological Reverse Pagination (`reverse=True`)**: Fixed Telethon `get_messages(min_id=last_id, limit=N, reverse=True)` pagination to fetch missed posts in chronological ascending order, preventing skipped message gaps when more than 50 posts were missed.
  - **Zero `last_msg_id` Initialization**: Automatically initializes `last_msg_id` to the latest post for newly bridged channels (`Post #None`), allowing reconciliation to start tracking them immediately.
  - **Reduced Reconciliation Interval**: Decreased background reconciliation check interval from 10 minutes (600s) to 3 minutes (180s).
- **Manual `/catchup` and `/reconcile` Commands**:
  - Added `/catchup` command for administrators in both Delta Chat and Telegram.
  - Supports catching up a specific channel (e.g. `/catchup @pezduzalive` or `/catchup <id>`) or all bridged channels (`/catchup`), providing an immediate status report of queued missed messages.
- **Database Schema & Migrations**:
  - Added `tg_participants_count` column and migration to the `channels` table.

## [2.12.0] - 2026-08-26
- **Automatic Bridge Cleanup & Reconciliation Worker (`cleanup_stale_bridges`)**:
  - Implemented automatic startup and daily background cleanup worker to detect and resolve stale, duplicate, and orphaned bridges.
  - **Orphaned database records**: Scans all `bridges` and `channels` in `bridge.db`, removing records and related `message_map` mappings whose Delta Chat groups no longer exist in Delta Chat core.
  - **Duplicate bridge deduplication**: Automatically identifies duplicate bridges mapping to the same Telegram chat ID (`tg_chat_id`), preserving active bridges with subscribers/messages while deleting empty duplicate chats (`0 👤`) from Delta Chat and purging them from SQLite.
  - **Dead ghost bridge cleanup**: Safely removes empty placeholder bridges (`Bridge -100...` / `TG Group -100...` with 0 subscribers and 0 messages) when the corresponding Telegram group is inaccessible.
  - **Manual `/cleanup` command**: Added owner/admin `/cleanup` command in both Telegram and Delta Chat with detailed summary reports.
- **Database Migrations & Schema**:
  - Added `created_at` timestamp column migration to the `bridges` table.
  - Added `remove_bridge_pair` function to securely clean up specific bridge pairs and message maps.

## [2.11.0] - 2026-08-17
- **Telegram Rich Formatting & New Post Format Support**:
  - Implemented comprehensive Telegram entity-to-Markdown formatting engine (`_format_telegram_entities`) across both Bot API and Userbot pipelines.
  - Full conversion of Telegram rich styling: bold (`**text**`), italic (`*text*`), underline (`__text__`), strikethrough (`~text~`), spoiler (`||text||`), inline code (`` `code` ``), code blocks with language syntax highlighting (```` ```lang\ncode\n``` ````), blockquotes (`> text`), expandable blockquotes, text links (`[text](url)`), text mentions, and headers.
  - Added accurate UTF-16 code unit offset calculation (`_utf16_to_py_indices`) to prevent formatting shifts and string corruption on messages with multi-byte Unicode characters and emojis.
- **Public Post Web Recovery & `MessageMediaUnsupported` Fallback**:
  - Added automatic web preview fallback extraction (`_extract_public_tg_post`) for public channel posts encountering unsupported MTProto media types or new rich message formats.
  - Automatically parses HTML message bodies to Delta Chat Markdown and fetches high-resolution media attachments.
  - Replaced cryptic `[MessageMediaUnsupported]` placeholders with descriptive, user-friendly labels pointing to the original Telegram post.

## [2.10.1] - 2026-08-10
- **Reduced Channel Reconciliation Interval to 10 Minutes**:
  - Decreased `reconcile_channels_loop` check interval from 15 minutes (900s) to 10 minutes (600s), ensuring faster recovery of missed posts after temporary outages or restarts.

## [2.10.0] - 2026-08-10
- **Abort Reconciliation Loop on Userbot Disconnect**:
  - Implemented immediate abort (`break`) of `reconcile_channels_loop` when `userbot_client` disconnects or is reconnecting, preventing 53 consecutive `'NoneType' object has no attribute 'get_entity'` warning messages.
  - Added disconnection patterns (`Cannot send requests while disconnected`, `'NoneType' object has no attribute`) to `_TRANSIENT_POLLING_ERRORS` filters.

## [2.9.9] - 2026-08-10
- **10-Minute In-Memory Caching for `/channels` Command**:
  - Added 10-minute in-memory caching (`_channels_cache`) for the `/channels` report output per user. Repeated requests for `/channels` now respond instantly with 0ms delay.
  - Automatic cache invalidation (`invalidate_channels_cache`) triggered whenever a channel bridge is added or removed (`/channeladd`, `/channelremove`).

## [2.9.8] - 2026-08-10
- **Asynchronous `/channels` Command Data Gathering & Reply Retries**:
  - Offloaded the 53-channel synchronous RPC query loop (`get_basic_chat_info` & `get_chat_contacts`) in `tg_channels_command` to a background thread pool executor (`loop.run_in_executor`), completely eliminating main asyncio event loop freezing and socket timeouts.
  - Wrapped Telegram command reply calls (`reply_text`) in `retry_async` (up to 3 retries with 2s delay) to safely handle transient network connection timeouts.

## [2.9.7] - 2026-08-10
- **Fix `Updater.start_polling` Unexpected Keyword Argument**:
  - Removed invalid `read_timeout` argument from `Updater.start_polling()` calls (in PTB v20+, `read_timeout` is configured on `get_updates_request` via `ApplicationBuilder`).

## [2.9.6] - 2026-08-10
- **Asynchronous Delta Chat Admin Alert Delivery**:
  - Offloaded Delta Chat log notification sending in `AdminLogHandler` to non-blocking background threads (`_send_admin_dc_message_bg`) to prevent JSON-RPC pipe lock deadlocks (`RpcProxy._lock`).
  - Added thread-safe in-memory caching (`_admin_dc_chat_id_cache`) for the administrator chat ID, eliminating redundant `create_contact` and `create_chat_by_contact_id` RPC calls on every log emission.

## [2.9.5] - 2026-08-10
- **Watchdog Telegram Polling Restart Retry Loop**:
  - Added automatic retry loop (3 attempts with 5s delay) when the Watchdog detects an offline/unhealthy Telegram Bot API polling connection and initiates `start_polling()`.
  - Downgraded intermediate restart failures to `warning` and added explicit logging indicating that watchdog will retry on the next 60s cycle if the network is persistently down.

## [2.9.4] - 2026-08-10
- **Retries and Contextual Error Reporting for DC → Telegram Relay**:
  - Wrapped text-only and media fallback `send_message` / `edit_message_*` calls to Telegram in `retry_async` (3 attempts with exponential backoff: 2s, 4s, 8s).
  - Enhanced Telegram relay error logs with full context: Delta Chat message ID (`msg_id`), Delta Chat chat ID (`dc_chat_id`), Telegram chat ID (`tg_chat_id`), and explicit mention of retries attempted ("after 3 retries").
  - Moved success logging inside `async_relay_to_tg` after confirmation of message transmission and DB mapping.

## [2.9.3] - 2026-08-10
- **Userbot Media Download Retries & Contextual Error Reporting**:
  - Added exponential backoff retries (`retry_async`, up to 3 attempts) for Telethon/Userbot and Bot API media downloads.
  - Enhanced media download error logs with full context details: channel/chat ID, post/message ID, file name, media type, and size in bytes.
  - Added automatic cleanup of orphaned temporary files (`unlink`) when media downloads fail mid-way.

## [2.9.2] - 2026-08-10
- **Tuned `get_updates_request` Timeouts and Suppressed `get_updates` Shutdown Errors**:
  - Explicitly configured `get_updates_request` via `ApplicationBuilder` with dedicated HTTPX timeouts (`read_timeout=60s`, `connect_timeout=30s`) and passed `read_timeout=30s` to `start_polling` calls to match long-polling cycles and avoid TCP `httpcore.ConnectTimeout` exceptions.
  - Added `"Error while calling \`get_updates\`"` and `"Error while calling get_updates"` to `_TRANSIENT_POLLING_ERRORS` log filters to suppress harmless python-telegram-bot cleanup warnings during network blips or updater restarts.

## [2.9.1] - 2026-07-29
- **Silence Asyncio Task Destruction Warnings**:
  - Added `"Task was destroyed but it is pending"` to `_TRANSIENT_POLLING_ERRORS` in `bot.py` to suppress harmless asyncio / Telethon garbage collection logs from spamming the admin error log channel during reconnects.

## [2.9.0] - 2026-07-21
- **Telegram Paid Media & Extended Post Types Support**:
  - Added support for Telegram Paid Media (`paid_media` / `MessageMediaPaidMedia` — posts/photos/videos locked with Telegram Stars, like https://t.me/Finindie/2874). The bot now relays the text, caption, star price label (`[⭐ Paid Media (X ⭐)]`), and downloadable media/previews instead of skipping the post.
  - Added full support for Stories (`story` / `MessageMediaStory`), Giveaways (`giveaway` / `MessageMediaGiveaway`), Polls (`poll` / `MessageMediaPoll`), Contacts (`contact` / `MessageMediaContact`), Invoices (`invoice`), and fallback handling for unrecognized Telegram media types.
  - Updated content hashing (`_get_content_hash`) and media size calculation (`_get_ptb_media_size`, `_get_media_size`) for both Bot API and Telethon userbot modes.

## [2.8.0] - 2026-07-20
- **Latency Optimization & last_msg_id Caching**:
  - Implemented in-memory caching (`_last_msg_id_cache`) for the last relayed post ID of each bridged channel, dramatically reducing SQLite database reads/writes during message relay and de-duplication checks.
  - Optimized the Telethon author lookup mechanism inside `_relay_userbot_message`: for channel messages, the sender title is resolved without slow, blocking MTProto network calls (`msg.get_sender()`), and for group messages, a quick 3.0s timeout is enforced. This prevents channel history and event processing queues from stalling.
  - Removed the automatic 3 recent posts preview when calling `/channelN` command, preventing connection bottlenecks in Delta Chat private chats.
- **Admin Command `/status`**:
  - Added a new `/status` administrative command for both Delta Chat and Telegram (private chat, admin-only).
  - The status report displays active Telegram Bot API status, Userbot connection details, Delta Chat primary account settings, active message queue worker states, and recent activity stats (last 5 transfers with relative time formats).
  - Displays each bridged channel's last post number and direct link (e.g. `https://t.me/channel/27`) for easy monitoring.

- **Self-Healing Channel Message Reconciliation**:
  - Added a background reconciliation loop (`reconcile_channels_loop`) that runs every 15 minutes, comparing the local `last_msg_id` with the absolute latest post ID on Telegram.
  - Automatically fetches and relays any missed posts (up to 50 per channel per loop run) in sequential chronological order, ensuring zero message loss during bot restarts or network downtime.

- **Fix for Hidden-Link/Webpage-Only Posts**:
  - Implemented automatic title, description, and link extraction from webpage previews (`MessageMediaWebPage`) when the message text is empty (useful for native articles and hidden link posts in channels).
  - Automatically downloads and relays the webpage preview photo to Delta Chat to match the Telegram visual layout.

## [2.7.0] - 2026-07-11
- **Sequential Channel Event Queuing (Perfect Order Delivery)**:
  - Implemented per-channel event queues (`_channel_queues`) and sequential background workers (`_channel_queue_worker`) in `bot.py` for processing new messages, edits, and deletions.
  - This ensures that posts from each channel are processed and delivered to Delta Chat in the exact chronological order they occurred in Telegram (e.g. text-only posts are no longer sent before media-heavy posts that take longer to download).
  - Queue worker tasks are correctly tracked and cancelled during userbot client restarts to prevent memory leaks and zombie processes.

## [2.6.5] - 2026-07-11
- **Fix Userbot Session DB Lock Leak and Silence Forbidden/BadRequest Telegram Errors**:
  - Explicitly close the SQLite session database connection via `session.close()` and trigger Python garbage collection (`gc.collect()`) when disconnecting or restarting the Telethon client, preventing loop hangs from causing persistent `database is locked` error loops.
  - Downgraded `telegram.error.Forbidden` (e.g., bot blocked by user) and `telegram.error.BadRequest` exceptions in `tg_error_handler` from `logger.error` to `logger.warning` to stop unnecessary email alert spam.
  - Logged userbot client startup failures as warning instead of error since they are safely retried by the watchdog.

## [2.6.4] - 2026-07-06
- **Fix Dependency Conflict/NameError:** Pinned `deltabot-cli==8.1.2` and `deltachat2[full]<1.0.0` in `requirements.txt` to resolve dependency conflicts and avoid the `ChatType` NameError/ImportError bugs introduced in newer, incompatible versions of `deltachat2`.

## [2.6.3] - 2026-07-06
- **Fix Userbot Zombie Reconnect Hangs**:
  - Modified the watchdog health check in `bot.py` to trigger a real, non-cached updates state request (`GetStateRequest`) instead of using cached `get_me()`.
  - This ensures that if the Telethon client is in a zombie state (connected to `None` or has a destroyed sender task loop), the API call will time out, allowing the watchdog to correctly detect the unhealthy status and restart the client.

## [2.6.2] - 2026-07-03
- **Zombie Process Reaping:** Enabled `init: true` in Docker Compose to automatically reap zombie processes in the bot container, preventing PID limit exhaustion.

## [2.6.1] - 2026-06-30
- **Resolve Telegram Username Resolution API Flood limits**:
  - Restructured the Userbot channel synchronization loop in `bot.py` to prioritize numeric ID lookups.
  - Avoid redundant API calls (`ResolveUsernameRequest`) on Telegram servers for already joined/cached channels, preventing account rate limits (`FloodWaitError` / Connect limits).
  - Added a larger (2.0s) delay between fallback username resolution attempts.

## [2.6.0] - 2026-06-30
- **Sequential Message ID Deduplication for Channels**:
  - Added `last_msg_id` column to `channels` database table and automatic SQLite migration.
  - Track the highest relayed Telegram message ID for each channel.
  - Automatically discard incoming old/duplicate channel posts (both from Bot API and Userbot event polling) if their message ID is less than or equal to the last forwarded message ID.
  - Exclude edits and history previews from deduplication checks to ensure updates and queries remain functional.
  - Added database helper functions and unit tests verifying the deduplication state persistence.

## [2.5.0] - 2026-06-29
- **Versioning, Unit Tests, and GitHub Actions CI**:
  - Added unit test suite in `tests/test_bridge.py` covering database operations, rate limits, and formatting/truncation helper functions.
  - Set up automated CI workflows via GitHub Actions in `.github/workflows/tests.yml`.
  - Added `VERSION = "2.5.0"` tracking to `bot.py` and logged version details during startup.
  - Updated and calculated SemVer version numbers for all historical changelog releases.

## [2.4.2] - 2026-06-29
- **Robust Userbot watchdog and timeout protection**:
  - Added a concurrency guard (`_is_starting_userbot`) to prevent overlapping userbot client startups.
  - Wrapped `userbot_client.start()` in a 60-second timeout to handle socket/handshake hangs.
  - Wrapped the watchdog's API health check in a 15-second timeout, preventing connection hangs from freezing the entire bridge's main loop.
  - Applied `asyncio.wait_for` timeouts to all direct Telethon client calls (including `get_me`, `get_entity`, `get_messages`, `download_media`, `download_profile_photo`, `LeaveChannelRequest`, `JoinChannelRequest`, `CheckChatInviteRequest`, `ImportChatInviteRequest`, `DeleteChatUserRequest`, `GetFullChannelRequest`, and `GetFullChatRequest`) to ensure the bridge remains fully responsive and self-heals under MTProto security desync errors.


## [2.4.1] - 2026-06-25
- **Userbot Sync Stabilization**:
  - Added a 10-second delay before auto-sync triggers after a new userbot account is detected, allowing the Telethon connection to fully stabilize after a reconnect (fixes `Could not resolve @username` errors caused by reconnects).
  - Added a 0.5-second delay between each `get_entity()` call in the sync loop to avoid `ResolveUsername` rate-limiting.
  - Preserved the original Telethon exception when resolution fails to make debugging easier instead of swallowing it.


## [2.4.0] - 2026-06-25
- **Bidirectional Suffix Matching**:
  - Suffix matching is now bidirectional (e.g. `@tg` or `@tgbridge` will match TG Bridge bot, even with partial entries).
- **Smart Group Chat Command Filtering**:
  - The bot now automatically ignores unaddressed general `/help` and `/stats` commands in group chats if other bots are present in the chat.
- **Target-Specific Command Suffixes**:
  - Added support for addressing this bot specifically in group chats using `/command@tg` or `/command@tgbridge` suffixes.
- **Telegram Bot API Watchdog**:
  - Implemented a liveness checker and watchdog for the Telegram Bot API polling loop.
  - Automatically queries `get_me` every 60 seconds with a 10s timeout to detect hung polling connections, stopping and restarting the updater if unresponsive.
  - Fixed an AttributeError (`'Updater' object has no attribute 'is_active'`) in python-telegram-bot v20 by using the correct `running` property.
  - Suppressed transient connection/read exceptions (such as `httpcore.ReadError`, `httpx.ReadError`, and general polling warning logs) from forwarding notifications to the admin chat.

## [2.3.1] - 2026-06-22
- **Edit Relay Optimizations**:
  - Prevent edit relaying for channels/groups with more than 10,000 subscribers/members to save traffic.
  - Skip edit relaying for messages with attached files larger than 1 MB.
  - Ignore message edits for messages older than 7 days (1 week).
- **Subscriber Count Updates**:
  - Automatically update Telegram subscriber count in the database during `/channelssync` runs.
- **Fix Subscriber Count Calculation**:
  - Dynamically check if the bot's own contact ID is present in the group contacts list before subtracting 1, fixing the reporting of 0 subscribers for broadcast channels (where the bot's own contact is typically excluded from the contacts list).


## [2.3.0] - 2026-06-18
- **Bidirectional In-place Message Edits**:
  - Implemented bidirectional in-place message edits between Telegram and Delta Chat.
  - Telegram → Delta Chat edits are processed via `send_edit_request` (with delete-and-resend fallback). Fixed a bug where edits within 120s of creation were ignored due to processed cache duplication.
  - Delta Chat → Telegram edits are processed via the core's `MSGS_CHANGED` event, supporting both text and media captions (with text/caption editing failover).
- **Admin Command `/channelssync`**:
  - Added a dedicated `/channelssync` administrative command in Delta Chat to force-refresh all bridged channel names and avatars from Telegram (supporting fallback to Userbot API).

## [2.2.0] - 2026-06-16
- **Robust E2E Failover Loops & Key Fallbacks**:
  - Added fallback support for both `chat_id` and `chatId` keys when extracting details from raw RPC message snapshots.
  - Downgraded permanent E2E failure and resend logs to `WARNING` to prevent them from triggering the admin error email handler.
  - Filtered out loop-prone failover keywords from `AdminLogHandler.emit()` to completely avoid infinite logging/emailing loops when the admin's E2E key is missing.
  - Removed administrative failover alert emails completely, relying entirely on structured logging to prevent any potential loop risks.
- **Telegram Startup Resilience**:
  - Configured custom HTTPX request timeouts (30s) and pool sizes to handle API congestion.
  - Wrapped the startup `tg_app.initialize()` call in a 5-attempt retry loop with backoff to handle transient network hiccups on boot.
- **Automatic Transport Failover:** Implemented a robust, event-driven transport failover mechanism. The bot now listens to the core's `MSG_FAILED` event. When a message fails to deliver, it automatically switches `configured_addr` to the next configured backup transport, and schedules a resend of the message using exponential backoff (5s, 10s, 20s, 40s...) via an asynchronous timer thread. The failover process is limited to a maximum of 10 attempts per message to prevent infinite loops, and the administrator is alerted only on the first failure.


## [2.1.1] - 2026-06-09
- **Animation Relay Fix**: Corrected forwarding of Telegram animation/GIF files. Telegram encodes animations as silent MP4 video files under the hood. By changing the temporary file suffix from `.gif` to `.mp4`, the files are correctly identified as `video/mp4` in Delta Chat, allowing clients to play them rather than displaying a broken image.

## [2.1.0] - 2026-06-05
- **DPI Bypass Hack**: Integrated a patched `deltachat-rpc-server` binary into the Docker setup to bypass SSL DPI connection blocks when communicating with chatmail.
- **Resilient Sending Mode**: Added `/resilient` admin command to configure resilient mode (accepts `on`/`off`/`1`/`0`/`true`/`false`, or no arguments to query current status). When enabled, each outgoing message is sent through all configured mail relays using resending mechanism in a non-blocking background thread to bypass chatmail blocking issues without causing UI delays, while ensuring deduplication into a single message bubble on the recipient client.

## [2.0.1] - 2026-06-04
- **Thread-safe RPC Proxy**: Implemented `RpcProxy` to serialize Delta Chat JSON-RPC calls via a thread lock, preventing deadlocks and concurrent access hangs.
- **Improved Userbot Reliability**: Added a 15-second timeout to userbot history fetches via `asyncio.wait_for` to prevent hanging on slow network requests.
- **Configurable Limits via Environment Variables**:
  - Allowed configuring local Delta Chat message retention duration (`DELETE_DEVICE_AFTER`, default 7 days) and maximum downloaded attachment size (`MAX_ATTACHMENT_SIZE_MB`, default 50 MB) through the `.env` file and `docker-compose.yml`.
- **Database Cleanup Utility**: Added `cleanup_db.py` to allow administrators to safely purge local Delta Chat message history using dynamic column resolution and SQLite IDs fallback, making it easy to run `VACUUM` and shrink bloated databases.
- **Exclude Webpage Link Previews**: Prevented download and relay of webpage link previews (`MessageMediaWebPage`) from Telegram userbot.

## [2.0.0] - 2026-06-03
- **Breaking Change: Root Execution & Centralized Data Directory**:
  - Centralized all persistent files under a single host `./data` directory (database, Userbot session, and Delta Chat config/accounts).
  - Modified the Docker setup to run the bridge bot as `root` user inside the container, standardizing privilege levels with other bots (like `deltachat_bouncer`).
  - Added environment variable configuration in `docker-compose.yml`: `DB_PATH`, `USERBOT_SESSION_PATH`, and `XDG_CONFIG_HOME`.
  - Removed host non-root UID/GID mapping and host-level user check in `update.sh`.

## [1.11.0] - 2026-06-02
- **Adaptation for New Core History Resending**: 
  - Increased history relay limit from 3 to 10 when bridging a channel to seed the broadcast group. This enables the new deltachat-core / chatmail core to automatically resend the last 10 messages to newly connected subscribers.
  - Removed manual history relay on new member join events, since this is now handled natively by the core/server.
  - Removed the redundant `*(The last 3 posts have been relayed as history)*` notice from the channel creation output.

## [1.10.2] - 2026-05-22
- **Standardized Welcome Greeting**: Refactored the welcome greeting to be exactly identical to the output of the `/help` command instead of a custom welcome prefix message.
- **Fixed Greeting Arguments Bug**: Resolved a calling parameter bug where the welcome greeting method call to `get_dc_help_text` had incorrect positional arguments, which previously caused the greeting check to fail silently in logs.

## [1.10.1] - 2026-05-21
- **Suppressed Telethon Reconnection Logs**: Avoided spamming the admin chat with internal Telethon connection errors and `AttributeError` tracebacks. Since the built-in connection watchdog handles reconnection automatically, these transient logs are now suppressed from chat notifications while still being logged to the console/system logs.

## [1.10.0] - 2026-05-02
- **Multi-transport Support (Backup Relays)**: Added support for multiple email transports on a single account for high availability.
  - Core automatically fails over to backup relays if the primary server (`chat.gluek.info`) is down.
  - New admin command `/transports` to view configured relays, connectivity status, and usage statistics.
  - New admin commands `/addtransport` and `/rmtransport` to manage relays from the chat.
  - New CLI command `python bot.py init transport` for manual relay setup.
- **Transport Statistics Tracking**: The bot now tracks the number of messages sent and received per transport address.

## [1.9.0] - 2026-05-01
- **Telegram Login Code Forwarding**: Automatically detects login/verification codes from Telegram's service account (ID 777000) and forwards them to the bot admin via both Telegram and Delta Chat. This solves the "locked account" problem where Telegram sends login codes to the account itself.
- **New `/userbotjoin` Command**: Added a command to join channels or groups via an invite link (supports private `t.me/+hash`, public links, and `@usernames`). Available on both Telegram and Delta Chat for admins.
- **Invite Link Persistence**: The `/userbotjoin` command saves the provided invite link in the database, allowing the bot to automatically re-sync and rejoin the channel even if its ID or username changes in the future.

## [1.8.1] - 2026-04-29
- **Improved Edit Handling**: When a Telegram message is edited, the bot now deletes the previous version in Delta Chat before sending the updated one (with the `✏️ [Edited]` prefix), preventing message duplication and clutter.
- **Smarter Deletion Rate Limiting**: Technical deletions (like replacing an old message with an edit) are now exempt from the deletion safety limit, ensuring they don't block legitimate user-initiated deletions.

## [1.8.0] - 2026-04-27
- **Bidirectional Deletion Sync**: Messages deleted in Telegram are now removed from Delta Chat, and vice versa.
- **Deletion Safety Guard**: Implemented a safety limit (5 deletions per 60 seconds) to prevent accidental bulk-deletions. The bot notifies the admin when the limit is reached.
- **Improved History Relay**: Resolved an issue where join events were not detected for Delta Chat broadcast channels. The bot now proactively sends a history preview (last 3 posts) directly to the user's private chat when they request the invite link.
- **Enhanced Admin Visibility**: The `/channels` command in Delta Chat now displays all bridged channels to the bot owner, including private ones or those without a public username.
- **Global Rate Limiting**: Added a global outgoing message limit for Delta Chat (60 messages per minute) to ensure compatibility with chatmail server limits, including automated admin warnings.
- **Formatting Fixes**: Improved HTML/Markdown compatibility for history relay notifications.

## [1.7.1] - 2026-04-20
- **Userbot Watchdog**: Implemented a background health check that automatically restarts the Userbot client if it faces fatal connection errors or internal failures.
- **Historical Message Bridging**: When a new channel or group is bridged, the bot now automatically relays the last 3 posts from Telegram to the new Delta Chat chat to provide immediate context. Fixed "Could not find input entity" error during history fetch.
- **Improved Relay Logic**: Refactored the core Userbot message relayer for better consistency and maintainability.

## [1.7.0] - 2026-04-18

### Added

- **Real Telegram Stats**: The bridge now fetches real subscriber counts from Telegram via Userbot.
- **Improved `/channels` list**: Shows both Telegram and Delta Chat subscriber/member counts.
- **DC Admin Commands**: Added `/channeladd` and `/channelremove` to Delta Chat (restricted to `admin_dc_email`).
- **Donate Command**: Added `/donate` command to get links for supporting the project development.
- **Code Refactoring**: Unified channel bridging logic for better maintainability.

All notable changes to this project will be documented in this file.

## [1.6.0] - 2026-04-16

### Added

- **Delta Chat Channel Discovery:** Added `/channels` command to the Delta Chat bot for browsing public Telegram channels.
- **Easy Subscriptions:** Added support for `/channelN` (link) and `/channelNqr` (QR code) commands in Delta Chat.
- **Improved Statistics:** Removed reaction counts (🙂) from channel stats as they are not currently relevant for broadcast bridges.
- **Better Formatting:** Switched to `t.me/username` format in channel lists.
- **QR Code Support:** Integrated `qrcode` library to generate invite link images.

## [1.5.1] - 2026-04-15

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.5.0] - 2026-04-13

### Added

- **Userbot Support (Telethon):** The bot can now bridge Telegram channels **without being an administrator**. This is achieved by integrating the Telethon MTProto library, allowing the bot to act as a regular subscriber.
- **Double Bridge Protection:** Implemented a deduplication mechanism that prevents duplicate messages if a channel is bridged via both the core bot (as admin) and the userbot.
- **Enhanced `/channeladd`:** The command now automatically falls back to userbot mode if the core bot lacks the necessary permissions to read a channel. **Now supports regular groups** in read-only broadcast mode (Stealth Bridging).
- **Security & Permissions:** Restricted all channel management commands (`/channeladd`, `/channels`, etc.) to the **Bot Owner only** to protect the Userbot account.
- **Auto-Sync / Migration:** Added automatic Userbot subscription synchronization. When switching to a new Telegram account, the bot will automatically re-join all previously bridged channels with a randomized, human-like delay (5-20s).
- **Stealth mode:** bridge any Telegram group as a read-only Delta Chat broadcast channel.
- Added `/groups` command to discover joinable Telegram groups for the technical account.
- Significant latency improvements for Userbot mode (enabled concurrent update processing).
- Fixed "Ghost Edits" in Userbot mode by implementing content-based change detection.
- Fixed media filename preservation and 50MB size detection for Userbot events.

## [1.4.3] - 2026-04-12

### Changed

- **Message Deletion:** Messages are now automatically deleted from the bot's database after 7 days (instead of 1 hour) to prevent "message does not exist" errors for reactions and replies.
- **Edit Debounce:** Added a 60-second debounce for edited messages to suppress Telegram's automatic link-preview "edits" and reduce log spam.
- **Update Script:** Enhanced `update.sh` to automatically check for new Git commits and rebuild the Docker container only if changes are found. Added support for crontab-based automatic updates.

## [1.4.2] - 2026-04-09

### Changed

- **Telegram → Delta Chat sender display:** Messages bridged from Telegram now show the original author's name as the sender (via `override_sender_name`) instead of appearing as sent by the bot with the name prefixed in the text. Applies to both regular messages and edited messages.

## [1.4.1] - 2026-03-22

### Added

- **Large Video Fallback:** The bot now automatically downgrades and relays videos larger than 20 MB using lower available resolutions (e.g., 720p, 480p) provided by the Telegram Bot API, preventing silent drops and timeouts. A note is appended to the message in DC when this happens.
- Updated `python-telegram-bot` to version 22.7 for extended Bot API features (`VideoQuality` support).

## [1.4.0] - 2026-03-21

### Added

- Support for bridging **video notes** (video circles), **locations**, and **live-locations** / venues from Telegram to Delta Chat.
- **Live Location On-Demand Updates:** When a live location is active, simply reply with `/locupdate` in Delta Chat to receive the real-time position without spamming the chat log.
- **Live Location Auto-End:** When a live location broadcast is manually stopped or expires in Telegram, the bot will now automatically send a final "🛑 Live Location Ended" message with the last known coordinates to Delta Chat.

## [1.3.0] - 2026-03-20

### Changed

- **Detailed statistics** in `/stats` (bridges) and `/channels` (channels): now shows group/channel names, message counts (with 💬 icon), and reaction counts (with 🙂 icon).
- **Sub-admin system** for private mode...
- Telegram-side `/bridge` command that auto-creates a Delta Chat group (with the same name and avatar), links it, and sends an invite link.
- Telegram-side `/unbridge` command.
- Support for bridging **private Telegram channels** (without a public `@username`) using numeric IDs.
- `my_chat_member` auto-notifications: bot notifies owner when added as admin to a channel.

### Fixed

- /bridge command error ("Method not found") by using the correct `create_group_chat` RPC method.
- Reverted channel auto-notifications for sub-admins (now owner-only for privacy).

## [1.2.0] - 2026-03-19

### Added

- Telegram channel → Delta Chat broadcast bridging (one-way relay of posts with media/avatar sync).
- These commands are available for use in Delta Chat by any user interacting with the bot.

- `/channels` - List all available public Telegram channels.
- `/channelN` - Get the text invite link for channel number N (e.g., `/channel5`).
- `/channelNqr` - Get the QR code image for channel number N.
- `/donate` - Get links to support bot development.
- `/help` - Show Delta Chat bot help.
- `/stats` - Show bridge statistics for the current chat.
- `/locupdate` - (Reply only) Fetch latest coordinates for a live location message.

### Telegram Management Commands (Owner Only)

## [1.1.0] - 2026-03-18

### Added

- Automatic handling of Telegram group → supergroup migration.
- Retry logic with exponential backoff for Telegram API timeouts.
- Bidirectional message reaction proxying (emoji syncing).
- Native quoting/reply support using `quoted_message_id`.
- Dynamic help text showing **Mode: Private** or **Mode: Public**.

### Fixed

- `/bridge` command behavior in private chats.
- Media relaying stability.

## [1.0.0] - 2026-03-17

### Added

- Support for bridging Telegram polls (including final results).
- Two-way media bridging (images, videos, voice, gifs, stickers, docs).
- Docker Compose support.
- Rate limiting (30 msgs/min per chat).

### Changed

- Refactored database to use SQLite (`bridge.db`).
