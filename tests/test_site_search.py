"""«Busca X en amazon»: el buscador propio de la web, no una búsqueda en internet."""
import pytest
from PySide6.QtCore import QUrl

import assistant_tools as AT
import page_tools as P


class _View:
    def __init__(self, url):
        self._url = QUrl(url)

    def url(self):
        return self._url

    def page(self):
        return None


def _registry(url="https://www.amazon.es/s?k=x"):
    tools = P.PageTools(lambda: None)
    tools._view = lambda: _View(url)
    spec = AT.make_spec(tools.spec())
    reg = AT.AssistantToolRegistry.__new__(AT.AssistantToolRegistry)
    reg.specs = lambda: {"page": spec}
    return reg


@pytest.mark.parametrize("phrase, expected", [
    ("busca zapatillas nike en amazon", "search zapatillas nike"),
    ("Búscame fundas de piel para iPhone en Amazon", "search fundas de piel para iPhone"),
    ("busca auriculares en el buscador de la página", "search auriculares"),
    ("usa el buscador para buscar una freidora de aire", "search una freidora de aire"),
    ("escribe portátil gaming en el buscador", "search portátil gaming"),
    ("busca cafeteras en la tienda", "search cafeteras"),
])
def test_site_search_phrases(phrase, expected):
    assert _registry().match_direct(phrase) == ("page", expected)


def test_other_site_name_is_a_web_search():
    # En Amazon, «busca X en ebay» no es el buscador de esta web
    assert _registry().match_direct("busca zapatillas en ebay") is None
    assert _registry("https://www.ebay.es/").match_direct("busca zapatillas en ebay") == \
        ("page", "search zapatillas")


def test_plain_search_is_unchanged():
    assert _registry().match_direct("busca vuelos baratos a Tokio") is None


def test_site_search_runs_js_and_reports():
    tools = P.PageTools(lambda: None)
    calls, out = [], []
    tools._web_view = lambda done: _View("https://www.amazon.es/")
    tools._js = lambda view, expr, then: (calls.append(expr), then({"ok": True, "how": "button"}))
    tools.run("search zapatillas nike", lambda *r: out.append(r))
    assert calls == ['siteSearch("zapatillas nike")']
    assert out[0][0] and "amazon.es" in out[0][1]
    tools._js = lambda view, expr, then: then({"error": "nosearch"})
    tools.run("search poesía", lambda *r: out.append(r))
    assert not out[-1][0] and "buscador" in out[-1][1]


def test_prompt_and_script():
    assert "<page>search TEXT</page>" in P.PROMPT
    assert "K.siteSearch" in P.HINTS_JS and "formSearchUrl" in P.HINTS_JS
