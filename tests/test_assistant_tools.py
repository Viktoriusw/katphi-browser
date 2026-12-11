"""Tests del registro de herramientas del asistente (assistant_tools.py): que
cualquier plugin pueda manejarse por voz o por chat, con órdenes directas sin
LLM y confirmación antes de las acciones delicadas."""
import pytest

import assistant_tools as AT
import plugin_tools as PT
from test_plugin_tools import FakeMain, FakeIntegration, make_tools, run, qapp  # noqa: F401


# ── Confirmaciones ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("text", ["Sí", "sí, hazlo", "Vale.", "de acuerdo", "Adelante", "sí por favor",
                                  "ok", "claro", "yes"])
def test_confirmation_yes(text):
    assert AT.parse_confirmation(text) is True


@pytest.mark.parametrize("text", ["No", "no, gracias", "Cancela", "mejor no", "déjalo", "No lo hagas"])
def test_confirmation_no(text):
    assert AT.parse_confirmation(text) is False


@pytest.mark.parametrize("text", ["", "busca gatos", "sí quiero que busques gatos", "no sé qué decirte"])
def test_confirmation_other(text):
    assert AT.parse_confirmation(text) is None


def test_pending_confirmation_expires():
    p = AT.PendingConfirmation("chat", "x", "¿Envío?")
    assert not p.expired()
    p.created -= AT.CONFIRM_TIMEOUT_S + 1
    assert p.expired()


# ── Validación de lo que declara un plugin ─────────────────────────────────

def test_make_spec_rejects_bad_declarations():
    ok_run = lambda arg, done: done(True, "", "")
    assert AT.make_spec({"tag": "nav", "run": ok_run}) is None          # etiqueta del navegador
    assert AT.make_spec({"tag": "Bad Tag", "run": ok_run}) is None
    assert AT.make_spec({"tag": "x", "run": ok_run}) is None             # demasiado corta
    assert AT.make_spec({"tag": "translate"}) is None                    # sin run
    assert AT.make_spec("translate") is None
    spec = AT.make_spec({"tag": "Translate", "run": ok_run, "direct": [("(", "x"), ("traduce", "page")]})
    assert spec.tag == "translate" and len(spec.direct) == 1             # la regex rota se ignora


def test_confirm_true_gives_generic_question():
    spec = AT.make_spec({"tag": "sync", "name": "Katphi Sync", "run": lambda a, d: None, "confirm": True})
    assert "Katphi Sync" in spec.question("now")


# ── Registro con plugins declarados ─────────────────────────────────────────

class FakeTranslator:
    def __init__(self):
        self.calls = []

    def get_assistant_tools(self):
        def run(arg, done):
            self.calls.append(arg)
            done(True, f"Traduciendo al {arg or 'idioma por defecto'}.", "")

        def run_chat(arg, done):
            raise RuntimeError("sin conexión")

        return [
            {"tag": "translate", "name": "Translator", "run": run,
             "prompt": "- <translate>es</translate> translates the current page.",
             "direct": [(r"traduce (?:la|esta) pagina", ""),
                        (r"traduce (?:la pagina )?al (\w+)", "{}"),
                        (r"quita la traduccion", lambda m: "restore")]},
            {"tag": "chatmsg", "name": "Katphi Chat", "run": run_chat,
             "confirm": lambda arg: f"¿Envío «{arg}»?"},
            {"tag": "translate", "name": "Duplicada", "run": run},       # se ignora
            {"tag": "zoom", "name": "Mala", "run": run},                 # etiqueta reservada
        ]


class FakeModule:
    def __init__(self, instance):
        self._instance = instance

    def get_plugin_instance(self):
        return self._instance


class BrokenModule:
    def get_assistant_tools(self):
        raise ValueError("roto")


def make_registry(plugins=("seo_analyzer",)):
    tools, main = make_tools(list(plugins))
    translator = FakeTranslator()
    main.plugin_manager.plugins["translator"] = FakeModule(translator)
    main.plugin_manager.plugins["broken"] = BrokenModule()
    registry = AT.AssistantToolRegistry(lambda: main, tools.assistant_specs, always_known=PT.TAGS)
    registry.set_fallback(tools.run)
    return registry, translator, tools, main


def test_registry_collects_builtin_and_plugin_tools():
    registry, *_ = make_registry()
    specs = registry.specs()
    assert set(specs) == {"seo", "translate", "chatmsg"}
    assert specs["translate"].name == "Translator"
    # Las integradas se reconocen aunque su plugin no esté (para avisar de la licencia)
    assert {"scrape", "office", "seo", "translate", "chatmsg"} <= set(registry.tags())


def test_registry_prompt_section():
    registry, *_ = make_registry()
    prompt = registry.prompt_section()
    assert "<seo>analyze</seo>" in prompt
    assert "Translator plugin:\n- <translate>es</translate>" in prompt
    assert "<scrape>" not in prompt


def test_registry_direct_commands():
    registry, *_ = make_registry()
    assert registry.match_direct("Traduce la página.") == ("translate", "")
    assert registry.match_direct("por favor, traduce la página al inglés") == ("translate", "inglés")
    assert registry.match_direct("Quita la traducción, por favor") == ("translate", "restore")
    assert registry.match_direct("traduce esto que te digo") is None
    assert registry.match_direct("Analiza el SEO de esta página") == ("seo", "analyze")


def test_registry_runs_and_isolates_errors():
    registry, translator, *_ = make_registry()
    out = []
    registry.run("translate", " es ", lambda *a: out.append(a))
    assert out == [(True, "Traduciendo al es.", "")] and translator.calls == ["es"]
    out.clear()
    registry.run("chatmsg", "hola", lambda *a: out.append(a))
    assert out[0][0] is False and "sin conexión" in out[0][1]


def test_registry_unloaded_builtin_uses_fallback_message():
    registry, *_ = make_registry()
    out = []
    registry.run("scrape", "patterns", lambda *a: out.append(a))
    assert not out[0][0] and "licencia" in out[0][1]
    out.clear()
    registry.run("inexistente", "", lambda *a: out.append(a))
    assert not out[0][0] and "no está disponible" in out[0][1]


def test_registry_question():
    registry, *_ = make_registry()
    assert registry.question("chatmsg", "hola") == "¿Envío «hola»?"
    assert registry.question("translate", "es") is None


def test_done_is_called_once():
    calls = []
    spec = {"tag": "twice", "run": lambda a, done: (done(True, "1", ""), done(True, "2", ""))}
    tools, main = make_tools([])
    main.plugin_manager.plugins["p"] = type("M", (), {"get_assistant_tools": staticmethod(lambda: [spec])})()
    registry = AT.AssistantToolRegistry(lambda: main, tools.assistant_specs)
    registry.run("twice", "", lambda *a: calls.append(a))
    assert calls == [(True, "1", "")]


# ── Órdenes directas de Scraping, SEO y Office ──────────────────────────────

@pytest.mark.parametrize("text,expected", [
    ("Analiza el SEO de esta página", ("seo", "analyze")),
    ("revisa el seo", ("seo", "analyze")),
    ("Hazme un informe en PDF", ("seo", "report PDF")),
    ("genera el informe SEO de la página en Excel", ("seo", "report Excel")),
    ("¿Cuáles son las palabras clave?", ("seo", "keywords")),
    ("Exporta la selección a Excel", ("scrape", "export Excel")),   # el plugin ignora mayúsculas
    ("guarda los productos en un archivo csv", ("scrape", "products csv")),   # detecta y guarda todos
    ("guarda la selección en un archivo csv", ("scrape", "export csv")),
    ("Por favor, vacía la selección", ("scrape", "clear")),
    ("detecta los patrones de esta página", ("scrape", "patterns")),
    ("Pon los datos en una hoja de cálculo", ("office", "sheet scraping")),
    ("pasa el análisis SEO a una hoja", None),
    ("mete el análisis seo en una hoja", ("office", "sheet seo")),
    ("Léeme este documento", ("office", "read")),
    ("¿qué opinas del SEO de mi web?", None),
])
def test_builtin_direct_commands(text, expected):
    tools, main = make_tools(["scraping", "seo_analyzer", "office_suite"])
    registry = AT.AssistantToolRegistry(lambda: main, tools.assistant_specs)
    assert registry.match_direct(text) == expected


# ── Exportación de scraping sin diálogo ─────────────────────────────────────

class ExportingIntegration(FakeIntegration):
    def export_selected_data(self, format_type, filepath=None, download_images=True, progress=None):
        with open(filepath, "w", encoding="utf-8") as f:
            f.write("n,titulo\n")
        self.exported = (format_type, filepath, download_images)
        return {"format": format_type, "filename": filepath, "elements_exported": len(self.selected)}


def test_scrape_export_saves_to_downloads_without_dialog(qapp, tmp_path, monkeypatch):
    tools_, main_ = make_tools(["scraping"])
    main_.scraping_integration = ExportingIntegration()
    monkeypatch.setattr(PT.PluginTools, "_output_dir", staticmethod(lambda: str(tmp_path)))
    monkeypatch.setattr(PT.PluginTools, "_open_file", lambda self, path, fmt: False)
    run(tools_, "scrape", "select div.product")
    ok, msg, feedback = run(tools_, "scrape", "export json", qapp)
    assert ok and feedback == "" and "3 elementos" in msg
    fmt, path, images = main_.scraping_integration.exported
    assert fmt == "json" and path.startswith(str(tmp_path)) and path.endswith(".json") and not images
    assert main_.scraping_panel.exported is None      # no se abrió el diálogo del panel


def test_scrape_export_reports_plugin_error(qapp, tmp_path, monkeypatch):
    class Failing(ExportingIntegration):
        def export_selected_data(self, *a, **kw):
            return {"error": "pandas not available for Excel export"}
    tools_, main_ = make_tools(["scraping"])
    main_.scraping_integration = Failing()
    monkeypatch.setattr(PT.PluginTools, "_output_dir", staticmethod(lambda: str(tmp_path)))
    run(tools_, "scrape", "select div.product")
    ok, msg, _ = run(tools_, "scrape", "export excel", qapp)
    assert not ok and "pandas" in msg
