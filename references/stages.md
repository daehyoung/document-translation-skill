# Rules per stage -- inputs, what to do, checks, pitfalls

This file spells out the SKILL.md procedure stage by stage. Read it from start to finish before you start translating. The `E` numbers
after a rule point to the evidence in [evidence.md](evidence.md). Every command has the form `python3 -I $T <command>`, where `T` is this skill's `scripts/tr_tool.py`.

**The directory of one run** (do not delete it -- comparing runs is half of the analysis)

```
<document>/run-NNN/
  run.md                source, date, conversion tool, translation/review models, batch size, target style, what changed
  convert/              raw converter responses (JSON, md), per-page check table
  source.md             the markdown that goes into translation (after clean-up)
  units.json            segmentation result
  terms/  glossary.json term candidates, usage examples, glossary
  batches/              b0001.in.json / .prompt.txt / .out.json ...  (later rounds: g02_0001 ...)
  review/               r0001.in.json / .out.json ...
  style/                s0001 ...
  translated.json       translation state (translation, reviewed or not, reject count, edit history)
  check.json            check results
  out/<document>.ko.md  final output
  report.md             inspection notes and final report
```

---

## 1. Conversion -- PDF to markdown

**Input**: the source PDF, and whether the user said it is scanned. **Output**: the raw responses and the markdown under `convert/`.

- **The user decides whether it is a scanned or a digital PDF.** Do not decide by looking inside the file (E5). If the user has not said, ask.
- **Also ask the user whether to use docling.** What to ask: whether to use it, and where it is (a `docling-serve` address or the `docling` command). Do not guess an address
  and try it, and do not quietly fall back to `pdftotext` when it fails. Check that the answer you got is reachable (`GET <address>/health`, `docling --version`);
  if it is not, tell the user so and what is lost, and ask again: heading depth, table cells, code box coordinates (line-break recovery), formula box coordinates (the formula stage in §2.5).
  If the run is unattended and the instructions name no conversion tool, go with `pdftotext`, but write that in `run.md` and at the top of the report.
- **If docling is available**, request JSON and markdown together (`to_formats=json,md`, `image_export_mode=embedded`).
  Take the structure (headings, lists, tables, figure positions) from the JSON, the figure data from the base64 in the markdown, and the table contents from the cell grid in the JSON (E3).
  - Read `status` and `errors[]` in the response. Even when `task_status` is success, the conversion may have failed (E30).
  - docling's box coordinates have a different origin in each pipeline (bottom-left in the standard pipeline, top-left in VLM). Align the origins before comparing coordinates.
- **If docling is not available**, extract the text with `pdftotext -layout` or PyMuPDF. This path was never measured in tr-agent -- heading depth,
  lists and tables are lost, so run the checks below more closely. For a small document you may read the PDF page by page yourself and write the markdown.
- **Scanned PDF**: the choice of OCR engine is still open (E2). docling + tesseract (which gives word boxes and confidence scores) read 14/14 pages in tr-agent's measurement.
  If Korean is mixed in, `kor.traineddata` must be installed (if it is missing, it is silently ignored). When an open book is scanned, the edge of the facing page is read
  as body text -- compare the OCR result with the page image, and do not try to fix it by telling the OCR model to "ignore the margins" (E2).

**Conversion checks** -- show the results to the user and ask whether to go on to translation.

| Check | Criterion | Evidence |
|---|---|---|
| Characters per page | For each page, conversion result / PDF text layer (`pdftotext -f N -l N`) >= 0.2. Leave out the cover and figure pages (where the baseline is near zero). Strip base64 before counting. Markdown has no page boundaries, so count with the text in the docling JSON -- which then includes headers and footers. A footer paragraph dropped from the markdown (199 characters in the Nature paper) does not show in this ratio; the next row catches it | E30 |
| Discarded text | List the text that docling classified as page_header, page_footer or footnote and that is longer than 30 characters. The markdown export discards these -- in the Nature paper an author-affiliation paragraph was classified as a footer and disappeared | below |
| When to stop | pages with a text layer < 40% -> "redo it as a scanned PDF"; pages converted successfully < 40% -> "the converter cannot read it" | E5, E30 |
| Figures | number of figures in the source = number of figures in the output, 0 empty figures | E3 |
| Tables | 0 raw JSON such as `{"self_ref"`; every table is a markdown table or a placeholder with its page number | E3, E35 |
| Code | Do code blocks contain line breaks? If not, see the fixes below | E4 |
| Lists | No section with a heading and an empty body; number of list items in the source vs. in the output | E3 |
| Headings | Not every depth is 1; no fake headings (`# The M`, a lone number, code comments, a header repeated on every page) | E29, E26 |
| Missing numbers | `python3 -I $T convert-check <converted markdown> --pdf <source.pdf>` -- lists the decimals and percentages in the PDF text layer that are not in the conversion output, with the page number and the line. Whole table cells that were dropped are caught here (per-page character counts do not show them). Things that may legitimately be missing, like tick labels in figures, are caught too; if a value belongs to a table or the body text, put it back during clean-up | E43 |
| Joins across regions | On pages with a two-column layout, boxes or captions, read each paragraph from start to end. Even when every check above passes, text from another region may be attached in the middle of a sentence | below |

**Fixes** (digital PDF, when font information is available)
- **Code line breaks**: re-read the PDF text layer using the code box coordinates the converter gave. In PyMuPDF always turn on
  `TEXT_PRESERVE_LIGATURES | TEXT_PRESERVE_WHITESPACE` (without them, underscores become spaces). If the recovered text is not a substring
  of the converter's text, keep the original. For a scanned PDF, mark it "needs checking against the source" (E4).
- **Text inside figures**: text that lies entirely inside a figure box, and text the converter marked as belonging to a figure, is left out of the translation units. But keep it
  if it is in the body font. If a figure box wraps whole code or body text, the box is only a grouping, so treat what is inside as its own type (E28).
- **Heading depth**: take it from the PDF bookmarks (`/Outlines`) if present, otherwise from the printed table of contents, otherwise from the section number (number of dots + 1).
  From the headings fixed this way, learn "font -> depth" and apply it to unnumbered headings in the same font; if one font maps to two depths, decide nothing.
  "Headings" set in the body, code or caption font, and "headings" inside figures, are not headings (E29).
- **Do not throw away facts the converter gave you**: if you drop captions, footnotes, header markers and the figure-caption links, footnotes get mixed into the body and captions disappear.
- **Recover text classified as headers and footers** (same real run). The author affiliations and correspondence address at the bottom of page 1 were classified as page_footer and
  dropped from the markdown. Put back in place, during clean-up, anything that is not a page number or a journal name. If you find it after translation is done, re-segment the corrected source and
  carry the old translations over with `carry` (§9 step 5) -- this is what was done for the Nature paper in run-002. Catching it at the conversion stage is cheaper.
- **Check two-column layouts and boxes by reading them** (this skill's first real run, 2026-12-03). On a 6-page Nature paper, docling 1.14.3 passed every check in the table,
  with per-page character ratios of 0.99 to 1.24 and figures 4/4, yet in three places text was joined across regions in the middle of a sentence (the end of the Figure 2 caption into a box
  paragraph, the end of a box sentence into a body paragraph, the end of the Figure 3 caption between body paragraphs). The running header on even pages became three headings, and the two boxes ended up
  in the middle of the body. Where a paragraph ends without terminal punctuation or a sentence is grammatically cut off, compare the `prov` coordinates (page, box) in the JSON with the PDF text layer
  (PyMuPDF blocks) to find where the text came from. Make the fix in code during clean-up (`clean.py` in the run directory), and verify it by counting characters
  without whitespace.

## 2. Clean-up -- fix the source before translation

**Input**: the conversion result. **Output**: `source.md`. Do clean-up in code; do not have an LLM rewrite the text (E37).

- **Join sentences broken across a page break** (E6). Join only when all of these hold:
  the page changed, or a figure, table or code block sits in between · the preceding paragraph ends without `.?!:` · the following paragraph starts with a lowercase letter ·
  the preceding paragraph does not end with something like "such as" that opens what follows · it is not a list, caption or table of contents. For words hyphenated across lines (`atten-` + `tion`), delete the hyphen
  and join. Move any figure or caption that was in between to after the joined paragraph.
  **Do not join two paragraphs on the same page with nothing between them** (they were mostly command lines, table fragments and word lists).
  - Check after joining: apart from whitespace and the deleted hyphens, the text must be the same as before joining. If it is not, drop that join.
- **Join headings cut by a line break.** When the converter splits a long heading over two lines, the markdown gets a heading + a paragraph, and one heading is split
  into two translation units. The translator, trying to fit Korean word order, then puts into each unit a meaning that differs from its source fragment. `segment` reports lines that follow a heading
  directly without a blank line, so look at the source, join what should be joined, and segment again. In a 14-page scanned paper (converted with docling) this turned up 8 places, and all 8 were cut
  headings (this skill's trial, 2026-12-03 -- found because a translation subagent reported that one heading had been split into two ids).
  If the markdown never puts a blank line after headings, every heading gets reported -- then look at a sample and move on.
- **Running headers/footers**: delete them only when a line repeated verbatim on 3 or more pages (a copyright notice, the book title) shows up between body paragraphs, and
  list what you deleted in `run.md`. There is a record of this doing harm when run unconditionally (E34).
- **Remove the spaces the converter inserted** (E40). The converter inserts spaces where the font changes and around the dots and slashes of URLs
  (`https://github . com/ a/b`, `( RLM )`, `RLM-Qwen3-8B ,`). The translation model copies them as they are (「있다 .」, 「P 가」),
  so remove them from the source before segmentation. Run it first without `--out` to see how many places there are and a sample, and if nothing looks wrong, write:
  ```bash
  python3 -I $T despace source.md                    # only counts. See more of the changed places with --show N
  python3 -I $T despace source.md --out source.md    # verifies the characters are the same once spaces are removed; if not, writes nothing
  ```
  - What it fixes: spaces inside URLs, email addresses, spaces inside parentheses around a single word, spaces before `.,;`, spaces around the decimal point of percentages (`28 . 3%`). Fenced code, `$$` blocks, and inline code and math are not touched.
  - What it does not fix (decide separately if you see them): `\_` (a normal escape; removing it may turn text italic), entities such as `&lt;` (the characters would change),
    decimals like `3 . 5` (cannot be told apart from a sentence end -- a ` . ` between digits is left alone. At one point `γ = 0 . 9` was split into `0. 9` and the inline math became `$\gamma = 0$. 9`, E49),
    spaces before a colon, URLs cut at a hyphen at the end of a line.
  - In many documents "none" is normal (two papers with a clean text layer had 0 and 1 places). Even if it is 0, write in `run.md` that you ran it.
- **Check that the source language is English.** If it is not, stop (E31).

## 2.5. Formulas -- name the formulas that could not be read, render them as LaTeX one by one, and put them in after assembly

**Input**: the docling JSON, the source PDF, the converted markdown. **Output**: `formulas.json`, formula images, the source with named markers, and, after assembly, the translation with `$$` blocks.
If the conversion output contains no `<!-- formula-not-decoded -->` at all, skip this.
**Before starting, decide which route will render the formulas.** There are three:

| | Renders the formulas | Recommended | What it needs |
|---|---|---|---|
| 1 | a frontier model (API) | claude-sonnet-5-5 | an API model that takes image input |
| 2 | a local model | qwen4-35b | a local model that takes image input (the image-input field in the calling tool's model list) |
| 3 | TexTeller (a formula-only recognition library) | -- | the Python package `texteller` 1.0.2 and about 1.2 GB of weights. Check that `python3 -c "import texteller"` works |

- **If the translation and review models are frontier models, take route 1** (without asking; write it in `run.md`). **If they are local models, it is route 2 or 3** -- check which can be used,
  then ask the user which of the two to take. If only one can be used, take it and write the reason in `run.md`. If the user has specified a route, follow it.
  In an unattended run whose instructions name no route, take route 2 (route 3 if 2 is unavailable) and write it in `run.md`.
- If the chosen route cannot be used (no model that reads images, no package), say so and ask for another number. **If none of the three works**, do only the naming and the position check
  in this stage and leave the formulas as images -- do not have LaTeX written from the text layer alone.
- The route changes only the "render" step in (4) below. Cropping the images, the position check, the code checks, **review** and insertion are the same for all three. With route 3 too, review is done by a model that reads images --
  without one, the formulas route 3 rendered cannot pass review either and stay as images.
- Measured (E50, 116 images from two books, judged by opus, 1 run each): approved -- qwen4-35b 51 of 60, sonnet 52 of 56, TexTeller 49 of 60 and 45 of 56
  (54 of 56 on images with the neighbouring lines trimmed). TexTeller renders everything visible in the image, so opening the trimmed images matters even more.

```bash
# (1) right after conversion, before clean-up: crop an image of each formula and name the placeholders
python3 -I $T formula-batches convert/doc.json --pdf <source.pdf> --out-dir formulas --out formulas.json \
        --template $TPL/formula.txt --mark <converted markdown>          # <!-- formula-not-decoded --> -> <!-- formula:f0001 -->
# (2) do the clean-up (§2). Markers may be moved, but must not be deleted
# (3) ask the model only about formulas whose position is suspicious, and move the markers
python3 -I $T formula-positions source.md formulas.json --src-dir formulas --out-dir formula-pos --template $TPL/formula_position.txt
#   -> model (one that reads images). Answer {"decision": "KEEP|MOVE", "after": <block number>}
python3 -I $T formula-move source.md formula-pos --formulas formulas.json --out source.md
# (4) render the formulas and review them -- this may run separately from translation (if there are many, use the calling tool's concurrent execution)
#   formulas/f0001.prompt.txt (+ the image listed in .prompt.files) -> model -> formulas/f0001.out.json (one ```latex fenced block, not JSON)
python3 -I $T formula-merge formulas.json formulas --out formulas.json            # bracket pairs, equation numbers, missing symbols
#   with route 3, instead of the two lines above (not a model call; only this script needs the packages, and it exits with 2 without them):
#   python3 $S/run_texteller.py formulas --out formulas/texteller.json            # $S = the skill's scripts/
#   python3 -I $T formula-ocr-merge formulas.json formulas/texteller.json --out formulas.json   # normalization (number -> \tag, split -> aligned), then the same code checks
python3 -I $T formula-review-batches formulas.json --src-dir formulas --out-dir formula-review --template $TPL/formula_review.txt
#   -> review model (a different model from the one that rendered them). The answer is a `DECISION: APPROVED|PATCH|REJECT` line, a `WHY:` line, and a ```latex block only when patching
python3 -I $T formula-apply-review formulas.json formula-review --out formulas.json
# (5) after assembly (§8), find the markers in the translation by name and replace them
python3 -I $T formula-apply out/<document>.ko.md formulas.json --out out/<document>.ko.md --image-prefix formulas/
```

- **Name the placeholders.** Without names, pairs can only be matched as "the n-th placeholder in the source = the n-th formula from the converter", so moving or deleting one
  placeholder during clean-up misaligns everything after it. `segment` treats a named marker (`<!-- formula:f0001 -->`) as a block not to translate and puts it back unchanged
  at assembly, so the substitution can wait until the very end. That is why formula rendering runs separately from translation, and rendering one formula again does not touch the translation.
- **Code suspects the position, and the model decides.** There are two signals of suspicion: equation numbers do not increase in the order the formulas sit in the document, and the converter's reading order
  does not match the position on the page (above the preceding item on the same page). Legitimate cases such as formulas in footnotes are caught too, so these are candidates. The model gets the page image, the formula image,
  and a numbered list of the 10 blocks before and after, and answers only "keep" or "after block N" -- **the model does not rewrite the source.** `formula-move` moves only the one marker line,
  and verifies that the characters, apart from the marker, are the same except for whitespace. If the marker was splitting a sentence (the text before ends without sentence-final punctuation and the text after starts lowercase), it joins that place.
  Measured in E42 -- 4 suspects among 86 formulas in chapter 4 (1 moved), 8 suspects among 327 in the whole book (1 moved).
- **Trim neighbouring lines off the formula images** (when `formula-batches` crops the images, E50). When the converter's formula box takes in a body-text line above or below, cut-off glyphs remain at the image edge,
  and the model renders them too or merges a line of a neighbouring formula into the formula. The image is split into horizontal bands (groups of rows with ink); among the bands touching the very top or bottom,
  the low ones (only part of the glyphs caught) or those also touching a side edge are dropped, along with side-cut bands further in from them (a whole body-text line caught inside), and the image is cropped again.
  A band touching the edge that is tall with empty sides is a line of the formula and is kept (the box fit the formula tightly); if no band would be left, the image is left as is. Trimmed formulas show up in `formulas.json`'s
  `trimmed` and in the output of `formula-batches` -- **open a few of the trimmed images to see that no line of the formula was cut.** What it cannot trim: small pieces that touch neither the edge
  nor the sides, such as a subscript of a neighbouring formula. If the answer's `\text{...}` holds four or more words not in the text layer, it is taken as a rendered body-text sentence and not accepted.
- **Formulas are not received in JSON.** LaTeX's backslashes and braces collide with JSON. If the model writes a single backslash, `\\frac`, `\\theta`, `\\tag`,
  `\\beta`, `\\nabla`, `\\right` are read by JSON without any error as "form feed + rac", "tab + heta" (because `\\f \\t \\b \\n \\r` are control characters), and if it doubles them and gets it wrong,
  the whole answer breaks. So formulas are received as a ```` ```latex ```` fenced block, and reviews as a decision line and a fenced block. The old form (`{"latex": ...}`) is still read, but
  not accepted if there are signs of conversion into control characters (E42).
- **One call per formula.** Do not group several like a translation batch -- one image must pair with one answer so that review can compare them one by one.
- **The image is authoritative.** The text-layer characters (`orig`) have superscripts, subscripts and fractions flattened onto one line, so writing from them alone invents the shape.
  In a run where one session rendered everything from the text layer alone, 1 in 3 formulas had a superscript turned into a subscript (E42).
- **What the code checks look at**: pairs of braces, `\left`/`\right` and `\begin`/`\end`, environments that cannot be used inside `$$` (align etc.), `\tag` inside aligned (these are not accepted);
  whether the equation number matches `\tag`, and whether an equation number not in the text layer has come into the LaTeX (these are not accepted either -- when the converter's formula box takes in a line of a neighbouring formula,
  the model renders the two lines as one formula, and review approves it as it appears in the image. This happened to 3 formulas in 20 pages, E49. "Only the formula carrying the text layer's number" was added to the question template and the review template);
  whether the words, Greek letters and digits of the text layer are in the LaTeX (this one is left as a watch item and passed on to review). Code cannot see whether the shape is right.
- **What review looks at**: against the image -- superscripts and subscripts, hats and bars, bold and italic, the ranges under sums and arg max, missing symbols, equation numbers.
  Only approved and patched formulas go in as `$$` blocks. Rejected ones, unanswered ones, and ones whose patch failed the code checks **stay as images**
  (`![수식 f0001](formulas/f0001.png)`). List them in the report. Running `formula-batches` again asks only about the rejected ones.
- **`formula-apply` stops if the names do not match**: a name not in the list, a formula not in the source, a name that occurs twice. If formulas with a suspicious position
  remain undecided, it says so. An old source with only unnamed placeholders is paired in order (then the counts must be equal).
  When moving the images into the final document, copy `formulas/*.png` to `out/formulas/`.
- **What it does not do**: inline math (broken like `x 0`, `g ( ·; θ )`) is handled by §2.6, not this stage. Formulas docling already read as `$$` are not asked again.
  Formulas for which docling did not even leave a placeholder cannot be found.

## 2.6. Inline math -- code finds the broken spans, and the model answers only the LaTeX of each span

**Input**: the cleaned-up source (`source.md`), the docling JSON, the source PDF. **Output**: `inline.json`, paragraph images, the source with the spans replaced by `$...$`.
The converter outputs inline math as characters with subscripts and superscripts flattened out, like `π θ ( a t | s t )`, `∑ T t =1 r t` (1,189 spans in 520 paragraphs of the 315-page book).
If `inline-math source.md` reports 0, skip this. **If there is no model that reads images, do not do it** (subscripts are not in the text layer).

```bash
# on the source after clean-up (§2) and formula positions (§2.5 (3)), before segmentation (§3)
python3 -I $T inline-math source.md --doc-json convert/doc.json --pdf <source.pdf> --out-dir inline --out inline.json --template $TPL/inline_math.txt
#   inline/m0001.prompt.txt (+ the paragraph image in .prompt.files) -> model that reads images -> inline/m0001.out.json (`number: LaTeX` lines, not JSON)
python3 -I $T inline-math-apply source.md --index inline.json --out-dir inline --out source.inline.md   # inserts only answers that pass the character check
python3 -I $T inline-math-review --index inline.json --src-dir inline --out-dir inline-review --template $TPL/inline_math_review.txt
#   -> review model (a different model from the one that rendered them). The answer is `number: OK | corrected LaTeX | REJECT`
python3 -I $T inline-math-review --index inline.json --out-dir inline-review --apply
python3 -I $T inline-math-apply source.md --index inline.json --out-dir inline --out source.inline.md   # insert again with the review results. §3 segments this file
```

- **The source sentences do not pass through the model.** Code holds the position and the characters of each span, and the model is asked only, with the paragraph image, for "the LaTeX of the span marked ⟦1: ...⟧".
  `inline-math-apply` replaces only the spans with `$...$` and leaves the characters outside them as they are. If the source has changed since the spans were found, it stops without inserting --
  so **write the result to a different file (`source.inline.md`) and leave `source.md` as it is** (inserting again after review also starts from `source.md`).
- **Rules for finding spans**: places where two or more Greek letters, math symbols, operators, single-letter variables, digits, brackets or function names like `log` `Pr` follow one another. One-token spans (`θ`, `t`)
  read fine as they are, so they are not kept. Punctuation and unpaired brackets stay outside the span, and spans with unbalanced brackets (half a formula) are not produced.
  A lone dot between digits is taken as a decimal point (`γ = 0 . 9`), and a colon between math pieces as range notation (`G t : t +1`, `r 1: T`), so neither breaks a span. A short capitalized name
  right before math (`Adv π ( s, a )`, `TD λ`) goes into the span. Spans that start with an operator (`= 1`, `≥ V π` -- the left-hand side is a word, outside the span) and
  reference numbers (`Figure 5.5 (c-d)`) are not produced.
  What it misses: when a word is a subscript (`h last`, `Pr knn`, `seq x,y`), the span breaks at the word. Arithmetic examples (`5 + 5 = 10`) are caught too (harmless).
  Algorithm pseudocode that the converter flattened onto one line (`5 G k = ∑ ... 6 δ k = ...`) is not the target of this stage -- keep it as a code block during clean-up.
- **What the code checks look at**: whether the LaTeX has the same counts of the span's Latin letters, Greek letters and digits (if any are added or lost, the model touched something outside the span),
  bracket counts, brace pairs, `$` `\tag` `\begin`, answers that start with a subscript. If the model leaves out the article `a` at the start of a span (`a d -dimensional`), the span is shortened to start after it.
  Spans that fail a check and spans the model answered SKIP for **stay as in the source.** Code cannot see the shape (subscript or superscript, bold) -- review does.
- **They are masked during translation.** `segment` masks `$...$` as a placeholder before sending, because translation answers are JSON and LaTeX backslashes break (§2.5).
  `check` reports `inline-math` if a `$...$` from the source is not in the translation unchanged. If there is a space after the opening `$` or before the closing `$`, it is not treated as math (money).
- Measured in E48 -- on 14 pages never seen before, 115 of 119 spans were inserted (qwen4-35b, 52 calls, 113 seconds), and review by a different model (opus) corrected 11.

## 3. Segmentation

```bash
python3 -I $T segment source.md --out units.json [--style-guide "style and proper-noun guidance"]   # default: tr-agent's technical-document style, plain declarative (-다)
python3 -I $T assemble units.json --out /tmp/rt.md --source-only   # round-trip: must be identical except for whitespace
```

- Units: a paragraph is split into sentences; a heading, a list item, a quotation and a table cell to be translated each become one unit. A list item is not split
  into sentences (same as tr-agent).
- Blocks that are not translated: fenced code, `$$` math, HTML blocks and comments, image-only lines. Assembly puts them back in place.
  A line that starts with an inline tag (`sup`, `sub`, `b`, `i`, `em`, `span`, `a`, etc.), like `<sup>3</sup> This footnote ...`, is a paragraph, not an HTML block -- it is translated.
  If an HTML block still contains English sentences, `segment` and `check` report it (it would be left out of the translation; 8 footnotes were once left in English that way, E49).
  **Footnotes**: the converter puts footnotes in the middle of the body or at the end of the page. During clean-up, separate them into paragraphs that start with `Footnote 3: ...` or `<sup>3</sup> ...` (both get translated).
- Ranges kept in the source language: everything from a `<!-- notranslate -->` line to a `<!-- /notranslate -->` line (both lines included) does not become translation units and is carried over
  verbatim. During clean-up, wrap what the user decided to keep in the original, such as bibliography entries. If the closing line is missing, `segment` stops.
- Table cells: translate only cells that contain words. Leave identifiers (`create_image`, `camelCase`), numbers, short uppercase abbreviations and code cells as they are (E35).
- Masking: model control tokens inside sentences, such as `<|...|>` and `[EOS]`, and any `{{...}}` already in the source are masked as `{{M1}}` (E12).
  The pattern list is the same as tr-agent's production configuration. Bracketed citations like `[Smith]` are masked too -- they come back unchanged, so this does no harm.
- The sentence-splitting rule is the regex that tr-agent refined in real use in V2 (no split after the abbreviations `Fig.`, `Dr.`, `vs.`, after ordinals like `1.`, or after `Chapter 3.`),
  plus two additions (Nature run, 2026-12-03): no split after initials (`A. Smith`) (one sentence of the acknowledgments had been split into 6
  units), and no split inside parentheses before they close (one parenthetical had spanned two units, so the opening and closing parentheses ended up in different translations). If you change the rules,
  run `selftest` and the round-trip again. A changed rule changes unit ids, so bring it into a run in progress only through `carry` (§9 step 5).
  Fixed (2026-12-03, two arXiv papers): the abbreviation rule had never worked at all. The check runs at the position after the period, but the abbreviations were written without the period, so
  only cases followed by a number, like `Fig. 3`, happened not to be split (there is never a split before a number anyway), and `App. B` was split into two units. A period was added to each abbreviation,
  and `App.` `Sec.` `Figs.` `Eqs.` `Thm.` were added. Examples followed by an uppercase letter (`vs. Baseline`, `Dr. Smith`, `App. B of`) were added to `selftest`.
  Fixed (2026-12-09, the 43-page RLM paper): `e.g. RLM(GPT-5, depth=2)` was split into two units, so the translation broke off at 「예를 들면.」 and `fixpunct` added a period
  at its end. `e.g.` and `i.e.` were added (abbreviations that do not end a sentence). Sentence-initial `E.g.` `I.e.` and `cf.` were added too (2026-12-10; `etc.` and `et al.` can end a sentence, so the split after them stays). If you find this after translation, `carry` joins the old pieces when carrying them over, so send only that unit back to review.

## 4. Glossary

**Output**: `glossary.json` = `{English term: Korean rendering}`. Both translation and review receive it.

```bash
python3 -I $T keyword-batches units.json --out-dir terms --template $TPL/keyword.txt   # asks once per 20,000-character window
#   send terms/k0001.prompt.txt to the model and write the answer (a JSON array) to terms/k0001.out.json
python3 -I $T keyword-merge terms --out terms.json [--seed index_terms.json]
python3 -I $T keyword-heads terms.json units.json --out terms.json   # adds the last words of several compounds as stand-alone candidates
python3 -I $T keyword-frequent terms.json units.json --out-dir terms --template $TPL/keyword_frequent.txt   # frequent words with no stand-alone entry, 40 at a time
#   terms/q0001.prompt.txt -> terms/q0001.out.json ({"terms": [chosen words]})
python3 -I $T keyword-frequent-merge terms.json --out-dir terms --out terms.json                       # adds only what the model chose
python3 -I $T kwic units.json terms.json --out kwic.json          # collects usage examples and drops terms that are not in the body
python3 -I $T glossary-batches kwic.json --out-dir terms --template $TPL/glossary.txt   # 25 at a time
#   terms/t0001.prompt.txt -> terms/t0001.out.json ({term: {ko, polysemy}})
python3 -I $T glossary-merge terms --out glossary.json
python3 -I $T glossary-check glossary.json --out-dir terms --template $TPL/glossary_check.txt --kwic kwic.json   # candidates with diverging renderings, 15 groups at a time
#   terms/c0001.prompt.txt -> terms/c0001.out.json ({"fix": {term: new rendering}})
python3 -I $T glossary-fix terms --glossary glossary.json --out glossary.json
```

- **Extract from the whole document** (E16). Sampling only the beginning, middle and end leaves gaps, and missing just three entries from the glossary lowered compliance by 15.9 percentage points (E14).
- **If the book has an index at the back, use it as the seed** (`--seed`). Turn the index entries into a JSON array and pass it in. Do not translate the index separately (E16).
- **Choose one rendering after looking at the usage examples.** For each term, show three contexts from the document (110 characters on each side). When terms were asked one at a time without context, the entries came out inconsistent with each other.
- **Do not ask about terms that are not in the body** (`kwic` drops them). Not asking keeps the model from labeling them "polysemous" without evidence.
- **Drop polysemous words from the glossary** (`polysemy: true`). A mechanism that picked the sense sentence by sentence gave no benefit (E39).
- **Ask 25 at a time.** When all 252 were asked at once, prose came back instead of a mapping table (E16). `glossary-merge` counts polysemous words, empty answers, renderings
  longer than 20 characters (usually an explanation came back instead) and terms that were never asked. **Tell the user the number of entries, and stop if there are none.**
- **Give the last word of compounds a stand-alone entry** (`keyword-heads`, E41). If the term candidates have `downstream tasks` and `seed tasks` but not `task`,
  the glossary does not decide `task`, and where it is not part of a compound each translation batch renders it its own way (in one chapter: 과제 37, 태스크 22, 작업 30).
  The last word of three or more compounds (or of two or more, if it occurs over 30 times in the text) is added to the candidates. The rendering is decided by the glossary stage,
  and `glossary-check` checks that it agrees with the compounds. What it misses: words that are not used as a last word (the parameter of `parameter-efficient`) -- the next item catches those.
- **For frequent words with no stand-alone entry, code produces candidates and the model chooses** (`keyword-frequent`, E47). Words that never occur in a compound (`training`,
  `parameter`) are invisible to `keyword-heads`. Code lists, with usage examples, the words that occur on their own 8 or more times per 10,000 words of text (at least 6 times) -- occurrences inside
  compound entries are not counted -- and the model picks only the "terms whose rendering must be fixed to one". Why code does not add them by itself: most candidates are common words
  (of 80 in the 43-page paper, the model picked 8). Fixing a rendering for common words makes the sentences stiff. Abbreviations (two or more capitals) and plurals of words that already
  have a stand-alone entry are not put among the candidates -- when they were, the glossary gave `RLMs` a spelled-out rendering and the text got one more form.
  LaTeX commands and glyph names (`/epsilon`) in inline math (`$...$`) are not counted as words -- when they were, `gamma`, `lambda`, `max` came up as terms and the glossary compliance check
  filled with false alarms (E49). The glossary compliance check does not look at characters inside `$...$` either.
  **Run it before `kwic`.** That way the added words go through the glossary question and `glossary-check` (`glossary-check` catches a stand-alone entry that disagrees with the compounds).
  Words the model does not pick still diverge (in the 20-page test, neither model picked `task` -- in that text it was used as a common word).
- **Fix disagreements between glossary entries before translation** (E41). Because terms are asked 25 at a time separately, each call renders the same word differently
  (`fine-tuning` 파인튜닝 / `supervised fine-tuning` 지도 미세조정). Translation follows the glossary, so this becomes inconsistency in the text as it is.
  `glossary-check` produces **candidates**: entries with the same English last or first word but different Korean, entries that do not use the piece most of the group uses,
  entries that differ only in spacing, different terms that got the same rendering (inference and reasoning both 추론), renderings mixing in Chinese characters.
  More than half of the candidates are not things to fix (탐색 and 검색, rendered differently because the meanings differ). So the model is asked and returns only the entries to fix (with `--kwic`,
  one usage example from the document goes into the question for each entry -- you need a usage example to tell whether the meanings are the same), and `glossary-fix`
  changes only the renderings of the terms that were asked. It runs once -- do not repeat it to bring the remaining candidates down to 0.
  What it misses: synonyms made of different words (`child class` and `subclass`), and words with no stand-alone glossary entry diverging in the text (`task`).
- **Renderings the user gives always win.** Write them over `glossary.json` and record them in `run.md`.
- **No forced substitution.** Replacing strings after translation is done only for product names, abbreviations and code identifiers, never for common nouns
  (it breaks Korean particles, E17). Give the glossary only as reference material in the translation prompt.
- **Term matching rules**: strip only plural inflection, on both the term and the body (`layers` = `layer`, `matrices` = `matrix`), and match on word boundaries.
  Do not strip derivations (`encoder` and `encoding` are different terms). Each batch carries only the terms that appear in that batch (`batches --glossary`).
  Numbers count as words too (`GPT-2` differs from `GPT-4` -- tr-agent's rule dropped numbers, which made the two the same). Plurals of uppercase abbreviations (`APIs`) are
  stripped. Plurals ending in as/ases, such as `personas` and `biases`, cannot be stripped -- when `kwic` reports such a term as missing from the body, check the source.

## 5. Translation

```bash
python3 -I $T batches units.json --out-dir batches --glossary glossary.json --template $TPL/translate.txt
#   send batches/b0001.prompt.txt to the translation model and write the answer, as it is, to batches/b0001.out.json
python3 -I $T merge units.json batches --out translated.json
python3 -I $T batches translated.json --out-dir batches --glossary glossary.json --template $TPL/translate.txt  # missing units only
python3 -I $T merge translated.json batches --out translated.json
```

- **Take only `{id: translation}` from the model** (E7, E9). We reattach the source, heading markers and list markers ourselves. Write the answer untouched
  to `.out.json` -- even if text or code fences come before or after it, `merge` extracts it.
- **Batch size**: the default is 3,200 source characters (about 800 tokens). Paragraphs, list items and table rows are grouped without being split. Values for small local models
  are not included in this repo. For the session model (Claude) there is no measured value -- if you make batches large, watch whether missing units and unrequested keys increase.
- **What `merge` shows**: missing units, unrequested keys (with the actual keys and values), unreadable outputs, placeholders that did not come back, and empty values (E8, E13).
  Group only the missing units into the next round (`g02_...`). Send the same input again unchanged only after a transport failure (E25).
- **Safe to run repeatedly**: for each unit, `merge` uses only the answer from the batch that asked about it last; it does not overwrite units that are already filled, and it does not fill again
  from a batch it has already used once. So a unit emptied by a review rejection is filled only after a batch for a new round (a `g0N_...` made by `batches`) exists.
  A batch that asked about a source different from the current one is not used for that unit and is counted as `stale` (if you re-segment and keep the old `batches/`, the ids point at different
  sentences -- the same holds for `apply-review`).
- **Do not include the table of contents, summaries or abstracts** (E15). Review comments go, as `reference-feedback`, only into the re-translation of rejected units.
- **Temperature**: for translation, the model vendor's recommended value; for verdicts and correction, 0 (E36). These were measured by calling the model directly. When the model is called through an agent, the calling
  side may not be able to set the temperature (the calling tool's skill tells you) -- then write the actual value in the model definition in `run.md`, and watch whether verdicts
  waver (the same batch judged differently from run to run). Do not quietly change the settings.
- **The way to the model**: as in the contract table of SKILL.md, send `batches/` with the commands that the environment's subagent-call skill defines
  (`.prompt.txt` -> `.out.json`). If there is no such tool, do not translate directly or guess a model server address; report and stop.
  "Send it to the model" for the glossary (§4), review (§6) and style correction (§7) is the same way -- only the directory changes to `terms/`, `review/`, `style/`.
- **Provenance of answers**: `merge` and the others accept only answers whose provenance stamp (`X.out.meta.json`), left by the calling tool, matches. Editing a received answer (including stripping a fence
  or rewriting the JSON) changes the hash and the answer is refused -- `merge` already reads fences and invalid escapes such as `\_`, so there is no reason to edit.
  There is no exception option -- when an answer is refused, get it again through the calling tool, or stop and report.
- **Do not take answer files through a bare subagent tool.** An `.out.json` written by an agent that the tool spawned has no provenance stamp and is refused.
  Send the prompts through a means that leaves the stamp (the calling skill's script). In another environment, when batches are handed to subagents one at a time, that environment's
  calling skill has to define how the stamp is left, and no more than five are dispatched at once.

## 6. Review

```bash
python3 -I $T review-batches translated.json --out-dir review --glossary glossary.json --template $TPL/review.txt
#   send review/r0001.prompt.txt to the review model and write the answer to review/r0001.out.json
python3 -I $T apply-review translated.json review --out translated.json
python3 -I $T batches translated.json --out-dir batches --glossary glossary.json --template $TPL/translate.txt
#   rejected units are grouped as g0N_..., units that reached the reject limit as g0N_x.... Have the review model translate the _x batches
python3 -I $T merge translated.json batches --out translated.json
#   then review-batches -> apply-review again. Only newly translated units go to review
```

- **The reviewer is a different model from the translator** (chosen). If the session model is the only one, use a fresh subagent whose only job is comparing against the source, and note in the
  final report that independence is weak. In that case the deterministic checks (§9) carry more of the load.
- **Input**: source and translation side by side (`{id: {en, ko}}`), the glossary entries that appear in that batch, and the style guidance. The style guidance in `units.json` goes into the translation template and
  the review template as the same text -- once it was written differently in the two places, and reviewer translations came out in polite style (`합니다`체) (E23).
- **Verdicts**: `APPROVED` · `PATCH` (a typo, a single term -- fix only that sentence through `patches`) · `REJECT` (the meaning is wrong or missing -- the batch is
  translated again). A rejection with a score of 4 or higher is not accepted; turn it into an approval and report it (E21 -- in tr-agent this rule never went beyond design).
- **Reject limit 2**: if a re-translated unit is rejected again, it is marked `rescue` and grouped into an `_x` batch in the next round. The review model
  translates that batch itself, and the final report lists those units as "reviewer translations" (E22).
- **If the cause is the source** (`cause: source`), open that passage in the conversion result before re-translating. A broken source breaks in the same place no matter how many
  times it is translated again (E1). If the source can be fixed, fix `source.md`, redo everything from segmentation, and carry the rest of the translations over with `carry`
  (§9 step 5).
- **What review cannot see**: review let through almost every lost sentence-final punctuation mark and almost every pair misalignment where a neighboring unit's translation came in (E18). The deterministic
  checks in §9 catch these. When the review input is large, the reviewer misses defects (E32) -- values for small local models are not included in this repo.
- **If a review response cannot be read**, that batch stays unreviewed and the next `review-batches` groups it again. Count how many.

- **Send units caught by the code checks back to review** (`review-flags`, E43). The review model sometimes approves a terminology mismatch as "consistent" -- if it is not told what
  was caught, the same answer comes back. `review-flags translated.json --glossary glossary.json --out translated.json` clears the review mark of units flagged for a glossary term not followed,
  English left untranslated or a missing citation, and writes the reasons on the unit. The next `review-batches` puts those reasons (`flags`) into the review question.
  It runs once. Whatever is still left goes into the report.
- **To send translated units back to translation**, `retranslate translated.json --ids u00012,u00013 [--feedback "..."] --out translated.json`.
  It empties the translation (the old one goes into history) so the next `batches` groups it. Do not edit `translated.json` by hand.
- **Review outputs may be received in several folders.** `apply-review` remembers the applied batches by "name + hash of what was asked".

## 7. Post-processing

```bash
python3 -I $T style-batches translated.json --out-dir style --template $TPL/style.txt   # optional: when polite style is mixed in
python3 -I $T style-merge translated.json style --out translated.json
python3 -I $T despace translated.json --out translated.json                            # always: converter spaces left in the translation
python3 -I $T fixpunct translated.json --out translated.json                           # always, and last
```

- **Style correction is optional.** `check` counts the sentences in polite style. If they are mixed in, correct 10 sentences at a time, at temperature 0, with reasoning off (E23 -- pass the reasoning level to the calling tool; for temperature see "Temperature" in §5). tr-agent
  sent all the prose in scope; here only the sentences that end in polite style are sent -- this removes the chance of damaging sentences that are already right, and it has not been measured.
  Lines whose number does not match, empty lines and lines that lost a placeholder are not applied; the original sentence stays.
- **Do not change sentence endings with string rules** (`합니다` -> `한다`, polite to plain). With adjectives this produces ungrammatical sentences (175 of 661, E23).
- **Space clean-up in the translation** (E40): `despace translated.json` fixes the translations (ko), the spans carried over untranslated (bibliography), and the lines that are not units.
  The source (en) and code are left alone. In the translation it also attaches particles spaced after Latin text, digits and math (`P 가` -> `P가`). A particle right after a URL is
  not attached (the link would swallow the particle). **A particle after inline math is corrected to match how the formula's last symbol is read aloud** (`$V_k$은` -> `$V_k$는`, `$x_n$는` -> `$x_n$은`,
  `$x_1$으로` -> `$x_1$로`). The translation model sees math only as a placeholder, so it picks particles without knowing the final consonant -- in two runs about half of the particles after math were wrong (E49).
  Formulas ending in a superscript, a fraction or a word (`\max`, `\text{ref}`) are not touched, because their reading is unknown. The 「이」 after an enumeration marker (`a)`, `(1)`) is not attached (fixed after it turned `a) 이 모델` into `a)이 모델`, 2026-12-09. Other particles are attached -- `식 (1) 은` -> `식 (1)은`. The 「이」 in `식 (1) 이 성립` cannot be told apart by code, so it stays spaced, 2026-12-10). Run it even if the source was fixed in §2 -- particles after math are newly created by translation.
  When fixing an old run, too, run just this and assemble again (no re-translation).
- **Sentence-final punctuation comes last** (E19). If the source ends with `.?!` and the translation ends without terminal punctuation, append the source's mark.
  Leave empty translations alone. Headings get one only when the source ends with punctuation (headings that end in a question mark). Run it again after style correction.

## 8. Assembly

```bash
python3 -I $T check translated.json --glossary glossary.json --json check.json
python3 -I $T assemble translated.json --out out/<document>.ko.md
```

- The skeleton (heading markers, list markers, table separators, blank lines) stays as in the source, and the untranslated blocks are put back in place (E38).
- A unit without a translation gets the source text, and the list of such units is printed -- never fill silently (E8). That list goes into the final report.
- Sentences within a paragraph are joined with a single space. Hard line breaks in the source are lost.
- For a document that keeps its figures as separate files, check that the number of links equals the number of figure files (E38).

## 9. Inspection -- what to do after "checks passed"

**What `check` counts** (all of it only counts, without interpreting the source -- E20)

| Level | Check | Meaning |
|---|---|---|
| error | missing, empty | the translation is missing or empty |
| error | untranslated | prose whose translation is identical to the source (code and identifier lines are excluded, because for them identical is correct) |
| error | punct-lost | the source ends as a sentence but the translation ends without punctuation -> `fixpunct` |
| suspect | citation | a citation from the source (name + year) is not in the translation. Small models drop in-sentence citations entirely (E43) -> `review-flags` |
| suspect | english-residue | three or more lowercase English words from the source are left as they are in the translation. Labels and examples deliberately kept in the original are caught too (E43) -> `review-flags` |
| error | tag-intrusion, control-intrusion | an HTML tag or a model control token that is not in the source appears in the translation (threshold 0, E33) |
| error | placeholder-left, id-leak | a placeholder is left over, or the translation contains another unit's id (suspected pair misalignment) |
| suspect | length-ratio-high | when the source is 20 characters or more and ends as a sentence, translation / source > 1.5 -- content not in the source may have been added (E33) |
| watch | length-ratio-low | under the same conditions, < 0.15 -- something may be missing. Korean translations are naturally shorter (overall median 0.51), so this is a weak signal |
| watch | number, url, inline-code, no-hangul | a number, URL or code fragment from the source is not in the translation. The thresholds of these checks were never measured |
| document | glossary compliance, number of polite-style sentences, reviewer translations, unreviewed units | |

- Run on 6,640 real translation pairs from tr-agent, these checks found 0 violations of length ratio, tags and control tokens (E33), and the watch-level number check flagged 45 (0.7%),
  among them a genuine mistranslation where `Listing 4. 6` had been rendered as a figure number. The 14 `untranslated` hits mix text that is right to leave as it is, such as a publisher's address, with
  table-of-contents lines that were never translated. Do not throw the watch items away; skim them.

**What a person does** -- the job is not finished until this is done (E26)
1. Read one screen each from the beginning, middle and end of the final document. Look for paragraphs left in English, sentence fragments, odd headings (`# The M`), broken tables, code collapsed
   into one line, and empty figure links.
2. Compare every `check` error and suspect, and a skim of the watch items, against the source.
3. For each defect, trace back through the intermediate outputs to establish **which stage it came from**: `out` -> `history` in `translated.json` ->
   `batches/*.out.json` -> `units.json` -> `source.md` -> `convert/`. Do not guess from the final output alone.
4. If the machine can be made to catch the same defect next time, turn it into a check (in this skill, add it to `check_pair` in `tr_tool.py` and add a planted
   defect to `selftest`).
5. Rerun only the suspected stage. If conversion is the cause, start again from conversion; if translation is the cause, redo only that unit (in `translated.json`, empty its `ko`
   and set `reviewed` to false, then run `batches`).
   **If only a term is wrong, do not re-translate.** Add the term to the glossary, set only that unit's `reviewed` back to false, and send it to `review-batches`.
   The reviewer fixes the places that differ from the glossary with PATCH. In Nature run-002, the two units where `turn-taking` had been rendered inconsistently were emptied and re-translated; the term came out right, but in one sentence
   a description of a step (first, embed an LLM in a ... system) turned into a description of a state (first, the LLM is inside a ... system). In run-003
   the same units went through this path instead, and the reviewer (Sonnet) PATCHed only the term in both sentences, leaving the rest character for character.
   **When you fix the source and re-segment**, create a new run directory and carry the old translations over, matched by source:
   ```bash
   python3 -I $T segment source.md --out units.json
   python3 -I $T carry ../run-001/translated.json units.json --out translated.json
   python3 -I $T batches translated.json --out-dir batches --glossary glossary.json --template $TPL/translate.txt   # empty units only
   ```
   `carry` moves translations and review status between units whose source (unmasked) is identical, and leaves empty only the units whose source changed or that are new. Check whether
   the old units it reports as unused are intended changes. After that, follow §5 and §6 as they are (carried units do not go to review again). If a change in the segmentation rules merged
   several old units into one new unit, the old translations are joined with spaces and carried over.
   In the Nature run-002, after the author affiliations were put back and the segmentation rules changed, the first version of `carry` carried over 253 of 259 units and sent 6 to
   new translation. 4 of those were merges of old fragments, and when they were translated separately without context, one sentence came out inconsistent with its surroundings (it rendered a quoted phrase
   differently from the rest of Box 2). After `carry` was fixed to join the fragments when carrying them, the same input carried over 257 and left only 2 new units (the author line and
   affiliations, which really were new). Doing the same without `carry`, with the old `batches/`, would make 120 ids point at different sentences (now `merge` blocks this
   as stale).

**Final report** (also keep it in `report.md`)
- Number of units and number translated; units carried over in the source language (with the list, if any)
- Review: number of batches, patches and rejections; the list of reviewer translations; units that did not get reviewed; whether the reviewer was the same model as the translator
- Checks: counts of error, suspect and watch with representative cases; glossary compliance rate; number of polite-style sentences remaining
- What you found by reading, with its stage of origin; what you fixed and what you could not
- Output paths and the conditions recorded in `run.md`
