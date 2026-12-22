"""Config choices shared by voice clients without loading the live engines."""

from typing import Any, Optional

CHAINED_MODE = "chained"
AUTO_MODE = "auto"
_LIVE_ALIASES = {
    "gpt-live": ("gptlive", "live", "openai"),
    "grok-live": ("grok", "groklive", "grok-voice", "xai"),
    "gemini-live": ("geminilive", "gemini"),
    "elevenlabs-live": ("elevenlabs", "elevenlabslive", "eleven-live", "11labs"),
}
VOICE_CHAT_MODES = (AUTO_MODE, CHAINED_MODE, *_LIVE_ALIASES)
_ALIASES = {alias: mode for mode, aliases in _LIVE_ALIASES.items() for alias in aliases}
ELEVENLABS_LIVE_MODELS = ("eleven_realtime_v1_mini", "eleven_realtime_v1_max")


def normalize_voice_chat_mode(raw: Any) -> Optional[str]:
    """A canonical mode for ``raw`` (any spelling), or None when it names nothing."""
    word = str(raw or "").strip().lower().replace("_", "-")
    if word in VOICE_CHAT_MODES:
        return word
    return _ALIASES.get(word)
