"""Russian speech on the CPU, inside the enrichment child, from a preinstalled model directory only.

An audio profile with `russian_model` lets Whisper name the language on the first 30 seconds; Russian then goes to
GigaAM v3 and every other language stays with Whisper. Measured 2026-12-26 on public Russian samples with two CPU
threads: GigaAM int8 6 % word errors at 30-45 times real time in 0.5 GB, Whisper small 14-20 % at 3-5 times.
"""
from types import SimpleNamespace

SAMPLE_RATE=16000
LANGUAGE_SECONDS=30
VAD_ABOVE_SECONDS=25  # GigaAM reads a short utterance whole; longer audio is cut at pauses by Silero.
THREADS=2


def russian_segments(engine,path,directory):
    """(segments, decoded seconds) of a Russian recording; None for the segments when Whisper hears another language."""
    from faster_whisper import decode_audio
    audio=decode_audio(str(path),sampling_rate=SAMPLE_RATE)
    seconds=len(audio)/SAMPLE_RATE
    if engine.detect_language(audio[:LANGUAGE_SECONDS*SAMPLE_RATE])[0]!='ru':return None,seconds
    import onnx_asr
    import onnxruntime
    options=onnxruntime.SessionOptions()
    options.intra_op_num_threads=THREADS;options.inter_op_num_threads=1
    settings={'providers':['CPUExecutionProvider'],'sess_options':options}
    model=onnx_asr.load_model('gigaam-v3-e2e-rnnt',path=directory,quantization='int8',**settings)
    if seconds<=VAD_ABOVE_SECONDS:
        return [SimpleNamespace(start=0.0,end=seconds,text=str(model.recognize(audio,sample_rate=SAMPLE_RATE)))],seconds
    vad=onnx_asr.load_vad('silero',path=directory,**settings)
    return model.with_vad(vad).recognize(audio,sample_rate=SAMPLE_RATE),seconds
