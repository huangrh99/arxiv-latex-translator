"""LaTeX compilation with bounded subprocess execution."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import threading
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
import re

from .latex import _read_balanced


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
# arXiv ignores subcaption's complaint about subfigure and subfig; here it would stop the build.
_SUBCAPTION_HOOK = (
    "\\ifdefined\\AddToHook\\AddToHook{package/subcaption/before}{\\let\\savedPackageError\\PackageError"
    "\\expandafter\\let\\expandafter\\PackageError\\csname @gobblethree\\endcsname}"
    "\\AddToHook{package/subcaption/after}{\\let\\PackageError\\savedPackageError}\\fi\n"
)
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

    # microtype's tracking only exists in pdfTeX and stops the build; the hook turns the rest off anyway.
    text = re.sub(r"(\\(?:usepackage|RequirePackage))\s*\[[^\]]*\](\s*\{microtype\})", r"\1\2", text)
    return re.sub(r"(\\(?:documentclass|usepackage|RequirePackage))\[([^\]]*)\](\s*\{)", clean, text)


def _use_prebuilt_bibliography(root: Path, text: str) -> str:
    """Use the shipped <root>.bbl instead of running BibTeX, as arXiv itself does.

    arXiv never runs BibTeX, so the shipped .bbl is what its PDF used. Running BibTeX
    without the .bib would empty it, and Tectonic's BibTeX can crash on some databases.
    """

    prebuilt = root.with_suffix(".bbl")
    if not prebuilt.is_file():
        if "\\begin{thebibliography}" in text and not any(root.parent.rglob("*.bib")):
            return re.sub(r"\\bibliography\{[^}]*\}", "", text)  # the references are already in the file
        return text

    return re.sub(r"\\bibliography\{[^}]*\}", lambda _match: f"\\input{{{prebuilt.name}}}", text)


_FONTSPEC_OPTIONS = "\\PassOptionsToPackage{no-math}{fontspec}\n"


def _pass_package_options(text: str, directory: Path) -> str:
    """Give packages that the class or xeCJK loads first the options they need, before \\documentclass."""

    document = re.search(r"\\documentclass\b", text)
    if not document:
        return text
    lines = []
    options = [
        option.strip()
        for source in [text, *(path.read_text(encoding="latin-1") for path in sorted(directory.rglob("*.tex")))]
        for match in re.finditer(r"\\(?:usepackage|RequirePackage)\s*\[([^\]]*)\]\s*\{xcolor\}", source)
        for option in match.group(1).split(",")
        if option.strip()
    ]
    if options:
        # A style may load xcolor without options first; the later \\usepackage[table]{xcolor} then clashes.
        lines.append(f"\\PassOptionsToPackage{{{','.join(dict.fromkeys(options))}}}{{xcolor}}\n")
    if not re.search(r"\{(?:fontspec|unicode-math|mathspec)\}", text):
        # xeCJK loads fontspec, which would replace the math fonts a pdfTeX paper set up itself.
        lines.append(_FONTSPEC_OPTIONS)
    prefix = "".join(line for line in lines if line not in text)
    return text[: document.start()] + prefix + text[document.start() :]


_LATEX209_CLASS_OPTION_RE = re.compile(r"\d+pt|(?:a4|a5|b5|letter|legal)paper|(?:one|two)(?:side|column)|draft|final|leqno|fleqn|titlepage")


def _modernize_documentstyle(text: str) -> str:
    """Turn LaTeX 2.09's \\documentstyle into \\documentclass; its compatibility mode rejects \\usepackage."""

    def replace(match: re.Match[str]) -> str:
        options = [option.strip() for option in (match.group(1) or "").split(",") if option.strip()]
        class_options = [option for option in options if _LATEX209_CLASS_OPTION_RE.fullmatch(option)]
        packages = [option for option in options if option not in class_options]
        result = "\\documentclass" + (f"[{','.join(class_options)}]" if class_options else "") + f"{{{match.group(2).strip()}}}"
        return result + "".join(f"\n\\usepackage{{{package}}}" for package in packages)

    return re.sub(r"^[ \t]*\\documentstyle\s*(?:\[([^\]]*)\])?\s*\{([^}]*)\}", replace, text, count=1, flags=re.M)


def _drop_packages(text: str, names: set[str], replacement: str = "") -> str:
    """Remove ``names`` from \\usepackage lists, putting ``replacement`` where they were loaded."""

    def clean(match: re.Match[str]) -> str:
        packages = [package.strip() for package in match.group(3).split(",") if package.strip()]
        kept = [package for package in packages if package not in names]
        if len(kept) == len(packages):
            return match.group(0)
        remaining = f"{match.group(1)}{match.group(2) or ''}{{{','.join(kept)}}}" if kept else ""
        return remaining + replacement

    return re.sub(r"(\\(?:usepackage|RequirePackage))\s*(\[[^\]]*\])?\s*\{([^}]*)\}", clean, text)


# bbm only exists as bitmap fonts, which Tectonic cannot embed; dsfont draws the same symbols.
_BBM_REPLACEMENT = "\\RequirePackage{dsfont}\\providecommand\\mathbbm[1]{\\mathds{#1}}\\providecommand\\mathbbmss[1]{\\mathds{#1}}"
# xeCJK replaces the pdfTeX CJK packages, so their environments only need to pass the text through.
_CJK_REPLACEMENT = (
    "\\makeatletter\\@ifundefined{CJK*}{\\newenvironment{CJK}[3][]{}{}\\newenvironment{CJK*}[3][]{}{}}{}\\makeatother"
    "\\providecommand\\CJKtilde{}"
)


# pdfTeX settings that XeTeX lacks. \\pdfoutput and \\pdftexversion stay undefined: packages use them to detect pdfTeX.
_PDFTEX_DEFINITIONS = (
    "".join(
        f"\\ifdefined\\{name}\\else\\newcount\\{name}\\fi"
        for name in ("pdfinfoomitdate", "pdfsuppressptexinfo", "pdfgentounicode", "pdfadjustspacing", "pdfprotrudechars", "pdfobjcompresslevel")
    )
    + "\\providecommand\\pdftrailerid[1]{}\\providecommand\\pdfinfo[1]{}\\providecommand\\DeclareUnicodeCharacter[2]{}\n"
)
# With its .bbl shipped, biblatex does not need Biber; its request file makes Tectonic run Biber anyway.
_BIBLATEX_HOOK = "\\ifdefined\\AddToHook\\AddToHook{package/biblatex/after}{\\renewcommand\\logrequest[2][]{}}\\fi\n"


def _use_bibtex_for_biblatex(text: str) -> str:
    return re.sub(r"(\bbackend\s*=\s*)biber\b", r"\1bibtex", text)


_ACCENT_COMMANDS = {
    "\u0300": "`", "\u0301": "'", "\u0302": "^", "\u0303": "~", "\u0304": "=", "\u0306": "u", "\u0307": ".",
    "\u0308": '"', "\u030a": "r", "\u030b": "H", "\u030c": "v", "\u0323": "d", "\u0326": "c", "\u0327": "c", "\u0328": "k",
}  # fmt: skip
_SPECIAL_LETTERS = {
    "\u0131": "{\\i}", "\u0141": "{\\L}", "\u0142": "{\\l}", "\u0152": "{\\OE}", "\u0153": "{\\oe}",
    "\u2010": "-", "\u2011": "-", "\u2020": "{\\dag}", "\u2021": "{\\ddag}",
}  # fmt: skip
_KEY_OR_LETTER_RE = re.compile(
    r"\\(?:\w*cite\w*|\w*ref|label|bibitem|includegraphics|input|include|newunicodechar|DeclareUnicodeCharacter)\*?(?:\[[^\]]*\])*\{[^{}]*\}|[\u0100-\u024f\u2010\u2011\u2020\u2021]"
)


def _letters_to_commands(text: str) -> str:
    """Write accented letters as LaTeX commands: pdfTeX-era 8-bit fonts have no glyph for them under XeTeX."""

    def replace(match: re.Match[str]) -> str:
        char = match.group(0)
        if len(char) > 1:
            return char
        if char in _SPECIAL_LETTERS:
            return _SPECIAL_LETTERS[char]
        parts = unicodedata.normalize("NFD", char)
        if len(parts) == 2 and parts[1] in _ACCENT_COMMANDS:
            return f"{{\\{_ACCENT_COMMANDS[parts[1]]}{{{parts[0]}}}}}"
        return char

    # Curly apostrophes and dashes inside English words are missing from those fonts too.
    text = re.sub(r"(?<=[A-Za-z])\u2019(?=[A-Za-z])", "'", text)
    text = re.sub(r"(?<=[A-Za-z0-9])\u2013(?=[A-Za-z0-9])", "--", text)
    return _KEY_OR_LETTER_RE.sub(replace, text)


def _replace_unsupported_packages(text: str) -> str:
    # XeTeX reads UTF-8 natively, and refuses other input encodings.
    text = _drop_packages(text, {"inputenc"})
    # Old ACL styles abort when this patch does not fit the current LaTeX, which no longer needs it.
    text = text.replace("{\\errmessage{\\noexpand patch failed}}", "{}")
    # The AAAI style accepts nothing but pdfTeX, although it works with XeTeX.
    text = re.sub(r"\\RequirePDFTeX(?![A-Za-z])", "", text)
    text = _drop_packages(text, {"shuffle"}, "\\providecommand\\shuffle{{\\mathbin{\\sqcup\\mkern-3mu\\sqcup}}}")
    # bmpsize refuses to load outside pdfTeX, and XeTeX reads bitmap sizes itself.
    text = _drop_packages(text, {"bmpsize"})
    # ifsym is bitmap-only like bbm; papers use it for the envelope of the corresponding author.
    text = _drop_packages(text, {"ifsym"}, "\\RequirePackage{pifont}\\providecommand\\Letter{\\ding{41}}")
    text = _drop_packages(text, {"bbm"}, _BBM_REPLACEMENT)
    text = _drop_packages(text, {"CJK", "CJKutf8"}, _CJK_REPLACEMENT)
    return text


def _convert_eps_figures(directory: Path) -> set[str]:
    """Convert EPS figures to PDF, which Tectonic needs; return the names (without suffix) that have a PDF."""

    converted = set()
    gs = _ghostscript()
    for path in sorted(candidate for pattern in ("*.eps", "*.epsi", "*.ps", "*.EPS") for candidate in directory.rglob(pattern)):
        target = path.with_suffix(".pdf")
        if not target.is_file() and gs is not None:
            temporary = target.with_suffix(".tmp.pdf")
            command = [gs, "-q", "-dSAFER", "-dNOPAUSE", "-dBATCH", "-dEPSCrop", "-dAutoRotatePages=/None", "-sDEVICE=pdfwrite"]
            try:
                completed = subprocess.run(
                    [*command, f"-sOutputFile={temporary}", str(path)], capture_output=True, stdin=subprocess.DEVNULL, timeout=120, check=False
                )
                if completed.returncode == 0 and temporary.is_file():
                    os.replace(temporary, target)
            except (OSError, subprocess.TimeoutExpired):
                pass
            temporary.unlink(missing_ok=True)
        if target.is_file():
            converted.add(path.name)
    return converted


def _join_header_paragraphs(text: str) -> str:
    """Remove empty lines from header definitions; Tectonic's older fancyhdr stops at them."""

    result, cursor = [], 0
    for match in re.finditer(r"\\fancy(?:head|foot|hf)\s*(?:\[[^\]]*\])?\s*(?=\{)", text):
        if match.end() < cursor:
            continue
        end = _read_balanced(text, match.end())
        result += [text[cursor : match.end()], re.sub(r"\n(?:[ \t]*(?:%[^\n]*)?\n)+", "\n", text[match.end() : end])]
        cursor = end
    return "".join(result) + text[cursor:]


def _use_shipped_fonts(text: str, directory: Path) -> str:
    """Load the paper's own TrueType fonts directly; pdfTeX's font map for them does not exist in XeTeX."""

    def replace(match: re.Match[str]) -> str:
        for suffix in (".ttf", ".otf"):
            if (directory / (match.group(2) + suffix)).is_file():
                return f'{match.group(1)}"[{match.group(2)}{suffix}]"'
        return match.group(0)

    return re.sub(r"(<->\s*)([\w./-]+)(?=\s*\})", replace, text)


def _add_elsevier_icons(root: Path, text: str) -> None:
    """Elsevier's cas classes print contact icons that Tectonic does not have; use blank ones."""

    if not re.search(r"\\documentclass\s*(?:\[[^\]]*\])?\s*\{cas-(?:sc|dc)\}", text):
        return
    gs = _ghostscript()
    for name in ("email", "url", "facebook", "twitter", "linkedin", "gplus"):
        icon = root.parent / "thumbnails" / f"cas-{name}.jpeg"
        if gs is None or icon.exists():
            continue
        icon.parent.mkdir(exist_ok=True)
        command = [gs, "-q", "-dSAFER", "-dNOPAUSE", "-dBATCH", "-sDEVICE=jpeg", "-g8x8", f"-sOutputFile={icon}", "-c", "showpage"]
        try:
            subprocess.run(command, capture_output=True, stdin=subprocess.DEVNULL, timeout=30, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return


def _use_converted_figures(text: str, converted: set[str]) -> str:
    def replace(match: re.Match[str]) -> str:
        if match.group(1).rsplit("/", 1)[-1] + match.group(2) not in converted:
            return match.group(0)
        return match.group(1) + ".pdf"

    return re.sub(r"([^\s{}\[\],=]+)(\.(?:epsi?|ps|EPS))(?=\s*[},\]])", replace, text)


def _prepare_for_xelatex(root: Path) -> None:
    """Adjust pdfTeX-specific source so it compiles with XeLaTeX or Tectonic."""

    # The paper's own classes and packages can set \pdfoutput or load hyperref with [pdftex] too.
    others = (candidate for pattern in ("*.tex", "*.cls", "*.sty", "*.fd") for candidate in root.parent.rglob(pattern))
    converted = _convert_eps_figures(root.parent)
    _add_elsevier_icons(root, root.read_text(encoding="utf-8", errors="replace"))
    for path in [root, *sorted(candidate for candidate in others if candidate != root)]:
        # .tex files are already UTF-8; latin-1 round-trips the bytes of shipped .cls/.sty exactly.
        encoding = "utf-8" if path.suffix == ".tex" else "latin-1"
        text = path.read_text(encoding=encoding, errors="replace")
        updated = _modernize_documentstyle(text) if path == root else text
        updated = _replace_unsupported_packages(_PDFTEX_SETTING_RE.sub("", _drop_driver_options(updated)))
        updated = _join_header_paragraphs(_use_shipped_fonts(updated, root.parent))
        if path.suffix == ".tex":
            # The px unit is pdfTeX-only; there 1px equals 1bp.
            updated = _letters_to_commands(_use_converted_figures(updated, converted))
            updated = re.sub(
                r"\\includegraphics\*?\s*\[[^\]]*\]", lambda match: re.sub(r"(\d)px\b", r"\1bp", match.group(0)), updated
            )
            updated = re.sub(r"([{\[]\s*-?\d*\.?\d+)\s*px(?=\s*[}\]])", r"\1bp", updated)
            if not root.with_suffix(".bbl").is_file():
                updated = _use_bibtex_for_biblatex(updated)
            updated = _use_prebuilt_bibliography(root, updated)
        if path == root and _PDFTEX_DEFINITIONS not in updated:
            updated = updated.replace("\\documentclass", _PDFTEX_DEFINITIONS + _SUBCAPTION_HOOK + "\\documentclass", 1)
        if path == root and _MICROTYPE_HOOK not in updated:
            match = re.search(r"\\documentclass\b", updated)
            if match:
                # microtype may be loaded by the class itself, so register the hook before
                # \\documentclass; its letterspacing and \\DisableLigatures only work with pdfTeX.
                updated = updated[: match.start()] + _MICROTYPE_HOOK + updated[match.start() :]
            if root.with_suffix(".bbl").is_file() and _BIBLATEX_HOOK not in updated:
                updated = updated.replace("\\documentclass", _BIBLATEX_HOOK + "\\documentclass", 1)
        if path == root:
            updated = _pass_package_options(updated, root.parent)
        if updated != text:
            path.write_text(updated, encoding=encoding)
    for path in root.parent.rglob("*.bib"):
        text = path.read_text(encoding="latin-1")
        # An empty name ("A and and B") crashes Tectonic's BibTeX.
        updated = re.sub(r"(?<=\s)and(?:\s+and)+(?=\s)", "and", text)
        if updated != text:
            path.write_text(updated, encoding="latin-1")
    for path in (candidate for pattern in ("*.bib", "*.bbl") for candidate in root.parent.rglob(pattern)):
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        updated = _letters_to_commands(text)
        if "biblatex bbl format version 3.3" in updated:
            # Tectonic's biblatex reads format 3.2; 3.3 only adds fields and a longer list name.
            updated = updated.replace("biblatex bbl format version 3.3", "biblatex bbl format version 3.2")
            updated = re.sub(r"(\\datalist\[\w+\]\{[^{}]*/global/global)/global\}", r"\1}", updated)
        if updated != text:
            path.write_text(updated, encoding="utf-8")


def _ensure_cjk_support(root: Path) -> bool:
    text = root.read_text(encoding="utf-8", errors="replace")
    source_files = [root, *sorted(path for path in root.parent.rglob("*.tex") if path != root)]
    texts = [path.read_text(encoding="utf-8", errors="replace") for path in source_files]
    has_cjk = any(re.search(r"[\u3400-\u9fff]", source) for source in texts)
    has_hangul = any(re.search(r"[\uac00-\ud7a3]", source) for source in texts)
    if not has_cjk:
        return False
    has_ctex = bool(re.search(r"\\usepackage(?:\[[^]]*\])?\{ctex\}", text) or re.search(r"\\documentclass(?:\[[^]]*\])?\{ctex", text))
    has_xecjk = bool(re.search(r"\\usepackage(?:\[[^]]*\])?\{xeCJK\}", text))
    updated = text
    if not has_ctex and not has_xecjk:
        match = re.search(r"\\documentclass(?:\[[^]]*\])?\{[^}]+\}", updated)
        if not match:
            raise RuntimeError("包含中文内容但找不到 documentclass，无法注入 CJK 支持")
        # Font packages such as XCharter set default font features that make Songti SC impossible to find.
        support = "\n\\usepackage{xeCJK}\n\\defaultfontfeatures{}\n\\setCJKmainfont{Songti SC}\n"
        if has_hangul:
            support += "\\xeCJKsetup{AutoFallBack=true}\\setCJKfallbackfamilyfont{rm}{Apple SD Gothic Neo}\n"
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


def compile_latex(root: Path, artifact_dir: Path, *, ignore_errors: bool = False) -> CompileResult:
    """Compile ``root``; with ``ignore_errors`` (Tectonic only) get a PDF past LaTeX errors, as arXiv itself does."""

    _prepare_for_xelatex(root)
    has_cjk = _ensure_cjk_support(root)
    command = compiler_command(root)
    if ignore_errors and Path(command[0]).name == "tectonic":
        command[-1:-1] = ["-Z", "continue-on-errors"]
    if has_cjk and "pdflatex" in Path(command[0]).name.lower():
        raise RuntimeError("包含中文内容时需要使用 XeLaTeX 或 LuaLaTeX 编译器")
    timeout = float(os.environ.get("LATEX_TIMEOUT_SECONDS", "300"))
    started = time.monotonic()
    try:
        completed = subprocess.run(
            command,
            cwd=str(root.parent),
            text=True,
            encoding="utf-8",
            errors="replace",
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
        temporary = artifact_dir / "translated.pdf.tmp"
        shutil.copy2(produced_pdf, temporary)
        os.replace(temporary, pdf_path)  # a reader never sees a half-written PDF
    return CompileResult(tuple(command), returncode, stdout, stderr, pdf_path, duration)


_view_lock = threading.Lock()


def _ghostscript() -> str | None:
    return shutil.which("gs") or next((path for path in ("/opt/homebrew/bin/gs", "/usr/local/bin/gs") if Path(path).is_file()), None)


_preview_lock = threading.Lock()


def page_preview(pdf_path: Path, page: int) -> Path | None:
    """Return a small grayscale image of one page, shown while the PDF is still downloading."""

    preview_path = pdf_path.with_name(f"{pdf_path.stem}-page{page}.png")
    with _preview_lock:
        source_mtime = int(pdf_path.stat().st_mtime)
        if preview_path.is_file() and int(preview_path.stat().st_mtime) == source_mtime:
            return preview_path
        gs = _ghostscript()
        if gs is None:
            return None
        temporary = preview_path.with_suffix(".tmp.png")
        command = [gs, "-q", "-dSAFER", "-dNOPAUSE", "-dBATCH", "-sDEVICE=pnggray", "-r110", "-dTextAlphaBits=2"]
        command += [f"-dFirstPage={page}", f"-dLastPage={page}", f"-sOutputFile={temporary}", str(pdf_path)]
        try:
            completed = subprocess.run(command, capture_output=True, stdin=subprocess.DEVNULL, timeout=30, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return None
        if completed.returncode != 0 or not temporary.is_file():
            return None
        os.utime(temporary, (source_mtime, source_mtime))
        os.replace(temporary, preview_path)
        return preview_path


def view_pdf(pdf_path: Path) -> Path:
    """Return a smaller copy of ``pdf_path`` for in-browser reading, creating it on first use.

    Images are downsampled to 150 dpi while text and vector graphics stay intact. Page objects go
    into object streams (not a linearized file): PDF.js checks the last page when opening a file,
    and with the page objects spread out it would read almost everything first. Falls back to the
    original when Ghostscript is unavailable; when the copy would be larger, the view is a copy of
    the original so the decision is cached.
    """

    view_path = pdf_path.with_name(f"{pdf_path.stem}-view.pdf")
    with _view_lock:
        # The view carries the mtime of the PDF it was made from, so a newer PDF always replaces it.
        source_mtime = int(pdf_path.stat().st_mtime)
        if view_path.is_file() and int(view_path.stat().st_mtime) == source_mtime:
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
        os.utime(view_path, (source_mtime, source_mtime))
        return view_path
