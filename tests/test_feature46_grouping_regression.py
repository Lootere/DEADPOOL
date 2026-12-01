"""Feature 46 Critical Fix — Grouping & In-Place Update Regression Tests.

Verifies all 10 required scenarios from Section 9:
1. Movie uploaded in 480p, 720p, 1080p within debounce window -> one notification created showing all three qualities.
2. Same movie receives 4K later -> existing notification edited, no new notification sent.
3. Series uploaded with S01E01, S01E02, S01E03 (including S01 E02, Season 1 Episode 3, 1x04 formats) -> one series notification created listing episodes.
4. Same series uploaded with S01E01 480p and S01E01 720p -> one episode entry showing Episode 01 – 480p, 720p.
5. Same series receives S01E02 1080p later -> existing series notification edited, Episode 02 updated.
6. Season 2 episode uploaded -> separate Season 02 notification tracker created, not merged into Season 01.
7. Concurrent uploads of multiple qualities -> one logical batch and one notification.
8. Bot restart after notification sent -> subsequent quality or episode still edits the existing notification.
9. Channel and group both enabled -> both destination messages updated independently.
10. Failed edit or retry -> safe recovery without uncontrolled duplicate notifications.
"""

from __future__ import annotations

import asyncio
import unittest
from datetime import datetime, timedelta, timezone

from tests.test_feature46_bugfix import FakeBot, FakeDatabase, FakeMedia, engine


class Feature46GroupingRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.db = FakeDatabase()
        self.prev_db = engine._db_handle
        self.prev_get_settings = engine.get_settings
        self.prev_resolve = engine.resolve_metadata
        self.prev_usable = engine._poster_usable
        self.prev_now = engine._now
        engine.set_database(self.db)
        engine._LOGICAL_LOCKS.clear()

        self.clock = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)
        engine._now = lambda: self.clock

        self.settings = dict(engine.DEFAULT_SETTINGS)
        self.settings.update(
            {
                "enabled": True,
                "channel_id": "-100111222333",
                "channel_enabled": True,
                "group_id": "-100444555666",
                "group_enabled": False,
                "button_url": "https://t.me/rkmovieszip_bot",
                "update_channel_url": "https://t.me/rkmovies_updates",
                "batch_window_seconds": 60,
                "movie_quiet_window_seconds": 60,
                "series_quiet_window_seconds": 60,
                "max_batch_wait_seconds": 120,
                "movie_max_wait_seconds": 120,
                "series_max_wait_seconds": 120,
                "movie_quality_grouping": True,
                "poster_enabled": True,
                "metadata_enabled": True,
            }
        )

        async def fake_get_settings(force=False):
            return dict(self.settings)

        async def fake_usable(poster):
            return bool(poster and poster.startswith("https://"))

        async def fake_resolve(event, settings):
            title = event.get("clean_title") or "Title"
            year = str(event.get("year") or "2026")
            slug = title.lower().replace(" ", "_")
            return {
                "title": title,
                "year": year,
                "rating": "8.4",
                "genres": "Action, Thriller",
                "runtime": "2h 18m",
                "languages": event.get("language") or "Hindi",
                "director": "A. Director",
                "cast": "Actor One, Actor Two",
                "plot": f"Official synopsis for {title}.",
                "poster": f"https://m.media-amazon.com/images/M/{slug}_16x9.jpg",
                "backdrop": f"https://m.media-amazon.com/images/M/{slug}_16x9.jpg",
                "imdb_id": f"tt{abs(hash((slug, year))) % 9000000 + 1000000}",
                "kind": event.get("media_type") or "movie",
            }

        engine.get_settings = fake_get_settings
        engine._poster_usable = fake_usable
        engine.resolve_metadata = fake_resolve
        self.bot = FakeBot()

    async def asyncTearDown(self) -> None:
        engine.set_database(self.prev_db)
        engine.get_settings = self.prev_get_settings
        engine.resolve_metadata = self.prev_resolve
        engine._poster_usable = self.prev_usable
        engine._now = self.prev_now
        engine._LOGICAL_LOCKS.clear()

    async def test_1_movie_480p_720p_1080p_in_debounce_window_creates_one_notification(self):
        """1. Movie uploaded in 480p, 720p, 1080p within debounce window -> one notification created showing all three qualities."""
        await engine.record_upload_event(FakeMedia("Movie Name 2026 480p Hindi.mkv", unique="m1_480"))
        self.clock += timedelta(seconds=15)
        await engine.record_upload_event(FakeMedia("Movie Name 2026 720p Hindi.mkv", unique="m1_720"))
        self.clock += timedelta(seconds=15)
        await engine.record_upload_event(FakeMedia("Movie Name 2026 1080p Hindi.mkv", unique="m1_1080"))

        # 30s after latest upload (within 60s debounce window) -> no notification sent yet
        self.clock += timedelta(seconds=30)
        await engine.process_once(self.bot)
        self.assertEqual(len(self.bot.photos), 0)
        self.assertEqual(len(self.bot.messages), 0)

        # 65s after latest upload -> debounce window elapsed -> 1 consolidated notification sent
        self.clock += timedelta(seconds=35)
        await engine.process_once(self.bot)

        self.assertEqual(len(self.bot.photos), 1)
        self.assertEqual(len(self.bot.messages), 0)
        self.assertEqual(len(self.bot.edits), 0)
        caption = self.bot.photos[0]["caption"]
        self.assertIn("1080p, 720p, 480p", caption)

        # Verify database batch identity records metadata_id
        batches = self.db[engine.BATCHES_COLLECTION].docs
        self.assertEqual(len(batches), 1)
        self.assertTrue(batches[0]["logical_id"].startswith("movie|movie name|2026"))
        self.assertTrue(batches[0].get("metadata_id", "").startswith("tt"))
        self.assertIn("|tt", batches[0].get("logical_id_with_meta", ""))

    async def test_2_same_movie_receives_4k_later_edits_existing_notification(self):
        """2. Same movie receives 4K later -> existing notification edited, no new notification sent."""
        await engine.record_upload_event(FakeMedia("Movie Name 2026 480p Hindi.mkv", unique="m2_480"))
        await engine.record_upload_event(FakeMedia("Movie Name 2026 720p Hindi.mkv", unique="m2_720"))
        await engine.record_upload_event(FakeMedia("Movie Name 2026 1080p Hindi.mkv", unique="m2_1080"))

        self.clock += timedelta(seconds=65)
        await engine.process_once(self.bot)
        self.assertEqual(len(self.bot.photos), 1)

        # 30 minutes later, 4K variant arrives (even with bracketed language tag before year)
        self.clock += timedelta(minutes=30)
        await engine.record_upload_event(FakeMedia("Movie Name [Hindi] 2026 4K UHD.mkv", unique="m2_4k"))
        await engine.process_once(self.bot)

        # No new notification sent; existing message edited in place
        self.assertEqual(len(self.bot.photos), 1)
        self.assertEqual(len(self.bot.messages), 0)
        self.assertEqual(len(self.bot.edits), 1)
        edited_caption = self.bot.edits[0]["caption"]
        for q in ("4K", "1080p", "720p", "480p"):
            self.assertIn(q, edited_caption)

        # Exactly 2 buttons preserved on edited message
        buttons = [
            btn.text
            for row in self.bot.edits[0]["reply_markup"].inline_keyboard
            for btn in row
        ]
        self.assertEqual(buttons, ["GET FILE", "UPDATE CHANNEL"])

    async def test_3_series_s01e01_to_s01e03_and_filename_formats_create_one_notification(self):
        """3. Series uploaded with S01E01, S01E02, S01E03 (including S01 E02, Season 1 Episode 3, 1x04) -> one series notification."""
        await engine.record_upload_event(FakeMedia("Series Name S01E01 720p.mkv", unique="s3_e1"))
        self.clock += timedelta(seconds=10)
        await engine.record_upload_event(FakeMedia("Series Name S01 E02 720p.mkv", unique="s3_e2"))
        self.clock += timedelta(seconds=10)
        await engine.record_upload_event(FakeMedia("Series Name Season 1 Episode 3 720p.mkv", unique="s3_e3"))
        self.clock += timedelta(seconds=10)
        await engine.record_upload_event(FakeMedia("Series Name 1x04 720p.mkv", unique="s3_e4"))

        self.clock += timedelta(seconds=65)
        await engine.process_once(self.bot)

        self.assertEqual(len(self.bot.photos), 1)
        self.assertEqual(len(self.bot.messages), 0)
        caption = self.bot.photos[0]["caption"]
        self.assertIn("Season 01:", caption)
        self.assertIn("- Episode 01 – 720p", caption)
        self.assertIn("- Episode 02 – 720p", caption)
        self.assertIn("- Episode 03 – 720p", caption)
        self.assertIn("- Episode 04 – 720p", caption)

    async def test_4_series_same_episode_multiple_qualities_merges_into_one_episode_entry(self):
        """4. Same series uploaded with S01E01 480p and S01E01 720p -> one episode entry showing Episode 01 – 480p, 720p."""
        await engine.record_upload_event(FakeMedia("Series Name S01E01 480p.mkv", unique="s4_e1_480"))
        await engine.record_upload_event(FakeMedia("Series Name S01E01 720p.mkv", unique="s4_e1_720"))
        await engine.record_upload_event(FakeMedia("Series Name S01E02 480p.mkv", unique="s4_e2_480"))
        await engine.record_upload_event(FakeMedia("Series Name S01E03 480p.mkv", unique="s4_e3_480"))

        self.clock += timedelta(seconds=65)
        await engine.process_once(self.bot)

        self.assertEqual(len(self.bot.photos), 1)
        caption = self.bot.photos[0]["caption"]
        self.assertEqual(caption.count("Episode 01"), 1)
        self.assertIn("- Episode 01 – 480p, 720p", caption)
        self.assertIn("- Episode 02 – 480p", caption)
        self.assertIn("- Episode 03 – 480p", caption)

    async def test_5_series_receives_s01e02_1080p_later_edits_existing_notification(self):
        """5. Same series receives S01E02 1080p later -> existing series notification edited, Episode 02 updated."""
        await engine.record_upload_event(FakeMedia("Series Name S01E01 480p.mkv", unique="s5_e1_480"))
        await engine.record_upload_event(FakeMedia("Series Name S01E01 720p.mkv", unique="s5_e1_720"))
        await engine.record_upload_event(FakeMedia("Series Name S01E02 480p.mkv", unique="s5_e2_480"))
        await engine.record_upload_event(FakeMedia("Series Name S01E03 480p.mkv", unique="s5_e3_480"))

        self.clock += timedelta(seconds=65)
        await engine.process_once(self.bot)
        self.assertEqual(len(self.bot.photos), 1)

        # Later upload: S01E02 1080p
        self.clock += timedelta(minutes=25)
        await engine.record_upload_event(FakeMedia("Series Name S01E02 1080p.mkv", unique="s5_e2_1080"))
        await engine.process_once(self.bot)

        self.assertEqual(len(self.bot.photos), 1)
        self.assertEqual(len(self.bot.edits), 1)
        edited_caption = self.bot.edits[0]["caption"]
        self.assertIn("Season 01:", edited_caption)
        self.assertIn("- Episode 01 – 480p, 720p", edited_caption)
        self.assertIn("- Episode 02 – 480p, 1080p", edited_caption)
        self.assertIn("- Episode 03 – 480p", edited_caption)

    async def test_6_season_2_episode_creates_separate_season_tracker(self):
        """6. Season 2 episode uploaded -> separate Season 02 notification tracker created, not merged into Season 01."""
        await engine.record_upload_event(FakeMedia("Series Name S01E01 720p.mkv", unique="s6_s1e1"))
        await engine.record_upload_event(FakeMedia("Series Name S02E01 720p.mkv", unique="s6_s2e1"))

        self.clock += timedelta(seconds=65)
        await engine.process_once(self.bot)

        self.assertEqual(len(self.bot.photos), 2)
        captions = [m["caption"] for m in self.bot.photos]
        s1_captions = [c for c in captions if "Season 01:" in c]
        s2_captions = [c for c in captions if "Season 02:" in c]
        self.assertEqual(len(s1_captions), 1)
        self.assertEqual(len(s2_captions), 1)
        self.assertNotIn("Season 02:", s1_captions[0])
        self.assertNotIn("Season 01:", s2_captions[0])

    async def test_7_concurrent_uploads_of_multiple_qualities_create_one_batch_and_one_notification(self):
        """7. Concurrent uploads of multiple qualities -> one logical batch and one notification."""
        await asyncio.gather(
            engine.record_upload_event(FakeMedia("Concurrent Movie 2026 480p.mkv", unique="c_480")),
            engine.record_upload_event(FakeMedia("Concurrent Movie 2026 720p.mkv", unique="c_720")),
            engine.record_upload_event(FakeMedia("Concurrent Movie 2026 1080p.mkv", unique="c_1080")),
            engine.record_upload_event(FakeMedia("Concurrent Movie 2026 4K.mkv", unique="c_4k")),
        )

        batches = self.db[engine.BATCHES_COLLECTION].docs
        self.assertEqual(len(batches), 1)
        self.assertEqual(len(batches[0]["event_ids"]), 4)

        self.clock += timedelta(seconds=65)
        await engine.process_once(self.bot)

        self.assertEqual(len(self.bot.photos), 1)
        self.assertEqual(len(self.bot.edits), 0)
        caption = self.bot.photos[0]["caption"]
        for q in ("4K", "1080p", "720p", "480p"):
            self.assertIn(q, caption)

    async def test_8_bot_restart_after_notification_sent_still_edits_existing_notification(self):
        """8. Bot restart after notification sent -> subsequent quality or episode still edits the existing notification."""
        await engine.record_upload_event(FakeMedia("Restart Series S01E01 480p.mkv", unique="r_s1e1_480"))
        self.clock += timedelta(seconds=65)
        await engine.process_once(self.bot)
        self.assertEqual(len(self.bot.photos), 1)

        # Simulate bot restart: clear in-memory locks and run startup recovery
        engine._LOGICAL_LOCKS.clear()
        await engine.recover_pending_work(stale_minutes=0)

        # Upload a new quality for E01 and a new episode E02 after restart
        self.clock += timedelta(minutes=10)
        await engine.record_upload_event(FakeMedia("Restart Series S01E01 720p.mkv", unique="r_s1e1_720"))
        await engine.record_upload_event(FakeMedia("Restart Series S01E02 720p.mkv", unique="r_s1e2_720"))
        await engine.process_once(self.bot)

        # Still only 1 sent notification; existing notification was edited
        self.assertEqual(len(self.bot.photos), 1)
        self.assertEqual(len(self.bot.edits), 1)
        edited_caption = self.bot.edits[0]["caption"]
        self.assertIn("- Episode 01 – 480p, 720p", edited_caption)
        self.assertIn("- Episode 02 – 720p", edited_caption)

    async def test_9_channel_and_group_both_enabled_update_independently(self):
        """9. Channel and group both enabled -> both destination messages updated independently."""
        self.settings["group_enabled"] = True
        self.settings["group_id"] = "-100444555666"

        await engine.record_upload_event(FakeMedia("Dual Dest Movie 2026 720p.mkv", unique="dd_720"))
        self.clock += timedelta(seconds=65)
        await engine.process_once(self.bot)

        self.assertEqual(len(self.bot.photos), 2)
        batches = self.db[engine.BATCHES_COLLECTION].docs
        self.assertEqual(len(batches), 1)
        msg_ids = dict(batches[0]["message_ids"])
        self.assertIn("channel", msg_ids)
        self.assertIn("group", msg_ids)
        self.assertNotEqual(msg_ids["channel"], msg_ids["group"])

        # Upload 1080p later -> both channel and group messages edited with their own message_ids
        self.clock += timedelta(minutes=15)
        await engine.record_upload_event(FakeMedia("Dual Dest Movie 2026 1080p.mkv", unique="dd_1080"))
        await engine.process_once(self.bot)

        self.assertEqual(len(self.bot.photos), 2)
        self.assertEqual(len(self.bot.edits), 2)
        edited_by_msg_id = {e["message_id"]: e for e in self.bot.edits}
        self.assertIn(msg_ids["channel"], edited_by_msg_id)
        self.assertIn(msg_ids["group"], edited_by_msg_id)
        self.assertIn("1080p", edited_by_msg_id[msg_ids["channel"]]["caption"])
        self.assertIn("1080p", edited_by_msg_id[msg_ids["group"]]["caption"])

    async def test_10_failed_edit_or_retry_recovers_safely_without_duplicate_spam(self):
        """10. Failed edit or retry -> safe recovery without uncontrolled duplicate notifications."""
        await engine.record_upload_event(FakeMedia("Resilient Movie 2026 720p.mkv", unique="rm_720"))
        self.clock += timedelta(seconds=65)
        await engine.process_once(self.bot)
        self.assertEqual(len(self.bot.photos), 1)
        initial_msg_id = self.db[engine.BATCHES_COLLECTION].docs[0]["message_ids"]["channel"]

        # Part A: Transient network error on edit -> defers retry and edits on next cycle without sending duplicate message
        orig_edit = self.bot.edit_message_caption
        transient_calls = {"count": 0}

        async def flaky_edit(**kwargs):
            transient_calls["count"] += 1
            if transient_calls["count"] == 1:
                raise ConnectionError("Temporary connection reset during edit")
            return await orig_edit(**kwargs)

        self.bot.edit_message_caption = flaky_edit
        self.clock += timedelta(minutes=10)
        await engine.record_upload_event(FakeMedia("Resilient Movie 2026 1080p.mkv", unique="rm_1080"))

        # First attempt hits transient failure -> no new message sent
        await engine.process_once(self.bot)
        self.assertEqual(len(self.bot.photos), 1)
        self.assertEqual(len(self.bot.edits), 0)

        # Next cycle retries edit in-place and succeeds
        await engine.process_once(self.bot)
        self.assertEqual(len(self.bot.photos), 1)
        self.assertEqual(len(self.bot.edits), 1)
        self.assertEqual(self.bot.edits[0]["message_id"], initial_msg_id)
        self.assertIn("1080p", self.bot.edits[0]["caption"])

        # Part B: Permanent error (e.g., admin deleted the message in channel: MESSAGE_ID_INVALID)
        # -> safely sends one replacement notification and records its new message_id
        class MessageIdInvalid(Exception):
            pass

        deleted_once = {"triggered": False}

        async def deleted_msg_edit(**kwargs):
            if not deleted_once["triggered"]:
                deleted_once["triggered"] = True
                raise MessageIdInvalid("400 MESSAGE_ID_INVALID")
            return await orig_edit(**kwargs)

        self.bot.edit_message_caption = deleted_msg_edit
        self.clock += timedelta(minutes=10)
        await engine.record_upload_event(FakeMedia("Resilient Movie 2026 4K.mkv", unique="rm_4k"))
        await engine.process_once(self.bot)

        # One replacement notification sent with 4K included, and its new message_id is recorded on the batch
        self.assertEqual(len(self.bot.photos), 2)
        self.assertIn("4K", self.bot.photos[1]["caption"])
        new_msg_id = self.db[engine.BATCHES_COLLECTION].docs[0]["message_ids"]["channel"]
        self.assertNotEqual(new_msg_id, initial_msg_id)


if __name__ == "__main__":
    unittest.main()
