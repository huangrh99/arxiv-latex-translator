"""LaTeX compilation with bounded subprocess execution."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
import re


@dataclass(frozen=True)
class CompileResult:
    command: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str
    pdf_path: Path | None
    duration_seconds: float


def compiler_command(root: Path) -> list[str]:
    configured = os.environ.get("LATEX_COMMAND", "").strip()
    if configured:
        command = shlex.split(configured)
    elif shutil.which("latexmk"):
        command = ["latexmk", "-xelatex"]
    elif shutil.which("xelatex"):
        command = ["xelatex"]
    elif shutil.which("tectonic"):
        command = ["tectonic"]
    else:
        raise RuntimeError("没有找到 latexmk、xelatex 或 tectonic，请安装 LaTeX 工具链")
    if Path(command[0]).name == "tectonic":
        command.extend(["--keep-logs", root.name])
        return command
    if "-no-shell-escape" not in command:
        command.append("-no-shell-escape")
    command.extend(["-interaction=nonstopmode", "-halt-on-error", "-file-line-error"])
    if command[0].endswith("latexmk"):
        command.append(root.name)
    else:
        command.append(root.name)
    return command


_DRIVER_OPTIONS = {"pdftex", "dvips", "dvipdfm", "dvipdfmx", "xdvi", "vtex"}
_MICROTYPE_HOOK = (
    "\\ifdefined\\AddToHook\\AddToHook{package/microtype/after}"
    "{\\microtypesetup{activate=false}\\renewcommand\\DisableLigatures[2][]{}}\\fi\n"
)


# pdfTeX-only primitives; under XeTeX they are undefined or make hyperref pick the pdfTeX driver.
_PDFTEX_SETTING_RE = re.compile(
    r"^[ \t]*\\pdf(?:output|minorversion|majorversion|compresslevel|objcompresslevel|inclusionerrorlevel|suppresswarningpagegroup)"
    r"[ \t]*=?[ \t]*\d+[ \t]*\n?",
    re.M,
)


def _drop_driver_options(text: str) -> str:
    """Remove pdfTeX/dvips driver options, which make hyperref or graphicx fail under XeLaTeX."""

    def clean(match: re.Match[str]) -> str:
        options = [option for option in match.group(2).split(",") if option.strip() and option.strip() not in _DRIVER_OPTIONS]
        return match.group(1) + (f"[{','.join(options)}]" if options else "") + match.group(3)

    return re.sub(r"(\\(?:documentclass|usepackage|RequirePackage))\[([^\]]*)\](\s*\{)", clean, text)


def _use_prebuilt_bibliography(root: Path, text: str) -> str:
    """Use the shipped <root>.bbl instead of running BibTeX, as arXiv itself does.

    arXiv never runs BibTeX, so the shipped .bbl is what its PDF used. Running BibTeX
    without the .bib would empty it, and Tectonic's BibTeX can crash on some databases.
    """

    prebuilt = root.with_suffix(".bbl")
    if not prebuilt.is_file():
        return text

    return re.sub(r"\\bibliography\{[^}]*\}", lambda _match: f"\\input{{{prebuilt.name}}}", text)


def _prepare_for_xelatex(root: Path) -> None:
    """Adjust pdfTeX-specific source so it compiles with XeLaTeX or Tectonic."""

    # The paper's own classes and packages can set \pdfoutput or load hyperref with [pdftex] too.
    others = (candidate for pattern in ("*.tex", "*.cls", "*.sty") for candidate in root.parent.rglob(pattern))
    for path in [root, *sorted(candidate for candidate in others if candidate != root)]:
        # .tex files are already UTF-8; latin-1 round-trips the bytes of shipped .cls/.sty exactly.
        encoding = "utf-8" if path.suffix == ".tex" else "latin-1"
        text = path.read_text(encoding=encoding, errors="replace")
        updated = _PDFTEX_SETTING_RE.sub("", _drop_driver_options(text))
        if path.suffix == ".tex":
            updated = _use_prebuilt_bibliography(root, updated)
        if path == root and _MICROTYPE_HOOK not in updated:
            match = re.search(r"\\documentclass\b", updated)
            if match:
                # microtype may be loaded by the class itself, so register the hook before
                # \\documentclass; its letterspacing and \\DisableLigatures only work with pdfTeX.
                updated = updated[: match.start()] + _MICROTYPE_HOOK + updated[match.start() :]
        if updated != text:
            path.write_text(updated, encoding=encoding)


def _ensure_cjk_support(root: Path) -> bool:
    text = root.read_text(encoding="utf-8", errors="replace")
    source_files = [root, *sorted(path for path in root.parent.rglob("*.tex") if path != root)]
    has_cjk = any(
        re.search(r"[\u3400-\u9fff]", path.read_text(encoding="utf-8", errors="replace"))
        for path in source_files
    )
    if not has_cjk:
        return False
    has_ctex = bool(re.search(r"\\usepackage(?:\[[^]]*\])?\{ctex\}", text) or re.search(r"\\documentclass(?:\[[^]]*\])?\{ctex", text))
    has_xecjk = bool(re.search(r"\\usepackage(?:\[[^]]*\])?\{xeCJK\}", text))
    updated = text
    if not has_ctex and not has_xecjk:
        match = re.search(r"\\documentclass(?:\[[^]]*\])?\{[^}]+\}", updated)
        if not match:
            raise RuntimeError("包含中文内容但找不到 documentclass，无法注入 CJK 支持")
        support = "\n\\usepackage{xeCJK}\n\\setCJKmainfont{Songti SC}\n"
        updated = updated[: match.end()] + support + updated[match.end() :]
    elif not has_ctex and "\\setCJKmainfont" not in updated:
        match = re.search(r"\\usepackage(?:\[[^]]*\])?\{xeCJK\}", updated)
        if match:
            updated = updated[: match.end()] + "\n\\setCJKmainfont{Songti SC}" + updated[match.end() :]
    if re.search(r"\\usepackage(?:\[[^]]*\])?\{microtype\}", updated) and "\\microtypesetup{activate=false}" not in updated:
        match = re.search(r"\\usepackage(?:\[[^]]*\])?\{microtype\}[^\n]*\n?", updated)
        if match:
            updated = updated[: match.end()] + "\\microtypesetup{activate=false}\n" + updated[match.end() :]
    if updated != text:
        root.write_text(updated, encoding="utf-8")
    return True


def compile_latex(root: Path, artifact_dir: Path) -> CompileResult:
    _prepare_for_xelatex(root)
    has_cjk = _ensure_cjk_support(root)
    command = compiler_command(root)
    if has_cjk and "pdflatex" in Path(command[0]).name.lower():
        raise RuntimeError("包含中文内容时需要使用 XeLaTeX 或 LuaLaTeX 编译器")
    timeout = float(os.environ.get("LATEX_TIMEOUT_SECONDS", "300"))
    started = time.monotonic()
    try:
        completed = subprocess.run(
            command,
            cwd=str(root.parent),
            text=True,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
        returncode = completed.returncode
        stdout = completed.stdout or ""
        stderr = completed.stderr or ""
    except subprocess.TimeoutExpired as exc:
        returncode = 124
        stdout = (exc.stdout or b"").decode(errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        timeout_stderr = (exc.stderr or b"").decode(errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        stderr = timeout_stderr + f"\nLaTeX 编译超时（{timeout:.0f} 秒）"
    duration = time.monotonic() - started
    produced_pdf = root.with_suffix(".pdf")
    pdf_path: Path | None = None
    if returncode == 0 and produced_pdf.exists():
        artifact_dir.mkdir(parents=True, exist_ok=True)
        pdf_path = artifact_dir / "translated.pdf"
        shutil.copy2(produced_pdf, pdf_path)
    return CompileResult(tuple(command), returncode, stdout, stderr, pdf_path, duration)


_view_lock = threading.Lock()


def _ghostscript() -> str | None:
    return shutil.which("gs") or next((path for path in ("/opt/homebrew/bin/gs", "/usr/local/bin/gs") if Path(path).is_file()), None)


def view_pdf(pdf_path: Path) -> Path:
    """Return a smaller copy of ``pdf_path`` for in-browser reading, creating it on first use.

    Images are downsampled to 150 dpi while text and vector graphics stay intact, and the
    result is linearized so a viewer can show the first page early. Falls back to the
    original when Ghostscript is unavailable; when the copy would be larger, the view is a copy of
    the original so the decision is cached.
    """

    view_path = pdf_path.with_name(f"{pdf_path.stem}-view.pdf")
    with _view_lock:
        if view_path.is_file() and view_path.stat().st_mtime >= pdf_path.stat().st_mtime:
            return view_path
        gs = _ghostscript()
        if gs is None:
            return pdf_path
        temporary = view_path.with_suffix(".tmp.pdf")
        command = [
            gs,
            "-sDEVICE=pdfwrite",
            "-dCompatibilityLevel=1.5",
            "-dPDFSETTINGS=/ebook",
            "-dDetectDuplicateImages=true",
            "-dFastWebView=true",
            "-dNOPAUSE",
            "-dBATCH",
            "-dQUIET",
            f"-sOutputFile={temporary}",
            str(pdf_path),
        ]
        try:
            completed = subprocess.run(command, capture_output=True, timeout=float(os.environ.get("ARXIV_VIEW_PDF_TIMEOUT_SECONDS", "180")), check=False)
            usable = completed.returncode == 0 and temporary.is_file() and temporary.stat().st_size < pdf_path.stat().st_size
        except (OSError, subprocess.TimeoutExpired):
            usable = False
        if usable:
            os.replace(temporary, view_path)
        else:
            # Remember that this PDF does not compress, so later requests do not rerun Ghostscript.
            temporary.unlink(missing_ok=True)
            shutil.copyfile(pdf_path, view_path)
        source_mtime = pdf_path.stat().st_mtime
        if view_path.stat().st_mtime < source_mtime:
            os.utime(view_path, (source_mtime, source_mtime))
        return view_path
