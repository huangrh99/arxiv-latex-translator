import json
import threading
from http.client import HTTPConnection
from pathlib import Path

from arxiv_latex_translator.app import create_server
from arxiv_latex_translator.pipeline import Job, JobManager


def test_health_and_invalid_job_request(tmp_path: Path) -> None:
    manager = JobManager(tmp_path / "jobs")
    manager._jobs["2401.12345-history"] = Job(
        id="2401.12345-history",
        source="https://arxiv.org/abs/2401.12345",
        arxiv_id="2401.12345",
        status="completed",
    )
    server = create_server("127.0.0.1", 0, manager)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    connection = HTTPConnection("127.0.0.1", server.server_address[1])
    connection.request("GET", "/")
    response = connection.getresponse()
    assert response.status == 200
    assert b"ArXiv LaTeX Translator" in response.read()
    connection.request("GET", "/compare.html")
    response = connection.getresponse()
    assert response.status == 200
    assert b"Arxiv Translation" in response.read()
    for asset in ("/config.js", "/formatters.js", "/pdf-viewer.js"):
        connection.request("GET", asset)
        response = connection.getresponse()
        assert response.status == 200
        assert response.read()
    connection.request("GET", "/healthz")
    response = connection.getresponse()
    assert response.status == 200
    assert json.loads(response.read()) == {"status": "ok"}
    connection.request("GET", "/api/status")
    response = connection.getresponse()
    status_payload = json.loads(response.read())
    assert response.status == 200
    assert status_payload["codex_cli"]["status"] == "checking"
    connection.request("OPTIONS", "/api/jobs", headers={"Origin": "null", "Access-Control-Request-Method": "POST"})
    response = connection.getresponse()
    assert response.status == 204
    assert response.getheader("Access-Control-Allow-Origin") == "*"
    connection.request("GET", "/api/jobs?query=2401.12345")
    response = connection.getresponse()
    payload = json.loads(response.read())
    assert response.status == 200
    assert payload["count"] == 1
    assert payload["jobs"][0]["arxiv_id"] == "2401.12345"
    assert payload["jobs"][0]["original_pdf_url"] == "https://arxiv.org/pdf/2401.12345"
    connection.request("POST", "/api/jobs", body=json.dumps({"source": "bad"}), headers={"Content-Type": "application/json"})
    response = connection.getresponse()
    assert response.status == 400
    connection.request("POST", "/api/jobs", body="[]", headers={"Content-Type": "application/json"})
    response = connection.getresponse()
    assert response.status == 400
    server.shutdown()
    server.server_close()


def test_access_token_protects_api_only(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("ARXIV_ACCESS_TOKEN", "secret-token")
    manager = JobManager(tmp_path / "jobs")
    server = create_server("127.0.0.1", 0, manager)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    connection = HTTPConnection("127.0.0.1", server.server_address[1])

    def status(method: str, path: str, headers: dict[str, str] | None = None, body: str | None = None) -> int:
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        response.read()
        return response.status

    assert status("GET", "/") == 200
    assert status("GET", "/healthz") == 200
    assert status("OPTIONS", "/api/jobs") == 204
    assert status("GET", "/api/status") == 401
    assert status("GET", "/api/jobs?token=wrong") == 401
    assert status("POST", "/api/jobs", body=json.dumps({"source": "bad"})) == 401
    assert status("HEAD", "/api/jobs/missing/pdf") == 401
    assert status("GET", "/api/status?token=secret-token") == 200
    assert status("GET", "/api/jobs?query=&token=secret-token") == 200
    assert status("GET", "/api/jobs", headers={"X-Access-Token": "secret-token"}) == 200
    assert status("POST", "/api/jobs?token=secret-token", body=json.dumps({"source": "bad"})) == 400
    server.shutdown()
    server.server_close()


def _serve(manager: JobManager) -> HTTPConnection:
    server = create_server("127.0.0.1", 0, manager)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return HTTPConnection("127.0.0.1", server.server_address[1])


def _completed_job_with_pdf(tmp_path: Path) -> tuple[JobManager, bytes]:
    manager = JobManager(tmp_path / "jobs")
    artifacts = tmp_path / "jobs" / "2401.12345-pdf" / "artifacts"
    artifacts.mkdir(parents=True)
    body = bytes(range(256)) * 400
    (artifacts / "translated.pdf").write_bytes(body)
    manager._jobs["2401.12345-pdf"] = Job(
        id="2401.12345-pdf",
        source="2401.12345",
        arxiv_id="2401.12345",
        status="completed",
        pdf_path=str(artifacts / "translated.pdf"),
    )
    return manager, body


def test_pdf_supports_range_requests_and_caching(tmp_path: Path) -> None:
    manager, body = _completed_job_with_pdf(tmp_path)
    connection = _serve(manager)

    connection.request("GET", "/api/jobs/2401.12345-pdf/pdf?v=1", headers={"Range": "bytes=100-199"})
    response = connection.getresponse()
    assert response.status == 206
    assert response.read() == body[100:200]
    assert response.getheader("Content-Range") == f"bytes 100-199/{len(body)}"
    assert response.getheader("Accept-Ranges") == "bytes"
    assert "Content-Range" in response.getheader("Access-Control-Expose-Headers")
    assert "max-age" in response.getheader("Cache-Control")

    connection.request("GET", "/api/jobs/2401.12345-pdf/pdf", headers={"Range": "bytes=-50"})
    response = connection.getresponse()
    assert response.status == 206 and response.read() == body[-50:]

    connection.request("GET", "/api/jobs/2401.12345-pdf/pdf", headers={"Range": f"bytes={len(body)}-"})
    response = connection.getresponse()
    response.read()
    assert response.status == 416

    connection.request("GET", "/api/jobs/2401.12345-pdf/pdf")
    response = connection.getresponse()
    assert response.status == 200 and response.read() == body

    connection.request("OPTIONS", "/api/jobs/2401.12345-pdf/pdf", headers={"Access-Control-Request-Headers": "range"})
    response = connection.getresponse()
    response.read()
    assert "Range" in response.getheader("Access-Control-Allow-Headers")


def test_view_pdf_falls_back_to_original(tmp_path: Path, monkeypatch) -> None:
    from arxiv_latex_translator import compiler

    monkeypatch.setattr(compiler, "_ghostscript", lambda: None)
    manager, body = _completed_job_with_pdf(tmp_path)
    assert manager._jobs["2401.12345-pdf"].to_dict()["view_pdf_url"] == "/api/jobs/2401.12345-pdf/view"
    connection = _serve(manager)
    connection.request("GET", "/api/jobs/2401.12345-pdf/view")
    response = connection.getresponse()
    assert response.status == 200 and response.read() == body


def test_log_is_not_cached_and_negative_length_is_rejected(tmp_path: Path) -> None:
    manager, _ = _completed_job_with_pdf(tmp_path)
    connection = _serve(manager)
    connection.request("GET", "/api/jobs/2401.12345-pdf/pdf")
    response = connection.getresponse()
    response.read()
    assert response.getheader("Cache-Control") == "no-store"

    connection = _serve(manager)
    connection.putrequest("POST", "/api/jobs")
    connection.putheader("Content-Length", "-1")
    connection.endheaders()
    assert connection.getresponse().status == 400


def test_page_preview_is_rendered_once(tmp_path: Path, monkeypatch) -> None:
    import subprocess

    from arxiv_latex_translator import compiler

    runs = []

    def fake_run(command, **kwargs):
        runs.append(command)
        if "-dFirstPage=2" in command:
            output = next(part for part in command if part.startswith("-sOutputFile=")).split("=", 1)[1]
            Path(output).write_bytes(b"png")
        return subprocess.CompletedProcess(command, 0, b"", b"")

    monkeypatch.setattr(compiler, "_ghostscript", lambda: "gs")
    monkeypatch.setattr(compiler.subprocess, "run", fake_run)
    manager, _ = _completed_job_with_pdf(tmp_path)
    connection = _serve(manager)
    for _ in range(2):
        connection.request("GET", "/api/jobs/2401.12345-pdf/page/2?v=1")
        response = connection.getresponse()
        assert response.status == 200 and response.read() == b"png"
    assert len(runs) == 1
    for path in ("page/999", "page/0", "page/x"):
        connection.request("GET", f"/api/jobs/2401.12345-pdf/{path}")
        response = connection.getresponse()
        response.read()
        assert response.status == 404
