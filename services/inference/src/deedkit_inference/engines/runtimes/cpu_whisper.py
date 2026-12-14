"""Offline language detection and non-Russian transcription on Linux CPU (ANYM-1010)."""

import gc
import wave
from pathlib import Path

from ... import media
from .common import require_dir


def samples(path):
    import numpy as np

    # Use the same bounded ffmpeg PCM windows as GigaAM. Never let the model open the original.
    with wave.open(str(path)) as source:
        pcm = source.readframes(source.getnframes())
    return np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0


class Runtime:
    def __init__(self, model, options):
        self.model, self.options = model, options

    def run(self, job):
        ffmpeg, scratch = self.options["ffmpeg"], self.options["scratch"]
        source = job["files"][0]
        if self.options["mode"] == "langid":
            wav = Path(scratch) / "langid.wav"
            try:
                if not media.chunk_wav(ffmpeg, source, 0, 30, wav, 120, str(wav.parent / media.MARKER_NAME)):
                    raise ValueError("audio_unreadable")
                language, confidence, _ = self.model.detect_language(audio=samples(wav))
                return {"language": language, "confidence": float(confidence)}
            finally:
                wav.unlink(missing_ok=True)

        result, language = [], job.get("language") or None
        for offset, _, wav in media.iter_chunks(ffmpeg, source, job["duration"], scratch):
            audio = samples(wav)
            if offset == 0 and job.get("verify_ru"):
                detected, confidence, _ = self.model.detect_language(audio=audio[:30 * 16000])
                if detected == "ru" and confidence >= 0.8:
                    return {"retry_ru": True}
            segments, info = self.model.transcribe(
                audio, language=language, beam_size=1, best_of=1, temperature=0,
                condition_on_previous_text=False, vad_filter=False,
            )
            result.extend({"start": offset + s.start, "end": offset + s.end, "text": s.text} for s in segments)
            language = language or info.language
        return {"segments": result, "language": language, "duration": job["duration"]}

    def unload(self):
        self.model = None
        gc.collect()


def load(paths, options):
    from faster_whisper import WhisperModel

    model = WhisperModel(require_dir(paths["model"]), device="cpu", cpu_threads=options["threads"],
                         num_workers=1, compute_type="int8", local_files_only=True)
    return Runtime(model, options)
