import os
import subprocess
import sys

TARGET_PYTHON = r"E:\.venv-asr\Scripts\python.exe"
DEFAULT_HF_HOME = r"E:\hf_cache"


def _ensure_asr_env():
    """Re-exec under E:\\.venv-asr when invoked from another Python environment."""
    if os.environ.get("QWEN_NEMOTRON_REEXEC") == "1":
        return
    if not os.path.exists(TARGET_PYTHON):
        return
    if os.path.normcase(os.path.abspath(sys.executable)) != os.path.normcase(os.path.abspath(TARGET_PYTHON)):
        env = os.environ.copy()
        env["QWEN_NEMOTRON_REEXEC"] = "1"
        raise SystemExit(subprocess.call([TARGET_PYTHON, os.path.abspath(__file__), *sys.argv[1:]], env=env))


def _load_hf_token():
    """Populate HF_TOKEN from .env if not already set in the environment."""
    if os.environ.get("HF_TOKEN"):
        return
    candidates = [
        os.path.join(os.getcwd(), ".env"),
        os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"),
    ]
    for path in candidates:
        if not os.path.exists(path):
            continue
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                if "=" in line:
                    key, val = line.strip().split("=", 1)
                    if key.strip() == "HF_TOKEN":
                        token = val.strip().strip('"').strip("'")
                        if token:
                            os.environ["HF_TOKEN"] = token
                            return


_ensure_asr_env()
os.environ.setdefault("HF_HOME", DEFAULT_HF_HOME)
_load_hf_token()

import argparse
import gc
import time
import librosa
import torch
from transformers import (
    Nemotron3DiarizationForAudioFrameClassification,
    Nemotron3DiarizationProcessor,
    Qwen3ASRForConditionalGeneration,
    Qwen3ASRForTokenClassification,
    Qwen3ASRProcessor,
)
from kick_tools.utils import format_timestamp


ASR_MODEL_ID = "Qwen/Qwen3-ASR-1.7B-hf"
ALIGNER_MODEL_ID = "Qwen/Qwen3-ForcedAligner-0.6B-hf"
DIAR_MODEL_ID = "nvidia/Nemotron-3-Diarization"


def _is_cjk(ch: str) -> bool:
    cp = ord(ch)
    return (0x4E00 <= cp <= 0x9FFF) or (0x3400 <= cp <= 0x4DBF)


def _join_tokens(tokens: list[str]) -> str:
    out = []
    for tok in tokens:
        if not out:
            out.append(tok)
        elif len(tok) == 1 and _is_cjk(tok) and len(out[-1]) == 1 and _is_cjk(out[-1]):
            out.append(tok)
        else:
            out.append(" " + tok)
    return "".join(out)


def _speaker_for(start: float, end: float, turns: list[dict]) -> str | None:
    overlap: dict[int, float] = {}
    for t in turns:
        o = min(end, t["End"]) - max(start, t["Start"])
        if o > 0:
            spk = t["Speaker"]
            overlap[spk] = overlap.get(spk, 0.0) + o
    if not overlap:
        return None
    best = max(overlap, key=lambda k: overlap[k])
    return f"SPEAKER_{best:02d}"


def _unload(*objs):
    for obj in objs:
        del obj
    gc.collect()
    if torch.cuda.is_available():
        torch.cuda.empty_cache()


def _transcribe_and_align(wav, sr: int, language: str | None, prompt: str | None, chunk_seconds: int, device: str, dtype):
    """Run Qwen3-ASR-1.7B-hf and Qwen3-ForcedAligner-0.6B-hf in chunks (<5 min each)."""
    chunk_samples = max(1, int(chunk_seconds * sr))
    chunks = []
    for start_idx in range(0, len(wav), chunk_samples):
        end_idx = min(start_idx + chunk_samples, len(wav))
        chunks.append((start_idx / sr, wav[start_idx:end_idx]))

    t1 = time.perf_counter()
    asr_proc = Qwen3ASRProcessor.from_pretrained(ASR_MODEL_ID)
    asr_model = Qwen3ASRForConditionalGeneration.from_pretrained(ASR_MODEL_ID, dtype=dtype, device_map=device)
    print(f"Loaded {ASR_MODEL_ID} in {time.perf_counter() - t1:.2f}s")

    raw_outputs = []
    transcript_texts = []
    t2 = time.perf_counter()
    for idx, (_, chunk_wav) in enumerate(chunks, 1):
        inputs = asr_proc.apply_transcription_request(audio=chunk_wav, language=language, prompt=prompt).to(device, dtype=dtype)
        with torch.inference_mode():
            gen_ids = asr_model.generate(**inputs, max_new_tokens=4096)
        raw = asr_proc.batch_decode(gen_ids[:, inputs["input_ids"].shape[1]:], skip_special_tokens=True)[0]
        raw_outputs.append(raw)
        transcript_texts.append(asr_proc.extract_transcription(raw))
        print(f"  ASR chunk {idx}/{len(chunks)}: {raw[:90]!r}...")
    print(f"ASR inference finished in {time.perf_counter() - t2:.2f}s")
    _unload(asr_model)

    t3 = time.perf_counter()
    align_proc = Qwen3ASRProcessor.from_pretrained(ALIGNER_MODEL_ID)
    align_model = Qwen3ASRForTokenClassification.from_pretrained(ALIGNER_MODEL_ID, dtype=dtype, device_map=device)
    print(f"Loaded {ALIGNER_MODEL_ID} in {time.perf_counter() - t3:.2f}s")

    aligned_words = []
    t4 = time.perf_counter()
    for (offset_sec, chunk_wav), text in zip(chunks, transcript_texts):
        if not text.strip():
            continue
        align_inputs, word_lists = align_proc.prepare_forced_aligner_inputs(
            audio=chunk_wav, transcript=text, language=language
        )
        align_inputs = align_inputs.to(device)
        if "input_features" in align_inputs:
            align_inputs["input_features"] = align_inputs["input_features"].to(dtype)
        with torch.inference_mode():
            align_logits = align_model(**align_inputs).logits
        chunk_words = align_proc.decode_forced_alignment(
            align_logits,
            align_inputs["input_ids"],
            word_lists,
            align_model.config.timestamp_token_id,
            align_model.config.timestamp_segment_time,
        )[0]
        for w in chunk_words:
            aligned_words.append({
                "text": w["text"],
                "start_time": w["start_time"] + offset_sec,
                "end_time": w["end_time"] + offset_sec,
            })
    print(f"Forced alignment finished in {time.perf_counter() - t4:.2f}s ({len(aligned_words)} words)")
    _unload(align_model)
    return raw_outputs, aligned_words


def _diarize(wav, sr: int, device: str):
    t1 = time.perf_counter()
    diar_proc = Nemotron3DiarizationProcessor.from_pretrained(DIAR_MODEL_ID)
    diar_model = Nemotron3DiarizationForAudioFrameClassification.from_pretrained(DIAR_MODEL_ID, device_map=device)
    print(f"Loaded {DIAR_MODEL_ID} in {time.perf_counter() - t1:.2f}s")

    t2 = time.perf_counter()
    diar_inputs = diar_proc(wav, sampling_rate=sr, return_tensors="pt").to(device, dtype=diar_model.dtype)
    with torch.inference_mode():
        diar_logits = diar_model(**diar_inputs).logits
    turns = diar_proc.extract_speaker_dict(diar_logits, diar_inputs.attention_mask)[0]
    speakers = sorted({f"SPEAKER_{t['Speaker']:02d}" for t in turns})
    print(f"Diarization finished in {time.perf_counter() - t2:.2f}s ({len(turns)} turns, speakers={speakers})")
    _unload(diar_model)
    return turns


def _build_segments(aligned_words: list[dict], turns: list[dict], max_words: int = 25) -> list[dict]:
    segments = []
    cur_spk = None
    cur_start = None
    cur_end = None
    cur_words: list[str] = []

    for w in aligned_words:
        spk = _speaker_for(w["start_time"], w["end_time"], turns) or cur_spk or "UNKNOWN"
        if cur_spk is None:
            cur_spk = spk
            cur_start = w["start_time"]
            cur_end = w["end_time"]
            cur_words = [w["text"]]
        elif spk == cur_spk and len(cur_words) < max_words:
            cur_words.append(w["text"])
            cur_end = w["end_time"]
        else:
            segments.append({
                "start": cur_start,
                "end": cur_end,
                "speaker": cur_spk,
                "text": _join_tokens(cur_words),
            })
            cur_spk = spk
            cur_start = w["start_time"]
            cur_end = w["end_time"]
            cur_words = [w["text"]]

    if cur_words:
        segments.append({
            "start": cur_start,
            "end": cur_end,
            "speaker": cur_spk,
            "text": _join_tokens(cur_words),
        })
    return segments


def main():
    parser = argparse.ArgumentParser(description="Transcribe and diarize audio using Qwen3-ASR-1.7B + Nemotron-3-Diarization.")
    parser.add_argument("file", help="Path to local audio or video file.")
    parser.add_argument("--language", default=None, help="Optional language hint (default: auto-detect / code-switching).")
    parser.add_argument("--prompt", default=None, help="Optional context/hotwords prompt for Qwen3-ASR.")
    parser.add_argument("--chunk-seconds", type=int, default=240, help="Max chunk duration in seconds (must stay <=300s for aligner). Default: 240.")
    parser.add_argument("--output", default=None, help="Output base path (writes <base>.txt and <base>.srt).")
    parser.add_argument("--srt-only", action="store_true", help="Only write the .srt output file (skip .txt).")
    parser.add_argument("--no-speaker-prefix", action="store_true", help="Omit 'SPEAKER_XX: ' prefix from .srt cues (still splits cues on speaker turns).")
    args = parser.parse_args()

    if not os.path.exists(args.file):
        print(f"Error: File '{args.file}' not found.", file=sys.stderr)
        raise SystemExit(1)

    if args.chunk_seconds > 300:
        print("Warning: Qwen3-ForcedAligner-0.6B has a 300s limit; clamping --chunk-seconds to 240.", file=sys.stderr)
        args.chunk_seconds = 240

    device = "cuda:0" if torch.cuda.is_available() else "cpu"
    dtype = torch.bfloat16 if device.startswith("cuda") else torch.float32
    print(f"Using Python: {sys.executable} (device={device}, HF_HOME={os.environ.get('HF_HOME')})")

    t0 = time.perf_counter()
    wav, sr = librosa.load(args.file, sr=16000, mono=True)
    print(f"Loaded audio '{args.file}': {len(wav) / sr:.2f}s @ {sr}Hz in {time.perf_counter() - t0:.2f}s")

    raw_outputs, aligned_words = _transcribe_and_align(
        wav, sr, args.language, args.prompt, args.chunk_seconds, device, dtype
    )
    turns = _diarize(wav, sr, device)
    segments = _build_segments(aligned_words, turns)

    if torch.cuda.is_available():
        print(f"Peak CUDA memory allocated: {torch.cuda.max_memory_allocated() / 1024**3:.2f} GB")

    base = os.path.splitext(args.output)[0] if args.output else f"{os.path.splitext(args.file)[0]}_qwen_nemotron"
    txt_path = f"{base}.txt"
    srt_path = f"{base}.srt"

    if not args.srt_only:
        with open(txt_path, "w", encoding="utf-8") as f:
            f.write("=== RAW TRANSCRIPT ===\n")
            f.write("\n".join(raw_outputs) + "\n\n")
            f.write("=== DIARIZED TRANSCRIPT ===\n")
            for seg in segments:
                f.write(f"[{format_timestamp(seg['start'])}] {seg['speaker']}: {seg['text']}\n")
        print(f"Saved TXT to '{os.path.abspath(txt_path)}'")

    with open(srt_path, "w", encoding="utf-8") as f:
        for i, seg in enumerate(segments, 1):
            start_str = format_timestamp(seg["start"], include_ms=True)
            end_str = format_timestamp(seg["end"], include_ms=True)
            line_text = seg["text"] if args.no_speaker_prefix else f"{seg['speaker']}: {seg['text']}"
            f.write(f"{i}\n{start_str} --> {end_str}\n{line_text}\n\n")

    print(f"Saved SRT to '{os.path.abspath(srt_path)}'")


if __name__ == "__main__":
    main()
