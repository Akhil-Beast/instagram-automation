"""Unit tests verifying publish_service, app, and main orchestration paths."""

import datetime
import os
import tempfile
import unittest
from unittest import mock

os.environ["DISABLE_AUTO_SCHEDULER"] = "1"

import app as web_app
import main as cli_main
import publish_service


class PublishServiceTests(unittest.TestCase):
    def test_active_slot_and_selection(self):
        morning = datetime.datetime(2026, 11, 27, 9, 30, tzinfo=publish_service.IST_TZ)
        night = datetime.datetime(2026, 11, 27, 23, 15, tzinfo=publish_service.IST_TZ)
        midday = datetime.datetime(2026, 11, 27, 15, 0, tzinfo=publish_service.IST_TZ)
        self.assertEqual(publish_service.active_slot(morning), "09:00 AM")
        self.assertEqual(publish_service.active_slot(night), "11:00 PM")
        self.assertIsNone(publish_service.active_slot(midday))

        records = [
            {"Video No.": "1", "Status": "Posted", "Scheduled Date": "2026-11-27", "Scheduled Time": "09:00 AM"},
            {"Video No.": "2", "Status": "Scheduled", "Scheduled Date": "2026-11-27", "Scheduled Time": "09:00 AM"},
            {"Video No.": "3", "Status": "Scheduled", "Scheduled Date": "2026-11-26", "Scheduled Time": "11:00 PM"},
        ]
        rec, mode = publish_service.select_target_record(records, morning)
        self.assertEqual((rec["Video No."], mode), ("2", "slot"))
        rec_exp, mode_exp = publish_service.select_target_record(records, midday, target_video_no="3")
        self.assertEqual((rec_exp["Video No."], mode_exp), ("3", "explicit"))
        future_first = [
            {"Video No.": "2", "Status": "Scheduled", "Scheduled Date": "2026-11-27", "Scheduled Time": "11:00 PM"},
            {"Video No.": "3", "Status": "Scheduled", "Scheduled Date": "2026-11-26", "Scheduled Time": "11:00 PM"},
        ]
        rec_over, mode_over = publish_service.select_target_record(future_first, midday)
        self.assertEqual((rec_over["Video No."], mode_over), ("3", "overdue"))

    def test_natural_sort_key(self):
        names = ["reel10.mp4", "reel2.mp4", "reel1.mp4"]
        self.assertEqual(sorted(names, key=cli_main.natural_sort_key), ["reel1.mp4", "reel2.mp4", "reel10.mp4"])

    def test_check_and_publish_post_with_affiliate_and_composition(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            vid_path = os.path.join(tmpdir, "clip1.mp4")
            comp_path = os.path.join(tmpdir, "clip1_comp.mp4")
            with open(vid_path, "wb") as f:
                f.write(b"video")
            with open(comp_path, "wb") as f:
                f.write(b"composite")

            fake_tracker = mock.MagicMock()
            fake_tracker.get_all_records.return_value = [
                {
                    "Video No.": "7",
                    "File Name": "clip1.mp4",
                    "Caption": "Lift heavy",
                    "Hashtags": "#gym",
                    "Topic": "Creatine",
                    "Status": "Scheduled",
                }
            ]
            fake_tracker.get_recent_promoted_products.return_value = []

            fake_pub = mock.MagicMock()
            fake_pub.publish_video.return_value = {
                "success": True,
                "post_id": "ig_123",
                "permalink": "https://instagram.com/reel/abc",
            }

            fake_aff = mock.MagicMock()
            fake_aff.products = []
            fake_aff.select_product.return_value = {
                "name": "Creatine Monohydrate",
                "asin": "B0001",
                "category": "Supplements",
                "price": "999",
                "amazon_url": "https://amazon.in/dp/B0001",
                "affiliate_url": "https://amazon.in/dp/B0001?tag=test",
            }
            fake_aff.generate_affiliate_caption.return_value = "Lift heavy + Creatine #gym"

            with mock.patch.object(publish_service, "Tracker", return_value=fake_tracker), \
                 mock.patch.object(publish_service, "Publisher", return_value=fake_pub), \
                 mock.patch.object(publish_service, "AffiliateManager", return_value=fake_aff), \
                 mock.patch.object(publish_service, "resolve_video_path", return_value=(vid_path, False)), \
                 mock.patch.object(publish_service, "prepare_composite_reel", return_value=(comp_path, True)):
                res = web_app.check_and_publish_post(force=True)

            self.assertTrue(res["success"])
            fake_aff.generate_affiliate_caption.assert_called_once()
            fake_pub.publish_video.assert_called_once_with(comp_path, "Lift heavy + Creatine #gym")
            fake_tracker.update_row_fields.assert_any_call(
                "7",
                {
                    "Status": "Published",
                    "Instagram Reel ID": "ig_123",
                    "Instagram URL": "https://instagram.com/reel/abc",
                    "Error": "",
                },
            )

    def test_analyze_and_schedule_all_calls_analyzer(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            sample = os.path.join(tmpdir, "reel1.mp4")
            with open(sample, "wb") as f:
                f.write(b"0" * 20000)
            fake_tracker = mock.MagicMock()
            fake_tracker.get_all_records.return_value = []
            fake_analyzer = mock.MagicMock()
            fake_analyzer.analyze_video.return_value = {
                "topic": "Deadlift",
                "caption": "Pull clean",
                "hashtags": "#deadlift",
            }
            with mock.patch.object(cli_main, "VIDEO_FOLDER", tmpdir), \
                 mock.patch.object(cli_main, "Tracker", return_value=fake_tracker), \
                 mock.patch.object(cli_main, "Analyzer", return_value=fake_analyzer), \
                 mock.patch.object(cli_main.time, "sleep"):
                cli_main.analyze_and_schedule_all(batch_limit=1)

            fake_analyzer.analyze_video.assert_called_once_with(sample)
            fake_tracker.add_video.assert_called_once()

    def test_duplicate_publish_cycle_skipped_when_locked(self):
        acquired = publish_service._publish_lock.acquire(blocking=False)
        self.assertTrue(acquired)
        try:
            res = publish_service.run_publish_cycle(force=True)
            self.assertFalse(res["success"])
            self.assertIn("already in progress", res["message"])
        finally:
            publish_service._publish_lock.release()

    def test_paused_records_are_skipped(self):
        now = datetime.datetime(2026, 12, 8, 23, 5, tzinfo=publish_service.IST_TZ)
        records = [
            {
                "Video No.": "166",
                "Status": "Paused",
                "Scheduled Date": "2026-12-08",
                "Scheduled Time": "11:00 PM",
            },
            {
                "Video No.": "198",
                "Status": "Scheduled",
                "Scheduled Date": "2026-12-08",
                "Scheduled Time": "11:00 PM",
            },
        ]
        rec, mode = publish_service.select_target_record(records, now)
        self.assertEqual((rec["Video No."], mode), ("198", "slot"))

    def test_resolve_video_path_with_leading_space(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            spaced_path = os.path.join(tmpdir, " (1).mp4")
            with open(spaced_path, "wb") as f:
                f.write(b"girls_reel")
            found_path, is_temp = publish_service.resolve_video_path(
                "(1).mp4", video_folder=tmpdir, allow_drive=False
            )
            self.assertEqual(found_path, spaced_path)
            self.assertFalse(is_temp)


if __name__ == "__main__":
    unittest.main()
