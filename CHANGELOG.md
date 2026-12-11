# Cambios

## 3.6.5 — Katphi por voz e importación de contraseñas

### Control por voz dentro del asistente

- El micrófono está ahora en el propio chat del asistente de IA (junto al botón de
  enviar) y sus ajustes en la pestaña «Voz»; ya no hay un panel aparte.
- Manos libres: palabra de activación, grabación continua y tonos de aviso. Katphi no
  habla: reconoce lo que dices y el asistente responde por escrito en el chat.
- Correos y símbolos dictados («x arroba proton punto me» → x@proton.me).

### El asistente maneja el navegador y los plugins

- Nuevo registro de herramientas: cada plugin puede ofrecer sus órdenes al asistente
  (Translator, AdBlock, Split View, Temas, Containers, Katphi Sync, Katphi Chat, Files
  y TV, además de Scraping, SEO y Office).
- Órdenes directas sin modelo de IA para lo más habitual, y confirmación (sí/no) antes
  de acciones que salen del equipo.
- Páginas: «muestra números» y clic por número, dictado en campos, rellenar
  formularios enteros, leer la página por apartados en el chat y buscar con el buscador
  propio de la web (Amazon, Wikipedia, tiendas...).
- «Extrae todos los productos»: detecta las fichas de producto de la página y las
  guarda en Excel, CSV o JSON en Descargas en un solo paso, con fotos, títulos y precios
  completos.
- Sin modelo de IA configurado, el aviso sale en el chat en lugar de una ventana.

### Contraseñas

- Nuevo botón **Importar** en el gestor de contraseñas: importa el CSV exportado desde
  Firefox, Chrome, Edge, Safari o Bitwarden.

### Plugins incluidos

- Katphi AdBlock 1.0.1, Katphi Translator 1.0.1, Split View 2.1.2 y Temas 2.0.2:
  órdenes para el asistente.
- Control por voz 1.2.0.

## 3.6.4 — Sin franja vacía sobre las páginas

- Corregido: al navegar, cambiar el título de una pestaña o cerrarla, aparecía una franja
  vacía entre la barra de navegación y la página, que se quedaba hasta redimensionar la
  ventana. El `QTabWidget` volvía a reservar el hueco de su barra de pestañas (que vive
  en la fila superior); ahora el contenedor de páginas se reajusta cada vez que Qt lo
  recoloca.

## 3.6.3 — Plugins gratuitos sin bloqueos, traductor local y reportes estables

### Plugins gratuitos

- Corregido: desde que todos los plugins son gratuitos, AI Live IDE mostraba «Sin licencia»
  y bloqueaba el chat, los paneles de Scraping y Proxy salían deshabilitados y SEO Analyzer
  se abría en el modo limitado. El núcleo daba a los plugins gratuitos el nivel `free` sin
  funciones, y los plugins solo se activan con `premium`/`trial`. Ahora los plugins
  oficiales gratuitos tienen acceso completo; la tienda sigue mostrándolos como «Gratis».

### Katphi Translator

- Nuevo plugin gratuito **Katphi Translator** (incluido en los paquetes): traducción de
  páginas en el propio equipo, sin enviar el texto a ningún servidor, con los modelos de
  Firefox Translations (Bergamot).

### Informar de un error

- Corregido: el navegador se cerraba al terminar de enviar un informe o al cerrar el
  diálogo durante el envío (el hilo de envío se destruía en marcha).
- Corregido: el diálogo iba lento al escribir; el log se anonimizaba de nuevo con cada
  tecla. Ahora se anonimiza una vez y la vista previa se actualiza al dejar de escribir.

## 3.6.2 — Bloqueador de anuncios nuevo e interfaz en inglés

### Bloqueador de anuncios

- Nuevo plugin gratuito **Katphi AdBlock** (incluido en los paquetes), que sustituye al
  bloqueo de anuncios del núcleo:
  - Bloqueo de red con EasyList, EasyPrivacy, EasyList Spanish y uBlock filters
    (motor compatible con la sintaxis de AdBlock Plus / uBlock Origin).
  - Ocultación de elementos (reglas `##`): huecos de anuncios, banners y patrocinados.
  - Anuncios de YouTube eliminados de las respuestas del reproductor y scriptlets
    anti-antiadblock de uBlock.
  - Las listas vienen incluidas y se actualizan solas cada 4 días.
  - Sitios sin bloqueo y filtros propios desde su panel.
- El bloqueo del núcleo anterior tenía errores: los tipos `$xmlhttprequest`,
  `$stylesheet`, `$font` y `$subdocument` nunca coincidían, `domain=` se comprobaba
  contra el servidor de la petición y bloqueaba de más (p. ej. fonts.googleapis.com).
  Privacidad ofrece ahora un punto de enganche (`privacy.set_external_ad_decider`)
  para que el plugin decida.
- Corregido: la barra «no se puede reproducir el vídeo» aparecía en páginas sin
  ningún vídeo roto (p. ej. abc.es). Ahora solo sale con un vídeo grande y visible
  que se ha intentado reproducir y lleva 5 s parado, o con un error visible.

### Interfaz en inglés

- Katphi Browser está disponible en español y en inglés. El idioma se elige en
  Ajustes > General > Idioma (por defecto, el del sistema) y se aplica al reiniciar.
  La variable de entorno `KATPHI_LANG=es|en` manda sobre el ajuste.
- Nuevo módulo `i18n.py` (`tr()`) con catálogos en `locales/en.py` (español → inglés)
  y `locales/es.py` (textos que estaban en inglés → español). Los plugins registran
  su propio catálogo con `register_catalog()` y funcionan igual (en español) con
  navegadores anteriores.
- Las páginas GenTab, el reproductor de Katphi TV y el visor de Katphi Office también
  salen en el idioma elegido.
- Corregido: el diálogo «Acerca de» mostraba la versión 3.4.7.
- Corregido: los desplegables del panel de privacidad y la categoría de perfil ya no
  dependen del texto visible.

## 3.6.1 — Asistente con plugins, Containers y Katphi Sync

- El asistente de navegación (gratuito) puede usar los plugins Scraping, SEO Analyzer
  y Katphi Office desde el chat: detectar patrones y exportar datos, analizar el SEO de
  la página y crear informes (PDF, Word, HTML, Excel, Markdown, JSON o CSV), crear hojas
  de cálculo y leer documentos abiertos. Solo usa los plugins que el usuario tiene
  instalados con su licencia.
- Puntos de extensión de pestañas para plugins (`tab_manager.extensions`): perfil de
  WebEngine propio por pestaña que se conserva en la sesión, al duplicar y al reabrir,
  herencia en ventanas emergentes, filtro de navegación, menús y decoración de la
  pestaña. Los usan los nuevos plugins premium Containers y Katphi Sync.
- El gestor de plugins reconoce Containers y Katphi Sync.
- GenTab: seis formatos de plantilla distintos.

## 3.6.0-2 — Actualización legal: códecs patentados

Se aclara la postura del proyecto respecto a H.264, AAC y HEVC. Katphi Browser no
distribuye binarios con códecs patentados. La funcionalidad del navegador no cambia:
VP9, AV1, Opus y MP3 siguen funcionando igual.

- Los paquetes oficiales (Windows, .deb, AppImage) vuelven a usar el Qt WebEngine
  estándar de PySide6, sin H.264/AAC/HEVC.
- El FFmpeg que trae PySide6 para Qt Multimedia sí incluía H.264/HEVC/AAC. En Linux se
  sustituye por FFmpeg 7.1.3 sin esos códecs (`tools/build_ffmpeg_sin_patentes.sh`). En
  Windows no se empaqueta y Qt Multimedia usa Media Foundation (`QT_MEDIA_BACKEND=windows`).
- `katphi_linux.spec` y `katphi_windows.spec` detienen el build si el Qt WebEngine
  del entorno incluye esos códecs. `build_windows.bat` ya no los compila.
- `tools/build_qtwebengine_codecs.sh` y `tools/build_qtwebengine_codecs_windows.ps1`
  muestran un aviso legal y piden escribir `SI` antes de compilar o instalar. Además
  dejan un `AVISO_LEGAL_CODECS.txt` junto al Qt WebEngine que instalan.
- Nuevo `AVISO_LEGAL.md`. README e INSTALACION.md incluyen el aviso legal sobre
  códecs, y la sección de licencia aclara que la licencia MIT no cubre esos códecs.
- La barra de aviso de vídeo no reproducible explica que Katphi Browser no incluye
  H.264/AAC por motivos de licencia y ofrece abrir el vídeo fuera del navegador.
