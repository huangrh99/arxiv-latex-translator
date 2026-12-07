import pytest
import subprocess
import re
import json
import threading
import time

from arxiv_latex_translator.latex import _make_chunks, looks_untranslated, tokenize_latex, translate_latex, validate_protected_structure
from arxiv_latex_translator.translator import CodexCliTranslator, CodexConfig, TranslationError


class FakeTranslator:
    def translate(self, prompt: str, *, cwd=None) -> str:
        content = prompt.split("<latex>\n", 1)[1].rsplit("\n</latex>", 1)[0]
        return (
            content.replace("Introduction", "介绍")
            .replace("A figure", "一个图")
            .replace("Plain text", "普通文本")
            .replace("Short caption", "短标题")
            .replace("Long caption", "长标题")
        )


def test_table_body_math_and_references_are_protected() -> None:
    source = r"""\section{Introduction}
Plain text $x^2$ \cite{paper}.
\caption{A figure}
\begin{tabular}{cc} A & B \\ C & D \end{tabular}
"""
    translated, stats = translate_latex(source, FakeTranslator())
    assert "\\section{介绍}" in translated
    assert "普通文本" in translated
    assert "\\caption{一个图}" in translated
    assert "$x^2$" in translated
    assert "\\cite{paper}" in translated
    assert "A & B" in translated
    assert stats.chunks >= 1


def test_chunks_accumulate_complete_lines_to_target() -> None:
    source = "a" * 600 + "\n" + "b" * 600 + "\n" + "c" * 600 + "\n"
    chunks = _make_chunks(tokenize_latex(source), 1000)
    assert len(chunks) == 2
    assert chunks[0][0].endswith("\n")
    assert len(chunks[0][0]) >= 1000
    assert "\n" in chunks[1][0]


def test_tokenizer_keeps_macro_definition_as_one_protected_region() -> None:
    tokens = tokenize_latex(r"\newcommand{\foo}[1]{#1 + 1}\section{Text}")
    assert tokens[0].kind == "protected"
    assert "\\newcommand" in tokens[0].value


def test_cross_reference_commands_protect_targets() -> None:
    source = r"See \Cref{fig:transfer} and \cref{sec:intro}."
    protected = [token.value for token in tokenize_latex(source) if token.kind == "protected"]
    assert protected == [r"\Cref{fig:transfer}", r"\cref{sec:intro}"]


def test_href_url_stays_protected_and_optional_caption_text_is_translatable() -> None:
    source = r"\caption[Short caption]{Long caption} \href{https://example.com}{Plain text}"
    translated, _ = translate_latex(source, FakeTranslator())
    assert "\\caption[短标题]{长标题}" in translated
    assert "\\href{https://example.com}{普通文本}" in translated


def test_marker_order_changes_are_rebound_to_original_protected_tokens() -> None:
    class ReorderingTranslator:
        def __init__(self):
            self.calls = 0

        def translate(self, prompt: str, *, cwd=None) -> str:
            content = prompt.split("<latex>\n", 1)[1].rsplit("\n</latex>", 1)[0]
            markers = __import__("re").findall(r"LATEXPROT\d{4}X", content)
            self.calls += 1
            if self.calls == 1 and len(markers) >= 2:
                content = content.replace(markers[0], "TEMP", 1).replace(markers[1], markers[0], 1).replace("TEMP", markers[1], 1)
            return content

    translated, _ = translate_latex(r"\section{Text} $x$", ReorderingTranslator())
    assert translated == r"\section{Text} $x$"


def test_control_word_is_separated_from_adjacent_chinese_text() -> None:
    translated, _ = translate_latex(r"\large English", FakeTranslator())
    assert translated.startswith(r"\large ")


def test_control_word_spacing_does_not_change_protected_structure() -> None:
    source = r"\large English 中文"
    translated, _ = translate_latex(source, FakeTranslator())
    validate_protected_structure(source, translated)


def test_emph_command_is_not_split_by_cjk_spacing() -> None:
    translated, _ = translate_latex(r"\emph{English} 中文", FakeTranslator())
    assert r"\emph{English}" in translated
    assert r"\em ph" not in translated


def test_comments_are_removed_and_title_stays_original() -> None:
    source = r"""\title{English Title} % remove this comment
Plain text % remove inline comment
\begin{comment}
Do not keep this block.
\end{comment}
\verb|% keep this literal|"""
    translated, _ = translate_latex(source, FakeTranslator())
    assert r"\title{English Title}" in translated
    assert "remove this comment" not in translated
    assert "Do not keep this block" not in translated
    assert r"\verb|% keep this literal|" in translated


def test_bibliography_environment_stays_original() -> None:
    source = r"""正文内容。
\begin{thebibliography}{1}
\bibitem{paper} An English bibliography entry that stays unchanged.
\end{thebibliography}"""
    translated, _ = translate_latex(source, FakeTranslator())
    assert "An English bibliography entry that stays unchanged." in translated


def test_percent_in_url_is_not_treated_as_a_comment() -> None:
    translated, _ = translate_latex(r"\url{https://example.com/a%20b} Text % comment", FakeTranslator())
    assert r"\url{https://example.com/a%20b}" in translated
    assert "comment" not in translated


def test_escaped_percent_is_preserved() -> None:
    translated, _ = translate_latex(r"50\% of text % comment", FakeTranslator())
    assert r"50\% of text" in translated
    assert "comment" not in translated


def test_marker_failure_is_reported_after_agent_retries() -> None:
    class BrokenTranslator:
        def translate(self, prompt: str, *, cwd=None) -> str:
            return "broken output"

    with pytest.raises(Exception, match="连续三次"):
        translate_latex(r"\section{Text} $x$", BrokenTranslator())


def test_failed_chunk_is_not_cached_as_a_translation() -> None:
    class BrokenTranslator:
        def translate(self, prompt: str, *, cwd=None) -> str:
            return "broken output"

    cache = {}
    with pytest.raises(Exception):
        translate_latex(r"\section{Text} $x$", BrokenTranslator(), chunk_cache=cache)
    assert all("translated" not in entry for entry in cache.values())
    assert any("last_error" in entry for entry in cache.values())


def test_resume_sends_previous_failure_reason_in_first_prompt() -> None:
    class BrokenTranslator:
        def translate(self, prompt: str, *, cwd=None) -> str:
            return "broken output"

    prompts: list[str] = []

    class RecordingTranslator:
        def translate(self, prompt: str, *, cwd=None) -> str:
            prompts.append(prompt)
            return "broken output"

    source = r"\section{Text} with enough English words to need a real translation here $x$"
    cache = {}
    with pytest.raises(Exception):
        translate_latex(source, BrokenTranslator(), chunk_cache=cache)
    with pytest.raises(Exception):
        translate_latex(source, RecordingTranslator(), chunk_cache=cache)
    assert "A previous run of this chunk failed validation" in prompts[0]
    assert "sentence is missing from the response" in prompts[0]


def test_prompt_explains_markers_and_retry_names_the_bad_marker() -> None:
    prompts: list[str] = []

    class SwappingTranslator:
        def translate(self, prompt: str, *, cwd=None) -> str:
            prompts.append(prompt)
            # Drop the citation marker every time.
            body = prompt.rsplit("<latex>\n", 1)[1].split("\n</latex>", 1)[0]
            return re.sub(r"LATEXPROT\d{4}X(?=\s*\.)", "", body).replace("shows", "显示")

    with pytest.raises(Exception):
        translate_latex(r"See \Cref{fig:a} which shows the results~\citep{smith}.", SwappingTranslator())
    assert "cross-reference" in prompts[0]
    assert "citation" in prompts[0]
    assert "sentence 1: missing LATEXPROT" in prompts[1]


def test_out_of_order_references_are_not_silently_swapped() -> None:
    from arxiv_latex_translator.latex import ProtectedRegionError, _replace_markers

    protected = {"LATEXPROT0001X": r"\Cref{fig:a}", "LATEXPROT0002X": r"\Cref{fig:b}"}
    with pytest.raises(ProtectedRegionError):
        _replace_markers("先看 LATEXPROT0002X 再看 LATEXPROT0001X", protected)
    braces = {"LATEXPROT0001X": "}", "LATEXPROT0002X": "}"}
    assert _replace_markers("a LATEXPROT0002X b LATEXPROT0001X", braces) == "a } b }"


def test_untranslated_english_chunk_is_retried() -> None:
    class EchoTranslator:
        def translate(self, prompt: str, *, cwd=None) -> str:
            if "<latex>\n" in prompt:
                return prompt.split("<latex>\n", 1)[1].rsplit("\n</latex>", 1)[0]
            return prompt.split("<text>\n", 1)[1].rsplit("\n</text>", 1)[0]

    with pytest.raises(Exception, match="left untranslated"):
        translate_latex("This is a sufficiently long English paragraph that must be translated.", EchoTranslator())


def test_only_failed_sentences_are_sent_again() -> None:
    prompts: list[str] = []

    class HalfTranslator:
        def translate(self, prompt: str, *, cwd=None) -> str:
            prompts.append(prompt)
            body = prompt.split("<latex>\n", 1)[1].rsplit("\n</latex>", 1)[0]
            if len(prompts) == 1:
                # First answer translates sentence 1 but leaves sentence 2 in English.
                return body.replace("The first sentence explains the method in great detail here.", "第一句详细解释了方法。")
            return body.replace("The second sentence reports the experimental results across all benchmarks.", "第二句报告了所有基准上的实验结果。")

    source = (
        "The first sentence explains the method in great detail here. "
        "The second sentence reports the experimental results across all benchmarks."
    )
    translated, _ = translate_latex(source, HalfTranslator())
    assert translated == "第一句详细解释了方法。 第二句报告了所有基准上的实验结果。"
    assert "<s 1>" not in prompts[1] and "<s 2>" in prompts[1]
    assert "sentence 2: English text was left untranslated" in prompts[1]


def test_standalone_markers_may_move_inside_a_sentence_but_pairs_may_not() -> None:
    from arxiv_latex_translator.latex import check_sentence

    protected = {"LATEXPROT0001X": "\\%", "LATEXPROT0002X": "\\emph{", "LATEXPROT0003X": "}"}
    source = "It solves 30LATEXPROT0001X of LATEXPROT0002XStandardLATEXPROT0003X tests overall."
    assert check_sentence(source, "在 LATEXPROT0002X标准LATEXPROT0003X 测试中共解决 30LATEXPROT0001X。", protected) is None
    assert "paired" in check_sentence(source, "30LATEXPROT0001X LATEXPROT0003X标准LATEXPROT0002X 测试。", protected)
    assert "LaTeX syntax" in check_sentence(source, "解决 30% LATEXPROT0001X 的 LATEXPROT0002X标准LATEXPROT0003X 测试。", protected)


def test_validator_ignores_commands_that_become_adjacent() -> None:
    from arxiv_latex_translator.latex import validate_protected_structure

    validate_protected_structure("61\\% of the \\emph{Standard} runs", "61\\% \\emph{标准} 运行")


def test_untranslated_detector_ignores_short_technical_text() -> None:
    assert not looks_untranslated("GPT-6 Astra", "GPT-6 Astra")
    assert looks_untranslated(
        "This is a sufficiently long English paragraph that must be translated.",
        "This is a sufficiently long English paragraph that must be translated.",
    )
    assert looks_untranslated(
        "中文开头。 This is a sufficiently long English paragraph that must be translated.",
        "中文开头。 This is a sufficiently long English paragraph that must be translated.",
    )


def test_transient_codex_capacity_error_is_retried() -> None:
    class FlakyTranslator:
        def __init__(self):
            self.calls = 0

        def translate(self, prompt: str, *, cwd=None) -> str:
            self.calls += 1
            if self.calls == 1:
                raise TranslationError("Codex CLI 返回码 1: Selected model is at capacity")
            return prompt.split("<latex>\n", 1)[1].rsplit("\n</latex>", 1)[0].replace("English", "中文")

    translator = FlakyTranslator()
    translated, _ = translate_latex("English prose that is long enough to translate.", translator)
    assert "中文" in translated
    assert translator.calls == 2


def test_cached_fallback_is_retried_after_translator_recovers() -> None:
    class RecoveringTranslator:
        def translate(self, prompt: str, *, cwd=None) -> str:
            content = prompt.split("<latex>\n", 1)[1].rsplit("\n</latex>", 1)[0]
            return content.replace("Text", "译文")

    source = r"\section{Text} $x$"
    source_hash = __import__("hashlib").sha256(source.encode("utf-8")).hexdigest()
    cache = {"0": {"source_hash": source_hash, "translated": source, "fallback": "1"}}
    translated, stats = translate_latex(source, RecoveringTranslator(), chunk_cache=cache)
    assert translated == r"\section{译文} $x$"
    assert stats.fallbacks == 0


def test_marker_retry_uses_a_new_codex_call() -> None:
    commands = []

    def runner(command, **kwargs):
        commands.append(command)
        if len(commands) == 1:
            output = '{"type":"item.completed","item":{"type":"agent_message","text":"broken"}}\n'
        else:
            prompt = kwargs["input"]
            content = prompt.split("<latex>\n", 1)[1].rsplit("\n</latex>", 1)[0]
            output = json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": content}}) + "\n"
        return subprocess.CompletedProcess(command, 0, output, "")

    translator = CodexCliTranslator(CodexConfig(), runner=runner)
    translated, _ = translate_latex(r"Text $x$", translator)
    assert translated == r"Text $x$"
    assert commands[0][1] == "exec"
    assert commands[1][1] == "exec"


def test_codex_chunks_can_run_in_parallel() -> None:
    class ParallelTranslator:
        def __init__(self, tracker):
            self.tracker = tracker
            self.total_usage = type("Usage", (), {"add": lambda self, other: self})()

        def new_call(self):
            return ParallelTranslator(self.tracker)

        def translate(self, prompt: str, *, cwd=None) -> str:
            content = prompt.split("<latex>\n", 1)[1].rsplit("\n</latex>", 1)[0]
            with self.tracker["lock"]:
                self.tracker["active"] += 1
                self.tracker["max_active"] = max(self.tracker["max_active"], self.tracker["active"])
            time.sleep(0.03)
            with self.tracker["lock"]:
                self.tracker["active"] -= 1
            return content

    tracker = {"lock": threading.Lock(), "active": 0, "max_active": 0}
    source = " ".join(f"sentence-{index}" for index in range(40))
    translate_latex(source, ParallelTranslator(tracker), max_chars=30, max_parallel=3)
    assert tracker["max_active"] >= 2


def test_inline_verbatim_and_protected_structure_are_preserved() -> None:
    source = r"Text \verb|a_b| and \lstinline|x+y|."
    translated, _ = translate_latex(source, FakeTranslator())
    validate_protected_structure(source, translated)
    assert r"\verb|a_b|" in translated
    assert r"\lstinline|x+y|" in translated


LAYOUT_FIGURE = r"""\begin{figure}[t]
  \centering
  \setlength{\parskip}{0pt}
  \captionsetup[sub]{skip=0pt,justification=centering}
  \includegraphics[width=\linewidth]{figures/plot.pdf}\par
  \nointerlineskip\vspace{-9pt}
  \rlap{\makebox[\linewidth][c]{\smash{\raisebox{-23.8pt}{\includegraphics{figures/legend.pdf}}}}}
  \begin{minipage}[t]{0.4621\linewidth}
    \subcaption{VQA}
  \end{minipage}
  \caption{Scaling curves show that the encoder free model keeps improving with more data.}
\end{figure}
"""


def test_layout_arguments_are_not_treated_as_untranslated_prose() -> None:
    class ProseOnlyTranslator:
        def translate(self, prompt: str, *, cwd=None) -> str:
            body = prompt.split("<latex>\n", 1)[1].rsplit("\n</latex>", 1)[0]
            # Translate the caption sentence only, as a careful translator would.
            return body.replace(
                "Scaling curves show that the encoder free model keeps improving with more data.",
                "缩放曲线表明，无编码器模型随着数据增多持续提升。",
            )

    translated, _ = translate_latex(LAYOUT_FIGURE, ProseOnlyTranslator())
    assert "skip=0pt,justification=centering" in translated
    assert "缩放曲线表明" in translated


def test_single_word_headings_still_need_translation() -> None:
    from arxiv_latex_translator.latex import _needs_translation

    assert _needs_translation("LATEXPROT0001XIntroductionLATEXPROT0002X")
    assert not _needs_translation("LATEXPROT0001XtLATEXPROT0002X\n  LATEXPROT0003Xskip=0pt,justification=centeringLATEXPROT0004X 0pt")


def test_preamble_configuration_arguments_are_protected() -> None:
    from arxiv_latex_translator.latex import looks_untranslated, tokenize_latex

    preamble = (
        "\\usepackage{etex}\n\\usepackage[utf8]{inputenc}\n\\usepackage{xargs}\n\\usepackage{todonotes}\n"
        "\\usepackage{amsmath}\n\\usepackage{dsfont}\n\\usepackage{longtable}\n\\usepackage{fontawesome}\n"
        "\\definecolor{darkblue}{RGB}{84, 112, 198}\n\\definecolor{lightblue}{rgb}{0.85, 0.95, 1.0}\n"
        "\\usetikzlibrary{calc,positioning}\n\\setlength{\\tabcolsep}{4pt}\n\\hypersetup{colorlinks=true, linkcolor=darkblue}\n"
    )
    assert not [token for token in tokenize_latex(preamble) if token.kind == "translatable" and token.value.strip()]
    assert not looks_untranslated(preamble, preamble)


def test_prose_after_configuration_command_stays_translatable() -> None:
    from arxiv_latex_translator.latex import tokenize_latex

    translatable = "".join(
        token.value for token in tokenize_latex("\\setlength{\\parskip}{2pt} We propose a new method.\n") if token.kind == "translatable"
    )
    assert "We propose a new method." in translatable


@pytest.mark.parametrize(
    "command",
    [
        "\\labelcref{eq:vb_original}",
        "\\nameref{sec:related_work}",
        "\\cpageref{fig:main_result}",
        "\\crefrange{eq:a_1}{eq:a_2}",
        "\\subref{fig:sub_a}",
        "\\citealp{ho_2020}",
        "\\citep*[see][p.~3]{song_2021}",
        "\\Citet{rombach_2022}",
        "\\textcite{kingma_2014}",
        "\\parencite{vaswani_2017}",
    ],
)
def test_reference_and_citation_keys_are_protected(command: str) -> None:
    from arxiv_latex_translator.latex import tokenize_latex

    text = f"As shown in {command}, the method works.\n"
    translatable = "".join(token.value for token in tokenize_latex(text) if token.kind == "translatable")
    assert "_" not in translatable and ":" not in translatable
    assert "the method works." in translatable


@pytest.mark.parametrize(
    "opening",
    [
        "\\begin{algorithm}[tb]",
        "\\begin{figure}[!htbp]",
        "\\begin{subfigure}[b]{0.48\\linewidth}",
        "\\begin{wrapfigure}{r}{0.4\\textwidth}",
        "\\begin{minipage}{.5\\textwidth}",
        "\\begin{tcolorbox}[colback=white, title=Box]",
    ],
)
def test_environment_arguments_are_protected(opening: str) -> None:
    from arxiv_latex_translator.latex import tokenize_latex

    text = f"{opening}\nThe model is trained end to end.\n"
    translatable = "".join(token.value for token in tokenize_latex(text) if token.kind == "translatable")
    assert translatable.strip() == "The model is trained end to end."


def test_theorem_title_option_stays_translatable() -> None:
    from arxiv_latex_translator.latex import tokenize_latex

    text = "\\begin{theorem}[Main result]\nThe bound holds.\n"
    translatable = "".join(token.value for token in tokenize_latex(text) if token.kind == "translatable")
    assert "Main result" in translatable


def _translatable(text: str) -> str:
    from arxiv_latex_translator.latex import tokenize_latex

    return "".join(token.value for token in tokenize_latex(text) if token.kind == "translatable")


@pytest.mark.parametrize(
    ("source", "kept_prose", "hidden"),
    [
        ("\\textcolor{red}{Key idea} of the method.\n", "Key idea", "red"),
        ("\\colorbox{yellow}{Note} that it works.\n", "Note", "yellow"),
        ("{\\mathversion{bold} Bold result} holds.\n", "Bold result", "bold"),
        ("\\resizebox{\\linewidth}{!}{Wide content} is shown.\n", "Wide content", "!"),
        ("\\multicolumn{2}{c}{Total score} row.\n", "Total score", "{c}"),
        ("\\vspace{-2mm}We then evaluate the model.\n", "We then evaluate the model.", "mm"),
    ],
)
def test_leading_name_and_size_arguments_are_protected(source: str, kept_prose: str, hidden: str) -> None:
    translatable = _translatable(source)
    assert kept_prose in translatable
    assert hidden not in translatable


@pytest.mark.parametrize(
    "block",
    [
        "\\begin{Verbatim}\ndef compute_loss(x_hat, y):  # mean error\n\\end{Verbatim}\n",
        "\\begin{BVerbatim}\nrun --flag value_a\n\\end{BVerbatim}\n",
        "\\begin{filecontents}{refs.bib}\n@article{a_b, title={Some Title}}\n\\end{filecontents}\n",
        "\\newcommandx{\\todoA}[2][1=]{\\todo[#1]{Fix this text}}\n",
        "\\newenvironment{proofsketch}{\\paragraph{Sketch}}{\\hfill}\n",
        "\\newtheorem{theorem}{Theorem}[section]\n\\theoremstyle{definition}\n\\crefname{theorem}{Theorem}{Theorems}\n",
    ],
)
def test_code_and_definition_blocks_are_protected(block: str) -> None:
    assert not _translatable(block).strip()


def test_inline_code_with_brace_delimiter_ends_at_closing_brace() -> None:
    translatable = _translatable("We call \\lstinline{fit()} first. Then the model converges \\cite{a}.\n")
    assert "first. Then the model converges" in translatable
    assert "fit()" not in translatable
    translatable = _translatable("Use \\mintinline{python}{x_hat = f(x)} in code. It returns a tensor.\n")
    assert "It returns a tensor." in translatable
    assert "x_hat" not in translatable


def test_failed_chunk_attempts_are_still_counted() -> None:
    from arxiv_latex_translator.latex import ProtectedRegionError, translate_latex
    from arxiv_latex_translator.translator import TokenUsage

    class Worker:
        def __init__(self) -> None:
            self.total_usage = TokenUsage()

        def translate(self, prompt, *, cwd=None):
            self.total_usage = self.total_usage.add(TokenUsage(input_tokens=100, output_tokens=5))
            return "no sentence tags"

        def new_call(self):
            return Worker()

    translator = Worker()
    with pytest.raises(ProtectedRegionError):
        translate_latex("We propose a simple method that works well in practice.\n", translator, max_chars=1000, max_parallel=1)
    assert translator.total_usage.input_tokens == 300


def test_codex_timeout_is_retryable() -> None:
    from arxiv_latex_translator.latex import _is_retryable_translation_error
    from arxiv_latex_translator.translator import TranslationError

    assert _is_retryable_translation_error(TranslationError("Codex CLI 超时（600 秒）"))


def test_escaped_dollar_inside_math_does_not_end_it() -> None:
    translatable = _translatable("It costs $\\$5$ per run. We report the mean.\n")
    assert "per run. We report the mean." in translatable


def test_comment_after_line_break_is_stripped() -> None:
    from arxiv_latex_translator.latex import strip_latex_comments

    assert strip_latex_comments("First line\\\\% hidden note\nSecond\n") == "First line\\\\Second\n"


def test_comments_are_removed_like_tex_does() -> None:
    from arxiv_latex_translator.latex import strip_latex_comments

    # A full-line comment must not leave a blank line behind: that would be a paragraph break.
    assert strip_latex_comments("\\caption{First part\n% dropped\nsecond part}\n") == "\\caption{First part\nsecond part}\n"
    # % also eats the newline and the next line's indentation.
    assert strip_latex_comments("\\newcommand{\\x}{a}%\n    \\x and 50\\% more\n") == "\\newcommand{\\x}{a}\\x and 50\\% more\n"


def _fake_ghostscript(tmp_path, output_bytes: int):
    import stat
    import sys

    script = tmp_path / "fake_gs"
    script.write_text(
        f"#!{sys.executable}\nimport sys\n"
        "out = next(a.split('=', 1)[1] for a in sys.argv if a.startswith('-sOutputFile='))\n"
        f"open(out, 'wb').write(b'%PDF' + b'0' * {output_bytes})\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return str(script)


def test_view_pdf_uses_smaller_copy_and_refreshes(tmp_path, monkeypatch) -> None:
    import os

    from arxiv_latex_translator import compiler

    pdf = tmp_path / "translated.pdf"
    pdf.write_bytes(b"%PDF" + b"x" * 10000)
    monkeypatch.setattr(compiler, "_ghostscript", lambda: _fake_ghostscript(tmp_path, 1000))
    view = compiler.view_pdf(pdf)
    assert view.name == "translated-view.pdf" and view.stat().st_size < 2000

    monkeypatch.setattr(compiler, "_ghostscript", lambda: (_ for _ in ()).throw(AssertionError("should reuse")))
    assert compiler.view_pdf(pdf) == view

    pdf.write_bytes(b"%PDF" + b"y" * 10000)
    os.utime(pdf, (view.stat().st_mtime + 10, view.stat().st_mtime + 10))
    monkeypatch.setattr(compiler, "_ghostscript", lambda: _fake_ghostscript(tmp_path, 20000))
    assert compiler.view_pdf(pdf).read_bytes() == pdf.read_bytes()
    monkeypatch.setattr(compiler, "_ghostscript", lambda: (_ for _ in ()).throw(AssertionError("should reuse")))
    assert compiler.view_pdf(pdf).read_bytes() == pdf.read_bytes()


@pytest.mark.parametrize(
    ("source", "hidden"),
    [
        ("\\captionof{figure}{A plot of the loss.}\n", "figure"),
        ("\\SetMathAlphabet{\\mathsfit}{bold}{\\encodingdefault}{\\sfdefault}{bx}{sl}\n", "bold"),
        ("\\sethlcolor{yellow1} We highlight it.\n", "yellow1"),
        ("It takes \\num{1e4} steps.\n", "1e4"),
        ("\\addcontentsline{toc}{section}{Appendix} We add it.\n", "toc"),
        ("\\startcontents[sections]\n\\printcontents[sections]{l}{1}{}\n", "sections"),
        ("\\icmlsetsymbol{equal}{*}\n", "equal"),
        ("\\tablestyle{4pt}{1.1} We list results.\n", "4pt"),
        ("\\mycustomgap{-2mm}{0.5\\linewidth} Next we discuss.\n", "mm"),
        ("Code is at https://github.com/org/repo_name. We release it.\n", "github"),
    ],
)
def test_non_prose_arguments_are_protected(source: str, hidden: str) -> None:
    assert hidden not in _translatable(source)


def test_prose_in_custom_macro_stays_translatable() -> None:
    assert "Our results" in _translatable("\\mypara{Our results} are strong.\n")


@pytest.mark.parametrize(
    ("source", "hidden"),
    [
        ("\\vskip -0.2in We describe the setup.\n", "in"),
        ("\\vskip 0.25in\n", "in"),
        ("\\kern2pt Next.\n", "pt"),
        ("\\tabcolsep=3pt plus 1fil Table text.\n", "fil"),
    ],
)
def test_bare_tex_dimensions_are_protected(source: str, hidden: str) -> None:
    translatable = _translatable(source)
    assert hidden not in translatable.replace("Next", "").replace("Table text", "").replace("We describe the setup", "")


def test_spaced_number_and_word_after_command_stay_prose() -> None:
    assert "3 in total" in _translatable("We list them\\ldots 3 in total.\n")


def test_label_like_arguments_of_custom_macros_are_protected() -> None:
    translatable = _translatable("\\apptocentry{More Results}{app:cl_results}\n\\mybox{Note: this matters}\n")
    assert "app:cl_results" not in translatable and "cl_results" not in translatable
    assert "More Results" in translatable and "Note: this matters" in translatable


def test_table_with_commented_out_begin_stays_protected():
    text = (
        "\\begin{tabular} {p{1.5cm}|p{11.7cm}}\n"
        "% \\begin{tabular}{l|l|l}\n"
        "Cell & Other cell \\\\\n"
        "\\end{tabular}\nAfter the table."
    )
    tokens = tokenize_latex(text)
    protected = "".join(token.value for token in tokens if token.kind == "protected")
    assert "\\end{tabular}" in protected and "p{1.5cm}|p{11.7cm}" in protected


def test_unclosed_environment_still_protects_its_column_spec():
    tokens = tokenize_latex("\\begin{tabular} {p{1.5cm}|p{2cm}}\nCell text")
    protected = "".join(token.value for token in tokens if token.kind == "protected")
    assert "{p{1.5cm}|p{2cm}}" in protected


def test_fancyhdr_position_codes_are_protected_but_content_is_not():
    tokens = tokenize_latex("\\fancyhead[L,C]{Running title of paper}")
    protected = "".join(token.value for token in tokens if token.kind == "protected")
    translatable = "".join(token.value for token in tokens if token.kind == "translatable")
    assert "[L,C]" in protected and "Running title of paper" in translatable


def test_comments_inside_tables_are_removed_but_verbatim_is_kept():
    from arxiv_latex_translator.latex import strip_latex_comments

    table = "\\begin{longtable}{ll}\na & 50\\% \\\\\n% \\caption{Old\n% }\n\\toprule%\nModel & b\n\\end{longtable}\n"
    cleaned = strip_latex_comments(table)
    assert "caption" not in cleaned and "\\toprule Model" in cleaned and "50\\%" in cleaned
    verbatim = "\\begin{verbatim}\n% keep\n\\end{verbatim}"
    assert strip_latex_comments(verbatim) == verbatim


def test_unbalanced_brace_in_author_comment_does_not_swallow_the_paper():
    from arxiv_latex_translator.latex import strip_latex_comments

    assert "thanks" not in strip_latex_comments("\\author{A\n% \\thanks{x\n}\nBody % note\n")
    assert "note" not in strip_latex_comments("\\author{A\n% \\thanks{x\n}\nBody % note\n")


def test_placeholder_numbers_above_9999_are_restored():
    from arxiv_latex_translator.latex import _restore_sentence, check_sentence

    protected = {"LATEXPROT12345X": "\\cite{a}"}
    assert _restore_sentence("见 LATEXPROT12345X。", protected) == "见 \\cite{a}。"
    assert check_sentence("See LATEXPROT12345X.", "见。", protected)


def test_long_paragraph_lines_are_split_between_sentences():
    sentence = "This is a reasonably long sentence about diffusion models and rewards. "
    chunks = _make_chunks(tokenize_latex(sentence * 60), 1000)
    assert len(chunks) > 2
    assert "".join(content for content, _, _ in chunks) == sentence * 60
    assert all(content.endswith(". ") and content.startswith("This") for content, _, _ in chunks)


def test_one_stubborn_sentence_stays_english_and_is_retried_later():
    class Stubborn:
        def translate(self, prompt, *, cwd=None):
            body = prompt.rsplit("<latex>\n", 1)[1]
            return "".join(
                f"<s {n}>{'坏 $' if 'beta' in text else '译文。'}</s {n}>" for n, text in re.findall(r"<s (\d+)>(.*?)</s \1>", body, re.S)
            )

    cache: dict = {}
    text = "The alpha method works. The beta method fails. The gamma method works. The delta one too. The last one ends."
    translated, stats = translate_latex(text, Stubborn(), chunk_cache=cache)
    assert "The beta method fails." in translated and translated.count("译文。") == 4
    assert stats.fallbacks == 1
    assert "translated" not in cache["0"] and cache["0"]["last_error"]


def test_accents_stay_with_their_letter() -> None:
    from arxiv_latex_translator.latex import tokenize_latex

    text = "Poincar\\'e and M\\\"{u}ller, Ho\\v{r}ava, na\\\"\\i ve"
    translatable = [token.value for token in tokenize_latex(text) if token.kind == "translatable"]
    assert translatable == ["Poincar", " and M", "ller, Ho", "ava, na", " ve"]


def test_toggle_names_are_protected() -> None:
    from arxiv_latex_translator.latex import tokenize_latex

    tokens = tokenize_latex("\\iftoggle{arxiv}{Long text}{Short}")
    assert all("arxiv" not in token.value for token in tokens if token.kind == "translatable")
    assert any("Long text" in token.value for token in tokens if token.kind == "translatable")


def test_equation_shorthands_are_protected() -> None:
    assert "L(N)" not in _translatable("Text\n\\be\nL(N) = 1\n\\ee\nmore")
    defined = "\\newcommand{\\startq}{\\begin{align}}\n\\newcommand{\\stopq}{\\end{align}}\nText \\startq L(N) \\stopq more"
    assert "L(N)" not in _translatable(defined)
    assert "more" in _translatable(defined)


def test_option_lists_are_protected() -> None:
    assert _translatable("\\mygraphic{file=a.eps,width=130mm}") == ""
    assert "set x = y to" in _translatable("\\emph{When we set x = y to get a better result, it works}")


def test_environment_after_a_definition_on_the_same_line_is_protected() -> None:
    text = "\\providecommand{\\href}[2]{#2}\\begin{thebibliography}{9}\n\\bibitem{a} Some Title\n\\end{thebibliography}\nText"
    assert _translatable(text).strip() == "Text"


def test_unbraced_input_and_bibliography_options_are_protected() -> None:
    assert _translatable("\\input math/macros.tex\n\\printbibliography[title={References}]").strip() == ""


def test_removing_a_comment_keeps_the_paragraph_break_after_it() -> None:
    from arxiv_latex_translator.latex import strip_latex_comments

    assert strip_latex_comments("first % note\n\nsecond") == "first \n\nsecond"
    assert strip_latex_comments("first\n% note\nsecond") == "first\nsecond"
    assert strip_latex_comments("first%\nsecond") == "firstsecond"


def test_multiline_options_are_protected() -> None:
    assert _translatable("\\lfbox[\n  padding=0pt,\n  border-style=dashed\n]{}").strip() == ""


def test_names_paths_and_apacite_keys_are_protected() -> None:
    assert _translatable("\\boldcolor{rose700}{word}") == "word"
    assert _translatable("\\icon{figs/logo.png}") == ""
    assert "key" not in _translatable("text \\cite<e.g.>{key}")
