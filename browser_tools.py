#!/usr/bin/env python3
"""
Funciones del navegador para el asistente y el control por voz.

  <browser>bookmark</browser>            guarda la página actual en favoritos
  <browser>bookmarks texto</browser>     busca en favoritos (numerados)
  <browser>open bookmark 2</browser>     abre el favorito 2 de la última búsqueda (o por texto)
  <browser>login</browser>               rellena usuario y contraseña guardados (nunca los lee)
  <browser>login 2</browser>             con varias cuentas, usa la cuenta 2
  <browser>screenshot</browser>          captura de la parte visible, en Descargas
  <browser>pdf</browser>                 guarda la página como PDF en Descargas
  <browser>print</browser>               imprime en la impresora predeterminada (pide confirmación)
  <browser>fullscreen</browser>          pantalla completa sí/no
  <browser>history|downloads|passwords|bookmarks panel</browser>  abre ese panel
  <browser>private</browser>             abre una ventana privada

Nada de esto abre diálogos: todo se puede hacer solo con la voz.
"""
from __future__ import annotations

import logging
import os
import re
from datetime import datetime
from typing import List

from i18n import tr

logger = logging.getLogger(__name__)

PROMPT = """Browser functions:
- <browser>bookmark</browser> saves the current page in the bookmarks.
- <browser>bookmarks TEXT</browser> searches the bookmarks and returns them numbered; <browser>open bookmark N</browser> opens number N (or <browser>open bookmark TEXT</browser>).
- <browser>login</browser> fills in the saved username and password for the current site (you never see them); with several accounts it returns their usernames: then <browser>login N</browser>.
- <browser>screenshot</browser> saves a picture of the visible page; <browser>pdf</browser> saves the page as PDF (both in Downloads).
- <browser>print</browser> prints the page on the default printer (the user confirms first).
- <browser>fullscreen</browser> toggles full screen; <browser>private</browser> opens a private window.
- <browser>history</browser>, <browser>downloads</browser>, <browser>passwords</browser> open those panels."""

_PAGE = r"(?: (?:esta|la) (?:pagina|web))?"
DIRECT = [
    (rf"(?:guarda|anade|agrega|pon|mete)(?:me)?{_PAGE} (?:en|a) (?:(?:los|mis) )?(?:favoritos|marcadores)|"
     r"(?:marca|guarda)(?: esta pagina)? como favorit[oa]|anade(?:la)? a favoritos", "bookmark"),
    (r"(?:busca|buscame) en (?:(?:los|mis) )?(?:favoritos|marcadores) (.+)", "bookmarks {}"),
    (r"(?:abre|abreme|ve a) (?:el|mi) (?:favorito|marcador)(?: numero)? (.+)", "open bookmark {}"),
    (r"(?:inicia sesion|identificate|entra con mi cuenta|rellena (?:la contrasena|el usuario|los datos de acceso|"
     r"mis datos de acceso)|pon (?:mi|la) contrasena)", "login"),
    (r"(?:usa|entra con|elige) la cuenta(?: numero)? (\w+)", "login {}"),
    (rf"(?:haz|hazme|toma|saca|sacame)(?: una)? captura(?: de pantalla)?{_PAGE}|captura (?:la )?pantalla", "screenshot"),
    (rf"(?:guarda|exporta|descarga)(?:me)?{_PAGE} (?:en|como|a) pdf", "pdf"),
    (rf"imprime(?:me)?{_PAGE}", "print"),
    (r"(?:pon|activa)(?: la)? pantalla completa|pantalla completa|(?:quita|sal de)(?: la)? pantalla completa",
     "fullscreen"),
    (r"(?:abre|muestra|ensename)(?: el| mi)? historial", "history"),
    (r"(?:abre|muestra|ensename)(?: las| mis)? descargas", "downloads"),
    (r"(?:abre|muestra|ensename)(?: el gestor de| las| mis)? contrasenas", "passwords"),
    (r"(?:abre|muestra|ensename)(?: los| mis)? (?:favoritos|marcadores)", "bookmarks panel"),
    (r"(?:abre|nueva)(?: una)? ventana privada|modo incognito|navegacion privada", "private"),
]

_NUMBERS = {"uno": 1, "una": 1, "primera": 1, "primero": 1, "dos": 2, "segunda": 2, "segundo": 2,
            "tres": 3, "tercera": 3, "tercero": 3, "cuatro": 4, "cuarta": 4, "cuarto": 4,
            "cinco": 5, "quinta": 5, "quinto": 5}


def number(value: str) -> int:
    value = (value or "").strip().lower()
    if value.isdigit():
        return int(value)
    return _NUMBERS.get(value.replace("é", "e"), 0)


class BrowserTools:
    def __init__(self, get_main_window):
        self._get_main_window = get_main_window
        self._last_bookmarks: List[dict] = []

    @property
    def main(self):
        return self._get_main_window()

    def spec(self) -> dict:
        return {"tag": "browser", "name": tr("Navegador"), "prompt": PROMPT, "run": self.run,
                "confirm": self.confirm, "direct": DIRECT, "direct_llm": False}

    def confirm(self, arg: str):
        if (arg or "").strip().lower() == "print":
            return tr("¿Imprimo esta página en la impresora predeterminada?")
        return None

    # ── utilidades ─────────────────────────────────────────────────────────

    def _browser(self):
        tm = getattr(self.main, "tab_manager", None)
        try:
            view = tm.tabs.currentWidget() if tm is not None else None
        except Exception:
            view = None
        return view if view is not None and hasattr(view, "page") else None

    def _web_browser(self, done):
        view = self._browser()
        try:
            ok = view is not None and view.url().scheme() in ("http", "https", "file")
        except RuntimeError:
            ok = False
        if not ok:
            done(False, tr("Abre una página web en la pestaña actual."), "[Browser] The current tab is not a web page.")
            return None
        return view

    @staticmethod
    def _downloads_path(name: str, ext: str) -> str:
        try:
            from constants import is_private_mode
            private = bool(is_private_mode())
        except Exception:
            private = False
        if private:
            import tempfile
            folder = tempfile.gettempdir()
        else:
            from PySide6.QtCore import QStandardPaths
            folder = QStandardPaths.writableLocation(QStandardPaths.DownloadLocation) or os.path.expanduser("~")
        os.makedirs(folder, exist_ok=True)
        base = os.path.join(folder, f"{name}_{datetime.now():%Y%m%d_%H%M%S}")
        path, n = f"{base}.{ext}", 1
        while os.path.exists(path):
            n += 1
            path = f"{base}_{n}.{ext}"
        return path

    @staticmethod
    def _slug(view) -> str:
        try:
            host = view.url().host() or "pagina"
        except RuntimeError:
            host = "pagina"
        return re.sub(r"[^\w.-]+", "_", host)[:40]

    # ── ejecución ──────────────────────────────────────────────────────────

    def run(self, arg: str, done) -> None:
        raw = (arg or "").strip()
        verb, _, rest = raw.partition(" ")
        verb, rest = verb.lower(), rest.strip()
        handler = {
            "bookmark": self._bookmark, "bookmarks": self._bookmarks, "open": self._open,
            "login": self._login, "screenshot": self._screenshot, "pdf": self._pdf, "print": self._print,
            "fullscreen": self._fullscreen, "history": self._panel, "downloads": self._panel,
            "passwords": self._panel, "private": self._private,
        }.get(verb)
        if handler is None:
            done(False, tr("Orden del navegador no válida: {arg}", arg=raw),
                 "[Browser] Unknown <browser> command.")
            return
        if handler is self._panel:
            handler(verb, done)
        else:
            handler(rest, done)

    def _bookmark(self, _rest, done):
        view = self._web_browser(done)
        if view is None:
            return
        bm = getattr(self.main, "bookmark_manager", None)
        if bm is None:
            done(False, tr("Los favoritos no están disponibles."), "")
            return
        url = view.url().toString()
        title = (view.page().title() or url).strip()
        if any(b["url"] == url for b in bm.search_bookmarks_text(url)):
            done(True, tr("«{title}» ya está en favoritos.", title=title), "")
            return
        if not bm.add_bookmark_to_folder(url, title):
            done(False, tr("No se pudo guardar el favorito."), "")
            return
        panel = getattr(self.main, "bookmark_panel_widget", None)
        try:
            if panel is not None:
                panel.reload()
                panel.data_changed.emit()
        except Exception:
            pass
        done(True, tr("Guardado en favoritos: «{title}».", title=title), "")

    def _bookmarks(self, rest, done):
        if rest.lower() == "panel":
            toggle = getattr(self.main, "toggle_bookmark_manager", None)
            if callable(toggle):
                toggle()
                done(True, tr("Abriendo los favoritos."), "")
            else:
                done(False, tr("Los favoritos no están disponibles."), "")
            return
        bm = getattr(self.main, "bookmark_manager", None)
        if bm is None:
            done(False, tr("Los favoritos no están disponibles."), "")
            return
        found = bm.search_bookmarks_text(rest) if rest else []
        self._last_bookmarks = found[:10]
        if not found:
            done(True, tr("No hay favoritos con «{text}».", text=rest),
                 f"[Browser] No bookmarks match «{rest}».")
            return
        spoken = "; ".join(f"{i}, {b['title']}" for i, b in enumerate(self._last_bookmarks, 1))
        done(True, tr("{n} favoritos: {list}. Di «abre el favorito» y el número.", n=len(found), list=spoken),
             "[Browser] Bookmarks:\n" + "\n".join(f"{i}. {b['title']} — {b['url']}"
                                                   for i, b in enumerate(self._last_bookmarks, 1)))

    def _open(self, rest, done):
        what, _, value = rest.partition(" ")
        if what.lower() not in ("bookmark", "favorito", "marcador"):
            value = rest
        value = value.strip()
        n = number(value)
        target = None
        if n and 1 <= n <= len(self._last_bookmarks):
            target = self._last_bookmarks[n - 1]
        elif value:
            bm = getattr(self.main, "bookmark_manager", None)
            found = bm.search_bookmarks_text(value) if bm is not None else []
            if len(found) > 1:
                self._last_bookmarks = found[:10]
                spoken = "; ".join(f"{i}, {b['title']}" for i, b in enumerate(self._last_bookmarks, 1))
                done(True, tr("Hay varios: {list}. ¿Cuál abro?", list=spoken),
                     "[Browser] Several bookmarks match; ask which number.")
                return
            target = found[0] if found else None
        if target is None:
            done(False, tr("No encuentro ese favorito."), "")
            return
        tm = getattr(self.main, "tab_manager", None)
        try:
            tm.add_new_tab(target["url"], focus=True)
        except TypeError:
            tm.add_new_tab(target["url"])
        done(True, tr("Abriendo «{title}».", title=target["title"]), "")

    def _login(self, rest, done):
        view = self._web_browser(done)
        if view is None:
            return
        pm = getattr(self.main, "password_manager", None)
        if pm is None or not hasattr(pm, "_page_credentials"):
            done(False, tr("El gestor de contraseñas no está disponible."), "")
            return
        try:
            from password_manager import _is_insecure_origin, _is_private_mode
        except Exception:
            _is_insecure_origin = lambda o: o.startswith("http://")   # noqa: E731
            _is_private_mode = lambda: False                          # noqa: E731
        if _is_private_mode():
            done(False, tr("En el modo privado no se usan las contraseñas guardadas."), "")
            return
        origin = pm._browser_origin(view)
        creds = pm._page_credentials(origin) if origin else []
        if not creds:
            done(False, tr("No tengo ninguna contraseña guardada para este sitio."), "")
            return
        if _is_insecure_origin(origin):
            done(False, tr("Esta página no es segura (http): por seguridad no relleno la contraseña por voz."), "")
            return
        n = number(rest)
        if len(creds) > 1 and not n:
            names = "; ".join(f"{i}, {c['username']}" for i, c in enumerate(creds[:9], 1))
            done(True, tr("Tengo {n} cuentas para este sitio: {list}. Di «usa la cuenta» y el número.",
                          n=len(creds), list=names),
                 "[Browser] Several accounts; ask the user which number, then <browser>login N</browser>.")
            return
        if n and not 1 <= n <= len(creds):
            done(False, tr("No existe la cuenta {n}.", n=n), "")
            return
        cred = creds[(n or 1) - 1]
        pm._fill_from_key(view, origin, cred["username"])
        done(True, tr("He rellenado los datos de acceso de {user}. Di «envía el formulario» o «pulsa entrar» "
                      "para iniciar sesión.", user=cred["username"]), "")

    def _screenshot(self, _rest, done):
        view = self._browser()
        if view is None:
            done(False, tr("No hay ninguna página para capturar."), "")
            return
        path = self._downloads_path(f"captura_{self._slug(view)}", "png")
        if not view.grab().save(path, "PNG"):
            done(False, tr("No se pudo guardar la captura."), "")
            return
        done(True, tr("Captura guardada en Descargas: {name}.", name=os.path.basename(path)), "")

    def _pdf(self, _rest, done):
        view = self._web_browser(done)
        if view is None:
            return
        path = self._downloads_path(f"pagina_{self._slug(view)}", "pdf")
        page = view.page()
        state = {"called": False}

        def finished(file_path, ok):
            if state["called"] or file_path != path:
                return
            state["called"] = True
            try:
                page.pdfPrintingFinished.disconnect(finished)
            except (RuntimeError, TypeError):
                pass
            if ok:
                done(True, tr("Página guardada como PDF en Descargas: {name}.", name=os.path.basename(path)), "")
            else:
                done(False, tr("No se pudo guardar la página como PDF."), "")

        page.pdfPrintingFinished.connect(finished)
        page.printToPdf(path)

    def _print(self, _rest, done):
        view = self._web_browser(done)
        if view is None:
            return
        try:
            from PySide6.QtPrintSupport import QPrinter, QPrinterInfo
        except ImportError:
            done(False, tr("La impresión no está disponible en este equipo."), "")
            return
        info = QPrinterInfo.defaultPrinter()
        if info.isNull():
            done(False, tr("No hay ninguna impresora predeterminada. Puedo guardar la página como PDF."), "")
            return
        printer = QPrinter(info, QPrinter.HighResolution)
        self._printer = printer   # vivo hasta que termine

        def printed(ok):
            done(bool(ok), tr("Página enviada a {printer}.", printer=info.printerName()) if ok
                 else tr("No se pudo imprimir la página."), "")
        try:
            view.page().print(printer, printed)
        except TypeError:
            view.print(printer)
            printed(True)

    def _fullscreen(self, _rest, done):
        main = self.main
        toggle = getattr(main, "toggle_fullscreen", None)
        if not callable(toggle):
            done(False, tr("No se puede cambiar a pantalla completa."), "")
            return
        toggle()
        done(True, tr("Pantalla completa activada.") if main.isFullScreen()
             else tr("Pantalla completa desactivada."), "")

    def _panel(self, which, done):
        main = self.main
        method, message = {
            "history": ("toggle_history_panel", tr("Abriendo el historial.")),
            "downloads": ("toggle_download_panel", tr("Abriendo las descargas.")),
            "passwords": ("toggle_password_manager", tr("Abriendo el gestor de contraseñas.")),
        }[which]
        fn = getattr(main, method, None)
        if which == "downloads" and not hasattr(main, "download_panel"):
            fn = getattr(main, "show_downloads", None)
        if not callable(fn):
            done(False, tr("Esa función no está disponible."), "")
            return
        fn()
        done(True, message, "")

    def _private(self, _rest, done):
        fn = getattr(self.main, "open_private_window", None)
        if not callable(fn):
            done(False, tr("No se puede abrir una ventana privada."), "")
            return
        fn()
        done(True, tr("Abriendo una ventana privada."), "")
