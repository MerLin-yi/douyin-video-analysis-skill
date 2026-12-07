import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np

import server


class LongVideoAndCacheTest(unittest.TestCase):
    def test_plan_windows_short_video_uses_single_full_window(self):
        windows = server._plan_transcription_windows(180.0, full_limit=600.0)
        self.assertEqual(windows, [(0.0, 180.0)])

    def test_plan_windows_long_video_returns_5_ordered_non_overlapping_windows(self):
        for duration in (2397.5, 3303.0):
            windows = server._plan_transcription_windows(duration, full_limit=600.0)
            self.assertEqual(len(windows), 5)
            total_len = 0.0
            prev_end = -1.0
            for start, end in windows:
                self.assertGreaterEqual(start, 0.0)
                self.assertLessEqual(end, duration)
                self.assertGreater(end, start)
                self.assertGreaterEqual(start, prev_end)
                prev_end = end
                total_len += (end - start)
            self.assertLessEqual(total_len, 220.0)

    def test_extract_item_cache_key_handles_video_note_and_shortlink(self):
        self.assertEqual(
            server._extract_item_cache_key("https://www.douyin.com/video/7712411734782315791?foo=1"),
            "video:7712411734782315791",
        )
        self.assertEqual(
            server._extract_item_cache_key("https://www.douyin.com/note/7700001112223334445"),
            "note:7700001112223334445",
        )
        self.assertIsNone(server._extract_item_cache_key("https://v.douyin.com/VG26Ng4sPvo/"))

    def test_lookup_cached_video_analysis_hits_and_resamples_frames(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_root = Path(tmp)
            aid = "abc12345"
            adir = cache_root / aid
            adir.mkdir(parents=True)
            (adir / "video.mp4").write_bytes(b"fake_mp4")
            (adir / "analysis.json").write_text(
                json.dumps(
                    {
                        "status": "ok",
                        "evidence": "full_media",
                        "analysis_id": aid,
                        "media_type": "douyin_video",
                        "title": "测试标题",
                        "canonical_url": "https://www.douyin.com/video/7712411734782315791",
                        "duration_seconds": 120.0,
                        "transcription": {"mode": "full", "segments": []},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            fake_frames = [{"timestamp_seconds": 10.0, "image_mime_type": "image/jpeg", "image_base64": "AA=="}]
            with (
                mock.patch.object(server, "CACHE_DIR", cache_root),
                mock.patch.object(server, "CACHE_INDEX_PATH", cache_root / "cache_index.json"),
                mock.patch.object(server, "_sample_video_frames", return_value=fake_frames) as m_sample,
            ):
                res = server._lookup_cached_video_analysis(
                    "https://www.douyin.com/video/7712411734782315791", "brief"
                )
                self.assertIsNotNone(res)
                self.assertTrue(res["cache_hit"])
                self.assertEqual(res["analysis_id"], aid)
                self.assertEqual(res["frames"], fake_frames)
                m_sample.assert_called_once()
                # 确认已回填 cache_index.json
                self.assertTrue((cache_root / "cache_index.json").is_file())

    def test_lookup_cached_video_analysis_handles_corrupt_or_missing_safely(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_root = Path(tmp)
            index_path = cache_root / "cache_index.json"
            index_path.write_text("{broken_json", encoding="utf-8")
            with (
                mock.patch.object(server, "CACHE_DIR", cache_root),
                mock.patch.object(server, "CACHE_INDEX_PATH", index_path),
            ):
                self.assertIsNone(
                    server._lookup_cached_video_analysis("https://www.douyin.com/video/123456", "standard")
                )

    def test_transcribe_audio_long_video_offsets_segment_timestamps(self):
        class FakeWhisper:
            def transcribe(self, audio, **kwargs):
                segs = [SimpleNamespace(start=1.2, end=3.4, text="测试句子")]
                info = SimpleNamespace(language="zh", language_probability=0.98)
                return segs, info

        fake_audio = np.ones(16_000, dtype=np.float32)
        with (
            mock.patch.object(server, "_get_whisper", return_value=FakeWhisper()),
            mock.patch.object(server, "_decode_audio_window", return_value=fake_audio),
        ):
            res = server._transcribe_audio(Path("dummy.mp4"), 2400.0, full_limit=600.0)
            self.assertEqual(res["mode"], "sampled_windows")
            self.assertEqual(len(res["sampled_windows"]), 5)
            self.assertEqual(len(res["segments"]), 5)
            # 最后一个窗口应包含结尾偏移（2400 - 45 = 2355）
            self.assertAlmostEqual(res["segments"][-1]["start"], 2356.2, places=2)

    def test_inspect_moment_rejects_path_traversal(self):
        import asyncio
        for bad_id in ("../etc", "..\\..\\Windows", "abc/def", "not-hex-id"):
            res = asyncio.run(server.inspect_moment(bad_id, 10.0, 2))
            payload = json.loads(res[0])
            self.assertEqual(payload["status"], "invalid_input")

    def test_extract_url_candidates_handles_all_formats_and_deduplicates(self):
        self.assertEqual(
            server._extract_url_candidates(
                [
                    {"src": "https://a.example.com/1.mp4"},
                    {"url": "https://a.example.com/1.mp4"},
                    {"uri": "https://b.example.com/2.mp4"},
                    {"src": "$undefined"},
                ]
            ),
            ["https://a.example.com/1.mp4", "https://b.example.com/2.mp4"],
        )
        self.assertEqual(
            server._extract_url_candidates(
                {"urlList": ["https://c.example.com/a.jpg", "$undefined"], "uri": "https://c.example.com/a.jpg"}
            ),
            ["https://c.example.com/a.jpg"],
        )

    def test_parse_pace_f_aweme_detail_and_extract_live_and_static_notes(self):
        live_payload = {
            "awemeId": "7714557493188771963",
            "aweme": {
                "detail": {
                    "desc": "实况测试",
                    "images": [
                        {
                            "width": 1744,
                            "height": 1308,
                            "urlList": ["https://img.example.com/1.webp"],
                            "clipType": 5,
                            "livePhotoType": 1,
                            "video": {
                                "duration": 3009,
                                "playAddr": [{"src": "https://vod.example.com/clip1.mp4"}],
                            },
                        },
                        {
                            "width": 1080,
                            "height": 1920,
                            "urlList": ["https://img.example.com/2.webp"],
                            "clipType": "$undefined",
                            "livePhotoType": "$undefined",
                        },
                    ],
                    "music": {
                        "title": "测试原声",
                        "author": "作者A",
                        "isOriginal": True,
                        "duration": 286,
                        "playUrl": {"urlList": ["https://music.example.com/bgm.mp3"]},
                    },
                }
            },
        }
        inner = "7:" + json.dumps(["$", "$L9", None, live_payload], ensure_ascii=False)
        script = f"self.__pace_f.push([1,{json.dumps(inner, ensure_ascii=False)}])"
        detail = server._parse_pace_f_aweme_detail([script], "7714557493188771963")
        self.assertIsNotNone(detail)
        assets = server._extract_note_assets_from_detail(detail)
        self.assertEqual(len(assets["images"]), 2)
        self.assertTrue(assets["images"][0]["is_live_photo"])
        self.assertAlmostEqual(assets["images"][0]["clip_duration_seconds"], 3.009, places=3)
        self.assertFalse(assets["images"][1]["is_live_photo"])
        self.assertIsNone(assets["images"][1]["clip_type"])
        self.assertEqual(assets["music"]["title"], "测试原声")
        self.assertEqual(assets["music"]["audio_urls"], ["https://music.example.com/bgm.mp3"])

    def test_inspect_moment_supports_live_photo_note_timeline(self):
        import asyncio
        with tempfile.TemporaryDirectory() as tmp:
            cache_root = Path(tmp)
            aid = "0123456789abcdef0123456789abcdef"
            adir = cache_root / aid
            (adir / "live_clips").mkdir(parents=True)
            clip2 = adir / "live_clips" / "clip_02.mp4"
            clip2.write_bytes(b"fake_mp4")
            (adir / "analysis.json").write_text(
                json.dumps(
                    {
                        "status": "ok",
                        "analysis_id": aid,
                        "media_type": "douyin_image_note",
                        "note_subtype": "live_photo",
                        "live_clips": [
                            {"slide_index": 0, "timeline_start": 0.0, "timeline_end": 3.0, "duration_seconds": 3.0, "clip_file": "live_clips/clip_01.mp4"},
                            {"slide_index": 1, "timeline_start": 3.0, "timeline_end": 6.0, "duration_seconds": 3.0, "clip_file": "live_clips/clip_02.mp4"},
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            fake_frames = [{"timestamp_seconds": 1.5, "image_mime_type": "image/jpeg", "image_base64": "AA=="}]
            with (
                mock.patch.object(server, "CACHE_DIR", cache_root),
                mock.patch.object(server, "_sample_video_frames", return_value=fake_frames) as m_sample,
            ):
                res = asyncio.run(server.inspect_moment(aid, 4.5, 3))
                payload = json.loads(res[0])
                self.assertEqual(payload["status"], "ok")
                self.assertEqual(payload["slide_index"], 1)
                self.assertAlmostEqual(payload["clip_timestamp_seconds"], 1.5, places=2)
                self.assertAlmostEqual(payload["frames"][0]["timestamp_seconds"], 4.5, places=2)
                m_sample.assert_called_once()

    def test_live_note_frame_sampling_never_exceeds_inline_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            adir = Path(tmp)
            clips_dir = adir / "live_clips"
            clips_dir.mkdir(parents=True)
            clips = []
            for idx in range(10):
                cpath = clips_dir / f"clip_{idx + 1:02d}.mp4"
                cpath.write_bytes(b"fake")
                clips.append(
                    {
                        "slide_index": idx,
                        "timeline_start": idx * 3.0,
                        "duration_seconds": 3.0,
                        "clip_file": f"live_clips/clip_{idx + 1:02d}.mp4",
                    }
                )

            def fake_sample(clip_path, slide_index, timeline_start, clip_duration, frame_count):
                return [
                    {
                        "slide_index": slide_index,
                        "frame_role": f"r{i}",
                        "clip_timestamp_seconds": float(i),
                        "timestamp_seconds": timeline_start + i,
                        "image_mime_type": "image/jpeg",
                        "image_base64": "AA==",
                    }
                    for i in range(frame_count)
                ]

            with mock.patch.object(server, "_sample_live_clip_frames", side_effect=fake_sample):
                for detail, expected_limit in (("brief", 8), ("standard", 12), ("detailed", 20)):
                    frames, slide_cnt = server._sample_live_note_frames_from_cache(clips, adir, detail)
                    self.assertLessEqual(len(frames), expected_limit)
                    self.assertEqual(len(frames), expected_limit)
                    self.assertGreater(slide_cnt, 0)

                # 3 clips under standard (budget 12) should get 3 frames each = 9
                frames_small, slide_cnt_small = server._sample_live_note_frames_from_cache(
                    clips[:3], adir, "standard"
                )
                self.assertEqual(len(frames_small), 9)
                self.assertEqual(slide_cnt_small, 3)

    def test_live_note_cache_misses_when_upgrading_detail_and_hits_when_downgrading(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_root = Path(tmp)
            aid = "fedcba9876543210fedcba9876543210"
            adir = cache_root / aid
            (adir / "live_clips").mkdir(parents=True)
            clips = []
            for idx in range(4):
                (adir / "live_clips" / f"clip_{idx + 1:02d}.mp4").write_bytes(b"fake")
                clips.append(
                    {
                        "slide_index": idx,
                        "timeline_start": idx * 3.0,
                        "duration_seconds": 3.0,
                        "clip_file": f"live_clips/clip_{idx + 1:02d}.mp4",
                    }
                )
            (adir / "analysis.json").write_text(
                json.dumps(
                    {
                        "status": "ok",
                        "evidence": "partial_media",
                        "analysis_id": aid,
                        "media_type": "douyin_image_note",
                        "note_subtype": "live_photo",
                        "cache_schema_version": server.NOTE_CACHE_SCHEMA_VERSION,
                        "canonical_url": "https://www.douyin.com/note/7714557493188771963",
                        "media": {
                            "image_count": 19,
                            "live_clip_count": 19,
                            "downloaded_clip_count": 4,
                            "returned_frame_count": 8,
                        },
                        "live_clips": clips,
                        "limitations": ["old line", "second line"],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            fake_2 = [
                {
                    "slide_index": 0,
                    "frame_role": "start",
                    "clip_timestamp_seconds": 0.1,
                    "timestamp_seconds": 0.1,
                    "image_mime_type": "image/jpeg",
                    "image_base64": "AA==",
                },
                {
                    "slide_index": 0,
                    "frame_role": "end",
                    "clip_timestamp_seconds": 2.9,
                    "timestamp_seconds": 2.9,
                    "image_mime_type": "image/jpeg",
                    "image_base64": "AA==",
                },
            ]
            with (
                mock.patch.object(server, "CACHE_DIR", cache_root),
                mock.patch.object(server, "CACHE_INDEX_PATH", cache_root / "cache_index.json"),
                mock.patch.object(server, "_sample_live_clip_frames", return_value=fake_2),
            ):
                # Upgrading to detailed (needs 19 clips, cache only has 4) must miss
                self.assertIsNone(
                    server._lookup_cached_video_analysis(
                        "https://www.douyin.com/note/7714557493188771963", "detailed"
                    )
                )
                # Brief (needs 4 clips) hits and refreshes returned_frame_count
                hit = server._lookup_cached_video_analysis(
                    "https://www.douyin.com/note/7714557493188771963", "brief"
                )
                self.assertIsNotNone(hit)
                self.assertTrue(hit["cache_hit"])
                self.assertEqual(hit["media"]["returned_frame_count"], 8)

    def test_analyze_downloaded_note_audio_handles_instrumental_safely(self):
        with tempfile.TemporaryDirectory() as tmp:
            audio_path = Path(tmp) / "audio.mp3"
            audio_path.write_bytes(b"fake_mp3")
            music_meta = {"title": "纯音乐", "author": "作者", "is_original": False, "duration_seconds": 12.0}
            with (
                mock.patch.object(server, "_probe_media_duration", return_value=12.0),
                mock.patch.object(server, "_transcribe_audio", side_effect=RuntimeError("no speech")),
            ):
                audio_info, trans = server._analyze_downloaded_note_audio(audio_path, 12345, music_meta)
                self.assertTrue(audio_info["available"])
                self.assertFalse(audio_info["has_speech"])
                self.assertEqual(trans["mode"], "instrumental_or_no_speech")
                self.assertEqual(trans["segments"], [])


if __name__ == "__main__":
    unittest.main()
