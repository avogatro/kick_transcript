import argparse
import sys
import os
from kick_tools.utils import parse_time_to_seconds
from kick_tools.downloader import MediaDownloader
from kick_tools.transcriber import WhisperTranscriber, DiarizedWhisperTranscriber
from kick_tools.llm import OllamaClient
from kick_tools.youtube_transcript import (
    extract_youtube_video_id,
    fetch_youtube_transcript,
    filter_segments
)

def get_hf_token():
    token = os.environ.get("HF_TOKEN")
    if token:
        return token
    if os.path.exists(".env"):
        with open(".env", "r", encoding="utf-8") as f:
            for line in f:
                if "=" in line:
                    key, val = line.strip().split("=", 1)
                    if key.strip() == "HF_TOKEN":
                        return val.strip().strip('"').strip("'") or None
    return None

def parse_speaker_map(text):
    """'SPEAKER_01=Sneako, 0=Jiang' -> {'SPEAKER_01': 'Sneako', 'SPEAKER_00': 'Jiang'}"""
    mapping = {}
    for part in (text or "").split(","):
        if "=" not in part:
            continue
        label, name = (p.strip() for p in part.split("=", 1))
        if label.isdigit():
            label = f"SPEAKER_{int(label):02d}"
        if label and name:
            mapping[label.upper()] = name
    return mapping

def get_or_prompt_gemini_api_key():
    # 1. Check environment variable
    api_key = os.environ.get("GEMINI_API_KEY")
    if api_key:
        return api_key

    # 2. Check .env file
    env_path = ".env"
    if os.path.exists(env_path):
        with open(env_path, "r", encoding="utf-8") as f:
            for line in f:
                if "=" in line:
                    key, val = line.strip().split("=", 1)
                    if key.strip() == "GEMINI_API_KEY":
                        val_cleaned = val.strip().strip('"').strip("'")
                        if val_cleaned:
                            return val_cleaned

    # 3. Prompt user for key
    print("Gemini API key not found in GEMINI_API_KEY environment variable or .env file.")
    print("You can get a FREE key from: https://aistudio.google.com/")
    try:
        user_key = input("Please enter your Gemini API Key: ").strip()
    except EOFError:
        print("Error: Standard input is not available to prompt for API key.", file=sys.stderr)
        return None
        
    if not user_key:
        print("Error: No API key provided.", file=sys.stderr)
        return None

    # 4. Save to .env
    lines = []
    key_written = False
    if os.path.exists(env_path):
        with open(env_path, "r", encoding="utf-8") as f:
            lines = f.readlines()
        
        for i, line in enumerate(lines):
            if line.strip().startswith("GEMINI_API_KEY="):
                lines[i] = f"GEMINI_API_KEY={user_key}\n"
                key_written = True
                break
    
    if not key_written:
        if lines and not lines[-1].endswith("\n"):
            lines.append("\n")
        lines.append(f"GEMINI_API_KEY={user_key}\n")
        
    with open(env_path, "w", encoding="utf-8") as f:
        f.writelines(lines)
    print(f"API key successfully saved to '{env_path}'.")

    # 5. Add to .gitignore if not already there
    gitignore_path = ".gitignore"
    has_env = False
    if os.path.exists(gitignore_path):
        with open(gitignore_path, "r", encoding="utf-8") as f:
            for line in f:
                if line.strip() == ".env":
                    has_env = True
                    break
        if not has_env:
            with open(gitignore_path, "r", encoding="utf-8") as f:
                content = f.read()
            with open(gitignore_path, "a", encoding="utf-8") as f:
                if content and not content.endswith("\n"):
                    f.write("\n")
                f.write(".env\n")
            print("Added '.env' to .gitignore.")
    else:
        with open(gitignore_path, "w", encoding="utf-8") as f:
            f.write(".env\n")
        print("Created .gitignore and added '.env'.")

    return user_key

def main():
    parser = argparse.ArgumentParser(description="Download a Kick video, optionally cut it, and generate a transcript summary prompt for Gemini.")
    parser.add_argument("url", nargs="?", help="The URL of the Kick video or clip. Optional if skipping steps.", default="")
    parser.add_argument("--start", help="Start time in seconds or HH:MM:SS format (e.g., 00:01:30).", default=None)
    parser.add_argument("--end", help="End time in seconds or HH:MM:SS format (e.g., 00:02:45).", default=None)
    parser.add_argument("--output", help="Output filename for the audio (default: audio.mp3)", default="audio.mp3")
    parser.add_argument("--no-transcript", help="Skip the Whisper transcription.", action="store_true")
    parser.add_argument("--no-whisper", "--youtube-transcript", dest="no_whisper", help="Turn Whisper off / fetch transcript directly from YouTube using YouTube Transcript API (fast, no audio download needed).", action="store_true")
    parser.add_argument("--lang", help="Preferred subtitle/transcript language for YouTube (default: en).", default="en")
    parser.add_argument("--no-summary", "--transcript-only", dest="no_summary", help="Skip LLM summarization (download audio and transcribe only).", action="store_true")
    parser.add_argument("--vocabulary", help="Names of guests, hosts, or context to help Whisper spell them correctly (e.g., 'Destiny, Sneako').", default="")
    parser.add_argument("--model", help="LLM model to use for summarization. Use 'gemma4' or another model name for Ollama, or 'gemini-3.5-flash' / 'gemini-1.5-flash' for Gemini (requires GEMINI_API_KEY environment variable).", default="gemma4")
    parser.add_argument("--diarize", help="Label speakers using Whisper + pyannote.audio (needs HF_TOKEN in env or .env).", action="store_true")
    parser.add_argument("--speakers", help="Comma-separated real speaker names (e.g., 'Sneako,Jiang'). Sent to the LLM to map SPEAKER_xx labels to names.", default="")
    parser.add_argument("--num-speakers", type=int, help="Exact number of speakers (improves diarization). Defaults to the count of --speakers if given.", default=None)
    parser.add_argument("--voices-dir", help="Folder of reference voice samples; file name = speaker name (e.g., voices/Jiang.mp3). Used to auto-identify speakers.", default="voices")
    parser.add_argument("--speaker-map", help="Manually map diarization labels to names, e.g. 'SPEAKER_01=Sneako,SPEAKER_00=Jiang' (or '1=Sneako,0=Jiang'). Overrides voice matching.", default="")
    parser.add_argument("--voice-threshold", type=float, help="Max cosine distance to accept a voice match (lower = stricter). Default 0.6.", default=0.6)
    parser.add_argument("--save-voices", help="Save audio of speakers named in --speaker-map into --voices-dir so they are recognized automatically next time.", action="store_true")
    parser.add_argument("--debug-speakers", help="Write transcript_debug.txt (per-line speaker share %%) and diarization_turns.txt (raw pyannote turns) to inspect speaker assignment.", action="store_true")
    parser.add_argument("--whisper-model-size", help="Size of the Whisper model to use (e.g., base, small, medium, large, turbo).", default="turbo")
    parser.add_argument("--skip-step-to", choices=["step-transcription", "step-summary"], help="Skip directly to transcription or summarization step.", default=None)
    
    # Customize the GEM / Skill prompt here
    parser.add_argument(
        "--prompt", 
        help="Custom instruction for Gemini to summarize the transcript.", 
        default="""
You are an expert AI learning assistant and technical scribe. Your goal is to transform the provided video transcript into comprehensive, highly structured, and educational study notes.
Follow these strict rules when generating your response:
1. **No Skipping/Loss of Detail**: Summarize the ENTIRE transcript comprehensively. Do not gloss over or skip sections, especially in the middle of long videos. 
    Ensure all technical explanations, deep dives, questions, and discussions—particularly those regarding AI and technology—are captured with detailed precision.
    
2. **Chronological Chapters**: Break the video down into logical, chronological chapters or themed sections that make sense.

3. **Format & Navigation**:
   - For every chapter or section, create a clear Markdown heading in this exact format: `## [HH:MM:SS] - Chapter Title` using the precise timestamp from the transcript.
   - Use standard Markdown (`##`, `###`, bolding, list bullets) optimized for copy-pasting into Discord.
   - **NEVER use Markdown tables** (they do not render correctly in Discord).

4. **Style & Tone**: Ensure the language is exceptionally clear, logical, educational, professional, and easy to read.
### Required Output Structure:

First, provide the chronological chapter-by-chapter detailed summary:
- **`## [HH:MM:SS] - Section/Chapter Title`**
  -  A detailed, logical explanation of the concepts, arguments, and discussions of this chapter
At the very end of your response, output a horizontal separator `---` followed by this final section:
---

### 📌 Video Overview & Key Highlights
- **Introduction**: A short, high-level overview introducing the main topic, context, and core thesis of the entire video.
- **Highlights**: A bulleted list of 3-5 of the most valuable, high-impact takeaways or key moments.
"""
    )
    
    args = parser.parse_args()

    if args.speakers:
        names = [s.strip() for s in args.speakers.split(",") if s.strip()]
        if args.num_speakers is None and args.diarize:
            args.num_speakers = len(names)
        args.prompt += (
            f"\n\nSpeaker info: the transcript lines may be prefixed with diarization labels like SPEAKER_00 or with already-identified real names. "
            f"The real speakers are: {', '.join(names)}. Infer which label is which person from introductions "
            f"and context, then use their real names and attribute statements to the correct speaker in the notes. "
            f"If unsure, say so rather than guessing.\n"
        )
    elif args.diarize:
        args.prompt += (
            "\n\nSpeaker info: transcript lines are prefixed with diarization labels like SPEAKER_00. "
            "Infer real names from context where possible and attribute statements to speakers.\n"
        )
    
    video_path = args.output
    downloader = MediaDownloader()
    transcript = ""
    
    is_yt = bool(extract_youtube_video_id(args.url)) if args.url else False
    use_yt_transcript = is_yt and (args.no_whisper or (args.no_transcript and not args.no_summary))
    
    # Fast path: Direct YouTube transcript without Whisper or audio download
    if use_yt_transcript and args.skip_step_to != "step-summary":
        print(f"\n[INFO] YouTube video detected. Fetching transcript directly via YouTube Transcript API for '{args.url}'...")
        try:
            segments, transcript = fetch_youtube_transcript(args.url, languages=[args.lang, "en"])
            if args.start or args.end:
                segments, transcript = filter_segments(segments, start_time=args.start, end_time=args.end)
            
            transcript_filename = "transcript.txt"
            with open(transcript_filename, "w", encoding="utf-8") as f:
                f.write(transcript)
            print(f"Transcript ({len(segments)} snippets) saved locally to '{os.path.abspath(transcript_filename)}'.\n")
        except Exception as e:
            print(f"Warning: Failed to fetch YouTube transcript directly ({e}).", file=sys.stderr)
            if args.no_whisper:
                print("Error: --no-whisper was specified and direct YouTube transcript retrieval failed.", file=sys.stderr)
                sys.exit(1)
            print("Falling back to downloading audio and using Whisper...")
            use_yt_transcript = False
            transcript = ""

    # 1. Download / Clip Video (only if transcript wasn't already fetched or if user explicitly skipped steps)
    if not transcript and args.skip_step_to not in ["step-transcription", "step-summary"]:
        if not args.url:
            parser.error("url argument is required unless --skip-step-to is provided.")
        video_path = downloader.download(args.url, start=args.start, end=args.end, output=args.output, audio_only=True)
        if not video_path:
            sys.exit(1)
    elif args.skip_step_to in ["step-transcription", "step-summary"]:
        print(f"Skipping video download based on --skip-step-to. Assuming video exists at '{video_path}' if needed.")
    
    # 2. Transcribe and Generate Prompt (if not already fetched via YouTube transcript)
    if not transcript:
        if args.skip_step_to != "step-summary":
            if not args.no_transcript:
                if args.diarize:
                    transcriber = DiarizedWhisperTranscriber(model_size=args.whisper_model_size,
                                                             hf_token=get_hf_token(),
                                                             num_speakers=args.num_speakers,
                                                             voices_dir=args.voices_dir,
                                                             speaker_map=parse_speaker_map(args.speaker_map),
                                                             voice_threshold=args.voice_threshold,
                                                             save_voices=args.save_voices,
                                                             debug=args.debug_speakers)
                else:
                    transcriber = WhisperTranscriber(model_size=args.whisper_model_size)
                transcript, _ = transcriber.transcribe(video_path, vocabulary=args.vocabulary)
                
                transcript_filename = "transcript.txt"
                with open(transcript_filename, "w", encoding="utf-8") as f:
                    f.write(transcript)
                
                print(f"Transcript saved locally to '{os.path.abspath(transcript_filename)}'.\n")
            else:
                print("\nSkipping transcription as --no-transcript was provided.")
        else:
            print("\nSkipping transcription step. Loading existing transcript from 'transcript.txt'...")
            try:
                with open("transcript.txt", "r", encoding="utf-8") as f:
                    transcript = f.read()
                    print(transcript)
            except FileNotFoundError:
                print("Error: 'transcript.txt' not found. Cannot skip to summary.", file=sys.stderr)
                sys.exit(1)

    # 3. Automatic LLM API Call
    if args.no_summary:
        print("\nSkipping LLM summarization as --no-summary / --transcript-only was provided.")
    elif transcript:
        model_name = args.model
        if model_name:
            print("\n" + "=" * 60)
            if model_name.startswith("gemini"):
                print(f"CALLING GEMINI ({model_name})...")
                api_key = get_or_prompt_gemini_api_key()
                if not api_key:
                    sys.exit(1)
                from kick_tools.llm import GeminiClient
                client = GeminiClient(api_key=api_key)
                summary = client.summarize(model_name, transcript, args.prompt, args.vocabulary)
                provider = "GEMINI"
            else:
                print(f"CALLING OLLAMA ({model_name})...")
                client = OllamaClient()
                summary = client.summarize(model_name, transcript, args.prompt, args.vocabulary)
                provider = "OLLAMA"
            
            if summary:
                print(f"\n=== {provider} SUMMARY ===")
                print(summary)
                print("======================\n")

                with open("summary.md", "w", encoding="utf-8") as f:
                    f.write(summary)
            else:
                print(f"Failed to get summary from {provider}.", file=sys.stderr)
        else:
            print("=" * 60)
            print("READY FOR OLLAMA:")
            full_text = f"{args.prompt}\n\n{args.vocabulary}\n\n[Transcript from Video]:\n{transcript}"
            print(full_text)
            print("=" * 60)

if __name__ == "__main__":
    main()
