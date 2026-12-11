# Evidence ledger -- what was measured for each rule, and where it comes from

The `E` numbers attached to rules in SKILL.md and stages.md point here. The numbers were taken from the records of tr-agent
(a PDF translation system the author built), and each was copied together with its conditions (model, document, date,
sample size). A number without its conditions cannot be carried over to another model or document.

- **Sources**: tr-agent issue records (Python version, 2026-04 to 07) and issue, task, and design records (Node version,
  2026-07 to 10), all in a private repository. Source lines give only record IDs: `issNNN` / `ISS-NNN` are issue records,
  `T-NNN` are task records, and codes such as `GX4` are item IDs inside a record.
- **Tags**: [measured] there is a measurement · [chosen] a value the tr-agent author chose · [designed only] there is a design but no measurement.
- **Scope**: any model · small local models only · the tr-agent implementation only. Values measured on small local models
  mostly came from translategemma-12b, gemma4:e4b, gpt-oss:20b.
- **Compiled**: 2026-12-02. If the tr-agent records changed after that date, they take precedence.

---

## Conversion and the source text

**E1 If the source text is broken, translation and review cannot fix it** [measured · any model]
- On a scanned PDF (a 14-page scanned paper, no text layer), one chunk was rejected three times in a row with the same source
  text; the translation stage hit the reject limit and failed, and 89 of the 94 units already finished were thrown away. Every
  rejection gave "cause = translation" as its reason. First-pass approval was 60% for the scan and 86% for a digital PDF
  (ISS-030, 2026-07-28).
- A chunk that was 82% scan-margin fragments passed review as "accurate and natural". Review checks fidelity to the source,
  so when the source is garbage, "accurate" is the correct answer (ISS-037 §3, 2026-08-03).
- Source (tr-agent, private): iss030, iss037, iss022

**E2 The choice of OCR reader for scans is unresolved** [measured, conclusion open · small local models only]
- The path changed three times: docling's default easyocr -> docling VLM pipeline + granite-docling (ISS-030, 07-29) ->
  calling Ollama directly (T-034 `SC8`, 08-10) -> back through docling (a design decision, 08-30). Which pipeline to use inside
  docling (standard + OCR engine / VLM) has not been decided (T-043 `DS3`).
- Candidates measured (a 14-page scanned paper, RTX 5060 Ti): granite-docling:258m 3.2–3.6 s/page, a repetition loop with
  no structure on 7/14 pages (the records disagree on whether the cause is the call path or page complexity) · docling +
  tesseract 14/14, 4 s/page, gives word boxes and confidence · ministral-3:14b 14/14, 15–20 s/page, no coordinates ·
  gemma4:e4b reading accuracy 12–49%.
- Korean OCR: the docling container used had no Korean OCR model, and `ocr_lang=korean` is silently ignored. tesseract +
  `kor.traineddata` works.
- Telling an OCR model to "ignore the margins" either had no effect or, when it seemed to work, had erased the page body
  (p7: 529 words -> 6 words). When you measure the effect of a clean-up, count both what was removed and the body text that was lost.
- Source (tr-agent, private): iss030, iss037 §5–§7, iss047 §5–§6, T-043, design notes (decision log)

**E3 Conversion defects get through ratio checks with every check green** [measured · any model]
- In test.pdf all 15 figures were empty. docling's `image_export_mode: embedded` applies only to `md_content`; the figures in
  the JSON carried no data, and the pipeline read only the JSON. Tables had `text = null`, so raw JSON -- the whole object turned
  into a string -- ended up in the final output (88% of the English left in the final output). All 8 verdicts passed (ISS-041, 2026-08-05).
- docling JSON wraps lists in a group, but the parser skipped groups, so all 38 list items were dropped; it came to light only
  when a reader noticed that section 1.5's summary was empty (iss019).
- Verdicts look at ratios and counts. "More Korean than English" (13,565 vs 1,310) passes even with fragments mixed in (ISS-037 §3).
- Source (tr-agent, private): iss041, iss019, iss037

**E4 Converters lose the line breaks in code blocks** [measured · digital PDF, any model]
- All 934 code elements in three books (book A 227, book B 586, book C 121) had no line breaks and no indentation.
  It was the same in every docling output format and PDF backend (ISS-041 §3.1, 2026-08-08).
- Fix: read directly from the PDF text layer using the code-box coordinates docling gives. Without
  `TEXT_PRESERVE_LIGATURES|TEXT_PRESERVE_WHITESPACE`, PyMuPDF turns underscores into spaces and identifiers break silently
  (the cause of the first score, 59.9%). In one book 800 of 823 blocks (97.2%) matched exactly, and 370 pages took 1.5 s.
  Indentation is restored from x coordinates, because the font is monospaced.
- Recovered code must be a subsequence of docling's text; otherwise keep the original (T-033 §8.22). Scans have no text layer,
  so mark their code "needs checking against the source".
- Using `pdftotext -layout` instead has never been measured in tr-agent.
- Source (tr-agent, private): iss041 §3.1, T-033 §8.10–§8.25

**E5 The requester decides whether a PDF is scanned or digital** [measured · any model]
- Automatic detection with a font regex (`/Type /Font`) could not see fonts inside compressed object streams and judged three
  digital books to be scans.
- If the digital path reads fewer than 40% of the pages, stop and say either "this is not digital; submit it again as a scan" or
  "the converter cannot read it" (ISS-047 P3, 2026-08-24).
- Source (tr-agent, private): iss030 (decisions section), iss047 §4

**E6 Sentences broken across a page break are joined by code before translation** [measured · any model; the signals assume English]
- Given a cut-off sentence, the translation model invented content from context to fill the gap (length ratio 2.22, a case where
  it made up an explanation of RNNs). Broken sentences also drop out of the length check (6,330 -> 4,575).
- In book B, the broken-sentence pattern appeared in 18 of 899 same-page pairs (2.0%) and in 53 of 202 page-break pairs (26.2%).
  Across 5 documents, sentences broken across a page break went from 230 -> 34 (85% fewer), and orphan units starting with a
  lowercase letter after a page break from 46 -> 1 (2026-08-22–23).
- Join when: the page changed or a figure, table, or code block sits in between; the first part ends without sentence-final
  punctuation; and the second part starts with a lowercase letter. For a hyphenated break, remove the hyphen and join. Do not join
  when the first part ends with a colon or "such as". Do not join same-page pairs with nothing in between (most of the 197
  candidates were false positives). After joining, the text must not differ by a single character from the text before joining
  (only the declared hyphen removal is allowed).
- Letting an LLM decide whether to join was only benchmarked, not adopted (rules alone got 15/15).
- Source (tr-agent, private): T-032 §8, T-031 §8.2–§8.3

**E40 Spaces inserted by the converter survive translation** [measured · one document, docling conversion only]
- The `source.md` of arXiv 2512.24601v3 (43 pages, converted with docling) had spaces inside URLs in 48 places, spaces before punctuation in 108–119 places, and 2 spaced email addresses.
  The three runs that did not fix these during clean-up (translation models qwen3.8-27b, gemma-4-31b, claude-fable-5-2) left 47–48 URLs broken in the final document;
  only the run that fixed the URLs during clean-up (qwen4-35b) had 0. Neither the translation model nor review fixes them.
- On the translation side, 11 cases of the 「있다 .」 pattern and 39 particles spaced after Latin text or math newly appeared (claude-fable-5-2 run).
- Running `despace` on the `translated.json` of the four runs and assembling again brings all of these patterns to 0 (one particle after a URL is left on purpose),
  and the characters other than spaces, and the code blocks, are the same as before. Of the changed places, the 59 involving Hangul were read, and none was attached wrongly.
- Two other papers (2501.12948v2, 2611.28298v1) had 0–1 places in the source and 0 in the translation. This defect depends on the document and the conversion.
- Not fixed: 2 URLs cut at a hyphen at the end of a line. Whether the rules join things wrongly in other documents was checked only on these three documents (2026-12-09).
- Source (author's run records, private): this skill's tests, 2512.24601v3 run-004 to run-006 and an earlier run-001

**E42 Formulas that could not be read are rendered one at a time, with the image shown** [measured · one document, rendering claude-sonnet-5-5, review claude-opus-5-5]
- Converting arXiv 2501.09223v4 (315 pages) with docling left 327 formulas as nothing but `<!-- formula-not-decoded -->`.
  The skill run substituted images cropped from the PDF (neither searchable nor translated); a run that left the job to one session without the skill wrote
  313 LaTeX formulas from the text layer alone, and of 3 compared against the images only 1 matched (superscripts became subscripts, a script L became a plain L).
- The formula stage (image + text layer, one call per formula): answers came back for all 327; the code checks rejected 0 and flagged 5 as watch items (counted again after rules were
  added later, 1 rejected -- `\tag` was inside aligned). Review approved 316, patched 10 and rejected 1.
  - The 10 patches: bracket size 4, font 3 (sans-serif, bold), the span of an underbrace 1, position of a period 1, environment 1. Only the underbrace one changed the meaning.
  - The 1 rejection: a footnote paragraph classified as a formula (a classification error by the converter). It stays as an image.
  - The two formulas that were wrong above ((4.44), (6.6)) came out matching the image in this stage. Three more, chosen at random, were compared against the images and matched.
- Time: rendering, 327 calls in about 4 minutes; review, 327 calls in about 10 minutes (each split into four lanes run together).
- Not measured: nobody compared all 316 approved formulas by hand. It was not run with models that cannot read images, or with local models. Inline math is not handled.
- Position (added the same day): the converter placed eq. (4.54) after eqs. (4.55) and (4.56), in the middle of another sentence. Looking for suspect formulas by number order and page coordinates
  catches 4 of 86 in chapter 4 and 8 of 327 in the whole book (eq. 4.54 is caught by both signals). Given the page image and the block list, the model (claude-sonnet-5-5)
  answered "move" only for eq. (4.54) in both sets, and "keep" for the rest (formulas in footnotes and the like). The place it chose is the same place the session model had moved it to by hand in an earlier run.
- Answer format (added the same day): at first, answers were received as `{"latex": "..."}`. Of 473 answers (sonnet 413, qwen4-35b 60), 1 was broken entirely (qwen4; it
  was accepted as a formula and leaked into the final document), and 0 were stored with commands turned into control characters. But `json.loads('{"latex": "\\frac \\theta \\tag"}')`
  returns text containing a form feed and a tab without any error -- it simply had not happened yet; the path was open. After switching to fenced blocks, 40 formulas were run again (sonnet rendering, opus review):
  all 40 were readable, passed the code checks, and were approved (including eqs. (4.55–4.56), where in the JSON form `\\tag` had ended up inside aligned and needed fixing; this time they were right first time).
  Running the 60 formulas of the same 20 pages in the new format with a local model (qwen4-35b-a3b-ud-iq4xs-mtp, doing both rendering and review): all 60 rendering answers were a single fenced block,
  all 60 review answers started with a `DECISION:` line, 0 unreadable answers (1 in the JSON form), 0 control characters. Rendering 197 seconds, review 165 seconds.
  Rejected by the code checks: 2 (`\\tag` inside aligned) -> fixed by review. Review approved 56 and patched 4.
  **One of the 4 patches turned a correct formula into a wrong one** (eq. 4.62: the image has bold x, y, but review changed them to regular type, saying they were "not bold"). The other 3 were correct patches
  (a missing equals sign 1, `\\tag` position 2). This is what happens when the rendering model reviews its own work -- the basis for the rule that review goes to a different model.
  **A different model was not better**: reviewing the same 60 (rendered by qwen4) with gemma-4-31b-q6kxl, reasoning off, gave approved 22, patched 36, patches not accepted 2, 754 seconds.
  Of the 36 patches, 8 changed nothing but whitespace (only the reason was invented); of the 28 that did change something, the 7 compared against the images were 3 correct patches (the same three as qwen4's above), 3 wrong patches
  (script 𝒟 made a plain D 2, a non-bold s made bold 1), and 1 that only changed decoration. 7 patches stripped script letters, and 4 changed boldness.
  Two smaller gemma models (reasoning off) were worse. Both hardly approve anything: gemma-4-12b-q8-mtp approved 8 and patched 51 (26 of which changed nothing), 578 seconds.
  The 25 it actually changed include several patches that invent things not in the image -- θ to θ̄ or ϑ, φ to φ̂, a dot added to a tilde, bold x, y to regular or roman,
  `\\frac{1}{\\beta}` to `\\frac{1}{2}`, a command that does not exist (`\\succrapp`). gemma-4-e4b-q8 approved 9, patched 43 (26 changed nothing) and rejected 6, 96 seconds.
  The 17 it changed are mostly bracket sizes and braces, but mixed in are a script L made plain, a fraction turned into a slash, and aligned stripped away.
  These three gemma models, under these conditions, are not used as formula reviewers. gemma with reasoning on was not measured.
  **A review given only the text layer, with no image, and told to "fix only what the text layer proves"** (muse-glimmer-30b-q6kxl, reasoning off; this model did not take image input on the server):
  approved 55, patched 5, rejected 0. All 5 patches were correct -- a missing equals sign 1, `\\tag` position 2, an alignment mark `&` outside an environment 2 (the other reviews and the code checks had all missed these two,
  so they were added to the code checks). It left alone the formulas that the local reviews which saw the image had patched wrongly (eq. 4.62 and others). On the other hand, it cannot see fonts, superscripts or subscripts, and it is slow (81 minutes for 60, median 81 seconds each).
  The question template is different (no image, a narrower scope of what may be fixed), so this cannot tell whether the difference comes from the model or from the question.
  **Giving the same model the image and asking with the skill's review template unchanged** (with the image encoder loaded on the server and dflash speculative decoding on, reasoning off, 2 calls at a time): approved 53, patched 7, rejected 0,
  total call time 2,663 seconds (median 40 seconds each, about 23 minutes of wall-clock time). All 7 patches were compared against the images and all were correct -- a missing equals sign 1, `\\tag` position 2, `&` outside an environment 2,
  a Q wrongly rendered in script 1 (eq. 4.29), the range of a sum stacked over two lines 1 (eq. 4.57). The last two could not be caught from the text layer alone.
  It approved all four formulas the other local reviews had patched wrongly (eqs. 4.62, 4.37, 4.40, 4.41). Whether errors remain in the 53 it approved was not checked.
  **Of the local models measured, the only one usable for formula review is muse-glimmer-30b under this condition.** The text-only template is in the author's run records (private). The review model has to be not just "a different model" but "a model that can tell fonts apart in the image"
  (opus patched 10 of the same book's 327, and every one examined was correct).
- Source (author's run records, private): this skill's tests (2026-12-09), formula tests (position tests on chapter 4 and on the whole book; answer-format test)

**E43 Three code checks added: numbers dropped in conversion, missing citations, English left over** [measured · two documents, four runs]
- Dropped numbers (`convert-check`): in the docling conversion of arXiv 2512.24601v3, 12 values in 17 places in Tables 1, 2 and 3 were missing (37.0, 93.0, 99.0, etc.).
  None of the five skill runs that translated from this conversion noticed (the per-page character check passed). Running the same check on chapter 4 (49 pages) of another book gives 0
  (86 kinds were caught before equation numbers and section headings were excluded).
- Missing citations (`check`'s citation): 6 units in the qwen3.8-flash-next skill run (that run itself had found 4 units and one section). 0 in the three claude runs.
- English left over (`check`'s english-residue; units where three or more lowercase English words from the source remain): flash-next 30, sonnet 33, opus 1, the chapter 4 run 3.
  Sonnet's 33 are benchmark labels (`numeric value`, `human being`) deliberately kept in the original -- these are candidates, not verdicts.
  It counts more narrowly than the 144 units the flash-next run counted on its own (three or more English words, capitals included).
- Running `review-flags` on the flash-next run regroups 131 units, with the reasons they were caught, into 13 review batches. How much actually gets fixed when that review is run was not measured.
- Source (author's run records, private): this skill's tests (2026-12-09), comparison of the 2512.24601v3 runs

**E41 A glossary asked 25 terms at a time, call by call, gives the same word diverging renderings** [measured · eight glossaries, claude-family and local models]
- The 1,184-entry glossary of the 315-page book (claude-sonnet-5-5, 48 calls): entries containing `fine-tuning` split into 파인튜닝 6, 미세조정 2, 미세 조정 1;
  `context` into 문맥 10, 컨텍스트 6; `task` into 태스크 5, 과제 4; and `inference` and `reasoning` were both 「추론」.
  The translation followed the glossary 97.2% of the time, and 파인튜닝 262, 미세 조정 41 and 미세조정 23 ended up mixed in the text. The version one session translated without the skill had 미세조정 336.
  Entries within the same group (one call) agreed with each other. In the 43-page paper (148–231 terms, 6–10 groups) this did not show.
- Giving a model the whole glossary and having it look for these (reference: 15 groups): opus 14, haiku 11, sonnet 7. Invented findings: 1 of 290.
- `glossary-check` (code): the first version worked well only on the glossary it was built with -- on four unseen glossaries, recall 45% (10/22), precision 36%.
  After the rules were fixed (last word, first word, common piece, remainder, spacing, abbreviation), on two unseen glossaries (Think Python, 2nd edition, 747 entries;
  an RL overview book, 1,805 entries; reference = the groups opus and haiku found by reading them through) it produced 61 of 71 groups (86%) as candidates.
  Of 187 candidates, 77 (41%) overlapped the reference -- the model has to filter out the rest. All 228 planted defects (last word, first word, middle word,
  spacing) were produced. However, the defects planted in Think Python were used to fix the rules (89% before the fix).
- Fixing through model answers to the candidates (claude-sonnet-5-5): 50 renderings changed in the 1,184 entries and 140 in the 1,805. fine-tuning,
  task, context, likelihood and parameter were each unified, and `beam search` changed to 탐색 while `web search` stayed 검색.
  The model left `inference`/`reasoning` as they were. Whether all the changed renderings are correct was checked only on a sample of 12.
- Misses: synonyms made of different words (`child class`/`subclass`, `payoff`/`reward`), and words with no stand-alone entry diverging in the text.
- Stand-alone entries (added the same day): in the chapter 4 test, fine-tuning ended up in one form, but task split into 과제 37, 태스크 22, 작업 30 -- the 238 term candidates had
  `seed tasks` and `NLP classification tasks` but not `task`. `keyword-heads` adds 15 to those candidates (model, function, learning, loss, data,
  task, etc.). Whether adding them reduces divergence in an actual translation was not measured.
- Source (author's run records, private): this skill's tests (2026-12-09), glossary-check tests, the 2501.09223v4 glossary review test

**E44 The fixed skill run end to end with a single local model** [measured · one document, 20 pages, qwen4-35b-a3b-ud-iq4xs-mtp (IQ4_XS) doing the session, translation, review and formulas, 1 run]
- 20 pages of chapter 4 of the 315-page book (the stretch containing eq. 4.54 and formulas in footnotes), 41 minutes, 184 model calls (translation 20, review 29, formula rendering 61, formula review 61, position 3, terms 12).
- All the new stages were run: `convert-check` (0 dropped numbers), `formula-batches --mark` (60), `formula-positions` (4 suspects), `keyword-heads` (12 added),
  `glossary-check` (12 of 18 candidates fixed), `review-flags` (16 units reviewed again, 4 patched), and `formula-apply` after assembly.
- All 60 formulas went in as LaTeX (review approved 54, patched 6). This model reads images (the calling environment has to be configured to send images to it).
- All 368 units translated and reviewed (46 sentence patches, 0 rejections). Glossary compliance 99.0%. Caught by review: Japanese and Chinese characters mixed in 2, mistranslations 2. Missed: a translation cut off where Chinese crept in 1 (caught by the code checks), a caption form 1.
- The session model moved eq. (4.54) first, during clean-up, by looking at the page image, and after that `formula-positions` answered "keep". Whether the tool alone would move it cannot be seen from this run (in the sonnet test of E42 it was moved).
- Not fixed: task as 과제 7, 작업 6, and parameter as 매개변수 18, 파라미터 2 -- `keyword-heads` did not add these two (neither was the last word of two or more compounds).
- Tool defect this run found: a broken JSON answer was accepted as a formula and leaked into the final document (1; the run found it itself and asked again) -> fixed.
- Source (author's run records, private): the 2501.09223v4 new-tool test, run-002-qwen4 report

**E45 When translation review is left to small models** [measured · one document, 20 pages, translation qwen4-35b (IQ4_XS), review gemma-4-e4b-q8 and gemma-4-12b-q8-mtp, reasoning off, 1 run each]
- Material: qwen4-35b's first translation of 367 units (before review). 11 units with kana or Chinese characters mixed in (`これが`, `소节`, `주意`, `より`), 10 units with English words left in (`Often`, `besides`, `although` repeated, `표기onz`).
- gemma-4-12b: 25 batches, 62 seconds. 20 batches patched, 31 units changed. It fixed all 21 units above and also caught one mistranslation ("not easy" rendered as 「어렵지 않으며」, "it is not difficult").
  Every change in the 31 units was read: 1 wrong patch (it dropped 「만」, the word for "only"), 1 with a slightly changed meaning, 1 that rewrote inline math in LaTeX form, and the rest correct.
- gemma-4-e4b: 25 batches, 26 seconds. 9 batches patched, 10 units changed. It fixed 4 of the 11 kana/Chinese-character units and 6 of the 10 English units. It missed more.
- Both left the caption `Fig. 4.9:` as it was (a reviewer that sees only one batch cannot follow a document-wide rule).
- For comparison: the run where qwen4 reviewed the same translation itself ended, after several rounds, with 0 kana/Chinese-character units and 1 English unit (part of the 41-minute run).
- Not measured: mistranslations remaining in approved units, reasoning on, other documents. Formula review (looking at images) was not measured with these two models.
- Source (author's run records, private): the 2501.09223v4 review test

**E46 muse-glimmer-30b's translation, formula rendering and formula review compared with qwen4-35b** [measured · one document, 20 pages, the same questions, judged by claude-opus-5-5, 1 run each]
- Conditions: muse-glimmer-30b-q6kxl (image encoder, dflash, 2 calls at a time, sent with reasoning off), qwen4-35b-a3b-ud-iq4xs-mtp (reasoning low, 1 call at a time). The 16 translation questions and the 60 formulas are identical character for character.
- Translation (first translation, before review):

| | glimmer | qwen4 |
|---|---|---|
| Units translated (368) | 368 | 367 (1 missing because an id was written wrong) |
| Units with kana or Chinese characters mixed in | 0 | 11 |
| Glossary compliance | 98.8% | 98.4% |
| opus review: patched sentences / rejections / mean score | 53 / 0 / 4.04 | 55 / 0 / 3.92 |
| Time per batch (median) | 143 s | 15 s |

  A sample of 7 of opus's patches to the glimmer translation were awkward expressions and word choices (「실제에서는」->「그러나 실제로는」, 「LLMs」->「LLM」). The qwen4 side had heavy defects such as repeated English words and
  the mistranslation of "not easy" as 「어렵지 않으며」. The numbers of patched sentences are similar, but the weight of the defects differs -- that weight was not measured in numbers.
- Formula rendering (image + text layer -> LaTeX): glimmer passed the code checks 60/60 (qwen4 56/60), but opus review patched 15 (qwen4 9).
  glimmer's 15: bold dropped 5, accents misread 2 (a ring read as a hat or a dot), roman/script 4, bracket size 4, underbrace span 1, and so on.
  qwen4's 9: `\\tag` position 2, `&` outside an environment 2, a missing equals sign 1, script Q 1, the range of a stacked sum 1, the position under arg min 1, bracket size 1. For the 60 formulas, glimmer took 18 minutes and qwen4 3 minutes.
- Formula review: E42 -- when glimmer reviewed qwen4's 60, all 7 of its patches were correct. They are the same as 7 of the 9 patches opus made to the same 60 (it missed two: the position under arg min, and a bracket size).
- Reading: glimmer is cleaner than qwen4 in review and in translation, and no better at formula rendering (it misses more fonts and accents). It is slow (10x for translation, 6x for formula rendering).
- Source (author's run records, private): the 2501.09223v4 glimmer evaluation

**E47 Frequent words with no stand-alone glossary entry -- code produces candidates and the model chooses** [measured · two documents, qwen4-35b-a3b-ud-iq4xs-mtp (reasoning low), 1 run each]
- Widening the criterion in code alone mixes in common words: with "2 or more in any position of a compound + 10 times in the text", 242 more words get added in the RL overview book (approach, form, simple),
  and 44 in Think Python (return, write, while). `task` in the 20-page material (13 times in the text) never occurs in a compound, so no criterion catches it.
- What the model chose from the `keyword-frequent` candidates: in the 20-page material (seen during development), qwen4 13 of 68, and sonnet 20 of 69 (16 in common).
  In the 43-page paper (never seen), qwen4 8 of 80. Both models filtered out common words such as provide, approach, problem.
- Adding the chosen words to the glossary for the 20-page material (seen during development) and translating again: training went from 학습 21 / 훈련 21 to 학습 34 / 훈련 2,
  and parameter from 매개변수 13 / 파라미터 2 to 매개변수 15. Neither model chose `task`, so it still diverged (과제 3, 작업 7, 태스크 2).
  This test was run without `glossary-check`, so the stand-alone entry `gradient` (그래디언트) disagreed with the compounds (그레디언트) and the form split (13 to 0 became 8 to 8) --
  `glossary-check` reports this disagreement as a candidate (confirmed). That is why it is now run before `kwic`.
- Translating two branches (not added / added) of the 43-page paper (never seen): of the 8 words added, baseline went from 16/20 to 20/20 in one form, while variable, token,
  input, output and reasoning were already in one form without being added. **In this document the gain was one word.**
  There was one harm: `rlms` got into the candidates, the glossary gave it 「재귀적 언어 모델」 ("recursive language model"), and that form appeared in 10 units of the text (the glossary had `RLM -> RLM`).
  Abbreviations and plurals of stand-alone entries are now excluded from the candidates (`selftest`). The document was not translated again after this fix.
- Not measured: repetition (one run per branch, so fluctuations such as a whole batch apparently not being translated are mixed in -- 38 units without Hangul in the not-added branch, 16 in the added branch);
  `glossary-check` ran a different number of times in the two branches (once more in the added branch); words the model did not choose that actually diverged (in this document training was 학습 13 / 훈련 10, but it was not chosen).
- Source (author's run records, private): term-frequency tests (development on chapter 4 of the 315-page book; test on the 43-page paper)

**E48 Inline math -- code finds the spans, the model answers only the LaTeX of each span, and code compares the characters** [measured · three stretches of one book, rendering qwen4-35b-a3b-ud-iq4xs-mtp (reasoning low, paragraph image), review claude-opus-5-5, 1 run each]
- Spans code found in the whole 315-page book (arXiv 2501.09223v4): 1,189 (520 paragraphs). Spans that could not be asked about because the paragraph box was not found: 0 in the ranges tested.
- 14 unseen pages (PDF pp. 86–99, not looked at while fixing the rules): 119 spans, 52 calls, 113 seconds. Inserted 115, skipped by the model 2, not accepted by code 2
  (an answer adding characters outside the span, an answer using a matrix environment). opus review: approved 103, patched 11, corrected answer failed the character check 1.
  Of the 11 patches, the 5 compared against the images were all correct (typewriter imaginary unit i 3, the range on the upper line 1, a floor symbol that is separate in the text layer had been written twice 1).
  The 17 spans in 5 paragraphs (3 patched by review, 2 at random) were compared against the images after review, and all matched. Lines where characters outside the spans changed after insertion: 0 (48 lines, verified by code).
- The 20 pages seen during development (chapter 4): all 160 spans were inserted, and opus patched 20 (bold dropped 12, a Q wrongly rendered in script 1, and the rest notation such as `\boldsymbol` changed to `\mathbf` -- dropping bold is the same habit as in qwen4's formula rendering, E46).
  The 20 patches were not each compared against the images (in the pre-review answers, 2 cases of dropped bold and the script Q were confirmed against the images).
  Segmenting and translating that source (qwen4, 16 batches): masked units 82, placeholders not returned 0, `inline-math` check 0, glossary compliance 98.5%.
- Found while fixing (all have examples in `selftest`): the sentence's closing bracket put into a span; the `;` of `&gt;` taken as punctuation; spans broken at detached accent marks (`y ˆ θ`);
  an answer that dropped a bracket of the span passing the character check; a fraction split into two halves at a word subscript (`D mini`); a word inside the sentence's own brackets (`where`) getting into the formula;
  money (`$1.50 - $2.75`) read as inline math.
- What it cannot do: formulas whose subscript is a word (`h last`, `Pr knn`) break at the word, and only part gets replaced. With qwen4 alone and no review, font-level errors remain
  (review patched 20 of 160 in the 20 pages and 11 of 115 in the 14 pages). Not every span that review approved was compared against the images.
- Not measured: other books (with different fonts and formula density), review by local models (in formula review, gemma patched correct formulas into wrong ones, E42), a whole-book run (about 520 calls).
- Source (author's run records, private): inline-math tests (development on chapter 4, an end-to-end on chapter 4, pp. 55–70 of the 315-page book -- looked at while fixing the rules, pp. 100–115 with 19 spans, pp. 86–99)

**E49 Defects found by running the skill with the two new stages end to end, and what was fixed** [measured · one document, 20 pages, session and translation claude-sonnet-5-5, review claude-opus-5-5, 1 run. Post-fix check on another 10 pages of the same book, 1 run]
- Run: the first 20 pages of chapter 2 of an RL overview book (arXiv 2412.05265v5, CC BY 4.0), 17 minutes. All 450 units translated and reviewed (0 rejections), all 56 numbered formulas in as LaTeX,
  198 of 209 inline math spans inserted, glossary of 192 entries (`keyword-frequent` added 28), glossary compliance 81.4%.
  The new stages ran in the right order from reading the skill documents alone (`keyword-frequent` before `kwic`, segmenting `source.inline.md`).
- What the run's model found by reading the final document (the checks had first passed with 0 errors):
  `despace` split `γ = 0 . 9` into `0. 9`, giving `$\gamma = 0$. 9` (13 places). `inline-math` broke spans at `∗`, colons and decimal points, so only fragments became math (15 reverted by hand,
  dozens of spans not caught). 8 footnotes starting with `<sup>n</sup>` were classified as HTML blocks and not translated. `keyword-frequent` counted the command names in `$\gamma$` as words,
  so `gamma`, `lambda` and `max` became terms (most of the 186 units sent back to review were those false alarms). 3 formulas where the formula box took in the next line, so two lines became one formula
  (`formula-merge`'s "number not in \tag" warning was a real defect). 37 wrong particles after math (`$V_k$은`).
- Fixed (all with examples in `selftest`; the first four were reproduced with the same input before being fixed): the space before a decimal point is not removed; spans are not broken at decimal points, colons, `∗` or `µ`;
  a short capitalized name before math goes into the span; fragments starting with an operator and reference numbers are not produced; the transpose sign is counted as the letter T;
  lines starting with an inline tag are segmented as paragraphs; `segment` and `check` report HTML blocks containing English sentences;
  term candidates and the glossary compliance check ignore the inside of `$...$` and glyph names.
- Span finding after the fix: on the cleaned-up source of those 20 pages, 232 -> 250 spans (184 the same, 32 fragments gone, 48 newly caught). On another book (315 pages), 1,201 -> 1,181.
- After the fix, on 10 unseen pages (pp. 65–74 of the same book, run with only `despace` applied to the conversion output; rendering sonnet, review opus): all 117 spans were inserted and review approved all of them.
  0 places with decimal-point or colon fragments left beside the math. 16 read at random looked fine in shape, but they were not compared against the images.
  On the preceding 10 pages (pp. 55–64, used for the fixes), 73 of 86 spans were inserted -- the ones not accepted involved the micro sign in `µ θ ( s t )`, a range colon attached on the left, and the transpose sign, and those were fixed.
- Equation numbers: if the number differs from `\tag`, or the LaTeX has a number that is not in the text layer, the formula is not accepted. Run again on past material, this catches only those 3 among the first 56 answers for the 20 RL pages,
  0 among the 315-page book's 327 (sonnet) and muse-glimmer's 60, and 1 among qwen4's 60 (of two numbers, the last was not written as `\tag`).
  With "a line of a neighbouring formula may be cropped into the image together with it; render only the formula carrying the text layer's number" added to the question and review templates, the same 56 were rendered again (sonnet, review opus):
  all 56 passed the code checks, and those 3 came out as one line in the first answer (review approved 52, patched 4). The revised templates were not tried on another book.
- Particles after math: instructions in the translation template cannot fix this -- the translation model sees `$...$` only as a placeholder. So `despace` (on the translation) corrects particles by how the formula's last symbol is read aloud.
  In the translations of the two runs there were 93 and 91 particles right after math, of which 41 and 43 did not match the final consonant (the model was in effect guessing half and half). Endings whose reading is unknown
  (superscript, fraction, word) numbered 7 and 15, and are left alone. A random sample of 44 changes was read, after which superscripts and fractions were excluded. Cases where a person reads a formula differently
  (someone who reads `$V(s)$` as 「s 의 브이」 rather than 「브이 에스」) cannot be told apart.
- Not fixed: algorithm pseudocode flattened onto one line,
  formulas whose subscript is a word, a way to re-render only some formulas with `formula-merge`. The fixed skill was not run end to end again. It was not run with local models.
- Source (author's run records, private): the 2412.05265v5 end-to-end run-001 report, inline-math tests on pp. 55–64 and pp. 65–74

**E50 Neighbouring lines caught in formula images, and formula-only recognition libraries** [measured · 116 formula images from two books, judged by claude-opus-5-5 (the skill's formula review template), 1 run each]
- Five libraries dedicated to formula image -> LaTeX were run on an Apple M1 Mac (CPU). Taken as is, nearly all their answers failed the code checks (the number not given as `\tag`, `array`/`split`,
  `\[ \]`, `\eqno`), so they went to the judge after a normalization step that attaches the number from the text layer and changes the environments. A "content patch" is a judge's patch that changed characters, symbols, fonts or sub/superscripts.

  | | 60 images, ch. 4 of the 315-page book: approved / content patch | 56 images, RL overview book: approved / content patch | seconds (median) |
  |---|---|---|---|
  | TexTeller 1.0.2 | 49 / 5 | 45 / 11 | 2.9 |
  | PP-FormulaNet_plus-L | 49 / 6 | 30 / 23 | 7.5 |
  | Pix2Text MFR 1.5 | 35 / 14 | 34 / 20 | 1.8 |
  | UniMERNet (PaddleOCR version) | 40 / 14 | 33 / 22 | 9.8 |
  | pix2tex 0.1.4 | 16 / 44 | 11 / 44 | 1.9 |
  | For comparison (recounted by the same criterion): qwen4-35b | 51 / 4 | | |
  | muse-glimmer-30b | 45 / 8 | | |
  | claude-sonnet-5-5 | | 52 / 2 | |

- Why the RL overview book scored lower: in 23 of its 56 images the converter's formula box had taken in body-text lines, leaving cut-off glyphs at the top or bottom edge of the image (0 of the 60 in chapter 4). The dedicated libraries render
  everything they see -- on the 33 clean images TexTeller was approved on all 33, on the 23 with caught lines on 12. sonnet followed the "only one formula" instruction and was approved on 21 of those 23 as well.
- After trimming the bands touching the image edges (a test script, edge-touching bands only): TexTeller on the 56 RL images went from 45 to 54 approved (from 12 to 21 on the 23 with caught lines). The two left were a whole body-text line caught inside
  and a subscript fragment of a neighbouring formula.
- The version put into the skill's `formula-batches` (standard library only, reading the PGM from `pdftoppm -gray`): it trims 23 of the 56 RL images, 7 of the 315-page book's 327, and 0 of chapter 4's 60.
  The first rule (drop every band touching the edge) trimmed 9 of the book's 327, and 2 of those lost the formula's last line (the box fit the formula tightly, so the line touched the image edge) --
  it was changed to "drop a band touching the edge only if it is low (22 pixels or less at 200 dpi) or also touches a side edge". A whole body-text line caught inside is trimmed as "a band further in from the edge band that is cut at the sides".
  Running sonnet again on the trimmed images (review opus) gives 54 approved and 2 patched of 56 -- before trimming it was 52 and 4.
- Added to the code checks: an answer whose `\text{...}` holds four or more words not in the text layer is not accepted. On past material (the book's 327, qwen4's 60, glimmer's 60, the two RL 56 sets) it catches 0.
- Not measured: a person comparing the approved answers with the images; opening all 7 of the 327 trimmed images (only 2 were looked at);
  other books; scanned PDFs (the ink threshold will differ). The band rule's thresholds were set by looking at these two books. texify could not be run for lack of disk space.
- The form put into the skill (2026-12-11): formula route 3. The packages (texteller 1.0.2 and 1.2 GB of weights) are used only by `scripts/run_texteller.py`;
  `tr_tool.py` uses only the standard library. Normalization is `normalize_latex` (same result as the test's `fix()` on all 116 images), and the command that takes the answers is `formula-ocr-merge`.
  Not accepted by the code checks after normalization: 1 of chapter 4's 60, 5 of the RL 56 (1 with the trimmed images) -- taken as is, none of the 116 are accepted.
  `run_texteller.py` was tried (2026-12-11, an Apple M1 Mac, CPU, 1 run): without a weights folder it downloads them itself (1.2 GB, 219 s for the first load, 9 s after that).
  It rendered the 56 RL images as trimmed by the skill (23 of them trimmed) in 167 s (median 2.8 s per formula), and all 56 passed the code checks after `formula-ocr-merge`.
  Compared with the answers sonnet rendered and opus reviewed for the same images: 42 identical in tokens, 13 differing only in notation (`\gets` and `\leftarrow`, the two forms of argmax, `\leq` and `\le`),
  1 differing in content (f0008 -- a subscript fragment of a neighbouring formula went in as a superscript of `argmax`. **The code checks passed it** -- only review catches it).
  Sending these 56 to the judge (opus, the skill's formula review template, 1 run) gives 55 approved, 1 patched (f0008, a content patch), 0 rejected -- on the same images sonnet had 54 approved, 2 patched,
  and on the images before trimming TexTeller had 45 approved, 11 content patches. The band rule and the normalization were made while looking at these images, so these are not numbers on an unseen document.
  Installation (the path that worked on that machine): a plain `pip install texteller==1.0.2` was not tried (it pulls in ray and streamlit too). It was installed into a virtual environment with `--no-deps`,
  then transformers==4.47, optimum==1.24.0, onnxruntime, onnx, ml_dtypes, opencv-python-headless==4.11.0.86 (binary build), colorama, shapely, pyclipper, wget,
  and a torchvision matching the torch version (0.26.0 for torch 2.11) were added. The environment is about 400 MB (torch not included).
  The normalization rules were made by looking at the answers from the two books above, so the numbers above are not test numbers.
- Source (author's run records, private): the formula-library benchmark report, trimming tests on the RL overview book, the whole 315-page book and its chapter 4

## Translation calls

**E7 Take only the translation from the model, and re-attach the source field from the input** [measured · any model; observed on translategemma]
- Even with the instruction "leave the source as it is", the source field was overwritten with the translation in 12 of 254
  sentences (4%) (iss016).
- Source (tr-agent, private): iss016

**E8 If a missing translation is silently filled with the source text, nobody notices** [measured · any model]
- With a markdown output wrapper, the model mangled sentence ids in large chunks (`S-014-03-01` -> `S-04-03`); slots with no
  matching pair were filled with the source, and 24% of the final document was English. Not a single error was raised (iss021).
- There was also a default that returned "approve" when the review result JSON could not be parsed (iss002).
- Source (tr-agent, private): iss021, iss009, iss002

**E9 The output length of a single call decides whether it fails** [measured · small local models only]
- translategemma-12b, test.pdf, 2026-07-21: JSON output of about 824 tokens succeeded; about 1,955 tokens failed all 4 times.
  Asking for source and translation together (about 2,000 tokens) failed all 4 times; asking for the translation only mostly
  succeeded. Only 11% of the context was used, and `done_reason=stop`, so it was not an output-limit problem.
- The first diagnosis, "JSON is weak, so switching to markdown takes it from 0% -> 100%", was an illusion that came from counting
  only the finish reason and parse success without looking at the content, and it was withdrawn.
- The batch limit of 800 tokens (about 3,200 characters) is the safe limit chosen for this model. On gpt-oss:20b, comparing
  600-character and 3,200-character batches gave term compliance of 87.7% vs 84.9% -- smaller was slightly better but twice as
  slow -- and 800 was kept (T-030 GX4).
- Source (tr-agent, private): iss021, T-030 §4

**E10 Confirm that a stage really ran by counting its calls** [measured · any model]
- The server log had 0 review entries. The roughly 35 actual LLM requests matched the number of translations and there were 0
  review calls, yet the queue showed "review completed 25". The output looked plausible, so nobody noticed. The queue code
  overwrote the same row as completed right after handing off the job (iss023).
- Source (tr-agent, private): iss023

**E11 70% coverage is a retry threshold, not an acceptable level** [chosen]
- tr-agent asks again when a batch's fill ratio is below 0.7, and collects missing units and resends them separately up to two
  times (`minCoverage 0.7`, `gapFillRounds 2`, `callAttempts 3` in tr-agent's model config). Units still missing at the end are
  counted as missing and reported (E24).
- Source (tr-agent, private): iss021, iss046 §4, tr-agent model config

**E12 Mask model control tokens in the source with placeholders, then unmask them** [measured · any model; the token list differs by model]
- Because it was a book about LLMs, its sentences contained strings like `<|endoftext|>`, and one such chunk failed 37 times
  under every condition. 7 of the 387 chunks (1.8%) of book B had such tokens.
- Comparison (2026-08-09, model not named, gpt-oss experiment settings): sent as is, success 8/42 (19%) · character escaping
  42/42, restoration 86% · placeholders 42/42, restoration 99% · placeholders + the instruction "`{{...}}` is a placeholder"
  42/42, 97–100%.
- Mask by matching the whole pattern. Do not escape `|` or `[` one character at a time (they are mostly table separators and
  links). Register any `{{...}}` already in the source first, so it does not get mixed up with our placeholders. A placeholder
  that does not come back is not a failure but something to report.
- Source (tr-agent, private): iss045

**E13 Keys that were not asked for come back** [measured, cause not confirmed · any model]
- Flat `{id: source}` requests got back keys that were not requested: 11 with no reference material, 14 with the table of
  contents only, 4 with table of contents + glossary (2026-08-09, 18 conditions x 9 chunks). Some are translated reference
  material sent back, others are invented ids. Do not just count them; keep the actual keys.
- Source (tr-agent, private): iss043

## Glossary

**E14 The glossary is the one thing that raises terminology consistency** [measured · measured on gpt-oss:20b only]
- Term adherence (9 chunks, n=18, run 2026-08-09): no reference material 80.7% · table of contents 79.8% · table of contents +
  glossary 98.7%. Batch 3,200 characters, n=6: glossary only 95.9% · abstract + glossary 96.0%.
- Removing 3 entries from a 24-entry glossary: 95.9% -> 80.0% (15.9 percentage points). Where the same source term was rendered
  two ways within a document, the split fell at chunk boundaries (Reasoning got two different Korean words, one meaning "reason"
  and one meaning "inference"; attention got a transliteration in some chunks and the everyday Korean word in others).
- Source (tr-agent, private): T-030 §4.5, §4.8, §4.9, T-036 §1 (records the same experiment as 79.8 / 79.8 / 98.8 -- see
  "Where sources disagree" below)

**E15 The table of contents, summaries, and abstracts give no benefit as translation context** [measured · measured on gpt-oss:20b only]
- The table of contents had no effect on any of the four measures. Summaries and abstracts added nothing on top of the glossary.
- Adding them without shrinking the batch made things worse (fixed at 3,200 characters, n=6, 2026-08-24). Sentence-final
  punctuation loss / term compliance: none 6.7% / 78.7% · summary (1,627 characters) 17.6% / 79.0% · summary + smaller batch
  6.0% / 80.9% (n=3) · abstract (217 characters) 14.5% / 79.0%.
- Source (tr-agent, private): T-030 §4.5, §4.8, GX3, GX14

**E16 Extract terms from the whole document, and choose one rendering after looking at usage examples** [measured · any model]
- A glossary drawn from a sample of only 3.6% of the document had 24 terms. Extracting from the whole document in
  20,000-character windows gave 543 terms, and adherence for the original 24 was 100%. The drop in overall adherence to 80.3% was
  an illusion caused by the general words that newly came in (gradient got both a transliteration and a native Korean word)
  (T-030 §4.10, 2026-08-24).
- Translating terms one at a time without context made entries inconsistent with each other. For each term, usage examples were
  collected from the document to show representative contexts, and the model chose one rendering (iss020, KWIC). The model labeled
  terms with 0 usage examples as "polysemous" without any evidence -- of the 26 terms it labeled, 25 did not appear in the body (T-030 GX).
- Glossary generation failed silently: `{}` got through three runs, and putting all 252 terms in at once returned a paragraph of
  prose instead of a mapping (gemma4:e4b). Asking 25 at a time raised the number returned from 1 to 173. After building the
  glossary, state its size.
- Strip only plural inflection, on both the terms and the body text, before matching. Partial matching gave 12% false hits such as
  class matching classification, and stemmers like Porter merge encoder / encoding into one (their renderings differ). With 222
  index entries x 413 chunks, normalizing both sides found the most matches: 2,422 (T-030 §4.1, GX9).
- Use the book's back-of-book index as the seed for the glossary. Translating the index separately makes its terms diverge from
  the body (T-036).
- Source (tr-agent, private): T-030 §1, §4, GX1–GX17, iss020, T-036, T-039 §4.1

**E17 Force term substitution only for product names, acronyms, and code identifiers** [designed only]
- Forcing substitution first on common nouns (assistant, agent) breaks the Korean particles and gets polysemous words wrong. Force
  only things like MCP, OpenAI, `create_image` (iss020 §6). The records do not settle whether "Model Context Protocol" belongs
  in this group (iss025).
- Source (tr-agent, private): iss020, iss025

## Review

**E18 LLM review lets formatting defects and pair misalignment through** [measured · classed as a problem that grows as models improve]
- Review approved 25/25 a translation that had lost 41% of its sentence-final punctuation. It also approved all 4 cases of pair
  misalignment (4/4), where the translation of the neighboring unit had come in. Pair misalignment returns the requested ids, in order,
  unchanged, so id matching caught 0 of them as well. The source of all 4 was a fragment under 20 characters (7, 11, 14, 15 characters).
- 430 reviews: 413 approved, 17 rejected (4%). Empty responses were also treated as approval (78 cases) -- the tr-agent author
  decided on 2026-08-22 to leave this as it is, on the grounds that review is a quality gate and not an availability gate, and to
  count the rate of empty responses instead.
- Source (tr-agent, private): T-026 §1, T-031 §8.4, design notes (model progress)

**E19 Re-attach sentence-final punctuation with code, at the very end** [measured · any model]
- In one run, 89 of the 213 units (42%) whose source ended in punctuation lost it, while another model under the same conditions
  lost 0/213. Losses cluster by chunk. translategemma-12b 0% vs gpt-oss:20b 12% -- the larger model lost more. Translating at
  temperature 0 lost 43% (T-032 §8.9).
- Correction (2026-08-22–24): run-007 260 lost -> 260 restored -> final 0/2,662 · run-008 268 -> 0/2,662 · run-011 339 -> 0/2,638.
- Rule: if the source ends with `.?!`, append the same mark to the end of the translation. Leave empty translations alone. Ignore
  the unit type -- headings get the mark too, but only when the source ends with punctuation (a heading ending in a question mark)
  (the same as tr-agent's `PunctuationCorrector`). The check and the correction use the same rule. LLM style correction can
  delete the marks again, so this runs last.
- Source (tr-agent, private): T-026 §4, §6, T-027 §4.1, §6.1, tr-agent's sentence-final punctuation code

**E20 Only checks that just count are a defense** [measured · any model]
- Translation means feeding someone else's document to a model. LLM review reads the same source, so it sits on the same channel,
  and if review reasons are fed back into the next translation prompt, document text moves up into the instruction slot. A check
  that interprets the source is not a defense; a check that only counts and compares is. Lowering the coverage threshold is a
  security issue.
- Mark a violation not as a failure but as "suspect", and write "compare this passage with the source" in the final notice.
  Treating it as a failure makes the whole chunk fall back to English because of one unit.
- Source (tr-agent, private): iss046, T-031 §4

**E21 Retranslating a whole batch over a minor issue makes it worse** [measured: the harm · the fix is designed only]
- A chunk that the reviewer (gemma4:e4b) scored 5/5 but rejected for "one typo" was retranslated; the filled sentences collapsed
  to 6 of 21, and it was marked failed. Another chunk was rejected at 4/5 over the spelling of one term (test.pdf, 2026-07-21).
- Design (not applied): split into approve / patch / reject; a patch replaces only that sentence, with `{id: corrected translation}`;
  reject only when the meaning is wrong or a large part is missing; no reject when the score is 4 or higher.
- Source (tr-agent, private): iss025

**E22 Reject limit and reviewer translation** [chosen]
- In tr-agent, when the number of attempts reaches the limit and the verdict is still reject, the reviewer's own translation is
  accepted as the passing version, and the notice in the final document lists it under "reviewer translation". The limit in the
  standard definition is `maxReject: 2`.
- Source (tr-agent, private): design notes (review worker, last-resort rescue B1-1), tr-agent's default pipeline definition

**E32 Review misses defects when its input is large** [measured · small local models only; unknown for large models]
- With 800 tokens of review input it caught 8 of 9 defects; with 2,400 tokens, 0. Only 41% of the context was used (T-026
  measurement, early 2026-08, model not named).
- Source (tr-agent, private): T-030 §2, §4.2, design notes (model progress)

## Post-processing

**E23 Unify the style with one LLM pass after translation** [measured · the target style is chosen]
- translategemma-12b output mixed the plain style (`-다`, 43%) and the polite style (`합니다`체, 35%). The tr-agent author set
  the target on 2026-08-08: plain declarative style (`-다` / `-이다`).
- Method: 10 sentences at a time, gemma4:e4b, temperature 0, reasoning off. Line prefixes (list markers) are not sent to the
  model; code re-attaches them. If there is no response, keep the original sentence. Only single-line prose whose source ends
  with sentence-final punctuation is in scope. The sentence-final punctuation rule runs after this.
- run-011 (2,638 sentences): 408 corrected, polite-style sentences remaining 31 -> 18, 0 ungrammatical sentences in a
  read-through of excerpts. At this size it costs about 30 minutes.
- A rule that replaced endings as strings (`~합니다` -> `한다`, polite ending -> plain ending) produced ungrammatical sentences
  with adjectives (175 of 661).
- On one occasion 2 reviewer translations went into the output in the polite style -- only the reviewer's style instructions lacked `-다`.
  Give translation and review the same style instructions.
- Source (tr-agent, private): T-027 §1–§7, T-026 §4, §6, design notes (WBS)

## Operations

**E24 Handle failure by its extent** [chosen]
- "Count what is missing: if all of it is missing, fail; if part of it is, continue." If part is missing, the rest runs to the
  end and the result is marked "partially complete". If everything is missing, that stage fails. Dropping the missing part makes
  the run look successful even though part of the document is gone; discarding everything because of one item throws away the
  rest of the translation too.
- Source (tr-agent, private): design notes (failure policy, F1, F2)

**E25 Only transport failures are retried** [measured: an incident · the values are chosen]
- When the model server died mid-run, 2 timeouts were followed by 38 cascading failures, and the last 40 batches (about 400
  sentences, 15%) were left without correction. A normal batch took 6–8 s, but the timeout was 300 s (run-011, 2026-08-24).
- Transport failures (timeout, connection failure, 5xx): retry twice at 3-second intervals; after 3 in a row, back off 60 seconds
  at a time, up to 3 times. Content failures (format violations, missing lines) get the same answer when asked again with the same
  input and temperature -- retries at temperature 0 repeated the same failure (ISS-047 P4).
- Source (tr-agent, private): T-027 §5.3, §5.4, iss047 §4

**E26 Open the outputs after "checks passed"** [measured · any model]
- A translation that passed all 8 verdicts contained OCR-garbage headings (`# The M`, `# APPLYIN`), and it was a person who found
  them. In the conversion output 7 of 22 chunks were contaminated, but translation smoothed the rest into plausible Korean, so only
  2 were visible in the final output (ISS-037).
- 5 full runs went without any content check. The mismatch between the number of figures and the number of links in the final
  output, 164 vs 162, was also found by a person (T-026).
- For each defect found, trace back through the intermediate outputs to establish which stage it came from, and turn it into a
  check. Counting stage by stage showed that em dashes were already at 0 right after conversion (our code was not at fault, T-032 §8.1).
- Source (tr-agent, private): iss037, iss041 §1, §6, T-026, T-032 §8.1, tr-agent's working rules (post-run result analysis)

**E27 Most "the model can't do it" findings were defects in the measuring tools** [measured · any model]
- All three verdicts closed as "model limitation" were wrong: reasoning models cannot do JSON (-> a transport-path problem), LLM
  rewriting ruins the source (-> the prompt had not been measured), a length limit of 3.0 is fine (-> the wrong sample was chosen).
- Examples of measuring-tool defects: `think` was not sent to gemma4:e4b, so reasoning stayed on and it ran 20x slower (1.0 s vs
  11.8–21.7 s) · a parser threw away whole answers, so "75% accuracy" was the tool's score · an invalid value given to gpt-oss
  fell back to the default · temperature copied from another model's settings · measuring with a stale build · reusing an old
  glossary without checking its date.
- Source (tr-agent, private): T-026 §6.2.2, T-032 §8.3, §8.9, §8.15, T-030 §1, §4.10, design notes (model progress),
  a benchmarking-method note

## Structure

**E28 Do not translate text inside figures** [measured · digital PDFs with font information]
- Text inside diagrams leaked into body paragraphs and created fragment units, and the fragments led to pair misalignment and
  invented fill-ins. Removing text that falls entirely inside a figure box: pair misalignment 4 -> 0, fragmented body paragraphs
  37.7% -> 3.2%, run time 28% shorter (T-033 §8.39).
- A label sticking out 0.7 pt beyond the box is caught by the rule "the converter says it belongs to the figure, and it is not in
  the body font, so it is a label" (ISS-048).
- In one case a box swallowed a whole code listing as a figure -- a box is only a grouping; if its children are in the body code
  font, keep them as code (ISS-048).
- Source (tr-agent, private): T-033 §8.39, §8.46, iss048

**E29 Set heading depth from PDF bookmarks -> printed table of contents -> section numbers, in that order** [measured · any model]
- docling gives every heading depth 1. The final output of a 370-page book had 196 h1s. Font size gives order but not depth
  (a 120 pt chapter-opener number becomes an h1).
- Sample of 14: bookmarks (`/Outlines`) in 9, tag structure in 1. Every real book had bookmarks; none of the Korean PDFs had any.
  The share of headings carrying section numbers was 0–42% depending on the book. Learn a "font -> depth" mapping from headings
  fixed by bookmarks, and apply it to unnumbered headings in the same font. If one font maps to two depths, decide nothing.
- Fake headings (code comments, chapter-opener numbers, author names, text inside figures) made up 3–42% of headings. A
  "heading" set in a font of a different kind is not a heading.
- Source (tr-agent, private): T-029, T-033 §8.24, §8.26, §8.43, iss018

**E30 Per-page conversion cross-check** [measured · any model]
- Use each page's character count in the PDF text layer as the baseline; if conversion result / baseline >= 0.2, the page is a
  success. Exclude pages whose baseline is near zero (cover, figure pages). If fewer than 40% of the pages have a text layer, stop
  with "redo it as a scan"; if fewer than 40% of the pages succeed, stop with "the converter cannot read it". Otherwise insert a
  placeholder for each failed page and list them in the final notice.
- A threshold of 0.5 gave false positives on diagram-heavy pages (38–44%). A verdict that compared each page against the
  distribution within the document went blind on documents where every page was equally broken.
- Supporting cases: a 33-page image PDF produced 174 characters (5 per page) with `status: success`, `errors: []`. On a Korean
  CID-font PDF, docling read only 4.4% of a page. Strip embedded base64 before counting characters (in a 3-page output, 72,040 of
  86,542 characters were base64).
- docling returns `task_status`, `status`, and `errors[]`, but only the first was being read. Read all three.
- Source (tr-agent, private): T-040 §4, §5, iss047 §1–§5

**E31 Declare the source language** [measured: an incident · any model]
- The lowercase-start signal, the function-word list, the sentence-final punctuation `.?!`, counting words by spaces, plural
  stripping, and the index regex `[A-Za-z]` raised no exception on documents in other languages; they only made the results worse
  (0 index headwords, term inconsistencies, wrong joins). Do not detect the language automatically -- automatic scan detection
  has already been silently wrong (E5).
- Source (tr-agent, private): T-039 §1, §4, §5

**E33 The length-ratio thresholds were set by measuring the distribution** [measured · two English-to-Korean technical books]
- 6,678 pairs (book C 3,220 + book B 3,458, 2026-08-09). Overall max 2.22 · sources of 20+ characters (n=6,330) max 2.219 ·
  only sources that end as sentences (n=4,575) p99.9 1.077, max 1.114. With an upper limit of 1.5 and a lower limit of 0.15:
  false positives 0/4,575, tags and control tokens 0/6,678.
- Short sources spike for structural reasons (`This enables:` -> 2.15, a normal translation). The max of 2.22 was a case where the
  model filled in a source cut off mid-sentence.
- A lower limit of 0.3 flagged 14 cases, of which only 2 were real omissions. The first upper limit, 3.0, was set from a
  distribution that mixed in headings and cut-off sources, and it was too loose.
- Re-measuring the translation pairs of those two runs with this skill's `scripts/tr_tool.py` (2026-12-02): 6,640 pairs
  (placeholder units and empty pairs excluded), 4,561 that end as sentences with 20+ characters, 0 length-ratio violations,
  0 tags or control tokens leaking in, 281 sentence-final punctuation losses (4.2% -- these are outputs from before the correction
  stage). Running tr-agent's TS rule (its compiled build) on the same 6,640 pairs also gives 4,561 / 0 violations / 281 losses,
  so the port is correct. The 38 fewer pairs than in T-031 (14 of them verdict targets) come from the side that extracted the
  pairs: on the same run directory, the current version of tr-agent's verdict test script (`unitPairs`) returns 61 empty
  translations for book C, while the T-031 run record (2026-08-09) had 22. Book B is the same at 3,458. That script was changed
  after T-031 (last on 2026-08-22), but whether that is the cause was not checked.
- Source (tr-agent, private): T-031 §4, §5.1, §8, §8.1, tr-agent model config (`translation.verify`)

**E34 Find running headers/footers by their repetition** [measured · any model, conditional]
- docling classified a copyright footer as body text (text), so it appeared about 10 times in the final md and was translated
  separately in each chunk, which split it into four different translations. Body, header, and footer elements repeated verbatim
  on 3 or more pages were removed (headings, captions, figures, tables, code, and list items excluded). In test.pdf 44 elements
  were removed with no effect on the body (iss017, 2026-07-20).
- However, tr-agent's V2 -> V3 porting record says the net effect of this rule was negative across 12 documents. So do not run it
  unconditionally: use it only when repeated footers actually show up in the body, and list what was removed.
- Source (tr-agent, private): iss017, the V2 -> V3 porting record

**E35 In tables, translate only the natural-language cells** [designed and implemented · quality not measured]
- Tables came out as dict strings, or their cells stayed in English. Convert the cell grid to a markdown table and translate only
  the natural-language cells. Leave snake_case identifiers, numbers, and code as they are (iss015, 2026-07-20). If a table cannot
  be read at all, leave a placeholder with the page number (ISS-041).
- Source (tr-agent, private): iss015, iss041

**E36 Generation and verdicts take opposite temperatures** [measured · the principle applies to any model]
- Translation uses the vendor's recommended value (1 for gpt-oss); verdicts, classification, and style correction use 0.
  Translating with a 0 copied from another model's settings lost 43% of the sentence-final punctuation.
- Source (tr-agent, private): T-032 §8.9, T-026 P6, T-027 §6

**E37 Asking a small LLM to rewrite text ruins the source** [measured · small local models only; the lesson about task shape applies to any model]
- In the clean-up (clean) stage, four small models all failed, each in a different way (25–1,258 words deleted, 23–47% of
  paragraphs damaged). One model that looked perfect had returned empty responses for 28 of 30. The cause was not the model but
  the task shape "rewrite this"; changing it to "report positions only" makes deletion and invention structurally impossible.
  Digital documents pass through without clean-up.
- Source (tr-agent, private): T-018 §5, T-035 §7.2

**E38 Assemble by structure and stable ids** [measured · any model]
- When chunks were concatenated in completion order or by id suffix, figures vanished silently (the check for leftover markers did
  not see it either), and reprocessed chunks were pushed to the end of the document. Assemble using unit ids that are unique
  across the whole document and never change, together with the document structure. Check that the number of registered assets =
  the number of links in the final output.
- Source (tr-agent, private): T-028, design notes (document object model), T-035 §7.6

**E39 An in-document mechanism for polysemous words gave no benefit** [measured · any model]
- Registering method with the everyday Korean word for "way" caused 6 mistranslations where the programming sense was meant
  (e.g. "the transpose method" came out as "the transpose way"); 42 occurrences correctly got the programming term. A mechanism
  that picks the sense for each sentence was built, but it did not rescue a single real two-sense case, and it mistook terms
  whose renderings merely differed for two senses. About 90 calls, 27–28 minutes. It was turned off (2026-08-25).
  Leave polysemous words out of the glossary and let per-batch translation handle them.
- Source (tr-agent, private): T-030 §4.3, §4.4, §4.6, §4.7, GX10–GX13

---

## Where sources disagree -- found while porting; not yet fixed in tr-agent

| Where | Disagreement | What this skill follows |
|---|---|---|
| ISS-046 §4 / T-031, tr-agent model config | length-ratio upper limit 3.0 vs 1.5 | 1.5 (T-031 replaced 3.0) |
| T-030 §4.5 / T-036 §1 | term compliance for the same experiment: 80.7, 79.8, 98.7 vs 79.8, 79.8, 98.8 | T-030 |
| T-036 §1, IX2, T-030 | number of index headwords for the same book: 57, 259, 222 | no number used |
| T-027 §7 / design notes (WBS) | rate at which already-correct sentences get broken: 2–4% vs 2–7% | no number used |
| T-026 / T-027 §4, design notes (WBS) | the final figures for the style method (99–100%, 0, 0) are not in the body of T-026 | only T-027's run-011 figures |
| T-032 §8.8 / §8.12.0-A | the same words (miss, false refusal) are used in opposite directions | spelled out by direction |
| ISS-030 header / its decisions section | the header says "automatic detection", the decision says "the requester chooses" | the decision |
| ISS-037 header | two status lines ("crop adopted", "undecided"); in fact crop is not implemented (design notes, decision log) | the decision log |
| ISS-037 §7.1, T-043 / ISS-047 §5, design notes (scan document tree) | cause of the granite collapse: call path vs page complexity | recorded as open |
| iss011 / iss012 | where to restore code line breaks | ISS-041, T-033 (text-layer coordinates) |
| iss017 / the V2 -> V3 porting record | effect of removing repeated footers | conditional use only |
| T-031 §8 / output from the same run directory on 2026-12-02 | 6,678 pairs (4,575 verdict targets) now come out as 6,640 pairs (4,561). Empty translations for book C: 22 vs 61 | both recorded (E33); cause not checked |
