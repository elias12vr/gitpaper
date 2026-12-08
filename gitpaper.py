#!/usr/bin/env python3
"""Gitpaper: explora fondos de pantalla de repositorios de GitHub en GNOME."""

from __future__ import annotations

import os
import queue
import shutil
import sys
import threading
from pathlib import Path
from urllib.parse import quote

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    gi.require_version("GdkPixbuf", "2.0")
    gi.require_version("Pango", "1.0")

    from gi.repository import Adw, Gdk, GdkPixbuf, Gio, GLib, GObject, Gtk, Pango

    from gitpaper_core import (
        APP_ID,
        APP_NAME,
        VERSION,
        Cache,
        Config,
        GitHubClient,
        Repo,
        download_file,
        fetch_bytes,
        human_size,
        is_image,
        parse_repo_url,
    )
except (ImportError, ValueError) as exc:  # pragma: no cover - depende del sistema
    sys.stderr.write(
        "Gitpaper necesita Python 3, GTK 4 y libadwaita.\n"
        "En Debian/Ubuntu: sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1\n"
        f"Detalle: {exc}\n"
    )
    raise SystemExit(1)


CSS = """
.wall-card {
    background-color: alpha(@theme_fg_color, 0.06);
    border-radius: 12px;
    transition: background-color 120ms ease;
}
.wall-card:hover {
    background-color: alpha(@theme_fg_color, 0.11);
}
.wall-card.selected {
    box-shadow: inset 0 0 0 2px @accent_color;
}
.wall-card picture {
    border-radius: 12px 12px 0 0;
}
.wall-name {
    font-weight: 600;
}
.action-bar {
    background-color: @headerbar_bg_color;
    border-top: 1px solid alpha(@theme_fg_color, 0.12);
}
.preview-frame {
    background-color: alpha(@theme_fg_color, 0.04);
}
.sidebar-pane {
    background-color: alpha(@theme_fg_color, 0.03);
}
.folder-chip {
    border-radius: 999px;
}
"""

THUMB_WIDTH = 480
THUMB_HEIGHT = 300


class DaemonPool:
    """Pool pequeño de hilos daemon para no bloquear el cierre de la app."""

    def __init__(self, workers: int = 4, name: str = "gitpaper"):
        self.tasks: queue.Queue = queue.Queue()
        self.closed = False
        self.threads: list[threading.Thread] = []
        for index in range(workers):
            thread = threading.Thread(
                target=self._worker,
                name=f"{name}-{index}",
                daemon=True,
            )
            thread.start()
            self.threads.append(thread)

    def _worker(self) -> None:
        while True:
            task = self.tasks.get()
            if task is None:
                return
            function, args = task
            try:
                function(*args)
            except Exception:
                # Cada tarea ya entrega sus errores a la interfaz.
                pass

    def submit(self, function, *args) -> None:
        if not self.closed:
            self.tasks.put((function, args))

    def shutdown(self, wait: bool = False, cancel_futures: bool = True) -> None:
        if self.closed:
            return
        self.closed = True
        if cancel_futures:
            while True:
                try:
                    self.tasks.get_nowait()
                except queue.Empty:
                    break
        for _ in self.threads:
            self.tasks.put(None)
        if wait:
            for thread in self.threads:
                thread.join(timeout=0.2)


def make_thumbnail(data: bytes) -> GdkPixbuf.Pixbuf:
    """Crea una miniatura recortada al centro a partir de los bytes de una imagen."""

    loader = GdkPixbuf.PixbufLoader()
    loader.write(data)
    loader.close()
    pixbuf = loader.get_pixbuf()
    if pixbuf is None:
        raise ValueError("La imagen no se pudo decodificar.")

    width = pixbuf.get_width()
    height = pixbuf.get_height()
    if width <= 0 or height <= 0:
        raise ValueError("La imagen no tiene un tamaño válido.")

    scale = max(THUMB_WIDTH / width, THUMB_HEIGHT / height)
    new_width = max(1, round(width * scale))
    new_height = max(1, round(height * scale))
    scaled = pixbuf.scale_simple(new_width, new_height, GdkPixbuf.InterpType.BILINEAR)
    if scaled is None:
        raise ValueError("No se pudo escalar la imagen.")

    x = max(0, (new_width - THUMB_WIDTH) // 2)
    y = max(0, (new_height - THUMB_HEIGHT) // 2)
    crop_width = min(THUMB_WIDTH, new_width)
    crop_height = min(THUMB_HEIGHT, new_height)
    if x == 0 and y == 0 and crop_width == new_width and crop_height == new_height:
        return scaled
    return scaled.new_subpixbuf(x, y, crop_width, crop_height)


def join_path(base: str, name: str) -> str:
    base = base.strip("/")
    name = name.strip("/")
    if not base:
        return name
    if not name:
        return base
    return f"{base}/{name}"


def parent_path(path: str, root: str) -> str | None:
    """Devuelve la carpeta padre sin salir de la carpeta raíz del repositorio."""

    path = path.strip("/")
    root = root.strip("/")
    if not path or path == root:
        return None
    parent = path.rsplit("/", 1)[0] if "/" in path else ""
    if root and parent != root and not parent.startswith(root + "/"):
        return None
    return parent


class Wallpaper(GObject.Object):
    __gtype_name__ = "GitpaperWallpaper"

    __gsignals__ = {
        "thumb-ready": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "thumb-failed": (GObject.SignalFlags.RUN_FIRST, None, ()),
    }

    def __init__(self, name: str, url: str, size: int = 0, remote_path: str = ""):
        super().__init__()
        self.name = name
        self.url = url
        self.size = size
        self.remote_path = remote_path
        self.thumb: GdkPixbuf.Pixbuf | None = None
        self.failed = False


class ThumbnailLoader:
    """Descarga y recorta miniaturas en segundo plano, con caché en disco."""

    def __init__(
        self,
        cache: Cache,
        fast: bool = True,
        token: str = "",
        workers: int = 6,
    ):
        self.cache = cache
        self.fast = fast
        self.token = token
        self.pool = DaemonPool(workers=workers, name="gitpaper-thumb")
        self.pending: set[str] = set()
        self.generation = 0

    def reset(self) -> None:
        self.generation += 1
        self.pending.clear()

    @staticmethod
    def _proxy_url(url: str) -> str:
        stripped = url.split("://", 1)[-1]
        return (
            "https://images.weserv.nl/?url="
            + quote(stripped, safe="")
            + "&w=480&h=300&fit=cover&output=webp"
        )

    def request(self, wallpaper: Wallpaper) -> None:
        if wallpaper.thumb is not None or wallpaper.failed:
            return
        if wallpaper.url in self.pending:
            return
        self.pending.add(wallpaper.url)
        generation = self.generation
        self.pool.submit(self._load, wallpaper, generation)

    def _load(self, wallpaper: Wallpaper, generation: int) -> None:
        pixbuf: GdkPixbuf.Pixbuf | None = None
        try:
            thumb_path = self.cache.thumb_path(wallpaper.url)
            if thumb_path.is_file():
                pixbuf = GdkPixbuf.Pixbuf.new_from_file(str(thumb_path))
            else:
                if self.fast:
                    try:
                        pixbuf = make_thumbnail(
                            fetch_bytes(self._proxy_url(wallpaper.url), timeout=12)
                        )
                    except Exception:
                        pixbuf = None
                if pixbuf is None:
                    pixbuf = make_thumbnail(
                        fetch_bytes(wallpaper.url, token=self.token)
                    )
                temp = thumb_path.with_name(thumb_path.name + ".part")
                pixbuf.savev(str(temp), "png", [], [])
                os.replace(temp, thumb_path)
        except Exception:
            pixbuf = None
        GLib.idle_add(self._finish, wallpaper, pixbuf, generation)

    def _finish(
        self,
        wallpaper: Wallpaper,
        pixbuf: GdkPixbuf.Pixbuf | None,
        generation: int,
    ) -> bool:
        if generation != self.generation:
            return False
        self.pending.discard(wallpaper.url)
        if pixbuf is not None:
            wallpaper.thumb = pixbuf
            wallpaper.emit("thumb-ready")
        else:
            wallpaper.failed = True
            wallpaper.emit("thumb-failed")
        return False


def set_gnome_wallpaper(path: Path) -> None:
    """Aplica el fondo en GNOME, tanto en modo claro como oscuro."""

    try:
        settings = Gio.Settings.new("org.gnome.desktop.background")
    except GLib.Error as exc:
        raise RuntimeError(
            "No se encontró el esquema org.gnome.desktop.background. "
            "¿Estás usando GNOME?"
        ) from exc

    uri = Gio.File.new_for_path(str(path)).get_uri()
    schema = settings.props.settings_schema

    if not settings.set_string("picture-uri", uri):
        raise RuntimeError("GNOME rechazó el nuevo fondo de pantalla.")
    if schema.has_key("picture-uri-dark"):
        settings.set_string("picture-uri-dark", uri)
    if schema.has_key("picture-options"):
        settings.set_string("picture-options", "zoom")
    Gio.Settings.sync()


class GitpaperWindow(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application, config: Config, cache: Cache):
        super().__init__(application=app, title=APP_NAME)
        self.set_icon_name(APP_ID)
        self.set_default_size(*config.window_size)

        self.config = config
        self.cache = cache
        self.client = GitHubClient(config.token)
        self.thumb_loader = ThumbnailLoader(
            cache, fast=config.fast_thumbnails, token=config.token
        )
        self.io_pool = DaemonPool(workers=4, name="gitpaper-io")

        self.current_repo: Repo | None = None
        self.current_path = ""
        self._images: list[Wallpaper] = []
        self._load_generation = 0
        self._sidebar_guard = False
        self._applying = False
        self._history: list[tuple[Repo, str]] = []
        self._history_index = -1

        self._build_actions()
        self._build_ui()
        self._refresh_sidebar()
        self._restore_last_repo()

    # ------------------------------------------------------------------ UI

    def _build_actions(self) -> None:
        actions = [
            ("add-repo", self._show_add_dialog, ["<Control>n"]),
            ("back", lambda *_: self._go_back(), ["<Alt>Left"]),
            ("forward", lambda *_: self._go_forward(), ["<Alt>Right"]),
            ("refresh", lambda *_: self._refresh(), ["<Control>r", "F5"]),
            ("preferences", self._show_preferences, ["<Control>comma"]),
            ("about", self._show_about, []),
            ("quit", lambda *_: self.get_application().quit(), ["<Control>q"]),
            ("focus-search", lambda *_: self.search.grab_focus(), ["<Control>f"]),
            ("toggle-sidebar", self._toggle_sidebar, ["F9"]),
            ("apply-selected", self._apply_selected, ["<Control>Return"]),
        ]
        app = self.get_application()
        for name, callback, accels in actions:
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", callback)
            self.add_action(action)
            if accels:
                app.set_accels_for_action(f"win.{name}", accels)

    def _build_ui(self) -> None:
        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()

        self.sidebar_button = Gtk.ToggleButton(icon_name="sidebar-show-symbolic")
        self.sidebar_button.set_tooltip_text("Mostrar u ocultar repositorios (F9)")
        header.pack_start(self.sidebar_button)

        self.search = Gtk.SearchEntry()
        self.search.set_placeholder_text("Buscar fondos…")
        self.search.set_size_request(300, -1)
        self.search.connect("search-changed", self._on_search_changed)
        header.set_title_widget(self.search)

        self.spinner = Gtk.Spinner()
        self.spinner.set_visible(False)
        self.spinner.set_tooltip_text("Cargando…")
        header.pack_end(self.spinner)

        refresh_button = Gtk.Button(icon_name="view-refresh-symbolic")
        refresh_button.set_tooltip_text("Actualizar (Ctrl+R)")
        refresh_button.connect("clicked", lambda *_: self._refresh())
        header.pack_end(refresh_button)

        menu = Gio.Menu()
        menu.append("Añadir repositorio", "win.add-repo")
        menu.append("Actualizar", "win.refresh")
        menu.append("Preferencias", "win.preferences")
        menu.append("Acerca de Gitpaper", "win.about")
        menu.append("Salir", "win.quit")
        menu_button = Gtk.MenuButton(icon_name="open-menu-symbolic")
        menu_button.set_menu_model(menu)
        menu_button.set_tooltip_text("Menú principal")
        header.pack_end(menu_button)

        toolbar.add_top_bar(header)

        self.toast_overlay = Adw.ToastOverlay()

        self.split = Adw.OverlaySplitView()
        self.split.set_sidebar(self._build_sidebar())
        self.split.set_content(self._build_content())
        self.split.set_show_sidebar(True)
        self.split.set_min_sidebar_width(240)
        self.split.set_max_sidebar_width(340)
        self.split.set_sidebar_width_fraction(0.26)
        self.split.bind_property(
            "show-sidebar",
            self.sidebar_button,
            "active",
            GObject.BindingFlags.BIDIRECTIONAL | GObject.BindingFlags.SYNC_CREATE,
        )

        self.toast_overlay.set_child(self.split)
        toolbar.set_content(self.toast_overlay)
        self.set_content(toolbar)

        provider = Gtk.CssProvider()
        provider.load_from_data(CSS.encode("utf-8"))
        display = Gdk.Display.get_default()
        if display is not None:
            Gtk.StyleContext.add_provider_for_display(
                display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
            )

        self.connect("close-request", self._on_close)

    def _build_sidebar(self) -> Gtk.Widget:
        pane = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        pane.add_css_class("sidebar-pane")

        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        top.set_margin_top(12)
        top.set_margin_bottom(6)
        top.set_margin_start(14)
        top.set_margin_end(10)
        title = Gtk.Label(label="Repositorios", xalign=0)
        title.add_css_class("title-4")
        title.set_hexpand(True)
        add_button = Gtk.Button(icon_name="list-add-symbolic")
        add_button.add_css_class("flat")
        add_button.set_tooltip_text("Añadir repositorio (Ctrl+N)")
        add_button.connect("clicked", lambda *_: self._show_add_dialog())
        top.append(title)
        top.append(add_button)
        pane.append(top)

        self.repo_list = Gtk.ListBox()
        self.repo_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self.repo_list.add_css_class("navigation-sidebar")
        self.repo_list.connect("row-activated", self._on_repo_activated)

        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_vexpand(True)
        scroller.set_child(self.repo_list)
        pane.append(scroller)

        hint = Gtk.Label(
            label="Pega una URL de GitHub y elige los fondos que quieras.",
            xalign=0,
            wrap=True,
        )
        hint.add_css_class("caption")
        hint.add_css_class("dim-label")
        hint.set_margin_top(8)
        hint.set_margin_bottom(12)
        hint.set_margin_start(14)
        hint.set_margin_end(14)
        pane.append(hint)
        return pane

    def _build_content(self) -> Gtk.Widget:
        self.content_stack = Gtk.Stack()
        self.content_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self.content_stack.set_vexpand(True)

        self.content_stack.add_named(self._build_empty_page(), "empty")
        self.content_stack.add_named(self._build_loading_page(), "loading")
        self.content_stack.add_named(self._build_error_page(), "error")
        self.content_stack.add_named(self._build_none_page(), "none")
        self.content_stack.add_named(self._build_grid_page(), "content")
        self.content_stack.set_visible_child_name("empty")
        return self.content_stack

    def _build_empty_page(self) -> Gtk.Widget:
        page = Adw.StatusPage()
        page.set_icon_name("folder-remote-symbolic")
        page.set_title("Tus fondos, desde GitHub")
        page.set_description(
            "Añade un repositorio y explora sus imágenes. "
            "También puedes pegar la URL de una carpeta concreta."
        )
        button = Gtk.Button(label="Añadir repositorio")
        button.add_css_class("suggested-action")
        button.add_css_class("pill")
        button.set_halign(Gtk.Align.CENTER)
        button.connect("clicked", lambda *_: self._show_add_dialog())
        page.set_child(button)
        return page

    def _build_loading_page(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        box.set_valign(Gtk.Align.CENTER)
        box.set_halign(Gtk.Align.CENTER)
        spinner = Adw.Spinner()
        spinner.set_size_request(36, 36)
        label = Gtk.Label(label="Leyendo el repositorio…")
        label.add_css_class("dim-label")
        box.append(spinner)
        box.append(label)
        return box

    def _build_error_page(self) -> Gtk.Widget:
        self.error_page = Adw.StatusPage()
        self.error_page.set_icon_name("dialog-warning-symbolic")
        self.error_page.set_title("No se pudo cargar")
        retry = Gtk.Button(label="Reintentar")
        retry.add_css_class("pill")
        retry.set_halign(Gtk.Align.CENTER)
        retry.connect("clicked", lambda *_: self._refresh())
        self.error_page.set_child(retry)
        return self.error_page

    def _build_none_page(self) -> Gtk.Widget:
        self.none_page = Adw.StatusPage()
        self.none_page.set_icon_name("folder-open-symbolic")
        self.none_page.set_title("Esta carpeta no tiene imágenes")
        self.none_page.set_description("Prueba con otra carpeta o vuelve atrás.")
        self.none_back_button = Gtk.Button(label="Volver atrás")
        self.none_back_button.add_css_class("pill")
        self.none_back_button.set_halign(Gtk.Align.CENTER)
        self.none_back_button.connect("clicked", lambda *_: self._go_back())
        self.none_page.set_child(self.none_back_button)
        return self.none_page

    def _build_grid_page(self) -> Gtk.Widget:
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)

        pathbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        pathbar.set_margin_top(10)
        pathbar.set_margin_bottom(6)
        pathbar.set_margin_start(12)
        pathbar.set_margin_end(16)
        self.back_button = Gtk.Button(icon_name="go-previous-symbolic")
        self.back_button.add_css_class("flat")
        self.back_button.set_tooltip_text("Atrás (Alt+←)")
        self.back_button.connect("clicked", lambda *_: self._go_back())
        self.forward_button = Gtk.Button(icon_name="go-next-symbolic")
        self.forward_button.add_css_class("flat")
        self.forward_button.set_tooltip_text("Adelante (Alt+→)")
        self.forward_button.connect("clicked", lambda *_: self._go_forward())
        self.path_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        self.path_box.set_valign(Gtk.Align.CENTER)
        self.path_scroller = Gtk.ScrolledWindow()
        self.path_scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        self.path_scroller.set_propagate_natural_height(True)
        self.path_scroller.set_hexpand(True)
        self.path_scroller.set_child(self.path_box)
        self.count_label = Gtk.Label()
        self.count_label.add_css_class("caption")
        self.count_label.add_css_class("dim-label")
        pathbar.append(self.back_button)
        pathbar.append(self.forward_button)
        pathbar.append(self.path_scroller)
        pathbar.append(self.count_label)
        page.append(pathbar)

        self.folders_scroller = Gtk.ScrolledWindow()
        self.folders_scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        self.folders_scroller.set_propagate_natural_height(True)
        self.folders_scroller.set_margin_bottom(4)
        self.folders_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.folders_box.set_margin_start(12)
        self.folders_box.set_margin_end(16)
        self.folders_scroller.set_child(self.folders_box)
        self.folders_scroller.set_visible(False)
        page.append(self.folders_scroller)

        self.store = Gio.ListStore.new(Wallpaper)
        self.filter = Gtk.CustomFilter.new(self._match_wallpaper)
        self.filter_model = Gtk.FilterListModel.new(self.store, self.filter)
        self.selection = Gtk.SingleSelection.new(self.filter_model)
        self.selection.set_autoselect(False)
        self.selection.set_can_unselect(True)
        self.selection.connect("notify::selected", self._on_selection_changed)

        factory = Gtk.SignalListItemFactory()
        factory.connect("setup", self._setup_card)
        factory.connect("bind", self._bind_card)
        factory.connect("unbind", self._unbind_card)

        self.grid = Gtk.GridView()
        self.grid.set_model(self.selection)
        self.grid.set_factory(factory)
        self.grid.set_min_columns(2)
        self.grid.set_max_columns(5)
        self.grid.set_single_click_activate(True)
        self.grid.set_vexpand(True)
        self.grid.connect("activate", self._on_grid_activate)

        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_vexpand(True)
        scroller.set_child(self.grid)
        page.append(scroller)

        self.bottom_revealer = Gtk.Revealer()
        self.bottom_revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_UP)
        self.bottom_revealer.set_reveal_child(False)

        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        bar.add_css_class("action-bar")
        bar.set_margin_top(10)
        bar.set_margin_bottom(10)
        bar.set_margin_start(14)
        bar.set_margin_end(14)

        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        info.set_hexpand(True)
        self.selected_name = Gtk.Label(xalign=0)
        self.selected_name.set_ellipsize(Pango.EllipsizeMode.END)
        self.selected_name.add_css_class("wall-name")
        self.selected_meta = Gtk.Label(xalign=0)
        self.selected_meta.add_css_class("caption")
        self.selected_meta.add_css_class("dim-label")
        info.append(self.selected_name)
        info.append(self.selected_meta)

        preview_button = Gtk.Button(label="Vista previa")
        preview_button.connect("clicked", lambda *_: self._preview_selected())
        self.bottom_apply_button = Gtk.Button(label="Aplicar fondo")
        self.bottom_apply_button.add_css_class("suggested-action")
        self.bottom_apply_button.connect("clicked", lambda *_: self._apply_selected())

        bar.append(info)
        bar.append(preview_button)
        bar.append(self.bottom_apply_button)
        self.bottom_revealer.set_child(bar)
        page.append(self.bottom_revealer)
        return page

    # ------------------------------------------------------------- sidebar

    def _refresh_sidebar(self) -> None:
        self._sidebar_guard = True
        self.repo_list.remove_all()
        for repo in self.config.repos:
            self.repo_list.append(self._build_repo_row(repo))
        self._sidebar_guard = False

    def _build_repo_row(self, repo: Repo) -> Gtk.ListBoxRow:
        row = Gtk.ListBoxRow()
        row.repo = repo

        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        box.set_margin_top(8)
        box.set_margin_bottom(8)
        box.set_margin_start(10)
        box.set_margin_end(8)

        icon = Gtk.Image.new_from_icon_name("folder-remote-symbolic")
        icon.set_valign(Gtk.Align.CENTER)

        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        text.set_hexpand(True)
        title = Gtk.Label(label=repo.display_name, xalign=0)
        title.set_ellipsize(Pango.EllipsizeMode.END)
        subtitle = Gtk.Label(label=repo.location, xalign=0)
        subtitle.set_ellipsize(Pango.EllipsizeMode.END)
        subtitle.add_css_class("caption")
        subtitle.add_css_class("dim-label")
        text.append(title)
        text.append(subtitle)

        remove = Gtk.Button(icon_name="user-trash-symbolic")
        remove.add_css_class("flat")
        remove.set_valign(Gtk.Align.CENTER)
        remove.set_tooltip_text("Quitar repositorio")
        remove.connect("clicked", lambda *_: self._confirm_remove_repo(repo))

        box.append(icon)
        box.append(text)
        box.append(remove)
        row.set_child(box)
        return row

    def _select_sidebar(self, key: str) -> None:
        self._sidebar_guard = True
        index = 0
        row = self.repo_list.get_row_at_index(index)
        while row is not None:
            if getattr(row, "repo", None) is not None and row.repo.key == key:
                self.repo_list.select_row(row)
                break
            index += 1
            row = self.repo_list.get_row_at_index(index)
        self._sidebar_guard = False

    def _on_repo_activated(self, _listbox: Gtk.ListBox, row: Gtk.ListBoxRow) -> None:
        if self._sidebar_guard:
            return
        repo = getattr(row, "repo", None)
        if isinstance(repo, Repo):
            self._load_repo(repo)

    def _restore_last_repo(self) -> None:
        repos = self.config.repos
        if not repos:
            self._show_page("empty")
            return
        repo = self.config.find_repo(self.config.last_repo)
        if repo is None:
            repo = repos[0]
        self._load_repo(repo)

    def _confirm_remove_repo(self, repo: Repo) -> None:
        alert = Adw.AlertDialog(
            heading="¿Quitar repositorio?",
            body=f"«{repo.display_name}» se quitará de la lista. "
            "Los fondos que ya hayas aplicado no se tocan.",
        )
        alert.add_response("cancel", "Cancelar")
        alert.add_response("remove", "Quitar")
        alert.set_response_appearance("remove", Adw.ResponseAppearance.DESTRUCTIVE)
        alert.set_default_response("cancel")
        alert.set_close_response("cancel")

        def on_response(_dialog: Adw.AlertDialog, response: str) -> None:
            if response != "remove":
                return
            was_current = self.current_repo is not None and self.current_repo.key == repo.key
            self.config.remove_repo(repo)
            self._forget_repo_history(repo)
            self._refresh_sidebar()
            self._toast("Repositorio eliminado")
            if not was_current and self.current_repo is not None:
                self._select_sidebar(self.current_repo.key)
            if was_current:
                self._load_generation += 1
                self.thumb_loader.reset()
                self._set_busy(False)
                self.current_repo = None
                self.current_path = ""
                self._images = []
                self.store.remove_all()
                self._set_folders([])
                self.bottom_revealer.set_reveal_child(False)
                repos = self.config.repos
                if repos:
                    self._load_repo(repos[0])
                else:
                    self._show_page("empty")

        alert.connect("response", on_response)
        alert.present(self)

    # ------------------------------------------------------------ repo load

    def _load_repo(
        self,
        repo: Repo,
        path: str | None = None,
        remember: bool = True,
        record: bool = True,
    ) -> None:
        self.current_repo = repo
        self.current_path = repo.path if path is None else path.strip("/")
        if record:
            self._record_history(repo, self.current_path)
        if remember:
            self.config.last_repo = repo.key

        self._load_generation += 1
        generation = self._load_generation
        self.thumb_loader.reset()
        self.search.set_text("")
        self.store.remove_all()
        self._images = []
        self._set_folders([])
        self.bottom_revealer.set_reveal_child(False)
        self._select_sidebar(repo.key)
        self._update_pathbar()
        self._show_page("loading")
        self._set_busy(True)

        path_to_load = self.current_path
        root_path = repo.path

        def work() -> tuple[str, object]:
            branch = repo.branch
            if not branch:
                info = self.client.repo_info(repo.owner, repo.name)
                branch = str(info.get("default_branch") or "main")
            entries = self.client.contents(repo.owner, repo.name, path_to_load, branch)
            return branch, entries

        def done(result: object, error: Exception | None) -> None:
            self._set_busy(False)
            if generation != self._load_generation:
                return
            if error is not None:
                self._show_error(str(error))
                return
            branch, entries = result  # type: ignore[misc]
            if branch != repo.branch:
                old_key = repo.key
                repo.branch = branch
                self.config.update_repo(old_key, repo)
                self._refresh_sidebar()
                self._select_sidebar(repo.key)
            self._populate(entries, repo, root_path)

        self._run_async(work, done)

    def _populate(self, entries: object, repo: Repo, root_path: str) -> None:
        if isinstance(entries, dict):
            entries = [entries]
        if not isinstance(entries, list):
            self._show_error("GitHub devolvió una respuesta inesperada.")
            return

        folders = [
            entry
            for entry in entries
            if isinstance(entry, dict) and entry.get("type") == "dir"
        ]
        files = [
            entry
            for entry in entries
            if isinstance(entry, dict)
            and entry.get("type") == "file"
            and is_image(str(entry.get("name", "")))
            and entry.get("download_url")
        ]
        folders.sort(key=lambda entry: str(entry.get("name", "")).casefold())
        files.sort(key=lambda entry: str(entry.get("name", "")).casefold())

        self._images = []
        for entry in files:
            wallpaper = Wallpaper(
                name=str(entry.get("name", "imagen")),
                url=str(entry.get("download_url")),
                size=int(entry.get("size") or 0),
                remote_path=str(entry.get("path") or join_path(self.current_path, str(entry.get("name", "")))),
            )
            self._images.append(wallpaper)
            self.store.append(wallpaper)

        self._set_folders(folders)
        self._update_pathbar(len(files), len(folders))

        if files:
            self._show_page("content")
        elif folders:
            self._show_page("content")
        else:
            self.none_page.set_description(
                "Esta carpeta no contiene imágenes compatibles."
                if self.current_path
                else "Este repositorio no contiene imágenes compatibles."
            )
            parent = parent_path(self.current_path, "")
            self.none_back_button.set_visible(parent is not None)
            self._show_page("none")

        self._select_sidebar(repo.key)

    def _set_folders(self, folders: list[dict]) -> None:
        child = self.folders_box.get_first_child()
        while child is not None:
            next_child = child.get_next_sibling()
            self.folders_box.remove(child)
            child = next_child

        for entry in folders:
            name = str(entry.get("name", ""))
            remote = str(entry.get("path") or join_path(self.current_path, name))
            button = Gtk.Button()
            button.add_css_class("folder-chip")
            content = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            content.set_margin_top(3)
            content.set_margin_bottom(3)
            content.append(Gtk.Image.new_from_icon_name("folder-symbolic"))
            label = Gtk.Label(label=name)
            label.set_ellipsize(Pango.EllipsizeMode.END)
            label.set_max_width_chars(28)
            content.append(label)
            button.set_child(content)
            button.set_tooltip_text(remote)
            button.connect(
                "clicked",
                lambda _button, target=remote: self._open_folder(target),
            )
            self.folders_box.append(button)

        self.folders_scroller.set_visible(bool(folders))

    def _clear_path_box(self) -> None:
        child = self.path_box.get_first_child()
        while child is not None:
            next_child = child.get_next_sibling()
            self.path_box.remove(child)
            child = next_child

    def _add_path_crumb(self, label: str, target: str | None, current: bool) -> None:
        if self.path_box.get_first_child() is not None:
            separator = Gtk.Label(label="›")
            separator.add_css_class("dim-label")
            self.path_box.append(separator)

        if current or target is None:
            text = Gtk.Label(label=label, xalign=0)
            text.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
            text.set_max_width_chars(30)
            text.add_css_class("wall-name")
            self.path_box.append(text)
            return

        button = Gtk.Button()
        button.add_css_class("flat")
        text = Gtk.Label(label=label, xalign=0)
        text.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        text.set_max_width_chars(30)
        button.set_child(text)
        button.set_tooltip_text(target)
        button.connect(
            "clicked",
            lambda _button, path=target: self._open_folder(path),
        )
        self.path_box.append(button)

    def _scroll_path_to_end(self) -> bool:
        adjustment = self.path_scroller.get_hadjustment()
        if adjustment is not None:
            adjustment.set_value(
                max(adjustment.get_lower(), adjustment.get_upper() - adjustment.get_page_size())
            )
        return False

    def _update_pathbar(self, images: int | None = None, folders: int | None = None) -> None:
        repo = self.current_repo
        if repo is None:
            self.count_label.set_text("")
            self.back_button.set_sensitive(False)
            self.forward_button.set_sensitive(False)
            return

        self._clear_path_box()
        parts = [part for part in self.current_path.split("/") if part]
        self._add_path_crumb(repo.display_name, repo.path, not parts)
        accumulated: list[str] = []
        for index, part in enumerate(parts):
            accumulated.append(part)
            target = "/".join(accumulated)
            self._add_path_crumb(part, target, index == len(parts) - 1)
        self.path_scroller.set_tooltip_text(
            repo.display_name + ("  ›  " + "  ›  ".join(parts) if parts else "")
        )

        self.back_button.set_sensitive(self._can_go_back())
        self.forward_button.set_sensitive(self._can_go_forward())
        if images is not None:
            pieces = [f"{images} fondo" if images == 1 else f"{images} fondos"]
            if folders:
                pieces.append(f"{folders} carpeta" if folders == 1 else f"{folders} carpetas")
            self.count_label.set_text(" · ".join(pieces))

    def _update_count(self) -> None:
        total = len(self._images)
        if not total:
            self.count_label.set_text("")
            return
        query = self.search.get_text().strip()
        if query:
            visible = sum(1 for wallpaper in self._images if self._match_wallpaper(wallpaper))
            self.count_label.set_text(f"{visible} de {total}")
        else:
            self.count_label.set_text(f"{total} fondo" if total == 1 else f"{total} fondos")

    def _open_folder(self, path: str) -> None:
        repo = self.current_repo
        if repo is not None:
            self._load_repo(repo, path, remember=False)

    def _go_up(self) -> None:
        repo = self.current_repo
        if repo is None:
            return
        parent = parent_path(self.current_path, "")
        if parent is not None:
            self._load_repo(repo, parent, remember=False)

    def _refresh(self) -> None:
        repo = self.current_repo
        if repo is None:
            self._restore_last_repo()
            return
        self._load_repo(repo, self.current_path, remember=False, record=False)

    # ----------------------------------------------------------- navegación

    def _record_history(self, repo: Repo, path: str) -> None:
        path = path.strip("/")
        if 0 <= self._history_index < len(self._history):
            current_repo, current_path = self._history[self._history_index]
            if current_repo is repo and current_path == path:
                return
        del self._history[self._history_index + 1 :]
        self._history.append((repo, path))
        self._history_index = len(self._history) - 1

    def _forget_repo_history(self, repo: Repo) -> None:
        kept: list[tuple[Repo, str]] = []
        new_index = -1
        for index, entry in enumerate(self._history):
            if entry[0] is repo:
                continue
            kept.append(entry)
            if index <= self._history_index:
                new_index = len(kept) - 1
        self._history = kept
        self._history_index = new_index
        self._update_pathbar()

    def _history_entry(self, index: int) -> tuple[Repo, str] | None:
        if not 0 <= index < len(self._history):
            return None
        repo, path = self._history[index]
        if self.config.find_repo(repo.key) is None:
            return None
        return repo, path

    def _can_go_back(self) -> bool:
        if self._history_index > 0:
            return True
        return (
            self.current_repo is not None
            and parent_path(self.current_path, "") is not None
        )

    def _can_go_forward(self) -> bool:
        return self._history_index + 1 < len(self._history)

    def _go_back(self) -> None:
        if self._history_index > 0:
            self._history_index -= 1
            entry = self._history_entry(self._history_index)
            if entry is None:
                self._go_back()
                return
            repo, path = entry
            self._load_repo(repo, path, remember=False, record=False)
            return
        self._go_up()

    def _go_forward(self) -> None:
        if self._history_index + 1 >= len(self._history):
            return
        self._history_index += 1
        entry = self._history_entry(self._history_index)
        if entry is None:
            self._go_forward()
            return
        repo, path = entry
        self._load_repo(repo, path, remember=False, record=False)

    # ----------------------------------------------------------- thumbnails

    def _setup_card(self, _factory: Gtk.SignalListItemFactory, item: Gtk.ListItem) -> None:
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        card.add_css_class("wall-card")
        card.set_margin_top(6)
        card.set_margin_bottom(6)
        card.set_margin_start(6)
        card.set_margin_end(6)
        card.set_size_request(-1, 208)

        overlay = Gtk.Overlay()
        overlay.set_vexpand(True)
        picture = Gtk.Picture()
        picture.set_content_fit(Gtk.ContentFit.COVER)
        picture.set_can_shrink(True)
        picture.set_size_request(-1, 150)
        overlay.set_child(picture)

        placeholder = Gtk.Image.new_from_icon_name("image-x-generic-symbolic")
        placeholder.set_pixel_size(32)
        placeholder.add_css_class("dim-label")
        placeholder.set_halign(Gtk.Align.CENTER)
        placeholder.set_valign(Gtk.Align.CENTER)
        overlay.add_overlay(placeholder)
        card.append(overlay)

        footer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        footer.set_margin_top(7)
        footer.set_margin_bottom(8)
        footer.set_margin_start(9)
        footer.set_margin_end(9)
        name = Gtk.Label(xalign=0)
        name.set_ellipsize(Pango.EllipsizeMode.END)
        name.add_css_class("wall-name")
        meta = Gtk.Label(xalign=0)
        meta.add_css_class("caption")
        meta.add_css_class("dim-label")
        footer.append(name)
        footer.append(meta)
        card.append(footer)

        card._picture = picture  # type: ignore[attr-defined]
        card._placeholder = placeholder  # type: ignore[attr-defined]
        card._name = name  # type: ignore[attr-defined]
        card._meta = meta  # type: ignore[attr-defined]
        card._handlers = []  # type: ignore[attr-defined]
        card._selected_handler = 0  # type: ignore[attr-defined]
        card._wallpaper = None  # type: ignore[attr-defined]
        card._thumb_scheduled = None  # type: ignore[attr-defined]
        card.connect("map", self._on_card_map)
        item.set_child(card)

    def _bind_card(self, _factory: Gtk.SignalListItemFactory, item: Gtk.ListItem) -> None:
        wallpaper = item.get_item()
        if not isinstance(wallpaper, Wallpaper):
            return
        card = item.get_child()
        card._wallpaper = wallpaper  # type: ignore[attr-defined]
        card._thumb_scheduled = None  # type: ignore[attr-defined]
        card._name.set_text(wallpaper.name)  # type: ignore[attr-defined]
        card._meta.set_text(  # type: ignore[attr-defined]
            human_size(wallpaper.size) if wallpaper.size else "—"
        )

        if wallpaper.thumb is not None:
            card._picture.set_pixbuf(wallpaper.thumb)  # type: ignore[attr-defined]
            card._placeholder.set_visible(False)  # type: ignore[attr-defined]
        elif wallpaper.failed:
            card._picture.set_pixbuf(None)  # type: ignore[attr-defined]
            card._placeholder.set_visible(True)  # type: ignore[attr-defined]
            card._placeholder.set_from_icon_name("image-missing-symbolic")  # type: ignore[attr-defined]
        else:
            card._picture.set_pixbuf(None)  # type: ignore[attr-defined]
            card._placeholder.set_visible(True)  # type: ignore[attr-defined]
            card._placeholder.set_from_icon_name("image-x-generic-symbolic")  # type: ignore[attr-defined]
            if card.get_mapped():
                self._schedule_thumb(card)

        ready = wallpaper.connect(
            "thumb-ready", lambda source, c=card: self._card_thumb_ready(c, source)
        )
        failed = wallpaper.connect(
            "thumb-failed", lambda source, c=card: self._card_thumb_failed(c, source)
        )
        card._handlers = [(wallpaper, ready), (wallpaper, failed)]  # type: ignore[attr-defined]

        card._selected_handler = item.connect(  # type: ignore[attr-defined]
            "notify::selected", lambda widget, _pspec: self._update_card_selected(widget)
        )
        self._update_card_selected(item)

    def _unbind_card(self, _factory: Gtk.SignalListItemFactory, item: Gtk.ListItem) -> None:
        card = item.get_child()
        if card is None:
            return
        for obj, handler in getattr(card, "_handlers", []):
            try:
                obj.disconnect(handler)
            except (TypeError, RuntimeError):
                pass
        card._handlers = []  # type: ignore[attr-defined]
        card._wallpaper = None  # type: ignore[attr-defined]
        card._thumb_scheduled = None  # type: ignore[attr-defined]
        handler = getattr(card, "_selected_handler", 0)
        if handler:
            try:
                item.disconnect(handler)
            except (TypeError, RuntimeError):
                pass
        card._selected_handler = 0  # type: ignore[attr-defined]

    def _on_card_map(self, card: Gtk.Widget) -> None:
        self._schedule_thumb(card)

    def _schedule_thumb(self, card: Gtk.Widget) -> None:
        wallpaper = getattr(card, "_wallpaper", None)
        if not isinstance(wallpaper, Wallpaper):
            return
        if wallpaper.thumb is not None or wallpaper.failed:
            return
        if getattr(card, "_thumb_scheduled", None) == wallpaper.url:
            return
        card._thumb_scheduled = wallpaper.url  # type: ignore[attr-defined]
        GLib.timeout_add(150, self._request_thumb_if_visible, card, wallpaper)

    def _request_thumb_if_visible(self, card: Gtk.Widget, wallpaper: Wallpaper) -> bool:
        if getattr(card, "_thumb_scheduled", None) == wallpaper.url:
            card._thumb_scheduled = None  # type: ignore[attr-defined]
        if card.get_mapped() and getattr(card, "_wallpaper", None) is wallpaper:
            self.thumb_loader.request(wallpaper)
        return False

    def _card_thumb_ready(self, card: Gtk.Widget, wallpaper: Wallpaper) -> None:
        card._picture.set_pixbuf(wallpaper.thumb)  # type: ignore[attr-defined]
        card._placeholder.set_visible(False)  # type: ignore[attr-defined]

    def _card_thumb_failed(self, card: Gtk.Widget, _wallpaper: Wallpaper) -> None:
        card._placeholder.set_visible(True)  # type: ignore[attr-defined]
        card._placeholder.set_from_icon_name("image-missing-symbolic")  # type: ignore[attr-defined]

    def _update_card_selected(self, item: Gtk.ListItem) -> None:
        card = item.get_child()
        if card is None:
            return
        if item.get_selected():
            card.add_css_class("selected")
        else:
            card.remove_css_class("selected")

    # ------------------------------------------------------------ filtering

    def _match_wallpaper(self, wallpaper: Wallpaper) -> bool:
        query = self.search.get_text().strip().casefold()
        if not query:
            return True
        return query in wallpaper.name.casefold()

    def _on_search_changed(self, _entry: Gtk.SearchEntry) -> None:
        self.filter.changed(Gtk.FilterChange.DIFFERENT)
        self._update_count()

    # ------------------------------------------------------------ selection

    def _selected_wallpaper(self) -> Wallpaper | None:
        position = self.selection.get_selected()
        if position == Gtk.INVALID_LIST_POSITION:
            return None
        item = self.selection.get_item(position)
        return item if isinstance(item, Wallpaper) else None

    def _on_selection_changed(self, _selection: Gtk.SingleSelection, _pspec: object) -> None:
        wallpaper = self._selected_wallpaper()
        if wallpaper is None:
            self.bottom_revealer.set_reveal_child(False)
            return
        self.selected_name.set_text(wallpaper.name)
        size = human_size(wallpaper.size) if wallpaper.size else "tamaño desconocido"
        self.selected_meta.set_text(size)
        self.bottom_revealer.set_reveal_child(True)

    def _on_grid_activate(self, _grid: Gtk.GridView, position: int) -> None:
        item = self.selection.get_item(position)
        if isinstance(item, Wallpaper):
            self._show_preview(item)

    def _preview_selected(self) -> None:
        wallpaper = self._selected_wallpaper()
        if wallpaper is not None:
            self._show_preview(wallpaper)

    def _apply_selected(self, *_args: object) -> None:
        wallpaper = self._selected_wallpaper()
        if wallpaper is None:
            self._toast("Elige un fondo primero")
            return
        self._apply_wall(wallpaper, button=self.bottom_apply_button)

    # -------------------------------------------------------------- preview

    def _show_preview(self, wallpaper: Wallpaper) -> None:
        repo = self.current_repo
        if repo is None:
            return

        dialog = Adw.Dialog()
        dialog.set_title(wallpaper.name)
        dialog.set_content_width(1080)
        dialog.set_content_height(700)

        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        header.set_show_start_title_buttons(False)
        header.set_show_end_title_buttons(False)
        window_title = Adw.WindowTitle(title=wallpaper.name)
        size = human_size(wallpaper.size) if wallpaper.size else "tamaño desconocido"
        window_title.set_subtitle(f"{repo.display_name} · {size}")
        header.set_title_widget(window_title)
        close_button = Gtk.Button(icon_name="window-close-symbolic")
        close_button.set_tooltip_text("Cerrar")
        close_button.connect("clicked", lambda *_: dialog.close())
        header.pack_end(close_button)
        toolbar.add_top_bar(header)

        overlay = Gtk.Overlay()
        overlay.add_css_class("preview-frame")
        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        picture = Gtk.Picture()
        picture.set_can_shrink(True)
        picture.set_content_fit(Gtk.ContentFit.CONTAIN)
        picture.set_hexpand(True)
        picture.set_vexpand(True)
        if wallpaper.thumb is not None:
            picture.set_pixbuf(wallpaper.thumb)
        scroller.set_child(picture)
        overlay.set_child(scroller)

        loading = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        loading.set_halign(Gtk.Align.CENTER)
        loading.set_valign(Gtk.Align.CENTER)
        loading_spinner = Adw.Spinner()
        loading_spinner.set_size_request(32, 32)
        loading_label = Gtk.Label(label="Cargando imagen completa…")
        loading_label.add_css_class("caption")
        loading_label.add_css_class("dim-label")
        loading.append(loading_spinner)
        loading.append(loading_label)
        overlay.add_overlay(loading)
        toolbar.set_content(overlay)

        bottom = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        bottom.set_margin_top(10)
        bottom.set_margin_bottom(10)
        bottom.set_margin_start(12)
        bottom.set_margin_end(12)

        github_button = Gtk.Button(label="Ver en GitHub")
        github_button.add_css_class("flat")
        github_button.connect("clicked", lambda *_: self._open_in_github(wallpaper))
        copy_button = Gtk.Button(label="Copiar enlace")
        copy_button.add_css_class("flat")
        copy_button.connect("clicked", lambda *_: self._copy_link(wallpaper))
        apply_button = Gtk.Button(label="Aplicar fondo")
        apply_button.add_css_class("suggested-action")
        apply_button.set_hexpand(True)
        apply_button.set_halign(Gtk.Align.END)
        apply_button.set_sensitive(False)

        bottom.append(github_button)
        bottom.append(copy_button)
        bottom.append(apply_button)
        toolbar.add_bottom_bar(bottom)
        dialog.set_child(toolbar)

        state = {"path": self.cache.find_wall(wallpaper.url)}
        token = self.config.token

        def work() -> tuple[Path, GdkPixbuf.Pixbuf]:
            path = state["path"]
            if path is None:
                path = download_file(
                    wallpaper.url,
                    self.cache.wall_path(wallpaper.url, Path(wallpaper.name).suffix),
                    token=token,
                )
            pixbuf = GdkPixbuf.Pixbuf.new_from_file(str(path))
            return path, pixbuf

        def done(result: object, error: Exception | None) -> None:
            loading.set_visible(False)
            apply_button.set_sensitive(True)
            if not dialog.get_visible():
                return
            if error is not None:
                self._toast(f"No se pudo cargar la vista previa: {error}")
                return
            path, pixbuf = result  # type: ignore[misc]
            state["path"] = path
            picture.set_pixbuf(pixbuf)
            picture.set_content_fit(Gtk.ContentFit.CONTAIN)

        apply_button.connect(
            "clicked",
            lambda *_: self._apply_wall(
                wallpaper,
                dialog=dialog,
                button=apply_button,
                prepared_path=state["path"],
            ),
        )

        dialog.present(self)
        self._run_async(work, done)

    def _open_in_github(self, wallpaper: Wallpaper) -> None:
        repo = self.current_repo
        if repo is None:
            return
        branch = quote(repo.branch or "main", safe="/")
        path = quote(wallpaper.remote_path, safe="/")
        url = f"https://github.com/{repo.owner}/{repo.name}/blob/{branch}/{path}"
        try:
            Gio.AppInfo.launch_default_for_uri(url, None)
        except GLib.Error as exc:
            self._toast(f"No se pudo abrir el navegador: {exc.message}")

    def _copy_link(self, wallpaper: Wallpaper) -> None:
        display = Gdk.Display.get_default()
        if display is None:
            return
        display.get_clipboard().set(wallpaper.url)
        self._toast("Enlace copiado")

    # --------------------------------------------------------------- apply

    def _apply_wall(
        self,
        wallpaper: Wallpaper,
        dialog: Adw.Dialog | None = None,
        button: Gtk.Button | None = None,
        prepared_path: Path | None = None,
    ) -> None:
        if self._applying:
            self._toast("Ya se está aplicando un fondo")
            return
        self._applying = True
        if button is not None:
            button.set_sensitive(False)
        self._toast("Preparando el fondo…")
        token = self.config.token

        def work() -> Path:
            path = prepared_path or self.cache.find_wall(wallpaper.url)
            if path is None:
                path = download_file(
                    wallpaper.url,
                    self.cache.wall_path(wallpaper.url, Path(wallpaper.name).suffix),
                    token=token,
                )
            return self._persist_wallpaper(path, wallpaper.url)

        def done(result: object, error: Exception | None) -> None:
            self._applying = False
            if button is not None:
                button.set_sensitive(True)
            if error is not None:
                self._error_dialog(
                    "No se pudo aplicar el fondo",
                    str(error),
                    parent=dialog,
                )
                return
            path = result  # type: ignore[assignment]
            try:
                set_gnome_wallpaper(path)
            except Exception as exc:  # noqa: BLE001 - se muestra al usuario
                self._error_dialog("No se pudo aplicar el fondo", str(exc))
                return
            if dialog is not None:
                dialog.close()
            self._toast("Fondo aplicado")

        self._run_async(work, done)

    @staticmethod
    def _persist_wallpaper(source: Path, url: str) -> Path:
        destination_dir = Path(GLib.get_user_data_dir()) / "gitpaper" / "backgrounds"
        destination_dir.mkdir(parents=True, exist_ok=True)
        suffix = source.suffix.lower() or ".jpg"
        destination = destination_dir / (Cache.key(url) + suffix)
        if not destination.exists() or destination.stat().st_size != source.stat().st_size:
            shutil.copy2(source, destination)
        return destination

    # ------------------------------------------------------------- dialogs

    def _show_add_dialog(self, *_args: object) -> None:
        dialog = Adw.Dialog()
        dialog.set_title("Añadir repositorio")
        dialog.set_content_width(580)
        dialog.set_content_height(430)

        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        header.set_show_start_title_buttons(False)
        header.set_show_end_title_buttons(False)
        header.set_title_widget(Adw.WindowTitle(title="Añadir repositorio"))
        cancel_button = Gtk.Button(label="Cancelar")
        cancel_button.connect("clicked", lambda *_: dialog.close())
        header.pack_start(cancel_button)
        add_button = Gtk.Button(label="Añadir")
        add_button.add_css_class("suggested-action")
        header.pack_end(add_button)
        toolbar.add_top_bar(header)

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        page = Adw.PreferencesPage()
        page.set_vexpand(True)
        group = Adw.PreferencesGroup(title="Repositorio de GitHub")
        group.set_description("Puedes usar la URL del repositorio o de una carpeta concreta.")

        url_row = Adw.EntryRow(title="URL de GitHub")
        label_row = Adw.EntryRow(title="Nombre para la lista (opcional)")
        examples = Adw.ActionRow(
            title="Ejemplos",
            subtitle=(
                "https://github.com/Joao2Pereira1/Wallpapers/tree/main/Animes\n"
                "https://github.com/dharmx/walls"
            ),
        )
        examples.set_activatable(False)
        examples.set_subtitle_lines(2)
        group.add(url_row)
        group.add(label_row)
        group.add(examples)
        page.add(group)
        content.append(page)

        error_label = Gtk.Label(xalign=0, wrap=True)
        error_label.add_css_class("error")
        error_label.set_visible(False)
        error_label.set_margin_top(8)
        error_label.set_margin_bottom(14)
        error_label.set_margin_start(18)
        error_label.set_margin_end(18)
        content.append(error_label)
        toolbar.set_content(content)
        dialog.set_child(toolbar)

        def show_error(message: str) -> None:
            error_label.set_text(message)
            error_label.set_visible(True)

        def on_add(*_args: object) -> None:
            raw = url_row.get_text().strip()
            try:
                repo = parse_repo_url(raw)
            except ValueError as exc:
                show_error(str(exc))
                return

            error_label.set_visible(False)
            add_button.set_sensitive(False)
            add_button.set_label("Comprobando…")

            def work() -> tuple[str, object]:
                info = self.client.repo_info(repo.owner, repo.name)
                branch = repo.branch or str(info.get("default_branch") or "main")
                if repo.path:
                    self.client.contents(repo.owner, repo.name, repo.path, branch)
                return branch, info

            def done(result: object, error: Exception | None) -> None:
                if not dialog.get_visible():
                    return
                add_button.set_sensitive(True)
                add_button.set_label("Añadir")
                if error is not None:
                    show_error(str(error))
                    return
                branch, _info = result  # type: ignore[misc]
                repo.branch = branch
                repo.label = label_row.get_text().strip()
                existing, added = self.config.add_repo(repo)
                dialog.close()
                self._refresh_sidebar()
                self._select_sidebar(existing.key)
                self._load_repo(existing)
                self._toast(
                    "Repositorio añadido"
                    if added
                    else "Ese repositorio ya estaba en la lista"
                )

            self._run_async(work, done)

        add_button.connect("clicked", on_add)
        url_row.connect("entry-activated", on_add)
        label_row.connect("entry-activated", on_add)
        dialog.present(self)
        url_row.grab_focus()

    def _show_preferences(self, *_args: object) -> None:
        dialog = Adw.PreferencesDialog()
        dialog.set_title("Preferencias")

        page = Adw.PreferencesPage()

        github_group = Adw.PreferencesGroup(title="GitHub")
        github_group.set_description(
            "Sin token, GitHub permite 60 peticiones por hora. "
            "Con un token personal el límite sube a 5000."
        )
        token_row = Adw.PasswordEntryRow(title="Token de acceso personal (opcional)")
        token_row.set_text(self.config.token)
        github_group.add(token_row)
        token_help = Adw.ActionRow(
            title="Cómo crear un token",
            subtitle="GitHub → Settings → Developer settings → Personal access tokens. "
            "No necesita ningún permiso especial.",
        )
        token_help.set_activatable(False)
        token_help.set_subtitle_lines(2)
        github_group.add(token_help)
        page.add(github_group)

        thumbs_group = Adw.PreferencesGroup(title="Miniaturas")
        fast_row = Adw.SwitchRow(
            title="Miniaturas rápidas",
            subtitle="Genera vistas previas ligeras con images.weserv.nl. "
            "Desactívalo para descargar siempre las imágenes originales.",
        )
        fast_row.set_active(self.config.fast_thumbnails)
        fast_row.set_subtitle_lines(2)
        thumbs_group.add(fast_row)
        page.add(thumbs_group)

        cache_group = Adw.PreferencesGroup(title="Caché")
        self.cache_row = Adw.ActionRow(title="Miniaturas y fondos descargados")
        self.cache_row.set_subtitle(human_size(self.cache.size_bytes()))
        clear_button = Gtk.Button(label="Vaciar")
        clear_button.add_css_class("flat")
        clear_button.set_valign(Gtk.Align.CENTER)
        self.cache_row.add_suffix(clear_button)
        cache_group.add(self.cache_row)
        page.add(cache_group)

        dialog.add(page)

        def on_token_changed(row: Adw.PasswordEntryRow) -> None:
            value = row.get_text().strip()
            if value == self.config.token:
                return
            self.config.token = value
            self.client.token = value
            self.thumb_loader.token = value

        def clear_cache(*_args: object) -> None:
            self.cache.clear()
            self.cache_row.set_subtitle(human_size(self.cache.size_bytes()))
            self.thumb_loader.reset()
            self._toast("Caché vaciada")

        def on_fast_changed(row: Adw.SwitchRow, _pspec: object) -> None:
            value = row.get_active()
            if value == self.config.fast_thumbnails:
                return
            self.config.fast_thumbnails = value
            self.thumb_loader.fast = value
            self.thumb_loader.reset()
            self._toast("Se aplicará a las miniaturas nuevas")

        token_row.connect("changed", on_token_changed)
        fast_row.connect("notify::active", on_fast_changed)
        clear_button.connect("clicked", clear_cache)
        dialog.present(self)

    def _show_about(self, *_args: object) -> None:
        about = Adw.AboutDialog(
            application_name=APP_NAME,
            application_icon=APP_ID,
            developer_name=APP_NAME,
            version=VERSION,
            comments="Explora repositorios de GitHub y aplica sus fondos de pantalla en GNOME.",
            developers=["Gitpaper"],
            license_type=Gtk.License.MIT_X11,
        )
        about.present(self)

    def _error_dialog(
        self,
        heading: str,
        body: str,
        parent: Gtk.Widget | None = None,
    ) -> None:
        alert = Adw.AlertDialog(heading=heading, body=body)
        alert.add_response("ok", "Aceptar")
        alert.set_default_response("ok")
        alert.set_close_response("ok")
        alert.present(parent or self)

    # --------------------------------------------------------------- helpers

    def _show_page(self, name: str) -> None:
        self.content_stack.set_visible_child_name(name)

    def _show_error(self, message: str) -> None:
        self.error_page.set_description(message)
        self._show_page("error")
        self._set_busy(False)

    def _set_busy(self, busy: bool) -> None:
        if busy:
            self.spinner.set_visible(True)
            self.spinner.start()
        else:
            self.spinner.stop()
            self.spinner.set_visible(False)

    def _toast(self, message: str) -> None:
        self.toast_overlay.add_toast(Adw.Toast.new(message))

    def _toggle_sidebar(self, *_args: object) -> None:
        self.split.set_show_sidebar(not self.split.get_show_sidebar())

    def _run_async(self, work, done) -> None:
        """Ejecuta work en un hilo y entrega el resultado en el hilo de GTK."""

        def runner() -> None:
            result: object = None
            error: Exception | None = None
            try:
                result = work()
            except Exception as exc:  # noqa: BLE001 - se muestra al usuario
                error = exc

            def deliver() -> bool:
                done(result, error)
                return False

            GLib.idle_add(deliver)

        self.io_pool.submit(runner)

    def _on_close(self, *_args: object) -> bool:
        try:
            self.config.window_size = (self.get_width(), self.get_height())
        except Exception:
            pass
        self.thumb_loader.pool.shutdown(wait=False, cancel_futures=True)
        self.io_pool.shutdown(wait=False, cancel_futures=True)
        return False


class GitpaperApplication(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
        self.config = Config()
        self.cache = Cache()
        self.window: GitpaperWindow | None = None
        self.connect("activate", self._on_activate)

    def _on_activate(self, _app: Adw.Application) -> None:
        if self.window is None:
            self.window = GitpaperWindow(self, self.config, self.cache)
        self.window.present()


def main(argv: list[str] | None = None) -> int:
    if (Adw.get_major_version(), Adw.get_minor_version()) < (1, 5):
        sys.stderr.write(
            "Gitpaper necesita libadwaita 1.5 o superior (GNOME 46 o posterior).\n"
        )
        return 1
    GLib.set_application_name(APP_NAME)
    Gtk.Window.set_default_icon_name(APP_ID)
    app = GitpaperApplication()
    return app.run(argv if argv is not None else sys.argv)


if __name__ == "__main__":
    raise SystemExit(main())
