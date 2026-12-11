"""La voz solo reconoce al usuario: el navegador no habla y todo se responde por escrito."""
import os
import sys

import assistant_tools as AT
import page_tools as P

import pytest

_VOICE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      "plugins", "voice_control")
if not os.path.isfile(os.path.join(_VOICE, "voice_wake.py")):
    pytest.skip("plugin voice_control no disponible", allow_module_level=True)
sys.path.insert(0, _VOICE)
import voice_wake as W  # noqa: E402


class _Page:
    def __init__(self, title):
        self._title = title

    def title(self):
        return self._title


class _View:
    def __init__(self, title="Noticia"):
        self._page = _Page(title)

    def page(self):
        return self._page


def _tools(blocks, title="Noticia"):
    tools = P.PageTools(lambda: None)
    tools._web_view = lambda done: _View(title)
    tools._js = lambda view, code, then: then(blocks)
    return tools


def _run(tools, arg):
    out = []
    tools.run(arg, lambda ok, msg, fb: out.append((ok, msg, fb)))
    return out[-1]


BLOCKS = [{"t": "h1", "x": "Portada"}, {"t": "p", "x": "Texto de la portada."},
          {"t": "h2", "x": "Deportes"}, {"t": "p", "x": "Ganó el equipo local."}]


def test_no_spoken_only_commands():
    for phrase in ("repite", "otra vez", "mas rapido", "mas despacio", "pausa", "sigue", "siguiente"):
        assert W.parse_voice_command(phrase) is None, phrase
    assert W.parse_voice_command("deja de escuchar") == "handsfree_off"
    assert W.parse_voice_command("cancela") == "stop"


def test_read_command_works_without_voice_plugin():
    spec = AT.make_spec(P.PageTools(lambda: None).spec())
    assert not spec.uses_llm("read")
    assert any(p.match("lee la pagina") for p, _ in spec.direct)
    assert "aloud" not in P.PROMPT


def test_read_short_page_shows_text_in_chat():
    ok, msg, fb = _run(_tools(BLOCKS), "read")
    assert ok and "Ganó el equipo local." in msg and "Portada" in msg
    assert fb.startswith("[Page] Text")


def test_read_long_page_lists_headings():
    long_blocks = BLOCKS + [{"t": "p", "x": "palabra " * 600}]
    ok, msg, _ = _run(_tools(long_blocks), "read")
    assert ok and "1. Portada" in msg and "2. Deportes" in msg
    assert "palabra palabra" not in msg


def test_read_section_shows_only_that_section():
    ok, msg, _ = _run(_tools(BLOCKS), "read section 2")
    assert ok and msg.startswith("Deportes.") and "Ganó" in msg and "portada" not in msg
    ok, msg, _ = _run(_tools(BLOCKS), "read section 9")
    assert not ok


def test_join_chunks_is_capped():
    text = P._join_chunks([{"text": "x " * 3000, "heading": None}])
    assert len(text) <= P.SHOW_CHARS + 2 and text.endswith("…")
