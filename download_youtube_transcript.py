import argparse
import subprocess
import sys
import os
import re
from kick_tools.youtube_transcript import (
    extract_youtube_video_id,
    fetch_youtube_transcript,
    segments_to_srt
)

def sanitize_filename(filename: str, replacement: str = "") -> str:
    forbidden_pattern = r'[<>:"/\\|?*\x00-\x1F]'
    cleaned = re.sub(forbidden_pattern, replacement, filename).rstrip(" .")
    return cleaned.replace(" ", "_")

def download_transcript(url, lang="en", output_dir=".", cookies_file=None):
    """
    Downloads the transcript/subtitles for a given YouTube URL.
    Uses youtube-transcript-api first (like download_HA_transcripts.py),
    with fallback to yt-dlp.
    """
    os.makedirs(output_dir, exist_ok=True)
    video_id = extract_youtube_video_id(url)
    
    # 1. Primary: YouTube Transcript API
    if video_id:
        print(f"Fetching transcript for video ID '{video_id}' using YouTube Transcript API...")
        try:
            segments, full_text = fetch_youtube_transcript(video_id, languages=[lang, "en"])
            srt_content = segments_to_srt(segments)
            
            srt_path = os.path.join(output_dir, f"{video_id}.srt")
            txt_path = os.path.join(output_dir, f"{video_id}.txt")
            
            with open(srt_path, "w", encoding="utf-8") as f:
                f.write(srt_content)
            with open(txt_path, "w", encoding="utf-8") as f:
                f.write(full_text)
                
            print(f"Transcript downloaded successfully via YouTube Transcript API:")
            print(f"  - SRT: {os.path.abspath(srt_path)}")
            print(f"  - TXT: {os.path.abspath(txt_path)}")
            return
        except Exception as e:
            print(f"YouTube Transcript API could not fetch captions: {e}")
            print("Falling back to yt-dlp...")

    # 2. Fallback: yt-dlp
    command = [
        "yt-dlp",
        "--skip-download",          # Do not download the video
        "--write-subs",             # Write subtitle file
        "--write-auto-subs",        # Write auto-generated subtitle if normal is not available
        "--sub-langs", lang,        # Choose language
        "--convert-subs", "srt",    # Convert to SRT format
        "-o", os.path.join(output_dir, "%(title)s.%(ext)s")
    ]
    
    if cookies_file and os.path.exists(cookies_file):
        command.extend(["--cookies", cookies_file])
    elif os.path.exists("cookies-youtube-com.txt"):
        command.extend(["--cookies", "cookies-youtube-com.txt"])
    elif os.path.exists("youtube_cookies.txt"):
        command.extend(["--cookies", "youtube_cookies.txt"])

    command.append(url)

    print(f"Running command: {' '.join(command)}")
    try:
        subprocess.run(command, check=True)
        print("Transcript downloaded successfully via yt-dlp.")
    except subprocess.CalledProcessError as e:
        print(f"Error downloading transcript: {e}", file=sys.stderr)
        sys.exit(1)

def main():
    parser = argparse.ArgumentParser(description="Download YouTube video transcript using YouTube Transcript API / yt-dlp.")
    parser.add_argument("url", help="The URL of the YouTube video.")
    parser.add_argument("--lang", help="Language code for subtitles (default: en).", default="en")
    parser.add_argument("--output-dir", help="Directory to save the transcript (default: current directory).", default=".")
    parser.add_argument("--cookies", help="Path to a cookies.txt file.", default=None)
    
    args = parser.parse_args()
    download_transcript(args.url, args.lang, args.output_dir, args.cookies)

if __name__ == "__main__":
    main()
