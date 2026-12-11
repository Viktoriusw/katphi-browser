"""Plugin Scraping (premium-plugins/scraping): título y precio de tarjetas de producto."""
import os
import sys

import pytest

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                   "premium-plugins", "scraping")
if not os.path.isfile(os.path.join(SRC, "scraping_integration.py")):
    pytest.skip("fuente del plugin Scraping no disponible", allow_module_level=True)
sys.path.insert(0, SRC)

from bs4 import BeautifulSoup  # noqa: E402
import scraping_integration as SI  # noqa: E402

AMAZON_CARD = """<div data-component-type="s-search-result">
  <a href="/dp/B0X"><img src="https://img/1.jpg" alt="foto"></a>
  <div data-cy="title-recipe"><h2 class="a-size-mini"><span>NIKE</span></h2>
  <a href="/dp/B0X"><h2><span>Hombre Run Defy Road Running Shoes</span></h2></a></div>
  <span class="a-price" data-a-color="base"><span class="a-offscreen">41,99 €</span>
    <span aria-hidden="true"><span class="a-price-whole">41<span class="a-price-decimal">,</span></span><span
    class="a-price-fraction">99</span><span class="a-price-symbol">€</span></span></span>
  <span class="a-price a-text-price" data-a-strike="true"><span class="a-offscreen">59,99 €</span></span>
</div>"""


def _info(html):
    integ = SI.ScrapingIntegration()
    integ.current_url = "https://www.amazon.es/s?k=nike"
    el = BeautifulSoup(html, "html.parser").find(attrs={"data-component-type": True}) \
        or BeautifulSoup(html, "html.parser").find()
    return integ._bs4_product_info_own(el)


def test_amazon_card_full_price_and_brand_title():
    info = _info(AMAZON_CARD)
    assert info["price"] == "41,99 €"            # no «41 ,» ni el precio tachado
    assert info["title"] == "NIKE Hombre Run Defy Road Running Shoes"
    assert info["link"] == "https://www.amazon.es/dp/B0X"


def test_split_price_without_hidden_text_is_joined():
    html = ('<div class="card"><h3>Lámpara</h3><a href="/p/1">ver</a>'
            '<span class="price"><span class="int">12</span> , <span class="dec">50</span> €</span></div>')
    assert _info(html)["price"] == "12,50 €"


def test_simple_card_unchanged():
    html = '<div class="card"><h3>Silla</h3><span class="price">19,95 €</span><a href="/s">x</a></div>'
    info = _info(html)
    assert info["title"] == "Silla" and info["price"] == "19,95 €"


def test_truncated_title_is_completed_from_link_title():
    html = ('<article class="product_pod"><a href="/b/1"><img src="/c.jpg" alt="A Light in the Attic"></a>'
            '<h3><a href="/b/1" title="A Light in the Attic">A Light in the ...</a></h3>'
            '<p class="price_color">£51.77</p></article>')
    assert _info(html)["title"] == "A Light in the Attic"


def test_price_heading_is_not_taken_as_brand():
    html = ('<div class="thumbnail"><img src="/l.png"><h4 class="price">$295.99</h4>'
            '<h4><a href="/p/1" class="title" title="Asus VivoBook X441NA-GA190">Asus VivoBook...</a></h4></div>')
    info = _info(html)
    assert info["title"] == "Asus VivoBook X441NA-GA190" and info["price"] == "$295.99"


def test_live_script_has_assistant_entry_point():
    import scraping_panel as SP
    js = SP.ScrapingPanel.CONTENT_SCRIPT
    assert "window.tellectusExtractBySelector" in js and "data-a-strike" in js
    assert callable(SP.ScrapingPanel.extract_selector_live)


def test_referer_with_non_latin1_chars_is_encoded():
    # Tras buscar con el buscador de Amazon la URL lleva «ÅMÅŽÕÑ»: como Referer sin
    # codificar hacía fallar TODAS las descargas de fotos
    url = "https://www.amazon.es/s?k=zapatillas+nike&__mk_es_ES=ÅMÅŽÕÑ&ref=nb_sb_noss"
    safe = SI.ScrapingIntegration._header_safe_url(url)
    safe.encode("latin-1")
    assert safe.startswith("https://www.amazon.es/s?k=zapatillas+nike&__mk_es_ES=%C3%85M")
    assert SI.ScrapingIntegration._header_safe_url("") == ""
