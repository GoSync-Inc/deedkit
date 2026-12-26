"""Native runtime checks without an audio device, model credentials or provider session."""
import importlib
import sys
import subprocess
from pathlib import Path


def test_supported_python_and_native_runtime_imports():
    assert sys.version_info[:2] == (3, 13)
    result = subprocess.run([sys.executable, '-c', "import importlib; names=['pipecat.services.google.gemini_live.llm','pipecat.transports.smallwebrtc.transport','pipecat.audio.vad.silero','pipecat.flows','ntgcalls','pytgcalls','av','onnxruntime','voice','live_flows']; [importlib.import_module(name) for name in names]"], capture_output=True, text=True, timeout=90)
    assert result.returncode == 0, result.stderr[-2000:]
    adapter = importlib.import_module('anymsg')
    assert Path(adapter.__file__).resolve() == Path(__file__).resolve().parents[1] / 'anymsg.py'
    assert hasattr(adapter, 'UnconfiguredArchive')


# spec: ANYM-385
def test_webrtc_opus_round_trip_without_media_executables(monkeypatch):
    from fractions import Fraction

    monkeypatch.setenv("PATH", "")
    import av
    import numpy as np
    from aiortc.codecs.opus import OpusDecoder, OpusEncoder
    from aiortc.jitterbuffer import JitterFrame

    tone = (np.sin(np.arange(960) * 2 * np.pi * 440 / 48000) * 4000).astype(np.int16)
    frame = av.AudioFrame.from_ndarray(tone[None, :], format="s16", layout="mono")
    frame.sample_rate, frame.time_base, frame.pts = 48000, Fraction(1, 48000), 0
    packets, timestamp = OpusEncoder().encode(frame)
    packet, = packets
    decoded, = OpusDecoder().decode(JitterFrame(packet, timestamp))
    assert decoded.sample_rate == 48000 and decoded.samples == 960
    assert np.max(np.abs(decoded.to_ndarray())) > 100


# spec: ANYM-617
def test_call_records_name_the_installed_pipecat_version(tmp_path):
    from importlib.metadata import version
    from core import BriefInput, VoiceService
    from test_tasks import BRIEF
    assert version('pipecat-ai')=='1.14.0'
    store=VoiceService(tmp_path)
    call=store.start(store.prepare(BriefInput(**BRIEF),[])['id'])
    assert call['engine']=='Pipecat 1.14.0'
    store.close()
