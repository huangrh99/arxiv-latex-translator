"""arXiv identifier parsing, source download, and safe extraction."""

from __future__ import annotations

import io
import os
import re
import tarfile
import threading
import time
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.error import HTTPError
from urllib.request import Request, urlopen


class ArxivInputError(ValueError):
    """Raised when an input cannot be interpreted as an arXiv identifier."""


@dataclass(frozen=True)
class ArxivIdentifier:
    value: str

    @property
    def url_id(self) -> str:
        return self.value

    @property
    def base_id(self) -> str:
        return re.sub(r"v\d+$", "", self.value)


_ARXIV_ID_RE = re.compile(
    r"(?P<id>(?:\d{4}\.\d{4,5}|[a-zA-Z-]+(?:\.[A-Z]{2})?/\d{7})(?:v\d+)?)"
)


def parse_arxiv_input(value: str) -> ArxivIdentifier:
    """Parse a bare ID, arXiv URL, or ``arxiv:`` reference."""

    candidate = value.strip()
    match = _ARXIV_ID_RE.search(candidate)
    if not match:
        raise ArxivInputError("请输入有效的 arXiv 链接或论文 ID")
    return ArxivIdentifier(match.group("id"))


# arXiv asks automated clients for at most one request every 3 seconds.
_REQUEST_INTERVAL_SECONDS = 3.0
_RATE_LIMIT_RETRIES = 3
_request_lock = threading.Lock()
_last_request_at: float | None = None
_monotonic = time.monotonic
_sleep = time.sleep


def _wait_for_request_slot() -> None:
    global _last_request_at
    with _request_lock:
        if _last_request_at is not None:
            remaining = _last_request_at + _REQUEST_INTERVAL_SECONDS - _monotonic()
            if remaining > 0:
                _sleep(remaining)
        _last_request_at = _monotonic()


def _open_arxiv(request: Request, opener: Callable[..., object], timeout: float):
    """Open an arXiv request, spacing requests and retrying 429/503 responses."""

    for attempt in range(_RATE_LIMIT_RETRIES + 1):
        _wait_for_request_slot()
        try:
            return opener(request, timeout=timeout)
        except HTTPError as exc:
            if exc.code not in (429, 503) or attempt == _RATE_LIMIT_RETRIES:
                raise
            retry_after = exc.headers.get("Retry-After", "") if exc.headers else ""
            delay = float(retry_after) if retry_after.isdigit() else 10.0 * 2**attempt
            _sleep(min(delay, 120.0))
    raise AssertionError("unreachable")


_DOWNLOAD_ATTEMPTS = 3


def _stream_to_file(response, destination: Path, max_bytes: int) -> tuple[int, int | None]:
    """Write a response body to disk; return the bytes written and the declared Content-Length."""

    with response:
        headers = getattr(response, "headers", None)
        declared = headers.get("Content-Length") if headers is not None else None
        total = 0
        with destination.open("wb") as stream:
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise RuntimeError(f"arXiv 源码超过大小限制（{max_bytes} 字节）")
                stream.write(chunk)
    return total, int(declared) if declared and str(declared).isdigit() else None


def download_source(
    identifier: ArxivIdentifier,
    destination: Path,
    *,
    user_agent: str = "arxiv-latex-translator/0.1",
    timeout: float = 60.0,
    opener: Callable[..., object] = urlopen,
) -> Path:
    """Download an arXiv e-print archive and write it to ``destination``."""

    destination.parent.mkdir(parents=True, exist_ok=True)
    max_bytes = int(os.environ.get("ARXIV_MAX_DOWNLOAD_BYTES", str(200 * 1024 * 1024)))
    url = f"https://arxiv.org/src/{identifier.url_id}"
    request = Request(url, headers={"User-Agent": user_agent})
    for attempt in range(_DOWNLOAD_ATTEMPTS):
        try:
            total, expected = _stream_to_file(_open_arxiv(request, opener, timeout), destination, max_bytes)
        except RuntimeError:
            raise
        except HTTPError as exc:
            if exc.code == 404:
                raise RuntimeError("arXiv 没有提供这篇论文的 LaTeX 源码（可能只提交了 PDF），无法翻译") from exc
            if exc.code in (429, 503):
                raise RuntimeError(f"arXiv 限流，重试 {_RATE_LIMIT_RETRIES} 次后仍失败，请稍后点击「复用源码重试」") from exc
            raise RuntimeError(f"下载 arXiv 源码失败：{exc}") from exc
        except Exception as exc:
            if attempt + 1 < _DOWNLOAD_ATTEMPTS:
                continue
            raise RuntimeError(f"下载 arXiv 源码失败：{exc}") from exc
        if expected is None or total == expected:
            break
        if attempt + 1 == _DOWNLOAD_ATTEMPTS:
            raise RuntimeError(f"arXiv 源码下载不完整（{total}/{expected} 字节），已重试 {_DOWNLOAD_ATTEMPTS} 次，请稍后点击「复用源码重试」")
    if total == 0:
        raise RuntimeError("arXiv 源码下载结果为空")
    return destination


def fetch_title(
    identifier: ArxivIdentifier,
    *,
    user_agent: str,
    timeout: float = 20.0,
    opener: Callable[..., object] = urlopen,
) -> str:
    """Return the paper title from the arXiv API, or an empty string when it is unavailable."""

    import xml.etree.ElementTree as ElementTree
    from urllib.parse import quote

    url = f"https://export.arxiv.org/api/query?id_list={quote(identifier.base_id)}"
    try:
        with _open_arxiv(Request(url, headers={"User-Agent": user_agent}), opener, timeout) as response:
            root = ElementTree.fromstring(response.read())
    except (OSError, ValueError, ElementTree.ParseError):
        return ""
    title = root.find("{http://www.w3.org/2005/Atom}entry/{http://www.w3.org/2005/Atom}title")
    if title is None or not title.text:
        return ""
    return " ".join(title.text.split())


def _safe_member_path(root: Path, member_name: str) -> Path:
    relative = Path(member_name)
    if relative.is_absolute() or ".." in relative.parts:
        raise RuntimeError(f"源码归档包含不安全路径：{member_name}")
    target = (root / relative).resolve()
    if root.resolve() not in target.parents and target != root.resolve():
        raise RuntimeError(f"源码归档包含不安全路径：{member_name}")
    return target


def _write_member(stream, target: Path, state: dict[str, int], max_bytes: int) -> None:
    state["files"] += 1
    max_files = int(os.environ.get("ARXIV_MAX_EXTRACTED_FILES", "10000"))
    if state["files"] > max_files:
        raise RuntimeError("源码归档文件数量超过限制")
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("wb") as output:
        while True:
            chunk = stream.read(1024 * 1024)
            if not chunk:
                break
            state["bytes"] += len(chunk)
            if state["bytes"] > max_bytes:
                raise RuntimeError(f"解压后的源码超过大小限制（{max_bytes} 字节）")
            output.write(chunk)


def _extract_tar(data: bytes, root: Path, max_bytes: int) -> None:
    state = {"files": 0, "bytes": 0}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as archive:
        for member in archive.getmembers():
            target = _safe_member_path(root, member.name)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                stream = archive.extractfile(member)
                if stream is None:
                    continue
                _write_member(stream, target, state, max_bytes)


def _extract_zip(data: bytes, root: Path, max_bytes: int) -> None:
    state = {"files": 0, "bytes": 0}
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for member in archive.infolist():
            target = _safe_member_path(root, member.filename)
            if member.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                with archive.open(member) as stream:
                    _write_member(stream, target, state, max_bytes)


def extract_source(archive_path: Path, destination: Path) -> Path:
    """Extract a tar, zip, gzip, or plain TeX source into a fresh directory."""

    destination.mkdir(parents=True, exist_ok=True)
    max_archive_bytes = int(os.environ.get("ARXIV_MAX_ARCHIVE_BYTES", str(200 * 1024 * 1024)))
    max_extracted_bytes = int(os.environ.get("ARXIV_MAX_EXTRACTED_BYTES", str(512 * 1024 * 1024)))
    if archive_path.stat().st_size > max_archive_bytes:
        raise RuntimeError(f"源码归档超过大小限制（{max_archive_bytes} 字节）")
    data = archive_path.read_bytes()
    if tarfile.is_tarfile(archive_path):
        _extract_tar(data, destination, max_extracted_bytes)
    elif zipfile.is_zipfile(archive_path):
        _extract_zip(data, destination, max_extracted_bytes)
    else:
        if data[:2] == b"\x1f\x8b":
            decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
            try:
                decompressed = decompressor.decompress(data, max_extracted_bytes + 1)
            except zlib.error as exc:
                raise RuntimeError("arXiv 源码归档已损坏，请点击「复用源码重试」重新下载") from exc
            if len(decompressed) > max_extracted_bytes or decompressor.unconsumed_tail:
                raise RuntimeError("压缩后的源码超过大小限制")
            if not decompressor.eof:
                raise RuntimeError("arXiv 源码归档不完整，请点击「复用源码重试」重新下载")
        else:
            decompressed = data
        if decompressed.startswith(b"%PDF"):
            raise RuntimeError("arXiv 只提供了这篇论文的 PDF，没有 LaTeX 源码，无法翻译")
        if decompressed != data and tarfile.is_tarfile(io.BytesIO(decompressed)):
            _extract_tar(decompressed, destination, max_extracted_bytes)
        else:
            if len(decompressed) > max_extracted_bytes:
                raise RuntimeError("源码超过解压大小限制")
            target = destination / "main.tex"
            target.write_bytes(decompressed)
    return destination


def _read_tex(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _without_comments(text: str) -> str:
    return re.sub(r"(?<!\\)%.*", "", text)


def _readme_toplevel(root: Path) -> Path | None:
    """Return the toplevel file named in arXiv's 00README.json or 00README.XXX, if any."""

    import json

    readme_json = root / "00README.json"
    if readme_json.is_file():
        try:
            for source in json.loads(readme_json.read_text(encoding="utf-8")).get("sources", []):
                if source.get("usage") == "toplevel" and (root / source.get("filename", "")).is_file():
                    return root / source["filename"]
        except (OSError, ValueError, AttributeError):
            pass
    readme = root / "00README.XXX"
    if readme.is_file():
        for line in _read_tex(readme).splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[1] == "toplevel" and (root / parts[0]).is_file():
                return root / parts[0]
    return None


def find_main_tex(root: Path) -> Path:
    """Find the document root: arXiv's 00README hint, else the most likely full (non-standalone) document."""

    tex_files = sorted(root.rglob("*.tex"))
    if not tex_files:
        raise RuntimeError("源码归档中没有找到 .tex 文件")
    hinted = _readme_toplevel(root)
    if hinted is not None and hinted.suffix == ".tex":
        return hinted
    documents = []
    for path in tex_files:
        text = _without_comments(_read_tex(path))
        declaration = re.search(r"\\document(?:class|style)\s*(?:\[[^]]*\])?\s*\{([^}]*)\}", text)
        if declaration and "\\begin{document}" in text:
            documents.append((declaration.group(1).strip() == "standalone", path, len(text)))
    if documents:
        preferred = {"main", "ms", "paper", "article", "manuscript"}
        documents.sort(key=lambda item: (item[0], item[1].stem.lower() not in preferred, -item[2]))
        return documents[0][1]
    return max(tex_files, key=lambda path: path.stat().st_size)


def is_latex_document(root: Path) -> bool:
    """Whether the source is LaTeX at all; some old papers are plain TeX, which cannot be typeset with Chinese here."""

    return any(re.search(r"\\document(?:class|style)\b", _without_comments(_read_tex(path))) for path in root.rglob("*.tex"))


_INCLUDE_RE = re.compile(
    r"\\(?P<kind>input|include|subfile|import\*?|subimport\*?|includefrom|subincludefrom)"
    r"\s*(?:\{(?P<dir>[^{}]*)\}\s*)?\{(?P<name>[^{}]*)\}"
    r"|\\input\s+(?P<bare>[^\s{}\\]+)"
)


def included_tex_files(root_file: Path, base_dir: Path) -> list[Path] | None:
    """Return the .tex files reachable from ``root_file`` through \\input-like commands.

    Returns None when an inclusion path is built from macros and cannot be resolved,
    so callers can fall back to processing every file.
    """

    seen: list[Path] = []
    pending = [root_file.resolve()]
    base = base_dir.resolve()
    while pending:
        current = pending.pop()
        if current in seen or not current.is_file():
            continue
        seen.append(current)
        for match in _INCLUDE_RE.finditer(_without_comments(_read_tex(current))):
            kind = match.group("kind") or "input"
            name = (match.group("name") if match.group("name") is not None else match.group("bare")).strip()
            directory = (match.group("dir") or "").strip() if kind.startswith(("import", "subimport", "includefrom", "subincludefrom")) else ""
            if kind in {"input", "include", "subfile"} and match.group("dir") is not None:
                # \\input{a}{b} is not a two-argument form; the first group was the file name.
                name, directory = match.group("dir").strip(), ""
            if not name or "\\" in name or "#" in name or "\\" in directory:
                return None
            anchor = current.parent if kind.startswith(("subimport", "subincludefrom")) else base
            candidate = (anchor / directory / name).resolve()
            if candidate.suffix != ".tex":
                candidate = candidate.with_name(candidate.name + ".tex")
            if base in candidate.parents and candidate.is_file():
                pending.append(candidate)
    return seen
