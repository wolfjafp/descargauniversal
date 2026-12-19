<div align="center">

# JOSFER PRO

**Descarga clases grabadas de Zoom, videos de YouTube en máxima calidad, videos de X (Twitter) y casi cualquier página web — gratis, sin anuncios y sin instalar nada.**

<br />

<a href="https://github.com/wolfjafp/descargauniversal/releases/latest">
  <img src="https://img.shields.io/badge/Descargar_para_Windows-JOSFER_PRO_Portable_(.zip)-2563EB?style=for-the-badge&logo=windows&logoColor=white" alt="Descargar JOSFER PRO Portable para Windows" height="44" />
</a>

<br /><br />

<sub>100% portable para Windows 10 y 11 · No necesitas instalar Python ni ningún otro programa · Funciona incluso desde un USB</sub>

<br /><br />

<img src="docs/screenshots/01-pantalla-principal.png" alt="Pantalla principal de JOSFER PRO en modo oscuro" width="880" />

</div>

---

## Empezar en 30 segundos (sin instalaciones)

1. **Descarga el paquete completo** haciendo clic en el botón azul de arriba ([ir a la última versión en Releases](https://github.com/wolfjafp/descargauniversal/releases/latest)) y baja el archivo **`JOSFER_PRO_Portable.zip`**.
2. **Descomprime la carpeta** donde prefieras (tu Escritorio, Documentos o una memoria USB).
3. **Haz doble clic en `Iniciar.vbs`** (o en `Iniciar.bat`) y empieza a descargar.

> **¿No tienes Python instalado? No importa.** El archivo `JOSFER_PRO_Portable.zip` ya incluye todo lo necesario adentro para funcionar al instante.
>
> *(Nota: no uses el botón verde `Code → Download ZIP` de arriba si solo quieres usar el programa; ese botón descarga únicamente el código para programadores).*

---

## ¿Por qué usar JOSFER PRO?

Guardar un video o las clases grabadas de tu instituto no debería implicar páginas llenas de publicidad, instaladores pesados ni llenar tu disco `C:` de archivos basura.

- **Realmente portable:** descomprime y úsalo. No modifica Windows ni instala programas ocultos.
- **Un solo archivo limpio:** mientras descarga y une el video, audio y portada, trabaja en una carpeta temporal oculta que se borra al terminar. En tu carpeta solo queda tu `.mp4`, `.mp3` o `.txt` listo para usar.
- **Solo Texto (`.txt`) para TikTok, Instagram, YouTube y Zoom:** elige el modo **Solo Texto (.txt)** para guardar únicamente lo que se habla sin quedarte con el video ni el audio. Si la plataforma tiene subtítulos nativos los extrae al instante (0 MB extra); si no (Instagram, mayoría de TikToks), usa reconocimiento de voz local `whisper.cpp` (100% gratis y privado, instalado bajo demanda dentro de `motor/whisper/`) y elimina el audio temporal al terminar.
- **Ideal para cursos y clases de Zoom:** pega 5, 20 o 50 enlaces de una sola vez. Detecta automáticamente el código de acceso si viene pegado debajo del enlace y los guarda ordenados (`01 - Clase...`, `02 - Clase...`).
- **Privacidad real:** tus videos, tu historial y tus sesiones nunca salen de tu computadora.
- **Compártelo sin miedo:** con un clic dentro de la app (botón **↑**) generas una copia `.zip` lista para pasarle a un amigo, automáticamente limpia de tus cookies, tu historial y tus videos.

---

## Cómo usarlo en 3 pasos

### 1. Elige dónde guardar tus videos

Toca cualquier carpeta para entrar, pulsa **`+ Nueva carpeta`** para organizar por curso o tema, o elige otro disco o USB con **`Cambiar`**. Arriba a la derecha puedes alternar entre **modo oscuro** y **modo claro**.

<div align="center">
  <img src="docs/screenshots/02-carpetas-modo-claro.png" alt="Navegador de carpetas en modo claro creando una carpeta nueva" width="840" />
</div>

---

### 2. Pega tus enlaces y pulsa Descargar

Pega uno o varios enlaces (uno debajo del otro) y presiona el botón azul **Descargar**.

- Si pegas clases de **Zoom**, el programa reconoce los enlaces, aplica el código de acceso si viene debajo y los numera en orden dentro de tu carpeta.
- Mientras baja, ves en vivo qué video ya terminó (`✓`), cuál está descargando (`⚡`), la velocidad y el tiempo restante.

<div align="center">
  <img src="docs/screenshots/04-descarga-en-vivo.png" alt="Descarga en vivo de una lista de clases de Zoom" width="840" />
</div>

---

### 3. Si el video pide iniciar sesión (Zoom, ISIL, X / Twitter)

Algunas plataformas solo permiten descargar si tienes tu sesión abierta —es muy común en **clases grabadas de Zoom** de institutos o universidades, y en videos privados o con restricción de edad en **X (Twitter)**.

Para esos casos, JOSFER PRO incluye una bóveda local de cookies (nunca te pide tu contraseña):

1. Abre **Google Chrome** o **Microsoft Edge** e inicia sesión normalmente en tu cuenta (Zoom del instituto, X, etc.).
2. Instala una extensión gratuita que exporte cookies de forma local, como **Get cookies.txt LOCALLY**, y guarda tu archivo `cookies.txt` estando dentro de esa web.
3. En **JOSFER PRO**, pulsa **`Importar cookies`** abajo a la izquierda y selecciona o arrastra tu archivo `cookies.txt`.

<div align="center">
  <img src="docs/screenshots/03-importar-cookies.png" alt="Ventana para importar cookies desde archivo cookies.txt o navegador" width="840" />
</div>

Cuando el botón cambie a verde (**`Cookies activas`** o **`Cookies · Zoom`**), ya puedes pegar tus enlaces y descargar normalmente.

> **Cuida tu privacidad:** tu archivo `cookies.txt` es la llave de tu sesión. **Nunca lo subas a internet ni se lo compartas a nadie.** Cada persona debe importar sus propias cookies en su equipo.

---

## Guía rápida de botones superiores

| Botón | Para qué sirve |
| :--- | :--- |
| **Oscuro / Claro / Auto** | Cambia el aspecto entre modo oscuro, modo claro o el tema de Windows. |
| **LISTO** | Confirma que el motor de descargas está operativo. |
| **Historial** *(reloj)* | Muestra tus descargas anteriores para abrir su carpeta o volver a bajar un enlace. |
| **Acceso directo** *(estrella ★)* | Crea un icono **JOSFER PRO** en tu Escritorio para abrirlo con doble clic. |
| **Compartir copia limpia** *(flecha ↑)* | Genera `JOSFER_PRO_Portable.zip` en tu Escritorio, listo para un amigo y sin tus cookies ni videos. |
| **Actualizar motor** *(flecha circular)* | Actualiza `yt-dlp` a la última versión con un clic si YouTube u otra web cambia algo. |

---

<details>
<summary><strong>Para desarrolladores: ejecutar desde el código fuente y estructura técnica</strong></summary>

<br />

Este repositorio mantiene únicamente el código fuente limpio, sin datos personales ni binarios pesados de terceros (el paquete listo para usuarios finales se distribuye en [Releases](https://github.com/wolfjafp/descargauniversal/releases/latest)).

### Ejecutar desde el código fuente

1. Clona este repositorio en Windows.
2. **Entorno Python:**
   - Si ya tienes **Python 3.10 o superior** instalado en Windows, `Iniciar.bat` lo detecta automáticamente.
   - Si deseas armar el entorno embebido portable, descarga **Windows embeddable package (64-bit)** de Python 3.12 desde [python.org](https://www.python.org/downloads/windows/) y descomprímelo en `python_runtime/`.
3. **Motor multimedia:** coloca en la carpeta `motor/` los binarios oficiales:
   - `yt-dlp.exe` desde [yt-dlp Releases](https://github.com/yt-dlp/yt-dlp/releases)
   - `ffmpeg.exe`, `ffprobe.exe` y sus `.dll` (*gpl-shared*) desde [yt-dlp/FFmpeg-Builds](https://github.com/yt-dlp/FFmpeg-Builds/releases)
   - `qjs.exe` (QuickJS-NG Windows x64, para descifrado JS de YouTube) desde [quickjs-ng Releases](https://github.com/quickjs-ng/quickjs/releases)
4. Ejecuta `Iniciar.bat` (compatible con `python_runtime/` o Python del sistema) o `Iniciar.vbs` (arranque silencioso con `python_runtime/`).

### Estructura del proyecto

```text
DOWNLOADER/
├── Iniciar.bat             # Arranque principal (detecta Python portable o del sistema)
├── Iniciar.vbs             # Arranque silencioso sin ventana de consola
├── .gitignore              # Bloqueo estricto de cookies, bases de datos, videos y binarios
├── docs/screenshots/       # Capturas limpias de demostración
├── app/                    # Interfaz web local (HTML, CSS y módulos ES6 sin frameworks)
│   ├── index.html
│   ├── style.css
│   └── js/                 # Módulos separados (api, folder, vault, downloader, telemetry, etc.)
├── core/                   # Backend modular en Python (0 dependencias externas)
│   ├── main.py             # Servidor local, ventana Edge dedicada y apagado limpio
│   ├── server.py           # API REST en 127.0.0.1 con protección anti-CSRF y anti-LFI
│   ├── engine.py           # Orquestador multihilo yt-dlp/FFmpeg/Whisper, staging invisible y reintentos
│   ├── transcriber.py      # Limpieza VTT/SRT y transcripción local bajo demanda con whisper.cpp (0 pip)
│   ├── url_parser.py       # Limpieza de URLs, claves Zoom y numeración sin colisiones
│   ├── resolvers.py        # Detección de reproductores embebidos e iframes personalizados
│   ├── vault.py            # Bóveda de cookies con copias efímeras de solo lectura
│   ├── storage.py          # Persistencia local de ajustes e historial en SQLite
│   ├── categories.py       # Navegación multinivel y creación segura de carpetas
│   └── picker.py           # Diálogos nativos de Windows, acceso directo .lnk y exportador ZIP
└── img/                    # Icono de escritorio (.ico) y favicon (.svg)
```

*(Las carpetas locales `vault/`, `Videos Grabados/` y `_temp/` se crean automáticamente al abrir la app y están bloqueadas en `.gitignore`.)*

</details>

---

<div align="center">
  <sub>Desarrollado por <a href="https://josfer.com">josfer.com</a></sub>
</div>
