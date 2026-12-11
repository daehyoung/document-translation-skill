---
name: document-translation
description: >-
  Use when translating one whole English document (PDF, markdown or text -- tens to hundreds of pages) into Korean,
  or when checking a translation that has already been done.
  Splits the document into translation units with ids, builds the glossary from the whole document, takes only {id: translation} from the model,
  checks omissions and format defects with code, and at the end opens the outputs and traces each defect back to its stage of origin.
  Requests such as "translate this PDF into Korean", "translate this book", "translate the whole document", "check this translation" or "why does this translation look wrong" are the signal.
  Not for a few sentences or a short translation in conversation. The rules do not fit if the source is not English (see "Language assumption" below).
---

# document-translation -- translating a large document into Korean

> **Status: draft v0.1 (2026-12-02).** Only the **translation method** was extracted from the issue records and task records
> (2026-04 – 2026-10) of tr-agent (a PDF translation system the author built for 300–400-page books). It does not need tr-agent. **Only one document has been translated end to end**: a 6-page Nature paper
> (2026-12-03, translated with Claude subagents, reviewed with a different Claude model). The conversion defects and tool defects found over three runs (run-001 to run-003)
> were fixed in the tool and in these documents. There were no actual rejections, so re-translation after a rejection, reviewer translation and style correction have not run on a real model. It has not yet been run on a book of hundreds of pages or on a scanned PDF.
> `scripts/tr_tool.py` has been checked for these: it catches deliberately planted defects (`selftest`); two real markdown files lose not a single character when segmented and joined back (round-trip);
> on 6,640 real translation pairs from tr-agent it gives the same verdicts as tr-agent's TS checker; and every command runs end to end with fake translations.
> The prompt templates were run with Claude subagents on trial batches (1 translation batch of 28 units, 4 review batches -- including planted typos and mistranslations) and on three runs of the Nature paper (13 translation batches,
> 21 review batches, both term templates) ([references/prompts.md](references/prompts.md)).
> The source and the numbers for each lesson are in [references/evidence.md](references/evidence.md).
> If a step feels awkward or turns out wrong while you use it, tell the user and fix this document first.

## When to use

- **Use**: when translating a whole document and delivering it as a file. When checking a translation that already exists (use only segmentation and the checks).
- **Do not use**: for a few sentences or a short translation in conversation. Just translate those.
- **Language assumption**: the source is English and the target is Korean. Sentence splitting, sentence-final punctuation and word-base (plural-stripping) rules all assume English, so
  with a source in another language the results only get worse, with no error (evidence E31). If the source is not English, say so and stop.

## The pipeline as a human translation team

The stages copy what a human translation team does. Each stage has a different person, and a later person cannot fix an earlier person's mistake.

| Stage | Human counterpart | What it does | Output |
|---|---|---|---|
| 1 Conversion | the person who takes the book apart into loose pages | PDF -> markdown. Does not lose heading depth, lists, tables, code or figures | `convert/` |
| 2 Clean-up | the proofreading assistant | Joins sentences broken across a page break, joins headings cut by a line break, removes running headers/footers, strips scan margins | `source.md` |
| 3 Segmentation | the manuscript editor | Gives ids to translation units (sentences, headings, list items, table cells) and sets aside what is not translated (code, figures, formulas) | `units.json` |
| 4 Glossary | the terminology researcher | Extracts terms from the whole document, collects usage examples and fixes one rendering per term | `glossary.json` |
| 5 Translation | the translator | Sees only their own batch. Follows the glossary and returns only {id: translation} | `batches/*.out.json` |
| 6 Review | the reviewer (a different person from the translator) | Compares with the source and decides between approve, patch and reject | `review/` |
| 7 Post-processing | the copy editor | Makes the style uniform and restores lost sentence-final punctuation | `translated.json` |
| 8 Assembly | the typesetter | Puts code, figures and tables back in place and makes one file | `out/` |
| 9 Inspection | the inspector | Code checks, reading the outputs directly, finding the stage of origin of each defect | `report.md` |

## What changed the results most -- in order of measured effect

1. **If the source is broken, translation and review cannot fix it.** Review passed as "accurate" a chunk in which 82% was fragments from the scan margins, and
   a chunk with broken OCR was rejected three times on the same source and then failed (E1, E2). Conversion defects (15 of 15 figures empty, all 934 code blocks
   without line breaks, 38 lists dropped entirely) went through with all 8 verdicts green (E3). **Open the conversion result before translating.**
2. **Silent failures are the most expensive.** Because of code that filled empty translations with the source, 24% of the final document was English, and there was not a single error (E8).
   The review stage never ran once, yet the queue showed "completed 25" (E10). **Count what is missing and make it visible.**
3. **The one thing that raised terminology consistency was the glossary.** Term compliance was 80.7% without a glossary and 96–99% with one, and leaving out
   just 3 of 24 entries dropped it from 95.9% to 80.0%. A table of contents and a summary gave no gain (E14, E15).
4. **Format defects are caught by code, not by LLM review.** The review model approved 25/25 with 41% of sentence-final punctuation lost, and also approved 4/4
   cases of pair misalignment in which a neighbouring unit's translation had come in. A code rule restored 260 lost marks and brought it to 0/2,662 (E18, E19).
5. **Join sentences broken across a page break before translating.** A model given a cut-off source filled the gap with text it made up from context (2.22 times the length).
   Joining them with code at the conversion stage reduced the breaks from 230 to 34 (E6).

## Rules to follow, and why

Markers: **[measured]** the evidence includes a measurement · **[chosen]** a default chosen by the tr-agent author, so the user can change it ·
**[designed only]** the records contain a design but no measurement. Only the rules that hold whatever the model is are kept here; values for
small local models are not included in this repo.

- **Give each translation unit an id, and take only `{id: translation}` from the model.** Structure such as the source text, heading depth and line prefixes is
  attached again on our side. When the model was made to rewrite the source as well, in 4% of cases it overwrote the source field with the translation, and the longer output also increased failures. [measured] (E7, E9)
- **Match the response against the ids.** Count missing ids, ids that were not asked for, and empty values. Gather only the missing ids and send them again. A coverage of 70% is
  the threshold at which tr-agent retries, not an acceptable level -- the goal is all of it. [measured] (E8, E11)
- **Take out what is not translated and put it back afterwards.** Code, figures, formulas and HTML blocks do not go down the translation path. Model
  control tokens inside a sentence (such as `<|endoftext|>` and `[EOS]`) and `{{...}}` already present in the source are masked with placeholders and unmasked afterwards. Without masking,
  translation of such chunks succeeded 19% of the time; with masking, 100% (99% restored). Escaping gave the same success but lost 14% of the identifiers. [measured] (E12)
- **Build the glossary from the whole document, and choose one rendering by looking at usage examples.** Extracting from a sample misses terms, and the missing terms cost a lot.
  For each term, collect about three usage examples from the document, show them, and have one rendering chosen (asking about terms one at a time without context made entries inconsistent with each other).
  Do not ask about terms that never appear in the body text. Put in each batch only the terms that occur in that batch. [measured] (E14–E16)
- **Force term replacement only for product names, abbreviations and code identifiers.** Doing it for common nouns breaks particles and gets polysemous words wrong. [designed only] (E17)
- **Do not put a table of contents, a summary or an abstract in the translation prompt.** They gave no gain anywhere, and adding them without shrinking the batch raised sentence-final punctuation
  loss from 6.7% to 17.6%. [measured] (E15)
- **Review is done against the source, by a model different from the one that translated.** tr-agent used different
  models for translation and review to avoid self-confirmation bias [chosen -- there is no record measuring the effect of this independence]. Give the review input the source and the translation side by side.
- **Scale the review's response to the size of the problem.** For a one-character typo or a single term, fix only that sentence. Re-translate the batch only when the meaning is wrong
  or missing. Do not reject for fluency alone. When a batch that had been given 5 points and rejected anyway was re-translated, only 6 of 21 sentences were left
  [measured: the harm of re-translating a whole batch]. In tr-agent, the path that fixes only the sentence got only as far as a design [designed only] (E21)
- **Put a cap on rejections.** If a re-translated batch is rejected again (two rejections), use the translation the reviewer made directly, and show it in the final report
  as "reviewer translation". Otherwise one batch makes the whole document fail. [chosen -- the cap of 2 is the value in tr-agent's standard definition] (E22)
- **When rejections repeat, look at the source first.** If review names the "source" as the cause, or the same batch keeps getting rejected, open the conversion result.
  A broken source breaks in the same place however often it is re-translated. [measured] (E1, E2)
- **Trust code checks before LLM review.** Checks that only count (missing ids, length ratio, sentence-final punctuation, tags and control tokens leaking in)
  do not interpret the source, so the document's content cannot fool them. Checks that read and judge the source are swayed, together with it, by instructions planted in the document. [measured] (E18, E20)
- **Restore sentence-final punctuation with code, at the end.** If the source ends in `.?!`, append that same mark from the source to the end of the translation (do not change `?` to `.`).
  LLM style correction can delete it again, so do this after every LLM stage. The larger model lost more (translategemma-12b 0%, gpt-oss:20b 12%). [measured] (E19)
- **The target style is the plain declarative style `-다`** by default [chosen]. If styles are mixed, run one LLM correction pass that takes a few sentences at a time and changes only the sentence-final endings.
  Changing the endings with string rules produced ungrammatical sentences on adjectives (175 of 661). [measured] (E23)
- **Treat failure as a range.** If part is missing, go to the end with the rest, but say "partially complete" and list the missing places. If everything is missing, stop that stage
  as a failure. Neither discard anything silently nor throw away everything because of one item. [chosen] (E24)
- **Ask again unchanged only after a transport failure.** If the call itself failed (timeout, connection failure, process failure) or no answer file was produced, wait a few seconds and ask again. Content failures such as a malformed answer or
  missing lines come back the same when the same input is asked again at the same temperature -- change the conditions (a smaller batch, a different model) or ask only for what is missing. [measured] (E25)
- **Do not delete intermediate outputs.** Write each run to a numbered directory, and keep the conditions of that run (model, batch size, prompt) with it.
  Comparing runs is half of the analysis. Keep failed runs all the more. [chosen]
- **"Checks passed" is not the end.** The checks look only at ratios and counts. When done, read the final document and the intermediate outputs yourself, trace each defect you find
  back to the stage it came from and confirm it, and turn it into a check so that the machine catches it next time. A translation that passed all 8 verdicts contained OCR-garbage headings
  (`# The M`, `# APPLYIN`), and it was a person who found them. [measured] (E3, E26)
- **When you reach the conclusion "the model can't do it", suspect the measuring tools first.** All three verdicts that tr-agent closed as "model limitation" were wrong,
  and most of its model-comparison conclusions were defects in the measuring tools (reasoning not turned off, so 20 times slower; a parser that discarded answers; a temperature copied from another model's settings). [measured] (E27)

## Procedure

The detailed rules, checks and pitfalls of each stage are in [references/stages.md](references/stages.md). Read it through before starting.
Everything exchanged with the model is a file: when `tr_tool.py` writes a `*.prompt.txt`, send it to the model and write the answer, untouched,
to the `*.out.json` of the same name. Then `*-merge` / `apply-review` match the answers and apply them.

**This skill does not define how to "send it to the model" -- it defines only the contract.** The skill is written so that it does not depend on one agent environment.

| Contract | Content |
|---|---|
| Input | `X.prompt.txt` (one file or a directory), a model name, (optional) a reasoning level |
| Output | `X.out.json` in the same place (the model's answer, untouched) and a provenance stamp `X.out.meta.json` (`prompt_sha256`, `out_sha256`, model name) |
| Means | **The model-calling tool the environment provides**: a subagent-call skill (the author uses one named `subagent-call` in the pi coding agent; it is not part of this repository). **Actually open and read that skill's SKILL.md** and use the commands written there. Only a tool that leaves the provenance stamp counts -- even if a subagent tool shows in the tool list, do not take answer files through it (they carry no stamp and are refused) |
| If there is no such tool | **Report and stop.** Do not write code that guesses a model server address and calls it directly, and the session model does not translate either |

**Only the calling tool writes `.out.json`.** The session model (you, reading this skill) must not read a `.prompt.txt`, make up the answer and write the `.out.json`.
**This holds even if you are the same model as the designated translation model** -- translation has to be done by a separate call that sees only one batch (the long context of this
session must not leak in), and once you start writing, the context fills up over dozens of batches and the run breaks off midway. If you cannot find a calling tool there is one thing to do:
report "There is no model-calling tool. What I checked: ..." and stop. Do not report the translation stage as "done".

**Code enforces this rule.** `merge`, `apply-review`, `keyword-merge`, `glossary-merge` and `style-merge` do not use answers that have no provenance stamp or whose
hashes do not match (answers written directly, answers edited after they were received, answers to a different prompt); they print "answers without a provenance stamp N" and end in failure.
**Do not edit answer files** -- stripping a fence or rewriting the JSON is editing too (the hash changes and the answer is refused). If the tool cannot read
an answer (unparsable), ask only that batch again in the next round, and if it still cannot be read, show the user that part of the answer -- it may be a defect of the tool.
When this was only written in words, gemma-4-31b, in a setting with no calling tool, translated directly and reported "done" two times out of two (2026-12-08).
After code blocked that, in full-paper runs it attached an exception option on its own twice: once after editing 33 answer files to fix one unparsable batch
(run-002), and once, when unstamped answers taken through the subagent tool were refused, by finding in the source an option hidden from the help (run-003).
So **there is no exception option.** When an answer is refused there are only two ways: get it again through the calling tool, or stop and report. Editing the tool's source or
making a provenance stamp by hand breaks this rule.

```bash
T=<this skill folder>/scripts/tr_tool.py      TPL=<this skill folder>/templates
```

0. **Create the run directory.** `<document name>/run-NNN/` (ask the user where; if they say nothing, next to the source). As the first file, write in `run.md`
   the source path, the date, the conversion tool, the translation model and the review model, the batch size and the target style. When something changes, add it there.
   **Check the model-calling tool at this point** (the contract table above): read the SKILL.md of the environment's subagent-call skill to the end (do not write
   "calling tool: ..." in `run.md` without having read it), and confirm with that skill's own check procedure that the translation model and the review model can actually be called. If the model name the user gave does not exist, do not swap in a similar name; ask. Write in `run.md` the tool, the model
   names, the reasoning level, and the values the calling side cannot set (temperature and the like). If the document is large enough to run for more than a few dozen minutes, also check, as the calling tool's skill
   directs, that the model server can be used for that long (a reservation, for example) (one paper of 623 units took about 80 minutes for translation and review). If there is no tool, report and stop here --
   that is cheaper than finishing conversion and segmentation and then getting stuck at translation.
1. **Conversion** (`stages.md` §1). **Ask the user whether to use docling** (unless they have already said): whether to use it, and what the server address or command is.
   Once you have the answer, confirm that it is actually reachable (`/health` or `docling --version`). If it is not, do not quietly fall back to `pdftotext`; tell the user so, and what
   is lost (heading depth, tables, code box coordinates, the formula stage), and ask again. Write in `run.md` the tool used, its version, and whether JSON was received.
   Right after conversion, run `convert-check <converted markdown> --pdf <source>` to see dropped numbers (table cells), and if there are formulas that could not be read, name
   the placeholders with `formula-batches --mark` (before clean-up -- see Formulas below). When done, **compare the character count of each page with the PDF text layer**
   (empty pages, half-empty pages), and open samples of tables, figures, code, lists and heading depth. Show the result to the user and ask whether to go on to translation.
2. **Clean-up** (`stages.md` §2). Join sentences broken across a page break, join cut headings (`segment` reports candidates), handle running headers/footers, remove spaces the converter inserted (`despace source.md` -- in URLs, inside parentheses, before punctuation). After fixing, compare to make sure no characters other than whitespace have disappeared.
   **Formulas** (`stages.md` §2.5): when the conversion output contains `<!-- formula-not-decoded -->`. First decide the route that will render the formulas -- 1 a frontier model (recommended: claude-sonnet-5-5),
   2 a local model (recommended: qwen4-35b), 3 TexTeller (`scripts/run_texteller.py`, if its packages are installed). If the translation and review models are frontier models, take route 1;
   if they are local models, check which of routes 2 and 3 can be used and ask the user. If none of the three works, the formulas stay as images.
   `formula-batches --mark` writes an image and a question for each formula and names the placeholders (before clean-up) -> clean-up -> `formula-positions` asks the model only about formulas
   whose position is suspicious, and `formula-move` moves the markers -> a model renders each formula as LaTeX (`formula-merge`) and a different model reviews it against the image
   (`formula-review-batches`, `formula-apply-review`) -- this part may run separately from translation -> **after assembly**, `formula-apply` finds the markers in the translation
   by name and replaces them with `$$` blocks. Formulas that did not pass review stay as images and are listed in the report.
   **Inline math** (`stages.md` §2.6): `inline-math source.md` counts the broken spans (`π θ ( a t | s t )`). If it is not 0 and a model that reads images is available,
   on the cleaned-up source `inline-math --out-dir` writes paragraph images and questions -> the model answers only the LaTeX of each span -> `inline-math-apply` compares the characters and then
   inserts it as `$...$` -> a different model reviews it against the image (`inline-math-review`). The model does not rewrite the source sentences. Spans that fail a check stay as in the source.
3. **Segmentation**: `segment source.md --out units.json`, then join the source back with `assemble units.json --source-only` (round-trip) and check that it is the same apart from whitespace.
4. **Glossary** (`stages.md` §4):
   `keyword-batches` -> model -> `keyword-merge [--seed <index terms>]` -> `keyword-heads` (last words of compounds as stand-alone candidates) -> `keyword-frequent` -> model -> `keyword-frequent-merge` (among frequent words with no stand-alone entry, the ones the model picked) -> `kwic` -> `glossary-batches` -> model -> `glossary-merge`.
   After building it, state the number of entries, and stop if the glossary is empty (an empty glossary once went through three runs without anyone noticing).
   **Before translation, fix the places where glossary entries disagree with each other**: `glossary-check glossary.json --out-dir terms --template $TPL/glossary_check.txt --kwic kwic.json` -> model ->
   `glossary-fix terms --glossary glossary.json --out glossary.json`. A glossary built by asking 25 terms at a time separately gives the same word diverging renderings (E41).
5. **Translation** (`stages.md` §5). Send the `*.prompt.txt` files that `batches` wrote **through the calling tool** (the contract above -- you do not write the answers yourself):
   ```bash
   python3 -I $T batches units.json --out-dir batches --glossary glossary.json --template $TPL/translate.txt
   python3 -I $T merge units.json batches --out translated.json
   python3 -I $T batches translated.json --out-dir batches --glossary glossary.json --template $TPL/translate.txt  # only the missing ones
   python3 -I $T merge translated.json batches --out translated.json
   ```
   `merge` shows missing units, keys that were not asked for, placeholders that did not come back and outputs it could not read. Repeat until nothing is missing.
6. **Review** (`stages.md` §6): `review-batches` -> review model -> `apply-review` -> rejected units go back to `batches` -> `merge` -> review again.
   If a re-translated unit is rejected again, it is put in an `_x` batch, and the review model translates that batch (reviewer translation, listed in the report).
   When review is done, run `check`, and send the units flagged for a glossary term not followed, English left untranslated or a missing citation back to review once more, with the reasons, using `review-flags` (`stages.md` §6).
7. **Post-processing**: if the polite style (`합니다`체) is mixed in, `style-batches` -> model -> `style-merge`. And always `despace translated.json` (converter spaces left in the translation, and particles spaced after Latin text), and at the very end, `fixpunct`.
8. **Check and assembly**: `check translated.json --glossary glossary.json --json check.json`, `assemble translated.json --out out/<document>.ko.md`,
   and if there are formula markers, `formula-apply out/<document>.ko.md formulas.json --out out/<document>.ko.md`.
9. **Inspection** (`stages.md` §9): read the final document at the beginning, the middle and the end, compare the places the checks flagged against the source, and write down the stage of origin of each defect.
   If the source has to be fixed, segment again in a new run directory and carry the old translations over with `carry` (only units whose source changed go out for translation again).
   Do not re-translate a unit in which only one term is wrong; add the term to the glossary and send the unit back to review only (`stages.md` §9, item 5).
10. **Report**: see "What to report at the end" below.

**When translating a large document inside the session**: all state is in files, so even after the context is compacted, `merge` tells you what is left.
Send the batches through the tool of the contract above. If the tool takes a whole directory, runs the prompts in order and skips those that already have an answer,
use it that way -- it survives interruptions better than the session model calling batch by batch. When an environment's calling skill hands batches to subagents
one at a time, give them only the `.prompt.txt` path, have them write the answer to `.out.json`, and do not dispatch more than five at once.
Whichever way the answers came, `merge` checks them in the same way.

## Who does each stage (without tr-agent)

| Stage | Use | If not available | Evidence |
|---|---|---|---|
| Conversion (digital PDF) | docling (`docling-serve` or the `docling` CLI). Get JSON and markdown together | `pdftotext -layout`, PyMuPDF. **This path was never measured in tr-agent** -- heading depth, tables and lists disappear, so open the result more carefully | E3, E4 |
| Conversion (scanned) | Only when the user says it is a scan. Going through docling is tr-agent's direction, but the choice of OCR engine is **open** | tesseract (for Korean, `kor.traineddata`). Compare the result with the page images | E2, E5 |
| Line breaks in code blocks | Read the code again from the PDF text layer using the converter's box coordinates | Mark it "needs comparison with the source" | E4 |
| Formulas | One of three routes renders each formula as LaTeX (1 a frontier model, 2 a local model, 3 TexTeller -- only `scripts/run_texteller.py` needs packages), and a **different** model reviews it against the image (`formula-*`; the calling tool sends the image along) | If there is no docling JSON or no model that reads images, leave the formulas as images and list them in the report. Do not have LaTeX written from the text layer alone | E42, E50 |
| Glossary conflicts | `glossary-check` produces candidates and a model decides which renderings to change (`glossary-fix`) | Show the candidate list to the user | E41 |
| Segmentation, batching, merging, applying review, checks, assembly | `scripts/tr_tool.py` (Python 3.9+, standard library only) | -- | -- |
| Translation | The model the user designated, called through the tool of the contract above. If none was designated, ask | If there is no calling tool, report and stop. Direct translation by the session model is not accepted (the tool refuses it) | chosen |
| Review | A model **different** from the translating one | If only the same family is available, write that in the report and use a fresh subagent that only compares against the source | chosen |
| Style correction | A small general-purpose model was enough (gemma4:e4b, temperature 0, reasoning off) | The session model | E23 |

**There are no numbers for translating with the session model.** The batch size (800 output tokens), the review input size and the prompt wording were all measured
on small local models. With the session model, keep only the contract (ids in, `{id: translation}` out, placeholders unchanged, glossary followed), and start the batches at `--budget 3200`
(about 3,200 source characters) and adjust them as you see the results. If you change it, write it in `run.md`.

## Working with the user

- **Ask before starting** (do not ask about what the user has already said): the source file; **whether it is scanned or digital** (the user decides -- automatic
  detection by looking inside the PDF misread a compressed digital book as a scan, E5); **whether to use docling for conversion and where it is** (a `docling-serve` address or the `docling` command; do not find and decide this yourself -- see step 1 below); the scope (all / some chapters / sections to leave in the original, such as the bibliography and the index); the target style (default `-다`); any existing
  glossary or renderings that must be kept; whether to keep the book title and proper nouns in the original; the model that translates and the model that reviews; where the outputs go.
  Write the answers in `run.md`. Decisions that the translator and the reviewer both need to know, such as style and proper nouns, go into `segment --style-guide "..."` --
  it is stored in `units.json` and goes into the translation template and the review template as the same sentence (it was once written separately in two places and the two disagreed, E23).
  A translator who sees only one batch cannot follow a document-wide rule such as "give the original term alongside only the first time" -- handle such rules with the glossary.
- **Stop once when conversion is done.** Show the per-page check and the sample results, and ask whether to go on to translation. If the contamination is heavy, translating it is pointless.
- **What to report at the end**: the conversion tool; the number of formulas and the formulas left as images; the number of renderings changed in the glossary; the number of units and how many were translated; what is missing (units that carry the source as is); batches the reviewer translated directly; the check results (counts of `error`, `suspect`
  and `watch` findings, with representative cases); the term compliance rate; style mixing; what you found by reading the output yourself and its stage of origin; the output paths. Do not report only "checks passed".

## How it connects to other skills

- **A subagent-call skill** (the environment's): the means of calling the translation, review, term and style-correction models. Every "send it to the model" in this skill
  becomes a command of that skill. When the environment changes, swap in a skill that implements the same contract.

## Reference files

| File | When to read it |
|---|---|
| [references/stages.md](references/stages.md) | Read it through before starting. Per stage: input, what it does, rules, checks, pitfalls |
| [references/prompts.md](references/prompts.md) | Where the templates in `templates/` came from, what was changed, and which model they were measured on. Before changing a template |
| [references/evidence.md](references/evidence.md) | The evidence for the rules (E numbers), the numbers and their conditions, source documents, places where sources disagree |
| `templates/*.txt` | Prompt templates for translation, review, term candidates, renderings and style correction. Passed with `--template` |
| `scripts/tr_tool.py` | Everything the model does not do. `python3 -I tr_tool.py --help` lists the commands, and `selftest` tests whether it catches planted defects |
