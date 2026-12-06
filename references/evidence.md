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
