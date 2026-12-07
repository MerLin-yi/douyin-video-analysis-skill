"""Public Douyin media analysis MCP server.

The service opens a fresh, non-persistent Chromium context for each request.
It never reads a browser profile or stores cookies. Public video streams and
image-note assets are captured from the page and used only in a temporary
workspace.
"""

from __future__ import annotations

import asyncio
import base64
import gc
import io
import json
import math
import os
import re
import shutil
import threading
import uuid
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import av
import cv2
import numpy as np
from faster_whisper import WhisperModel
from mcp.server.fastmcp import FastMCP, Image
from playwright.sync_api import BrowserContext, Page, sync_playwright


SERVICE_NAME = "douyin-video-service"
BASE_DIR = Path(__file__).resolve().parent
CACHE_DIR = BASE_DIR / "analysis_cache"
MAX_SHARE_TEXT_LENGTH = 8_000
MAX_MEDIA_BYTES = 350 * 1024 * 1024
MAX_ANALYSIS_SECONDS = 60 * 60
LONG_VIDEO_FULL_TRANSCRIBE_MAX_SECONDS = float(
    os.environ.get("DOUYIN_FULL_TRANSCRIBE_MAX_SECONDS", "600")
)
LONG_VIDEO_OPENING_SECONDS = 60.0
LONG_VIDEO_MIDDLE_WINDOW_SECONDS = 35.0
LONG_VIDEO_CLOSING_SECONDS = 45.0
MAX_NOTE_IMAGE_BYTES = 40 * 1024 * 1024
MAX_NOTE_IMAGES = 20
NOTE_INLINE_IMAGE_BUDGET = {"brief": 8, "standard": 12, "detailed": MAX_NOTE_IMAGES}
NOTE_LIVE_DOWNLOAD_LIMIT = {"brief": 4, "standard": 8, "detailed": MAX_NOTE_IMAGES}
NOTE_LIVE_SLIDE_LIMIT = {"brief": 4, "standard": 6, "detailed": 10}
NOTE_AUDIO_FULL_TRANSCRIBE_MAX_SECONDS = float(
    os.environ.get("DOUYIN_NOTE_AUDIO_FULL_TRANSCRIBE_MAX_SECONDS", "90")
)
NOTE_CACHE_SCHEMA_VERSION = 2
CACHE_INDEX_PATH = CACHE_DIR / "cache_index.json"
DOUYIN_ITEM_ID_PATTERN = re.compile(r"/(video|note)/(\d+)")
DOUYIN_URL_PATTERN = re.compile(
    r"https?://(?:v\.douyin\.com|(?:www\.)?douyin\.com)(?:/[^\s<>'\"]*)?",
    re.IGNORECASE,
)
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/142.0.0.0 Safari/537.36"
)

mcp = FastMCP(
    SERVICE_NAME,
    host="127.0.0.1",
    port=8002,
    instructions=(
        "Use analyze_douyin when the user supplies a public Douyin video or "
        "image-note share link. Use inspect_moment only after a successful "
        "video analysis identifies a timestamp that needs closer visual "
        "inspection. Never request cookies, tokens, login state, or browser "
        "profiles."
    ),
)

_whisper_model: WhisperModel | None = None
_cache_lock = threading.Lock()
ANALYSIS_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")


def _extract_public_douyin_url(share_text: str) -> str:
    if not isinstance(share_text, str) or not share_text.strip():
        raise ValueError("Provide a Douyin share link or the share text containing one.")
    if len(share_text) > MAX_SHARE_TEXT_LENGTH:
        raise ValueError("Share text is too long; provide the message containing the link.")

    match = DOUYIN_URL_PATTERN.search(share_text)
    if not match:
        raise ValueError("No public v.douyin.com or douyin.com link was found.")

    url = match.group(0).rstrip("，。！？；：）】》,.!?;:) ]}")
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("The extracted link is not a valid HTTP(S) URL.")
    hostname = parsed.hostname.lower()
    if hostname != "douyin.com" and not hostname.endswith(".douyin.com"):
        raise ValueError("Only public Douyin links are accepted.")
    return url


def _find_chromium() -> str:
    candidates = [
        os.environ.get("DOUYIN_CHROME_PATH"),
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return candidate
    raise RuntimeError("Chrome or Edge was not found.")


def _get_whisper() -> WhisperModel:
    global _whisper_model
    if _whisper_model is None:
        _whisper_model = WhisperModel(
            os.environ.get("DOUYIN_WHISPER_MODEL", "base"),
            device="cpu",
            compute_type="int8",
        )
    return _whisper_model


def _page_metadata(page: Page) -> dict[str, Any]:
    metadata = page.evaluate(
        """() => {
            const content = name => document.querySelector(`meta[property="${name}"], meta[name="${name}"]`)?.content || null;
            return {
                title: document.title || null,
                canonical_url: document.querySelector('link[rel="canonical"]')?.href || location.href,
                description: content('og:description') || content('description'),
                og_title: content('og:title'),
                og_image: content('og:image'),
            };
        }"""
    )
    return metadata if isinstance(metadata, dict) else {}


def _clean_ssr_value(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, str) and value.strip() in {"", "$undefined", "undefined", "null"}:
        return None
    return value


def _extract_url_candidates(raw: Any) -> list[str]:
    urls: list[str] = []
    seen: set[str] = set()

    def add(candidate: Any) -> None:
        cleaned = _clean_ssr_value(candidate)
        if not isinstance(cleaned, str):
            return
        s = cleaned.strip()
        if not s.startswith(("http://", "https://")):
            return
        if s not in seen:
            seen.add(s)
            urls.append(s)

    if isinstance(raw, str):
        add(raw)
    elif isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                add(item.get("src") or item.get("url") or item.get("uri"))
            else:
                add(item)
    elif isinstance(raw, dict):
        for key in ("urlList", "url_list"):
            val = raw.get(key)
            if isinstance(val, list):
                for item in val:
                    if isinstance(item, dict):
                        add(item.get("src") or item.get("url") or item.get("uri"))
                    else:
                        add(item)
        add(raw.get("uri") or raw.get("src") or raw.get("url"))

    return urls


def _parse_pace_f_aweme_detail(
    script_texts: list[str],
    expected_item_id: str | None = None,
) -> dict[str, Any] | None:
    def find_detail(obj: Any) -> dict[str, Any] | None:
        if isinstance(obj, dict):
            aid = _clean_ssr_value(obj.get("awemeId") or obj.get("aweme_id"))
            aweme_obj = obj.get("aweme")
            if isinstance(aweme_obj, dict) and (expected_item_id is None or str(aid or "") == expected_item_id):
                detail = aweme_obj.get("detail")
                if isinstance(detail, dict):
                    return detail
                if "images" in aweme_obj or "music" in aweme_obj:
                    return aweme_obj
            if (
                aid is not None
                and (expected_item_id is None or str(aid) == expected_item_id)
                and ("images" in obj or "music" in obj)
            ):
                return obj
            for value in obj.values():
                hit = find_detail(value)
                if hit is not None:
                    return hit
        elif isinstance(obj, list):
            for value in obj:
                hit = find_detail(value)
                if hit is not None:
                    return hit
        return None

    for text in script_texts:
        if not isinstance(text, str) or "__pace_f.push" not in text:
            continue
        match = re.search(r"self\.__pace_f\.push\(\[\d+,\s*(\".*\")\s*\]\)", text, re.S)
        if not match:
            continue
        try:
            inner = json.loads(match.group(1))
        except Exception:
            continue
        if not isinstance(inner, str):
            continue
        colon = inner.find(":")
        if colon == -1:
            continue
        try:
            payload = json.loads(inner[colon + 1 :])
        except Exception:
            continue
        detail = find_detail(payload)
        if isinstance(detail, dict):
            return detail
    return None


def _extract_note_assets_from_detail(detail: dict[str, Any]) -> dict[str, Any]:
    raw_images = detail.get("images") or []
    images: list[dict[str, Any]] = []
    if isinstance(raw_images, list):
        for index, item in enumerate(raw_images):
            if not isinstance(item, dict):
                continue
            source_urls = _extract_url_candidates(item.get("urlList") or item.get("url_list"))
            video_obj = item.get("video")
            live_video_urls: list[str] = []
            clip_duration_seconds: float | None = None
            if isinstance(video_obj, dict):
                live_video_urls = _extract_url_candidates(
                    video_obj.get("playAddr") or video_obj.get("play_addr")
                )
                raw_dur = _clean_ssr_value(video_obj.get("duration"))
                if isinstance(raw_dur, (int, float)) and raw_dur > 0:
                    clip_duration_seconds = round(
                        float(raw_dur) / 1000.0 if raw_dur > 60 else float(raw_dur),
                        3,
                    )
            width = _clean_ssr_value(item.get("width")) or 0
            height = _clean_ssr_value(item.get("height")) or 0
            images.append(
                {
                    "index": index,
                    "width": int(width),
                    "height": int(height),
                    "source_urls": source_urls,
                    "source_url": source_urls[0] if source_urls else None,
                    "is_live_photo": bool(live_video_urls),
                    "clip_type": _clean_ssr_value(item.get("clipType") or item.get("clip_type")),
                    "live_photo_type": _clean_ssr_value(
                        item.get("livePhotoType") or item.get("live_photo_type")
                    ),
                    "live_video_urls": live_video_urls,
                    "clip_duration_seconds": clip_duration_seconds,
                }
            )

    music_obj = detail.get("music")
    audio_urls: list[str] = []
    music_duration: float | None = None
    music_title: str | None = None
    music_author: str | None = None
    is_original: bool | None = None
    if isinstance(music_obj, dict):
        music_title = _clean_ssr_value(music_obj.get("title") or music_obj.get("musicName"))
        music_author = _clean_ssr_value(music_obj.get("author") or music_obj.get("ownerNickname"))
        raw_orig = _clean_ssr_value(music_obj.get("isOriginal"))
        if isinstance(raw_orig, bool):
            is_original = raw_orig
        raw_mdur = _clean_ssr_value(music_obj.get("duration"))
        if isinstance(raw_mdur, (int, float)) and raw_mdur > 0:
            music_duration = round(
                float(raw_mdur) / 1000.0 if raw_mdur > 7200 else float(raw_mdur),
                3,
            )
        audio_urls = _extract_url_candidates(music_obj.get("playUrl") or music_obj.get("play_url"))

    if not audio_urls and isinstance(detail.get("video"), dict):
        top_urls = _extract_url_candidates(
            detail["video"].get("playAddr") or detail["video"].get("play_addr")
        )
        audio_urls = [
            u for u in top_urls if any(k in u.lower() for k in (".mp3", ".m4a", "ies-music"))
        ]

    return {
        "images": images,
        "music": {
            "title": music_title,
            "author": music_author,
            "is_original": is_original,
            "duration_seconds": music_duration,
            "audio_urls": audio_urls,
        },
        "desc": _clean_ssr_value(detail.get("desc")),
    }


def _capture_public_page(url: str):
    playwright = sync_playwright().start()
    browser = None
    context = None
    try:
        browser = playwright.chromium.launch(
            headless=True,
            executable_path=_find_chromium(),
            args=[
                "--disable-blink-features=AutomationControlled",
                "--autoplay-policy=no-user-gesture-required",
            ],
        )
        context = browser.new_context(
            user_agent=USER_AGENT,
            locale="zh-CN",
            viewport={"width": 1440, "height": 900},
        )
        page = context.new_page()
        media_urls: dict[str, str] = {}
        captured_live_videos: list[str] = []
        media_type = "video"

        def remember_media(response) -> None:
            content_type = (response.headers.get("content-type") or "").lower()
            if response.status not in {200, 206}:
                return
            media_url = response.url
            lower_url = media_url.lower()
            if content_type.startswith("audio/") or any(
                k in lower_url for k in ("ies-music", ".mp3", ".m4a")
            ):
                media_urls.setdefault("note_audio", media_url)
                return
            if not content_type.startswith("video/"):
                return
            if "douyinvod.com" not in media_url:
                return
            if media_url not in captured_live_videos:
                captured_live_videos.append(media_url)
            if "media-video" in media_url:
                media_urls["video"] = media_url
            elif "media-audio" in media_url:
                media_urls["audio"] = media_url
            else:
                # Current public players may serve a muxed progressive MP4
                # without the legacy media-video/media-audio URL markers.
                media_urls["media"] = media_url

        page.on("response", remember_media)
        page.goto(url, wait_until="domcontentloaded", timeout=45_000)
        try:
            page.wait_for_function(
                """() => {
                    if (location.pathname.includes('/note/')) {
                        const hasSsrDetail = Array.from(document.querySelectorAll('script')).some(s => {
                            const t = s.textContent || '';
                            return t.includes('__pace_f.push') && t.includes('awemeId');
                        });
                        if (hasSsrDetail) return true;
                        return Array.from(document.querySelectorAll('img')).some(image => {
                            const source = image.currentSrc || image.src || '';
                            return source.includes('biz_tag=aweme_images')
                                && image.naturalWidth >= 600
                                && image.naturalHeight >= 600;
                        });
                    }
                    return Array.from(document.querySelectorAll('video')).some(
                        video => Number.isFinite(video.duration)
                            && video.duration > 1
                            && video.readyState >= 2
                    );
                }""",
                timeout=35_000,
            )
        except Exception:
            # Capture whatever remains available so the final error can be
            # specific: playable-video failure versus image-note failure.
            pass
        # 条件早退轮询：最多等 4 秒，每 250ms 检查一次媒体是否已就绪
        for _ in range(16):
            if "/note/" in urlparse(page.url).path:
                ready = page.evaluate(
                    """() => {
                        const hasSsrDetail = Array.from(document.querySelectorAll('script')).some(s => {
                            const t = s.textContent || '';
                            return t.includes('__pace_f.push') && t.includes('awemeId');
                        });
                        if (hasSsrDetail) return true;
                        return Array.from(document.querySelectorAll('img')).some(i => (i.currentSrc || i.src || '').includes('biz_tag=aweme_images') && i.naturalWidth >= 600);
                    }"""
                )
                if ready:
                    break
            elif ("video" in media_urls and "audio" in media_urls) or ("media" in media_urls):
                break
            page.wait_for_timeout(250)

        if page.url and "/note/" in urlparse(page.url).path:
            media_type = "douyin_image_note"

        ssr_note_assets: dict[str, Any] | None = None
        if media_type == "douyin_image_note":
            pace_scripts = page.evaluate(
                """() => Array.from(document.querySelectorAll('script'))
                    .map(s => s.textContent || '')
                    .filter(t => t.includes('__pace_f.push') && t.includes('awemeId'))"""
            )
            item_key = _extract_item_cache_key(page.url)
            expected_id = item_key.split(":", 1)[1] if item_key else None
            if isinstance(pace_scripts, list):
                detail = _parse_pace_f_aweme_detail(pace_scripts, expected_id)
                if isinstance(detail, dict):
                    parsed_assets = _extract_note_assets_from_detail(detail)
                    if parsed_assets.get("images"):
                        ssr_note_assets = parsed_assets

        note_images = page.evaluate(
            """() => {
                const seen = new Set();
                const images = [];
                for (const image of document.querySelectorAll('img')) {
                    const raw = image.currentSrc || image.src || image.getAttribute('data-src') || '';
                    if (!raw || !raw.includes('biz_tag=aweme_images')) continue;
                    if (image.naturalWidth < 600 || image.naturalHeight < 600) continue;
                    const url = new URL(raw, location.href);
                    const assetKey = `${url.origin}${url.pathname}`;
                    if (seen.has(assetKey)) continue;
                    seen.add(assetKey);
                    images.push({
                        source_url: url.href,
                        asset_key: assetKey,
                        width: image.naturalWidth,
                        height: image.naturalHeight
                    });
                }
                return images;
            }"""
        )
        if not isinstance(note_images, list):
            note_images = []

        if media_type != "douyin_image_note":
            page.evaluate(
                """() => {
                    const videos = Array.from(document.querySelectorAll('video'));
                    const video = videos.find(item => Number.isFinite(item.duration) && item.duration > 1);
                    if (video) {
                        video.muted = true;
                        video.play().catch(() => {});
                    }
                }"""
            )
            # 若媒体流已截获则直接继续，否则每 250ms 轮询最多 2.5 秒
            for _ in range(10):
                if ("video" in media_urls and "audio" in media_urls) or ("media" in media_urls):
                    break
                page.wait_for_timeout(250)
        videos = page.locator("video").evaluate_all(
            """videos => videos.map((video, index) => ({
                index,
                duration: video.duration,
                width: video.videoWidth,
                height: video.videoHeight,
                readyState: video.readyState,
                currentSrc: video.currentSrc || ''
            }))"""
        )
        video = next(
            (
                item
                for item in videos
                if isinstance(item.get("duration"), (int, float))
                and item["duration"] > 1
                and item.get("readyState", 0) >= 2
            ),
            None,
        )

        metadata = _page_metadata(page)
        if media_type == "douyin_image_note" and (ssr_note_assets is not None or note_images):
            if ssr_note_assets is not None:
                final_images = ssr_note_assets["images"]
                music_meta = dict(ssr_note_assets["music"])
                if not music_meta.get("audio_urls"):
                    fallback_audio = media_urls.get("note_audio")
                    if not fallback_audio:
                        for vitem in videos:
                            csrc = vitem.get("currentSrc") or ""
                            if any(k in csrc.lower() for k in ("ies-music", ".mp3", ".m4a")):
                                fallback_audio = csrc
                                break
                    if fallback_audio:
                        music_meta["audio_urls"] = [fallback_audio]
                if not metadata.get("description") and ssr_note_assets.get("desc"):
                    metadata["description"] = ssr_note_assets["desc"]
            else:
                final_images = [
                    {
                        "index": idx,
                        "width": int(im.get("width") or 0),
                        "height": int(im.get("height") or 0),
                        "source_urls": [im["source_url"]] if im.get("source_url") else [],
                        "source_url": im.get("source_url"),
                        "is_live_photo": False,
                        "clip_type": None,
                        "live_photo_type": None,
                        "live_video_urls": [],
                        "clip_duration_seconds": None,
                    }
                    for idx, im in enumerate(note_images)
                ]
                fallback_audio = media_urls.get("note_audio")
                music_meta = {
                    "title": None,
                    "author": None,
                    "is_original": None,
                    "duration_seconds": None,
                    "audio_urls": [fallback_audio] if fallback_audio else [],
                }

            live_clip_count = sum(1 for item in final_images if item.get("is_live_photo"))
            note_subtype = "live_photo" if live_clip_count > 0 else "static_image"
            metadata.update(
                {
                    "media_type": media_type,
                    "note_subtype": note_subtype,
                    "page_url": page.url,
                    "image_count": len(final_images),
                    "live_clip_count": live_clip_count,
                    "images": final_images,
                    "music": music_meta,
                    "width": int(final_images[0].get("width") or 0),
                    "height": int(final_images[0].get("height") or 0),
                }
            )
        elif video is not None:
            current_src = video.get("currentSrc")
            if isinstance(current_src, str) and "douyinvod.com" in current_src:
                media_urls.setdefault("video", current_src)
            if "video" in media_urls and "audio" in media_urls:
                media_urls.pop("media", None)
                media_urls["combined"] = False
            elif "media" in media_urls or "video" in media_urls:
                combined_url = media_urls.get("media") or media_urls["video"]
                media_urls = {
                    "video": combined_url,
                    "audio": combined_url,
                    "combined": True,
                }
            else:
                raise RuntimeError(
                    "The public page exposed a playable video but no downloadable "
                    "media stream."
                )
            metadata.update(
                {
                    "media_type": "douyin_video",
                    "page_url": page.url,
                    "duration_seconds": round(float(video["duration"]), 3),
                    "width": int(video.get("width") or 0),
                    "height": int(video.get("height") or 0),
                    "media_urls": media_urls,
                }
            )
        elif page.url and "/note/" in urlparse(page.url).path:
            raise RuntimeError(
                "The public image note loaded, but it did not expose a large "
                "biz_tag=aweme_images image."
            )
        else:
            raise RuntimeError("The public page did not expose playable media.")
        return playwright, browser, context, page, metadata
    except Exception:
        if context is not None:
            context.close()
        if browser is not None:
            browser.close()
        playwright.stop()
        raise


def _download_media(
    context: BrowserContext,
    page_url: str,
    media_url: str,
    destination: Path,
) -> int:
    response = context.request.get(
        media_url,
        headers={
            "Referer": page_url,
            "Origin": "https://www.douyin.com",
        },
        timeout=180_000,
    )
    if response.status >= 400:
        raise RuntimeError(
            f"Media download failed with HTTP {response.status}: {response.text()[:200]}"
        )
    body = response.body()
    if not body:
        raise RuntimeError("The public page returned an empty media stream.")
    if len(body) > MAX_MEDIA_BYTES:
        raise RuntimeError(
            f"Media stream exceeds the {MAX_MEDIA_BYTES // 1024 // 1024} MB limit."
        )
    destination.write_bytes(body)
    return len(body)


def _download_first_available(
    context: BrowserContext,
    page_url: str,
    urls: list[str],
    destination: Path,
) -> int:
    last_error: Exception | None = None
    for candidate in urls:
        if not isinstance(candidate, str) or not candidate:
            continue
        try:
            return _download_media(context, page_url, candidate, destination)
        except Exception as err:
            last_error = err
            destination.unlink(missing_ok=True)
    if last_error is not None:
        raise last_error
    raise RuntimeError("No downloadable media URL was available.")


def _probe_media_duration(path: Path, is_audio: bool = False) -> float | None:
    try:
        with av.open(str(path), mode="r") as container:
            if is_audio and container.streams.audio:
                stream = container.streams.audio[0]
            elif not is_audio and container.streams.video:
                stream = container.streams.video[0]
            else:
                stream = None
            if stream is not None and stream.duration and stream.time_base:
                dur = float(stream.duration * stream.time_base)
                if dur > 0:
                    return round(dur, 3)
            if container.duration and container.duration > 0:
                return round(float(container.duration) / av.time_base, 3)
    except Exception:
        pass
    if not is_audio:
        cap = cv2.VideoCapture(str(path))
        try:
            if cap.isOpened():
                fps = cap.get(cv2.CAP_PROP_FPS) or 0.0
                frames = cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0.0
                if fps > 0 and frames > 0:
                    return round(float(frames / fps), 3)
        finally:
            cap.release()
    return None


def _sample_live_clip_frames(
    clip_path: Path,
    slide_index: int,
    timeline_start: float,
    clip_duration: float,
    frame_count: int,
) -> list[dict[str, Any]]:
    capture = cv2.VideoCapture(str(clip_path))
    if not capture.isOpened():
        return []
    try:
        dur = max(0.2, float(clip_duration))
        if frame_count <= 2:
            ratios = [(0.05, "start"), (0.95, "end")]
        else:
            ratios = [(0.05, "start"), (0.50, "mid"), (0.95, "end")]
        frames: list[dict[str, Any]] = []
        for ratio, role in ratios:
            local_ts = min(max(0.0, dur * ratio), max(0.0, dur - 0.05))
            capture.set(cv2.CAP_PROP_POS_MSEC, local_ts * 1000.0)
            ok, frame = capture.read()
            if not ok or frame is None:
                continue
            encoded = _frame_jpeg(frame, max_longest_side=1_600, quality=88)
            frames.append(
                {
                    "slide_index": slide_index,
                    "frame_role": role,
                    "clip_timestamp_seconds": round(local_ts, 2),
                    "timestamp_seconds": round(timeline_start + local_ts, 2),
                    "image_mime_type": "image/jpeg",
                    "image_base64": base64.b64encode(encoded).decode("ascii"),
                }
            )
        return frames
    finally:
        capture.release()


def _sample_live_note_frames_from_cache(
    clip_records: list[dict[str, Any]],
    analysis_dir: Path,
    detail: Literal["brief", "standard", "detailed"],
) -> tuple[list[dict[str, Any]], int]:
    max_budget = NOTE_INLINE_IMAGE_BUDGET[detail]
    inline_slide_limit = NOTE_LIVE_SLIDE_LIMIT[detail]
    target_clips = [c for c in clip_records if isinstance(c.get("clip_file"), str)]
    if not target_clips:
        return [], 0
    selected = target_clips[:inline_slide_limit]
    per_clip_frames = 3 if len(selected) * 3 <= max_budget else 2
    sampled: list[dict[str, Any]] = []
    for rec in selected:
        clip_path = analysis_dir / rec["clip_file"]
        if not clip_path.is_file():
            continue
        sampled.extend(
            _sample_live_clip_frames(
                clip_path,
                int(rec["slide_index"]),
                float(rec["timeline_start"]),
                float(rec["duration_seconds"]),
                per_clip_frames,
            )
        )
    sampled = sampled[:max_budget]
    sampled_slides_count = len({int(f["slide_index"]) for f in sampled})
    return sampled, sampled_slides_count


def _prepare_live_note_clips(
    context: BrowserContext,
    page_url: str,
    image_records: list[dict[str, Any]],
    analysis_dir: Path,
    detail: Literal["brief", "standard", "detailed"],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], float]:
    max_download = NOTE_LIVE_DOWNLOAD_LIMIT[detail]
    max_budget = NOTE_INLINE_IMAGE_BUDGET[detail]
    clips_dir = analysis_dir / "live_clips"
    clips_dir.mkdir(parents=True, exist_ok=True)
    clip_records: list[dict[str, Any]] = []
    static_frames: list[dict[str, Any]] = []
    timeline_cursor = 0.0

    for idx, record in enumerate(image_records[:max_download]):
        live_urls = record.get("live_video_urls") or []
        if live_urls:
            clip_rel = f"live_clips/clip_{idx + 1:02d}.mp4"
            clip_path = analysis_dir / clip_rel
            try:
                byte_count = _download_first_available(context, page_url, live_urls, clip_path)
            except Exception:
                clip_path.unlink(missing_ok=True)
                continue
            probed_dur = _probe_media_duration(clip_path, is_audio=False)
            clip_dur = probed_dur or float(record.get("clip_duration_seconds") or 2.5)
            t_start = round(timeline_cursor, 3)
            t_end = round(timeline_cursor + clip_dur, 3)
            timeline_cursor = t_end
            clip_records.append(
                {
                    "slide_index": idx,
                    "width": int(record.get("width") or 0),
                    "height": int(record.get("height") or 0),
                    "duration_seconds": round(clip_dur, 3),
                    "timeline_start": t_start,
                    "timeline_end": t_end,
                    "video_bytes": byte_count,
                    "clip_file": clip_rel,
                }
            )
        else:
            img_urls = record.get("source_urls") or (
                [record["source_url"]] if record.get("source_url") else []
            )
            if not img_urls:
                continue
            tmp_path = analysis_dir / f"static_slide_{idx + 1:02d}.bin"
            try:
                _download_first_available(context, page_url, img_urls, tmp_path)
                frame = cv2.imdecode(np.frombuffer(tmp_path.read_bytes(), dtype=np.uint8), cv2.IMREAD_COLOR)
                if frame is not None:
                    encoded = _frame_jpeg(frame, max_longest_side=1_600, quality=88)
                    static_frames.append(
                        {
                            "slide_index": idx,
                            "frame_role": "static",
                            "clip_timestamp_seconds": 0.0,
                            "timestamp_seconds": round(timeline_cursor, 2),
                            "image_mime_type": "image/jpeg",
                            "image_base64": base64.b64encode(encoded).decode("ascii"),
                        }
                    )
            except Exception:
                pass
            finally:
                tmp_path.unlink(missing_ok=True)

    if not clip_records and not static_frames:
        raise RuntimeError("No live-photo clips or static images could be downloaded from the note.")

    sampled_frames, _ = _sample_live_note_frames_from_cache(clip_records, analysis_dir, detail)
    all_frames = sampled_frames + static_frames
    all_frames.sort(key=lambda item: (item["slide_index"], item["timestamp_seconds"]))
    all_frames = all_frames[:max_budget]
    return clip_records, all_frames, round(timeline_cursor, 3)


def _download_note_audio(
    context: BrowserContext,
    page_url: str,
    music_meta: dict[str, Any] | None,
    analysis_dir: Path,
) -> tuple[Path | None, int, dict[str, Any] | None]:
    if not isinstance(music_meta, dict):
        return None, 0, None
    audio_urls = music_meta.get("audio_urls") or []
    if not audio_urls:
        return None, 0, None
    audio_path = analysis_dir / "audio.mp3"
    try:
        audio_bytes = _download_first_available(context, page_url, audio_urls, audio_path)
        return audio_path, audio_bytes, None
    except Exception as err:
        audio_path.unlink(missing_ok=True)
        return (
            None,
            0,
            {
                "available": False,
                "title": music_meta.get("title"),
                "author": music_meta.get("author"),
                "is_original": music_meta.get("is_original"),
                "duration_seconds": music_meta.get("duration_seconds"),
                "error": str(err),
            },
        )


def _analyze_downloaded_note_audio(
    audio_path: Path | None,
    audio_bytes: int,
    music_meta: dict[str, Any] | None,
    download_error_info: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    if download_error_info is not None:
        return download_error_info, None
    if audio_path is None or not audio_path.is_file() or not isinstance(music_meta, dict):
        return None, None

    probed_dur = _probe_media_duration(audio_path, is_audio=True)
    duration = probed_dur or float(music_meta.get("duration_seconds") or 0.0)
    transcription: dict[str, Any]
    if duration <= 0.5:
        transcription = {
            "mode": "none",
            "language": None,
            "language_probability": 0.0,
            "sampled_windows": [],
            "segments": [],
        }
    else:
        try:
            transcription = _transcribe_audio(
                audio_path,
                duration,
                full_limit=NOTE_AUDIO_FULL_TRANSCRIBE_MAX_SECONDS,
            )
        except Exception:
            transcription = {
                "mode": "instrumental_or_no_speech",
                "language": None,
                "language_probability": 0.0,
                "sampled_windows": [],
                "segments": [],
            }

    has_speech = bool(transcription.get("segments"))
    audio_info = {
        "available": True,
        "title": music_meta.get("title"),
        "author": music_meta.get("author"),
        "is_original": music_meta.get("is_original"),
        "duration_seconds": round(duration, 2) if duration else None,
        "audio_bytes": audio_bytes,
        "has_speech": has_speech,
        "audio_file": audio_path.name,
    }
    return audio_info, transcription


def _prepare_note_images(
    context: BrowserContext,
    page_url: str,
    image_records: list[dict[str, Any]],
    destination_dir: Path,
    max_images: int,
) -> list[dict[str, Any]]:
    prepared: list[dict[str, Any]] = []
    for index, record in enumerate(image_records[:max_images]):
        candidate_urls = record.get("source_urls") or (
            [record["source_url"]] if isinstance(record.get("source_url"), str) and record.get("source_url") else []
        )
        if not candidate_urls:
            continue
        original_path = destination_dir / f"note_image_{index + 1:02d}.bin"
        try:
            byte_count = _download_first_available(
                context,
                page_url,
                candidate_urls,
                original_path,
            )
            if byte_count > MAX_NOTE_IMAGE_BYTES:
                raise RuntimeError(
                    f"Note image exceeds the {MAX_NOTE_IMAGE_BYTES // 1024 // 1024} MB limit."
                )
            frame = cv2.imdecode(
                np.frombuffer(original_path.read_bytes(), dtype=np.uint8),
                cv2.IMREAD_COLOR,
            )
            if frame is None:
                continue
            encoded = _frame_jpeg(
                frame,
                max_longest_side=2_400,
                quality=92,
            )
            height, width = frame.shape[:2]
            prepared.append(
                {
                    "index": len(prepared),
                    "width": width,
                    "height": height,
                    "image_mime_type": "image/jpeg",
                    "image_base64": base64.b64encode(encoded).decode("ascii"),
                }
            )
        finally:
            original_path.unlink(missing_ok=True)
    if not prepared:
        raise RuntimeError("No public note image could be decoded.")
    return prepared


def _plan_transcription_windows(
    duration_seconds: float,
    full_limit: float = LONG_VIDEO_FULL_TRANSCRIBE_MAX_SECONDS,
) -> list[tuple[float, float]]:
    duration = max(0.0, float(duration_seconds))
    if duration <= full_limit:
        return [(0.0, duration)]

    windows: list[tuple[float, float]] = [
        (0.0, min(LONG_VIDEO_OPENING_SECONDS, duration))
    ]
    closing_start = max(LONG_VIDEO_OPENING_SECONDS, duration - LONG_VIDEO_CLOSING_SECONDS)
    middle_span = closing_start - LONG_VIDEO_OPENING_SECONDS
    if middle_span >= LONG_VIDEO_MIDDLE_WINDOW_SECONDS:
        for idx in range(1, 4):
            center = LONG_VIDEO_OPENING_SECONDS + middle_span * (idx / 4.0)
            w_start = max(LONG_VIDEO_OPENING_SECONDS, center - LONG_VIDEO_MIDDLE_WINDOW_SECONDS / 2.0)
            w_end = min(closing_start, w_start + LONG_VIDEO_MIDDLE_WINDOW_SECONDS)
            if w_end - w_start >= 1.0 and (not windows or w_start >= windows[-1][1]):
                windows.append((round(w_start, 2), round(w_end, 2)))
    if closing_start < duration and (not windows or closing_start >= windows[-1][1]):
        windows.append((round(closing_start, 2), round(duration, 2)))
    return windows


def _decode_audio(path: Path) -> np.ndarray:
    """Decode audio without relying on the system FFmpeg executable."""
    resampler = av.AudioResampler(format="s16", layout="mono", rate=16_000)
    raw_audio = io.BytesIO()
    with av.open(str(path), mode="r") as container:
        for frame in container.decode(audio=0):
            frame.pts = None
            for resampled in resampler.resample(frame):
                raw_audio.write(resampled.to_ndarray())
    del resampler
    gc.collect()
    values = np.frombuffer(raw_audio.getbuffer(), dtype=np.int16)
    return values.astype(np.float32) / 32768.0


def _decode_audio_window(
    path: Path,
    start_seconds: float,
    end_seconds: float,
) -> np.ndarray:
    """Decode only [start_seconds, end_seconds] using PyAV seek to avoid full-file decode."""
    resampler = av.AudioResampler(format="s16", layout="mono", rate=16_000)
    raw_audio = io.BytesIO()
    with av.open(str(path), mode="r") as container:
        if not container.streams.audio:
            raise RuntimeError("No audio stream found in media file.")
        stream = container.streams.audio[0]
        time_base = float(stream.time_base) if stream.time_base else 0.0
        if start_seconds > 1.0:
            try:
                seek_target = int(max(0.0, start_seconds - 1.0) * av.time_base)
                container.seek(seek_target, backward=True, any_frame=False)
            except Exception:
                pass
        for frame in container.decode(audio=0):
            pts_sec = float(frame.pts * time_base) if frame.pts is not None and time_base > 0 else None
            if pts_sec is not None:
                if pts_sec < start_seconds:
                    continue
                if pts_sec > end_seconds:
                    break
            frame.pts = None
            for resampled in resampler.resample(frame):
                raw_audio.write(resampled.to_ndarray())
    del resampler
    gc.collect()
    values = np.frombuffer(raw_audio.getbuffer(), dtype=np.int16)
    return values.astype(np.float32) / 32768.0


def _transcribe_audio(
    path: Path,
    duration_seconds: float,
    full_limit: float = LONG_VIDEO_FULL_TRANSCRIBE_MAX_SECONDS,
) -> dict[str, Any]:
    if duration_seconds > MAX_ANALYSIS_SECONDS:
        raise RuntimeError("The video is longer than the one-hour transcription limit.")

    windows = _plan_transcription_windows(duration_seconds, full_limit=full_limit)
    if len(windows) == 1 and windows[0][0] == 0.0 and duration_seconds <= full_limit:
        audio = _decode_audio(path)
        if audio.size < 16_000:
            raise RuntimeError("The downloaded audio is too short to transcribe.")

        segments, info = _get_whisper().transcribe(
            audio,
            language="zh",
            beam_size=5,
            vad_filter=True,
            condition_on_previous_text=True,
        )
        transcript = []
        for segment in segments:
            spoken = segment.text.strip()
            if spoken:
                transcript.append(
                    {
                        "start": round(float(segment.start), 2),
                        "end": round(float(segment.end), 2),
                        "text": spoken,
                    }
                )
        return {
            "mode": "full",
            "language": info.language,
            "language_probability": round(float(info.language_probability), 4),
            "sampled_windows": [[0.0, round(duration_seconds, 2)]],
            "segments": transcript,
        }

    # 长视频分段采样转写降级，避免突破 300 秒超时
    transcript = []
    detected_language = "zh"
    lang_probs: list[float] = []
    sampled_audio_seconds = 0.0
    whisper = _get_whisper()
    for w_start, w_end in windows:
        audio = _decode_audio_window(path, w_start, w_end)
        if audio.size < 8_000:
            continue
        sampled_audio_seconds += audio.size / 16_000.0
        segments, info = whisper.transcribe(
            audio,
            language="zh",
            beam_size=2,
            vad_filter=True,
            condition_on_previous_text=False,
        )
        detected_language = getattr(info, "language", None) or detected_language
        lang_probs.append(float(getattr(info, "language_probability", 0.0)))
        for segment in segments:
            spoken = segment.text.strip()
            if spoken:
                transcript.append(
                    {
                        "start": round(w_start + float(segment.start), 2),
                        "end": round(w_start + float(segment.end), 2),
                        "text": spoken,
                    }
                )
    if not transcript and sampled_audio_seconds < 1.0:
        raise RuntimeError("The downloaded audio is too short to transcribe.")
    transcript.sort(key=lambda item: (item["start"], item["end"]))
    avg_prob = round(sum(lang_probs) / len(lang_probs), 4) if lang_probs else 0.0
    return {
        "mode": "sampled_windows",
        "language": detected_language,
        "language_probability": avg_prob,
        "sampled_windows": [[round(s, 2), round(e, 2)] for s, e in windows],
        "sampled_audio_seconds": round(sampled_audio_seconds, 2),
        "segments": transcript,
    }


def _frame_jpeg(
    frame: np.ndarray,
    max_longest_side: int = 1_600,
    quality: int = 86,
) -> bytes:
    height, width = frame.shape[:2]
    longest = max(width, height)
    if longest > max_longest_side:
        scale = max_longest_side / longest
        frame = cv2.resize(
            frame,
            (max(1, round(width * scale)), max(1, round(height * scale))),
            interpolation=cv2.INTER_AREA,
        )
    success, encoded = cv2.imencode(
        ".jpg",
        frame,
        [cv2.IMWRITE_JPEG_QUALITY, quality],
    )
    if not success:
        raise RuntimeError("Could not encode a sampled video frame.")
    return encoded.tobytes()


def _sample_video_frames(
    video_path: Path,
    duration_seconds: float,
    count: int,
    center_seconds: float | None = None,
) -> list[dict[str, Any]]:
    capture = cv2.VideoCapture(str(video_path))
    if not capture.isOpened():
        raise RuntimeError("Could not open the downloaded video stream.")
    try:
        if center_seconds is None:
            timestamps = [
                duration_seconds * (0.03 + (0.94 * index / max(1, count - 1)))
                for index in range(count)
            ]
        else:
            safe_center = min(max(float(center_seconds), 0.0), max(0.0, duration_seconds - 0.05))
            interval = 0.35
            timestamps = [
                min(
                    max(0.0, safe_center + (index - (count - 1) / 2) * interval),
                    duration_seconds - 0.05,
                )
                for index in range(count)
            ]

        frames = []
        for timestamp in timestamps:
            capture.set(cv2.CAP_PROP_POS_MSEC, timestamp * 1000)
            success, frame = capture.read()
            if not success or frame is None:
                continue
            encoded = _frame_jpeg(frame)
            frames.append(
                {
                    "timestamp_seconds": round(timestamp, 2),
                    "image_mime_type": "image/jpeg",
                    "image_base64": base64.b64encode(encoded).decode("ascii"),
                }
            )
        if not frames:
            raise RuntimeError("No visual frames could be decoded from the video.")
        return frames
    finally:
        capture.release()


def _write_json(path: Path, value: dict[str, Any]) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _extract_item_cache_key(url: str) -> str | None:
    if not isinstance(url, str) or not url.strip():
        return None
    try:
        parsed = urlparse(url.strip())
    except Exception:
        return None
    match = DOUYIN_ITEM_ID_PATTERN.search(parsed.path or "")
    if not match:
        return None
    return f"{match.group(1)}:{match.group(2)}"


def _normalize_cache_url(url: str) -> str:
    try:
        parsed = urlparse(url.strip())
        return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}{parsed.path}".rstrip("/")
    except Exception:
        return url.strip()


def _load_cache_index() -> dict[str, str]:
    if not CACHE_INDEX_PATH.is_file():
        return {}
    try:
        data = _read_json(CACHE_INDEX_PATH)
        return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_cache_index(index: dict[str, str]) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    tmp_path = CACHE_DIR / f"cache_index.{uuid.uuid4().hex}.tmp"
    _write_json(tmp_path, index)
    os.replace(tmp_path, CACHE_INDEX_PATH)


def _register_cache_entry(analysis_id: str, urls: list[str | None]) -> None:
    with _cache_lock:
        index = _load_cache_index()
        changed = False
        for raw_url in urls:
            if not isinstance(raw_url, str) or not raw_url.strip():
                continue
            norm = _normalize_cache_url(raw_url)
            if norm and index.get(norm) != analysis_id:
                index[norm] = analysis_id
                changed = True
            item_key = _extract_item_cache_key(raw_url)
            if item_key and index.get(item_key) != analysis_id:
                index[item_key] = analysis_id
                changed = True
        if changed:
            _save_cache_index(index)


def _lookup_cached_video_analysis(
    url: str,
    detail: Literal["brief", "standard", "detailed"],
) -> dict[str, Any] | None:
    with _cache_lock:
        index = _load_cache_index()
    candidates: list[str] = []
    item_key = _extract_item_cache_key(url)
    norm = _normalize_cache_url(url)
    if item_key and item_key in index:
        candidates.append(index[item_key])
    if norm and norm in index and index[norm] not in candidates:
        candidates.append(index[norm])

    # 若索引尚未建立，扫描已有成功分析目录按 canonical_url 匹配并回填索引
    if not candidates and CACHE_DIR.is_dir():
        for entry in CACHE_DIR.iterdir():
            if not entry.is_dir():
                continue
            meta_file = entry / "analysis.json"
            if not meta_file.is_file():
                continue
            try:
                meta = _read_json(meta_file)
            except Exception:
                continue
            canon = meta.get("canonical_url")
            mtype = meta.get("media_type")
            is_supported_cache = mtype == "douyin_video" or (
                mtype == "douyin_image_note"
                and int(meta.get("cache_schema_version") or 0) >= NOTE_CACHE_SCHEMA_VERSION
                and meta.get("note_subtype") == "live_photo"
            )
            if not is_supported_cache or not isinstance(canon, str):
                continue
            if (item_key and _extract_item_cache_key(canon) == item_key) or _normalize_cache_url(canon) == norm:
                candidates.append(entry.name)
                _register_cache_entry(entry.name, [url, canon])
                break

    frame_count = {"brief": 4, "standard": 8, "detailed": 12}[detail]
    for analysis_id in candidates:
        analysis_dir = CACHE_DIR / analysis_id
        meta_file = analysis_dir / "analysis.json"
        if not meta_file.is_file():
            continue
        try:
            cached = _read_json(meta_file)
            mtype = cached.get("media_type")
            if mtype == "douyin_video":
                video_path = analysis_dir / "video.mp4"
                if not video_path.is_file():
                    continue
                duration = float(cached["duration_seconds"])
                frames = _sample_video_frames(video_path, duration, frame_count)
                result = {
                    key: value
                    for key, value in cached.items()
                    if key not in {"frame_timestamps", "image_dimensions"}
                }
                result["frames"] = frames
                result["cache_hit"] = True
                return result
            if (
                mtype == "douyin_image_note"
                and int(cached.get("cache_schema_version") or 0) >= NOTE_CACHE_SCHEMA_VERSION
                and cached.get("note_subtype") == "live_photo"
            ):
                clip_records = cached.get("live_clips") or []
                media_meta = cached.get("media") if isinstance(cached.get("media"), dict) else {}
                total_live = int(media_meta.get("live_clip_count") or len(clip_records))
                downloaded = int(media_meta.get("downloaded_clip_count") or len(clip_records))
                needed = min(total_live, NOTE_LIVE_DOWNLOAD_LIMIT[detail]) if total_live > 0 else 0
                if downloaded < needed:
                    continue
                frames, _ = _sample_live_note_frames_from_cache(clip_records, analysis_dir, detail)
                if not frames:
                    continue
                result = {
                    key: value
                    for key, value in cached.items()
                    if key not in {"frame_timestamps", "image_dimensions"}
                }
                sampled_slides = sorted({int(f["slide_index"]) for f in frames})
                trans = cached.get("transcription") if isinstance(cached.get("transcription"), dict) else None
                audio_sampled = bool(trans and trans.get("mode") == "sampled_windows")
                all_live_sampled = len(sampled_slides) >= total_live and total_live > 0
                result["evidence"] = (
                    "full_media" if (all_live_sampled and not audio_sampled) else "partial_media"
                )
                media_copy = dict(media_meta)
                media_copy["returned_frame_count"] = len(frames)
                result["media"] = media_copy
                total_images = int(media_copy.get("image_count") or total_live)
                old_limits = list(cached.get("limitations") or [])
                first_limit = (
                    f"Live-photo note: {total_images} total slides ({total_live} live clips); "
                    f"downloaded {downloaded} clips and inlined {len(frames)} frames "
                    f"across slides {sampled_slides}. Use inspect_moment(analysis_id, timestamp_seconds) "
                    "to inspect any cached slide clip in closer detail."
                )
                result["limitations"] = [first_limit, *old_limits[1:]] if old_limits else [first_limit]
                result["frames"] = frames
                result["cache_hit"] = True
                return result
        except Exception:
            continue
    return None


def _as_mcp_evidence(result: dict[str, Any], max_images: int) -> list[str | Image]:
    serializable = dict(result)
    images: list[Image] = []
    visible_count = 0
    for evidence_key in ("frames", "images"):
        raw_items = serializable.get(evidence_key)
        if not isinstance(raw_items, list):
            continue
        visible_items: list[dict[str, Any]] = []
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            visible_items.append(
                {key: value for key, value in item.items() if key != "image_base64"}
            )
            encoded = item.get("image_base64")
            if visible_count >= max_images or not isinstance(encoded, str):
                continue
            try:
                images.append(Image(data=base64.b64decode(encoded), format="jpeg"))
                visible_count += 1
            except (ValueError, TypeError):
                continue
        serializable[evidence_key] = visible_items
    return [json.dumps(serializable, ensure_ascii=False), *images]


def _analyze_share_text(
    share_text: str,
    detail: Literal["brief", "standard", "detailed"],
) -> dict[str, Any]:
    url = _extract_public_douyin_url(share_text)
    cached_result = _lookup_cached_video_analysis(url, detail)
    if cached_result is not None:
        return cached_result
    count = {"brief": 4, "standard": 8, "detailed": 12}[detail]
    note_image_count = {"brief": 4, "standard": 10, "detailed": MAX_NOTE_IMAGES}[detail]
    analysis_id = uuid.uuid4().hex
    analysis_dir = CACHE_DIR / analysis_id
    analysis_dir.mkdir(parents=True, exist_ok=True)

    playwright = browser = context = None
    try:
        playwright, browser, context, _page, metadata = _capture_public_page(url)
        media_type = metadata.get("media_type")
        if media_type == "douyin_image_note":
            raw_note_images = metadata.pop("images", [])
            music_meta = metadata.pop("music", None)
            note_subtype = metadata.get("note_subtype") or "static_image"
            if note_subtype == "live_photo":
                live_clips, live_frames, total_live_duration = _prepare_live_note_clips(
                    context,
                    metadata["page_url"],
                    raw_note_images,
                    analysis_dir,
                    detail,
                )
                note_images = []
            else:
                live_clips = []
                live_frames = []
                total_live_duration = 0.0
                note_images = _prepare_note_images(
                    context,
                    metadata["page_url"],
                    raw_note_images,
                    analysis_dir,
                    note_image_count,
                )
            audio_path, note_audio_bytes, note_audio_err = _download_note_audio(
                context,
                metadata["page_url"],
                music_meta,
                analysis_dir,
            )
        else:
            raw_note_images = []
            note_images = []
            duration = float(metadata["duration_seconds"])
            media_urls = metadata.pop("media_urls")
            video_path = analysis_dir / "video.mp4"
            audio_path = analysis_dir / "audio.mp4"
            video_bytes = _download_media(
                context,
                metadata["page_url"],
                media_urls["video"],
                video_path,
            )
            if media_urls.get("combined"):
                audio_path = video_path
                audio_bytes = video_bytes
            else:
                audio_bytes = _download_media(
                    context,
                    metadata["page_url"],
                    media_urls["audio"],
                    audio_path,
                )
    except Exception:
        shutil.rmtree(analysis_dir, ignore_errors=True)
        raise
    finally:
        if context is not None:
            context.close()
        if browser is not None:
            browser.close()
        if playwright is not None:
            playwright.stop()

    try:
        if media_type == "douyin_image_note":
            audio_info, note_transcription = _analyze_downloaded_note_audio(
                audio_path,
                note_audio_bytes,
                music_meta,
                note_audio_err,
            )
            total_images = int(metadata.get("image_count") or len(raw_note_images))
            if note_subtype == "live_photo":
                live_clip_count = int(metadata.get("live_clip_count") or len(live_clips))
                sampled_slides = sorted({f["slide_index"] for f in live_frames})
                audio_sampled = bool(
                    note_transcription and note_transcription.get("mode") == "sampled_windows"
                )
                all_live_sampled = len(sampled_slides) >= live_clip_count and live_clip_count > 0
                evidence_level = (
                    "full_media" if (all_live_sampled and not audio_sampled) else "partial_media"
                )
                limitations = [
                    f"Live-photo note: {total_images} total slides ({live_clip_count} live clips); "
                    f"downloaded {len(live_clips)} clips and inlined {len(live_frames)} frames "
                    f"across slides {sampled_slides}. Use inspect_moment(analysis_id, timestamp_seconds) "
                    "to inspect any cached slide clip in closer detail.",
                    "On-screen text is supplied visually to the model; no OCR text index is generated.",
                ]
                if audio_sampled and note_transcription is not None:
                    limitations.insert(
                        1,
                        f"Audio track ({audio_info.get('duration_seconds')}s) transcribed via sampled windows "
                        f"{note_transcription.get('sampled_windows')} to avoid MCP timeout.",
                    )
                elif not (audio_info and audio_info.get("available")):
                    limitations.append("No audio track could be downloaded for this live-photo note.")
                elif audio_info and not audio_info.get("has_speech"):
                    limitations.append(
                        "Audio track is present and analyzed, but no clear spoken speech was detected "
                        "(likely background music or ambient sound)."
                    )

                image_summary = [
                    {
                        "index": im.get("index"),
                        "width": im.get("width"),
                        "height": im.get("height"),
                        "is_live_photo": bool(im.get("is_live_photo")),
                        "clip_duration_seconds": im.get("clip_duration_seconds"),
                    }
                    for im in raw_note_images
                ]
                result = {
                    "status": "ok",
                    "evidence": evidence_level,
                    "analysis_id": analysis_id,
                    "media_type": media_type,
                    "note_subtype": "live_photo",
                    "title": metadata.get("og_title") or metadata.get("title"),
                    "description": metadata.get("description"),
                    "canonical_url": metadata.get("canonical_url"),
                    "duration_seconds": round(total_live_duration, 2),
                    "dimensions": {
                        "width": metadata.get("width"),
                        "height": metadata.get("height"),
                    },
                    "media": {
                        "image_count": total_images,
                        "live_clip_count": live_clip_count,
                        "downloaded_clip_count": len(live_clips),
                        "returned_frame_count": len(live_frames),
                        "browser": "fresh non-persistent Chromium context",
                        "cookies_used": False,
                    },
                    "images": image_summary,
                    "live_clips": live_clips,
                    "audio": audio_info or {"available": False},
                    "transcription": note_transcription,
                    "frames": live_frames,
                    "limitations": limitations,
                }
                cache_record = {
                    key: value
                    for key, value in result.items()
                    if key != "frames"
                }
                cache_record["cache_schema_version"] = NOTE_CACHE_SCHEMA_VERSION
                cache_record["frame_timestamps"] = [
                    frame["timestamp_seconds"] for frame in live_frames
                ]
                _write_json(analysis_dir / "analysis.json", cache_record)
                _register_cache_entry(
                    analysis_id,
                    [url, metadata.get("page_url"), metadata.get("canonical_url")],
                )
                return result

            limitations = [
                "Image text is supplied visually to the model; no OCR is generated.",
            ]
            if audio_info and audio_info.get("available"):
                if not audio_info.get("has_speech"):
                    limitations.insert(
                        0,
                        "Audio track is present and analyzed, but no clear spoken speech was detected "
                        "(likely background music or ambient sound).",
                    )
            else:
                limitations.insert(0, "No audio track is present in this image note.")
            result = {
                "status": "ok",
                "evidence": "full_image",
                "analysis_id": analysis_id,
                "media_type": media_type,
                "note_subtype": "static_image",
                "title": metadata.get("og_title") or metadata.get("title"),
                "description": metadata.get("description"),
                "canonical_url": metadata.get("canonical_url"),
                "dimensions": {
                    "width": metadata.get("width"),
                    "height": metadata.get("height"),
                },
                "media": {
                    "image_count": total_images,
                    "returned_image_count": len(note_images),
                    "browser": "fresh non-persistent Chromium context",
                    "cookies_used": False,
                },
                "images": note_images,
                "audio": audio_info or {"available": False},
                "transcription": note_transcription,
                "limitations": limitations,
            }
            cache_record = {
                key: value
                for key, value in result.items()
                if key != "images"
            }
            cache_record["cache_schema_version"] = NOTE_CACHE_SCHEMA_VERSION
            cache_record["image_dimensions"] = [
                {"width": image["width"], "height": image["height"]}
                for image in note_images
            ]
            _write_json(analysis_dir / "analysis.json", cache_record)
            return result

        transcription = _transcribe_audio(audio_path, duration)
        frames = _sample_video_frames(video_path, duration, count)
        is_sampled = transcription.get("mode") == "sampled_windows"
        limitations = [
            "On-screen text is supplied as visual frames for the model to inspect.",
            "No OCR text index is generated unless a later inspect_moment request is needed.",
        ]
        if is_sampled:
            limitations.insert(
                0,
                f"Long-video downgrade active: transcribed sampled audio windows {transcription.get('sampled_windows')} "
                f"({transcription.get('sampled_audio_seconds')}s of {round(duration, 2)}s) to avoid MCP timeout; "
                "use inspect_moment for specific timestamps.",
            )
        result = {
            "status": "ok",
            "evidence": "partial_media" if is_sampled else "full_media",
            "analysis_id": analysis_id,
            "media_type": media_type,
            "title": metadata.get("og_title") or metadata.get("title"),
            "description": metadata.get("description"),
            "canonical_url": metadata.get("canonical_url"),
            "duration_seconds": round(duration, 2),
            "dimensions": {
                "width": metadata.get("width"),
                "height": metadata.get("height"),
            },
            "media": {
                "video_bytes": video_bytes,
                "audio_bytes": audio_bytes,
                "browser": "fresh non-persistent Chromium context",
                "cookies_used": False,
            },
            "transcription": transcription,
            "frames": frames,
            "limitations": limitations,
        }
        cache_record = {
            key: value
            for key, value in result.items()
            if key != "frames"
        }
        cache_record["frame_timestamps"] = [
            frame["timestamp_seconds"] for frame in frames
        ]
        _write_json(analysis_dir / "analysis.json", cache_record)
        _register_cache_entry(analysis_id, [url, metadata.get("page_url"), metadata.get("canonical_url")])
        return result
    except Exception:
        shutil.rmtree(analysis_dir, ignore_errors=True)
        raise


def _get_video_info_sync(url: str) -> str:
    playwright = browser = context = None
    try:
        playwright, browser, context, _page, metadata = _capture_public_page(url)
        metadata.pop("media_urls", None)
        if isinstance(metadata.get("music"), dict):
            metadata["music"] = {
                key: val
                for key, val in metadata["music"].items()
                if key != "audio_urls"
            }
        if isinstance(metadata.get("images"), list):
            metadata["images"] = [
                {
                    key: val
                    for key, val in item.items()
                    if key not in {"source_urls", "live_video_urls"}
                }
                for item in metadata["images"]
                if isinstance(item, dict)
            ]
        return json.dumps(metadata, ensure_ascii=False, indent=2)
    except Exception as error:
        return json.dumps({"status": "error", "error": str(error)}, ensure_ascii=False)
    finally:
        if context is not None:
            context.close()
        if browser is not None:
            browser.close()
        if playwright is not None:
            playwright.stop()


@mcp.tool()
async def get_video_info(url: str) -> str:
    """Return public Douyin video or image-note metadata without media download."""
    return await asyncio.to_thread(_get_video_info_sync, url)


@mcp.tool()
async def analyze_douyin(
    share_text: str,
    detail: Literal["brief", "standard", "detailed"] = "standard",
) -> Any:
    """Analyze a public Douyin video or image note as visual/temporal evidence."""
    try:
        result = await asyncio.to_thread(_analyze_share_text, share_text, detail)
        max_images = (
            NOTE_INLINE_IMAGE_BUDGET[detail]
            if result.get("media_type") == "douyin_image_note"
            else {"brief": 4, "standard": 8, "detailed": 12}[detail]
        )
        return _as_mcp_evidence(
            result,
            max_images,
        )
    except ValueError as error:
        return [
            json.dumps(
                {"status": "invalid_input", "error": str(error)},
                ensure_ascii=False,
            )
        ]
    except Exception as error:
        return [
            json.dumps(
                {
                    "status": "analysis_failed",
                    "error": str(error),
                    "cookies_used": False,
                },
                ensure_ascii=False,
            )
        ]


@mcp.tool()
async def analyze_video(url: str) -> Any:
    """Compatibility alias for analyze_douyin (videos and image notes)."""
    return await analyze_douyin(url, "standard")


@mcp.tool()
async def inspect_moment(
    analysis_id: str,
    timestamp_seconds: float,
    frame_count: int = 3,
) -> Any:
    """Return close visual samples around a timestamp from a prior analysis."""
    if not analysis_id.strip():
        return [
            json.dumps(
                {"status": "invalid_input", "error": "analysis_id is required."},
                ensure_ascii=False,
            )
        ]
    if not math.isfinite(timestamp_seconds) or timestamp_seconds < 0:
        return [
            json.dumps(
                {
                    "status": "invalid_input",
                    "error": "timestamp_seconds must be non-negative.",
                },
                ensure_ascii=False,
            )
        ]
    if not 1 <= frame_count <= 8:
        return [
            json.dumps(
                {
                    "status": "invalid_input",
                    "error": "frame_count must be between 1 and 8.",
                },
                ensure_ascii=False,
            )
        ]

    clean_id = analysis_id.strip()
    if not ANALYSIS_ID_PATTERN.fullmatch(clean_id):
        return [
            json.dumps(
                {"status": "invalid_input", "error": "Invalid analysis_id format."},
                ensure_ascii=False,
            )
        ]

    cache_root = CACHE_DIR.resolve()
    analysis_dir = (cache_root / clean_id).resolve()
    if not analysis_dir.is_relative_to(cache_root):
        return [
            json.dumps(
                {"status": "invalid_input", "error": "Invalid analysis_id path."},
                ensure_ascii=False,
            )
        ]
    metadata_path = analysis_dir / "analysis.json"
    video_path = analysis_dir / "video.mp4"
    if not metadata_path.is_file():
        return [
            json.dumps(
                {
                    "status": "not_found",
                    "error": "The analysis cache was not found.",
                },
                ensure_ascii=False,
            )
        ]

    try:
        metadata = _read_json(metadata_path)
        if metadata.get("media_type") == "douyin_image_note" and isinstance(
            metadata.get("live_clips"), list
        ) and metadata["live_clips"]:
            live_clips = metadata["live_clips"]
            selected_clip = live_clips[-1]
            for clip in live_clips:
                if float(clip.get("timeline_start", 0.0)) <= timestamp_seconds <= float(
                    clip.get("timeline_end", 0.0)
                ):
                    selected_clip = clip
                    break
            clip_file = selected_clip.get("clip_file")
            if not isinstance(clip_file, str):
                return [
                    json.dumps(
                        {"status": "not_found", "error": "The live clip file reference is missing."},
                        ensure_ascii=False,
                    )
                ]
            clip_path = (analysis_dir / clip_file).resolve()
            if not clip_path.is_relative_to(analysis_dir) or not clip_path.is_file():
                return [
                    json.dumps(
                        {"status": "not_found", "error": "The live clip file was not found in cache."},
                        ensure_ascii=False,
                    )
                ]
            t_start = float(selected_clip.get("timeline_start", 0.0))
            clip_dur = float(selected_clip.get("duration_seconds", 2.5))
            local_ts = min(max(0.0, timestamp_seconds - t_start), max(0.0, clip_dur - 0.05))
            frames = await asyncio.to_thread(
                _sample_video_frames,
                clip_path,
                clip_dur,
                frame_count,
                local_ts,
            )
            for fr in frames:
                fr["clip_timestamp_seconds"] = fr["timestamp_seconds"]
                fr["timestamp_seconds"] = round(t_start + float(fr["timestamp_seconds"]), 2)
                fr["slide_index"] = selected_clip.get("slide_index")
            result = {
                "status": "ok",
                "analysis_id": analysis_id,
                "slide_index": selected_clip.get("slide_index"),
                "requested_timestamp_seconds": round(timestamp_seconds, 2),
                "clip_timestamp_seconds": round(local_ts, 2),
                "frames": frames,
            }
            return _as_mcp_evidence(result, frame_count)

        if not video_path.is_file():
            return [
                json.dumps(
                    {
                        "status": "not_found",
                        "error": "The analysis cache was not found.",
                    },
                    ensure_ascii=False,
                )
            ]
        frames = await asyncio.to_thread(
            _sample_video_frames,
            video_path,
            float(metadata["duration_seconds"]),
            frame_count,
            timestamp_seconds,
        )
        result = {
            "status": "ok",
            "analysis_id": analysis_id,
            "requested_timestamp_seconds": round(timestamp_seconds, 2),
            "frames": frames,
        }
        return _as_mcp_evidence(result, frame_count)
    except Exception as error:
        return [
            json.dumps(
                {"status": "inspect_failed", "error": str(error)},
                ensure_ascii=False,
            )
        ]


if __name__ == "__main__":
    mcp.run(transport="streamable-http")
