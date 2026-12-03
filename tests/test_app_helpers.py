"""Pruebas de utilidades de la interfaz que no necesitan abrir una ventana."""

from __future__ import annotations

import unittest

try:
    import gi

    gi.require_version("GdkPixbuf", "2.0")
    from gi.repository import GdkPixbuf

    from gitpaper import ThumbnailLoader, join_path, make_thumbnail, parent_path

    HAVE_GTK = True
except (ImportError, ValueError):  # pragma: no cover - depende del sistema
    HAVE_GTK = False


@unittest.skipUnless(HAVE_GTK, "GTK/GdkPixbuf no están disponibles")
class TestPaths(unittest.TestCase):
    def test_join_path(self) -> None:
        self.assertEqual(join_path("", "walls"), "walls")
        self.assertEqual(join_path("anime", ""), "anime")
        self.assertEqual(join_path("/anime/", "/2024/"), "anime/2024")

    def test_parent_path(self) -> None:
        self.assertEqual(parent_path("anime/2024", "anime"), "anime")
        self.assertEqual(parent_path("anime/2024/verano", "anime"), "anime/2024")
        self.assertIsNone(parent_path("anime", "anime"))
        self.assertIsNone(parent_path("", "anime"))
        self.assertIsNone(parent_path("otra", "anime"))


@unittest.skipUnless(HAVE_GTK, "GTK/GdkPixbuf no están disponibles")
class TestThumbnails(unittest.TestCase):
    def test_make_thumbnail_crops_to_landscape(self) -> None:
        pixbuf = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, True, 8, 800, 400)
        pixbuf.fill(0x336699FF)
        success, data = pixbuf.save_to_bufferv("png", [], [])
        self.assertTrue(success)
        thumb = make_thumbnail(bytes(data))
        self.assertEqual(thumb.get_width(), 480)
        self.assertEqual(thumb.get_height(), 300)

    def test_proxy_url_encodes_original(self) -> None:
        url = "https://raw.githubusercontent.com/a/b/main/c d.jpg"
        proxy = ThumbnailLoader._proxy_url(url)
        self.assertTrue(proxy.startswith("https://images.weserv.nl/?url="))
        self.assertNotIn("https://raw.githubusercontent.com", proxy)
        self.assertIn("raw.githubusercontent.com", proxy)
        self.assertIn("w=480", proxy)
        self.assertIn("h=300", proxy)


if __name__ == "__main__":
    unittest.main()
