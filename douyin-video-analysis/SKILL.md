---
name: douyin-video-analysis
description: Analyze a public Douyin share link into a grounded walkthrough of speech, on-screen content, subtitles, software actions, or image-note text. Use when a user supplies a v.douyin.com or douyin.com video or /note/ link and wants it understood; do not use for publishing, account management, or generic Douyin search.
---

# Douyin Media Analysis

Turn a supplied public Douyin video or image-note link into an evidence-grounded analysis. A link by itself is sufficient intent to start the analysis.

## Required evidence flow

1. Extract the first `v.douyin.com` or `douyin.com` URL from the user's message. Preserve the original share text for the resolver.
2. Call the connected `douyin-video-service` MCP tool `analyze_douyin` first, passing the complete share text and requesting `detailed` evidence. Do not open the share link as an ordinary external link or invoke the installed Douyin app. The service must resolve the public link itself; it may use a fresh, isolated browser fallback without reading the user's profile or login state. Do not treat local file paths as visual evidence.
3. Check the service status before describing the content. For videos, only a successful response containing timestamped transcript, OCR, timeline, or inline frames counts as primary media evidence. When `evidence` is `partial_media` and `transcription.mode` is `sampled_windows` (long-video downgrade), state clearly that only sampled time windows and total sampled duration were transcribed rather than the full video, and use `inspect_moment` for specific timestamps. When `cache_hit` is `true`, reuse the cached evidence while still respecting its original `evidence` level. For `/note/` posts, inspect `note_subtype`: `static_image` with `evidence: full_image` and inline note images counts as primary image evidence (and if `audio.available` is `true`, also inspect `audio` and `transcription`), while `live_photo` returns `live_clips`, multi-frame motion `frames`, `audio`, and `transcription`, and supports `inspect_moment` on virtual `timestamp_seconds` to examine any cached live slide. A `download_failed`, empty, or partial response is not complete media analysis, even if it includes a title or an analysis ID.
4. Inspect the returned timeline. For a dense software UI, a fast interaction, or ambiguous text, call `inspect_moment` only after a successful analysis identifies an eligible timestamp. Request high-resolution frames and report what is visible at that moment; never extrapolate an entire workflow from one frame.
5. For `/note/` posts, read the returned images or sampled live-photo frames directly. When `audio.available` is `true` and `audio.has_speech` is `true`, report the speech from `transcription`; when `audio.available` is `false` or `audio.has_speech` is `false`, treat missing speech as normal (music/ambient or silent note), not as a failure, and attribute text only to what is actually visible in the supplied images. If returned image or slide count is lower than the page's count, explicitly say the visual evidence is partial.
6. If primary media evidence is unavailable, provide an explicitly labelled **metadata-only result**. A public page may be used as a clearly labelled secondary fallback for title, author, duration, description, or a platform-generated summary. If a short link is treated as a literal search query, search the descriptive title from the user's share text, then verify the candidate against the title and other visible metadata. This identifies a candidate; it does not prove audio, frames, note text, or software steps.
7. Distinguish spoken, visibly shown, OCR-extracted, platform-generated summary, metadata, and inference. State missing audio, inaccessible media, uncertain UI text, and skipped intervals.

## Result shape

Lead with a concise conclusion and an evidence verdict (`full video evidence`, `full image evidence`, `partial media evidence`, or `metadata-only`), then provide:

- Video overview and evidence availability.
- For image notes, an overview plus the visible sections, labels, diagrams, and claims in reading order.
- Identified apps, websites, models, or tools, with timestamps.
- A chronological reproduction of visible operation steps only when media evidence supports it.
- Important transcript and on-screen text tied to timestamps, with the evidence type stated.
- Practical installation or usage guidance only when it is supported by the evidence; use web research for current product facts.
- A short limitations section when parsing, transcription, frame quality, or access was incomplete.

For metadata-only results, replace unsupported sections with a concise statement of what could not be verified. Do not use phrases such as “watched,” “video shows,” or “the speaker says” unless the corresponding primary evidence exists.

For a static image note without spoken audio, do not invent speech or timestamps. Refer to "the visible image" or "the text shown on the long image," distinguish caption text from text rendered inside the images, and only cite speech or timestamps when `audio.has_speech` or `live_clips` evidence supports them.

## Boundaries

- This skill orchestrates analysis; it is not a downloader, account manager, or content-publishing tool.
- Never request, inspect, store, export, or paste browser cookies, login tokens, API keys, or private links.
- Do not state that a normal ChatGPT chat has a global built-in Douyin capability. This skill operates only in a host where it is installed and, where needed, the video MCP service is connected.
- Do not invent a complete workflow from a title, caption, comments, platform summary, or transcript alone. If frames were unavailable, say that software-operation analysis is limited.
- A platform's AI chapter summary is secondary evidence, not a transcript. Attribute it to the platform and do not convert it into quoted speech.
