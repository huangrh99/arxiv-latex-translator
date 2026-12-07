"""HTTP server and browser entry point."""

from __future__ import annotations

import hmac
import json
import mimetypes
import os
import re
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .compiler import page_preview, view_pdf
from .pipeline import JobManager


STATIC_DIR = Path(__file__).parent / "static"
STATIC_ASSETS = {
    "config.js": ("config.js", "text/javascript; charset=utf-8"),
    "formatters.js": ("formatters.js", "text/javascript; charset=utf-8"),
    "pdf-viewer.js": ("pdf-viewer.js", "text/javascript; charset=utf-8"),
}


class TranslatorHandler(BaseHTTPRequestHandler):
    manager: JobManager

    def _json(self, value: object, status: int = HTTPStatus.OK) -> None:
        payload = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Access-Token, Range")
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _unauthorized(self, parsed, *, head_only: bool = False) -> bool:
        """Reject /api requests without the configured ARXIV_ACCESS_TOKEN; True when rejected."""
        expected = os.environ.get("ARXIV_ACCESS_TOKEN", "")
        if not expected or not parsed.path.startswith("/api/"):
            return False
        supplied = self.headers.get("X-Access-Token") or parse_qs(parsed.query).get("token", [""])[0]
        if hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8")):
            return False
        if head_only:
            self.send_response(HTTPStatus.UNAUTHORIZED)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self._json({"error": "访问令牌无效或未填写"}, HTTPStatus.UNAUTHORIZED)
        return True

    def _send_file(self, path: Path, content_type: str | None = None, allowed_root: Path | None = None, head_only: bool = False) -> None:
        try:
            resolved = path.resolve()
            base = (allowed_root or self.manager.base_dir).resolve()
            if base not in resolved.parents:
                self._json({"error": "文件路径无效"}, HTTPStatus.NOT_FOUND)
                return
        except OSError:
            self._json({"error": "文件路径无效"}, HTTPStatus.NOT_FOUND)
            return
        if not path.is_file():
            self._json({"error": "文件不存在"}, HTTPStatus.NOT_FOUND)
            return
        size = path.stat().st_size
        start, end = 0, size - 1
        status = HTTPStatus.OK
        requested = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", "").strip())
        if requested and (requested.group(1) or requested.group(2)):
            if requested.group(1):
                start = int(requested.group(1))
                end = min(int(requested.group(2)), size - 1) if requested.group(2) else size - 1
            else:
                start = max(size - int(requested.group(2)), 0)
            if start >= size or start > end:
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            status = HTTPStatus.PARTIAL_CONTENT
        self.send_response(status)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Expose-Headers", "Accept-Ranges, Content-Range, Content-Length")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Type", content_type or mimetypes.guess_type(path.name)[0] or "application/octet-stream")
        self.send_header("Content-Length", str(end - start + 1))
        if status == HTTPStatus.PARTIAL_CONTENT:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        if allowed_root is None and "v" not in parse_qs(urlparse(self.path).query):
            # Without a version the same address can change, such as a running job's log.
            self.send_header("Cache-Control", "no-store")
        elif allowed_root is None:
            # Job files are addressed with a ?v= version, so a browser may reuse them; static pages must stay fresh.
            self.send_header("Cache-Control", "private, max-age=86400")
        self.end_headers()
        if head_only:
            return
        remaining = end - start + 1
        with path.open("rb") as stream:
            stream.seek(start)
            while remaining > 0 and (chunk := stream.read(min(1024 * 1024, remaining))):
                self.wfile.write(chunk)
                remaining -= len(chunk)

    @staticmethod
    def _job_files(job) -> dict[str, tuple[str | None, str]]:
        return {
            "pdf": (job.pdf_path, "application/pdf"),
            "view": (job.pdf_path, "application/pdf"),
            "source": (job.source_path, "application/zip"),
            "log": (job.log_path, "text/plain; charset=utf-8"),
        }

    @staticmethod
    def _job_file_path(kind: str, value: str) -> Path:
        path = Path(value)
        # The reading view gets a compressed copy; downloads keep the original PDF.
        return view_pdf(path) if kind == "view" and path.is_file() else path

    def _send_static_asset(self, path: str, *, head_only: bool = False) -> bool:
        asset = STATIC_ASSETS.get(path.lstrip("/"))
        if asset is None:
            return False
        filename, content_type = asset
        self._send_file(STATIC_DIR / filename, content_type, STATIC_DIR, head_only=head_only)
        return True

    def do_OPTIONS(self) -> None:
        self.send_response(HTTPStatus.NO_CONTENT)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Access-Token, Range")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self) -> None:
        parsed = urlparse(self.path)
        if self._unauthorized(parsed, head_only=True):
            return
        path = parsed.path.rstrip("/") or "/"
        if path == "/":
            self._send_file(STATIC_DIR / "index.html", "text/html; charset=utf-8", STATIC_DIR, head_only=True)
            return
        if path == "/compare.html":
            self._send_file(STATIC_DIR / "compare.html", "text/html; charset=utf-8", STATIC_DIR, head_only=True)
            return
        if path == "/reader.html":
            self._send_file(STATIC_DIR / "reader.html", "text/html; charset=utf-8", STATIC_DIR, head_only=True)
            return
        if self._send_static_asset(path, head_only=True):
            return
        parts = path.split("/")
        if len(parts) == 5 and parts[1:3] == ["api", "jobs"]:
            job = self.manager.get(parts[3])
            if job is None:
                self._json({"error": "任务不存在"}, HTTPStatus.NOT_FOUND)
                return
            files = self._job_files(job)
            item = files.get(parts[4])
            if item is None or item[0] is None:
                self._json({"error": "文件尚未生成"}, HTTPStatus.NOT_FOUND)
                return
            self._send_file(self._job_file_path(parts[4], item[0]), item[1], head_only=True)
            return
        self.send_response(HTTPStatus.NOT_FOUND)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if self._unauthorized(parsed):
            return
        path = parsed.path.rstrip("/") or "/"
        if path == "/":
            self._send_file(STATIC_DIR / "index.html", "text/html; charset=utf-8", STATIC_DIR)
            return
        if path == "/healthz":
            self._json({"status": "ok"})
            return
        if path == "/api/status":
            self._json({"codex_cli": self.manager.codex_status()})
            return
        if path == "/compare.html":
            self._send_file(STATIC_DIR / "compare.html", "text/html; charset=utf-8", STATIC_DIR)
            return
        if path == "/reader.html":
            self._send_file(STATIC_DIR / "reader.html", "text/html; charset=utf-8", STATIC_DIR)
            return
        if self._send_static_asset(path):
            return
        if path == "/api/jobs":
            query = parse_qs(parsed.query).get("query", [""])[0]
            jobs = self.manager.list(query)
            self._json({"jobs": [job.to_dict() for job in jobs], "count": len(jobs)})
            return
        parts = path.split("/")
        if len(parts) == 6 and parts[1:3] == ["api", "jobs"] and parts[4] == "page" and re.fullmatch(r"[1-9]\d{0,3}", parts[5]):
            job = self.manager.get(parts[3])
            pdf_path = Path(job.pdf_path) if job and job.pdf_path else None
            preview = page_preview(pdf_path, int(parts[5])) if pdf_path and pdf_path.is_file() else None
            if preview is None:
                self._json({"error": "没有这一页的预览"}, HTTPStatus.NOT_FOUND)
            else:
                self._send_file(preview, "image/png")
            return
        if len(parts) == 4 and parts[1:3] == ["api", "jobs"]:
            job = self.manager.get(parts[3])
            if job is None:
                self._json({"error": "任务不存在"}, HTTPStatus.NOT_FOUND)
            else:
                self._json(job.to_dict())
            return
        if len(parts) == 5 and parts[1:3] == ["api", "jobs"]:
            job = self.manager.get(parts[3])
            if job is None:
                self._json({"error": "任务不存在"}, HTTPStatus.NOT_FOUND)
                return
            files = self._job_files(job)
            item = files.get(parts[4])
            if item is None or item[0] is None:
                self._json({"error": "文件尚未生成"}, HTTPStatus.NOT_FOUND)
                return
            self._send_file(self._job_file_path(parts[4], item[0]), item[1])
            return
        self._json({"error": "路径不存在"}, HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._json({"error": "Content-Length 无效"}, HTTPStatus.BAD_REQUEST)
            return
        if length < 0:
            self._json({"error": "Content-Length 无效"}, HTTPStatus.BAD_REQUEST)
            return
        if length > 64 * 1024:
            self._json({"error": "请求过大"}, HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
            return
        body = self.rfile.read(length)
        try:
            payload = json.loads(body.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._json({"error": "请求必须是 JSON"}, HTTPStatus.BAD_REQUEST)
            return
        if self._unauthorized(parsed):
            return

        if path == "/api/jobs":
            if not isinstance(payload, dict):
                self._json({"error": "请求体必须是 JSON 对象"}, HTTPStatus.BAD_REQUEST)
                return
            source = payload.get("source")
            if not isinstance(source, str) or not source.strip():
                self._json({"error": "缺少 source"}, HTTPStatus.BAD_REQUEST)
                return
            try:
                job = self.manager.create(source, force=bool(payload.get("force", False)))
            except (ValueError, RuntimeError) as exc:
                self._json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            self._json(job.to_dict(), HTTPStatus.ACCEPTED)
            return

        parts = path.split("/")
        if len(parts) == 5 and parts[1:3] == ["api", "jobs"] and parts[4] == "appendix":
            try:
                job = self.manager.translate_appendix(parts[3])
            except KeyError:
                self._json({"error": "任务不存在"}, HTTPStatus.NOT_FOUND)
                return
            except RuntimeError as exc:
                self._json({"error": str(exc)}, HTTPStatus.CONFLICT)
                return
            self._json(job.to_dict(), HTTPStatus.ACCEPTED)
            return
        if len(parts) == 5 and parts[1:3] == ["api", "jobs"] and parts[4] == "retry":
            try:
                job = self.manager.retry(parts[3])
            except KeyError:
                self._json({"error": "任务不存在"}, HTTPStatus.NOT_FOUND)
                return
            except RuntimeError as exc:
                self._json({"error": str(exc)}, HTTPStatus.CONFLICT)
                return
            self._json(job.to_dict(), HTTPStatus.ACCEPTED)
            return
        if len(parts) == 5 and parts[1:3] == ["api", "jobs"] and parts[4] == "recheck":
            try:
                job = self.manager.recheck(parts[3])
            except KeyError:
                self._json({"error": "任务不存在"}, HTTPStatus.NOT_FOUND)
                return
            except RuntimeError as exc:
                self._json({"error": str(exc)}, HTTPStatus.CONFLICT)
                return
            self._json(job.to_dict(), HTTPStatus.ACCEPTED)
            return
        if len(parts) == 5 and parts[1:3] == ["api", "jobs"] and parts[4] == "repair":
            try:
                job = self.manager.repair_compile(parts[3])
            except KeyError:
                self._json({"error": "任务不存在"}, HTTPStatus.NOT_FOUND)
                return
            except RuntimeError as exc:
                self._json({"error": str(exc)}, HTTPStatus.CONFLICT)
                return
            self._json(job.to_dict(), HTTPStatus.ACCEPTED)
            return
        self._json({"error": "路径不存在"}, HTTPStatus.NOT_FOUND)

    def handle(self) -> None:
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError):
            pass  # the browser closed the connection, for example when leaving a PDF page

    def log_message(self, format: str, *args: object) -> None:
        return


def create_server(host: str | None = None, port: int | None = None, manager: JobManager | None = None) -> ThreadingHTTPServer:
    selected_manager = manager or JobManager()
    selected_host = host or os.environ.get("ARXIV_HOST", "127.0.0.1")
    selected_port = int(os.environ.get("ARXIV_PORT", "8000")) if port is None else port
    handler = type("BoundTranslatorHandler", (TranslatorHandler,), {"manager": selected_manager})
    return ThreadingHTTPServer((selected_host, selected_port), handler)


def main() -> None:
    server = create_server()
    server.RequestHandlerClass.manager.start_title_backfill()
    print(f"ArXiv LaTeX Translator listening on http://{server.server_address[0]}:{server.server_address[1]}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
