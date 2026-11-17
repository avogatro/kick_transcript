import re
from typing import List, Dict, Any, Optional, Tuple, Iterable
from requests import Session
from youtube_transcript_api import (
    YouTubeTranscriptApi,
    CouldNotRetrieveTranscript,
    NoTranscriptFound,
    TranscriptsDisabled,
    VideoUnavailable,
    VideoUnplayable,
)
from .utils import format_timestamp, parse_time_to_seconds

def extract_youtube_video_id(url_or_id: str) -> Optional[str]:
    """
    Extracts the 11-character YouTube video ID from various URL formats or raw ID.
    Returns None if not recognized as YouTube.
    """
    if not url_or_id:
        return None
    url_clean = str(url_or_id).strip()
    patterns = [
        r"(?:v=|\/v\/|youtu\.be\/|\/embed\/|\/shorts\/|\/live\/)([a-zA-Z0-9_-]{11})",
        r"^([a-zA-Z0-9_-]{11})$"
    ]
    for pattern in patterns:
        match = re.search(pattern, url_clean)
        if match:
            return match.group(1)
    return None

def create_geolocated_session(region: str = "US") -> Session:
    """
    Creates a requests.Session configured with geo-location cookies for YouTube
    to bypass territory restrictions and rate limit blocks.
    """
    session = Session()
    session.cookies.set("GPS", "0", domain=".youtube.com", path="/")
    session.cookies.set(
        "PREF",
        f"f4=4000000&f6=40000000&tz=Europe.Berlin&persist_gl=1&gl={region}",
        domain=".youtube.com",
        path="/",
    )
    try:
        session.get(f"https://www.youtube.com/?persist_gl=1&gl={region}", cookies=session.cookies, timeout=5)
    except Exception:
        pass
    return session

def fetch_youtube_transcript(
    url_or_id: str,
    languages: Iterable[str] = ("en",),
    region: str = "US"
) -> Tuple[List[Dict[str, Any]], str]:
    """
    Fetches transcript snippets using youtube_transcript_api.
    Returns:
        (segments, formatted_text)
        where segments is a list of dicts: {'start': float, 'end': float, 'duration': float, 'text': str}
        and formatted_text is a string with lines: '[HH:MM:SS] text'.
    """
    video_id = extract_youtube_video_id(url_or_id)
    if not video_id:
        raise ValueError(f"Could not extract YouTube video ID from: {url_or_id}")

    session = create_geolocated_session(region=region)
    ytta = YouTubeTranscriptApi(http_client=session)

    target_langs = list(languages) if languages else ["en"]
    raw_snippets = None

    # First attempt: standard fetch with requested languages
    try:
        raw_snippets = ytta.fetch(video_id, languages=target_langs)
    except Exception:
        # Second attempt: inspect full transcript list (manual vs auto-generated)
        try:
            transcript_list = ytta.list(video_id)
            matched_transcript = None
            
            # 1. Look for manual transcripts matching language
            for lang in target_langs:
                try:
                    matched_transcript = transcript_list.find_transcript([lang])
                    if matched_transcript and not matched_transcript.is_generated:
                        break
                except Exception:
                    continue

            # 2. Look for generated transcripts matching language
            if not matched_transcript:
                for lang in target_langs:
                    try:
                        matched_transcript = transcript_list.find_generated_transcript([lang])
                        if matched_transcript:
                            break
                    except Exception:
                        continue

            # 3. Look for partial/prefix match (e.g. 'en-US' for 'en')
            if not matched_transcript:
                for lang in target_langs:
                    lang_l = lang.lower()
                    for t in transcript_list:
                        if t.language_code.lower() == lang_l or t.language_code.lower().startswith(lang_l):
                            matched_transcript = t
                            break
                    if matched_transcript:
                        break

            # 4. Fall back to any available transcript
            if not matched_transcript:
                for t in transcript_list:
                    matched_transcript = t
                    break

            if matched_transcript:
                raw_snippets = matched_transcript.fetch()
        except Exception as e:
            raise RuntimeError(f"Failed to retrieve YouTube transcript for '{video_id}': {e}") from e

    if not raw_snippets:
        raise RuntimeError(f"No transcript snippets returned for YouTube video '{video_id}'.")

    # Normalize snippets into segment dicts and format lines
    segments = []
    lines = []
    for s in raw_snippets:
        start_val = getattr(s, "start", None)
        if start_val is None and isinstance(s, dict):
            start_val = s.get("start", 0.0)

        dur_val = getattr(s, "duration", None)
        if dur_val is None and isinstance(s, dict):
            dur_val = s.get("duration", 0.0)

        text_val = getattr(s, "text", None)
        if text_val is None and isinstance(s, dict):
            text_val = s.get("text", "")

        start = float(start_val or 0.0)
        duration = float(dur_val or 0.0)
        end = start + duration
        clean_text = str(text_val or "").strip()

        if clean_text:
            segments.append({
                "start": start,
                "end": end,
                "duration": duration,
                "text": clean_text
            })
            timestamp_str = format_timestamp(start)
            lines.append(f"[{timestamp_str}] {clean_text}")

    full_text = "\n".join(lines)
    return segments, full_text

def filter_segments(
    segments: List[Dict[str, Any]],
    start_time: Optional[Any] = None,
    end_time: Optional[Any] = None
) -> Tuple[List[Dict[str, Any]], str]:
    """
    Filters segments between start_time and end_time (in seconds or HH:MM:SS format).
    Returns (filtered_segments, filtered_text).
    """
    start_sec = parse_time_to_seconds(start_time) if start_time else 0.0
    end_sec = parse_time_to_seconds(end_time) if end_time else None

    filtered = []
    lines = []
    for seg in segments:
        if end_sec is not None and seg["start"] > end_sec:
            continue
        if seg["end"] < start_sec:
            continue
        filtered.append(seg)
        lines.append(f"[{format_timestamp(seg['start'])}] {seg['text']}")

    return filtered, "\n".join(lines)

def segments_to_srt(
    segments: List[Dict[str, Any]],
    start_offset: float = 0.0,
    speed: float = 1.0,
    end_time: Optional[float] = None
) -> str:
    """
    Converts segments into valid SRT subtitles string, applying start_offset,
    speed factor, and end_time filtering.
    """
    speed = float(speed) if speed else 1.0
    if speed <= 0:
        speed = 1.0

    blocks = []
    index = 1
    duration = (end_time - start_offset) if end_time is not None else None

    for seg in segments:
        s = seg["start"] - start_offset
        e = seg["end"] - start_offset

        if e <= 0:
            continue
        if s < 0:
            s = 0.0

        if duration is not None:
            if s >= duration:
                continue
            if e > duration:
                e = duration

        s /= speed
        e /= speed

        if e <= s:
            continue

        start_str = format_timestamp(s, include_ms=True)
        end_str = format_timestamp(e, include_ms=True)
        text = seg["text"].strip()
        blocks.append(f"{index}\n{start_str} --> {end_str}\n{text}\n")
        index += 1

    return "\n".join(blocks)
