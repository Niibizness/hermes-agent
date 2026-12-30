"""Cold command and settings imports must work before the turn and voice runtimes load."""

import subprocess
import sys
from pathlib import Path
from types import MappingProxyType

from session_rules.api_content import extract_api_content_sidecar


def test_branch_copies_only_string_sidecars_verbatim():
    for text in ("", "  original\n"):
        assert extract_api_content_sidecar(MappingProxyType({"api_content": text})) == text
    assert extract_api_content_sidecar({}) is None
    assert extract_api_content_sidecar({"api_content": ["text"]}) is None


def test_command_and_config_imports_defer_runtime_modules():
    probe = """
import sys
from hermes_cli import cli_commands_mixin
from tui_gateway import methods_config_set
from gateway import session_tui_config
from agent.agent_runtime_helpers_placeholders import INTERRUPT_WAITING_FOR_MODEL_PREFIX

eager = {
    'agent.turn_context', 'agent.conversation_loop', 'speech.voice.live_engines',
    'speech.voice.live', 'speech.voice.grok_live', 'speech.voice.gemini_live', 'speech.voice.elevenlabs_live',
} & sys.modules.keys()
assert not eager, eager
"""
    subprocess.run([sys.executable, "-B", "-c", probe], cwd=Path(__file__).resolve().parents[2],
                   check=True, timeout=60)
