#!/usr/bin/env python3
"""
Registro de herramientas del asistente: así cualquier plugin puede manejarse
hablando o escribiendo en el chat, sin que el núcleo lo conozca de antemano.

Un plugin declara sus herramientas con ``get_assistant_tools()`` (en la
instancia que devuelve ``get_plugin_instance()`` o en el propio módulo). Cada
herramienta es un diccionario:

    {
        "tag": "translate",                    # etiqueta que escribe el LLM: <translate>...</translate>
        "name": "Translator",                  # nombre para avisos ("Usando Translator...")
        "prompt": "- <translate>es</translate> translates the current page to Spanish...",
        "run": run,                            # run(arg: str, done) -> None
        "confirm": confirm,                    # opcional: confirm(arg) -> pregunta | None
        "direct_llm": False,                   # opcional: no pedir al LLM que explique el
                                               # resultado de una orden directa (def. True)
        "direct": [                            # opcional: órdenes que no necesitan LLM
            (r"traduce (?:la|esta) pagina", "page"),
            (r"traduce (?:la pagina )?al (\\w+)", "page {}"),
        ],
    }

- ``run`` debe llamar siempre a ``done(ok, aviso, resultado)``: aviso es una frase
  corta para el chat y la voz; resultado es texto para el LLM ("" si la acción
  ya terminó el turno). Puede ser asíncrono (llamar a done más tarde).
- ``confirm`` devuelve la pregunta que se hace antes de ejecutar ("¿Envío «hola»
  a Ana?") para acciones que salen del equipo o no se pueden deshacer. ``True``
  equivale a una pregunta genérica.
- ``direct``: expresiones regulares sobre el mensaje normalizado (minúsculas, sin
  acentos ni puntuación final) que deben ocupar el mensaje entero. El argumento
  puede llevar ``{}`` (primer grupo capturado) o ``{1}``, ``{2}``... (cada grupo),
  que se sustituyen con sus tildes y mayúsculas originales, o ser una función
  ``f(match)`` que devuelve ese texto (puede llevar los mismos huecos) o None si
  la orden no aplica en este momento (se prueban las siguientes).

Las herramientas de Scraping, SEO Analyzer y Katphi Office (plugin_tools.py)
se registran aquí igual que las demás. Solo se ofrecen las de plugins cargados,
y el gestor de plugins solo carga los que tienen licencia.
"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from i18n import tr
from browser_actions import normalize, _original_slice

logger = logging.getLogger(__name__)

Done = Callable[[bool, str, str], None]

# Etiquetas del propio navegador (chat_panel_safe / browser_actions): un plugin no puede usarlas
CORE_TAGS = ("search", "open", "nav", "tab", "scroll", "find", "zoom")
_TAG_RE = re.compile(r"^[a-z][a-z_]{1,15}$")
_warned: set = set()   # avisos ya escritos en el registro (la lista se recoge a menudo)


def _warn_once(key, msg, *args) -> None:
    if key not in _warned:
        _warned.add(key)
        logger.warning(msg, *args)
_POLITE = r"(?:(?:por favor|porfa|please)[ ,]+)?"
_POLITE_END = r"(?:[ ,]+(?:por favor|porfa|please))?"

PROMPT_HEADER = """

Plugins you can use (installed in this browser). Write the tag and one short sentence, then wait: the browser runs the plugin and sends you the result. Use them only when the user asks for something these plugins do, one tag per reply. Never invent a plugin's result."""

CONFIRM_TIMEOUT_S = 90

_YES = re.compile(
    rf"^{_POLITE}(?:si|sip|vale|ok|okay|okey|de acuerdo|adelante|hazlo|claro|confirmo|confirmado|"
    rf"correcto|exacto|eso es|venga|dale|yes|yeah|sure|do it|go ahead)"
    rf"(?:[ ,]+(?:si|claro|hazlo|adelante|por favor|porfa|gracias|please|thanks))*$")
_NO = re.compile(
    rf"^(?:no|nop|nope|cancela|cancelar|cancelalo|para|dejalo|olvidalo|mejor no|todavia no|"
    rf"ni hablar|no lo hagas|no gracias|stop|cancel)(?:[ ,]+(?:gracias|thanks|no))*$")


def parse_confirmation(text: str) -> Optional[bool]:
    """True si la respuesta es un sí, False si es un no, None si es otra cosa."""
    value = normalize(text)
    value = re.sub(r"[.,;:!?¿¡]+", " ", value)
    value = re.sub(r"\s+", " ", value).strip()
    if not value:
        return None
    if _NO.match(value):
        return False
    if _YES.match(value):
        return True
    return None


@dataclass
class ToolSpec:
    tag: str
    name: str
    prompt: str
    run: Callable[[str, Done], None]
    confirm: Optional[Callable[[str], Optional[str]]] = None
    direct: List[Tuple["re.Pattern", object]] = field(default_factory=list)
    plugin_id: str = ""
    # En órdenes directas, pasar el resultado al LLM para que lo explique. Puede ser una
    # función del argumento (p. ej. solo «rellena el formulario» necesita al modelo)
    direct_llm: object = True

    def uses_llm(self, arg: str = "") -> bool:
        if callable(self.direct_llm):
            try:
                return bool(self.direct_llm(arg or ""))
            except Exception:
                return True
        return bool(self.direct_llm)

    def question(self, arg: str) -> Optional[str]:
        if self.confirm is None:
            return None
        try:
            q = self.confirm(arg)
        except Exception:
            logger.exception("confirm() de la herramienta <%s> falló", self.tag)
            q = True   # ante la duda, preguntar
        if q is True:
            return tr("¿Uso {name} ahora? Di sí o no.", name=self.name)
        return str(q) if q else None


def _compile_direct(entries, tag: str) -> List[Tuple["re.Pattern", object]]:
    compiled = []
    for entry in entries or []:
        try:
            rx, arg = entry
            pattern = re.compile(rf"^{_POLITE}(?:{rx}){_POLITE_END}$", re.DOTALL)
        except (TypeError, ValueError, re.error) as e:
            _warn_once(("direct", tag, repr(entry)), "Orden directa no válida en <%s>: %r (%s)", tag, entry, e)
            continue
        compiled.append((pattern, arg))
    return compiled


def make_spec(raw, plugin_id: str = "") -> Optional[ToolSpec]:
    """Valida el diccionario que declara un plugin. Devuelve None si no sirve."""
    if not isinstance(raw, dict):
        return None
    tag = str(raw.get("tag") or "").strip().lower()
    run = raw.get("run")
    if not _TAG_RE.match(tag) or tag in CORE_TAGS or not callable(run):
        _warn_once(("spec", plugin_id, tag), "Herramienta de asistente no válida (plugin %s): %r",
                   plugin_id, tag)
        return None
    confirm = raw.get("confirm")
    _llm_flag = (lambda v: v if callable(v) else bool(v))
    if confirm is True:
        confirm = (lambda _arg: True)
    elif confirm is not None and not callable(confirm):
        confirm = None
    return ToolSpec(tag=tag, name=str(raw.get("name") or tag), prompt=str(raw.get("prompt") or ""),
                    run=run, confirm=confirm, direct=_compile_direct(raw.get("direct"), tag),
                    plugin_id=plugin_id, direct_llm=_llm_flag(raw.get("direct_llm", True)))


def _direct_arg(arg, match: "re.Match", original: str = "") -> str:
    """Argumento de una orden directa. "{}" es el primer grupo capturado que no esté
    vacío; "{1}", "{2}"... cada grupo por su número. Los grupos se recuperan del
    mensaje original, con sus tildes y mayúsculas."""
    if callable(arg):
        arg = arg(match)
        if arg is None:
            return None        # la orden no aplica ahora (p. ej. no hay números en la página)

    def original_of(value):
        return _original_slice(original, value) if value and original else (value or "")

    groups = match.groups()
    first = next((g for g in groups if g), "")
    if arg is None:
        return original_of(first)
    text = str(arg)
    for i, g in enumerate(groups, 1):
        text = text.replace("{%d}" % i, original_of(g))
    return text.replace("{}", original_of(first)).strip()


class AssistantToolRegistry:
    """Reúne las herramientas de los plugins cargados y las ejecuta."""

    def __init__(self, get_main_window, builtin_specs: Callable[[], Iterable[ToolSpec]] = None,
                 always_known: Iterable[str] = ()):
        self._get_main_window = get_main_window
        self._builtin_specs = builtin_specs or (lambda: [])
        # Etiquetas que se reconocen aunque su plugin no esté cargado (el aviso lo da el builtin)
        self._always_known = tuple(always_known)
        self._fallback_run: Optional[Callable[[str, str, Done], None]] = None
        self._cache: Tuple[float, Dict[str, "ToolSpec"]] = (0.0, {})

    SPECS_TTL_S = 2.0   # el chat consulta las etiquetas en cada trozo del streaming

    def set_fallback(self, run: Callable[[str, str, Done], None]) -> None:
        """run(tag, arg, done) para etiquetas conocidas sin herramienta cargada."""
        self._fallback_run = run

    # ── Recogida ───────────────────────────────────────────────────────────

    def _plugin_modules(self):
        pm = getattr(self._get_main_window(), "plugin_manager", None)
        plugins = getattr(pm, "plugins", None) or {}
        return list(plugins.items())

    @staticmethod
    def _declared(module):
        """Herramientas que declara un plugin (instancia o módulo)."""
        getters = []
        get_instance = getattr(module, "get_plugin_instance", None)
        if callable(get_instance):
            try:
                instance = get_instance()
            except Exception:
                instance = None
            if instance is not None and callable(getattr(instance, "get_assistant_tools", None)):
                getters.append(instance.get_assistant_tools)
        if not getters and callable(getattr(module, "get_assistant_tools", None)):
            getters.append(module.get_assistant_tools)
        for getter in getters:
            return getter() or []
        return []

    def specs(self) -> Dict[str, ToolSpec]:
        stamp, cached = self._cache
        if cached is not None and time.monotonic() - stamp < self.SPECS_TTL_S and stamp:
            return cached
        found = self._collect()
        self._cache = (time.monotonic(), found)
        return found

    def invalidate(self) -> None:
        """Olvida la lista en caché (al cargar o descargar un plugin)."""
        self._cache = (0.0, {})

    def _collect(self) -> Dict[str, ToolSpec]:
        found: Dict[str, ToolSpec] = {}
        try:
            for spec in self._builtin_specs():
                found[spec.tag] = spec
        except Exception:
            logger.exception("No se pudieron cargar las herramientas integradas")
        for plugin_id, module in self._plugin_modules():
            try:
                declared = self._declared(module)
            except Exception:
                if ("broken", plugin_id) not in _warned:
                    _warned.add(("broken", plugin_id))
                    logger.exception("get_assistant_tools() del plugin %s falló", plugin_id)
                continue
            for raw in declared:
                spec = make_spec(raw, plugin_id)
                if spec is None:
                    continue
                if spec.tag in found:
                    _warn_once(("dup", plugin_id, spec.tag),
                               "La etiqueta <%s> del plugin %s ya existe; se ignora", spec.tag, plugin_id)
                    continue
                found[spec.tag] = spec
        return found

    # ── Consulta ───────────────────────────────────────────────────────────

    def tags(self) -> List[str]:
        """Etiquetas que el chat debe reconocer en las respuestas del LLM."""
        return list(dict.fromkeys(list(self._always_known) + list(self.specs())))

    def has(self, tag: str) -> bool:
        return (tag or "").lower() in self.tags()

    def name(self, tag: str) -> str:
        spec = self.specs().get((tag or "").lower())
        return spec.name if spec else tag

    def prompt_section(self) -> str:
        specs = [s for s in self.specs().values() if s.prompt.strip()]
        if not specs:
            return ""
        parts = [PROMPT_HEADER]
        for spec in specs:
            text = spec.prompt.strip()
            if text.startswith("-"):   # solo la lista de órdenes: se le pone el nombre delante
                text = f"{spec.name} plugin:\n{text}"
            parts.append("\n" + text)
        return "".join(parts)

    def direct_llm(self, tag: str, arg: str = "") -> bool:
        spec = self.specs().get((tag or "").lower())
        return spec.uses_llm(arg) if spec else True

    def question(self, tag: str, arg: str) -> Optional[str]:
        spec = self.specs().get((tag or "").lower())
        return spec.question(arg) if spec else None

    def match_direct(self, message: str) -> Optional[Tuple[str, str]]:
        """Orden de un plugin dicha o escrita entera ("traduce la página")."""
        text = re.sub(r"\s+", " ", normalize(message))
        if not text or len(text) > 160:
            return None
        for spec in self.specs().values():
            for pattern, arg in spec.direct:
                m = pattern.match(text)
                if m:
                    try:
                        value = _direct_arg(arg, m, message)
                    except Exception:
                        logger.exception("Argumento de orden directa no válido en <%s>", spec.tag)
                        continue
                    if value is not None:
                        return spec.tag, value
        return None

    # ── Ejecución ──────────────────────────────────────────────────────────

    def run(self, tag: str, arg: str, done: Done) -> None:
        tag = (tag or "").lower()
        spec = self.specs().get(tag)
        if spec is None:
            if self._fallback_run is not None and tag in self._always_known:
                self._fallback_run(tag, arg, done)
                return
            done(False, tr("Esa herramienta no está disponible: {tag}", tag=tag),
                 tr("[Navegador] La herramienta <{tag}> no está disponible. Díselo al usuario.", tag=tag))
            return
        state = {"called": False}

        def once(ok, message, feedback):
            if state["called"]:
                return
            state["called"] = True
            done(ok, message, feedback)

        try:
            spec.run((arg or "").strip(), once)
        except Exception as e:  # nunca romper el chat por un plugin
            logger.exception("Error ejecutando <%s>", tag)
            once(False, tr("Error en {name}: {e}", name=spec.name, e=e),
                 tr("[Navegador] El plugin falló: {e}. Explícaselo al usuario.", e=e))


class PendingConfirmation:
    """Acción a la espera de un «sí» o un «no» del usuario."""

    def __init__(self, tag: str, arg: str, question: str, origin: str = "llm"):
        self.tag, self.arg, self.question, self.origin = tag, arg, question, origin
        self.created = time.monotonic()

    def expired(self, timeout_s: float = CONFIRM_TIMEOUT_S) -> bool:
        return time.monotonic() - self.created > timeout_s
