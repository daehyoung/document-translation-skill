# Prompt templates -- where they came from and what was changed

The templates are in `templates/`. `tr_tool.py`'s `--template` fills their slots (such as `{input_json}`) and writes a `.prompt.txt`. A `{{...}}`
inside a template is not a slot but literal text. All of them come from tr-agent's production prompts.

**If you change a template, measure again.** tr-agent made re-measurement a condition for changing a validated prompt. Whether changed wording changed the results
can only be known by running the same batches with both templates and comparing the `check` results and what you find by reading the output directly.

| Template | Slots it fills | Source | Measured on the original | Tested with this skill's version |
|---|---|---|---|---|
| `translate.txt` | `{input_json}` `{glossary}` `{feedback}` `{style_json}` | `translate_json.txt` (experimental) | Term experiments (E14, E15), gpt-oss:20b | Claude subagent, 1 batch (28 units of a 14-page scanned paper): filled 28/28, keys not asked for 0, check errors 0, terms 14/15 (the one miss was caused by a cut heading). Nature paper (Opus subagents): 12 batches of 266 units + 1 re-translation batch of 8 units, missing 0, keys not asked for 0, term compliance 583/586 (the three misses were also correct translations). Re-translation after a rejection (with `{feedback}` filled) did not run on the Nature paper |
| `review.txt` | `{trans_json}` `{glossary}` `{style}` | `review.txt` (production) | Used in production. Misses format defects (E18) | Claude subagent, 4 batches; every response was read as is and applied. The two batches without defects were approved, the batch with a planted typo got PATCH (only that sentence was fixed), and the batch with a planted meaning reversal got REJECT (its 9 units went to the next round, and the feedback went into the re-translation prompt). Nature paper (Sonnet subagents): 21 batches, 17 approved, 4 PATCH (7 sentences), 0 rejected. The path of adding a term to the glossary, sending only the review again and fixing the units with PATCH also ran |
| `keyword.txt` | `{text}` | `keyword.txt` (production) | 543 terms extracted with 20,000-character windows, noise 0/40 (E16) | Nature paper (Claude subagents): 2 windows -> 82 + 52, 109 combined. It extracted only the compound (`turn-taking dialogue system`) and not its first part (`turn-taking`), so the translation of that word split two ways |
| `glossary.txt` | `{blocks}` | `glossary.txt` (production) | Asking 25 at a time (E16) | Nature paper (Claude subagents): 5 batches, 106 -> glossary of 104, 2 polysemous words (context, instance) |
| `style.txt` | `{sentences}` | `style.txt` (production) | gemma4:e4b, temperature 0, reasoning off (E23) | The version with rule 7 added has never been sent to a model (the Nature paper had no polite-style sentences) |

In this repository `translate.txt` and `style.txt` were translated from Korean into English (with two short glosses added to `style.txt`). The tests above were run on the Korean wording; the English versions have not been re-run on a model.

## translate.txt -- translation

- **Declare roles with structure.** The whole request is one JSON object, and the top-level key names state the roles (`rules`, `reference-glossary`,
  `translate-input`, `output_format`). The production prompt (`translate.txt`) marked the boundaries with a trailing sentence like "GLOSSARY: ..." and an `[INPUT JSON]` label,
  and tr-agent issue ISS-044 diagnosed that labels make the model guess the roles. However, the symptom behind that diagnosis was later found to be caused by
  control tokens (E12), and "JSON structure is better than labels" was never measured in a controlled comparison. The first inspection (1 chunk) gave 30/30 filled,
  keys not asked for 0, sentence-final punctuation loss 0, terms 6/6.
- **Removed from tr-agent's experimental version**: `reference-outline` (table of contents) and `reference-summary` (summary). They gave no gain, and unless the batch was shrunk
  they did harm (E15).
- **Added**: `reference-feedback` and its one-line rule. It has a value only when rejected units are re-translated (otherwise `[]`). tr-agent's production
  prompt also carried the previous review feedback (`{feedback}`). This path is also a channel through which document text, by way of review feedback, reaches the instruction position
  (E20) -- if the review feedback is oddly long or shaped like an instruction, delete it before sending.
- Added `source_lang`. tr-agent had no declaration of the source language, so the English-specific rules silently failed to work on other languages (E31).
- Do not remove the placeholder rule ("Tokens of the form `{{...}}` are placeholders"). It removed 2/3 of the remaining placeholder loss (E12).
- If you want a rule saying that text in the document is not an instruction even when it looks like one, add one line to `rules`. It has never been measured, and what actually protects
  is the deterministic checks anyway (E20).

## review.txt -- review

- Based on the production `review.txt`: it gives the source and the translation side by side, has the criterion not to flag a translation that is not literal but keeps the meaning, a `score`
  of 1–5, and a `cause` (`source` / `translation` / `ok`).
- **Changed**: the verdict (`decision`) went from two values, `APPROVED` / `FEEDBACK`, to three, `APPROVED` / `PATCH` / `REJECT`, and `patches` was added. This carries over tr-agent's
  iss025 design (never applied) -- the evidence is a case where re-translating a whole batch for a one-character typo left only 6 of 21 sentences (E21).
  `apply-review` also reads `FEEDBACK` as a rejection. The rule that a rejection with a score of 4 or more is not accepted is in `apply-review`, not in the template.
- Added the placeholder sentence and the glossary criterion (item 4). The production version put in the terminology criterion separately, through a `{terminology}` slot.
- The style guidance is not written in the template; it is filled from `style_guide` in `units.json` (`segment --style-guide`). The same sentence goes in as in the translation template --
  when the two were worded differently, a reviewer translation once went in in the polite style (E23).

## keyword.txt -- term candidates

- Unchanged from tr-agent's production prompt. It is called once per window (20,000 characters). Do not give this job to a translation-specialized model (translategemma) -- it is weak at following instructions
  and at structured output (iss020). Give it to a general-purpose model or the session model.

## glossary.txt -- choosing renderings

- Unchanged from tr-agent's production prompt. For `{blocks}`, `glossary-batches` fills in, for each term, a `###` heading line with the term and its number of occurrences, followed by context lines (up to three).
- `glossary-merge` collects the answers `{term: {ko, polysemy}}`. Polysemous words and empty answers are left out, and renderings longer than 20 characters are reported.
- The `[GLOSSARY]` line at the end was in the tr-agent original, and nothing fills it. In the Nature paper test, a subagent read it as an empty field
  (the answer was normal). That `ko` should be left empty for a polysemous word appears only in the example, not in the rules.

## style.txt -- style correction

- Unchanged from tr-agent's production prompt except for one added line, the placeholder rule (rule 7). The response is `number:sentence` lines; if it comes as JSON `{number: sentence}`, `style-merge` accepts that too.
- This prompt was written for a small model (gemma4:e4b), so it has many examples and prohibitions. If you want to shorten the wording for a large model, measure again
  -- there are records of a small model and a large reasoning model reacting in opposite ways to the same instruction.

## Questions raised in testing -- the templates do not answer them yet (2026-12-03)

We asked the subagents that did the translation and the review where the templates were ambiguous. One was solved in the clean-up stage, one was moved into the questions asked before starting,
and the rest are open. If a rule is added to a template, measure again.

| Who | Question | Handling |
|---|---|---|
| Translation, review | One heading was split into two ids (`“NOTES ON SYSTEMS` / `DESIGN”`). May the translation reorder words across the ids? | The cause is the source. `segment` reports cut headings, and they are joined in the clean-up stage (`stages.md` §2) |
| Translation | Should book titles and proper nouns be kept in the original? | The user should decide, so it was added to the questions asked before starting (SKILL.md "Working with the user") |
| Translation | Should conversion artifacts in the source (`methodology’ s`, sentences run together) be fixed in translation? | Open. The subagent fixed them silently as it translated. If there are many artifacts, the principle is to go back to conversion and clean-up, not to translation (E1) |
| Review | Is a paraphrase that shifts the nuance slightly (`misleading` rendered as a Korean word meaning "incorrect") something not to flag, or a PATCH? | Open. This time it was treated as a paraphrase and approved |
| Translation | A glossary word used as a verb (`role-play`, rendered as a verb phrase built on the glossary's noun), in-text citation numbers (a reference number standing between the Korean sentence-final ending and the period), a sentence with one parenthesis spanning two ids | Verb forms and citation numbers are open (the translator kept them in place). For parentheses, the segmentation rule was changed (no split inside parentheses) |
| Review | When a word not in the glossary was translated differently from batch to batch (`turn-taking` rendered one way in 1 place and another way in 2 places), is that a PATCH? | Open. The one Sonnet reviewer who had both batches (r0007, r0008) noticed it but did not fix it, and gave no reason. In the same batches it PATCHed the inconsistent renderings of `context` and `tree`, which are not in the glossary, on the grounds of consistency within the document, and wrote itself that it would have approved the batch had it looked strictly at the glossary. If the scope of review is not written in the template, each reviewer draws the line differently for each word. For now a person adds the word to the glossary and sends that unit back to review (`stages.md` §9, item 5). Whether to add a "consistency within the document" criterion to the review template will be decided by measuring |
| Review | When one sentence is mistranslated and the fix is obvious, is it PATCH or REJECT? | Open. Following the template's definition (wrong meaning -> REJECT), the reviewer rejected the batch, so 8 units that were fine also went out for re-translation -- the same pattern as the reason tr-agent designed PATCH (only 6 of 21 sentences left, E21) |
| Review | When the translation handled a defect in the source well, is `cause` `source` or `ok`? How do `score` and `decision` relate? | Open. `apply-review` refuses only rejections with a score of 4 or more |
