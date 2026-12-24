"""Exercise the Python 3.10 reader on every CI interpreter."""
from pathlib import Path

import pytest

from agent_relay import config


@pytest.mark.parametrize("path", sorted((Path(__file__).resolve().parents[1] / "configs").glob("*.toml")),
                         ids=lambda path: path.name)
def test_example_toml(path):
    text = path.read_text(encoding="utf-8")
    parsed = config._loads_toml_fallback(text)
    assert parsed
    if config.tomllib:
        assert parsed == config.tomllib.loads(text)


def test_multiline_arrays(monkeypatch):
    monkeypatch.setattr(config, "tomllib", None)
    text = r'''
[meta]
sources = [ # ]
    "a#]", # [
    ["b\"[", 'c,'],
]
ready = true
'''
    assert config.loads_toml(text) == {"meta": {"sources": ["a#]", ['b"[', "c,"]], "ready": True}}
    with pytest.raises(ValueError, match="Unclosed"):
        config.loads_toml("sources = [\n 1, # ]")


def test_fallback_provider_keys():
    text = """[providers.my-cli.env]
LABEL = "one # two"
[providers."peer.2".capabilities]
resume = false
"""
    providers = config._loads_toml_fallback(text)["providers"]
    assert providers == {"my-cli": {"env": {"LABEL": "one # two"}}, "peer.2": {"capabilities": {"resume": False}}}
