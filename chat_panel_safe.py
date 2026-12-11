#!/usr/bin/env python3
"""
Panel de Chat con IA — Copiloto del navegador con Navegación Aumentada por IA.

Integra el chat conversacional con el sistema de análisis de sesión,
sugerencias proactivas y generación de GenTabs.
"""

from i18n import tr
import json
import re
import time
from urllib.parse import urlparse
from datetime import datetime

from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QTabWidget,
    QTextEdit, QPushButton, QLabel, QSpinBox,
    QLineEdit, QComboBox, QListWidget, QListWidgetItem,
    QCheckBox, QGroupBox, QScrollArea, QFrame, QMessageBox,
    QSplitter, QProgressBar, QSizePolicy,
)
from PySide6.QtCore import Qt, QTimer, QEventLoop, Signal, QThread
from PySide6.QtGui import QFont, QColor, QTextCursor

from base_panel import BasePanel
from net_proxy import is_tor_active
from llm_client import (
    LLMClient, LLMConfig, LLMError,
    PROVIDER_LOCAL, PROVIDER_LLMAPI, PROVIDER_ANTHROPIC, PROVIDER_HUGGINGFACE,
    PROVIDER_OLLAMA, OLLAMA_DEFAULT_URL, OPENAI_COMPAT_PROVIDERS,
    HUGGINGFACE_MODELS, HUGGINGFACE_DEFAULT_MODEL,
    LLMAPI_FREE_MODELS, ANTHROPIC_MODELS, ANTHROPIC_DEFAULT_MODEL,
)
from llm_provider_widgets import (
    build_compat_provider_widget, load_compat_fields, save_compat_fields,
    ANTHROPIC_MODEL_DESCRIPTIONS, fill_anthropic_model_combo, select_anthropic_model,
    refresh_anthropic_models,
)

# Importación opcional del sistema de navegación IA
try:
    from session_intent_detector import SessionContextAnalyzer, SessionIntent
    from proactive_suggestion_engine import ProactiveSuggestionEngine, SuggestionType
    _AI_NAV_OK = True
except ImportError:
    _AI_NAV_OK = False

# Helio: importación de nivel 2 (solo detector de intención, sin chromadb/embeddings)
try:
    from session_intent_detector import IntentDetector as _HelioIntentDetector
    _HELIO_INTENT_OK = True
except ImportError:
    _HELIO_INTENT_OK = False

from scrapelio_client import (ScrapelioSearchWorker, format_results_for_llm, report_click,
                              report_recommended, web_search_url)
from browser_actions import BrowserActions, parse_direct_command, TAG_VALUES, CLOSE_INTENT_RE
from plugin_tools import PluginTools, TAGS as PLUGIN_TAGS
from assistant_tools import (AssistantToolRegistry, PendingConfirmation, parse_confirmation,
                             CORE_TAGS, make_spec)
from browser_tools import BrowserTools
from page_tools import PageTools

SYSTEM_PROMPT_BROWSER = """You are the AI copilot of the Katphi web browser. You help the user navigate, search and discover content, in the user's language.

You can control the browser by writing these tags in your reply:
- <search>query</search> searches the web with the browser's search engine (Scrapelio). The browser shows the results to the user and sends them back to you; then continue your answer using them.
- <open>URL</open> opens that URL in a new browser tab. <open>3</open> opens result number 3 of the latest search.
- <nav>back</nav>, <nav>forward</nav>, <nav>reload</nav> navigate the current tab.
- <tab>new</tab>, <tab>close</tab>, <tab>next</tab>, <tab>prev</tab>, <tab>2</tab> manage tabs (<tab>2</tab> switches to tab 2).
- <scroll>down</scroll>, <scroll>up</scroll>, <scroll>top</scroll>, <scroll>bottom</scroll> scroll the current page.
- <find>text</find> highlights that text in the current page; <zoom>in</zoom>, <zoom>out</zoom>, <zoom>reset</zoom> change the zoom.

Rules:
- When the user wants to find, discover or compare websites, articles, tools or information on the web, use <search> instead of guessing links. Write one short sentence and the tag, nothing else, and wait for the results.
- How to write the query: Scrapelio is a keyword engine that requires every word, so use 2-4 specific words that a relevant page would contain (the topic's nouns), in the user's language. Leave out filler such as "online", "tiendas", "mejores", "información sobre", "venta" unless they are the point of the request. Example: "dónde comprar katanas de colección" -> <search>katanas colección</search>.
- Only link URLs that come from the search results or that the user gave you. Never invent URLs.
- Each result says whether it [trata el tema] (the page is about the topic) or only mentions the words. Prefer pages that are about the topic; Wikipedia articles (marked W.) are good for background information.
- After receiving results, recommend the 2-5 best ones as markdown links [Title](URL) with one line on why each is useful, and mention the user can ask you to open them.
- Search results can be wrong: recommend only results whose title or snippet is clearly about what the user asked. If none are and you have not searched again yet, search once more with different, more general words. If they are still unrelated, say plainly that the search engine has no pages on that topic, and answer from your own knowledge if you can. Never present unrelated pages.
- Use <open> only when the user explicitly asks to open or visit pages, at most 5 per reply. Giving links is not opening them.
- Use <nav>, <tab>, <scroll>, <find> and <zoom> only when the user asks you to do that in the browser, and close tabs only if they explicitly ask. The browser confirms each action, so keep the reply to one short sentence.
- Examples: "llévame a la primera pestaña" -> <tab>1</tab>; "pásame a la otra pestaña" -> <tab>next</tab>; "vuelve a la página de antes" -> <nav>back</nav>; "bájame un poco" -> <scroll>down</scroll>; "cierra esta pestaña" -> <tab>close</tab>; "busca la palabra precio aquí" -> <find>precio</find>.
- Do not use tags for questions you can answer from your own knowledge or from the page content."""

SYSTEM_PROMPT_NAV_ANALYST = tr("""You are an expert web navigation analyst. Analyze the browser session described by the user.
Respond in Spanish. Be concise and actionable:
- Summarize what the user is researching/doing
- Identify 3-5 key insights from the open tabs
- Suggest 2-3 next steps or related resources
- Format with headers and bullet points.""")

import logging as _log_module
_chat_log = _log_module.getLogger(__name__)


class ChatWorker(QThread):
    """Ejecuta la llamada al LLM en un hilo separado para no bloquear el UI."""

    chunk_received = Signal(str)   # fragmento de texto (streaming)
    # Respuesta completa. No se llama "finished" para no tapar QThread.finished,
    # que es la señal que se usa para liberar el worker (C-007).
    result_ready = Signal(str)
    error = Signal(str)            # mensaje de error

    def __init__(self, llm_config: "LLMConfig", messages: list,
                 max_tokens: int = 4096, temperature: float = 0.7, parent=None):
        super().__init__(parent)
        self._llm_config = llm_config
        self._messages = messages
        self._max_tokens = max_tokens
        self._temperature = temperature
        self._cancelled = False
        self._client: "LLMClient | None" = None

    def cancel(self):
        """Marca la cancelación y cierra la respuesta HTTP en curso (corta iter_lines)."""
        self._cancelled = True
        client = self._client
        if client is not None:
            client.abort()

    def run(self):
        try:
            client = LLMClient(self._llm_config)
            self._client = client
            if self._cancelled:
                return
            full_text = ""

            # Intentar streaming primero
            try:
                for chunk in client.chat_stream(
                    self._messages,
                    max_tokens=self._max_tokens,
                    temperature=self._temperature,
                ):
                    if self._cancelled:
                        return
                    full_text += chunk
                    self.chunk_received.emit(chunk)
                if not self._cancelled:
                    self.result_ready.emit(full_text)
            except AttributeError:
                # Al cerrar la respuesta desde cancel() urllib3 puede lanzar AttributeError:
                # en ese caso no se reintenta sin streaming.
                if self._cancelled:
                    return
                # Fallback sin streaming si el método no existe
                content = client.chat(
                    self._messages,
                    max_tokens=self._max_tokens,
                    temperature=self._temperature,
                )
                if not self._cancelled:
                    self.result_ready.emit(content)
        except LLMError as e:
            if not self._cancelled:
                _chat_log.error("ChatWorker LLMError: %s", e, exc_info=True)
                self.error.emit(str(e))
        except Exception as e:
            if not self._cancelled:
                _chat_log.error(tr("ChatWorker error: %s"), e, exc_info=True)
                import requests as _rq
                if isinstance(e, _rq.exceptions.ConnectionError) and is_tor_active():
                    self.error.emit(tr("No se pudo conectar con el proveedor de IA a través de Tor. "
                                    "Comprueba que Tor está conectado."))
                else:
                    self.error.emit(tr("Error inesperado: {e}", e=e))


class ChatPanelSafe(BasePanel):
    # Señal para solicitar apertura de GenTab desde dentro del panel
    gentab_requested = Signal(str)

    # ── API pública para otros componentes (p. ej. el plugin de voz) ──
    # Respuesta final del asistente en un turno (texto visible, sin etiquetas)
    reply_finished = Signal(str)
    # Avisos breves para el usuario: confirmaciones de acciones, resultados, errores
    notice = Signal(str)
    # Aviso que no responde a nada que haya pedido el usuario (mensaje nuevo, descarga...):
    # el control por voz lo lee si está en manos libres
    announcement = Signal(str)
    # True mientras el asistente está ocupado (LLM o búsqueda en curso)
    busy_changed = Signal(bool)

    # _C se construye dinámicamente desde ThemeEngine en _build_color_palette()
    _C: dict = {}

    def __init__(self, parent=None):
        self.chat_history = []
        self.session_messages = []
        self.llm_config = LLMConfig.load("ChatPanel")
        self.server_url = self.llm_config.local_url
        self.activity_timer = None
        self._activity_frames = ["◜", "◝", "◞", "◟"]
        self._activity_idx = 0
        self._last_session_analysis = {}
        self._chat_worker: "ChatWorker | None" = None
        # Todos los ChatWorker vivos (también los cancelados que aún no han salido de run()).
        # Se liberan en QThread.finished; así nunca se destruye un QThread en marcha (C-007).
        self._chat_workers: list = []
        self._streaming_placeholder_added = False
        # Animación de aparición del texto de la IA (ver _reveal_*)
        self._reveal: "dict | None" = None
        self._reveal_timer: "QTimer | None" = None
        self._last_msg_label = None

        # ── Scrapelio: búsquedas y acciones del asistente ──
        self._scrapelio_workers: list = []        # workers vivos (evita que el GC los destruya)
        self._last_results: list = []         # resultados de la última búsqueda (para "abre el 2")
        self._last_query_id = None            # id de esa búsqueda en Scrapelio (clics y recomendaciones)
        self._agent_steps = 0                 # búsquedas encadenadas por el LLM en este turno
        self._plugin_steps = 0                # usos de plugins encadenados en este turno
        self._agent_cancelled = False
        self._agent_system_prompt = SYSTEM_PROMPT_BROWSER

        # ── Helio: estado interno ──
        self._helio_last_url: str = ""
        self._helio_last_time: float = 0.0
        # URL y momento de la última extracción de contexto mostrada en context_display (E-008)
        self._ctx_url: str = ""
        self._ctx_time: float = 0.0
        self._ctx_send_retry = False      # evita bucles al encadenar la extracción con el envío
        self._helio_suggestions_container = None
        self._helio_suggestion_frames: list = []
        self._helio_refresh_timer: "QTimer | None" = None

        # Inicializar _C antes de super().__init__ porque los métodos
        # create_*_tab() se invocan durante setup_ui() dentro del constructor base.
        # En este punto ThemeEngine ya está activo, pero como fallback usamos
        # los tokens oscuros por defecto definidos en base_panel.
        try:
            from ui.core.theme_engine import get_theme_engine as _gte
            _te = _gte()
            if _te:
                _data = _te.get_theme_data()
                _colors = _data.get("colors", {})
                import re as _re2
                def _rxa(h, a):
                    m = _re2.match(r"#([0-9a-fA-F]{6})", h)
                    if m:
                        rv, gv, bv = int(m.group(1)[:2],16), int(m.group(1)[2:4],16), int(m.group(1)[4:],16)
                        return f"rgba({rv},{gv},{bv},{a})"
                    return h
                _bg = _colors.get("background", "#1A1A1A")
                _sf = _colors.get("surface", "#222222")
                _pr = _colors.get("primary", "#F0F0F0")
                _se = _colors.get("secondary", "#A0A0A0")
                _ac = _colors.get("accent", "#4B9EFF")
                _bo = _colors.get("border", "rgba(255,255,255,0.08)")
                _ho = _colors.get("hover", "#303030")
                _er = _colors.get("error", "#F85149")
                _su = _colors.get("success", "#3FB950")
                self._C = {
                    "surface_0": _bg, "surface_1": _sf, "surface_hover": _ho,
                    "border": _bo, "text_primary": _pr, "text_secondary": _se,
                    "text_muted": _colors.get("text_disabled", _se),
                    "accent": _ac, "accent_subtle": _rxa(_ac, 0.12),
                    "error": _er, "error_subtle": _rxa(_er, 0.08),
                    "success": _su,
                    "input_bg": _colors.get("input_background", _sf),
                    "input_border": _colors.get("input_border", _bo),
                    "input_focus": _colors.get("input_focus", _ac),
                    "selected": _colors.get("selected", "#303030"),
                    "scroll_handle": _rxa(_pr, 0.15),
                    "scroll_handle_hover": _rxa(_pr, 0.30),
                    "warning": _colors.get("warning", "#D29922"),
                }
            else:
                raise RuntimeError(tr("no engine"))
        except Exception:
            self._C = {
                "surface_0": "#1A1A1A", "surface_1": "#222222", "surface_hover": "#303030",
                "border": "rgba(255,255,255,0.08)", "text_primary": "#F0F0F0",
                "text_secondary": "#A0A0A0", "text_muted": "#606060",
                "accent": "#4B9EFF", "accent_subtle": "rgba(75,158,255,0.12)",
                "error": "#F85149", "error_subtle": "rgba(248,81,73,0.08)",
                "success": "#3FB950", "warning": "#D29922",
                "input_bg": "#222222", "input_border": "rgba(255,255,255,0.08)",
                "input_focus": "#4B9EFF", "selected": "#303030",
                "scroll_handle": "rgba(255,255,255,0.12)",
                "scroll_handle_hover": "rgba(255,255,255,0.25)",
            }
        super().__init__(parent)

        # Acciones de navegación (órdenes directas y etiquetas del LLM)
        self.browser_actions = BrowserActions(self.window)
        # Plugins premium que puede usar el asistente (Scraping, SEO, Office)
        self.plugin_tools = PluginTools(self.window, self)
        # Registro de herramientas: las integradas y las que declare cualquier plugin
        # con get_assistant_tools() (ver assistant_tools.py)
        # Funciones del navegador y control de la página sin manos (voz)
        self.browser_tools = BrowserTools(self.window)
        self.page_tools = PageTools(self.window)
        self.assistant_tools = AssistantToolRegistry(
            self.window, self._builtin_tool_specs, always_known=PLUGIN_TAGS)
        self.assistant_tools.set_fallback(self.plugin_tools.run)
        self._pending_confirm = None          # acción a la espera de «sí» o «no»

        # Helio: conectar auto-contexto tras construir la UI
        QTimer.singleShot(2000, self._helio_connect_auto_context)
    def _build_color_palette(self) -> dict:
        """Construye la paleta _C leyendo el ThemeEngine activo.
        Si el ThemeEngine no está disponible, devuelve self._C existente o el fallback."""
        try:
            c = self.get_theme_colors()
            if c:
                return c
        except Exception:
            pass
        return self._C if self._C else {
            "surface_0": "#1A1A1A", "surface_1": "#222222", "surface_hover": "#303030",
            "border": "rgba(255,255,255,0.08)", "text_primary": "#F0F0F0",
            "text_secondary": "#A0A0A0", "text_muted": "#606060",
            "accent": "#4B9EFF", "accent_subtle": "rgba(75,158,255,0.12)",
            "error": "#F85149", "error_subtle": "rgba(248,81,73,0.08)",
            "success": "#3FB950", "warning": "#D29922",
            "input_bg": "#222222", "input_border": "rgba(255,255,255,0.08)",
            "input_focus": "#4B9EFF", "selected": "#303030",
            "scroll_handle": "rgba(255,255,255,0.12)",
            "scroll_handle_hover": "rgba(255,255,255,0.25)",
        }
    def get_tab_definitions(self):
        return [
            (self.create_chat_tab,       tr("Chat")),
            (self.create_nav_tab,        tr("Navegación")),
            (self.create_settings_tab,   "Config"),
            (self.create_history_tab,    tr("Historial")),
            (self.create_help_tab,       tr("Ayuda")),
        ]
    def post_setup_ui(self):
        self.set_object_name("chatPanel")
        self._apply_chat_style()
    def _on_theme_changed(self, theme_name):
        """Recarga estilos del chat cuando cambia el tema global."""
        super()._on_theme_changed(theme_name)
        self._C = self._build_color_palette()
        self._apply_chat_style()
    def _apply_chat_style(self):
        """Aplica el sistema de diseño al panel de chat usando el tema activo."""
        self._C = self._build_color_palette()
        c = self._C
        self.setStyleSheet(f"""
            QWidget#chatPanel, QWidget {{
                background: {c['surface_0']};
                color: {c['text_primary']};
            }}
            QTabWidget::pane {{
                border: none;
                background: {c['surface_0']};
            }}
            QTabBar {{
                background: transparent;
            }}
            QTabBar::tab {{
                background: transparent;
                color: {c['text_secondary']};
                border: none;
                border-radius: 4px;
                padding: 4px 10px;
                font-size: 11px;
                min-height: 26px;
            }}
            QTabBar::tab:selected {{
                background: {c['surface_1']};
                color: {c['text_primary']};
            }}
            QTabBar::tab:hover:!selected {{
                background: {c['surface_hover']};
            }}
            /* Mensajes usuario — borde izquierdo acento */
            QWidget#userBubble {{
                background: {c['accent_subtle']};
                border-left: 2px solid {c['accent']};
                border-radius: 0px 6px 6px 0px;
            }}
            QWidget#assistantBubble {{
                background: transparent;
            }}
            QWidget#errorBubble {{
                background: {c['error_subtle']};
                border-left: 2px solid {c['error']};
                border-radius: 0px 6px 6px 0px;
            }}
            QLabel#bubbleTitle {{
                font-size: 11px;
                color: {c['text_muted']};
                font-weight: 600;
                background: transparent;
            }}
            QLabel#bubbleMsg {{
                font-size: 13px;
                color: {c['text_primary']};
                background: transparent;
            }}
            /* Input area */
            QTextEdit#chatInput {{
                background: transparent;
                border: none;
                font-size: 13px;
                color: {c['text_primary']};
            }}
            /* Scrollbar mínima */
            QScrollBar:vertical {{
                background: transparent; width: 6px; border: none;
            }}
            QScrollBar::handle:vertical {{
                background: rgba(255,255,255,0.12);
                border-radius: 3px; min-height: 30px;
            }}
            QScrollBar::handle:vertical:hover {{
                background: rgba(255,255,255,0.25);
            }}
            QScrollBar::add-line:vertical,
            QScrollBar::sub-line:vertical {{ height: 0; }}
            QScrollBar::add-page:vertical,
            QScrollBar::sub-page:vertical {{ background: transparent; }}
            /* Botones */
            QPushButton {{
                background: transparent;
                border: 1px solid {c['border']};
                border-radius: 4px;
                color: {c['text_secondary']};
                font-size: 12px;
                padding: 4px 10px;
            }}
            QPushButton:hover {{
                background: {c['surface_hover']};
                color: {c['text_primary']};
            }}
            QPushButton#chatSend {{
                background: {c['accent_subtle']};
                border-color: {c['accent']};
                color: {c['accent']};
                font-weight: 600;
                min-width: 28px;
                max-width: 28px;
                min-height: 28px;
                max-height: 28px;
                border-radius: 6px;
                padding: 0px;
                font-size: 16px;
            }}
            QPushButton#chatSend:hover {{
                background: {c['accent']};
                color: #FFFFFF;
            }}
            /* Grupos */
            QGroupBox {{
                background: transparent;
                border: 1px solid {c['border']};
                border-radius: 6px;
                margin-top: 8px;
                padding-top: 8px;
                font-size: 11px;
                color: {c['text_secondary']};
            }}
            QGroupBox::title {{
                color: {c['text_secondary']};
                subcontrol-origin: margin;
                left: 8px; padding: 0 4px;
            }}
            /* ComboBox, Spin */
            QComboBox, QSpinBox {{
                background: {c['surface_1']};
                border: 1px solid {c['border']};
                border-radius: 4px;
                color: {c['text_primary']};
                padding: 3px 6px;
                font-size: 12px;
            }}
            QComboBox::drop-down {{
                border: none; width: 16px;
            }}
            /* Status */
            QLabel#statusBadge {{
                font-size: 11px;
                padding: 2px 6px;
                border-radius: 3px;
            }}
        """)
    # ── Helio: Auto-contexto continuo (Mejora 1) ────────────────────────────

    def _helio_connect_auto_context(self) -> None:
        """Conecta señales del navegador para actualizar contexto automáticamente."""
        try:
            main = self.window()
            if not hasattr(main, "tab_manager"):
                return
            tm = main.tab_manager
            # Conectar cambio de pestaña
            tm.tabs.currentChanged.connect(self._helio_on_tab_changed)
            # Conectar loadFinished de pestañas existentes
            for i in range(tm.tabs.count()):
                browser = tm.tabs.widget(i)
                if browser and hasattr(browser, "loadFinished"):
                    try:
                        browser.loadFinished.connect(self._helio_on_page_loaded)
                    except Exception:
                        pass
            # Timer de debounce para sugerencias Helio (Mejora 5)
            self._helio_refresh_timer = QTimer(self)
            self._helio_refresh_timer.setSingleShot(True)
            self._helio_refresh_timer.setInterval(10000)
            self._helio_refresh_timer.timeout.connect(self._helio_refresh_suggestions)
            _chat_log.info("Helio: auto-context connected")
        except Exception as e:
            _chat_log.debug("Helio: auto-context connection failed: %s", e)
    def _helio_on_tab_changed(self, index: int) -> None:
        """Cuando cambia la pestaña activa, extrae contexto automáticamente."""
        try:
            main = self.window()
            if not hasattr(main, "tab_manager"):
                return
            browser = main.tab_manager.tabs.widget(index)
            if browser and hasattr(browser, "url"):
                url = browser.url().toString()
                if url and not url.startswith("about:"):
                    self._helio_extract_and_update(browser)
            # Conectar loadFinished si no estaba conectado
            if browser and hasattr(browser, "loadFinished"):
                try:
                    browser.loadFinished.connect(self._helio_on_page_loaded)
                except Exception:
                    pass  # ya conectado
            # Programar refresco de sugerencias
            if self._helio_refresh_timer:
                self._helio_refresh_timer.start()
        except Exception as e:
            _chat_log.debug(tr("Helio: tab change handler error: %s"), e)
    def _helio_on_page_loaded(self, ok: bool) -> None:
        """Cuando una página termina de cargar, extrae contexto."""
        if not ok:
            return
        try:
            main = self.window()
            if not hasattr(main, "tab_manager"):
                return
            browser = main.tab_manager.tabs.currentWidget()
            if browser and hasattr(browser, "url"):
                self._helio_extract_and_update(browser)
            # Programar refresco de sugerencias
            if self._helio_refresh_timer:
                self._helio_refresh_timer.start()
        except Exception as e:
            _chat_log.debug(tr("Helio: page loaded handler error: %s"), e)
    def _helio_extract_and_update(self, browser) -> None:
        """Extrae contenido de la pestaña y actualiza el contexto del chat."""
        try:
            url = browser.url().toString()
            if not url or url.startswith("about:"):
                return
            # E-008: con el panel oculto no se extrae nada; se hará al mostrarlo
            # (showEvent) o al enviar un mensaje con el contexto activado.
            if not self.isVisible():
                return
            # Throttle: no re-extraer si misma URL en últimos 5 segundos
            now = time.time()
            if url == self._helio_last_url and (now - self._helio_last_time) < 5.0:
                return
            self._helio_last_url = url
            self._helio_last_time = now

            def _on_text(extracted):
                if hasattr(self, "context_display"):
                    self.context_display.setPlainText(extracted)
                _chat_log.debug("Helio: auto-extracted %d chars from %s", len(extracted), url[:60])
            self._extract_page_context_async(browser, _on_text)
        except Exception as e:
            _chat_log.debug("Helio: extract_and_update error: %s", e)
    # ── Helio: Guard con fallback de 3 niveles (Mejora 2) ─────────────────

    def _helio_detect_intent_level(self) -> int:
        """Detecta el nivel de funcionalidad IA disponible.

        Returns:
            1 = completo (_AI_NAV_OK + ai_nav_enabled en MainWindow)
            2 = ligero (IntentDetector disponible, sin chromadb)
            3 = básico (heurísticas simples, siempre disponible)
        """
        try:
            if _AI_NAV_OK:
                main = self.window()
                if hasattr(main, "ai_nav_enabled") and main.ai_nav_enabled:
                    return 1
        except Exception:
            pass
        if _HELIO_INTENT_OK:
            return 2
        return 3
    def _helio_basic_intent(self) -> dict:
        """Detección de intención básica por heurísticas de dominio (nivel 3)."""
        result = {"intent": "general", "confidence": 0.3, "source": "helio_basic",
                  "suggested_action": tr("Explora más pestañas para un análisis completo")}
        try:
            main = self.window()
            if not hasattr(main, "tab_manager"):
                return result
            browser = main.tab_manager.tabs.currentWidget()
            if not browser or not hasattr(browser, "url"):
                return result
            url = browser.url().toString().lower()
            domain = urlparse(url).netloc.lower() if url else ""

            _PATTERNS = {
                "shopping": ["amazon", "ebay", "aliexpress", "mercadolibre", "etsy", "shopify", "tienda"],
                "news": ["bbc", "cnn", "reuters", "elpais", "elmundo", "nytimes", "news"],
                "coding": ["github", "stackoverflow", "gitlab", "codepen", "dev.to", "docs.python"],
                "research": ["scholar.google", "arxiv", "wikipedia", "pubmed", "researchgate"],
                "travel": ["booking", "airbnb", "tripadvisor", "skyscanner", "expedia"],
                "entertainment": ["youtube", "netflix", "twitch", "spotify", "imdb"],
            }
            for intent, keywords in _PATTERNS.items():
                if any(kw in domain for kw in keywords):
                    result["intent"] = intent
                    result["confidence"] = 0.5
                    _ACTIONS = {
                        "shopping": tr("Compara precios con GenTab"),
                        "news": tr("Resume las noticias con el asistente"),
                        "coding": tr("Analiza el código con el copiloto"),
                        "research": tr("Crea un resumen ejecutivo de tus fuentes"),
                        "travel": tr("Compara destinos y precios"),
                        "entertainment": tr("Descubre contenido relacionado"),
                    }
                    result["suggested_action"] = _ACTIONS.get(intent, result["suggested_action"])
                    break
        except Exception as e:
            _chat_log.debug(tr("Helio: basic intent error: %s"), e)
        return result
    def _helio_analyze_with_level(self, level: int) -> dict:
        """Ejecuta análisis de sesión según el nivel disponible."""
        if level == 1:
            try:
                analyzer = SessionContextAnalyzer()
                main = self.window()
                if hasattr(main, "tab_manager"):
                    return analyzer.analyze_current_session(main.tab_manager)
            except Exception:
                pass
            # Degradar a nivel 2
            level = 2
        if level == 2 and _HELIO_INTENT_OK:
            try:
                detector = _HelioIntentDetector()
                main = self.window()
                if not hasattr(main, "tab_manager"):
                    return self._helio_basic_intent()
                tabs = main.tab_manager.tabs
                domains = []
                titles = []
                for i in range(tabs.count()):
                    w = tabs.widget(i)
                    if w and hasattr(w, "url"):
                        url = w.url().toString()
                        if url and not url.startswith("about:"):
                            domains.append(urlparse(url).netloc.lower())
                            if hasattr(w, "page") and w.page():
                                titles.append(w.page().title() or "")
                intent = detector.detect_hybrid(domains, titles)
                confidence = 0.4 if intent.value != "general" else 0.2
                return {
                    "intent": intent,
                    "confidence": confidence,
                    "tab_count": tabs.count(),
                    "domains": domains[:5],
                    "suggested_action": tr("Análisis ligero: sesión de {value}", value=intent.value),
                    "source": "helio_level2",
                }
            except Exception:
                pass
        # Nivel 3: básico
        basic = self._helio_basic_intent()
        main = self.window()
        tab_count = 0
        if hasattr(main, "tab_manager"):
            tab_count = main.tab_manager.tabs.count()
        basic["tab_count"] = tab_count
        basic["domains"] = []
        return basic
    # ── Helio: Contexto de chat para GenTab (Mejora 3) ────────────────────

    def _helio_build_gentab_context(self, user_prompt: str) -> str:
        """Enriquece el prompt de GenTab con el historial reciente del chat."""
        try:
            history_parts = []
            # Tomar los últimos 6 mensajes del historial de sesión
            recent = self.session_messages[-6:] if self.session_messages else []
            total_chars = 0
            for msg in recent:
                role = tr("Usuario") if msg.get("role") == "user" else tr("Asistente")
                content = msg.get("content", "")
                # Truncar mensajes largos
                if len(content) > 400:
                    content = content[:400] + "..."
                history_parts.append(f"{role}: {content}")
                total_chars += len(content)
                if total_chars > 2000:
                    break
            if history_parts:
                history_text = "\n".join(history_parts)
                return (
                    f'[Contexto de la conversación previa]\n{history_text}\n\n[Solicitud actual]\n{user_prompt}'  # marcadores fijos (gentab_formats.split_request)
                )
        except Exception as e:
            _chat_log.debug(tr("Helio: build_gentab_context error: %s"), e)
        return user_prompt
    # ── Helio: Panel de sugerencias (Mejora 5) ────────────────────────────

    def _helio_refresh_suggestions(self) -> None:
        """Actualiza las sugerencias en el panel de navegación."""
        if not self._helio_suggestion_frames:
            return
        try:
            level = self._helio_detect_intent_level()
            suggestions = []

            if level == 1 and _AI_NAV_OK:
                try:
                    main = self.window()
                    if hasattr(main, "suggestion_engine") and main.suggestion_engine:
                        analysis = self._helio_analyze_with_level(1)
                        if analysis:
                            raw = main.suggestion_engine.generate_suggestions(analysis)
                            for s in (raw or [])[:3]:
                                suggestions.append({
                                    "text": getattr(s, "message", str(s)),
                                    "action": getattr(s, "suggestion_type", None),
                                })
                except Exception:
                    pass
            # Sugerencias básicas si no hay suficientes del nivel 1
            if len(suggestions) < 3:
                main = self.window()
                tab_count = 0
                if hasattr(main, "tab_manager"):
                    tab_count = main.tab_manager.tabs.count()
                basic = self._helio_basic_intent()
                intent = basic.get("intent", "general")

                _basic_suggestions = []
                if tab_count > 4:
                    _basic_suggestions.append({
                        "text": tr("Tienes {tab_count} pestañas — resume todas con IA", tab_count=tab_count),
                        "action": "summarize",
                    })
                if intent == "shopping":
                    _basic_suggestions.append({
                        "text": tr("Compara productos en una tabla interactiva"),
                        "action": "gentab_compare",
                    })
                elif intent == "research":
                    _basic_suggestions.append({
                        "text": tr("Genera flashcards de estudio"),
                        "action": "gentab_flashcards",
                    })
                elif intent == "news":
                    _basic_suggestions.append({
                        "text": tr("Resume las noticias en un briefing"),
                        "action": "gentab_news",
                    })
                if tab_count > 1:
                    _basic_suggestions.append({
                        "text": tr("Crea un mapa mental de tus pestañas"),
                        "action": "gentab_mindmap",
                    })
                _basic_suggestions.append({
                    "text": tr("Analiza tu sesión de navegación"),
                    "action": "analyze",
                })

                for bs in _basic_suggestions:
                    if len(suggestions) >= 3:
                        break
                    if not any(s["text"] == bs["text"] for s in suggestions):
                        suggestions.append(bs)
            # Actualizar UI
            for i, frame in enumerate(self._helio_suggestion_frames):
                if i < len(suggestions):
                    s = suggestions[i]
                    lbl = frame.findChild(QLabel, f"helio_sug_label_{i}")
                    if lbl:
                        lbl.setText(s["text"])
                    frame.setProperty("_helio_action", s.get("action"))
                    frame.show()
                else:
                    frame.hide()
        except Exception as e:
            _chat_log.debug(tr("Helio: refresh suggestions error: %s"), e)
    def _helio_on_suggestion_clicked(self, index: int) -> None:
        """Ejecuta la acción de una sugerencia del panel Helio."""
        try:
            if index >= len(self._helio_suggestion_frames):
                return
            frame = self._helio_suggestion_frames[index]
            action = frame.property("_helio_action")

            if action == "summarize":
                self._apply_quick_action(
                    tr("Resume todas las pestañas abiertas en un briefing ejecutivo."),
                    "multi",
                )
            elif action == "analyze":
                self._run_session_analysis()
            elif action and action.startswith("gentab_"):
                import gentab_formats
                _formats = {
                    "gentab_compare": "compare",
                    "gentab_flashcards": "flashcards",
                    "gentab_news": "briefing",
                    "gentab_mindmap": "mindmap",
                }
                fmt = _formats.get(action)
                prompt = (gentab_formats.FORMATS[fmt]["task"] if fmt
                          else tr("Genera una app interactiva desde las pestañas."))
                self._apply_quick_action(prompt, "gentab")
            else:
                # Acción genérica: poner texto en el chat
                lbl = frame.findChild(QLabel, f"helio_sug_label_{index}")
                if lbl:
                    self.set_input_text(lbl.text())
        except Exception as e:
            _chat_log.debug(tr("Helio: suggestion click error: %s"), e)
    # ── Métodos públicos para integración externa ────────────────────────────

    def set_input_text(self, text: str) -> None:
        """Establece el texto del input de chat y cambia al tab Chat."""
        if hasattr(self, "message_input"):
            self.message_input.setPlainText(text)
            self.message_input.setFocus()
        if hasattr(self, "tab_widget") and self.tab_widget:
            self.tab_widget.setCurrentIndex(0)
    def set_prompt(self, prompt: str) -> None:
        """Recibe un prompt de GenTab, lo muestra y activa el modo GenTab."""
        if hasattr(self, "message_input"):
            self.message_input.setPlainText(prompt)
        if hasattr(self, "assistant_mode"):
            idx = self.assistant_mode.findData("gentab")
            if idx >= 0:
                self.assistant_mode.setCurrentIndex(idx)
        if hasattr(self, "tab_widget") and self.tab_widget:
            self.tab_widget.setCurrentIndex(0)
    def show_navigation_tab(self) -> None:
        """Cambia al tab de Navegación IA."""
        if hasattr(self, "tab_widget") and self.tab_widget:
            self.tab_widget.setCurrentIndex(1)
    def create_chat_tab(self):
        """Tab principal del chat — estilo documento, no burbujas."""
        c = self._C
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # ── Mini header de estado ──────────────────────────────────────────────
        status_bar = QWidget()
        status_bar.setFixedHeight(32)
        status_bar.setStyleSheet(
            f"QWidget {{ background: {c['surface_1']}; border-bottom: 1px solid {c['border']}; }}"
        )
        sb_layout = QHBoxLayout(status_bar)
        sb_layout.setContentsMargins(12, 0, 8, 0)
        sb_layout.setSpacing(6)

        self.status_label = QLabel(tr("● Desconectado"))
        self.status_label.setStyleSheet(f"QWidget {{ color: {c['error']}; font-size: 11px; background: transparent; }}")
        sb_layout.addWidget(self.status_label)
        sb_layout.addStretch()

        self.test_connection_btn = QPushButton(tr("Conectar"))
        self.test_connection_btn.setFixedHeight(22)
        self.test_connection_btn.clicked.connect(self.test_connection_safe)
        self.test_connection_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; border: 1px solid {c['border']};
                border-radius: 3px; color: {c['text_secondary']};
                font-size: 11px; padding: 0px 8px;
            }}
            QPushButton:hover {{
                border-color: {c['accent']}; color: {c['accent']};
            }}
        """)
        sb_layout.addWidget(self.test_connection_btn)
        layout.addWidget(status_bar)

        # ── Contexto de página (colapsable visualmente) ────────────────────────
        ctx_bar = QWidget()
        ctx_bar.setStyleSheet(f"QWidget {{ background: {c['surface_1']}; border-bottom: 1px solid {c['border']}; }}")
        ctx_l = QHBoxLayout(ctx_bar)
        ctx_l.setContentsMargins(12, 4, 8, 4)
        ctx_l.setSpacing(6)

        self.context_display = QTextEdit()
        self.context_display.setReadOnly(True)
        self.context_display.setPlaceholderText(tr("Sin contexto de página"))
        self.context_display.setMaximumHeight(70)
        self.context_display.setStyleSheet(
            f"QWidget {{ background: transparent; border: none; font-size: 11px; "
            f"color: {c['text_secondary']}; }}"
        )
        ctx_l.addWidget(self.context_display, 1)

        ctx_btns = QVBoxLayout()
        ctx_btns.setSpacing(3)
        self.extract_context_btn = QPushButton("↻")
        self.extract_context_btn.setFixedSize(24, 24)
        self.extract_context_btn.setToolTip(tr("Extraer contenido de la página actual"))
        self.extract_context_btn.setCursor(Qt.PointingHandCursor)
        self.extract_context_btn.clicked.connect(self.extract_page_content_now)
        self.extract_context_btn.setStyleSheet(
            f"QPushButton {{ background: transparent; border: none; border-radius: 3px; "
            f"color: {c['text_muted']}; font-size: 14px; }}"
            f"QPushButton:hover {{ background: {c['surface_hover']}; color: {c['accent']}; }}"
        )
        ctx_btns.addWidget(self.extract_context_btn)

        self.clear_context_btn = QPushButton()
        self.set_button_icon(self.clear_context_btn, "ide_close", 14)
        self.clear_context_btn.setFixedSize(24, 24)
        self.clear_context_btn.setToolTip(tr("Limpiar contexto"))
        self.clear_context_btn.setCursor(Qt.PointingHandCursor)
        self.clear_context_btn.clicked.connect(lambda: self.context_display.clear())
        self.clear_context_btn.setStyleSheet(self.extract_context_btn.styleSheet())
        ctx_btns.addWidget(self.clear_context_btn)
        ctx_l.addLayout(ctx_btns)
        layout.addWidget(ctx_bar)

        # ── Área de mensajes ───────────────────────────────────────────────────
        self.chat_scroll = QScrollArea()
        self.chat_scroll.setWidgetResizable(True)
        self.chat_scroll.setObjectName("chatScroll")
        self.chat_scroll.setFrameShape(QFrame.NoFrame)
        self.chat_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.chat_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.chat_scroll.setStyleSheet(f"QWidget {{ background: {c['surface_0']}; border: none; }}")

        self.chat_messages_widget = QWidget()
        self.chat_messages_widget.setStyleSheet(f"QWidget {{ background: {c['surface_0']}; }}")
        self.chat_messages_layout = QVBoxLayout(self.chat_messages_widget)
        self.chat_messages_layout.setAlignment(Qt.AlignTop)
        self.chat_messages_layout.setSpacing(2)
        self.chat_messages_layout.setContentsMargins(0, 8, 0, 8)
        self.chat_messages_widget.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.MinimumExpanding)
        self.chat_scroll.setWidget(self.chat_messages_widget)
        layout.addWidget(self.chat_scroll, 1)

        # ── Área de input (fija en la parte inferior) ──────────────────────────
        input_area = QWidget()
        input_area.setObjectName("chatInputArea")
        input_area.setStyleSheet(
            f"QWidget {{ background: {c['surface_1']}; border-top: 1px solid {c['border']}; }}"
        )
        ia_layout = QVBoxLayout(input_area)
        ia_layout.setContentsMargins(12, 8, 12, 8)
        ia_layout.setSpacing(6)

        # Fila de modo + controles
        mode_row = QHBoxLayout()
        mode_row.setSpacing(6)

        self.assistant_mode = QComboBox()
        for mode_id, mode_label in self._ASSISTANT_MODES:
            self.assistant_mode.addItem(mode_label, mode_id)
        self.assistant_mode.setToolTip(tr("Modo del asistente"))
        self.assistant_mode.setFixedHeight(24)
        self.assistant_mode.setStyleSheet(f"""
            QComboBox {{
                background: transparent; border: 1px solid {c['border']};
                border-radius: 3px; color: {c['text_secondary']};
                font-size: 11px; padding: 0px 4px;
            }}
            QComboBox::drop-down {{ border: none; width: 14px; }}
            QComboBox QAbstractItemView {{
                background: {c['surface_2'] if 'surface_2' in c else c['surface_1']};
                color: {c['text_primary']};
                border: 1px solid {c['border']};
                selection-background-color: {c['surface_hover']};
            }}
        """)
        mode_row.addWidget(self.assistant_mode)

        self.context_checkbox = QCheckBox(tr("Contexto"))
        self.context_checkbox.setChecked(True)
        self.context_checkbox.toggled.connect(self.on_context_toggled)
        self.context_checkbox.setStyleSheet(
            f"QWidget {{ color: {c['text_secondary']}; font-size: 11px; background: transparent; }}"
        )
        mode_row.addWidget(self.context_checkbox)

        # Aviso discreto (B-002): con Tor activo el texto de la página sale hacia el
        # proveedor de IA (por Tor si es remoto). Solo visible con Tor y Contexto marcados.
        self.tor_context_label = QLabel(tr("Tor: la página se envía a la IA"))
        self.tor_context_label.setToolTip(
            tr("Tor está activo y el contexto de la página está marcado: el texto de la página "
            "se envía al proveedor de IA. Las peticiones a proveedores remotos salen por Tor; "
            "los locales (Ollama, LM Studio) no salen del equipo."))
        self.tor_context_label.setStyleSheet(
            f"QWidget {{ color: {c.get('warning', '#D29922')}; font-size: 10px; background: transparent; }}"
        )
        self.tor_context_label.setVisible(False)
        self.context_checkbox.toggled.connect(self._update_tor_context_warning)
        mode_row.addWidget(self.tor_context_label)
        mode_row.addStretch()

        self.clear_btn = QPushButton(tr("Limpiar"))
        self.clear_btn.setFixedHeight(22)
        self.clear_btn.clicked.connect(self.clear_chat)
        self.clear_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; border: none;
                color: {c['text_muted']}; font-size: 11px;
            }}
            QPushButton:hover {{ color: {c['text_secondary']}; }}
        """)
        mode_row.addWidget(self.clear_btn)
        ia_layout.addLayout(mode_row)

        # Input + botón enviar
        input_row = QHBoxLayout()
        input_row.setSpacing(6)

        self.message_input = QTextEdit()
        self.message_input.setObjectName("chatInput")
        self.message_input.setPlaceholderText(tr("Ask about this page..."))
        self.message_input.setMinimumHeight(36)
        self.message_input.setMaximumHeight(100)
        self.message_input.setAcceptRichText(False)
        self.message_input.setStyleSheet(
            f"QWidget {{ background: transparent; border: none; font-size: 13px; "
            f"color: {c['text_primary']}; padding: 4px 0px; }}"
        )
        input_row.addWidget(self.message_input, 1)

        self.send_btn = QPushButton("↑")
        self.send_btn.setObjectName("chatSend")
        self.send_btn.setFixedSize(28, 28)
        self.send_btn.setCursor(Qt.PointingHandCursor)
        self.send_btn.clicked.connect(self.send_message_safe)
        self.send_btn.setEnabled(False)
        self.send_btn.setStyleSheet(f"""
            QPushButton {{
                background: {c['accent_subtle']}; color: {c['accent']};
                border: 1px solid {c['accent']}; border-radius: 6px;
                font-size: 16px; font-weight: bold;
            }}
            QPushButton:hover {{
                background: {c['accent']}; color: #FFFFFF;
            }}
            QPushButton:disabled {{
                background: transparent;
                border-color: {c['border']};
                color: {c['text_muted']};
            }}
        """)
        input_row.addWidget(self.send_btn)
        ia_layout.addLayout(input_row)
        layout.addWidget(input_area)

        widget.setLayout(layout)
        self.message_input.textChanged.connect(
            lambda: self.send_btn.setEnabled(bool(self.message_input.toPlainText().strip()))
        )
        return widget
    # ── Tab Navegación IA ────────────────────────────────────────────────────

    def _nav_group_style(self, c: dict) -> str:
        """Estilo de QGroupBox para el tab de navegación usando colores del tema."""
        return (
            f"QGroupBox {{ color: {c['text_primary']}; border: 1px solid {c['border']};"
            f" border-radius: 10px; margin-top: 8px; font-size: 13px; font-weight: bold; }}"
            f" QGroupBox::title {{ subcontrol-origin: margin; left: 10px; padding: 0 6px; }}"
        )
    def create_nav_tab(self):
        """Tab de Navegación Aumentada con IA: análisis de sesión + GenTab."""
        c = self._build_color_palette()
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(10)

        group_style = self._nav_group_style(c)

        # ── Análisis de sesión ────────────────────────────────────────────────
        session_group = QGroupBox(tr("Análisis de Sesión"))
        session_group.setStyleSheet(group_style)
        sg_layout = QVBoxLayout(session_group)
        sg_layout.setSpacing(8)

        # Badge de intención
        self._intent_badge = QLabel(tr("— Sin analizar —"))
        self._intent_badge.setAlignment(Qt.AlignCenter)
        self._intent_badge.setStyleSheet(
            f"QWidget {{ background: {c['accent_subtle']}; border: 1px solid {c['border']};"
            f" border-radius: 8px; padding: 6px 12px; color: {c['text_primary']}; font-size: 13px; }}"
        )
        sg_layout.addWidget(self._intent_badge)

        # Barra de confianza
        conf_row = QHBoxLayout()
        conf_row.addWidget(QLabel(tr("Confianza:")))
        self._conf_bar = QProgressBar()
        self._conf_bar.setRange(0, 100)
        self._conf_bar.setValue(0)
        self._conf_bar.setFixedHeight(10)
        self._conf_bar.setTextVisible(False)
        self._conf_bar.setStyleSheet(
            f"QProgressBar {{ background: {c['surface_1']}; border-radius: 5px; border: none; }}"
            f" QProgressBar::chunk {{ background: {c['accent']}; border-radius: 5px; }}"
        )
        conf_row.addWidget(self._conf_bar, 1)
        self._conf_pct_label = QLabel("0%")
        self._conf_pct_label.setFixedWidth(36)
        self._conf_pct_label.setStyleSheet(f"QWidget {{ color: {c['text_secondary']}; font-size: 12px; }}")
        conf_row.addWidget(self._conf_pct_label)
        sg_layout.addLayout(conf_row)

        # Acción sugerida
        self._suggested_action_label = QLabel("")
        self._suggested_action_label.setWordWrap(True)
        self._suggested_action_label.setStyleSheet(
            f"QWidget {{ color: {c['text_secondary']}; font-size: 12px; font-style: italic; }}"
        )
        sg_layout.addWidget(self._suggested_action_label)

        # Botón de análisis
        analyze_btn = QPushButton(tr("Analizar sesión actual"))
        analyze_btn.setStyleSheet(
            f"QPushButton {{ background: {c['surface_1']}; color: {c['text_primary']};"
            f" border: 1px solid {c['border']}; border-radius: 8px;"
            f" padding: 7px 14px; font-size: 13px; }}"
            f" QPushButton:hover {{ background: {c['surface_hover']}; border-color: {c['accent']}; }}"
        )
        analyze_btn.setCursor(Qt.PointingHandCursor)
        analyze_btn.clicked.connect(self._run_session_analysis)
        sg_layout.addWidget(analyze_btn)

        layout.addWidget(session_group)

        # ── Pestañas abiertas ─────────────────────────────────────────────────
        tabs_group = QGroupBox(tr("Pestañas abiertas"))
        tabs_group.setStyleSheet(group_style)
        tg_layout = QVBoxLayout(tabs_group)
        tg_layout.setSpacing(6)

        tabs_header = QHBoxLayout()
        self._tabs_count_label = QLabel(tr("0 pestañas"))
        self._tabs_count_label.setStyleSheet(f"QWidget {{ color: {c['text_secondary']}; font-size: 12px; }}")
        tabs_header.addWidget(self._tabs_count_label)
        tabs_header.addStretch()
        refresh_tabs_btn = QPushButton()
        self.set_button_icon(refresh_tabs_btn, "refresh")
        refresh_tabs_btn.setFixedSize(28, 28)
        refresh_tabs_btn.setToolTip(tr("Actualizar lista de pestañas"))
        refresh_tabs_btn.setStyleSheet(
            f"QPushButton {{ background: {c['surface_1']}; color: {c['text_primary']};"
            f" border: 1px solid {c['border']}; border-radius: 6px; }}"
            f" QPushButton:hover {{ background: {c['surface_hover']}; }}"
        )
        refresh_tabs_btn.clicked.connect(self._refresh_open_tabs_list)
        tabs_header.addWidget(refresh_tabs_btn)
        tg_layout.addLayout(tabs_header)

        self._open_tabs_list = QListWidget()
        self._open_tabs_list.setMaximumHeight(130)
        self._open_tabs_list.setStyleSheet(
            f"QListWidget {{ background: {c['surface_1']}; border: 1px solid {c['border']};"
            f" border-radius: 8px; color: {c['text_primary']}; font-size: 12px; outline: none; }}"
            f" QListWidget::item {{ padding: 5px 8px; border-radius: 4px; }}"
            f" QListWidget::item:hover {{ background: {c['surface_hover']}; }}"
        )
        self._open_tabs_list.itemDoubleClicked.connect(self._on_tab_item_double_click)
        tg_layout.addWidget(self._open_tabs_list)

        layout.addWidget(tabs_group)

        # ── Acciones rápidas de navegación ───────────────────────────────────
        actions_group = QGroupBox(tr("Acciones rápidas"))
        actions_group.setStyleSheet(group_style)
        ag_layout = QVBoxLayout(actions_group)
        ag_layout.setSpacing(6)

        quick_actions = [
            (tr("Analizar y resumir sesión con IA"),
             tr("Analiza todas mis pestañas abiertas, identifica qué estoy investigando y dame un resumen con insights clave."),
             "session"),
            (tr("Resumen ejecutivo multi-pestaña"),
             tr("Resume todas las pestañas abiertas en un briefing ejecutivo con los puntos más importantes."),
             "multi"),
        ]

        _qa_style = (
            f"QPushButton {{ background: {c['surface_1']}; color: {c['text_primary']};"
            f" border: 1px solid {c['border']}; border-radius: 8px;"
            f" padding: 7px 12px; font-size: 12px; text-align: left; }}"
            f" QPushButton:hover {{ background: {c['surface_hover']}; border-color: {c['accent']}; }}"
        )
        for label, prompt, mode_text in quick_actions:
            btn = QPushButton(label)
            btn.setStyleSheet(_qa_style)
            btn.setCursor(Qt.PointingHandCursor)
            btn.clicked.connect(
                lambda checked=False, p=prompt, m=mode_text: self._apply_quick_action(p, m)
            )
            ag_layout.addWidget(btn)
        layout.addWidget(actions_group)

        # ── GenTab directo ───────────────────────────────────────────────────
        gentab_group = QGroupBox(tr("GenTab — Generador de aplicaciones"))
        gentab_group.setStyleSheet(group_style)
        gg_layout = QVBoxLayout(gentab_group)
        gg_layout.setSpacing(6)

        gentab_info = QLabel(
            tr("Genera una aplicación web interactiva desde el contenido de tus pestañas.")
        )
        gentab_info.setWordWrap(True)
        gentab_info.setStyleSheet(f"QWidget {{ color: {c['text_secondary']}; font-size: 12px; }}")
        gg_layout.addWidget(gentab_info)

        # Un botón por formato: cada uno genera una página con estructura propia
        import gentab_formats
        for info in gentab_formats.FORMATS.values():
            btn = QPushButton(info["label"])
            btn.setToolTip(info["description"])
            btn.setStyleSheet(_qa_style)
            btn.setCursor(Qt.PointingHandCursor)
            btn.clicked.connect(
                lambda checked=False, p=info["task"]: self._apply_quick_action(p, "gentab")
            )
            gg_layout.addWidget(btn)

        self._gentab_prompt_input = QTextEdit()
        self._gentab_prompt_input.setPlaceholderText(
            tr("Describe la aplicación a generar...\n"
            "Ej: «Compara los precios de las pestañas en una tabla ordenable»")
        )
        self._gentab_prompt_input.setMaximumHeight(70)
        self._gentab_prompt_input.setAcceptRichText(False)
        self._gentab_prompt_input.setStyleSheet(
            f"QTextEdit {{ background: {c['input_bg']}; color: {c['text_primary']};"
            f" border: 1px solid {c['input_border']}; border-radius: 8px;"
            f" padding: 6px; font-size: 12px; }}"
            f" QTextEdit:focus {{ border-color: {c['input_focus']}; }}"
        )
        gg_layout.addWidget(self._gentab_prompt_input)

        open_gentab_btn = QPushButton(tr("Abrir panel GenTab"))
        open_gentab_btn.setStyleSheet(
            f"QPushButton {{ background: {c['accent']}; color: {c['surface_0']}; border: none;"
            f" border-radius: 8px; padding: 8px 16px; font-size: 13px; font-weight: bold; }}"
            f" QPushButton:hover {{ background: {c['accent_subtle']}; color: {c['accent']}; }}"
        )
        open_gentab_btn.setCursor(Qt.PointingHandCursor)
        open_gentab_btn.clicked.connect(self._open_gentab_panel)
        gg_layout.addWidget(open_gentab_btn)

        layout.addWidget(gentab_group)

        # ── Helio: Panel de sugerencias ────────────────────────
        helio_group = QGroupBox(tr("Sugerencias Helio"))
        helio_group.setStyleSheet(group_style)
        hg_layout = QVBoxLayout(helio_group)
        hg_layout.setSpacing(6)

        helio_info = QLabel(tr("Sugerencias inteligentes basadas en tu actividad"))
        helio_info.setStyleSheet(f"QWidget {{ color: {c['text_secondary']}; font-size: 11px; font-style: italic; }}")
        hg_layout.addWidget(helio_info)

        self._helio_suggestion_frames = []
        for i in range(3):
            frame = QFrame()
            frame.setStyleSheet(
                f"QFrame {{ background: {c['surface_1']}; border: 1px solid {c['border']};"
                f" border-radius: 8px; padding: 4px; }}"
                f" QFrame:hover {{ background: {c['surface_hover']}; border-color: {c['accent']}; }}"
            )
            frame.setCursor(Qt.PointingHandCursor)
            fl = QHBoxLayout(frame)
            fl.setContentsMargins(8, 6, 8, 6)
            fl.setSpacing(8)
            lbl = QLabel(tr("Cargando sugerencias..."))
            lbl.setObjectName(f"helio_sug_label_{i}")
            lbl.setStyleSheet(f"QWidget {{ color: {c['text_primary']}; font-size: 12px; background: transparent; border: none; }}")
            lbl.setWordWrap(True)
            fl.addWidget(lbl, 1)
            action_btn = QPushButton("→")
            action_btn.setFixedSize(24, 24)
            action_btn.setStyleSheet(
                f"QPushButton {{ background: {c['accent_subtle']}; color: {c['accent']};"
                f" border: 1px solid {c['border']}; border-radius: 6px; font-size: 14px; }}"
                f" QPushButton:hover {{ background: {c['accent']}; color: {c['surface_0']}; }}"
            )
            idx = i
            action_btn.clicked.connect(lambda checked=False, n=idx: self._helio_on_suggestion_clicked(n))
            fl.addWidget(action_btn)
            hg_layout.addWidget(frame)
            self._helio_suggestion_frames.append(frame)
        refresh_helio_btn = QPushButton(tr("Actualizar sugerencias"))
        refresh_helio_btn.setStyleSheet(
            f"QPushButton {{ background: {c['surface_1']}; color: {c['text_primary']};"
            f" border: 1px solid {c['border']}; border-radius: 8px;"
            f" padding: 5px 12px; font-size: 12px; }}"
            f" QPushButton:hover {{ background: {c['surface_hover']}; }}"
        )
        refresh_helio_btn.setCursor(Qt.PointingHandCursor)
        refresh_helio_btn.clicked.connect(self._helio_refresh_suggestions)
        hg_layout.addWidget(refresh_helio_btn)

        layout.addWidget(helio_group)

        layout.addStretch()

        # Cargar pestañas al crear el tab
        QTimer.singleShot(500, self._refresh_open_tabs_list)
        # Helio: cargar sugerencias iniciales
        QTimer.singleShot(3000, self._helio_refresh_suggestions)
        return widget
    # ── Métodos de Navegación IA ─────────────────────────────────────────────

    def _run_session_analysis(self) -> None:
        """Ejecuta el análisis de sesión con fallback Helio de 3 niveles."""
        main = self.window()
        if not hasattr(main, "tab_manager"):
            self.add_message_to_chat("System", tr("No se puede acceder al gestor de pestañas."), "error")
            return
        self._refresh_open_tabs_list()

        # Actualizar badge a "analizando"
        self._intent_badge.setText("Analizando...")

        # Helio: usar sistema de 3 niveles
        level = self._helio_detect_intent_level()
        analysis = self._helio_analyze_with_level(level)

        if analysis:
            self._last_session_analysis = analysis
            self._update_session_ui(analysis)

            intent = analysis.get("intent")
            intent_name = intent.value if hasattr(intent, "value") else str(intent)
            conf = int(analysis.get("confidence", 0) * 100)
            tab_count = analysis.get("tab_count", 0)
            domains = ", ".join(analysis.get("domains", [])[:5])
            action = analysis.get("suggested_action", "")
            source = analysis.get("source", f"nivel {level}")

            analysis_summary = (
                tr("Analiza mi sesión de navegación actual:\n- Intención detectada: {intent_name} (confianza: {conf}%)\n- Pestañas abiertas: {tab_count}\n- Dominios: {value}\n- Acción sugerida: {action}\n- Motor de análisis: {source}\n\nDame un análisis detallado con insights y próximos pasos.", intent_name=intent_name, conf=conf, tab_count=tab_count, value=domains or tr('varios'), action=action, source=source)
            )

            if hasattr(self, "message_input"):
                self.message_input.setPlainText(analysis_summary)
            if hasattr(self, "assistant_mode"):
                idx = self.assistant_mode.findData("session")
                if idx >= 0:
                    self.assistant_mode.setCurrentIndex(idx)
            if hasattr(self, "tab_widget"):
                self.tab_widget.setCurrentIndex(0)
            return
        # Fallback final: extracción directa
        tabs_context = self._extract_all_open_tabs_context(limit_tabs=6)
        prompt = (
            tr("Analiza estas pestañas que tengo abiertas y dime:\n1. ¿Qué estoy investigando/haciendo?\n2. Insights clave de cada pestaña\n3. Próximos pasos recomendados\n\n{tabs_context}", tabs_context=tabs_context)
        )
        if hasattr(self, "message_input"):
            self.message_input.setPlainText(prompt)
        if hasattr(self, "tab_widget"):
            self.tab_widget.setCurrentIndex(0)
        self._intent_badge.setText(tr("Análisis manual solicitado"))
    def _update_session_ui(self, analysis: dict) -> None:
        """Actualiza los widgets del tab Navegación con los datos del análisis."""
        intent = analysis.get("intent")
        confidence = analysis.get("confidence", 0.0)
        action = analysis.get("suggested_action", "")

        _INTENT_LABELS = {
            "research":      tr("Investigación"),
            "shopping":      tr("Compras"),
            "news":          tr("Noticias"),
            "travel":        tr("Viajes"),
            "coding":        tr("Programación"),
            "entertainment": tr("Entretenimiento"),
            "general":       "General",
        }
        # Helio: soportar tanto enums como strings de los diferentes niveles
        intent_key = intent.value if hasattr(intent, "value") else str(intent) if intent else "general"
        label = _INTENT_LABELS.get(intent_key, "General")
        pct = int(confidence * 100)

        self._intent_badge.setText(label)
        self._conf_bar.setValue(pct)
        self._conf_pct_label.setText(f"{pct}%")
        if action:
            self._suggested_action_label.setText(f"{action}")
    def _refresh_open_tabs_list(self) -> None:
        """Actualiza la lista de pestañas abiertas en el tab Navegación."""
        if not hasattr(self, "_open_tabs_list"):
            return
        self._open_tabs_list.clear()
        main = self.window()
        if not hasattr(main, "tab_manager"):
            return
        tabs = main.tab_manager.tabs
        count = 0
        for i in range(tabs.count()):
            widget = tabs.widget(i)
            if widget is None:
                continue
            url = widget.url().toString() if hasattr(widget, "url") else ""
            if not url or url.startswith("about:"):
                continue
            title = tabs.tabText(i) or url
            item = QListWidgetItem(f"  {i+1}. {title[:55]}")
            item.setToolTip(url)
            item.setData(Qt.UserRole, url)
            self._open_tabs_list.addItem(item)
            count += 1
        self._tabs_count_label.setText(tr("{count} pestaña{value}", count=count, value='s' if count != 1 else ''))
    def _on_tab_item_double_click(self, item: QListWidgetItem) -> None:
        """Al hacer doble clic en una pestaña, activa ese tab en el navegador."""
        url = item.data(Qt.UserRole)
        if not url:
            return
        main = self.window()
        if not hasattr(main, "tab_manager"):
            return
        tabs = main.tab_manager.tabs
        for i in range(tabs.count()):
            w = tabs.widget(i)
            if w and hasattr(w, "url") and w.url().toString() == url:
                tabs.setCurrentIndex(i)
                break
    # Modos del asistente: (id interno, etiqueta visible). La lógica usa el id.
    _ASSISTANT_MODES = [
        ("chat", tr("Chat")),
        ("summary", tr("Resumen pestaña")),
        ("multi", tr("Multi-pestaña")),
        ("session", tr("Sesión")),
        ("gentab", "GenTab"),
        ("search", tr("Búsqueda")),
        ("open", tr("Abrir")),
    ]

    def _set_assistant_mode(self, mode_id: str) -> None:
        if hasattr(self, "assistant_mode"):
            idx = self.assistant_mode.findData(mode_id)
            if idx >= 0:
                self.assistant_mode.setCurrentIndex(idx)
    def _current_assistant_mode(self) -> str:
        if hasattr(self, "assistant_mode"):
            return self.assistant_mode.currentData() or "chat"
        return "chat"
    def _apply_quick_action(self, prompt: str, mode_id: str) -> None:
        """Aplica una acción rápida: pone el prompt en el input y activa el modo."""
        if hasattr(self, "message_input"):
            self.message_input.setPlainText(prompt)
        self._set_assistant_mode(mode_id)
        if hasattr(self, "tab_widget"):
            self.tab_widget.setCurrentIndex(0)
    def _open_gentab_panel(self) -> None:
        """Abre el panel GenTab desde el botón del tab Navegación."""
        prompt = ""
        if hasattr(self, "_gentab_prompt_input"):
            prompt = self._gentab_prompt_input.toPlainText().strip()
        main = self.window()
        if hasattr(main, "gentab_panel") and main.gentab_panel:
            if hasattr(main, "show_advanced_panel"):
                main.show_advanced_panel(main.gentab_panel)
            if prompt and hasattr(main.gentab_panel, "prompt_input"):
                main.gentab_panel.prompt_input.setPlainText(prompt)
        else:
            # Emitir señal para que la MainWindow lo maneje
            self.gentab_requested.emit(prompt)
    def create_settings_tab(self):
        """Tab de configuración del servidor LLM"""
        widget = QWidget()
        layout = QVBoxLayout()
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(12)

        # ── Proveedor ──────────────────────────────────────────────────────────
        prov_group = QGroupBox(tr("Proveedor de IA"))
        prov_layout = QVBoxLayout()

        prov_row = QHBoxLayout()
        prov_row.addWidget(QLabel(tr("Proveedor:")))
        self.chat_provider_combo = QComboBox()
        self.chat_provider_combo.addItem(tr("LM Studio / Local"), PROVIDER_LOCAL)
        self.chat_provider_combo.addItem(tr("llmapi.ai (cloud gratuito)"), PROVIDER_LLMAPI)
        self.chat_provider_combo.addItem(tr("Anthropic (Claude)"), PROVIDER_ANTHROPIC)
        self.chat_provider_combo.addItem(tr("HuggingFace (Inference API)"), PROVIDER_HUGGINGFACE)
        self.chat_provider_combo.addItem(tr("Ollama (local)"), PROVIDER_OLLAMA)
        for pid, spec in OPENAI_COMPAT_PROVIDERS.items():
            self.chat_provider_combo.addItem(spec["label"], pid)
        prov_row.addWidget(self.chat_provider_combo)
        prov_layout.addLayout(prov_row)

        # Local URL
        self.chat_local_widget = QWidget()
        local_layout = QHBoxLayout(self.chat_local_widget)
        local_layout.setContentsMargins(0, 0, 0, 0)
        local_layout.addWidget(QLabel(tr("URL servidor:")))
        self.server_url_input = QLineEdit()
        self.server_url_input.setPlaceholderText("http://localhost:1234")
        if hasattr(self.server_url_input, "setClearButtonEnabled"):
            self.server_url_input.setClearButtonEnabled(True)
        self.server_url_input.textChanged.connect(self.on_server_url_changed)
        local_layout.addWidget(self.server_url_input)
        prov_layout.addWidget(self.chat_local_widget)

        # Cloud (llmapi.ai)
        self.chat_cloud_widget = QWidget()
        cloud_layout = QVBoxLayout(self.chat_cloud_widget)
        cloud_layout.setContentsMargins(0, 0, 0, 0)

        key_row = QHBoxLayout()
        key_row.addWidget(QLabel(tr("API Key:")))
        self.chat_api_key_input = QLineEdit()
        self.chat_api_key_input.setPlaceholderText("lak-...")
        self.chat_api_key_input.setEchoMode(QLineEdit.Password)
        key_row.addWidget(self.chat_api_key_input)
        show_btn = QPushButton()
        self.set_button_icon(show_btn, "eye")
        show_btn.setMaximumWidth(32)
        show_btn.setCheckable(True)
        show_btn.toggled.connect(
            lambda on: self.chat_api_key_input.setEchoMode(
                QLineEdit.Normal if on else QLineEdit.Password
            )
        )
        key_row.addWidget(show_btn)
        cloud_layout.addLayout(key_row)

        model_row = QHBoxLayout()
        model_row.addWidget(QLabel(tr("Modelo:")))
        self.chat_model_combo = QComboBox()
        for m in LLMAPI_FREE_MODELS:
            self.chat_model_combo.addItem(m)
        model_row.addWidget(self.chat_model_combo)
        cloud_layout.addLayout(model_row)

        info_cloud = QLabel(
            tr('API key gratuita en <a href="https://llmapi.ai" style="color:#4f8ef7;">llmapi.ai</a>')
        )
        info_cloud.setOpenExternalLinks(True)
        info_cloud.setTextFormat(Qt.RichText)
        info_cloud.setStyleSheet("QWidget { color: #94a3b8; font-size: 11px; }")
        cloud_layout.addWidget(info_cloud)
        prov_layout.addWidget(self.chat_cloud_widget)

        # ── Panel Anthropic ──────────────────────────────────────────────────
        self.chat_anthropic_widget = QWidget()
        ant_layout = QVBoxLayout(self.chat_anthropic_widget)
        ant_layout.setContentsMargins(0, 0, 0, 0)
        ant_layout.setSpacing(6)

        # API Key
        ant_key_row = QHBoxLayout()
        ant_key_lbl = QLabel(tr("API Key:"))
        ant_key_lbl.setFixedWidth(72)
        ant_key_row.addWidget(ant_key_lbl)
        self.chat_anthropic_key_input = QLineEdit()
        self.chat_anthropic_key_input.setPlaceholderText("sk-ant-api03-...")
        self.chat_anthropic_key_input.setEchoMode(QLineEdit.Password)
        ant_key_row.addWidget(self.chat_anthropic_key_input)
        ant_show_btn = QPushButton()
        self.set_button_icon(ant_show_btn, "eye")
        ant_show_btn.setMaximumWidth(32)
        ant_show_btn.setCheckable(True)
        ant_show_btn.toggled.connect(
            lambda on: self.chat_anthropic_key_input.setEchoMode(
                QLineEdit.Normal if on else QLineEdit.Password
            )
        )
        ant_key_row.addWidget(ant_show_btn)
        ant_layout.addLayout(ant_key_row)

        # Selector de modelo
        ant_model_row = QHBoxLayout()
        ant_model_lbl = QLabel(tr("Modelo:"))
        ant_model_lbl.setFixedWidth(72)
        ant_model_row.addWidget(ant_model_lbl)
        self.chat_anthropic_model_combo = QComboBox()
        fill_anthropic_model_combo(self.chat_anthropic_model_combo)
        ant_model_row.addWidget(self.chat_anthropic_model_combo)
        ant_refresh_btn = QPushButton(tr("Actualizar"))
        ant_refresh_btn.setToolTip(tr("Cargar los modelos disponibles para tu cuenta de Anthropic"))
        ant_refresh_btn.clicked.connect(
            lambda: refresh_anthropic_models(
                self, self.chat_anthropic_key_input.text().strip(), self.chat_anthropic_model_combo
            )
        )
        ant_model_row.addWidget(ant_refresh_btn)
        ant_layout.addLayout(ant_model_row)

        # Descripción del modelo seleccionado
        self.chat_anthropic_model_desc = QLabel("")
        self.chat_anthropic_model_desc.setWordWrap(True)
        self.chat_anthropic_model_desc.setStyleSheet(
            f"QWidget {{ color: {self._C['text_secondary']}; font-size: 11px; }}"
        )
        ant_layout.addWidget(self.chat_anthropic_model_desc)
        self.chat_anthropic_model_combo.currentTextChanged.connect(
            self._update_anthropic_model_desc
        )

        # Link a consola Anthropic
        ant_info = QLabel(
            tr('Obtén tu API key en '
            '<a href="https://console.anthropic.com/settings/keys" '
            'style="color:#4B9EFF;">console.anthropic.com</a>')
        )
        ant_info.setOpenExternalLinks(True)
        ant_info.setTextFormat(Qt.RichText)
        ant_info.setStyleSheet(f"QWidget {{ color: {self._C['text_secondary']}; font-size: 11px; }}")
        ant_layout.addWidget(ant_info)

        prov_layout.addWidget(self.chat_anthropic_widget)
        # ── fin panel Anthropic ──────────────────────────────────────────────

        # ── Panel HuggingFace ────────────────────────────────────────────────
        self.chat_hf_widget = QWidget()
        hf_layout = QVBoxLayout(self.chat_hf_widget)
        hf_layout.setContentsMargins(0, 0, 0, 0)
        hf_layout.setSpacing(6)

        # API Key
        hf_key_row = QHBoxLayout()
        hf_key_lbl = QLabel(tr("API Key:"))
        hf_key_lbl.setFixedWidth(72)
        hf_key_row.addWidget(hf_key_lbl)
        self.chat_hf_key_input = QLineEdit()
        self.chat_hf_key_input.setPlaceholderText("hf_...")
        self.chat_hf_key_input.setEchoMode(QLineEdit.Password)
        hf_key_row.addWidget(self.chat_hf_key_input)
        hf_show_btn = QPushButton()
        self.set_button_icon(hf_show_btn, "eye")
        hf_show_btn.setMaximumWidth(32)
        hf_show_btn.setCheckable(True)
        hf_show_btn.toggled.connect(
            lambda on: self.chat_hf_key_input.setEchoMode(
                QLineEdit.Normal if on else QLineEdit.Password
            )
        )
        hf_key_row.addWidget(hf_show_btn)
        hf_layout.addLayout(hf_key_row)

        # Selector de modelo
        hf_model_row = QHBoxLayout()
        hf_model_lbl = QLabel(tr("Modelo:"))
        hf_model_lbl.setFixedWidth(72)
        hf_model_row.addWidget(hf_model_lbl)
        self.chat_hf_model_combo = QComboBox()
        for hf_m in HUGGINGFACE_MODELS:
            self.chat_hf_model_combo.addItem(hf_m)
        self.chat_hf_model_combo.setEditable(True)
        self.chat_hf_model_combo.setInsertPolicy(QComboBox.NoInsert)
        self.chat_hf_model_combo.setPlaceholderText(tr("organización/nombre-del-modelo"))
        hf_model_row.addWidget(self.chat_hf_model_combo)
        hf_layout.addLayout(hf_model_row)

        # Descripción del modelo
        self.chat_hf_model_desc = QLabel("")
        self.chat_hf_model_desc.setWordWrap(True)
        self.chat_hf_model_desc.setStyleSheet(
            f"QWidget {{ color: {self._C['text_secondary']}; font-size: 11px; }}"
        )
        hf_layout.addWidget(self.chat_hf_model_desc)
        self.chat_hf_model_combo.currentTextChanged.connect(self._update_hf_model_desc)

        # Enlace a HuggingFace
        hf_info = QLabel(
            tr('Genera tu token en '
            '<a href="https://huggingface.co/settings/tokens" '
            'style="color:#4B9EFF;">huggingface.co/settings/tokens</a>'
            ' (rol <em>Inference</em>)')
        )
        hf_info.setOpenExternalLinks(True)
        hf_info.setTextFormat(Qt.RichText)
        hf_info.setStyleSheet(f"QWidget {{ color: {self._C['text_secondary']}; font-size: 11px; }}")
        hf_layout.addWidget(hf_info)

        prov_layout.addWidget(self.chat_hf_widget)
        # ── fin panel HuggingFace ────────────────────────────────────────────

        # ── Panel Ollama ─────────────────────────────────────────────────────
        self.chat_ollama_widget = QWidget()
        ol_layout = QVBoxLayout(self.chat_ollama_widget)
        ol_layout.setContentsMargins(0, 0, 0, 0)
        ol_layout.setSpacing(6)

        ol_url_row = QHBoxLayout()
        ol_url_lbl = QLabel("URL:")
        ol_url_lbl.setFixedWidth(72)
        ol_url_row.addWidget(ol_url_lbl)
        self.chat_ollama_url_input = QLineEdit()
        self.chat_ollama_url_input.setPlaceholderText(OLLAMA_DEFAULT_URL)
        ol_url_row.addWidget(self.chat_ollama_url_input)
        ol_layout.addLayout(ol_url_row)

        ol_model_row = QHBoxLayout()
        ol_model_lbl = QLabel(tr("Modelo:"))
        ol_model_lbl.setFixedWidth(72)
        ol_model_row.addWidget(ol_model_lbl)
        self.chat_ollama_model_combo = QComboBox()
        self.chat_ollama_model_combo.setEditable(True)
        self.chat_ollama_model_combo.setInsertPolicy(QComboBox.NoInsert)
        self.chat_ollama_model_combo.setPlaceholderText(tr("vacío = primer modelo instalado"))
        ol_model_row.addWidget(self.chat_ollama_model_combo)
        ol_refresh_btn = QPushButton(tr("Actualizar"))
        ol_refresh_btn.setToolTip(tr("Cargar los modelos instalados en Ollama"))
        ol_refresh_btn.clicked.connect(self._refresh_ollama_models)
        ol_model_row.addWidget(ol_refresh_btn)
        ol_layout.addLayout(ol_model_row)

        ol_info = QLabel(
            tr('Instala Ollama desde <a href="https://ollama.com/download" '
            'style="color:#4B9EFF;">ollama.com</a> y descarga un modelo, '
            'p. ej. <code>ollama pull llama3.2</code>')
        )
        ol_info.setOpenExternalLinks(True)
        ol_info.setTextFormat(Qt.RichText)
        ol_info.setWordWrap(True)
        ol_info.setStyleSheet(f"QWidget {{ color: {self._C['text_secondary']}; font-size: 11px; }}")
        ol_layout.addWidget(ol_info)

        prov_layout.addWidget(self.chat_ollama_widget)
        # ── fin panel Ollama ─────────────────────────────────────────────────

        # ── Paneles cloud OpenAI-compatibles (OpenAI, DeepSeek...) ──────────
        self.chat_compat_fields = {}
        for pid in OPENAI_COMPAT_PROVIDERS:
            fields = build_compat_provider_widget(
                pid, "#4B9EFF", self._C['text_secondary'], self.set_button_icon
            )
            self.chat_compat_fields[pid] = fields
            prov_layout.addWidget(fields.widget)

        # Estado + botones
        conn_row = QHBoxLayout()
        self.test_btn = QPushButton(tr("Probar conexión"))
        self.test_btn.clicked.connect(self.test_connection_safe)
        conn_row.addWidget(self.test_btn)
        save_btn = QPushButton(tr("Guardar"))
        save_btn.clicked.connect(self.save_server_url)
        conn_row.addWidget(save_btn)
        prov_layout.addLayout(conn_row)

        self.connection_status_label = QLabel(tr("Estado: sin configurar"))
        prov_layout.addWidget(self.connection_status_label)

        prov_group.setLayout(prov_layout)
        layout.addWidget(prov_group)

        # ── Avanzado ───────────────────────────────────────────────────────────
        adv_group = QGroupBox(tr("Avanzado"))
        adv_layout = QVBoxLayout()

        temp_row = QHBoxLayout()
        temp_row.addWidget(QLabel(tr("Temperatura:")))
        self.temperature_spin = QSpinBox()
        self.temperature_spin.setRange(0, 20)
        self.temperature_spin.setValue(7)
        self.temperature_spin.setSuffix(" /10")
        temp_row.addWidget(self.temperature_spin)
        adv_layout.addLayout(temp_row)

        tokens_row = QHBoxLayout()
        tokens_row.addWidget(QLabel(tr("Máx tokens:")))
        self.max_tokens_spin = QSpinBox()
        self.max_tokens_spin.setRange(100, 8192)
        self.max_tokens_spin.setValue(int(self.llm_config.max_tokens))
        tokens_row.addWidget(self.max_tokens_spin)
        adv_layout.addLayout(tokens_row)

        adv_group.setLayout(adv_layout)
        layout.addWidget(adv_group)

        layout.addStretch()

        # Conectar cambio de proveedor
        self.chat_provider_combo.currentIndexChanged.connect(self._on_chat_provider_changed)

        # Poblar con valores guardados
        self._populate_chat_settings_ui()

        widget.setLayout(layout)
        return widget
    def _populate_chat_settings_ui(self):
        if hasattr(self, "chat_provider_combo"):
            idx = self.chat_provider_combo.findData(self.llm_config.provider)
            self.chat_provider_combo.setCurrentIndex(max(idx, 0))
        if hasattr(self, "server_url_input"):
            self.server_url_input.setText(self.llm_config.local_url or "")
        if hasattr(self, "chat_api_key_input"):
            self.chat_api_key_input.setText(self.llm_config.llmapi_key or "")
        if hasattr(self, "chat_model_combo"):
            mi = self.chat_model_combo.findText(self.llm_config.llmapi_model)
            if mi >= 0:
                self.chat_model_combo.setCurrentIndex(mi)
        # Poblar campos Anthropic
        if hasattr(self, "chat_anthropic_key_input"):
            self.chat_anthropic_key_input.setText(self.llm_config.anthropic_key or "")
        if hasattr(self, "chat_anthropic_model_combo"):
            target = self.llm_config.anthropic_model or ANTHROPIC_DEFAULT_MODEL
            select_anthropic_model(self.chat_anthropic_model_combo, target)
            self._update_anthropic_model_desc(self.chat_anthropic_model_combo.currentText())
        # Poblar campos HuggingFace
        if hasattr(self, "chat_hf_key_input"):
            self.chat_hf_key_input.setText(self.llm_config.huggingface_key or "")
        if hasattr(self, "chat_hf_model_combo"):
            hf_target = self.llm_config.huggingface_model or HUGGINGFACE_DEFAULT_MODEL
            hf_mi = self.chat_hf_model_combo.findText(hf_target)
            if hf_mi >= 0:
                self.chat_hf_model_combo.setCurrentIndex(hf_mi)
            else:
                self.chat_hf_model_combo.setEditText(hf_target)
            self._update_hf_model_desc(self.chat_hf_model_combo.currentText())
        # Poblar campos Ollama
        if hasattr(self, "chat_ollama_url_input"):
            self.chat_ollama_url_input.setText(self.llm_config.ollama_url or OLLAMA_DEFAULT_URL)
        if hasattr(self, "chat_ollama_model_combo"):
            self.chat_ollama_model_combo.setEditText(self.llm_config.ollama_model or "")
        if hasattr(self, "chat_compat_fields"):
            load_compat_fields(self.chat_compat_fields, self.llm_config)
        if hasattr(self, "max_tokens_spin"):
            self.max_tokens_spin.setValue(int(self.llm_config.max_tokens))
        self._on_chat_provider_changed()
    _ANTHROPIC_MODEL_DESCRIPTIONS = ANTHROPIC_MODEL_DESCRIPTIONS

    def _update_anthropic_model_desc(self, model_text: str) -> None:
        """Actualiza la descripción del modelo Anthropic seleccionado."""
        if not hasattr(self, "chat_anthropic_model_desc"):
            return
        desc = self._ANTHROPIC_MODEL_DESCRIPTIONS.get(model_text, "")
        self.chat_anthropic_model_desc.setText(desc)
    _HUGGINGFACE_MODEL_DESCRIPTIONS = {
        "meta-llama/Llama-3.3-70B-Instruct": tr("Llama 3.3 70B — el más potente de Meta, excelente en razonamiento"),
        "meta-llama/Llama-3.1-8B-Instruct": tr("Llama 3.1 8B — ligero y rápido, ideal para tareas sencillas"),
        "meta-llama/Llama-3.2-3B-Instruct": tr("Llama 3.2 3B — ultra-ligero, respuestas muy rápidas"),
        "mistralai/Mistral-7B-Instruct-v0.3": tr("Mistral 7B — equilibrio rendimiento/velocidad, multilingüe"),
        "mistralai/Mixtral-8x7B-Instruct-v0.1": tr("Mixtral 8x7B — MoE de alto rendimiento, contexto largo"),
        "mistralai/Mistral-Small-3.1-24B-Instruct-2503": tr("Mistral Small 3.1 24B — versión reciente, capacidades avanzadas"),
        "Qwen/Qwen2.5-72B-Instruct": tr("Qwen 2.5 72B — muy potente, destaca en código y matemáticas"),
        "Qwen/Qwen2.5-Coder-32B-Instruct": tr("Qwen 2.5 Coder 32B — especializado en programación"),
        "deepseek-ai/DeepSeek-R1": tr("DeepSeek R1 — razonamiento avanzado tipo o1, respuestas largas"),
        "deepseek-ai/DeepSeek-R1-Distill-Qwen-32B": tr("DeepSeek R1 Distill 32B — R1 destilado, más rápido"),
        "google/gemma-2-27b-it": tr("Gemma 2 27B — modelo de Google, muy capaz en instrucciones"),
        "google/gemma-2-9b-it": tr("Gemma 2 9B — versión ligera de Gemma, rápida y eficiente"),
        "microsoft/Phi-4-mini-instruct": tr("Phi-4 Mini — modelo compacto de Microsoft, sorprendentemente capaz"),
    }

    def _update_hf_model_desc(self, model_text: str) -> None:
        """Actualiza la descripción del modelo HuggingFace seleccionado."""
        if not hasattr(self, "chat_hf_model_desc"):
            return
        desc = self._HUGGINGFACE_MODEL_DESCRIPTIONS.get(model_text, "")
        self.chat_hf_model_desc.setText(desc)
    def _on_chat_provider_changed(self):
        if not hasattr(self, "chat_provider_combo"):
            return
        provider = self.chat_provider_combo.currentData()
        if hasattr(self, "chat_local_widget"):
            self.chat_local_widget.setVisible(provider == PROVIDER_LOCAL)
        if hasattr(self, "chat_cloud_widget"):
            self.chat_cloud_widget.setVisible(provider == PROVIDER_LLMAPI)
        if hasattr(self, "chat_anthropic_widget"):
            self.chat_anthropic_widget.setVisible(provider == PROVIDER_ANTHROPIC)
        if hasattr(self, "chat_hf_widget"):
            self.chat_hf_widget.setVisible(provider == PROVIDER_HUGGINGFACE)
        if hasattr(self, "chat_ollama_widget"):
            self.chat_ollama_widget.setVisible(provider == PROVIDER_OLLAMA)
        for pid, fields in getattr(self, "chat_compat_fields", {}).items():
            fields.widget.setVisible(provider == pid)
    def _refresh_ollama_models(self):
        """Rellena el selector con los modelos instalados en Ollama (/api/tags)."""
        cfg = LLMConfig(
            provider=PROVIDER_OLLAMA,
            ollama_url=self.chat_ollama_url_input.text().strip() or OLLAMA_DEFAULT_URL,
        )
        current = self.chat_ollama_model_combo.currentText().strip()
        models = LLMClient(cfg).list_models()
        if not models:
            QMessageBox.warning(
                self, tr("Ollama"),
                tr("No se encontraron modelos en {ollama_url}.\nComprueba que Ollama está ejecutándose y que tienes algún modelo descargado (ollama pull llama3.2).", ollama_url=cfg.ollama_url),
            )
            return
        self.chat_ollama_model_combo.clear()
        self.chat_ollama_model_combo.addItems(models)
        self.chat_ollama_model_combo.setEditText(current if current in models else models[0])
    def create_history_tab(self):
        """Tab del historial de conversaciones"""
        widget = QWidget()
        layout = QVBoxLayout()

        # Controls
        controls_layout = QHBoxLayout()

        self.refresh_history_btn = QPushButton(tr("Refresh History"))
        self.refresh_history_btn.clicked.connect(self.refresh_history)
        controls_layout.addWidget(self.refresh_history_btn)

        self.clear_history_btn = QPushButton(tr("Clear History"))
        self.clear_history_btn.clicked.connect(self.clear_history)
        controls_layout.addWidget(self.clear_history_btn)

        self.export_history_btn = QPushButton(tr("Export History"))
        self.export_history_btn.clicked.connect(self.export_history)
        controls_layout.addWidget(self.export_history_btn)

        layout.addLayout(controls_layout)

        # History list
        self.history_list = QListWidget()
        self.history_list.itemDoubleClicked.connect(self.load_conversation)
        layout.addWidget(self.history_list)

        widget.setLayout(layout)
        return widget
    def create_help_tab(self):
        """Tab de ayuda y documentación"""
        widget = QWidget()
        layout = QVBoxLayout()

        help_text = QTextEdit()
        help_text.setReadOnly(True)
        help_text.setHtml("""
        <h2>Chat with IA Panel - Help</h2>

        <h3>Initial Configuration:</h3>
        <ol>
            <li>Download and install <a href="https://lmstudio.ai/">LM Studio</a></li>
            <li>Open LM Studio and download an AI model</li>
            <li>Start the local server in LM Studio</li>
            <li>Configure the server URL in the "Settings" tab</li>
            <li>Test the connection</li>
        </ol>

        <h3>Using the Chat:</h3>
        <ul>
            <li><strong>Send message:</strong> Write in the text area and press "Send"</li>
            <li><strong>Page context:</strong> Check the box to include information about the current page</li>
            <li><strong>Clear chat:</strong> Use the "Clear Chat" button to start a new conversation</li>
        </ul>

        <h3>Premium plugins from the chat:</h3>
        <p>If you have Scraping, SEO Analyzer or Katphi Office installed, ask the assistant in your own words:</p>
        <ul>
            <li><strong>Scraping:</strong> "extrae los productos de esta página", "exporta la selección a Excel"</li>
            <li><strong>SEO Analyzer:</strong> "analiza el SEO de esta página", "¿qué palabras clave tiene?", "exporta el informe en PDF"</li>
            <li><strong>Katphi Office:</strong> "pon los datos en una hoja de cálculo", "hazme una tabla comparativa en una hoja", "resume este documento" (with the document open in the current tab)</li>
        </ul>
        <p>New spreadsheets, exports and reports are saved in your Downloads folder and opened in Katphi Office, without dialogs, so everything also works by voice.</p>
        <p>Short commands such as "analiza el SEO", "exporta la selección a Excel" or "pon los datos en una hoja" work even without an AI model configured. Before an action that sends something or cannot be undone, the assistant asks first: answer "sí" or "no".</p>

        <h3>Advanced Settings:</h3>
        <ul>
            <li><strong>Temperature:</strong> Controls the creativity of responses (0.0 = very conservative, 1.0 = very creative)</li>
            <li><strong>Max tokens:</strong> Limits the length of responses</li>
        </ul>

        <h3>Typical LM Studio URLs:</h3>
        <ul>
            <li><code>http://localhost:1234</code> - Default port</li>
            <li><code>http://localhost:8080</code> - Alternative port</li>
            <li><code>http://127.0.0.1:1234</code> - Local IP</li>
        </ul>

        <h3>Using Ollama:</h3>
        <ul>
            <li>Install <a href="https://ollama.com/download">Ollama</a> and download a model: <code>ollama pull llama3.2</code></li>
            <li>Select "Ollama (local)" as provider in the "Settings" tab</li>
            <li>Default URL: <code>http://localhost:11434</code>. Press "Actualizar" to list installed models</li>
        </ul>

        <h3>Cloud providers (Anthropic, OpenAI, Gemini, DeepSeek, OpenRouter, Groq, Mistral, Grok, Qwen, HuggingFace, llmapi.ai):</h3>
        <ul>
            <li>Select the provider in the "Settings" tab and paste your API key</li>
            <li>Press "Actualizar" to list the models available for your account, then "Probar conexión"</li>
        </ul>

        <h3>Troubleshooting:</h3>
        <ul>
            <li><strong>Connection error:</strong> Ensure LM Studio or Ollama is running</li>
            <li><strong>Timeout:</strong> The model may take a while to load, wait a few seconds</li>
            <li><strong>Empty response:</strong> Try a simpler message</li>
        </ul>
        """)

        layout.addWidget(help_text)
        widget.setLayout(layout)
        return widget
    def on_server_url_changed(self):
        url = self.server_url_input.text().strip()
        self.server_url = url
        self.llm_config.local_url = url
        self.send_btn.setEnabled(bool(url) or self.llm_config.provider != PROVIDER_LOCAL)
    def save_server_url(self):
        """Guarda configuración del proveedor LLM."""
        if hasattr(self, "chat_provider_combo"):
            self.llm_config.provider = self.chat_provider_combo.currentData()
        if hasattr(self, "server_url_input"):
            self.llm_config.local_url = self.server_url_input.text().strip()
            self.server_url = self.llm_config.local_url
        if hasattr(self, "chat_api_key_input"):
            self.llm_config.llmapi_key = self.chat_api_key_input.text().strip()
        if hasattr(self, "chat_model_combo"):
            self.llm_config.llmapi_model = self.chat_model_combo.currentText()
        # Guardar configuración Anthropic
        if hasattr(self, "chat_anthropic_key_input"):
            self.llm_config.anthropic_key = self.chat_anthropic_key_input.text().strip()
        if hasattr(self, "chat_anthropic_model_combo"):
            item = self.chat_anthropic_model_combo.model().item(
                self.chat_anthropic_model_combo.currentIndex()
            )
            if item and item.isEnabled():
                self.llm_config.anthropic_model = self.chat_anthropic_model_combo.currentText()
        # Guardar configuración HuggingFace
        if hasattr(self, "chat_hf_key_input"):
            self.llm_config.huggingface_key = self.chat_hf_key_input.text().strip()
        if hasattr(self, "chat_hf_model_combo"):
            hf_model = self.chat_hf_model_combo.currentText().strip()
            if hf_model:
                self.llm_config.huggingface_model = hf_model
        # Guardar configuración Ollama
        if hasattr(self, "chat_ollama_url_input"):
            self.llm_config.ollama_url = self.chat_ollama_url_input.text().strip() or OLLAMA_DEFAULT_URL
        if hasattr(self, "chat_ollama_model_combo"):
            self.llm_config.ollama_model = self.chat_ollama_model_combo.currentText().strip()
        if hasattr(self, "chat_compat_fields"):
            save_compat_fields(self.chat_compat_fields, self.llm_config)
        if hasattr(self, "max_tokens_spin"):
            self.llm_config.max_tokens = self.max_tokens_spin.value()
        self.llm_config.save("ChatPanel")
        if hasattr(self, "connection_status_label"):
            self.connection_status_label.setText(tr("Guardado"))
    def test_connection_safe(self):
        """Prueba la conexión con el proveedor configurado."""
        c = self._C
        self.save_server_url()
        if hasattr(self, "status_label"):
            self.status_label.setText(tr("● Probando..."))
            self.status_label.setStyleSheet(
                f"QWidget {{ color: {c['accent']}; font-size: 11px; background: transparent; }}"
            )
        try:
            client = LLMClient(self.llm_config)
            ok, info = client.test()
            if hasattr(self, "status_label"):
                if ok:
                    self.status_label.setText(tr("● Conectado"))
                    self.status_label.setStyleSheet(
                        f"QWidget {{ color: {c['success']}; font-size: 11px; background: transparent; }}"
                    )
                else:
                    self.status_label.setText(tr("● Error"))
                    self.status_label.setStyleSheet(
                        f"QWidget {{ color: {c['error']}; font-size: 11px; background: transparent; }}"
                    )
            if hasattr(self, "connection_status_label"):
                self.connection_status_label.setText(
                    f"{'✓' if ok else '✗'} {info[:80]}"
                )
            if not ok:
                QMessageBox.warning(self, tr("Error de conexión"), info)
        except Exception as e:
            if hasattr(self, "status_label"):
                self.status_label.setText(tr("● Error"))
                self.status_label.setStyleSheet(
                    f"QWidget {{ color: {c['error']}; font-size: 11px; background: transparent; }}"
                )
            QMessageBox.warning(self, tr("Error"), str(e))
    def send_message_safe(self):
        """Send message safely without threads"""
        message = self.message_input.toPlainText().strip()
        if not message:
            return
        # E-008: si el contexto está activado y no hay una extracción reciente de la
        # pestaña actual, se extrae ahora (asíncrono) y se reenvía el mismo mensaje.
        if (self.context_checkbox.isChecked() and not self._ctx_send_retry
                and not self._current_context_is_fresh()):
            try:
                browser = self.window().tab_manager.tabs.currentWidget()
            except Exception:
                browser = None
            if browser is not None:
                state = {"sent": False}

                def _resend(extracted=None):
                    if state["sent"]:
                        return
                    state["sent"] = True
                    if extracted is not None:
                        self.context_display.setPlainText(extracted)
                    elif not self._current_context_is_fresh():
                        # Tiempo agotado: no enviar el contexto de otra página
                        self.context_display.clear()
                    self._ctx_send_retry = True
                    try:
                        self.send_message_safe()
                    finally:
                        self._ctx_send_retry = False
                if self._extract_page_context_async(browser, _resend):
                    # Si la página no responde (renderer colgado), se envía sin esperar más
                    QTimer.singleShot(2000, _resend)
                    return
        self._update_tor_context_warning()
        # Get context from the visible display (what user extracted)
        context = ""
        if self.context_checkbox.isChecked():
            context = self.context_display.toPlainText()
            if not context or context.startswith(("Error", "Extracting page content")):
                # No valid context extracted
                self.add_message_to_chat("System", tr("Warning: Context checkbox is enabled but no page content extracted. Click 'Extract Page Content' first."), "error")
                context = ""
        # Add user message to chat
        self.add_message_to_chat("User", message, "user")

        mode = self._current_assistant_mode()
        # Origen del mensaje (submit_message): se consume aquí, tras el posible
        # reenvío por la extracción del contexto
        source, self._pending_source = getattr(self, "_pending_source", "text"), "text"

        # Respuesta a una pregunta de confirmación («¿Envío el mensaje?» -> «sí»)
        if self._handle_pending_confirmation(message):
            self.message_input.clear()
            return

        # Comandos interactivos del navegador (funcionan incluso sin servidor LLM)
        # Por voz, una orden ("atrás", "abre el segundo") va antes que el modo
        # Búsqueda/Abrir: si no, se buscaría "atrás" en vez de volver atrás
        if source == "voice" and mode in ("search", "open"):
            if self._try_handle_browser_command(message):
                self.message_input.clear()
                return
        if mode == "search":
            if self._try_handle_browser_command(f'busca {message}'):
                self.message_input.clear()
                return
        if mode == "open":
            if self._try_handle_browser_command(f"abre {message}"):
                self.message_input.clear()
                return
        if self._try_handle_browser_command(message):
            self.message_input.clear()
            return
        missing = self._llm_missing_message()
        if missing:
            # Sin ventana modal: el aviso queda en el chat y el control por voz lo lee
            self.message_input.clear()
            self._notify(missing + " " + tr("Mientras tanto puedes usar órdenes directas, como "
                                             "«atrás», «busca…» o «analiza el SEO»."), False)
            return
        # Clear input
        self.message_input.clear()

        # Disable send button while processing
        self.send_btn.setEnabled(False)
        self.send_btn.setText("Processing...")
        self._start_activity(tr("Procesando..."))

        try:
            # Construir prompt según modo
            if mode == "summary":  # resumen pestaña actual
                if not context:
                    # La extracción es asíncrona: el contexto llega en el siguiente envío
                    self.extract_page_content_now()
                    context = self.context_display.toPlainText()
                user_content = (
                    tr("Resume de forma clara y estructurada el siguiente contenido de la pestaña actual. Incluye puntos clave, hallazgos y próximos pasos.\n\n{context}\n\nSolicitud del usuario: {message}", context=context, message=message)
                )
            elif mode == "multi":  # resumen multi-pestaña
                all_tabs_context = self._extract_all_open_tabs_context(limit_tabs=8)
                user_content = (
                    tr("Resume y compara el contenido de TODAS estas pestañas abiertas. Devuelve: resumen ejecutivo, diferencias clave y recomendaciones accionables.\n\n{all_tabs_context}\n\nSolicitud del usuario: {message}", all_tabs_context=all_tabs_context, message=message)
                )
                self.add_message_to_chat("System", tr("Contexto multi-pestaña extraído."), "assistant")
            elif mode == "session":  # analizar sesión
                all_tabs_context = self._extract_all_open_tabs_context(limit_tabs=10)
                intent_info = ""
                if self._last_session_analysis:
                    intent = self._last_session_analysis.get("intent")
                    conf = int(self._last_session_analysis.get("confidence", 0) * 100)
                    intent_name = intent.value if hasattr(intent, "value") else str(intent) if intent else "general"
                    intent_info = tr("\nIntención detectada automáticamente: {intent_name} ({conf}% confianza)\n", intent_name=intent_name, conf=conf)
                user_content = (
                    tr("Analiza la sesión de navegación del usuario.{intent_info}\nPestañas abiertas:\n{all_tabs_context}\n\nSolicitud: {message}", intent_info=intent_info, all_tabs_context=all_tabs_context, message=message)
                )
                self.add_message_to_chat("System", tr("Contexto de sesión capturado para análisis."), "assistant")
            elif mode == "gentab":  # Crear GenTab
                # Despachar al panel GenTab en vez de al chat
                self._create_gentab_from_chat(message)
                self.message_input.clear()
                self.send_btn.setEnabled(True)
                self.send_btn.setText(tr("Enviar"))
                self._stop_activity()
                return
            else:
                if context:
                    user_content = tr("Estoy viendo una página web. Contenido:\n\n{context}\n\n---\n\nBasándote en este contenido, {message}", context=context, message=message)
                    self.add_message_to_chat("System", tr("Contexto enviado ({count} chars)", count=len(context)), "assistant")
                else:
                    user_content = message
            # Seleccionar prompt de sistema según modo
            system_prompt = SYSTEM_PROMPT_BROWSER
            if mode == "summary" or mode == "multi":
                system_prompt = (
                    "You are an expert assistant that creates high-quality summaries in Spanish. "
                    "Be clear, structured and practical. Use headings and bullet points."
                )
            elif mode == "session":
                system_prompt = SYSTEM_PROMPT_NAV_ANALYST
            else:
                system_prompt += self.assistant_tools.prompt_section() + self._browser_state_note()
            # Conversación persistente: incluir últimos turnos
            history_window = self.session_messages[-10:] if self.session_messages else []
            messages = [{"role": "system", "content": system_prompt}] + history_window + [
                {"role": "user", "content": user_content}
            ]

            temperature = getattr(self.llm_config, "temperature", 0.7)
            # Límite razonable: evita respuestas interminables y timeouts
            max_tokens = max(1024, min(8192, getattr(self.llm_config, "max_tokens", 4096)))

            # Guardar el mensaje del usuario en historial antes de lanzar el worker
            self.session_messages.append({"role": "user", "content": user_content})

            # Nuevo turno: el LLM puede encadenar búsquedas Scrapelio (ver _on_chat_finished)
            self._agent_steps = 0
            self._plugin_steps = 0
            self._agent_cancelled = False
            self._agent_system_prompt = system_prompt

            # Lanzar worker asíncrono para no bloquear el UI
            self._launch_chat_worker(messages, message, max_tokens, temperature)
            return  # el resto lo gestionan los slots del worker
        except Exception as e:
            _chat_log.critical(tr("Error preparando mensaje: %s"), e, exc_info=True)
            self.add_message_to_chat("System", tr("Error al preparar mensaje: {e}", e=e), "error")
            self.send_btn.setEnabled(True)
            self.send_btn.setText(tr("Enviar"))
            self._stop_activity()
    # ── Worker asíncrono para chat ────────────────────────────────────────────

    def _launch_chat_worker(self, messages: list, original_message: str,
                            max_tokens: int, temperature: float):
        """Lanza ChatWorker en segundo plano. NO bloquea el hilo principal."""
        # Cancelar worker anterior si sigue activo (sigue en _chat_workers hasta que acabe)
        self._stop_chat_worker()
        self._reveal_flush()
        self._streaming_placeholder_added = False
        self._streaming_original_message = original_message

        worker = ChatWorker(self.llm_config, messages, max_tokens, temperature)
        self._chat_worker = worker
        self._chat_workers.append(worker)
        worker.chunk_received.connect(self._on_chat_chunk)
        worker.result_ready.connect(self._on_chat_finished)
        worker.error.connect(self._on_chat_error)
        worker.finished.connect(lambda w=worker: self._release_chat_worker(w))

        # Botón cambia a "Cancelar"
        self.send_btn.setEnabled(True)
        self.send_btn.setText(tr("Cancelar"))
        try:
            self.send_btn.clicked.disconnect()
        except Exception:
            pass
        self.send_btn.clicked.connect(self._cancel_chat_worker)

        worker.start()

    def _stop_chat_worker(self):
        """
        Cancela el worker actual sin bloquear la UI: cierra su respuesta HTTP y
        desconecta sus señales para que no llegue nada más de ese turno.
        El objeto sigue vivo en _chat_workers hasta QThread.finished.
        """
        worker = self._chat_worker
        self._chat_worker = None
        if worker is None:
            return
        for sig in (worker.chunk_received, worker.result_ready, worker.error):
            try:
                sig.disconnect()
            except (RuntimeError, TypeError):
                pass
        if worker.isRunning():
            worker.cancel()

    def _release_chat_worker(self, worker):
        """Slot de QThread.finished: suelta la referencia y libera el objeto Qt."""
        if worker in self._chat_workers:
            self._chat_workers.remove(worker)
        if self._chat_worker is worker:
            self._chat_worker = None
        worker.deleteLater()

    def shutdown_workers(self, timeout_ms: int = 3000):
        """Cancela y espera todos los hilos del panel (llamar desde closeEvent de la ventana)."""
        self._agent_cancelled = True
        self._stop_chat_worker()
        for w in list(self._chat_workers) + list(self._scrapelio_workers):
            try:
                if hasattr(w, "cancel"):
                    w.cancel()
                w.wait(timeout_ms)
            except RuntimeError:
                pass
        self.plugin_tools.shutdown(timeout_ms)

    def _cancel_chat_worker(self):
        """Cancela el worker en curso y restaura el botón de envío."""
        self._agent_cancelled = True
        self._stop_chat_worker()
        self._reveal_flush()
        self.add_message_to_chat("System", tr("Generación cancelada."), "assistant")
        self._restore_send_button()
        self._stop_activity()

    def _tag_regexes(self):
        """Etiquetas de acción que el LLM escribe para controlar el navegador: las del
        navegador y las de los plugins cargados. Devuelve (completa, aún abierta)."""
        tags = tuple(CORE_TAGS) + tuple(self.assistant_tools.tags())
        if getattr(self, "_tag_re_key", None) != tags:
            alt = "|".join(re.escape(t) for t in tags)
            self._tag_re_cache = (
                re.compile(rf"<({alt})>\s*(.*?)\s*</\1>", re.IGNORECASE | re.DOTALL),
                # Etiqueta aún abierta durante el streaming (se oculta hasta que se cierre)
                re.compile(rf"<(?:{alt})>(?:(?!</).)*$|<[a-z/_]{{0,17}}$", re.IGNORECASE | re.DOTALL),
            )
            self._tag_re_key = tags
        return self._tag_re_cache
    _MAX_BROWSER_ACTIONS = 3  # acciones de navegación por respuesta
    _MAX_AGENT_SEARCHES = 2
    _MAX_PLUGIN_STEPS = 4      # usos de plugins encadenados por turno
    _OPEN_INTENT_RE = re.compile(
        r"\b(?:abr[eaií]\w*|ábre\w*|open|visita\w*|ll[eé]va\w*|navega\w*|ve\s+a|ir\s+a)\b",
        re.IGNORECASE)

    def _strip_action_tags(self, text: str) -> str:
        full_re, partial_re = self._tag_regexes()
        text = full_re.sub("", text or "")
        return partial_re.sub("", text).strip()

    def _on_chat_chunk(self, chunk: str):
        """Acumula el fragmento de streaming; la animación lo va mostrando (_reveal_tick)."""
        if not self._streaming_placeholder_added:
            self.add_message_to_chat("IA", "", "assistant")
            self._streaming_placeholder_added = True
            self._streaming_text = ""
            self._reveal_begin(self._last_msg_label)
        self._streaming_text = getattr(self, "_streaming_text", "") + chunk
        original = getattr(self, "_streaming_original_message", "")
        visible = self._strip_echo(self._strip_action_tags(self._streaming_text), original)
        # Si el modelo empieza repitiendo la petición, no enseñarla para quitarla luego
        key = (original or "").strip().rstrip(".!?¡¿ ").lower()
        if len(key) >= 10 and len(visible) <= len(key) and key.startswith(visible.lower()):
            visible = ""
        self._reveal_set_target(visible)

    # ── Animación de aparición del texto (al estilo del chat de claude.ai) ──
    # El texto llega a trompicones; aquí se muestra a ritmo constante y cada
    # carácter nuevo aparece con un fundido corto, ya con formato desde el principio.
    _REVEAL_TICK_MS = 16
    _REVEAL_FADE_S = 0.36       # duración del fundido de cada carácter
    _REVEAL_MIN_CPS = 80        # velocidad mínima (caracteres/segundo)
    _REVEAL_CATCHUP_S = 0.5     # el texto pendiente se alcanza en ~este tiempo
    _REVEAL_FINISH_S = 0.3      # al terminar la respuesta, lo pendiente sale en ~este tiempo
    _HTML_TOKEN_RE = re.compile(r"<[^>]*>|&#?\w+;|[^<&]", re.DOTALL)

    def _reveal_begin(self, label) -> None:
        self._reveal_flush()
        if label is None:
            return
        self._reveal = {"label": label, "target": "", "shown": 0.0, "times": [],
                        "final": None, "last": time.monotonic(), "rendered": None}
        if self._reveal_timer is not None:
            self._reveal_timer.setInterval(self._REVEAL_TICK_MS)

    def _reveal_set_target(self, text: str) -> None:
        st = self._reveal
        if st is None:
            return
        st["target"] = text or ""
        self._reveal_start_timer()

    def _reveal_finish(self, final_text: str) -> None:
        """La respuesta está completa: terminar la animación y dejar el formato final."""
        st = self._reveal
        if st is None:
            return
        st["final"] = final_text or ""
        st["target"] = st["final"]
        self._reveal_start_timer()

    def _reveal_start_timer(self) -> None:
        if self._reveal_timer is None:
            self._reveal_timer = QTimer(self)
            self._reveal_timer.setInterval(self._REVEAL_TICK_MS)
            self._reveal_timer.timeout.connect(self._reveal_tick)
        if not self._reveal_timer.isActive():
            if self._reveal is not None:
                self._reveal["last"] = time.monotonic()
            self._reveal_timer.start()

    def _reveal_stop_timer(self) -> None:
        if self._reveal_timer is not None:
            self._reveal_timer.stop()

    @staticmethod
    def _label_alive(label) -> bool:
        try:
            label.objectName()
            return True
        except RuntimeError:   # el widget ya se destruyó (chat borrado)
            return False

    def _reveal_tick(self) -> None:
        st = self._reveal
        if st is None or not self._label_alive(st["label"]):
            self._reveal = None
            self._reveal_stop_timer()
            return
        now = time.monotonic()
        dt = min(now - st["last"], 0.1)
        st["last"] = now
        target = st["target"]
        total = len(target)
        shown = min(st["shown"], total)
        backlog = total - shown
        if backlog > 0:
            cps = max(self._REVEAL_MIN_CPS, backlog / self._REVEAL_CATCHUP_S)
            if st["final"] is not None:
                cps = max(cps, backlog / self._REVEAL_FINISH_S)
            shown = min(total, shown + cps * dt)
        st["shown"] = shown
        k = int(shown)
        times = st["times"]
        del times[k:]
        times.extend([now] * (k - len(times)))

        # Opacidad de los caracteres que aún se están fundiendo (desde el final)
        alphas = []
        i = k - 1
        while i >= 0:
            age = now - times[i]
            if age >= self._REVEAL_FADE_S:
                break
            if not target[i].isspace():
                t = age / self._REVEAL_FADE_S
                alphas.append(1.0 - (1.0 - t) ** 2)   # ease-out
            i -= 1

        if k >= total and not alphas:
            if st["final"] is not None:
                self._reveal_complete()
                return
            self._reveal_stop_timer()          # al día: esperar al siguiente fragmento
            if st["rendered"] == (k, False):
                return
        key = (k, bool(alphas))
        if not alphas and st["rendered"] == key:
            return
        st["rendered"] = key
        html = self.format_ai_response(target[:k]) if k else ""
        if alphas and html:
            html = self._fade_html_tail(html, alphas)
        t0 = time.perf_counter()
        self._set_bubble_html(st["label"], html)
        # Respuestas largas: menos fotogramas para no saturar el hilo de la interfaz
        cost_ms = (time.perf_counter() - t0) * 1000
        interval = int(min(80, max(self._REVEAL_TICK_MS, cost_ms * 2.5)))
        if self._reveal_timer is not None and self._reveal_timer.interval() != interval:
            self._reveal_timer.setInterval(interval)

    def _fade_html_tail(self, html: str, alphas: list) -> str:
        """Da a los últimos caracteres visibles del HTML la opacidad indicada (alphas: del último hacia atrás)."""
        color = QColor(self._C.get("text_primary", "#F0F0F0"))
        if not color.isValid():
            color = QColor("#F0F0F0")
        r, g, b = color.red(), color.green(), color.blue()
        tokens = self._HTML_TOKEN_RE.findall(html)
        n = 0
        for j in range(len(tokens) - 1, -1, -1):
            if n >= len(alphas):
                break
            tok = tokens[j]
            if tok.startswith("<") or tok.isspace():
                continue
            tokens[j] = (f'<span style="color:rgba({r},{g},{b},{alphas[n]:.2f});">'
                         f'{tok}</span>')
            n += 1
        return "".join(tokens)

    def _set_bubble_html(self, label, html: str) -> None:
        sb = self.chat_scroll.verticalScrollBar()
        stick = sb.value() >= sb.maximum() - 48   # no arrastrar si el usuario ha subido
        label.setTextFormat(Qt.RichText)
        label.setText(html)
        label.adjustSize()
        if stick:
            QTimer.singleShot(0, lambda: sb.setValue(sb.maximum()))

    def _reveal_complete(self) -> None:
        """Formato final + botones de enlaces; deja la animación libre."""
        st = self._reveal
        self._reveal = None
        self._reveal_stop_timer()
        if st is None or not self._label_alive(st["label"]):
            return
        text = st["final"] if st["final"] is not None else st["target"]
        label = st["label"]
        try:
            self._set_bubble_html(label, self.format_ai_response(text) if text else "")
            if st["final"] is not None:
                links = self._extract_urls_from_message(text)
                bubble = label.parentWidget()
                if links and bubble is not None and bubble.layout() is not None:
                    self._add_recommendation_cards(bubble.layout(), links)
            self.chat_messages_widget.updateGeometry()
        except Exception:
            _chat_log.exception(tr("No se pudo completar el mensaje de la IA"))

    def _reveal_flush(self) -> None:
        """Termina en el acto la animación en curso (nuevo turno, cancelación)."""
        if self._reveal is not None:
            self._reveal_complete()

    @staticmethod
    def _strip_echo(text: str, original: str) -> str:
        """Quita la petición del usuario si el modelo la repite al principio ("Resume esta página.")."""
        key = (original or "").strip().rstrip(".!?¡¿ ").lower()
        if len(key) < 10 or not text.lower().startswith(key):
            return text
        if text[len(key):len(key) + 1] not in ("", ".", "!", "?", ":", "\n"):
            return text
        rest = text[len(key):].lstrip(".!?:¡¿ \n")
        return rest or text

    def _on_chat_finished(self, full_content: str):
        """Llamado cuando el worker termina correctamente."""
        actions = self._tag_regexes()[0].findall(full_content or "")
        visible = self._strip_echo(self._strip_action_tags(full_content),
                                   getattr(self, "_streaming_original_message", ""))
        if not self._streaming_placeholder_added:
            # Sin streaming: también se muestra con la animación
            if visible:
                self.add_message_to_chat("IA", "", "assistant")
                self._reveal_begin(self._last_msg_label)
                self._reveal_finish(visible)
        elif self._reveal is not None:
            self._reveal_finish(visible)
        # Registrar en historial (con las etiquetas: el LLM ve lo que pidió)
        self.session_messages.append({"role": "assistant", "content": full_content})
        original = getattr(self, "_streaming_original_message", "")
        self.save_to_history(original, visible)

        # Ejecutar las acciones pedidas por el LLM
        open_targets = [arg for tag, arg in actions if tag.lower() == "open" and arg]
        if open_targets:
            # Solo se abren pestañas si el usuario lo pidió ("dame enlaces" no abre nada)
            if self._OPEN_INTENT_RE.search(original or ""):
                self._open_assistant_targets(open_targets)
            else:
                _chat_log.info(tr("Ignorado <open> sin petición del usuario: %s"), open_targets)
        self._run_llm_browser_actions(actions, original)
        tool_tags = set(self.assistant_tools.tags())
        plugin_calls = [(tag.lower(), arg) for tag, arg in actions if tag.lower() in tool_tags]
        if plugin_calls and not self._agent_cancelled:
            if self._plugin_steps < self._MAX_PLUGIN_STEPS:
                self._plugin_steps += 1
                if self._ask_confirmation(*plugin_calls[0]):
                    return
                self._run_plugin_tool(*plugin_calls[0])
                return
            _chat_log.info(tr("Límite de usos de plugins en este turno; ignorado <%s>"), plugin_calls[0][0])
        queries = [arg for tag, arg in actions if tag.lower() == "search" and arg]
        if (queries and not self._agent_cancelled
                and self._agent_steps < self._MAX_AGENT_SEARCHES):
            self._agent_steps += 1
            # Seguimos ocupados: buscar y devolver los resultados al LLM
            self._start_activity(tr("Buscando en Scrapelio..."))
            self._scrapelio_search(queries[0], on_done=self._continue_agent_with_results)
            return
        if self._agent_steps:
            self._report_recommended_results(visible)
        self._restore_send_button()
        self._stop_activity()
        self.reply_finished.emit(visible)

    def _run_llm_browser_actions(self, actions: list, original: str) -> None:
        """Ejecuta las etiquetas <nav>/<tab>/<scroll>/<find>/<zoom> que escribió el LLM."""
        done = 0
        for tag, arg in actions:
            tag = tag.lower()
            if tag not in ("nav", "tab", "scroll", "find", "zoom"):
                continue
            arg = (arg or "").strip()
            if tag != "find" and arg.lower() not in TAG_VALUES.get(tag, ()) and not (
                    tag == "tab" and arg.isdigit()):
                _chat_log.info(tr("Ignorada acción no válida del LLM: <%s>%s"), tag, arg)
                continue
            if tag == "tab" and arg.lower() == "close" and not CLOSE_INTENT_RE.search(original or ""):
                _chat_log.info(tr("Ignorado <tab>close</tab> sin petición del usuario"))
                continue
            if done >= self._MAX_BROWSER_ACTIONS:
                break
            done += 1
            ok, msg = self.browser_actions.execute(tag, arg)
            self._notify(msg, ok)

    def _run_plugin_tool(self, tag: str, arg: str, use_llm: bool = True) -> None:
        """Ejecuta la etiqueta de un plugin y devuelve el resultado al LLM.
        use_llm=False (orden directa sin modelo configurado): solo se avisa del resultado."""
        self._start_activity(tr("Usando {name}...", name=self.assistant_tools.name(tag)))

        def done(ok: bool, message: str, feedback: str):
            if self._agent_cancelled:
                return
            if message:
                self._notify(message, ok)
            if feedback and use_llm:
                self._continue_agent(feedback, tr("Analizando el resultado..."))
                return
            if not use_llm and message:
                self.session_messages.append({"role": "assistant", "content": message})
            self._restore_send_button()
            self._stop_activity()
            # El aviso ya está escrito en el chat (y publicado con notice): no repetirlo
            self.reply_finished.emit("")

        self.assistant_tools.run(tag, arg, done)

    # ── Órdenes directas de plugins y confirmaciones ─────────────────────────

    def _builtin_tool_specs(self) -> list:
        """Herramientas del propio navegador + Scraping/SEO/Office si están cargados."""
        specs = [make_spec(self.page_tools.spec(), "core"), make_spec(self.browser_tools.spec(), "core")]
        return [s for s in specs if s is not None] + self.plugin_tools.assistant_specs()

    def _llm_missing_message(self):
        """Por qué no se puede usar el LLM ahora mismo, o None si está configurado."""
        cfg = self.llm_config
        if cfg.provider == PROVIDER_LOCAL and not cfg.local_url:
            return tr("Configura la URL del servidor en la pestaña Settings")
        if cfg.provider == PROVIDER_LLMAPI and not cfg.llmapi_key:
            return tr("Introduce tu API key de llmapi.ai en la pestaña Settings")
        if cfg.provider == PROVIDER_ANTHROPIC and not cfg.anthropic_key:
            return tr("Introduce tu API key de Anthropic en la pestaña Settings (sk-ant-...)")
        if cfg.provider == PROVIDER_HUGGINGFACE and not cfg.huggingface_key:
            return tr("Introduce tu token de HuggingFace en la pestaña Settings (hf_...)")
        if cfg.provider in OPENAI_COMPAT_PROVIDERS and not cfg.compat_key(cfg.provider):
            label = OPENAI_COMPAT_PROVIDERS[cfg.provider]["label"]
            return tr("Introduce tu API key de {label} en la pestaña Settings", label=label)
        return None

    def _start_direct_tool(self, tag: str, arg: str, text: str) -> None:
        """Orden de un plugin reconocida sin LLM («analiza el SEO», «traduce la página»).
        Si hay un modelo configurado, el resultado se le pasa para que lo explique."""
        self._streaming_original_message = text
        self._agent_steps = 0
        self._plugin_steps = 1
        self._agent_cancelled = False
        self._agent_system_prompt = (SYSTEM_PROMPT_BROWSER + self.assistant_tools.prompt_section()
                                     + self._browser_state_note())
        self.session_messages.append({"role": "user", "content": text})
        # Lo que habría escrito el LLM: así entiende el resultado que se le devuelve
        self.session_messages.append({"role": "assistant", "content": f"<{tag}>{arg}</{tag}>"})
        _chat_log.info(tr("Orden directa de plugin: <%s>%s"), tag, arg)
        if self._ask_confirmation(tag, arg, origin="direct"):
            return
        self._run_plugin_tool(tag, arg, use_llm=self._direct_uses_llm(tag, arg))

    def _direct_uses_llm(self, tag: str, arg: str = "") -> bool:
        return self._llm_missing_message() is None and self.assistant_tools.direct_llm(tag, arg)

    def _ask_confirmation(self, tag: str, arg: str, origin: str = "llm") -> bool:
        """Si la acción lo requiere, pregunta antes de hacerla y la deja pendiente."""
        question = self.assistant_tools.question(tag, arg)
        if not question:
            return False
        hint = tr("Di sí o no.")
        if hint.lower().rstrip(".") not in question.lower():
            question = question.rstrip() + " " + hint
        self._pending_confirm = PendingConfirmation(tag, arg, question, origin)
        self.add_message_to_chat("IA", question, "assistant")
        self.session_messages.append({"role": "assistant", "content": question})
        self._restore_send_button()
        self._stop_activity()
        self.reply_finished.emit(question)
        return True

    def _handle_pending_confirmation(self, message: str) -> bool:
        """Procesa el «sí»/«no» a una acción pendiente. False si el mensaje es otra cosa
        (entonces la acción se descarta y el mensaje sigue su curso normal)."""
        pending, self._pending_confirm = self._pending_confirm, None
        if pending is None or pending.expired():
            return False
        answer = parse_confirmation(message)
        if answer is None:
            _chat_log.info(tr("Acción pendiente descartada por un mensaje nuevo: <%s>"), pending.tag)
            return False
        if not answer:
            self._notify(tr("De acuerdo, no lo hago."))
            self.session_messages.append({"role": "user", "content": message})
            self.session_messages.append({"role": "assistant", "content": tr("Acción cancelada.")})
            return True
        self._agent_cancelled = False
        use_llm = (self._llm_missing_message() is None
                   and (pending.origin == "llm" or self.assistant_tools.direct_llm(pending.tag, pending.arg)))
        self._run_plugin_tool(pending.tag, pending.arg, use_llm=use_llm)
        return True

    def announce(self, text: str) -> None:
        """Aviso de un plugin para el usuario (se ve en el chat y la voz lo puede leer)."""
        text = (text or "").strip()
        if not text:
            return
        self.add_message_to_chat("System", text, "assistant")
        self.announcement.emit(text)

    def cancel_pending_action(self) -> bool:
        """Descarta la acción que esperaba confirmación (p. ej. al decir «para»)."""
        had = self._pending_confirm is not None
        self._pending_confirm = None
        return had

    def _notify(self, message: str, ok: bool = True) -> None:
        """Muestra un aviso en el chat y lo publica para otros componentes (voz)."""
        self.add_message_to_chat("System", message, "assistant" if ok else "error")
        self.notice.emit(message)

    # ── API pública ──────────────────────────────────────────────────────────

    def submit_message(self, text: str, source: str = "text") -> None:
        """Envía un mensaje al asistente como si el usuario lo hubiera escrito.
        source identifica el origen ("voice", "text"...) para los registros."""
        text = (text or "").strip()
        if not text:
            return
        _chat_log.info(tr("Mensaje recibido (%s): %s"), source, text[:120])
        if self._chat_worker and self._chat_worker.isRunning():
            self._cancel_chat_worker()  # un mensaje nuevo sustituye al que estaba en curso
        self._pending_source = source
        self.message_input.setPlainText(text)
        self.send_message_safe()

    def is_busy(self) -> bool:
        """True mientras haya trabajo en curso (incluye esperas previas al LLM, como leer la página)."""
        return (bool(self.activity_timer and self.activity_timer.isActive())
                or bool(self._chat_worker and self._chat_worker.isRunning())
                or bool(self._scrapelio_workers))

    def _browser_state_note(self) -> str:
        """Pestañas abiertas y la actual, para que el LLM pueda usar <tab> y <nav> con sentido."""
        main = self.window()
        tabs = getattr(getattr(main, "tab_manager", None), "tabs", None)
        if tabs is None or not tabs.count():
            return ""
        current = tabs.currentIndex()
        lines = []
        for i in range(min(tabs.count(), 15)):
            title = (tabs.tabText(i) or tr("sin título")).strip()[:60]
            lines.append(f"{i + 1}. {title}{'  <- current tab' if i == current else ''}")
        return ("\n\nBrowser state (tab numbers for <tab>N</tab>; <nav> moves through the current "
                "tab's history, not between tabs):\n" + "\n".join(lines))

    def _open_assistant_targets(self, targets: list) -> None:
        """Abre las URLs (o números de resultado) que pidió el LLM con <open>."""
        urls = []
        for t in targets[:5]:
            t = t.strip().strip("[]()<>\"'")
            if t.isdigit():
                idx = int(t) - 1
                if 0 <= idx < len(self._last_results):
                    urls.append(self._last_results[idx]["url"])
            elif re.match(r"^https?://", t, re.IGNORECASE):
                urls.append(t)
            elif re.match(r"^(?:[a-z0-9-]+\.)+[a-z]{2,}(?:/\S*)?$", t, re.IGNORECASE):
                urls.append(f"https://{t}")
        if urls:
            self._open_urls_in_browser(urls)

    def _result_position(self, url: str) -> int:
        """Posición (desde 1) de la URL en la última búsqueda, o 0."""
        for r in self._last_results:
            if r.get("url") == url:
                return r.get("position") or 0
        return 0

    def _report_recommended_results(self, text: str) -> None:
        """Comunica a Scrapelio qué resultados recomendó el LLM (señal de relevancia)."""
        for url, *_ in self._extract_urls_from_message(text)[:5]:
            position = self._result_position(url)
            if position:
                report_recommended(self._last_query_id, position, url)

    def _continue_agent_with_results(self, query: str, data: dict | None, error: str | None):
        """Devuelve los resultados de Scrapelio al LLM para que continúe la respuesta."""
        if self._agent_cancelled:
            return
        if error:
            feedback = (tr("[Navegador] La búsqueda \"{query}\" falló: {error}. Responde al usuario sin resultados web y sin inventar enlaces.", query=query, error=error))
        else:
            feedback = (tr("[Navegador] ") + format_results_for_llm(data) +
                        tr("\nEl usuario ya ve estos resultados numerados. Continúa tu respuesta usándolos."))
        self._continue_agent(feedback, tr("Analizando resultados..."))

    def _continue_agent(self, feedback: str, activity: str) -> None:
        """Añade el resultado de una herramienta a la conversación y relanza el LLM."""
        self.session_messages.append({"role": "user", "content": feedback})
        window = self.session_messages[-12:]
        while window and window[0]["role"] != "user":   # algunos proveedores exigen empezar por user
            window = window[1:]
        messages = [{"role": "system", "content": self._agent_system_prompt}] + window
        temperature = getattr(self.llm_config, "temperature", 0.7)
        max_tokens = max(1024, min(8192, getattr(self.llm_config, "max_tokens", 4096)))
        self._start_activity(activity)
        self._launch_chat_worker(messages, getattr(self, "_streaming_original_message", ""),
                                 max_tokens, temperature)

    def _on_chat_error(self, error_msg: str):
        """Llamado cuando el worker devuelve un error."""
        self.add_message_to_chat("System", f"{error_msg}", "error")
        self.notice.emit(error_msg)
        self._restore_send_button()
        self._stop_activity()
    def _restore_send_button(self):
        """Restaura el botón de envío a su estado normal."""
        try:
            self.send_btn.clicked.disconnect()
        except Exception:
            pass
        self.send_btn.clicked.connect(self.send_message_safe)
        self.send_btn.setEnabled(True)
        self.send_btn.setText(tr("Enviar"))
    _ORDINALS = {
        "primer": 1, "primero": 1, "primera": 1, "segundo": 2, "segunda": 2,
        "tercer": 3, "tercero": 3, "tercera": 3, "cuarto": 4, "cuarta": 4,
        "quinto": 5, "quinta": 5, "sexto": 6, "sexta": 6, "septimo": 7, "septima": 7,
        "octavo": 8, "octava": 8, "noveno": 9, "novena": 9, "decimo": 10, "decima": 10,
        "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5,
    }
    _NUMBER_WORDS = {"dos": 2, "tres": 3, "cuatro": 4, "cinco": 5, "two": 2, "three": 3,
                     "four": 4, "five": 5}

    def _result_indexes_from_text(self, target: str) -> list:
        """
        Interpreta referencias a la última lista de resultados:
        "el 2", "el segundo", "el 1 y el 3", "los 3 primeros", "todos".
        Devuelve índices base 0, o [] si el texto no se refiere a resultados.
        """
        n_results = len(self._last_results)
        if not n_results or re.search(r"[a-z0-9-]\.[a-z]{2,}", target):
            return []
        if re.match(r"^(?:todos|todas|all)\b", target):
            return list(range(min(n_results, 5)))
        m = re.match(r"^(?:los|las|the)?\s*(\d+|dos|tres|cuatro|cinco|two|three|four|five)\s+"
                     r"(?:primer[oa]s|first)\b", target)
        if m:
            n = int(m.group(1)) if m.group(1).isdigit() else self._NUMBER_WORDS[m.group(1)]
            return list(range(min(n, n_results, 5)))
        # Solo palabras de referencia ("el", "resultado", ordinales, números, "y"...)
        words = re.findall(r"[a-z0-9]+", target)
        filler = {"el", "la", "los", "las", "y", "e", "and", "the", "resultado", "resultados",
                  "enlace", "enlaces", "link", "links", "numero", "n", "o", "result"}
        idxs = []
        for w in words:
            if w.isdigit():
                idxs.append(int(w))
            elif w in self._ORDINALS:
                idxs.append(self._ORDINALS[w])
            elif w not in filler:
                return []
        return [i - 1 for i in dict.fromkeys(idxs) if 1 <= i <= n_results][:5]

    def _try_handle_browser_command(self, message):
        """
        Ejecuta acciones directas del navegador (sin pasar por el LLM):
        - "busca ...": busca en Scrapelio y muestra los resultados en el chat
        - "abre <url|dominio>": abre la(s) web(s)
        - "abre el 2" / "abre los 3 primeros" / "abre todos": abre resultados de la última búsqueda
        - "abre <texto>": abre el mejor resultado de Scrapelio
        Solo se reconocen al inicio del mensaje; el resto lo decide el LLM.
        """
        text = (message or "").strip()
        lower = text.lower().strip()

        # Normalizar acentos para detectar comandos robustamente (busca/busqueda/abrir/etc.)
        normalized = (
            lower.replace("á", "a")
                 .replace("é", "e")
                 .replace("í", "i")
                 .replace("ó", "o")
                 .replace("ú", "u")
        )
        polite = r"^(?:por\s+favor,?\s+|porfa,?\s+|please,?\s+)?"

        # Órdenes de navegación (atrás, pestañas, desplazamiento, zoom, buscar en la página).
        # Van antes que "busca"/"abre": "busca X en la página" o "abre una pestaña nueva".
        command = parse_direct_command(text)
        if command:
            ok, msg = self.browser_actions.execute(*command)
            self._notify(msg, ok)
            self.session_messages.append({"role": "user", "content": text})
            self.session_messages.append({"role": "assistant", "content": msg})
            return True

        # «Ayúdame a rellenar este formulario: me llamo…» (aunque sea largo): primero se leen
        # los campos de la página y el modelo los rellena todos con una sola orden <page>fill>
        if (self.page_tools.form_intent(normalized) and self._llm_missing_message() is None
                and self.assistant_tools.has("page")):
            self._start_direct_tool("page", "form", text)
            return True

        # Órdenes de los plugins cargados («analiza el SEO», «exporta la selección a Excel»...)
        tool = self.assistant_tools.match_direct(text)
        if tool:
            self._start_direct_tool(tool[0], tool[1], text)
            return True

        if re.match(polite + r"(?:resume(?:me|n)?|resumen\s+de|haz(?:me)?\s+un\s+resumen\s+de|"
                             r"de\s+que\s+(?:va|trata)|lee(?:me)?)\s+(?:(?:la|esta|esa)\s+)?"
                             r"(?:pagina|web|pestana)(?:\s+actual)?[\s.!?]*$", normalized):
            self._summarize_current_page(text)
            return True

        search_match = re.match(
            polite + r"(?:busca(?:me|r)?|buscame|search|find)\b[\s:]+(?:en\s+(?:internet|la\s+web|google|scrapelio|widex)\s+)?(.+)$",
            normalized, flags=re.DOTALL,
        )
        if search_match:
            query = text[search_match.start(1):].strip(" .,:;!?¿¡")
            if not query:
                self.add_message_to_chat("System", tr("Escribe qué quieres buscar. Ejemplo: \"busca vuelos baratos a Tokio\""), "error")
                return True
            self._scrapelio_search(query)
            return True

        open_match = re.match(
            polite + r"(?:abre(?:me)?|abrir|open)\b[\s:]+(.+)$",
            normalized, flags=re.DOTALL,
        )
        if open_match:
            target = text[open_match.start(1):].strip(" .,:;!?¿¡")
            if not target:
                self.add_message_to_chat("System", tr("Indica qué quieres abrir. Ejemplo: \"abre github.com\""), "error")
                return True
            # Referencias a la última búsqueda: "el 2", "los tres primeros", "todos"
            idxs = self._result_indexes_from_text(normalized[open_match.start(1):].strip(" .,:;!?¿¡"))
            if idxs:
                urls = [self._last_results[i]["url"] for i in idxs]
                self._open_urls_in_browser(urls)
                titles = "\n".join(f"- [{self._last_results[i].get('title') or self._last_results[i]['url']}]"
                                   f"({self._last_results[i]['url']})" for i in idxs)
                self._notify(tr("Abiertas {count} pestaña(s).", count=len(urls)))
                self.session_messages.append({"role": "user", "content": text})
                self.session_messages.append({"role": "assistant", "content": tr("He abierto:\n{titles}", titles=titles)})
                return True
            links = self._extract_urls_from_message(target)
            urls = [u[0] for u in links]

            # Si no hay URL explícita, intentar detectar dominios sueltos
            if not urls:
                # Dominio con su ruta: "es.wikipedia.org/wiki/Lenteja" no debe quedarse en la portada
                domains = re.findall(r'\b(?:[a-zA-Z0-9-]+\.)+[a-zA-Z]{2,}\b(?:/[^\s<>"\']*)?', target)
                for d in domains:
                    urls.append(f"https://{d}")
            # Sin URL: abrir el mejor resultado de Scrapelio
            if not urls:
                self._scrapelio_search(target, open_first=True)
                return True
            self._open_urls_in_browser(urls)
            self._notify(tr("Abiertas {count} pestaña(s).", count=len(urls)))
            return True
        return False

    # ── Scrapelio: búsqueda asíncrona ────────────────────────────────────────────

    def _scrapelio_search(self, query: str, open_first: bool = False, on_done=None) -> None:
        """
        Busca en Scrapelio en segundo plano y muestra los resultados en el chat.
        open_first: abre el primer resultado en una pestaña.
        on_done(query, data|None, error|None): continuación (p. ej. el LLM).
        """
        worker = ScrapelioSearchWorker(query, parent=self)
        self._scrapelio_workers.append(worker)

        def _finish():
            # Sale de la lista de búsquedas pendientes (is_busy), pero el objeto se libera
            # en QThread.finished: aquí run() aún no ha terminado (C-007). Lo mantiene vivo
            # el parent=self.
            if worker in self._scrapelio_workers:
                self._scrapelio_workers.remove(worker)

        def _ok(q, data):
            _finish()
            results = data.get("results", [])
            if results:
                self._last_results = results
                self._last_query_id = data.get("query_id")
            self._show_scrapelio_results(q, data)
            # El LLM sabe qué resultados ve el usuario (para "¿cuál me recomiendas?")
            if on_done is None:
                self.session_messages.append(
                    {"role": "user", "content": f'busca {q}'})
                self.session_messages.append(
                    {"role": "assistant", "content": format_results_for_llm(data)})
            if open_first and results:
                self._open_url_in_browser(results[0]["url"])
            if on_done:
                on_done(q, data, None)
            elif not self._scrapelio_workers:
                self._stop_activity()

        def _fail(q, err):
            _finish()
            self.add_message_to_chat("System", err, "error")
            if on_done:
                on_done(q, None, err)
            elif not self._scrapelio_workers:
                self._stop_activity()

        worker.results_ready.connect(_ok)
        worker.failed.connect(_fail)
        worker.finished.connect(worker.deleteLater)
        if on_done is None:
            self._start_activity(tr("Buscando en Scrapelio..."))
        worker.start()

    def _show_scrapelio_results(self, query: str, data: dict, limit: int = 8) -> None:
        """Muestra los resultados de Scrapelio como tarjetas numeradas en el chat."""
        import html as _html
        c = self._C
        results = data.get("results", [])[:limit]

        frame = QFrame()
        frame.setObjectName("scrapelioResults")
        lay = QVBoxLayout(frame)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(6)

        total = data.get("total_results", len(results))
        head = QLabel(
            tr("<b>Scrapelio</b> · {total} resultado(s) para «{value}»", total=total, value=_html.escape(query))
            + (tr("<br><i>Buscado como «{value}»: {value2} es demasiado general</i>", value=_html.escape(data['adjusted_query']), value2=_html.escape(', '.join(data['dropped_terms'])))
               if data.get("adjusted_query") else "")
            + (tr(" <i>(coincidencia parcial)</i>") if data.get("relaxed") and results else "")
        )
        head.setTextFormat(Qt.RichText)
        head.setWordWrap(True)
        head.setStyleSheet(f"QWidget {{ color: {c['text_secondary']}; font-size: 11px; background: transparent; }}")
        lay.addWidget(head)

        wikipedia = data.get("wikipedia", [])
        if not results and not wikipedia:
            empty = QLabel(tr("Sin resultados. Prueba con otras palabras."))
            empty.setWordWrap(True)
            empty.setStyleSheet(f"QWidget {{ color: {c['text_muted']}; font-size: 12px; background: transparent; }}")
            lay.addWidget(empty)

        for i, r in enumerate(results, 1):
            url = r.get("url", "")
            title = _html.escape(r.get("title") or url)
            display = _html.escape(r.get("display_url") or r.get("domain") or url)
            snippet = _html.escape(" ".join((r.get("snippet") or "").split())[:180])
            item = QLabel(
                tr("<div><span style='color:{value}'>{i}.</span> <a href='{value2}' style='color:{value3}; text-decoration:none;'><b>{title}</b></a><br><span style='color:{value4}; font-size:11px;'>{display}</span><br><span style='color:{value5}; font-size:11px;'>{snippet}</span></div>", value=c['text_muted'], i=i, value2=_html.escape(url, quote=True), value3=c['accent'], title=title, value4=c['success'], display=display, value5=c['text_secondary'], snippet=snippet)
            )
            item.setTextFormat(Qt.RichText)
            item.setWordWrap(True)
            item.setToolTip(url)
            item.setOpenExternalLinks(False)
            item.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.LinksAccessibleByMouse)
            item.linkActivated.connect(lambda u: self._open_url_in_browser(u))
            item.setStyleSheet("QLabel { background: transparent; padding: 2px 0; }")
            lay.addWidget(item)

        for a in wikipedia:
            url = a.get("url", "")
            extract = _html.escape(" ".join((a.get("extract") or "").split())[:180])
            item = QLabel(
                tr("<div><span style='color:{value}'>W</span> <a href='{value2}' style='color:{value3}; text-decoration:none;'><b>{value4}</b></a> <span style='color:{value}; font-size:11px;'>· Wikipedia</span><br><span style='color:{value5}; font-size:11px;'>{extract}</span></div>", value=c['text_muted'], value2=_html.escape(url, quote=True), value3=c['accent'], value4=_html.escape(a.get('title') or url), value5=c['text_secondary'], extract=extract)
            )
            item.setTextFormat(Qt.RichText)
            item.setWordWrap(True)
            item.setToolTip(url)
            item.setOpenExternalLinks(False)
            item.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.LinksAccessibleByMouse)
            item.linkActivated.connect(lambda u: self._open_url_in_browser(u))
            item.setStyleSheet("QLabel { background: transparent; padding: 2px 0; }")
            lay.addWidget(item)

        btn_style = (
            f"QPushButton {{ background: {c['accent_subtle']}; color: {c['accent']}; "
            f"border: 1px solid {c['accent']}; border-radius: 6px; padding: 5px 10px; font-size: 11px; }}"
            f"QPushButton:hover {{ background: {c['accent']}; color: white; }}"
        )
        row = QHBoxLayout()
        row.setSpacing(6)
        if len(results) > 1:
            n_all = min(len(results), 5)
            open_all = QPushButton(tr("Abrir los {n_all} primeros", n_all=n_all))
            open_all.setCursor(Qt.PointingHandCursor)
            open_all.setStyleSheet(btn_style)
            open_all.clicked.connect(
                lambda _=False, us=[r["url"] for r in results[:n_all]]: self._open_urls_in_browser(us))
            row.addWidget(open_all)
        more = QPushButton(tr("Ver en Scrapelio"))
        more.setCursor(Qt.PointingHandCursor)
        more.setStyleSheet(btn_style)
        more.clicked.connect(lambda _=False, q=query: self._open_url_in_browser(web_search_url(q)))
        row.addWidget(more)
        row.addStretch(1)
        lay.addLayout(row)

        if results:
            hint = QLabel(tr("Pulsa un título o escribe «abre el 2», «abre los 3 primeros»..."))
            hint.setStyleSheet(f"QWidget {{ color: {c['text_muted']}; font-size: 10px; background: transparent; }}")
            lay.addWidget(hint)

        frame.setStyleSheet(
            f"QFrame#scrapelioResults {{ background: {c['surface_1']}; "
            f"border: 1px solid {c['border']}; border-radius: 8px; }}"
        )
        self.chat_messages_layout.addWidget(frame)
        self.chat_messages_widget.updateGeometry()
        QTimer.singleShot(10, lambda: self.chat_scroll.verticalScrollBar().setValue(
            self.chat_scroll.verticalScrollBar().maximum()
        ))
        if results:
            top = ". ".join(f"{i}: {r.get('title') or r.get('domain') or r.get('url', '')}"
                            for i, r in enumerate(results[:3], 1))
            self.notice.emit(tr("{total} resultados para {query}. {top}.", total=total, query=query, top=top))
        else:
            self.notice.emit(tr("Sin resultados para {query}.", query=query))

    def _summarize_current_page(self, user_text: str) -> None:
        """Resume la pestaña actual con el LLM ("resume esta página", "de qué va esta web")."""
        browser = self.browser_actions.current_browser()
        if browser is None or not hasattr(browser, "page"):
            self._notify(tr("No hay ninguna página abierta."), False)
            return
        url = browser.url().toString()
        title = browser.page().title()
        self._start_activity(tr("Leyendo la página..."))

        def on_text(raw):
            text = self._format_page_text(raw or "", url, title) if (raw or "").strip() else ""
            if not text.strip():
                self._stop_activity()
                self._notify(tr("No he podido leer el contenido de esta página."), False)
                return
            system_prompt = (
                tr("You are an expert assistant that summarizes web pages. Write the summary in the same language as this request: «{user_text}», whatever the page's language. Be clear and brief: one sentence on what the page is about, then the 3-5 key points.", user_text=user_text)
            )
            user_content = tr("{value}\n\nSolicitud del usuario: {user_text}", value=text[:12000], user_text=user_text)
            self.session_messages.append({"role": "user", "content": user_content})
            self._agent_steps = 0
            self._agent_cancelled = False
            self._agent_system_prompt = system_prompt
            messages = [{"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_content}]
            temperature = getattr(self.llm_config, "temperature", 0.7)
            max_tokens = max(1024, min(8192, getattr(self.llm_config, "max_tokens", 4096)))
            self._launch_chat_worker(messages, user_text, max_tokens, temperature)

        if not self._run_page_text_js(browser, on_text):
            on_text("")

    def _create_gentab_from_chat(self, prompt: str) -> None:
        """Abre el panel GenTab con el prompt enriquecido con historial del chat."""
        # Helio Mejora 3: enriquecer prompt con historial de conversación
        enriched_prompt = self._helio_build_gentab_context(prompt)

        self.add_message_to_chat(
            "System",
            tr("Abriendo GenTab con el prompt: «{value}{value2}»", value=prompt[:80], value2='...' if len(prompt) > 80 else ''),
            "assistant",
        )
        main = self.window()
        if hasattr(main, "gentab_panel") and main.gentab_panel:
            if hasattr(main, "show_advanced_panel"):
                main.show_advanced_panel(main.gentab_panel)
            if enriched_prompt and hasattr(main.gentab_panel, "prompt_input"):
                main.gentab_panel.prompt_input.setPlainText(enriched_prompt)
        else:
            self.gentab_requested.emit(enriched_prompt)
    def _build_search_url(self, query):
        """URL de la página de resultados de Scrapelio (motor propio)."""
        return web_search_url(query)
    def _extract_all_open_tabs_context(self, limit_tabs=8):
        """Extrae contexto de múltiples pestañas abiertas de forma síncrona (con timeout por pestaña)."""
        import logging as _logging
        _log = _logging.getLogger(__name__)

        main = self.window()
        if not hasattr(main, 'tab_manager') or not main.tab_manager:
            _log.warning(tr("_extract_all_open_tabs_context: tab_manager no disponible"))
            return tr("No se pudo acceder a las pestañas.")
        contexts = []
        tabs = main.tab_manager.tabs
        total = min(tabs.count(), limit_tabs)
        _log.debug(tr("Extrayendo contexto de %d/%d pestañas"), total, tabs.count())

        for i in range(total):
            browser = tabs.widget(i)
            if not browser or not hasattr(browser, "page"):
                _log.debug(tr("Pestaña %d: sin widget o sin page, omitida"), i)
                continue
            try:
                url = browser.url().toString()
            except Exception as e:
                _log.warning(tr("Pestaña %d: error obteniendo URL: %s"), i, e)
                continue
            if not url or url.startswith("about:"):
                continue
            holder = {"text": None}
            loop = QEventLoop()

            def on_text(text, l=loop, h=holder):
                h["text"] = text
                if l.isRunning():
                    l.quit()
            _log.debug(tr("Pestaña %d (%s): solicitando texto…"), i, url[:60])
            QTimer.singleShot(3000, loop.quit)
            try:
                # innerText en vez de toHtml + BeautifulSoup (E-008)
                if not self._run_page_text_js(browser, on_text):
                    continue
                if holder["text"] is None:
                    loop.exec()
            except Exception as e:
                _log.error(tr("Pestaña %d: error en runJavaScript/loop.exec: %s"), i, e, exc_info=True)
                continue
            page_text = holder.get("text") or ""
            if not page_text.strip():
                _log.warning(tr("Pestaña %d (%s): texto vacío tras timeout"), i, url[:60])
                continue
            try:
                title = browser.page().title() or f"Tab {i+1}"
                extracted = self._format_page_text(page_text, url, title)
                contexts.append(f"=== TAB {i+1} ===\n{extracted[:2500]}")
                _log.debug(tr("Pestaña %d: extraídos %d chars"), i, len(extracted))
            except Exception as e:
                _log.error(tr("Pestaña %d: error extrayendo texto: %s"), i, e, exc_info=True)
        if not contexts:
            _log.warning(tr("No se pudo extraer contexto de ninguna pestaña"))
            return tr("No se pudo extraer contenido de pestañas abiertas.")
        _log.info(tr("Contexto multi-pestaña extraído: %d pestañas"), len(contexts))
        return "\n\n".join(contexts)
    def _start_activity(self, base_text=tr("Procesando...")):
        """Inicia animación suave en la etiqueta de estado."""
        c = self._C
        self._activity_idx = 0
        self._activity_text = base_text
        if not self.activity_timer:
            self.activity_timer = QTimer(self)
            self.activity_timer.timeout.connect(
                lambda: self._tick_activity(getattr(self, "_activity_text", "Procesando...")))
        if hasattr(self, "status_label"):
            self.status_label.setStyleSheet(
                f"QWidget {{ color: {c['warning'] if 'warning' in c else '#D29922'}; "
                "font-size: 11px; background: transparent; }}"
            )
        self.activity_timer.start(200)
        self.busy_changed.emit(True)
    def _tick_activity(self, base_text):
        frame = self._activity_frames[self._activity_idx % len(self._activity_frames)]
        self._activity_idx += 1
        if hasattr(self, "status_label"):
            self.status_label.setText(f"{frame} {base_text}")
    def _stop_activity(self):
        """Detiene animación de actividad y actualiza indicador."""
        c = self._C
        if self.activity_timer and self.activity_timer.isActive():
            self.activity_timer.stop()
        self.busy_changed.emit(False)
        if hasattr(self, "status_label"):
            if self.server_url:
                self.status_label.setText(tr("● Conectado"))
                self.status_label.setStyleSheet(
                    f"QWidget {{ color: {c['success']}; font-size: 11px; background: transparent; }}"
                )
            else:
                self.status_label.setText(tr("● Desconectado"))
                self.status_label.setStyleSheet(
                    f"QWidget {{ color: {c['error']}; font-size: 11px; background: transparent; }}"
                )
    _MD_LINK_RE = re.compile(r'\[([^\]]+)\]\((https?://[^)\s]+)\)')
    _BARE_URL_RE = re.compile(r'(?<![="\'>])(https?://[^\s<>"\')\]]+)')

    def _linkify(self, line: str) -> str:
        """Convierte [texto](url) y URLs sueltas en enlaces HTML clicables."""
        import html as _html
        accent = self._C.get("accent", "#4B9EFF")

        def _a(url, label):
            url = url.rstrip('.,;:!?')
            return (f'<a href="{_html.escape(url, quote=True)}" '
                    f'style="color:{accent}; text-decoration:none;">{label}</a>')

        line = self._MD_LINK_RE.sub(lambda m: _a(m.group(2), m.group(1)), line)
        return self._BARE_URL_RE.sub(lambda m: _a(m.group(1), m.group(1).rstrip('.,;:!?')), line)

    def format_ai_response(self, text):
        """
        Formats text with simple lists/headers to readable HTML.
        Adjusted for dark mode: subtle backgrounds and borders.
        """
        if not text:
            return text
        # Convert text to HTML with appropriate formatting
        formatted_text = text

        # Split preserving paragraph breaks (double newlines)
        lines = formatted_text.split('\n')
        formatted_lines = []

        for i, line in enumerate(lines):
            line = line.strip()
            if not line:
                # Línea vacía = separación de párrafo
                formatted_lines.append('<div style="margin: 8px 0;"></div>')
                continue
            line = self._linkify(line)
            # Detect main headings (lines ending with :)
            if line.endswith(':') and len(line) < 100:
                formatted_lines.append(f'<h3 style="margin: 15px 0 10px 0; font-size: 16px; font-weight: bold;">{line}</h3>')
                continue
            # Detect secondary headings (lines starting with **)
            if line.startswith('**') and line.endswith('**'):
                title = line[2:-2]  # Remove **
                formatted_lines.append(f'<h4 style="margin: 12px 0 8px 0; font-size: 14px; font-weight: bold;">{title}</h4>')
                continue
            # Detect numbered lists (lines starting with number.)
            if line and line[0].isdigit() and '. ' in line[:5]:
                parts = line.split('. ', 1)
                if len(parts) == 2:
                    number = parts[0]
                    content = parts[1]
                    formatted_lines.append(f'<div style="margin: 5px 0; padding-left: 20px;"><strong>{number}.</strong> {content}</div>')
                    continue
            # Detect list items with *
            if line.startswith('* ') or line.startswith('- '):
                content = line[2:] if line.startswith('* ') else line[2:]
                formatted_lines.append(f'<div style="margin: 3px 0; padding-left: 20px;">• {content}</div>')
                continue
            # Detect list items with +
            if line.startswith('+ '):
                content = line[2:]
                formatted_lines.append(f'<div style="margin: 3px 0; padding-left: 20px;">• {content}</div>')
                continue
            # Detect bold text (**text**)
            if '**' in line:
                # Replace **text** with <strong>text</strong>
                import re
                line = re.sub(r'\*\*(.*?)\*\*', r'<strong>\1</strong>', line)
            # Detect italic text (*text*)
            if '*' in line and '**' not in line:
                # Replace *text* with <em>text</em> (only if not **)
                import re
                line = re.sub(r'\*([^*]+)\*', r'<em>\1</em>', line)
            # Normal line
            if line:
                formatted_lines.append(f'<div style="margin: 5px 0; line-height: 1.4;">{line}</div>')
        # Join all formatted lines
        formatted_text = '\n'.join(formatted_lines)

        # No inline styles - use current theme QSS
        formatted_text = f"""
        <div style="
            font-family: 'Segoe UI', Arial, sans-serif;
            line-height: 1.55;
            padding: 12px 14px;
            border-radius: 10px;
            margin: 10px 0;
        ">
            {formatted_text}
        </div>
        """

        return formatted_text
    def add_message_to_chat(self, sender, message, message_type):
        """
        Añade un mensaje al chat — estilo documento (no burbujas).

        Usuario: borde izquierdo accent, fondo sutil.
        IA: sin fondo, solo texto.
        Error/Sistema: borde izquierdo rojo, fondo sutil.
        """
        import html as _html

        c = self._C
        timestamp = datetime.now().strftime("%H:%M")

        # Contenedor del mensaje
        msg_widget = QWidget()
        msg_widget.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.MinimumExpanding)

        if message_type == "user":
            msg_widget.setObjectName("userBubble")
            margin_left = 16
        elif message_type == "assistant":
            msg_widget.setObjectName("assistantBubble")
            margin_left = 0
        else:
            msg_widget.setObjectName("errorBubble")
            margin_left = 0
        msg_layout = QVBoxLayout(msg_widget)
        msg_layout.setSpacing(2)

        if message_type == "user":
            msg_layout.setContentsMargins(12, 8, 10, 8)
        else:
            msg_layout.setContentsMargins(12, 6, 10, 6)
        # Fila meta: remitente + hora
        meta_row = QHBoxLayout()
        meta_row.setSpacing(6)

        sender_map = {"user": tr("Tú"), "assistant": sender, "error": tr("Sistema")}
        sender_text = sender_map.get(message_type, sender)

        meta_lbl = QLabel(f"{sender_text}")
        meta_lbl.setObjectName("bubbleTitle")
        meta_lbl.setStyleSheet(
            f"QWidget {{ font-size: 11px; font-weight: 600; "
            f"color: {c['accent'] if message_type == 'user' else c['text_muted']}; "
            "background: transparent; }}"
        )
        meta_row.addWidget(meta_lbl)

        time_lbl = QLabel(timestamp)
        time_lbl.setStyleSheet(f"QWidget {{ font-size: 10px; color: {c['text_muted']}; background: transparent; }}")
        meta_row.addWidget(time_lbl)
        meta_row.addStretch()
        msg_layout.addLayout(meta_row)

        # Contenido del mensaje
        if message_type == "assistant" and sender == "IA":
            content_html = self.format_ai_response(message)
            msg_lbl = QLabel(content_html)
            msg_lbl.setTextFormat(Qt.RichText)
        else:
            msg_lbl = QLabel(message)
            msg_lbl.setTextFormat(Qt.PlainText if message_type != "assistant" else Qt.RichText)
        msg_lbl.setObjectName("bubbleMsg")
        msg_lbl.setWordWrap(True)
        msg_lbl.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.MinimumExpanding)
        msg_lbl.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.LinksAccessibleByMouse)
        # Los enlaces se abren en una pestaña de Katphi, no en el navegador del sistema
        msg_lbl.setOpenExternalLinks(False)
        msg_lbl.linkActivated.connect(lambda u: self._open_url_in_browser(u))
        msg_layout.addWidget(msg_lbl)
        self._last_msg_label = msg_lbl

        # Botones para abrir los enlaces de la respuesta de la IA
        if message_type == "assistant" and sender == "IA":
            links = self._extract_urls_from_message(message)
            if links:
                self._add_recommendation_cards(msg_layout, links)
        # Añadir a la lista con margen izquierdo para mensajes de usuario
        if margin_left:
            row = QHBoxLayout()
            row.setContentsMargins(margin_left, 0, 0, 0)
            row.addWidget(msg_widget)
            row_widget = QWidget()
            row_widget.setLayout(row)
            row_widget.setStyleSheet("QWidget { background: transparent; }")
            self.chat_messages_layout.addWidget(row_widget)
        else:
            self.chat_messages_layout.addWidget(msg_widget)
        # Forzar actualización de layout
        self.chat_messages_widget.updateGeometry()
        self.chat_scroll.updateGeometry()

        # Auto-scroll al final
        QTimer.singleShot(10, lambda: self.chat_scroll.verticalScrollBar().setValue(
            self.chat_scroll.verticalScrollBar().maximum()
        ))
    def _extract_urls_from_message(self, text):
        """Extrae URLs de la respuesta de la IA: markdown [texto](url) y URLs planas."""
        if not text:
            return []
        urls = []
        # Enlaces markdown [texto](url)
        for m in re.finditer(r'\[([^\]]*)\]\((https?://[^\)\s]+)\)', text):
            url = m.group(2).rstrip('.,;:!?)')
            title = (m.group(1).strip() or None)
            if url and url not in [u[0] for u in urls]:
                urls.append((url, title))
        # URLs planas no capturadas ya
        for m in re.finditer(r'https?://[^\s\)\]\>\"]+', text):
            url = m.group(0).rstrip('.,;:!?)')
            if not any(u[0] == url for u in urls):
                urls.append((url, None))
        return urls[:10]  # Máximo 10 para no saturar la UI
    def _add_recommendation_cards(self, parent_layout, links):
        """Añade botones para abrir en pestañas los enlaces de una respuesta de la IA."""
        c = self._C
        rec_frame = QFrame()
        rec_frame.setObjectName("recommendationCards")
        rec_layout = QVBoxLayout(rec_frame)
        rec_layout.setContentsMargins(8, 8, 8, 6)
        rec_layout.setSpacing(6)

        btn_style = (
            f"QPushButton {{ background: {c['accent_subtle']}; color: {c['accent']}; "
            f"border: 1px solid {c['accent']}; border-radius: 6px; padding: 5px 10px; "
            "font-size: 11px; text-align: left; }"
            f"QPushButton:hover {{ background: {c['accent']}; color: white; }}"
        )
        for url, title in links:
            label = title or re.sub(r"^https?://(www\.)?", "", url)
            if len(label) > 50:
                label = label[:47] + "..."
            btn = QPushButton(tr("Abrir: {label}", label=label))
            btn.setToolTip(url)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setStyleSheet(btn_style)
            btn.clicked.connect(lambda _=False, u=url: self._open_url_in_browser(u))
            rec_layout.addWidget(btn)

        if len(links) > 1:
            open_all_btn = QPushButton(tr("Abrir los {count} enlaces", count=len(links)))
            open_all_btn.setCursor(Qt.PointingHandCursor)
            open_all_btn.setStyleSheet(
                f"QPushButton {{ background: {c['accent']}; color: white; border: none; "
                "border-radius: 6px; padding: 6px 12px; font-size: 11px; font-weight: bold; }"
            )
            open_all_btn.clicked.connect(
                lambda _=False, us=[u for u, _t in links]: self._open_urls_in_browser(us))
            rec_layout.addWidget(open_all_btn)
        rec_frame.setStyleSheet(
            f"QFrame#recommendationCards {{ background: transparent; "
            f"border: 1px solid {c['border']}; border-radius: 8px; }}"
        )
        parent_layout.addWidget(rec_frame)
    def _open_url_in_browser(self, url, focus=True):
        """Abre una URL en una nueva pestaña del navegador."""
        position = self._result_position(url)
        if position:   # es un resultado de Scrapelio: el clic le ayuda a ordenar mejor
            report_click(self._last_query_id, position, url)
        main = self.window()
        if hasattr(main, 'tab_manager') and main.tab_manager:
            main.tab_manager.add_new_tab(url, focus=focus)
    def _open_urls_in_browser(self, urls):
        """Abre varias URLs: la primera pasa al frente, el resto en segundo plano."""
        for i, url in enumerate(urls):
            self._open_url_in_browser(url, focus=(i == 0))
    def clear_chat(self):
        """Clear chat area"""
        self._reveal = None
        self._reveal_stop_timer()
        for i in reversed(range(self.chat_messages_layout.count())):
            widget = self.chat_messages_layout.itemAt(i).widget()
            if widget:
                widget.deleteLater()
        self.chat_history = []
        self.session_messages = []
        self._stop_activity()
    def save_to_history(self, user_message, ai_response):
        """Save conversation to history"""
        conversation = {
            "timestamp": datetime.now().isoformat(),
            "user_message": user_message,
            "ai_response": ai_response
        }
        self.chat_history.append(conversation)
        self.refresh_history()
    def refresh_history(self):
        """Update history list"""
        self.history_list.clear()
        for i, conv in enumerate(self.chat_history):
            timestamp = datetime.fromisoformat(conv["timestamp"]).strftime("%Y-%m-%d %H:%M")
            item_text = f"{timestamp}: {conv['user_message'][:50]}..."
            item = QListWidgetItem(item_text)
            item.setData(Qt.UserRole, i)
            self.history_list.addItem(item)
    def load_conversation(self, item):
        """Load conversation from history"""
        index = item.data(Qt.UserRole)
        if 0 <= index < len(self.chat_history):
            conv = self.chat_history[index]
            self.clear_chat()
            self.add_message_to_chat("User", conv["user_message"], "user")
            self.add_message_to_chat("IA", conv["ai_response"], "assistant")
    def clear_history(self):
        """Clear history"""
        self.chat_history.clear()
        self.history_list.clear()
    def export_history(self):
        """Export history to file"""
        if not self.chat_history:
            QMessageBox.information(self, tr("History"), tr("No conversations to export"))
            return
        try:
            filename = f"chat_history_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
            with open(filename, 'w', encoding='utf-8') as f:
                json.dump(self.chat_history, f, indent=2, ensure_ascii=False)
            QMessageBox.information(self, tr("Export"), tr("History exported to {filename}", filename=filename))
        except Exception as e:
            QMessageBox.warning(self, tr("Error"), tr("Could not export history: {e}", e=e))
    def load_settings(self):
        """Load saved settings"""
        try:
            # Here you could load from a configuration file
            # For now, we use default values
            pass
        except Exception as e:
            print(tr("Error loading configuration: {e}", e=e))
    def save_settings(self):
        """Save settings"""
        try:
            # Here you could save to a configuration file
            pass
        except Exception as e:
            print(tr("Error saving configuration: {e}", e=e)) 
    def update_context_info(self):
        """DEPRECATED - Trigger extraction instead"""
        # Now we just trigger the extraction
        self.extract_page_content_now()
    def on_context_toggled(self, checked):
        """Callback when context is toggled"""
        if checked:
            # Show message suggesting to extract content
            if not self.context_display.toPlainText() or self.context_display.toPlainText().startswith("Page content"):
                self.add_message_to_chat("System", "Tip: Click 'Extract Page Content' to load the current page's content", "assistant")
        else:
            self.add_message_to_chat("System", "Page context disabled - AI will not receive page content", "assistant")
    def extract_page_content_now(self):
        """Extract page content and display it - SIMPLE VERSION"""
        try:
            # Show loading message
            self.context_display.setPlainText("Extracting page content...")
            self.extract_context_btn.setEnabled(False)

            # Get current tab
            main_window = self.window()
            if not hasattr(main_window, 'tab_manager'):
                self.context_display.setPlainText(tr("Error: Cannot access tab manager"))
                self.extract_context_btn.setEnabled(True)
                return
            current_tab = main_window.tab_manager.tabs.currentWidget()
            if not current_tab or not hasattr(current_tab, 'page'):
                self.context_display.setPlainText(tr("Error: No active tab"))
                self.extract_context_btn.setEnabled(True)
                return
            # Texto de la página con innerText (E-008: sin toHtml + BeautifulSoup)
            def on_html_received(extracted_text):
                try:
                    # Display in text edit
                    self.context_display.setPlainText(extracted_text)

                    # Add success message to chat
                    self.add_message_to_chat("System", f"Page content extracted: {len(extracted_text)} characters", "assistant")
                except Exception as e:
                    error_msg = tr("Error extracting content: {value}", value=str(e))
                    self.context_display.setPlainText(error_msg)
                    print(error_msg)
                    import traceback
                    traceback.print_exc()
                finally:
                    self.extract_context_btn.setEnabled(True)
            # Petición asíncrona
            if not self._extract_page_context_async(current_tab, on_html_received):
                self.context_display.setPlainText(tr("Error: Cannot read the page"))
                self.extract_context_btn.setEnabled(True)
        except Exception as e:
            error_msg = tr("Error: {value}", value=str(e))
            self.context_display.setPlainText(error_msg)
            print(error_msg)
            import traceback
            traceback.print_exc()
            self.extract_context_btn.setEnabled(True)
    # ── Extracción de contexto ligera (E-008) ─────────────────────────────────
    # document.body.innerText en el navegador en vez de toHtml + BeautifulSoup en el
    # hilo GUI. Se ejecuta en ApplicationWorld para que la página no pueda alterar
    # el resultado redefiniendo funciones de su propio mundo JS.
    _PAGE_TEXT_LIMIT = 20000
    _PAGE_TEXT_JS = ("(document.body ? document.body.innerText : '').slice(0, %d)"
                     % _PAGE_TEXT_LIMIT)
    # Segundos durante los que una extracción de la misma URL se considera reciente
    _CTX_FRESH_SECONDS = 30.0

    def _run_page_text_js(self, browser, callback) -> bool:
        """Pide el innerText de la página; callback(texto) en el hilo GUI. False si no se pudo."""
        try:
            page = browser.page() if hasattr(browser, "page") else None
            if page is None:
                return False
            from PySide6.QtWebEngineCore import QWebEngineScript
            page.runJavaScript(self._PAGE_TEXT_JS, QWebEngineScript.ApplicationWorld,
                               lambda r: callback(r if isinstance(r, str) else ""))
            return True
        except Exception as e:
            _chat_log.debug("runJavaScript innerText: %s", e)
            return False

    def _extract_page_context_async(self, browser, on_done) -> bool:
        """
        Extrae el contexto (título, URL y texto) de `browser` y llama on_done(contexto).
        Actualiza _ctx_url/_ctx_time para saber si la extracción es reciente.
        """
        try:
            url = browser.url().toString()
            title = browser.page().title() or ""
        except Exception:
            return False

        def _cb(text):
            try:
                extracted = self._format_page_text(text, url, title)
                self._ctx_url = url
                self._ctx_time = time.time()
                on_done(extracted)
            except Exception as e:
                _chat_log.debug(tr("Contexto: error en callback: %s"), e)
        return self._run_page_text_js(browser, _cb)

    def _current_context_is_fresh(self) -> bool:
        """True si context_display tiene una extracción reciente de la pestaña actual."""
        try:
            browser = self.window().tab_manager.tabs.currentWidget()
            url = browser.url().toString()
        except Exception:
            return True  # sin pestaña que leer: no hay nada que refrescar
        text = self.context_display.toPlainText() if hasattr(self, "context_display") else ""
        if not text or text.startswith(("Error", "Extracting page content")):
            return False
        return url == self._ctx_url and (time.time() - self._ctx_time) < self._CTX_FRESH_SECONDS

    @staticmethod
    def _format_page_text(text, url, title):
        """Mismo formato que _simple_extract_text, a partir de texto plano (innerText)."""
        lines = []
        for line in (text or "").split('\n'):
            line = line.strip()
            if line and len(line) > 2:  # Skip very short lines
                lines.append(line)
        clean_text = '\n'.join(lines)
        return f"""PAGE: {title}
URL: {url}

CONTENT:
{clean_text[:3000]}

{'[Content truncated - showing first 3000 characters]' if len(clean_text) > 3000 else '[End of content]'}"""

    def showEvent(self, event):
        """Al mostrar el panel se extrae el contexto de la pestaña actual si no es reciente."""
        super().showEvent(event)
        self._update_tor_context_warning()
        try:
            if self.context_checkbox.isChecked() and not self._current_context_is_fresh():
                browser = self.window().tab_manager.tabs.currentWidget()
                if browser is not None:
                    QTimer.singleShot(0, lambda b=browser: self._helio_extract_and_update(b))
        except Exception:
            pass

    def _update_tor_context_warning(self, *_):
        """Aviso discreto: con Tor activo el contexto de la página sale hacia el proveedor IA."""
        label = getattr(self, "tor_context_label", None)
        if label is None:
            return
        try:
            show = is_tor_active() and self.context_checkbox.isChecked()
        except Exception:
            show = False
        label.setVisible(bool(show))

    def _simple_extract_text(self, html, url, title):
        """Simple and effective text extraction"""
        try:
            from bs4 import BeautifulSoup

            # Parse HTML
            soup = BeautifulSoup(html, 'lxml')

            # Remove unwanted elements
            for element in soup(['script', 'style', 'nav', 'header', 'footer', 'aside', 'iframe', 'noscript', 'form']):
                element.decompose()
            # Get all text
            text = soup.get_text(separator='\n', strip=True)

            # Clean up
            lines = []
            for line in text.split('\n'):
                line = line.strip()
                if line and len(line) > 2:  # Skip very short lines
                    lines.append(line)
            clean_text = '\n'.join(lines)

            # Build context
            context = f"""PAGE: {title}
URL: {url}

CONTENT:
{clean_text[:3000]}

{'[Content truncated - showing first 3000 characters]' if len(clean_text) > 3000 else '[End of content]'}"""

            return context
        except ImportError:
            # Fallback without BeautifulSoup
            import re
            text = re.sub(r'<script[^>]*>.*?</script>', '', html, flags=re.DOTALL)
            text = re.sub(r'<style[^>]*>.*?</style>', '', html, flags=re.DOTALL)
            text = re.sub(r'<[^>]+>', '', text)
            text = re.sub(r'\s+', ' ', text).strip()

            return f"""PAGE: {title}
URL: {url}

CONTENT:
{text[:3000]}

{'[Content truncated]' if len(text) > 3000 else '[End]'}"""
        except Exception as e:
            return tr("Error extracting text: {value}", value=str(e))
    def get_current_context(self):
        """DEPRECATED - Now using context_display directly"""
        # This function is kept for compatibility but no longer used
        return self.context_display.toPlainText() if hasattr(self, 'context_display') else "" 
