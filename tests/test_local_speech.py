"""Russian speech goes to the Russian model of a local profile, every other language to Whisper; no model is loaded."""
import sys
from types import SimpleNamespace

import pytest

from messaging_service import enrichment_providers as models


@pytest.fixture()
def speech(tmp_path, monkeypatch):
    calls = []

    class SyntheticWhisper:
        language = 'ru'

        def __init__(self, path, **options): pass

        def detect_language(self, audio): return self.language, 0.9, []

        def transcribe(self, path, **options):
            calls.append(('whisper', options.get('vad_filter')))
            return iter([SimpleNamespace(start=0, end=1, text='Harbour')]), SimpleNamespace(duration=1.0)

    class SyntheticGiga:
        def recognize(self, audio, sample_rate):
            calls.append(('russian', len(audio)//sample_rate))
            return 'Маяк.'

        def with_vad(self, vad):
            return SimpleNamespace(recognize=lambda audio, sample_rate: iter([
                SimpleNamespace(start=0.5, end=20.0, text='Маяк.'), SimpleNamespace(start=21.0, end=40.0, text='Гавань.')]))

    whisper, russian = tmp_path/'whisper', tmp_path/'gigaam'
    whisper.mkdir()
    russian.mkdir()
    recording = tmp_path/'synthetic.ogg'
    recording.write_bytes(b'synthetic')
    state = SimpleNamespace(seconds=5, whisper=SyntheticWhisper, calls=calls, recording=recording, russian=russian)
    monkeypatch.setitem(sys.modules, 'faster_whisper', SimpleNamespace(WhisperModel=SyntheticWhisper,
        decode_audio=lambda path, sampling_rate: [0.0]*(state.seconds*sampling_rate)))
    monkeypatch.setitem(sys.modules, 'onnxruntime', SimpleNamespace(SessionOptions=SimpleNamespace))
    monkeypatch.setitem(sys.modules, 'onnx_asr', SimpleNamespace(load_model=lambda name, path, **_: SyntheticGiga(), load_vad=lambda name, path, **_: None))
    monkeypatch.setattr(models, 'audio_duration', lambda path, maximum: float(state.seconds))
    state.profile = models.validate_profile({'provider': 'faster_whisper', 'model': str(whisper), 'russian_model': str(russian),
        'max_audio_seconds': 3600}, 'audio')
    return state


# spec: ANYM-1016
def test_a_russian_voice_note_is_read_by_the_russian_model(speech):
    result = models.infer_audio(speech.profile, speech.recording, 'audio/ogg')
    assert result['text'] == 'Маяк.' and result['metadata']['segments'] == [{'start': 0.0, 'end': 5.0, 'text': 'Маяк.'}]
    assert speech.calls == [('russian', 5)]


# spec: ANYM-1016
@pytest.mark.parametrize('language,stated,truncated', [('ru', 60.0, True), ('ru', 5.5, False), ('en', 60.0, True)])
def test_a_recording_that_decodes_to_less_than_its_length_is_not_a_complete_transcript(speech, monkeypatch, language, stated, truncated):
    monkeypatch.setattr(speech.whisper, 'language', language)
    monkeypatch.setattr(models, 'audio_duration', lambda path, maximum: stated)
    assert models.infer_audio(speech.profile, speech.recording, 'audio/ogg')['metadata']['audio_truncated'] is truncated


# spec: ANYM-1016
def test_a_long_russian_recording_is_cut_at_pauses(speech):
    speech.seconds = 41
    result = models.infer_audio(speech.profile, speech.recording, 'audio/ogg')
    assert result['text'] == 'Маяк.\nГавань.' and result['metadata']['segments'][1]['start'] == 21.0


# spec: ANYM-1016
def test_another_language_stays_with_whisper(speech, monkeypatch):
    monkeypatch.setattr(speech.whisper, 'language', 'en')
    assert models.infer_audio(speech.profile, speech.recording, 'audio/ogg')['text'] == 'Harbour'
    assert speech.calls == [('whisper', True)]


# spec: ANYM-1016
def test_a_missing_russian_model_is_named_and_a_profile_cannot_point_elsewhere(speech):
    speech.russian.rmdir()
    with pytest.raises(models.ModelError, match='^local_model_not_installed$'):
        models.infer_audio(speech.profile, speech.recording, 'audio/ogg')
    for wrong in ({'russian_model': 'gigaam-v3'}, {'provider': 'openai', 'model': 'whisper-1', 'russian_model': '/models/gigaam'}):
        with pytest.raises(ValueError):
            models.validate_profile({'provider': 'faster_whisper', 'model': '/models/whisper', **wrong}, 'audio')
