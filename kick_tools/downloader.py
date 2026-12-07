import os
import shutil
import subprocess
import sys
from .utils import parse_time_to_seconds

class MediaDownloader:
    def __init__(self, output_dir="."):
        self.output_dir = output_dir
        
        custom_ffmpeg = None
        env_path = ".env"
        if os.path.exists(env_path):
            with open(env_path, "r", encoding="utf-8") as f:
                for line in f:
                    if "=" in line:
                        key, val = line.strip().split("=", 1)
                        if key.strip() == "CUSTOM_FFMPEG":
                            custom_ffmpeg = val.strip().strip('"').strip("'")
                            break
                            
        if not custom_ffmpeg:
            custom_ffmpeg = os.environ.get("CUSTOM_FFMPEG")

        if custom_ffmpeg and os.path.exists(custom_ffmpeg):
            self.ffmpeg_dir = custom_ffmpeg
            self.ffmpeg_exe = os.path.join(custom_ffmpeg, "ffmpeg.exe")
        else:
            self.ffmpeg_dir = None
            self.ffmpeg_exe = "ffmpeg"


    def _parse_quality_resolution(self, quality):
        if not quality:
            return "480"
        q_str = str(quality).lower().strip()
        if "x" in q_str:
            parts = q_str.split("x")
            nums = []
            for p in parts:
                cleaned = "".join(c for c in p if c.isdigit())
                if cleaned:
                    nums.append(int(cleaned))
            if nums:
                return str(min(nums))
        
        cleaned = "".join(c for c in q_str if c.isdigit())
        return cleaned if cleaned else "480"

    def download(self, url, quality="480p", start=None, end=None, output=None, audio_only=False, impersonate="chrome", download_subs=False, sub_lang="en"):
        """
        Downloads media using yt-dlp.
        """
        command = [
            "yt-dlp",
            "--newline",
            "--downloader-args", "ffmpeg:-nostdin",
            "--postprocessor-args", "ffmpeg:-nostdin",
            "--remote-components", "ejs:github"
        ]
        if "kick.com" in url.lower():
            command.extend(["--downloader-args", "ffmpeg_i:-allowed_segment_extensions ALL -extension_picky 0"])
        
        # For section downloads, omit cookies so YouTube serves fast HLS m3u8 playlists (5-second segment cuts)
        # instead of hiding HLS and forcing slow 3-minute HTTP DASH range seeking.
        if not (start or end):
            if os.path.exists("cookies-youtube-com.txt"):
                command.extend(["--cookies", "cookies-youtube-com.txt"])
            elif os.path.exists("youtube_cookies.txt"):
                command.extend(["--cookies", "youtube_cookies.txt"])
               
        if self.ffmpeg_dir:
            command.extend(["--ffmpeg-location", self.ffmpeg_dir])
        
        if download_subs:
            command.extend(["--write-subs", "--write-auto-subs", "--sub-langs", sub_lang, "--convert-subs", "srt"])
        
        res_val = self._parse_quality_resolution(quality)
        
        if audio_only:
            command.extend(["-x", "--audio-format", "mp3"])
        else:
            if start or end:
                # Force m3u8 protocol for section downloads so yt-dlp fetches HLS segments instantly in seconds
                # instead of causing FFmpeg to seek slowly over un-indexed HTTP DASH streams.
                command.extend(["-f", "bv[protocol*=m3u8]+ba[protocol*=m3u8]/bv*+ba/b", "-S", f"res:{res_val},vcodec:h264", "--merge-output-format", "mp4"])
            else:
                command.extend(["-S", f"res:{res_val},vcodec:h264", "--merge-output-format", "mp4"])

        if output:
            command.extend(["-o", output])
            target_output = output
        else:
            command.extend(["-o", "%(title).60B.%(ext)s", "--restrict-filenames"])
            target_output = None

        exec_tmp_file = os.path.abspath(".last_downloaded.tmp")
        if os.path.exists(exec_tmp_file):
            try:
                os.remove(exec_tmp_file)
            except Exception:
                pass

        command.extend(["--exec", f"echo {{}} > \"{exec_tmp_file}\""])

        pad_offset = 0.0
        if start or end:
            s_sec = parse_time_to_seconds(start) if start else 0.0
            e_val = end if end else "inf"
            
            # Apply a 10-second safety padding to the yt-dlp section download start time.
            # This prevents yt-dlp's fragment selector from skipping the preceding HLS segment
            # (which otherwise causes the first 4-5 seconds of video to be missing/undownloaded).
            if not audio_only and start:
                pad_s_sec = max(0.0, s_sec - 10.0)
                pad_offset = s_sec - pad_s_sec
                s_val = str(pad_s_sec)
            else:
                s_val = start if start else "0"

            command.extend(["--download-sections", f"*{s_val}-{e_val}", "--force-keyframes-at-cuts"])

        command.extend(["--impersonate", impersonate, "--force-overwrite"])
        command.append(url)

        print(f"Downloading from {url} (quality: {quality}, target res: {res_val}p)...")
        if start or end:
            print(f"[INFO] Extracting clip section ({start or '0'} to {end or 'end'}) via fast HLS stream...")
        print(f"Running command: {' '.join(command)}")
        sys.stdout.flush()

        actual_filename = target_output
        try:
            subprocess.run(command, check=True, stdin=subprocess.DEVNULL)
            
            if not actual_filename and os.path.exists(exec_tmp_file):
                try:
                    with open(exec_tmp_file, "r", encoding="utf-8", errors="ignore") as f:
                        line = f.read().strip().strip('"').strip("'")
                        if line and os.path.exists(line):
                            actual_filename = line
                    os.remove(exec_tmp_file)
                except Exception:
                    pass

            if not actual_filename or not os.path.exists(actual_filename):
                actual_filename = target_output or "downloaded_file"
            
            # Post-process video section downloads:
            # Re-encode with ultrafast x264 starting from pad_offset (if padded), ensuring frame 0
            # starts on a keyframe (I-frame) at exact requested timestamp with zero missing frames.
            if not audio_only and (start or end) and os.path.exists(actual_filename):
                print("Re-encoding video cut to ensure initial keyframe and exact stream alignment...")
                base, ext = os.path.splitext(actual_filename)
                temp_trimmed = f"{base}_trimtemp{ext}"
                
                s_sec = parse_time_to_seconds(start) if start else 0.0
                e_sec = parse_time_to_seconds(end) if end else None
                
                trim_cmd = [self.ffmpeg_exe, "-y"]
                if pad_offset > 0:
                    trim_cmd.extend(["-ss", str(pad_offset)])
                
                trim_cmd.extend(["-i", actual_filename])
                
                if e_sec is not None:
                    target_dur = max(0.0, e_sec - s_sec)
                    trim_cmd.extend(["-t", str(target_dur)])
                
                trim_cmd.extend([
                    "-c:v", "libx264",
                    "-preset", "ultrafast",
                    "-crf", "18",
                    "-c:a", "copy",
                    "-shortest",
                    temp_trimmed
                ])
                
                try:
                    res = subprocess.run(trim_cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL)
                    if res.returncode == 0 and os.path.exists(temp_trimmed) and os.path.getsize(temp_trimmed) > 0:
                        os.replace(temp_trimmed, actual_filename)
                    else:
                        if os.path.exists(temp_trimmed):
                            os.remove(temp_trimmed)
                except Exception as trim_err:
                    print(f"Warning: Post-download stream trimming failed: {trim_err}", file=sys.stderr)
                    if os.path.exists(temp_trimmed):
                        os.remove(temp_trimmed)

            return actual_filename
        except subprocess.CalledProcessError as e:
            print(f"Error downloading: {e}", file=sys.stderr)
            return None

    def adjust_speed(self, file_path, speed, audio_only=False):
        """
        Adjusts playback speed using ffmpeg.
        """
        if speed == 1.0:
            return file_path

        print(f"Adjusting speed to {speed}x...")
        name, ext = os.path.splitext(file_path)
        temp_file = f"{name}_speed{ext}"
        
        ffmpeg_cmd = [self.ffmpeg_exe, "-y", "-i", file_path]
        
        filters = []
        s = speed
        while s > 2.0:
            filters.append("atempo=2.0")
            s /= 2.0
        while s < 0.5:
            filters.append("atempo=0.5")
            s /= 0.5
        filters.append(f"atempo={s}")
        af_str = ",".join(filters)
        
        if audio_only:
            ffmpeg_cmd.extend(["-filter:a", af_str])
        else:
            ffmpeg_cmd.extend(["-filter:v", f"setpts={1.0/speed}*PTS", "-filter:a", af_str])
        
        ffmpeg_cmd.append(temp_file)
        try:
            subprocess.run(ffmpeg_cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
            os.replace(temp_file, file_path)
            return file_path
        except subprocess.CalledProcessError:
            print(f"Error during speed adjustment: ffmpeg failed.", file=sys.stderr)
            return None

    def process_subtitles(self, video_file, srt_file, action="embed", burn_color="yellow", burn_bg=False):
        """
        Embeds or burns subtitles into a video file.
        """
        base, _ = os.path.splitext(video_file)
        temp_vid = f"{base}_subbed.mp4"
        
        if action == "burn":
            srt_escaped = srt_file.replace('\\', '/').replace("'", r"\'").replace(":", r"\:")
            ass_colors = {
                "white": "&HFFFFFF&", "yellow": "&H00FFFF&", "green": "&H00FF00&",
                "cyan": "&HFFFF00&", "blue": "&HFF0000&", "magenta": "&HFF00FF&",
                "red": "&H0000FF&", "black": "&H000000&"
            }
            color_code = ass_colors.get(burn_color.lower(), "&HFFFFFF&")
            if burn_bg:
                style = f"PrimaryColour={color_code},BackColour=&H00000000&,BorderStyle=3,Outline=0,Shadow=0"
            else:
                style = f"PrimaryColour={color_code},OutlineColour=&H0000&,BorderStyle=1,Outline=2,Shadow=0"
            
            ffmpeg_cmd = [
                self.ffmpeg_exe, "-y", "-i", video_file,
                "-map", "0:v?", "-map", "0:a?",
                "-vf", f"subtitles='{srt_escaped}':force_style='{style}'",
                "-c:a", "copy", temp_vid
            ]
        else: # embed
            ffmpeg_cmd = [
                self.ffmpeg_exe, "-y", "-i", video_file, "-i", srt_file,
                "-map", "0:v?", "-map", "0:a?", "-map", "1:s",
                "-c:v", "copy", "-c:a", "copy", "-c:s", "mov_text", temp_vid
            ]

        try:
            subprocess.run(ffmpeg_cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
            os.replace(temp_vid, video_file)
            return True
        except subprocess.CalledProcessError:
            print(f"Error processing subtitles.", file=sys.stderr)
            return False
