"""Pruebas del núcleo de Gitpaper, sin red ni interfaz gráfica."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from gitpaper_core import (
    Cache,
    Config,
    Repo,
    human_size,
    is_image,
    parse_repo_url,
)


class TestParseRepoUrl(unittest.TestCase):
    def test_plain_repository(self) -> None:
        repo = parse_repo_url("https://github.com/dharmx/walls")
        self.assertEqual(repo.owner, "dharmx")
        self.assertEqual(repo.name, "walls")
        self.assertEqual(repo.branch, "")
        self.assertEqual(repo.path, "")

    def test_tree_folder(self) -> None:
        repo = parse_repo_url(
            "https://github.com/Joao2Pereira1/Wallpapers/tree/main/Animes"
        )
        self.assertEqual(repo.owner, "Joao2Pereira1")
        self.assertEqual(repo.name, "Wallpapers")
        self.assertEqual(repo.branch, "main")
        self.assertEqual(repo.path, "Animes")

    def test_owner_slash_repo(self) -> None:
        repo = parse_repo_url("dharmx/walls")
        self.assertEqual(repo.full_name, "dharmx/walls")

    def test_git_suffix_and_ssh(self) -> None:
        repo = parse_repo_url("git@github.com:dharmx/walls.git")
        self.assertEqual(repo.full_name, "dharmx/walls")

    def test_blob_url_uses_parent_folder(self) -> None:
        repo = parse_repo_url(
            "https://github.com/dharmx/walls/blob/main/anime/foo%20bar.jpg"
        )
        self.assertEqual(repo.branch, "main")
        self.assertEqual(repo.path, "anime")

    def test_raw_url(self) -> None:
        repo = parse_repo_url(
            "https://raw.githubusercontent.com/dharmx/walls/main/anime/foo.jpg"
        )
        self.assertEqual(repo.owner, "dharmx")
        self.assertEqual(repo.branch, "main")
        self.assertEqual(repo.path, "anime")

    def test_api_url(self) -> None:
        repo = parse_repo_url(
            "https://api.github.com/repos/dharmx/walls/contents/anime?ref=main"
        )
        self.assertEqual(repo.branch, "main")
        self.assertEqual(repo.path, "anime")

    def test_invalid_urls(self) -> None:
        for value in ("", "https://gitlab.com/owner/repo", "https://github.com/owner"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    parse_repo_url(value)

    def test_repo_labels_and_keys(self) -> None:
        repo = Repo(
            url="https://github.com/a/b/tree/main/walls",
            owner="a",
            name="b",
            branch="main",
            path="walls",
        )
        self.assertEqual(repo.display_name, "a/b")
        self.assertEqual(repo.key, "a/b|main|walls")
        repo.label = "Anime"
        self.assertEqual(repo.display_name, "Anime")


class TestConfig(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.config = Config(Path(self.temp.name) / "config")

    def tearDown(self) -> None:
        self.temp.cleanup()

    def make_repo(self, path: str = "") -> Repo:
        return Repo(
            url=f"https://github.com/owner/repo/tree/main/{path}".rstrip("/"),
            owner="owner",
            name="repo",
            branch="main",
            path=path,
        )

    def test_defaults(self) -> None:
        self.assertEqual(self.config.repos, [])
        self.assertTrue(self.config.fast_thumbnails)
        self.assertEqual(self.config.window_size, (1180, 760))

    def test_add_and_deduplicate(self) -> None:
        repo = self.make_repo("walls")
        added, was_added = self.config.add_repo(repo)
        self.assertTrue(was_added)
        self.assertEqual(added.key, repo.key)
        _existing, again = self.config.add_repo(self.make_repo("walls"))
        self.assertFalse(again)
        self.assertEqual(len(self.config.repos), 1)

    def test_remove_and_last_repo(self) -> None:
        repo = self.make_repo("walls")
        self.config.add_repo(repo)
        self.config.last_repo = repo.key
        self.assertTrue(self.config.remove_repo(repo))
        self.assertEqual(self.config.repos, [])
        self.assertEqual(self.config.last_repo, "")
        self.assertFalse(self.config.remove_repo(repo))

    def test_update_repo_keeps_last_repo(self) -> None:
        repo = self.make_repo("")
        self.config.add_repo(repo)
        self.config.last_repo = repo.key
        old_key = repo.key
        repo.branch = "develop"
        self.assertTrue(self.config.update_repo(old_key, repo))
        self.assertEqual(self.config.repos[0].branch, "develop")
        self.assertEqual(self.config.last_repo, repo.key)

    def test_token_and_window_size(self) -> None:
        self.config.token = "  abc  "
        self.assertEqual(self.config.token, "abc")
        self.config.window_size = (900, 600)
        self.assertEqual(self.config.window_size, (900, 600))
        self.config.window_size = (10, 10)
        self.assertEqual(self.config.window_size, (720, 480))

    def test_fast_thumbnails_persist(self) -> None:
        self.config.fast_thumbnails = False
        reloaded = Config(Path(self.temp.name) / "config")
        self.assertFalse(reloaded.fast_thumbnails)

    def test_file_permissions(self) -> None:
        self.config.token = "secret"
        mode = self.config.path.stat().st_mode & 0o777
        self.assertEqual(mode, 0o600)


class TestCache(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.cache = Cache(Path(self.temp.name) / "cache")

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_paths_are_deterministic(self) -> None:
        url = "https://example.com/image.jpg"
        self.assertEqual(Cache.key(url), Cache.key(url))
        self.assertNotEqual(Cache.key(url), Cache.key(url + "?x=1"))
        self.assertTrue(str(self.cache.thumb_path(url)).endswith(".png"))
        self.assertTrue(str(self.cache.wall_path(url, ".jpg")).endswith(".jpg"))

    def test_find_wall_and_clear(self) -> None:
        url = "https://example.com/image.jpg"
        path = self.cache.wall_path(url, ".jpg")
        path.write_bytes(b"data")
        self.assertEqual(self.cache.find_wall(url), path)
        self.assertGreater(self.cache.size_bytes(), 0)
        self.cache.clear()
        self.assertIsNone(self.cache.find_wall(url))
        self.assertEqual(self.cache.size_bytes(), 0)


class TestHelpers(unittest.TestCase):
    def test_is_image(self) -> None:
        for name in ("a.jpg", "b.JPEG", "c.png", "d.webp", "e.avif"):
            self.assertTrue(is_image(name), name)
        for name in ("README.md", "a.txt", "b.mp4", "c"):
            self.assertFalse(is_image(name), name)

    def test_human_size(self) -> None:
        self.assertEqual(human_size(0), "0 B")
        self.assertEqual(human_size(1023), "1023 B")
        self.assertEqual(human_size(1024), "1.0 KB")
        self.assertEqual(human_size(1024 * 1024), "1.0 MB")


if __name__ == "__main__":
    unittest.main()
