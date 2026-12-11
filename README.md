# document-translation

A [Claude Code skill](https://code.claude.com/docs/en/skills) for translating a whole English document (PDF, Markdown or plain text, from a few pages to a few hundred) into Korean, and for inspecting a translation that already exists.

The skill is a written procedure, not a model. It tells the agent which stages to run, in what order, and what to check before moving on:

1. **Conversion** — PDF to Markdown, then compare each page with the PDF text layer before translating anything, and check that the decimals and percentages in the text layer made it into the Markdown (`convert-check`, catches dropped table cells).
2. **Clean-up** — join sentences broken across page breaks, drop running headers and footers, remove spaces the converter inserted (`despace`).
   - **Formulas** — formulas the converter could not read are named, checked for position, rendered one at a time as LaTeX from a cropped image, reviewed against the image by a different model, and put back after assembly (`formula-*`). Those that do not pass review stay as images.
     - When cropping, neighbouring body-text lines caught at the top or bottom edge of a formula image are trimmed off, so the renderer does not turn them into part of the formula (`formula-batches`; trimmed formulas are listed so a few can be opened and checked).
     - The rendering route is chosen before the stage starts: 1 a frontier model, 2 a local model, or 3 TexTeller, a formula-only recognition library run by `scripts/run_texteller.py`, whose answers are normalized and checked by `formula-ocr-merge`. Frontier translation and review models mean route 1; with local models the user is asked to choose between 2 and 3. Review by a model that reads images is the same on every route.
   - **Inline math** — code finds broken inline-math spans; the model answers only the LaTeX of each span, and code checks the characters before inserting it as `$...$` (`inline-math*`).
3. **Segmentation** — split the text into translation units with ids; set aside code, figures and formulas.
4. **Glossary** — extract terms from the whole document, add stand-alone candidates for words that only appear inside compounds or occur often without an entry (`keyword-heads`, `keyword-frequent`), pick one rendering per term from its usage examples, then fix renderings that diverge across entries before translating (`glossary-check`, `glossary-fix`).
5. **Translation** — send batches; accept only `{id: translation}` back.
6. **Review** — a different model compares translation and source and decides approve, patch or reject. Rejections are capped. Units the code checks flag (glossary not followed, English left over, missing citations) go back to review once with the reasons (`review-flags`).
7. **Post-processing** — unify the target style, remove converter spaces left in the translation and match particles after inline math (`despace`), and restore lost sentence-final punctuation in code.
8. **Assembly** — put code, figures and tables back and write one file.
9. **Inspection** — read the output, and trace every defect back to the stage it came from.

Anything that can be counted is done by `scripts/tr_tool.py` rather than by the model: segmentation, batching, matching answers to ids, finding missing units, length and punctuation checks, and assembly.

## Where it comes from

The procedure, thresholds and prompt templates were extracted from **tr-agent**, a translation harness the author built in 2026 to translate long technical documents with small local models. tr-agent enforced the stages in code; this skill hands the same stages, roles and checks to a large model as text. Each rule in the skill is tagged as `[measured]`, `[chosen]` or `[designed only]`, and [references/evidence.md](references/evidence.md) lists what was measured, on which model and under which conditions. Most numbers there come from small local models (translategemma-12b, gpt-oss:20b, gemma4:e4b), not from Claude.

## Install

Clone the repository into your skills folder:

```bash
git clone https://github.com/daehyoung/document-translation-skill.git ~/.claude/skills/document-translation
```

Claude Code picks the skill up by its description; you can also call it with `/document-translation`.

Requirements: Python 3.9 or later (`scripts/tr_tool.py` uses the standard library only). Only `scripts/run_texteller.py`, used by the optional formula route 3, needs packages: `texteller` 1.0.2 (which pulls in torch and transformers) and about 1.2 GB of weights; without them it exits and the other formula routes are used. For PDF conversion the procedure suggests docling, with `pdftotext` or PyMuPDF as fallbacks; these are not installed by the skill.

```bash
python3 -I scripts/tr_tool.py --help      # list of commands
python3 -I scripts/tr_tool.py selftest    # checks that the built-in checks catch planted defects
```

## Layout

| Path | What it is |
|---|---|
| `SKILL.md` | The procedure the agent follows, the rules and why they exist |
| `references/stages.md` | Inputs, rules, checks and pitfalls for each stage. Read before starting |
| `references/evidence.md` | Evidence for each rule (E1–E50): numbers, conditions, sources, and where sources disagree |
| `references/prompts.md` | Where each prompt template came from, what was changed, and what it was tested on |
| `templates/*.txt` | Prompt templates for translation, review, term candidates, frequent-word selection, glossary renderings, glossary conflict check, formulas (rendering, position, review), inline math (rendering, review) and style correction |
| `scripts/tr_tool.py` | Everything the model does not do (standard library only) |
| `scripts/run_texteller.py` | Optional: renders formula images as LaTeX with TexTeller (formula route 3). The only script that needs packages |

## Status and limits

- **Draft v0.1.** First used end to end on three papers (a 6-page Nature paper and two arXiv papers) with Claude subagents translating and a different Claude model reviewing. The status note at the top of `SKILL.md` was written after the first of them and has not been updated since.
- Since then it has been run on a 43-page arXiv paper (2512.24601v3) in five skill runs with different translation models (E40, E43) and on a 315-page book (arXiv 2501.09223v4), whose 327 unread formulas then went through the formula stage (E41, E42). After the new stages were added, two 20-page end-to-end runs: one where a single local model (qwen4-35b-a3b, IQ4_XS) did the session, translation, review and formulas (E44), and one with claude-sonnet-5-5 as session and translation model and claude-opus-5-5 reviewing (E49). The defects the second run found were fixed and checked on another 10 pages, but the fixed skill has not been run end to end again (E49). Each of these is a single run. It has not been run on a scanned PDF.
- The formula and inline-math stages need a model that can read images; without one, formulas are left as images. This holds for the TexTeller route too, because its formulas still go through review against the image.
- Formula-image trimming and the TexTeller route were measured on 116 formula images from two books, judged by claude-opus-5-5, one run each (E50). The trimming thresholds and the normalization rules were set by looking at those same images, so the numbers there are not from an unseen document. Neither has been tried on another book or on a scanned PDF.
- **Answer files need a provenance stamp.** `tr_tool.py` accepts a model answer (`X.out.json`) only when a stamp file (`X.out.meta.json` with the SHA-256 of the prompt and of the answer) sits next to it. The stamp is written by a model-calling tool that follows the contract in `SKILL.md`; **this repository does not ship one.** Without such a tool the agent is told to report and stop at the translation stage, so you need to provide a calling skill or script for your environment.
- The skill was written in Korean. This repository is an English translation of it. The translation and style templates were translated from Korean for this repository and have not been re-run against a model; the other templates are written in English in the Korean skill too and are copied as they are.
- Source language must be English and the target language Korean: sentence splitting, punctuation and lemma rules assume English source text.
- Batch sizes and prompt wording were measured on small local models; with a large session model the skill keeps the contract (ids in, `{id: translation}` out, placeholders unchanged, glossary followed) and starts from a default batch size.
- `units.json` records the absolute path of the source file. Remove it before sharing a run directory.

## Background

The author's blog (in Korean) has a series on why a skill like this is "a program written in words": [daehyoung.github.io/blog](https://daehyoung.github.io/blog/).

## License

[CC BY-NC 4.0](https://creativecommons.org/licenses/by-nc/4.0/). You may share and adapt this skill for non-commercial purposes with attribution. The full text is in `LICENSE`.
