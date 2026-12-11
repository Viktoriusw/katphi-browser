"""Rellenar formularios por voz: detección de la petición y orden <page>fill>."""
import assistant_tools as AT
import page_tools as P


def _norm(text):
    text = text.lower()
    for a, b in zip("áéíóú", "aeiou"):
        text = text.replace(a, b)
    return text


def test_form_intent_detects_long_dictation():
    tools = P.PageTools(lambda: None)
    long_msg = ("necesito que me ayudes a rellenar este formulario. Me llamo Víctor. La empresa es Katphi. "
                "Mi correo electrónico es ana arroba proton punto me. Mi teléfono es 600000000. " * 2)
    assert len(long_msg) > 160
    assert tools.form_intent(_norm(long_msg))
    assert tools.form_intent(_norm("Datos para rellenar este formulario. Mi nombre completo, Ana"))
    assert tools.form_intent(_norm("completa los campos con mis datos"))


def test_form_intent_ignores_other_orders():
    tools = P.PageTools(lambda: None)
    for msg in ("envía el formulario", "busca formularios de hacienda", "qué es un formulario"):
        assert not tools.form_intent(_norm(msg)), msg


def test_parse_fill():
    pairs = P.PageTools.parse_fill("1=Víctor Rosuero | 2=Katphi | País=España | 4= | basura")
    assert pairs == [{"n": 1, "label": "", "value": "Víctor Rosuero"},
                     {"n": 2, "label": "", "value": "Katphi"},
                     {"n": 0, "label": "País", "value": "España"}]
    assert P.PageTools.parse_fill("1: Ana; 2: Madrid") == [{"n": 1, "label": "", "value": "Ana"},
                                                          {"n": 2, "label": "", "value": "Madrid"}]


def test_only_form_needs_the_model():
    spec = AT.make_spec(P.PageTools(lambda: None).spec())
    assert spec.uses_llm("form")
    assert not spec.uses_llm("click 3")
    assert not spec.uses_llm("fill 1=Ana")


def test_prompt_explains_form_flow():
    assert "<page>form</page>" in P.PROMPT and "<page>fill" in P.PROMPT


def test_dictated_email_becomes_address():
    import sys, os
    import pytest
    voice = os.path.join(os.path.dirname(__file__), "..", "plugins", "voice_control")
    if not os.path.isfile(os.path.join(voice, "voice_wake.py")):
        pytest.skip("plugin voice_control no disponible")
    sys.path.insert(0, voice)
    from voice_wake import dictated_symbols as d
    assert d("Mi dirección de correo electrónico es bickrosdebarrobaproton.me.") == \
        "Mi dirección de correo electrónico es bickrosdeb@proton.me."
    assert d("Mi correo es BigRosDevarroba.proton.me.") == "Mi correo es bigrosdev@proton.me."
    assert d("ana punto lopez arroba gmail punto com y nada más") == "ana.lopez@gmail.com y nada más"
    assert d("victor guion bajo r arroba katphi.com") == "victor_r@katphi.com"
    for text in ("compré una arroba de trigo", "el arroba es un símbolo. Vale.", "Escribe a Ana"):
        assert d(text) == text
