# Gitpaper

Selector de fondos de pantalla para **GNOME** que lee repositorios de **GitHub**. Pegas la URL de un repositorio (o de una carpeta concreta), navegas por sus imágenes y aplicas la que quieras con un clic.

La idea es tener algo parecido al selector de fondos de Ryoku (Iris), pero funcionando de forma nativa en GNOME y con tus propios repositorios como fuentes.

## Características

- Añade repositorios de GitHub por URL, incluidas carpetas concretas:
  - `https://github.com/TU_USUARIO/TUS_FONDOS`
  - `https://github.com/TU_USUARIO/TUS_FONDOS/tree/main/Anime`
- Navegación por carpetas dentro del repositorio, con migas de pan y botón de volver.
- Cuadrícula de miniaturas con búsqueda por nombre.
- Vista previa a tamaño completo antes de aplicar.
- Aplica el fondo en GNOME en modo claro y oscuro con `gsettings`.
- Caché local de miniaturas y originales.
- Token personal opcional para subir el límite de la API de GitHub.
- Miniaturas rápidas opcionales mediante `images.weserv.nl` (se pueden desactivar en Preferencias).

## Requisitos

- GNOME 46 o superior (usa libadwaita 1.5+).
- Python 3.10+.
- PyGObject, GTK 4, libadwaita y GdkPixbuf.

En Debian/Ubuntu:

```bash
sudo apt install python3 python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 libgdk-pixbuf-2.0-0
```

En Fedora:

```bash
sudo dnf install python3 python3-gobject gtk4 libadwaita
```

En Arch:

```bash
sudo pacman -S python python-gobject gtk4 libadwaita
```

## Instalación

```bash
git clone https://github.com/elias12vr/gitpaper.git
cd gitpaper
chmod +x install.sh
./install.sh
```

El instalador copia la app a `~/.local/share/gitpaper`, crea el lanzador `~/.local/bin/gitpaper` y añade la entrada al menú de GNOME.

Después puedes abrir **Gitpaper** desde el menú de aplicaciones o ejecutar:

```bash
gitpaper
```

## Uso

1. Pulsa **+** en la barra lateral o `Ctrl+N`.
2. Pega la URL de un repositorio o de una carpeta de GitHub.
3. Elige el repositorio en la barra lateral.
4. Navega con las carpetas, busca por nombre y haz clic en una miniatura.
5. Pulsa **Aplicar fondo** en la vista previa.

Atajos:

- `Ctrl+N`: añadir repositorio.
- `Ctrl+R` o `F5`: actualizar la carpeta actual.
- `Ctrl+F`: buscar.
- `Ctrl+Enter`: aplicar el fondo seleccionado.
- `F9`: mostrar u ocultar la barra lateral.
- `Ctrl+,`: preferencias.

### Ejemplos de URLs

Gitpaper acepta el repositorio completo, una carpeta o una imagen concreta:

```text
https://github.com/TU_USUARIO/TUS_FONDOS
https://github.com/TU_USUARIO/TUS_FONDOS/tree/main/Anime
https://github.com/TU_USUARIO/TUS_FONDOS/blob/main/Anime/fondo.jpg
https://raw.githubusercontent.com/TU_USUARIO/TUS_FONDOS/main/Anime/fondo.jpg
https://api.github.com/repos/TU_USUARIO/TUS_FONDOS/contents/Anime
```

Sustituye `TU_USUARIO`, `TUS_FONDOS` y `Anime` por los datos de tu repositorio. Sirve cualquier repositorio público de GitHub que tenga imágenes, no hace falta que sea tuyo.

Gitpaper funciona con cualquier repositorio público de GitHub que tenga imágenes en `.jpg`, `.jpeg`, `.png`, `.webp`, `.gif`, `.bmp`, `.avif`, `.jxl`, `.tif` o `.tiff`.

## Cómo funciona

- La lista de archivos se obtiene con la API de contenido de GitHub:
  `https://api.github.com/repos/OWNER/REPO/contents/RUTA?ref=RAMA`.
- Si no indicas rama, se usa la rama por defecto del repositorio.
- Las miniaturas se guardan en `~/.cache/gitpaper/thumbs`.
- Los originales se descargan al ver la vista previa o al aplicar y se guardan en `~/.cache/gitpaper/walls`.
- Al aplicar, el archivo se copia a `~/.local/share/gitpaper/backgrounds` para que borrar la caché no rompa el fondo actual.
- El fondo se aplica con:
  - `org.gnome.desktop.background picture-uri`
  - `org.gnome.desktop.background picture-uri-dark`
  - `picture-options = zoom`

### Token de GitHub

Sin token, GitHub permite 60 peticiones por hora. Con un token personal se suben a 5000. El token se guarda en `~/.config/gitpaper/config.json` con permisos `600`.

No necesita permisos especiales; basta con un token clásico sin scopes o un fine-grained token de solo lectura sobre repositorios públicos.

### Miniaturas rápidas

Para no descargar imágenes de varios MB solo para mostrar una cuadrícula, Gitpaper puede pedir miniaturas de 480×300 a `images.weserv.nl`. Es un servicio público externo: ve la URL de la imagen que se está previsualizando. Puedes desactivarlo en **Preferencias → Miniaturas** para descargar siempre los originales.

## Desarrollo

```bash
python3 gitpaper.py          # ejecutar desde el código fuente
python3 -m unittest discover -s tests -v
```

Estructura:

```text
gitpaper.py        Interfaz GTK 4 / libadwaita
gitpaper_core.py   Configuración, API de GitHub y caché
tests/             Pruebas del núcleo y utilidades
assets/            Icono de la aplicación
install.sh         Instalador para el usuario actual
```

## Desinstalar

```bash
./install.sh --uninstall   # conserva configuración y fondos guardados
./install.sh --purge       # borra también configuración, caché y fondos
```

## Notas

- Solo se admiten repositorios de GitHub (`github.com`), no GitLab ni otras forjas.
- Los repositorios deben ser públicos (o accesibles con el token configurado).
- Respeta la licencia y las condiciones de cada repositorio de fondos.
- Gitpaper no es una app oficial de GitHub ni de GNOME.
