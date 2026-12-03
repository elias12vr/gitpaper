"""Núcleo de Gitpaper: configuración, API de GitHub, caché y utilidades.

Sin dependencias de GTK para poder probar esta parte por separado.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlparse
from urllib.request import Request, urlopen

APP_NAME = "Gitpaper"
APP_ID = "io.github.gitpaper.Gitpaper"
VERSION = "1.0.0"
USER_AGENT = f"{APP_NAME}/{VERSION}"

IMAGE_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".webp",
    ".gif",
    ".bmp",
    ".avif",
    ".jxl",
    ".tif",
    ".tiff",
}

MAX_DOWNLOAD_BYTES = 100 * 1024 * 1024
DEFAULT_WINDOW = (1180, 760)


def is_image(name: str) -> bool:
    return Path(name).suffix.lower() in IMAGE_EXTENSIONS


def human_size(num: int | float) -> str:
    if num < 1024:
        return f"{int(num)} B"
    for unit in ("KB", "MB", "GB"):
        num /= 1024.0
        if num < 1024:
            return f"{num:.1f} {unit}"
    return f"{num:.1f} TB"


@dataclass
class Repo:
    """Un repositorio de GitHub, con rama y carpeta opcionales."""

    url: str
    owner: str
    name: str
    branch: str = ""
    path: str = ""
    label: str = ""

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.name}"

    @property
    def display_name(self) -> str:
        return self.label.strip() or self.full_name

    @property
    def location(self) -> str:
        bits = [self.full_name]
        if self.branch:
            bits.append(self.branch)
        if self.path:
            bits.append(self.path)
        return " · ".join(bits)

    @property
    def key(self) -> str:
        return f"{self.full_name}|{self.branch}|{self.path}"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Repo":
        return cls(
            url=str(data.get("url", "")),
            owner=str(data.get("owner", "")),
            name=str(data.get("name", "")),
            branch=str(data.get("branch", "")),
            path=str(data.get("path", "")),
            label=str(data.get("label", "")),
        )


def _valid_owner_repo(value: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9_.-]+", value))


def parse_repo_url(raw: str) -> Repo:
    """Convierte una URL de GitHub (o owner/repo) en un Repo.

    Formatos admitidos:
      - https://github.com/owner/repo
      - https://github.com/owner/repo/tree/main/carpeta
      - https://github.com/owner/repo/blob/main/carpeta/imagen.jpg
      - https://raw.githubusercontent.com/owner/repo/main/carpeta/imagen.jpg
      - https://api.github.com/repos/owner/repo/contents/carpeta?ref=main
      - owner/repo
    """

    text = raw.strip()
    if not text:
        raise ValueError("Pega una URL de GitHub.")

    if text.startswith("git@github.com:"):
        text = "https://github.com/" + text.removeprefix("git@github.com:")
    elif "://" not in text:
        if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", text):
            text = "https://github.com/" + text
        else:
            text = "https://" + text

    parsed = urlparse(text)
    host = parsed.netloc.lower()
    parts = [unquote(part) for part in parsed.path.split("/") if part]

    if host in {"github.com", "www.github.com"}:
        if len(parts) < 2:
            raise ValueError("La URL debe incluir owner/repositorio.")
        owner, name = parts[0], parts[1]
        name = name.removesuffix(".git")
        if not _valid_owner_repo(owner) or not _valid_owner_repo(name):
            raise ValueError("El owner o el nombre del repositorio no son válidos.")

        branch = ""
        path = ""
        if len(parts) >= 4 and parts[2] in {"tree", "blob"}:
            branch = parts[3]
            rest = parts[4:]
            if parts[2] == "blob":
                rest = rest[:-1]  # nos quedamos con la carpeta que contiene el archivo
            path = "/".join(rest)
        return Repo(url=raw.strip(), owner=owner, name=name, branch=branch, path=path)

    if host == "raw.githubusercontent.com":
        if len(parts) < 4:
            raise ValueError("La URL raw debe incluir owner/repo/rama/archivo.")
        owner, name, branch = parts[0], parts[1], parts[2]
        path = "/".join(parts[3:-1])
        return Repo(url=raw.strip(), owner=owner, name=name, branch=branch, path=path)

    if host == "api.github.com":
        if len(parts) >= 4 and parts[0] == "repos" and parts[3] == "contents":
            owner, name = parts[1], parts[2]
            path = "/".join(parts[4:])
            query = parsed.query
            branch = ""
            for pair in query.split("&"):
                if pair.startswith("ref="):
                    branch = unquote(pair[4:])
            return Repo(url=raw.strip(), owner=owner, name=name, branch=branch, path=path)
        raise ValueError("La URL de la API no apunta a /contents/.")

    raise ValueError("Solo se admiten URLs de github.com.")


class GitHubError(Exception):
    def __init__(self, message: str, status: int | None = None, reset: str | None = None):
        super().__init__(message)
        self.status = status
        self.reset = reset


class GitHubClient:
    def __init__(self, token: str = ""):
        self.token = token.strip()

    def _request(self, url: str, timeout: int = 30) -> Any:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": USER_AGENT,
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"

        request = Request(url, headers=headers)
        try:
            with urlopen(request, timeout=timeout) as response:
                body = response.read()
        except HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            reset = exc.headers.get("X-RateLimit-Reset") if exc.headers else None
            remaining = exc.headers.get("X-RateLimit-Remaining") if exc.headers else None
            if exc.code == 403 and remaining == "0":
                when = ""
                if reset:
                    try:
                        when = time.strftime(" Se restablece a las %H:%M.", time.localtime(int(reset)))
                    except (ValueError, OSError):
                        pass
                raise GitHubError(
                    "Límite de la API de GitHub alcanzado." + when
                    + " Añade un token personal en Preferencias para subir el límite.",
                    exc.code,
                    reset,
                ) from exc
            if exc.code == 401:
                raise GitHubError("El token de GitHub no es válido o ha caducado.", 401) from exc
            if exc.code == 404:
                raise GitHubError(
                    "No se encontró el repositorio, la rama o la carpeta.", 404
                ) from exc
            if exc.code == 409:
                raise GitHubError("El repositorio está vacío.", 409) from exc
            detail = body.strip().replace("\n", " ")[:180]
            raise GitHubError(f"GitHub respondió {exc.code}: {detail}", exc.code) from exc
        except URLError as exc:
            raise GitHubError(f"No se pudo conectar con GitHub: {exc.reason}") from exc
        except TimeoutError as exc:
            raise GitHubError("GitHub tardó demasiado en responder.") from exc

        try:
            return json.loads(body)
        except json.JSONDecodeError as exc:
            raise GitHubError("GitHub devolvió una respuesta que no es JSON.") from exc

    def repo_info(self, owner: str, name: str) -> dict[str, Any]:
        url = f"https://api.github.com/repos/{quote(owner, safe='')}/{quote(name, safe='')}"
        return self._request(url)

    def contents(self, owner: str, name: str, path: str = "", ref: str = "") -> Any:
        safe_path = quote(path.strip("/"), safe="/")
        url = (
            f"https://api.github.com/repos/{quote(owner, safe='')}/"
            f"{quote(name, safe='')}/contents/{safe_path}"
        )
        if ref:
            url += "?ref=" + quote(ref, safe="")
        return self._request(url)


class Config:
    """Configuración persistente en ~/.config/gitpaper/config.json."""

    def __init__(self, directory: Path | None = None):
        if directory is None:
            base = os.environ.get("XDG_CONFIG_HOME")
            directory = Path(base) / "gitpaper" if base else Path.home() / ".config" / "gitpaper"
        self.directory = Path(directory)
        self.path = self.directory / "config.json"
        self.data: dict[str, Any] = {
            "repos": [],
            "token": "",
            "last_repo": "",
            "window": list(DEFAULT_WINDOW),
            "fast_thumbnails": True,
        }
        self.load()

    def load(self) -> None:
        try:
            with self.path.open("r", encoding="utf-8") as handle:
                loaded = json.load(handle)
            if isinstance(loaded, dict):
                self.data.update(loaded)
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            pass

    def save(self) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(".json.tmp")
        with temp.open("w", encoding="utf-8") as handle:
            json.dump(self.data, handle, ensure_ascii=False, indent=2)
        os.chmod(temp, 0o600)
        os.replace(temp, self.path)

    @property
    def repos(self) -> list[Repo]:
        result: list[Repo] = []
        for entry in self.data.get("repos", []):
            if isinstance(entry, dict):
                try:
                    result.append(Repo.from_dict(entry))
                except (TypeError, ValueError):
                    continue
        return result

    def set_repos(self, repos: Iterable[Repo]) -> None:
        self.data["repos"] = [repo.to_dict() for repo in repos]
        self.save()

    def add_repo(self, repo: Repo) -> tuple[Repo, bool]:
        for existing in self.repos:
            if existing.key == repo.key:
                return existing, False
        repos = self.repos
        repos.append(repo)
        self.set_repos(repos)
        return repo, True

    def remove_repo(self, repo: Repo) -> bool:
        repos = self.repos
        filtered = [entry for entry in repos if entry.key != repo.key]
        if len(filtered) == len(repos):
            return False
        self.set_repos(filtered)
        if self.data.get("last_repo") == repo.key:
            self.data["last_repo"] = ""
            self.save()
        return True

    def update_repo(self, old_key: str, repo: Repo) -> bool:
        """Reemplaza un repositorio conservando su posición en la lista."""

        repos = self.repos
        for index, entry in enumerate(repos):
            if entry.key == old_key:
                repos[index] = repo
                self.set_repos(repos)
                if self.data.get("last_repo") == old_key:
                    self.data["last_repo"] = repo.key
                    self.save()
                return True
        return False

    def find_repo(self, key: str) -> Repo | None:
        for repo in self.repos:
            if repo.key == key:
                return repo
        return None

    @property
    def token(self) -> str:
        return str(self.data.get("token", ""))

    @token.setter
    def token(self, value: str) -> None:
        self.data["token"] = value.strip()
        self.save()

    @property
    def last_repo(self) -> str:
        return str(self.data.get("last_repo", ""))

    @last_repo.setter
    def last_repo(self, value: str) -> None:
        self.data["last_repo"] = value
        self.save()

    @property
    def fast_thumbnails(self) -> bool:
        return bool(self.data.get("fast_thumbnails", True))

    @fast_thumbnails.setter
    def fast_thumbnails(self, value: bool) -> None:
        self.data["fast_thumbnails"] = bool(value)
        self.save()

    @property
    def window_size(self) -> tuple[int, int]:
        value = self.data.get("window", DEFAULT_WINDOW)
        try:
            width, height = int(value[0]), int(value[1])
            return max(width, 720), max(height, 480)
        except (TypeError, ValueError, IndexError):
            return DEFAULT_WINDOW

    @window_size.setter
    def window_size(self, size: tuple[int, int]) -> None:
        self.data["window"] = [int(size[0]), int(size[1])]
        self.save()


class Cache:
    """Miniaturas y originales descargados, en ~/.cache/gitpaper."""

    def __init__(self, directory: Path | None = None):
        if directory is None:
            base = os.environ.get("XDG_CACHE_HOME")
            directory = Path(base) / "gitpaper" if base else Path.home() / ".cache" / "gitpaper"
        self.directory = Path(directory)
        self.thumbs = self.directory / "thumbs"
        self.walls = self.directory / "walls"
        self.thumbs.mkdir(parents=True, exist_ok=True)
        self.walls.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def key(url: str) -> str:
        return hashlib.sha1(url.encode("utf-8")).hexdigest()

    def thumb_path(self, url: str) -> Path:
        return self.thumbs / (self.key(url) + ".png")

    def wall_path(self, url: str, extension: str) -> Path:
        extension = extension.lower()
        if not extension.startswith("."):
            extension = "." + extension
        if extension not in IMAGE_EXTENSIONS:
            extension = ".jpg"
        return self.walls / (self.key(url) + extension)

    def find_wall(self, url: str) -> Path | None:
        prefix = self.key(url)
        for entry in self.walls.glob(prefix + ".*"):
            if entry.is_file() and not entry.name.endswith(".part"):
                return entry
        return None

    def size_bytes(self) -> int:
        total = 0
        for root in (self.thumbs, self.walls):
            for entry in root.rglob("*"):
                if entry.is_file():
                    try:
                        total += entry.stat().st_size
                    except OSError:
                        pass
        return total

    def clear(self) -> None:
        shutil.rmtree(self.directory, ignore_errors=True)
        self.thumbs.mkdir(parents=True, exist_ok=True)
        self.walls.mkdir(parents=True, exist_ok=True)


def fetch_bytes(
    url: str,
    timeout: int = 45,
    limit: int = MAX_DOWNLOAD_BYTES,
    token: str = "",
) -> bytes:
    """Descarga una URL en memoria, con el mismo límite que download_file."""

    headers = {"User-Agent": USER_AGENT, "Accept": "image/*,*/*"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = Request(url, headers=headers)
    try:
        with urlopen(request, timeout=timeout) as response:
            length = response.headers.get("Content-Length")
            if length and int(length) > limit:
                raise GitHubError(f"El archivo es demasiado grande ({human_size(int(length))}).")
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = response.read(256 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > limit:
                    raise GitHubError(f"El archivo supera el límite de {human_size(limit)}.")
                chunks.append(chunk)
            return b"".join(chunks)
    except HTTPError as exc:
        raise GitHubError(f"No se pudo descargar la imagen (HTTP {exc.code}).", exc.code) from exc
    except URLError as exc:
        raise GitHubError(f"No se pudo descargar la imagen: {exc.reason}") from exc
    except TimeoutError as exc:
        raise GitHubError("La descarga de la imagen tardó demasiado.") from exc


def download_file(
    url: str,
    destination: Path,
    timeout: int = 45,
    token: str = "",
) -> Path:
    """Descarga una URL a destination de forma atómica."""

    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = Request(url, headers=headers)
    temp = destination.with_name(f"{destination.name}.{uuid.uuid4().hex}.part")

    try:
        with urlopen(request, timeout=timeout) as response:
            length = response.headers.get("Content-Length")
            if length and int(length) > MAX_DOWNLOAD_BYTES:
                raise GitHubError(
                    f"La imagen es demasiado grande ({human_size(int(length))})."
                )
            written = 0
            with temp.open("wb") as handle:
                while True:
                    chunk = response.read(256 * 1024)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > MAX_DOWNLOAD_BYTES:
                        raise GitHubError("La imagen supera el límite de 100 MB.")
                    handle.write(chunk)
        os.replace(temp, destination)
        return destination
    except HTTPError as exc:
        raise GitHubError(f"No se pudo descargar la imagen (HTTP {exc.code}).", exc.code) from exc
    except URLError as exc:
        raise GitHubError(f"No se pudo descargar la imagen: {exc.reason}") from exc
    except TimeoutError as exc:
        raise GitHubError("La descarga de la imagen tardó demasiado.") from exc
    finally:
        if temp.exists():
            try:
                temp.unlink()
            except OSError:
                pass
