# Kick Video Downloader & Summarizer

This tool downloads videos or clips from Kick using `yt-dlp`, transcribes them locally via OpenAI's `Whisper`, and uses a local instance of `Ollama` to generate a detailed summary.

## Tool Requirements & Installation

While some dependencies can be installed via Python's package manager, this script relies heavily on external system tools to process audio and generate the summary.

### 1. Python Dependencies
First, install the required Python packages. *(Note: Make sure `requests` is installed for the Ollama connection, as it might not be in your initial requirements text).*
```bash
pip install -r requirements.txt
pip install requests
```

### 2. FFmpeg (Crucial System Dependency)
Both `yt-dlp` (for trimming video sections) and `whisper` (for extracting audio and transcribing) **require** the FFmpeg backend to be installed on your system.
*(Note: the `ffmpeg` package in requirements.txt is just a Python wrapper. You still need the actual system executable).*

**On Windows:**
1. Download a pre-compiled Windows zip file from [gyan.dev](https://www.gyan.dev/ffmpeg/builds/) or [BtbN](https://github.com/BtbN/FFmpeg-Builds/releases).
2. Extract the folder to a permanent location (e.g., `C:\ffmpeg`).
3. Add the `C:\ffmpeg\bin` directory to your system's `PATH` environment variable.
4. Open a new terminal and type `ffmpeg -version` to verify it's installed correctly.

**On macOS / Linux:**
```bash
# macOS
brew install ffmpeg

# Ubuntu/Debian
sudo apt update && sudo apt install ffmpeg
```

### 3. LLM Summarizer Options (Ollama or Gemini)

This script can utilize either a local LLM running on **Ollama**, or Google's high-speed cloud **Gemini API** to summarize the transcripts.

#### Option A: Local LLM via Ollama (Default)
By default, the script looks for local models via Ollama. It defaults to using `gemma4`.

1. Download and install [Ollama](https://ollama.com/download) for your operating system.
2. Ensure the Ollama app is running in the background.
3. Pull the required model before running the script:
   ```bash
   ollama pull gemma4
   ```
   *(If you want to use another model like `llama3`, simply run `ollama pull llama3` and pass `--model llama3` to the script).*

#### Option B: Google Gemini API (Cloud)
To use Google Gemini (e.g., `gemini-3.5-flash` or `gemini-1.5-flash`), which is incredibly fast and produces high-quality structured notes:

1. Obtain a **free** Gemini API key from [Google AI Studio](https://aistudio.google.com/).
2. Set the `GEMINI_API_KEY` environment variable:
   - **On Windows (PowerShell):**
     ```powershell
     $env:GEMINI_API_KEY="your_api_key_here"
     ```
   - **On Windows (CMD):**
     ```cmd
     set GEMINI_API_KEY=your_api_key_here
     ```
   - **On macOS / Linux (Terminal):**
     ```bash
     export GEMINI_API_KEY="your_api_key_here"
     ```
3. Run the script with `--model gemini` or a specific model name:
   ```bash
   python summarize_video.py "KICK_URL" --model gemini
   ```

---

## How to Use the Script

Run the tool via the command line using `python summarize_video.py <URL>`. 

### Basic Usage
To download a video, transcribe it from start to finish, and summarize it:
```bash
python summarize_video.py "https://kick.com/sneako/videos/video-id-here"
```

### Advanced Usage (Clipping & Vocabulary)
You can trim the video to specific timestamps to save time. You can also provide a custom vocabulary constraint to help Whisper correctly spell names or niche terms.

**Windows PowerShell Example:**
```powershell
python summarize_video.py "https://kick.com/sneako/videos/video-id-here" `
    --start "01:02:23" `
    --end "02:20:00" `
    --vocabulary "Host is Sneako, speaking with guest Professor Jiang" `
    --model "minimax-m2.7:cloud"
```

```powershell
python summarize_video.py "https://www.youtube.com/watch?v=txgPfnXgzcE" `
    --vocabulary "use 'Jiang' instead of 'the speaker'"
```

### Fast YouTube Transcript (Bypass Whisper & Audio Download)
If summarizing a YouTube video that already has manual or auto-generated captions, you can "turn Whisper off" with `--no-whisper` (or `--youtube-transcript`).
This downloads the official/auto transcript in seconds via `youtube-transcript-api` without downloading the audio file or running Whisper:
```powershell
python summarize_video.py "https://www.youtube.com/watch?v=txgPfnXgzcE" --no-whisper --model gemini
```
You can also clip the timestamps and it will instantly slice the captions:
```powershell
python summarize_video.py "https://www.youtube.com/watch?v=txgPfnXgzcE" `
    --no-whisper `
    --start 00:05:00 `
    --end 00:15:00 `
    --model gemini
```

### Speaker Identification (Diarization)
By default the transcript has no speaker information. Add `--diarize` to label who is speaking, using the original Whisper plus [pyannote.audio](https://github.com/pyannote/pyannote-audio). Transcript lines then look like `[00:01:23] SPEAKER_01: text`.

**One-time setup:**
1. `pip install pyannote.audio` (included in `requirements.txt`).
2. Log in to [Hugging Face](https://huggingface.co) and accept the user conditions at [`pyannote/speaker-diarization-community-1`](https://hf.co/pyannote/speaker-diarization-community-1) (the model is gated; each account must accept it).
3. Create a token at [hf.co/settings/tokens](https://hf.co/settings/tokens). A classic **Read** token works. A fine-grained token must allow access to public gated repos.
4. Put it in `.env` (or the environment): `HF_TOKEN=hf_...`

The models are downloaded once and then run locally.

```powershell
python summarize_video.py "URL" --diarize --speakers "Sneako,Jiang" --vocabulary "Sneako, Jiang"
```

- `--speakers` gives the real names. pyannote only produces anonymous labels (`SPEAKER_00`, `SPEAKER_01`), so the names are sent to the LLM, which maps labels to names from context (introductions, how people address each other). It also sets `--num-speakers` automatically to the number of names, which improves accuracy.
- `--vocabulary` is still used for spelling and terminology (Whisper `initial_prompt`). It is not what identifies speakers.
- If `HF_TOKEN` is missing or the model access fails, you get a warning and a normal transcript without speaker labels.
- Diarization is not perfect on overlapping speech or very similar voices.

### Transcription Only (Skip Summarization)
To download the audio and produce the Whisper transcript (`transcript.txt`) without calling the LLM for a summary:
```bash
python summarize_video.py "https://kick.com/sneako/videos/video-id-here" --transcript-only
```

### Skipping Steps (Resuming or Re-running)
If your download failed, or you want to re-run the summary without waiting for the transcription, you can skip directly to those steps. You don't need to provide the `url` when skipping.

**Skip download (starts from transcription using existing `audio.mp3`):**
```bash
python summarize_video.py --skip-step-to step-transcription -vocabulary "Host is Sneako, speaking with guest Professor Jiang"
```

**Skip transcription (starts from summary using existing `transcript.txt`) force different LLM prompt:**
```bash
python summarize_video.py --skip-step-to step-summary -vocabulary "Spell Name Jiang instead of Zhang." --prompt "summarize the following transcript"
```

### Available Arguments
- `url`: The Kick video URL (required, unless using `--skip-step-to`).
- `--start`: Start time for trimming (e.g., `00:01:30`).
- `--end`: End time for trimming (e.g., `00:02:45`). **Note:** Both `--start` and `--end` must be provided to clip the video correctly.
- `--output`: Name of the temporary audio file (default: `audio.mp3`).
- `--vocabulary`: Specific names or context to help Whisper transcribe better (This is also fed to the LLM to establish prompt context).
- `--diarize`: Label speakers (`SPEAKER_00`, ...) using pyannote.audio. Requires `HF_TOKEN` (see above).
- `--speakers`: Comma-separated real speaker names (e.g., `"Sneako,Jiang"`) given to the LLM to map labels to names.
- `--num-speakers`: Exact number of speakers for diarization. Defaults to the number of names in `--speakers`.
- `--model`: The LLM model to use for summarization (default: `gemma4`).
  - To use **Ollama**, pass any local model name (e.g., `gemma4`, `llama3`).
  - To use **Gemini**, pass any model name starting with `gemini` (e.g., `gemini`, `gemini-3.5-flash`, `gemini-1.5-flash`). This requires setting the `GEMINI_API_KEY` environment variable.
- `--whisper-model-size`: Size of the Whisper model to use (e.g., `tiny`, `base`, `small`, `medium`, `large`, `turbo`). Default is `turbo`.
- `--no-transcript`: Skip the Whisper transcription phase completely.
- `--no-summary` / `--transcript-only`: Skip the LLM summarization phase (download audio and create `transcript.txt` only).
- `--skip-step-to`: Skip directly into a specific stage (`step-transcription` or `step-summary`), bypassing the video download or transcription process respectively.

### Output Files
After a successful run, the tool will produce the following files in the same directory:
- `audio.mp3`: The downloaded and extracted audio clip.
- `transcript.txt`: The text file containing the entire video/clip transcript with timestamps.
- `summary.md`: The final Markdown formatted summary of the interaction generated by Ollama (if summarization was not skipped).
