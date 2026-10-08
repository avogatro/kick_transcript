import os
import re
import sys
from typing import Any, Dict
from .utils import format_timestamp, ensure_package_installed

class WhisperTranscriber:
    def __init__(self, model_size="turbo"):
        self.model_size = model_size
        self.model = None

    def _load_model(self):
        if self.model is None:
            ensure_package_installed("openai-whisper", "whisper")
            ensure_package_installed("torch")
            import whisper
            import torch
            device = "cuda" if torch.cuda.is_available() else "cpu"
            print(f"Loading Whisper model '{self.model_size}' on {device.upper()}...")
            self.model = whisper.load_model(self.model_size, device=device)

    def transcribe(self, file_path, vocabulary="", offset_seconds=0, word_timestamps=False):
        self._load_model()
        import torch
        device = "cuda" if torch.cuda.is_available() else "cpu"
        fp16_val = True if device == "cuda" else False

        print(f"Transcribing '{file_path}'...")
        transcribe_kwargs: Dict[str, Any] = {"fp16": fp16_val}
        if word_timestamps:
            transcribe_kwargs["word_timestamps"] = True
        if vocabulary:
            transcribe_kwargs["initial_prompt"] = vocabulary
            transcribe_kwargs["carry_initial_prompt"] = True

        assert self.model is not None
        result = self.model.transcribe(file_path, **transcribe_kwargs)
        
        transcript_lines = []
        for segment in result.get("segments", []):
            seg_start = segment["start"] + offset_seconds
            timestamp = format_timestamp(seg_start)
            text = segment["text"].strip()
            transcript_lines.append(f"[{timestamp}] {text}")
            
        return "\n".join(transcript_lines), result.get("segments", [])

class DiarizedWhisperTranscriber(WhisperTranscriber):
    """
    Original openai-whisper transcription + pyannote.audio speaker diarization.
    Produces lines like '[HH:MM:SS] SPEAKER_00: text'. Needs HF_TOKEN for the gated pyannote model.
    """
    def __init__(self, model_size="turbo", hf_token=None, num_speakers=None,
                 min_speakers=None, max_speakers=None,
                 diarization_model="pyannote/speaker-diarization-community-1",
                 voices_dir="voices", speaker_map=None, voice_threshold=0.6, save_voices=False,
                 embedding_model="pyannote/wespeaker-voxceleb-resnet34-LM", debug=False):
        super().__init__(model_size=model_size)
        self.hf_token = hf_token
        self.debug = debug
        self.num_speakers = num_speakers
        self.min_speakers = min_speakers
        self.max_speakers = max_speakers
        self.diarization_model = diarization_model
        self.voices_dir = voices_dir
        self.speaker_map = speaker_map or {}      # e.g. {"SPEAKER_01": "Sneako"} (manual, highest priority)
        self.voice_threshold = voice_threshold    # max cosine distance to accept a voice match
        self.save_voices = save_voices            # store audio of manually mapped speakers as new references
        self.embedding_model = embedding_model

    SAMPLE_RATE = 16000
    AUDIO_EXTS = (".mp3", ".wav", ".m4a", ".flac", ".ogg")

    def _speaker_audio(self, waveform, turns, speaker, max_seconds=30.0, min_seconds=3.0):
        """Concatenates the speaker's longest turns (up to max_seconds). None if too little audio."""
        import torch
        sr = self.SAMPLE_RATE
        own = sorted(((e - s, s, e) for s, e, spk in turns if spk == speaker), reverse=True)
        parts, total = [], 0.0
        for dur, s, e in own:
            if total >= max_seconds:
                break
            take_end = e if total + dur <= max_seconds else s + (max_seconds - total)
            parts.append(waveform[:, int(s * sr):int(take_end * sr)])
            total += take_end - s
        if total < min_seconds:
            return None
        return torch.cat(parts, dim=1)

    def _load_reference_voices(self):
        """Returns {name: waveform} from voices_dir (file name without extension = speaker name)."""
        import torch
        import whisper
        refs = {}
        if not self.voices_dir or not os.path.isdir(self.voices_dir):
            return refs
        for fn in sorted(os.listdir(self.voices_dir)):
            stem, ext = os.path.splitext(fn)
            if ext.lower() in self.AUDIO_EXTS:
                audio = whisper.load_audio(os.path.join(self.voices_dir, fn))[: 60 * self.SAMPLE_RATE]
                refs[stem] = torch.from_numpy(audio).unsqueeze(0)
        return refs

    def _match_voices(self, waveform, turns, labels, exclude_names):
        """Matches diarization labels to reference voices. Returns {label: name}."""
        refs = {n: w for n, w in self._load_reference_voices().items() if n not in exclude_names}
        if not refs or not labels:
            return {}
        try:
            import numpy as np
            import torch
            from pyannote.audio import Model, Inference
            from scipy.spatial.distance import cdist

            device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
            try:
                model = Model.from_pretrained(self.embedding_model, token=self.hf_token)
            except TypeError:
                model = Model.from_pretrained(self.embedding_model, use_auth_token=self.hf_token)
            inference = Inference(model, window="whole", device=device)

            def embed(wav):
                emb = inference({"waveform": wav, "sample_rate": self.SAMPLE_RATE})
                return np.asarray(emb).reshape(-1)

            label_embs = {}
            for label in labels:
                audio = self._speaker_audio(waveform, turns, label)
                if audio is not None:
                    label_embs[label] = embed(audio)
            if not label_embs:
                return {}
            ref_names = list(refs)
            ref_embs = np.stack([embed(refs[n]) for n in ref_names])
            lab_list = list(label_embs)
            dist = cdist(np.stack([label_embs[l] for l in lab_list]), ref_embs, metric="cosine")

            for i, l in enumerate(lab_list):
                print("  voice distances " + l + ": " + ", ".join(f"{n}={dist[i, j]:.2f}" for j, n in enumerate(ref_names)))

            result, used = {}, set()
            for d, i, j in sorted((dist[i, j], i, j) for i in range(len(lab_list)) for j in range(len(ref_names))):
                l, n = lab_list[i], ref_names[j]
                if d > self.voice_threshold:
                    break
                if l not in result and n not in used:
                    result[l] = n
                    used.add(n)
            return result
        except Exception as e:
            print(f"Warning: voice matching failed ({e}); continuing without it.", file=sys.stderr)
            return {}

    def _save_voice_samples(self, waveform, turns, mapping):
        from scipy.io import wavfile
        os.makedirs(self.voices_dir, exist_ok=True)
        for label, name in mapping.items():
            existing = [f for f in os.listdir(self.voices_dir) if os.path.splitext(f)[0] == name]
            if existing:
                print(f"  voice for '{name}' already exists ({existing[0]}); not overwriting.")
                continue
            audio = self._speaker_audio(waveform, turns, label, max_seconds=60.0)
            if audio is None:
                print(f"  not enough audio from {label} to save a voice for '{name}'.")
                continue
            path = os.path.join(self.voices_dir, f"{name}.wav")
            wavfile.write(path, self.SAMPLE_RATE, audio.squeeze(0).numpy())
            print(f"  saved voice reference: {path}")

    def _resolve_names(self, waveform, turns):
        """Returns {label: real name}. Priority: manual --speaker-map, then voice reference match."""
        labels = sorted({spk for _, _, spk in turns})
        mapping = {l: n for l, n in self.speaker_map.items() if l in labels}
        unknown = [l for l in self.speaker_map if l not in labels]
        if unknown:
            print(f"Warning: --speaker-map labels not found in diarization: {', '.join(unknown)} (found: {', '.join(labels)})",
                  file=sys.stderr)

        remaining = [l for l in labels if l not in mapping]
        print("Matching speakers against reference voices...")
        mapping.update(self._match_voices(waveform, turns, remaining, exclude_names=set(mapping.values())))

        if self.save_voices and self.speaker_map:
            self._save_voice_samples(waveform, turns, {l: n for l, n in mapping.items() if l in self.speaker_map})

        print("Speakers:")
        for l in labels:
            talk = sum(e - s for s, e, spk in turns if spk == l)
            how = "manual" if l in self.speaker_map else "voice match"
            print(f"  {l}: {mapping[l] + f' ({how})' if l in mapping else 'UNIDENTIFIED'}  [{talk / 60:.1f} min]")
        return mapping

    def _diarize(self, file_path):
        """Returns ([(start, end, speaker)], waveform), or (None, None) on failure."""
        if not self.hf_token:
            print("Warning: no HF_TOKEN found; skipping diarization. "
                  "Set HF_TOKEN in .env (and accept the pyannote model terms).", file=sys.stderr)
            return None, None
        ensure_package_installed("pyannote.audio")
        try:
            import torch
            import whisper
            from pyannote.audio import Pipeline

            device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
            print(f"Running speaker diarization ({self.diarization_model}) on {device.type.upper()}...")
            try:
                pipeline = Pipeline.from_pretrained(self.diarization_model, token=self.hf_token)
            except TypeError:
                pipeline = Pipeline.from_pretrained(self.diarization_model, use_auth_token=self.hf_token)
            pipeline.to(device)

            # Decode with ffmpeg ourselves (16 kHz mono) to avoid torchcodec decoding issues on Windows.
            audio = whisper.load_audio(file_path)
            waveform = torch.from_numpy(audio).unsqueeze(0)

            kwargs: Dict[str, Any] = {}
            if self.num_speakers:
                kwargs["num_speakers"] = self.num_speakers
            else:
                if self.min_speakers:
                    kwargs["min_speakers"] = self.min_speakers
                if self.max_speakers:
                    kwargs["max_speakers"] = self.max_speakers

            output = pipeline({"waveform": waveform, "sample_rate": 16000}, **kwargs)
            annotation = getattr(output, "speaker_diarization", output)  # 4.x output vs 3.x Annotation
            return [(t.start, t.end, spk) for t, _, spk in annotation.itertracks(yield_label=True)], waveform
        except Exception as e:
            print(f"Warning: diarization failed ({e}); continuing without speakers.", file=sys.stderr)
            return None, None

    @staticmethod
    def _speaker_shares(seg_start, seg_end, turns):
        """Fraction of the segment's duration covered by each diarization label (can sum to <1 or >1 with overlap)."""
        dur = max(seg_end - seg_start, 1e-6)
        overlap: Dict[str, float] = {}
        for t_start, t_end, spk in turns:
            o = min(seg_end, t_end) - max(seg_start, t_start)
            if o > 0:
                overlap[spk] = overlap.get(spk, 0.0) + o
        return {k: v / dur for k, v in sorted(overlap.items(), key=lambda kv: -kv[1])}

    @staticmethod
    def _speaker_for(seg_start, seg_end, turns):
        overlap: Dict[str, float] = {}
        for t_start, t_end, spk in turns:
            o = min(seg_end, t_end) - max(seg_start, t_start)
            if o > 0:
                overlap[spk] = overlap.get(spk, 0.0) + o
        return max(overlap, key=lambda k: overlap[k]) if overlap else None

    def transcribe(self, file_path, vocabulary="", offset_seconds=0):
        # Request word_timestamps so we can detect interruptions / speaker cut-offs inside a segment
        _, segments = super().transcribe(file_path, vocabulary=vocabulary, offset_seconds=offset_seconds, word_timestamps=True)
        turns, waveform = self._diarize(file_path)
        names = self._resolve_names(waveform, turns) if turns else {}

        if not turns:
            lines = [f"[{format_timestamp(s['start'] + offset_seconds)}] {s['text'].strip()}" for s in segments]
            return "\n".join(lines), segments

        # Perform word-level sub-segmentation
        split_segments = []
        for seg in segments:
            words = seg.get("words", [])
            if not words:
                # Fallback to segment-level if words are missing
                label = self._speaker_for(seg["start"], seg["end"], turns)
                seg["speaker"] = names.get(label, label)
                split_segments.append(seg)
                continue

            current_speaker = None
            current_words = []
            chunk_start = None

            for w in words:
                w_start = w.get("start", seg["start"])
                w_end = w.get("end", seg["end"])
                w_text = w.get("word", "")

                w_label = self._speaker_for(w_start, w_end, turns)
                w_speaker = names.get(w_label, w_label)

                # Initialize first word
                if current_speaker is None:
                    current_speaker = w_speaker
                    chunk_start = w_start
                    current_words = [w_text]
                elif w_speaker == current_speaker:
                    current_words.append(w_text)
                else:
                    # Speaker changed mid-segment! Flush the previous speaker's chunk
                    chunk_text = "".join(current_words).strip()
                    if chunk_text:
                        split_segments.append({
                            "start": chunk_start,
                            "end": w_start,
                            "speaker": current_speaker,
                            "text": chunk_text
                        })
                    current_speaker = w_speaker
                    chunk_start = w_start
                    current_words = [w_text]

            # Flush remaining words in the segment
            if current_words:
                chunk_text = "".join(current_words).strip()
                if chunk_text:
                    split_segments.append({
                        "start": chunk_start,
                        "end": seg["end"],
                        "speaker": current_speaker,
                        "text": chunk_text
                    })

        lines = []
        debug_lines = []
        for seg in split_segments:
            ts = format_timestamp(seg["start"] + offset_seconds)
            text = seg["text"].strip()
            speaker = seg.get("speaker")
            if self.debug:
                shares = self._speaker_shares(seg["start"], seg["end"], turns)
                detail = " ".join(f"{names.get(k, k)}={v:.0%}" for k, v in shares.items()) or "no speech detected"
                debug_lines.append(f"[{ts}] ({seg['end'] - seg['start']:.1f}s) {speaker} <{detail}>: {text}")
            lines.append(f"[{ts}] {speaker}: {text}" if speaker else f"[{ts}] {text}")

        if self.debug and turns:
            with open("transcript_debug.txt", "w", encoding="utf-8") as f:
                f.write("\n".join(debug_lines))
            with open("diarization_turns.txt", "w", encoding="utf-8") as f:
                for s, e, spk in sorted(turns):
                    f.write(f"[{format_timestamp(s + offset_seconds)}.{int((s % 1) * 1000):03d} -> "
                            f"{format_timestamp(e + offset_seconds)}.{int((e % 1) * 1000):03d}] {names.get(spk, spk)} ({spk})\n")
            print("Debug files written: transcript_debug.txt (per-line speaker shares), diarization_turns.txt (raw pyannote turns)")
        return "\n".join(lines), split_segments

def clean_vtt_content(vtt_content):
    """
    Cleans WEBVTT content, deduplicating lines and removing tags.
    """
    blocks = re.split(r'\n\s*\n', vtt_content)
    clean_lines = []
    last_text = ""
    
    for block in blocks:
        lines = block.strip().split('\n')
        if len(lines) < 2:
            continue
        
        timestamp_line = ""
        text_lines = []
        for line in lines:
            if '-->' in line:
                timestamp_line = line
            elif timestamp_line and not any(line.startswith(s) for s in ['WEBVTT', 'Kind:', 'Language:']):
                text_lines.append(line)
        
        if timestamp_line and text_lines:
            start_time = timestamp_line.split('-->')[0].strip()
            text = ' '.join(text_lines)
            text = re.sub(r'<[^>]+>', '', text)
            
            if text and text != last_text:
                if text.startswith(last_text) or last_text in text:
                    pass
                elif last_text.startswith(text):
                    continue
                else:
                    clean_lines.append((start_time, text))
                last_text = text

    final_output = []
    for t, txt in clean_lines:
        if final_output and final_output[-1].split('] ')[1] == txt:
            continue
        final_output.append(f"[{t}] {txt}")

    return '\n'.join(final_output)

def generate_srt(segments, offset_seconds=0):
    """
    Generates SRT content from Whisper segments.
    """
    srt_blocks = []
    for i, segment in enumerate(segments):
        start_str = format_timestamp(segment["start"] + offset_seconds, include_ms=True)
        end_str = format_timestamp(segment["end"] + offset_seconds, include_ms=True)
        text = segment["text"].strip()
        if segment.get("speaker"):
            text = f"{segment['speaker']}: {text}"
        srt_blocks.append(f"{i+1}\n{start_str} --> {end_str}\n{text}\n")
    return "\n".join(srt_blocks)
