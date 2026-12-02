"""v2.40.1: a Bot API group album arrived with empty photos because the 2.40.0 fix for audit finding
M1 stopped treating the bot's own temp files as local files. These tests run the real album
download and the real WebXDC packaging with the files in a temp directory like production
(data/tmp, outside the rich-post intermediate directory)."""
import asyncio
import io
import os
import sys
import tempfile
import unittest
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bot
import database
import formatting
import imaging
import media
import tg_albums
from PIL import Image

TG, DC = -1001, 42


def _jpeg(size=(40, 30), color="red") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG")
    return buf.getvalue()


def _item(msg_id, kind="photo", size=1000, content=None):
    async def download_to_drive(custom_path):
        with open(custom_path, "wb") as f:
            f.write(content if content is not None else (_jpeg(color=("red", "green", "blue")[msg_id % 3]) if kind == "photo" else b"\x00\x00\x00 ftypmp42" + b"v" * 500))

    file_obj = SimpleNamespace(file_size=size, get_file=AsyncMock(return_value=SimpleNamespace(download_to_drive=download_to_drive)))
    message = SimpleNamespace(
        message_id=msg_id, media_group_id="g1", caption=None, caption_entities=[],
        photo=[file_obj] if kind == "photo" else None, video=None if kind == "photo" else file_obj,
        from_user=SimpleNamespace(id=7, first_name="Alice", last_name="B", is_bot=False),
        chat=SimpleNamespace(username=None, title="Group"), reply_to_message=None, date=None)
    update = SimpleNamespace(message=message, effective_chat=SimpleNamespace(id=TG, type="supergroup"), update_id=msg_id)
    return {"update": update, "file": file_obj, "kind": kind, "size": size}


class Base(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        # like production: TMPDIR is <data>/tmp, not the rich-post intermediate directory
        self.data_tmp = os.path.join(self.root.name, "data", "tmp")
        os.makedirs(self.data_tmp)
        self.tmp_patch = patch.object(tempfile, "tempdir", self.data_tmp)
        self.tmp_patch.start()
        self.assertFalse(os.path.realpath(self.data_tmp).startswith(os.path.realpath(media.RICH_POST_INTERMEDIATE_DIR)))
        self.orig_db = database.DB_PATH
        database.close_db()
        database.DB_PATH = os.path.join(self.root.name, "t.db")
        database.init_db()
        conn = database._connect()
        conn.cursor().execute("INSERT INTO bridges (dc_chat_id, tg_chat_id) VALUES (?, ?)", (DC, TG))
        conn.commit()
        conn.close()

    def tearDown(self):
        self.tmp_patch.stop()
        database.close_db()
        database.DB_PATH = self.orig_db
        self.root.cleanup()


class TestGroupAlbumKeepsItsMedia(Base):
    def _relay(self, items, avatar=None, **extra):
        """Run the real _relay_album + real packager; return the .xdc as a ZipFile held in memory."""
        sent = []

        def fake_send(inst, accid, chat_id, msg_data):
            with open(msg_data.file, "rb") as f:
                sent.append(f.read())
            return 100

        patches = [
            patch.object(bot, "dc_bot_instance", MagicMock()), patch.object(bot, "dc_accid", 1),
            patch.object(tg_albums, "_wait_for_global_dc_rate_limit", AsyncMock()),
            patch.object(bot, "_dc_send_msg_with_stats", side_effect=fake_send),
            patch.object(tg_albums, "_download_author_avatar", AsyncMock(return_value=avatar)),
        ]
        for p in patches:
            p.start()
        try:
            ok = asyncio.run(tg_albums._relay_album(TG, "g1", items))
        finally:
            for p in patches:
                p.stop()
        self.assertTrue(ok)
        self.assertEqual(len(sent), 1)
        return zipfile.ZipFile(io.BytesIO(sent[0]))

    def test_photos_of_a_bot_api_group_album_are_embedded(self):
        for n in (2, 3):
            with self.subTest(photos=n):
                z = self._relay([_item(i) for i in range(1, n + 1)])
                for i in range(n):
                    data = z.read(f"images/img_{i}.webp")
                    self.assertGreater(len(data), 0)
                    with Image.open(io.BytesIO(data)) as img:
                        self.assertEqual(img.size, (40, 30))
                self.assertIn("images/img_0.webp", z.read("index.html").decode())
                # the bot's own temp files are removed afterwards
                self.assertEqual(os.listdir(self.data_tmp), [])

    def test_a_video_of_a_group_album_is_embedded(self):
        z = self._relay([_item(1), _item(2, kind="video", size=600)])
        self.assertGreater(len(z.read("images/img_0.webp")), 0)
        self.assertTrue(z.read("videos/vid_0.mp4").endswith(b"v" * 500))

    def test_the_userbot_fallback_file_is_embedded_too(self):
        broken = _item(1)
        broken["file"].get_file = AsyncMock(side_effect=RuntimeError("Bot API download failed"))

        async def via_userbot(chat_id, msg_id, suffix=""):
            fd, path = tempfile.mkstemp(suffix=suffix)   # what _download_via_userbot does
            with os.fdopen(fd, "wb") as f:
                f.write(_jpeg(color="blue"))
            return path

        with patch.object(tg_albums, "retry_async", AsyncMock(side_effect=RuntimeError("down"))), \
                patch.object(tg_albums, "_download_via_userbot", side_effect=via_userbot):
            z = self._relay([broken, _item(2)])
        self.assertGreater(len(z.read("images/img_0.webp")), 0)
        self.assertGreater(len(z.read("images/img_1.webp")), 0)

    def test_the_author_avatar_file_is_used_for_the_icon(self):
        avatar = os.path.join(self.data_tmp, "avatar.jpg")
        with open(avatar, "wb") as f:
            f.write(_jpeg((64, 64), "yellow"))
        seen = []
        real = media._make_square_icon

        def spy(path, *a, **kw):
            seen.append(str(path))
            return real(path, *a, **kw)

        with patch.object(media, "_make_square_icon", side_effect=spy):
            self._relay([_item(1), _item(2)], avatar=formatting.LocalFile(avatar))
        self.assertIn(avatar, seen)


class TestScrapedStringsStayRejected(Base):
    def setUp(self):
        super().setUp()
        self.real_file = os.path.join(self.data_tmp, "tmpreal.jpg")      # exists, in the bot's temp dir
        with open(self.real_file, "wb") as f:
            f.write(_jpeg())
        self.out = os.path.join(self.root.name, "out.webp")
        p = patch.object(bot, "_is_safe_telegram_url", return_value=False)
        p.start()
        self.addCleanup(p.stop)

    def test_plain_strings_are_not_local_files(self):
        for path in ("/app/data/tmp/tmpxgxj18or.jpg", self.real_file, "/etc/passwd", "../../x"):
            with self.subTest(path=path):
                self.assertFalse(media._is_trusted_local_file(path))
                self.assertFalse(asyncio.run(media._download_image_to_file(path, self.out)))
                self.assertFalse(os.path.exists(self.out))
                self.assertFalse(asyncio.run(media._download_video_with_limit(path, self.out, 10_000)))
                self.assertIsNone(asyncio.run(media._download_image_url(path)))

    def test_a_scraped_path_in_a_post_is_not_packaged(self):
        post = formatting.TelegramRichPost(
            username="x", post_id=1, author_avatar_url=self.real_file, text_markdown="hi", text_html="<p>hi</p>",
            image_urls=[self.real_file, "/app/data/bridge.db"],
            videos=[formatting.TelegramRichVideo(video_url=self.real_file, poster_url=self.real_file)])
        xdc = os.path.join(self.root.name, "p.xdc")
        with patch.object(media, "_make_square_icon", wraps=media._make_square_icon) as icon:
            self.assertTrue(asyncio.run(media._package_tg_post_webxdc(post, xdc)))
        names = zipfile.ZipFile(xdc).namelist()
        self.assertFalse([n for n in names if n.startswith(("images/", "videos/"))])
        self.assertNotIn(self.real_file, [str(c.args[0]) for c in icon.call_args_list])

    def test_a_local_file_marker_does_not_survive_str_operations(self):
        marked = formatting.LocalFile(self.real_file)
        self.assertFalse(media._is_trusted_local_file(str(marked)))
        self.assertFalse(media._is_trusted_local_file(f"{marked}"))
        self.assertFalse(media._is_trusted_local_file(marked + ""))

    def test_a_marked_file_outside_the_temp_directory_is_refused(self):
        foreign = os.path.join(self.root.name, "bridge.db")        # inside root, but not inside data/tmp
        with open(foreign, "wb") as f:
            f.write(_jpeg())
        self.assertFalse(media._is_trusted_local_file(formatting.LocalFile(foreign)))
        self.assertFalse(asyncio.run(media._download_image_to_file(formatting.LocalFile(foreign), self.out)))
        self.assertFalse(os.path.exists(self.out))

    def test_a_marked_symlink_out_of_the_temp_directory_is_refused(self):
        foreign = os.path.join(self.root.name, "bridge.db")
        with open(foreign, "wb") as f:
            f.write(_jpeg())
        link = os.path.join(self.data_tmp, "link.jpg")
        os.symlink(foreign, link)
        self.assertFalse(media._is_trusted_local_file(formatting.LocalFile(link)))
        self.assertFalse(media._is_trusted_local_file(formatting.LocalFile(os.path.join(self.data_tmp, "missing.jpg"))))
        self.assertFalse(media._is_trusted_local_file(formatting.LocalFile(self.data_tmp)))   # a directory


class TestBotOwnedFilesFallBackAsIn2390(Base):
    def test_an_oversized_marked_image_is_still_refused(self):
        big = os.path.join(self.data_tmp, "big.jpg")
        with open(big, "wb") as f:
            f.write(_jpeg((200, 200)))
        out = os.path.join(self.root.name, "o.webp")
        with patch.object(imaging, "MAX_IMAGE_PIXELS", 1000):
            self.assertFalse(asyncio.run(media._download_image_to_file(formatting.LocalFile(big), out)))
        self.assertFalse(os.path.exists(out))

    def test_a_marked_file_that_cannot_be_converted_is_copied_raw(self):
        odd = os.path.join(self.data_tmp, "odd.jpg")
        with open(odd, "wb") as f:
            f.write(b"not an image but the bot's own download")
        out = os.path.join(self.root.name, "o.webp")
        self.assertTrue(asyncio.run(media._download_image_to_file(formatting.LocalFile(odd), out)))
        self.assertEqual(open(out, "rb").read(), b"not an image but the bot's own download")

    def test_a_marked_video_over_the_limit_is_skipped_and_one_under_is_copied(self):
        vid = os.path.join(self.data_tmp, "v.mp4")
        with open(vid, "wb") as f:
            f.write(b"v" * 100)
        out = os.path.join(self.root.name, "v.mp4")
        self.assertFalse(asyncio.run(media._download_video_with_limit(formatting.LocalFile(vid), out, 50)))
        self.assertTrue(asyncio.run(media._download_video_with_limit(formatting.LocalFile(vid), out, 500)))
        self.assertEqual(os.path.getsize(out), 100)

    def test_download_image_url_returns_a_marked_file_unchanged(self):
        f = os.path.join(self.data_tmp, "a.jpg")
        open(f, "wb").write(_jpeg())
        self.assertEqual(asyncio.run(media._download_image_url(formatting.LocalFile(f))), f)


if __name__ == "__main__":
    unittest.main()
