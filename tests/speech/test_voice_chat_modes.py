"""The choices offered by config validation must track the actual live engines."""

from speech.voice.chat_modes import AUTO_MODE, CHAINED_MODE, ELEVENLABS_LIVE_MODELS, VOICE_CHAT_MODES
from speech.voice.elevenlabs_live import DEFAULT_ELEVENLABS_LIVE_MODEL
from speech.voice.live_engines import LIVE_ENGINES


def test_config_choices_match_engine_registration():
    assert VOICE_CHAT_MODES == (AUTO_MODE, CHAINED_MODE, *LIVE_ENGINES)
    assert DEFAULT_ELEVENLABS_LIVE_MODEL in ELEVENLABS_LIVE_MODELS
