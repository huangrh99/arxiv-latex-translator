import subprocess
from pathlib import Path

from arxiv_latex_translator.compiler import _ensure_cjk_support, compile_latex, compiler_command
from arxiv_latex_translator.translator import CodexConfig, CodexCliTranslator, _summarize_cli_failure, build_codex_command, build_codex_repair_command


def test_codex_command_is_non_interactive_and_read_only() -> None:
    command = build_codex_command(CodexConfig(model="gpt-test", profile="local"))
    assert command[:2] == ["codex", "exec"]
    assert "--sandbox" in command
    assert "read-only" in command
    assert "model_reasoning_effort=\"medium\"" in command
    assert command[-1] == "-"


def test_codex_translator_switches_to_fallback_model() -> None:
    translator = CodexCliTranslator(CodexConfig(model="primary", fallback_model="fallback"))
    assert translator.use_fallback_model() is True
    assert translator.config.model == "fallback"
    assert translator.use_fallback_model() is False


def test_codex_repair_command_is_workspace_scoped() -> None:
    command = build_codex_repair_command(CodexConfig(model="gpt-test"))
    assert command[:2] == ["codex", "exec"]
    assert command[command.index("--sandbox") + 1] == "workspace-write"
    assert "--ephemeral" in command
    assert command[-1] == "-"


def test_codex_adapter_uses_injected_runner() -> None:
    seen = {}

    def runner(command, **kwargs):
        seen["command"] = command
        seen["input"] = kwargs["input"]
        return subprocess.CompletedProcess(
            command,
            0,
            '{"type":"item.completed","item":{"type":"agent_message","text":"translated"}}\n'
            '{"type":"turn.completed","usage":{"input_tokens":12,"cached_input_tokens":4,"output_tokens":7,"reasoning_output_tokens":2}}\n',
            "",
        )

    translator = CodexCliTranslator(CodexConfig(), runner=runner)
    assert translator.translate("prompt") == "translated"
    assert seen["input"] == "prompt"
    assert translator.last_usage.input_tokens == 12
    assert translator.last_usage.cached_input_tokens == 4
    assert translator.last_usage.output_tokens == 7
    assert translator.total_usage.total_tokens == 19


def test_codex_calls_share_one_limit_across_jobs(monkeypatch) -> None:
    import threading
    import time

    monkeypatch.setenv("CODEX_MAX_CONCURRENT_CALLS", "2")
    lock = threading.Lock()
    running = {"now": 0, "peak": 0}

    def runner(command, **kwargs):
        with lock:
            running["now"] += 1
            running["peak"] = max(running["peak"], running["now"])
        time.sleep(0.05)
        with lock:
            running["now"] -= 1
        return subprocess.CompletedProcess(command, 0, '{"type":"item.completed","item":{"type":"agent_message","text":"ok"}}\n', "")

    # Separate translators stand for separate jobs translating at the same time.
    threads = [threading.Thread(target=CodexCliTranslator(CodexConfig(), runner=runner).translate, args=("p",)) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert running["peak"] == 2


def test_codex_failure_summarizes_nested_json_error() -> None:
    output = '{"type":"turn.failed","error":{"message":"{\\"detail\\":\\"model unavailable\\",\\"error\\":{\\"message\\":\\"Selected model is at capacity.\\"}}"}}'
    assert _summarize_cli_failure(output) == "Selected model is at capacity."


def test_compiler_command_disables_shell_escape(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LATEX_COMMAND", "latexmk -xelatex")
    command = compiler_command(tmp_path / "main.tex")
    assert "-no-shell-escape" in command
    assert "-f" not in command


def test_compiler_command_uses_tectonic_fallback(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.delenv("LATEX_COMMAND", raising=False)
    monkeypatch.setattr(
        "arxiv_latex_translator.compiler.shutil.which",
        lambda name: "/opt/homebrew/bin/tectonic" if name == "tectonic" else None,
    )
    command = compiler_command(tmp_path / "main.tex")
    assert command == ["tectonic", "--keep-logs", "main.tex"]


def test_cjk_support_is_injected_for_plain_latex(tmp_path: Path) -> None:
    root = tmp_path / "main.tex"
    root.write_text("\\documentclass{article}\n\\begin{document}\n中文\n\\end{document}\n", encoding="utf-8")
    _ensure_cjk_support(root)
    result = root.read_text(encoding="utf-8")
    assert "\\usepackage{xeCJK}" in result
    assert "\\setCJKmainfont{Songti SC}" in result


def test_cjk_support_is_injected_when_text_is_included(tmp_path: Path) -> None:
    root = tmp_path / "main.tex"
    root.write_text("\\documentclass{article}\n\\begin{document}\n\\input{body.tex}\n\\end{document}\n", encoding="utf-8")
    (tmp_path / "body.tex").write_text("中文\n", encoding="utf-8")
    assert _ensure_cjk_support(root) is True
    result = root.read_text(encoding="utf-8")
    assert "\\usepackage{xeCJK}" in result


def test_cjk_microtype_document_compiles(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LATEX_COMMAND", "xelatex")
    root = tmp_path / "main.tex"
    root.write_text(
        "\\documentclass{article}\n\\usepackage{microtype}\n\\begin{document}\n中文\n\\end{document}\n",
        encoding="utf-8",
    )
    result = compile_latex(root, tmp_path / "artifacts")
    assert result.returncode == 0
    assert result.pdf_path is not None


def test_prebuilt_bbl_is_used_when_bib_is_missing(tmp_path: Path) -> None:
    from arxiv_latex_translator.compiler import _prepare_for_xelatex

    root = tmp_path / "main.tex"
    root.write_text("\\documentclass{article}\n\\begin{document}\n\\cite{a}\n\\bibliographystyle{plain}\n\\bibliography{refs,more}\n\\end{document}\n")
    (tmp_path / "main.bbl").write_text("\\begin{thebibliography}{1}\\bibitem{a} A.\\end{thebibliography}\n")
    _prepare_for_xelatex(root)
    text = root.read_text()
    assert "\\input{main.bbl}" in text and "\\bibliography{" not in text


def test_pdftex_driver_options_are_removed(tmp_path: Path) -> None:
    from arxiv_latex_translator.compiler import _prepare_for_xelatex

    root = tmp_path / "main.tex"
    root.write_text("\\documentclass[pdftex,11pt]{article}\n\\usepackage[pdftex,colorlinks]{hyperref}\n\\usepackage[pdftex]{graphicx}\n\\begin{document}\nx\n\\end{document}\n")
    _prepare_for_xelatex(root)
    text = root.read_text()
    assert "pdftex" not in text
    assert "\\documentclass[11pt]{article}" in text and "\\usepackage[colorlinks]{hyperref}" in text and "\\usepackage{graphicx}" in text


def test_microtype_from_style_file_with_disable_ligatures_compiles(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LATEX_COMMAND", "xelatex")
    (tmp_path / "paperstyle.sty").write_text("\\RequirePackage{microtype}\n")
    root = tmp_path / "main.tex"
    root.write_text(
        "\\documentclass{article}\n\\usepackage{paperstyle}\n\\DisableLigatures{encoding = *, family = tt*}\n"
        "\\begin{document}\n中文\n\\end{document}\n",
        encoding="utf-8",
    )
    result = compile_latex(root, tmp_path / "artifacts")
    assert result.returncode == 0, result.stdout[-1500:]


def test_pdftex_only_settings_are_removed_and_class_microtype_is_hooked(tmp_path: Path) -> None:
    from arxiv_latex_translator.compiler import _prepare_for_xelatex

    root = tmp_path / "main.tex"
    root.write_text("\\pdfoutput=1\n\\pdfminorversion = 7\n\\documentclass{article}\n\\begin{document}\nx\n\\end{document}\n")
    _prepare_for_xelatex(root)
    text = root.read_text()
    assert "\\pdfoutput" not in text and "\\pdfminorversion" not in text
    assert text.index("\\AddToHook") < text.index("\\documentclass")


def test_shipped_bbl_is_preferred_like_arxiv(tmp_path: Path) -> None:
    from arxiv_latex_translator.compiler import _prepare_for_xelatex

    root = tmp_path / "main.tex"
    (tmp_path / "refs.bib").write_text("@misc{a, title={A}}\n")
    (tmp_path / "main.bbl").write_text("\\begin{thebibliography}{1}\\bibitem{a} A.\\end{thebibliography}\n")
    root.write_text("\\documentclass{article}\n\\begin{document}\n\\bibliography{refs}\n\\end{document}\n")
    _prepare_for_xelatex(root)
    assert "\\input{main.bbl}" in root.read_text()


def test_class_loaded_microtype_with_disable_ligatures_compiles(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LATEX_COMMAND", "xelatex")
    (tmp_path / "paperclass.cls").write_text(
        "\\LoadClass{article}\n\\RequirePackage{microtype}\n\\DisableLigatures[f]{family=sf*}\n"
    )
    root = tmp_path / "main.tex"
    root.write_text("\\pdfoutput=1\n\\documentclass{paperclass}\n\\usepackage{hyperref}\n\\begin{document}\n中文\n\\end{document}\n", encoding="utf-8")
    result = compile_latex(root, tmp_path / "artifacts")
    assert result.returncode == 0, result.stdout[-1500:]


def test_pdftex_settings_in_shipped_class_are_removed_without_touching_other_bytes(tmp_path):
    from arxiv_latex_translator.compiler import _prepare_for_xelatex

    root = tmp_path / "paper.tex"
    root.write_text("\\documentclass{seed}\n\\begin{document}\nx\n\\end{document}\n")
    cls = tmp_path / "seed.cls"
    cls.write_bytes(b"% caf\xe9\n\\pdfoutput=1\n\\RequirePackage[pdftex]{hyperref}\n")

    _prepare_for_xelatex(root)

    assert cls.read_bytes() == b"% caf\xe9\n\\RequirePackage{hyperref}\n"


def test_package_options_are_passed_before_the_class_and_only_once(tmp_path):
    from arxiv_latex_translator.compiler import _prepare_for_xelatex

    root = tmp_path / "paper.tex"
    root.write_text("\\documentclass{article}\n\\usepackage[svgnames]{xcolor}\n\\begin{document}\nx\n\\end{document}\n")
    _prepare_for_xelatex(root)
    _prepare_for_xelatex(root)
    text = root.read_text()
    assert text.index("\\PassOptionsToPackage{svgnames}{xcolor}") < text.index("\\documentclass")
    assert text.count("\\PassOptionsToPackage{svgnames}{xcolor}") == 1
    assert text.count("\\PassOptionsToPackage{no-math}{fontspec}") == 1


def test_empty_author_name_in_bib_is_fixed(tmp_path):
    from arxiv_latex_translator.compiler import _prepare_for_xelatex

    root = tmp_path / "paper.tex"
    root.write_text("\\documentclass{article}\n")
    bib = tmp_path / "r.bib"
    bib.write_text("@article{a, author={A, B and and\n and C, D}, title={Cats and dogs}}")
    _prepare_for_xelatex(root)
    assert bib.read_text() == "@article{a, author={A, B and C, D}, title={Cats and dogs}}"


def test_cli_failure_reason_comes_from_events_not_stderr_noise():
    import pytest
    from arxiv_latex_translator.translator import TranslationError

    def runner(*args, **kwargs):
        stdout = '{"type":"thread.started"}\n{"type":"error","message":"stream disconnected before completion"}\n'
        return subprocess.CompletedProcess(args, 1, stdout=stdout, stderr="failed to load skill")

    with pytest.raises(TranslationError, match="stream disconnected"):
        CodexCliTranslator(CodexConfig(), runner=runner).translate("x")


def test_prepare_replaces_packages_and_units_that_only_work_in_pdftex(tmp_path) -> None:
    from arxiv_latex_translator.compiler import _prepare_for_xelatex

    root = tmp_path / "main.tex"
    root.write_text(
        "\\documentclass{article}\n\\usepackage[latin9]{inputenc}\n\\usepackage[\ntracking=true\n]{microtype}\n"
        "\\usepackage{amsmath, bbm}\n\\usepackage{CJKutf8}\n\\begin{document}\n\\includegraphics[width=360px]{a}\n\\end{document}\n",
        encoding="utf-8",
    )
    _prepare_for_xelatex(root)
    text = root.read_text(encoding="utf-8")
    assert "inputenc" not in text
    assert "tracking" not in text
    assert "\\usepackage{microtype}" in text
    assert "\\usepackage{amsmath}\\RequirePackage{dsfont}" in text
    assert "CJKutf8" not in text and "\\newenvironment{CJK*}[3][]{}{}" in text
    assert "width=360bp" in text
    _prepare_for_xelatex(root)
    assert root.read_text(encoding="utf-8") == text


def test_prepare_converts_eps_figures_to_pdf(tmp_path, monkeypatch) -> None:
    from arxiv_latex_translator import compiler

    (tmp_path / "fig.eps").write_text("%!PS", encoding="utf-8")
    (tmp_path / "fig.pdf").write_bytes(b"%PDF")  # as Ghostscript would write
    (tmp_path / "bad.eps").write_text("%!PS", encoding="utf-8")
    monkeypatch.setattr(compiler, "_ghostscript", lambda: None)
    root = tmp_path / "main.tex"
    root.write_text("\\documentclass{article}\n\\includegraphics{fig.eps}\\epsfig{file=bad.eps,width=1cm}", encoding="utf-8")
    compiler._prepare_for_xelatex(root)
    text = root.read_text(encoding="utf-8")
    assert "{fig.pdf}" in text
    assert "file=bad.eps" in text


def test_documentstyle_becomes_documentclass() -> None:
    from arxiv_latex_translator.compiler import _modernize_documentstyle

    assert (
        _modernize_documentstyle("\\documentstyle[12pt,epsf]{article}\n\\begin{document}")
        == "\\documentclass[12pt]{article}\n\\usepackage{epsf}\n\\begin{document}"
    )


def test_prepare_avoids_biber_and_replaces_letters_missing_from_old_fonts(tmp_path) -> None:
    from arxiv_latex_translator.compiler import _prepare_for_xelatex

    root = tmp_path / "main.tex"
    source = "\\documentclass{article}\n\\usepackage[backend=biber]{biblatex}\n\\begin{document}\nHăț \\cite{Hă}\n\\includegraphics[trim={366px 288px 2px 0px}]{a}\\end{document}"
    root.write_text(source, encoding="utf-8")
    _prepare_for_xelatex(root)
    text = root.read_text(encoding="utf-8")
    assert "backend=bibtex" in text
    assert "H{\\u{a}}{\\c{t}} \\cite{Hă}" in text
    assert "trim={366bp 288bp 2bp 0bp}" in text
    root.write_text(source, encoding="utf-8")
    (tmp_path / "main.bbl").write_text("x", encoding="utf-8")
    _prepare_for_xelatex(root)
    text = root.read_text(encoding="utf-8")
    assert "backend=biber" in text and "\\logrequest" in text


def test_prepare_handles_remaining_pdftex_leftovers(tmp_path) -> None:
    from arxiv_latex_translator.compiler import _prepare_for_xelatex

    root = tmp_path / "main.tex"
    root.write_text(
        "\\documentclass{article}\n\\pdfinfoomitdate 1\n\\newunicodechar{ū}{\\={u}}\n\\begin{document}\\vspace{7px}\n"
        "\\bibliography{refs}\n\\begin{thebibliography}{1}\\end{thebibliography}\\end{document}",
        encoding="utf-8",
    )
    _prepare_for_xelatex(root)
    text = root.read_text(encoding="utf-8")
    assert "\\newcount\\pdfinfoomitdate" in text
    assert "\\newunicodechar{ū}" in text
    assert "\\vspace{7bp}" in text
    assert "\\bibliography{refs}" not in text


def test_prepare_loads_the_papers_own_truetype_fonts(tmp_path) -> None:
    from arxiv_latex_translator.compiler import _prepare_for_xelatex

    (tmp_path / "fonts").mkdir()
    (tmp_path / "fonts" / "Sans_Rg.ttf").write_bytes(b"x")
    font = tmp_path / "fonts" / "t1sans.fd"
    font.write_text("\\DeclareFontShape{T1}{Sans}{m}{n}{<-> fonts/Sans_Rg}{}\n\\DeclareFontShape{T1}{Sans}{b}{n}{<-> cmr10}{}\n")
    root = tmp_path / "main.tex"
    root.write_text("\\documentclass{article}\n\\pdfinfo{/Author (A)}\n")
    _prepare_for_xelatex(root)
    assert '{<-> "[fonts/Sans_Rg.ttf]"}' in font.read_text()
    assert "{<-> cmr10}" in font.read_text()
    assert "\\providecommand\\pdfinfo[1]{}" in root.read_text()


def test_newer_biblatex_bibliography_is_readable(tmp_path) -> None:
    from arxiv_latex_translator.compiler import _prepare_for_xelatex

    (tmp_path / "main.tex").write_text("\\documentclass{article}\\begin{document}it’s 3–5 \\\\[1px]\\end{document}", encoding="utf-8")
    bbl = tmp_path / "main.bbl"
    bbl.write_text("% $ biblatex bbl format version 3.3 $\n\\datalist[entry]{nty/global//global/global/global}\n")
    _prepare_for_xelatex(tmp_path / "main.tex")
    assert bbl.read_text() == "% $ biblatex bbl format version 3.2 $\n\\datalist[entry]{nty/global//global/global}\n"
    assert "it's 3--5 \\\\[1bp]" in (tmp_path / "main.tex").read_text(encoding="utf-8")


def test_header_paragraphs_and_scattered_xcolor_options(tmp_path) -> None:
    from arxiv_latex_translator.compiler import _prepare_for_xelatex

    root = tmp_path / "main.tex"
    root.write_text("\\documentclass{article}\n\\fancyhead[R]{\n  a\n % note\n\n  b}\nText\n\nMore", encoding="utf-8")
    (tmp_path / "preamble.tex").write_text("\\usepackage[table]{xcolor}", encoding="utf-8")
    _prepare_for_xelatex(root)
    text = root.read_text(encoding="utf-8")
    assert "\\fancyhead[R]{\n  a\n  b}\nText\n\nMore" in text
    assert "\\PassOptionsToPackage{table}{xcolor}" in text


def test_aaai_style_may_run_under_xetex(tmp_path) -> None:
    from arxiv_latex_translator.compiler import _prepare_for_xelatex

    (tmp_path / "main.tex").write_text("\\documentclass{article}\n\\usepackage{aaai2027}\n")
    style = tmp_path / "aaai2027.sty"
    style.write_text("\\RequirePackage{iftex}\n\\RequirePDFTeX\n\\RequirePackage{times}\n")
    _prepare_for_xelatex(tmp_path / "main.tex")
    assert "RequirePDFTeX" not in style.read_text() and "{times}" in style.read_text()
