#!/usr/bin/env python3
"""tr_tool.py -- the deterministic (no-LLM) stages of the document-translation skill.

The model translates; this script does segmentation, batching, merging, checks and assembly.
The rules and thresholds are ported from tr-agent's production code -- do not re-tune them.
The tr-agent rule each one came from is noted above it.

  segment   markdown -> units.json (translation unit ids, blocks not to translate, masked notation)
  keyword-batches / keyword-merge
            split the whole document into 20,000-character windows, ask for term candidates, collect the answers into terms.json (index seeds can be added)
  kwic      term list -> usage examples (KWIC) (input for the glossary prompt; terms absent from the text are filtered out)
  glossary-batches / glossary-merge
            ask about the usage examples 25 terms at a time, collect the answers into {term: rendering} (polysemous words are dropped)
  formula-batches / formula-positions / formula-move / formula-merge / formula-review-batches / formula-apply-review / formula-apply
            name the formulas the converter could not read (--mark), ask the model to move only those whose position is doubtful, get each one as LaTeX,
            review it, and after assembly find each by name and put it in
  convert-check
            check that the decimals and percentages in the PDF text layer are in the conversion output (catches dropped table cells)
  keyword-heads
            add words that occur in several compounds as stand-alone term candidates (without a stand-alone glossary entry they diverge in the text)
  retranslate / review-flags
            send units back to translation / send units caught by the code checks back to review together with the reason they were caught
  glossary-check / glossary-fix
            find candidates where the same word got different renderings in the glossary, ask the model, apply the answers to the glossary (before translation)
  batches   units.json -> batch input files (b0001.in.json ...)
  merge     batch outputs ({id: translation}) -> translated.json; missing ids go to the next batch
  carry     old translated.json -> new units.json; moves translations onto units with the same source (after editing source.md and segmenting again)
  review-batches / apply-review
            send source and translation side by side to review; apply approve / patch / reject (two rejects -> reviewer translation)
  style-batches / style-merge
            send only sentences ending in polite style (`합니다`체), 10 at a time, to be corrected to plain declarative style (`-다`) (optional)
  despace   remove spaces the converter inserted (in URLs, inside parentheses, before punctuation). source.md before segmenting, translated.json before assembly
  fixpunct  re-attach lost sentence-final punctuation, using the mark from the source (after every LLM stage, last)
  check     deterministic checks -> report (exit code 1 if there are errors)
  assemble  translated.json -> translated markdown
  selftest  test that planted defects are caught and that segmenting and joining again loses no source character (round-trip)

Python 3.9+, standard library only.  Run: python3 -I tr_tool.py <command> ...
"""
from __future__ import annotations

import argparse
import collections
import glob
import hashlib
import json
import os
import re
import sys
import tempfile

# ---------------------------------------------------------------------------------------------
# Ported rules (do not re-tune)
# ---------------------------------------------------------------------------------------------

# Same rule as tr-agent's sentence splitter (regexes proven in production in an earlier tr-agent version)
HARD_WRAP = re.compile(r"(?<!\n)\n(?!\n)")
DOT = "[[DOT]]"
ORDINAL = re.compile(r"(^|\n)(\s*)(\d+)\.")
LABELLED = re.compile(r"(^|\n)(\s*)(\b(?:Stage|Step|Part|Vol|No|Chapter|Section)\s+\d+)\.", re.I)
BOUNDARY = re.compile(
    # Do not split at the period after an abbreviation. The test position is AFTER the period, so the abbreviation must include
    # the period to match -- the first version left it out and matched nothing (the tests only had examples followed by a digit,
    # like "Fig. 3", so nobody noticed; found when "App. B" was split in a real arXiv paper run, 2026-12-03)
    r"(?<!\bVol\.)(?<!\bNo\.)(?<!\bvs\.)(?<!\bEq\.)(?<!\bFig\.)(?<!\bSt\.)(?<!\bDr\.)(?<!\bMr\.)(?<!\bMs\.)"
    r"(?<!\bApp\.)(?<!\bSec\.)(?<!\bFigs\.)(?<!\bEqs\.)(?<!\bThm\.)"  # paper abbreviations (App. B, Sec. 2.1) -- not in tr-agent
    r"(?<!\be\.g\.)(?<!\bi\.e\.)"  # "e.g. RLM(GPT-5, depth=2)" was split into two units (RLM paper run, 2026-12-09). Abbreviations that do not end a sentence
    r"(?<!\bE\.g\.)(?<!\bI\.e\.)(?<!\bcf\.)(?<!\bCf\.)"  # the same for sentence-initial E.g. / I.e. and for cf. (2026-12-10). etc. and et al. can end a sentence, so they are not here
    r"(?<!\b[A-Z]\.)"  # initials (A. Smith, J. K. Lee) -- not in tr-agent. A sentence end like "Plan B. Next" is not split either
    r"(?<=[.!?])\s+(?=[A-Z가-힣*])"
)

# Same rule as tr-agent's sentence-final punctuation check -- the check and the fix use the same rule
SOURCE_ENDS = re.compile("([.?!])[\"'”’)\\]]*$")
TARGET_CLOSED = re.compile("[.?!:)\\]”’\"']$")

# Same rule as tr-agent's tag-intrusion check -- threshold 0 (0 hits in 6,678 normal pairs)
TAG = re.compile(r"</?[A-Za-z][A-Za-z0-9-]*(?:\s[^<>\n]{0,80})?/?>")

# tr-agent's mask patterns (config `translation.maskPatterns`) -- the same list masks and catches intrusions.
# The leading {{...}} registers placeholder-shaped text already in the source first, so it is not mixed up with ours.
MASK_PATTERNS = [
    r"\{\{[^}\n]{1,40}\}\}",
    r"<\|[^|>\n]{0,24}\|>",
    r"\[[A-Za-z가-힣][A-Za-z0-9가-힣_]{1,12}\]",
    r"</?[A-Za-z][A-Za-z0-9]{1,14}>",
    r"<<[A-Za-z][A-Za-z0-9_ ]{0,14}>>",
    r"-{3,}[^\n]{0,40}-{3,}",
    # Inline math `$...$` (added 2026-12-10, not in tr-agent). Translation answers are JSON, so LaTeX backslashes break (\theta is read as a tab + heta, V21) --
    # so it is hidden from the model. It is math only if there is no space after the opening $ or before the closing $ (`$1.50 - $2.75` is money).
    r"(?<![\\$\w])\$(?=[^\s$])[^$\n]{0,300}?(?<=[^\s\\$])\$(?![\d$])",
]

# tr-agent config `translation.verify` -- measured: max 1.114 over 4,575 pairs whose source ends as a sentence
MIN_SOURCE_LENGTH = 20
MAX_LENGTH_RATIO = 1.5    # above this: strong signal (something added)
MIN_LENGTH_RATIO = 0.15   # below this: weak signal (something dropped) -- Korean translations are naturally shorter (median 0.51 over 6,678 pairs)

# Same rule as tr-agent's line-prefix handling -- line prefixes are not sent to the model; the code re-attaches them
LINE_PREFIX = re.compile(r"^\s*(?:[-*+]|\d+[.)]|>)\s+")


class Lemma:
    """Same rule as tr-agent's lemmatizer -- strips only number inflection from English words. Derivation is left alone
    (encoder/encoding are different terms with different renderings). The same rule is applied to terms and to the text.
    One difference from tr-agent: an uppercase acronym + lowercase s (APIs, GUIs, URIs, AIs) loses the s. The original rule
    kept words ending in is/as singular, so APIs did not match API (Nature paper test, 2026-12-03).
    Another: digits are part of a word. The original rule dropped digits, so GPT-2 became gpt and matched GPT-4 sentences too,
    and 20 questions became question and matched any questions (same test).
    Remaining limit (same as tr-agent): plurals ending in as/ases, such as personas and biases, are not reduced to the base form."""

    IRREGULAR = {
        "matrices": "matrix", "indices": "index", "vertices": "vertex", "appendices": "appendix",
        "analyses": "analysis", "bases": "basis", "hypotheses": "hypothesis", "axes": "axis",
        "criteria": "criterion", "phenomena": "phenomenon", "media": "medium", "spectra": "spectrum",
        "stimuli": "stimulus", "radii": "radius", "corpora": "corpus", "schemata": "schema",
        "children": "child", "men": "man", "women": "woman", "feet": "foot", "mice": "mouse",
    }
    SIBILANT = re.compile(r"(sses|shes|ches|xes|zes)$")
    KEEP_S = re.compile(r"(ss|is|us|as|os)$")
    WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9']*")

    @classmethod
    def of(cls, word: str) -> str:
        if len(word) > 2 and word.endswith("s") and word[:-1].isupper():
            return word[:-1].lower()
        lower = word.lower()
        if lower in cls.IRREGULAR:
            return cls.IRREGULAR[lower]
        if lower.endswith("ies") and len(lower) > 4:
            return lower[:-3] + "y"
        if cls.SIBILANT.search(lower):
            return lower[:-2]
        if lower.endswith("s") and not cls.KEEP_S.search(lower) and len(lower) > 3:
            return lower[:-1]
        return lower

    @classmethod
    def normalize(cls, text: str) -> str:
        return " ".join(cls.of(w) for w in cls.WORD.findall(text))


class TermPattern:
    """Same rule as tr-agent's term pattern -- finds the normalized term in the normalized text at word boundaries."""

    def __init__(self, term: str):
        self.matcher = re.compile(r"(?<![a-z0-9])" + re.escape(Lemma.normalize(term)) + r"(?![a-z0-9])")

    def matches(self, normalized_text: str) -> bool:
        return bool(self.matcher.search(normalized_text))


# ---------------------------------------------------------------------------------------------
# Masking -- used only within one call, undone at merge time
# ---------------------------------------------------------------------------------------------

PLACEHOLDER = re.compile(r"\{\{\s*M(\d+)\s*\}\}")


def compile_masks(patterns):
    return re.compile("|".join(f"(?:{p})" for p in patterns)) if patterns else None


def mask(text: str, masker):
    if masker is None:
        return text, {}
    table = {}

    def repl(m):
        key = "{{M%d}}" % (len(table) + 1)
        table[key] = m.group(0)
        return key

    return masker.sub(repl, text), table


def unmask(text: str, table: dict):
    """The restored text and the list of placeholders that did not come back. Also accepts the form with spaces added by the model ({{ M1 }})."""
    returned = set()

    def repl(m):
        key = "{{M%s}}" % m.group(1)
        if key in table:
            returned.add(key)
            return table[key]
        return m.group(0)

    restored = PLACEHOLDER.sub(repl, text)
    lost = [k for k in table if k not in returned]
    return restored, lost


# ---------------------------------------------------------------------------------------------
# segment -- splits markdown into translation units and blocks not to translate (code, figures, math, HTML)
# ---------------------------------------------------------------------------------------------

FENCE = re.compile(r"^\s*(```|~~~)")
MATH = re.compile(r"^\s*\$\$\s*$")
HEADING = re.compile(r"^(\s{0,3}#{1,6}\s+)(.*?)(\s*)$")
# A span not to translate (left in the source language, like bibliography entries). Wrapped by hand during clean-up. The two marker lines and everything between them are carried over unchanged.
NOTRANSLATE_OPEN, NOTRANSLATE_CLOSE = "<!-- notranslate -->", "<!-- /notranslate -->"
TABLE_LINE = re.compile(r"^\s*\|")
TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$")
IMAGE_LINE = re.compile(r"^\s*!\[[^\]]*\]\([^)]*\)\s*$")
HTML_START = re.compile(r"^\s*(<!--|</?[A-Za-z][A-Za-z0-9-]*(\s|>|/>|$))")
HR = re.compile(r"^\s*([-*_])(\s*\1){2,}\s*$")
ITEM = re.compile(r"^(\s*)([-*+]|\d+[.)])(\s+)")
QUOTE = re.compile(r"^\s*>\s?")
IDENT_CELL = re.compile(r"^(`[^`]*`|[A-Za-z_][A-Za-z0-9_]*_[A-Za-z0-9_]*|[a-z]+[A-Z][A-Za-z0-9]*|[A-Z0-9]{2,6}|[-+]?[\d.,%$/: ]+)$")


def split_sentences(text: str):
    """One paragraph -> (leading whitespace, [sentences], [whitespace between sentences], trailing whitespace). Joining all sentences and whitespace gives the paragraph with its line breaks flowed."""
    flowed = HARD_WRAP.sub(" ", text)
    lead = flowed[: len(flowed) - len(flowed.lstrip())]
    trail = flowed[len(flowed.rstrip()):]
    body = flowed.strip()
    masked = ORDINAL.sub(lambda m: f"{m.group(1)}{m.group(2)}{m.group(3)}{DOT}", body)
    masked = LABELLED.sub(lambda m: f"{m.group(1)}{m.group(2)}{m.group(3)}{DOT}", masked)
    pieces, seps, pos = [], [], 0
    for m in BOUNDARY.finditer(masked):
        # Do not split inside parentheses (only when a closing parenthesis follows) -- not in tr-agent. When two sentences in
        # parentheses become two units, the opening and closing parentheses end up in different translations (Nature paper test, 2026-12-03)
        before = masked[:m.start()]
        depth = before.count("(") - before.count(")")
        if depth > 0 and masked[m.start():].count(")") >= depth:
            continue
        pieces.append(masked[pos:m.start()])
        seps.append(m.group(0))
        pos = m.end()
    pieces.append(masked[pos:])
    return lead, [p.replace(DOT, ".") for p in pieces], seps, trail


def translatable_cell(content: str) -> bool:
    text = content.strip()
    return bool(re.search(r"[A-Za-z]{2,}", text)) and not IDENT_CELL.match(text)


def split_row(line: str):
    """Split a table row at | (\\| is a literal character). Joining the parts with | again gives the original row."""
    parts, cur, i = [], "", 0
    while i < len(line):
        if line[i] == "\\" and i + 1 < len(line):
            cur += line[i:i + 2]
            i += 2
            continue
        if line[i] == "|":
            parts.append(cur)
            cur = ""
        else:
            cur += line[i]
        i += 1
    parts.append(cur)
    return parts


class Segmenter:
    def __init__(self, patterns):
        self.masker = compile_masks(patterns)
        self.units, self.order, self.assets, self.skeleton = {}, [], {}, []

    def unit(self, kind: str, text: str) -> str:
        uid = "u%05d" % (len(self.order) + 1)
        masked, table = mask(text, self.masker)
        self.units[uid] = {"kind": kind, "en": masked, "masks": table, "ko": None}
        self.order.append(uid)
        return uid

    def asset(self, kind: str, lines) -> None:
        aid = "a%04d" % (len(self.assets) + 1)
        self.assets[aid] = {"kind": kind, "body": "\n".join(lines)}
        self.skeleton.append({"t": "asset", "id": aid})

    def para(self, text: str, prefix: str = "", kind: str = "sent", group: str = "") -> None:
        lead, sentences, seps, trail = split_sentences(text)
        ids = [self.unit(kind, s) for s in sentences if s != ""]
        if not ids:
            self.skeleton.append({"t": "raw", "text": prefix + text})
            return
        self.skeleton.append({"t": "para", "prefix": prefix, "lead": lead, "ids": ids,
                              "seps": seps, "trail": trail, "group": group})

    def run(self, text: str) -> dict:
        lines = text.split("\n")
        i, n = 0, len(lines)
        while i < n:
            line = lines[i]
            if line.strip() == "":
                self.skeleton.append({"t": "raw", "text": line})
                i += 1
            elif FENCE.match(line):
                fence = FENCE.match(line).group(1)
                j = i + 1
                while j < n and not lines[j].strip().startswith(fence):
                    j += 1
                self.asset("code", lines[i:j + 1])
                i = j + 1
            elif MATH.match(line):
                j = i + 1
                while j < n and not MATH.match(lines[j]):
                    j += 1
                self.asset("math", lines[i:j + 1])
                i = j + 1
            elif line.strip() == NOTRANSLATE_OPEN:
                j = i + 1
                while j < n and lines[j].strip() != NOTRANSLATE_CLOSE:
                    j += 1
                if j == n:
                    raise ValueError(f"line {i + 1}: {NOTRANSLATE_OPEN} has no closing {NOTRANSLATE_CLOSE}")
                self.asset("keep", lines[i:j + 1])
                i = j + 1
            elif HTML_START.match(line) and not INLINE_TAG_START.match(line):
                j = i
                if line.strip().startswith("<!--"):
                    while j < n and "-->" not in lines[j]:
                        j += 1
                    j += 1
                else:
                    while j < n and lines[j].strip() != "":
                        j += 1
                self.asset("html", lines[i:j])
                i = j
            elif IMAGE_LINE.match(line):
                self.asset("image", [line])
                i += 1
            elif HR.match(line):
                self.skeleton.append({"t": "raw", "text": line})
                i += 1
            elif HEADING.match(line):
                m = HEADING.match(line)
                uid = self.unit("heading", m.group(2))
                self.skeleton.append({"t": "line", "prefix": m.group(1), "id": uid, "suffix": m.group(3)})
                i += 1
            elif TABLE_LINE.match(line):
                while i < n and TABLE_LINE.match(lines[i]):
                    row = lines[i]
                    if TABLE_SEP.match(row):
                        self.skeleton.append({"t": "raw", "text": row})
                    else:
                        cells = []
                        for part in split_row(row):
                            if translatable_cell(part):
                                core = part.strip()
                                lead = part[: len(part) - len(part.lstrip())]
                                trail = part[len(part.rstrip()):]
                                cells.append({"lead": lead, "id": self.unit("cell", core), "trail": trail})
                            else:
                                cells.append(part)
                        self.skeleton.append({"t": "row", "cells": cells})
                    i += 1
            elif QUOTE.match(line):
                j, body = i, []
                while j < n and QUOTE.match(lines[j]):
                    body.append(QUOTE.sub("", lines[j], count=1))
                    j += 1
                self.para("\n".join(body), prefix="> ", kind="quote")
                i = j
            elif ITEM.match(line):
                m = ITEM.match(line)
                prefix = m.group(0)
                body, j = [line[len(prefix):]], i + 1
                while j < n and lines[j].strip() != "" and not self.block_start(lines[j]):
                    body.append(lines[j].strip())
                    j += 1
                # List items are not split into sentences (same as tr-agent -- one item is one unit)
                uid = self.unit("item", HARD_WRAP.sub(" ", "\n".join(body)))
                self.skeleton.append({"t": "line", "prefix": prefix, "id": uid, "suffix": ""})
                i = j
            else:
                body, j = [line], i + 1
                while j < n and lines[j].strip() != "" and not self.block_start(lines[j]):
                    body.append(lines[j])
                    j += 1
                self.para("\n".join(body))
                i = j
        return {"version": 1, "style_guide": STYLE_GUIDE, "mask_patterns": [p for p in MASK_PATTERNS] if self.masker else [],
                "skeleton": self.skeleton, "order": self.order, "units": self.units, "assets": self.assets}

    @staticmethod
    def block_start(line: str) -> bool:
        return bool(FENCE.match(line) or MATH.match(line) or HEADING.match(line) or TABLE_LINE.match(line)
                    or IMAGE_LINE.match(line) or HR.match(line) or ITEM.match(line) or QUOTE.match(line)
                    or HTML_START.match(line))


# ---------------------------------------------------------------------------------------------
# Assembly -- joins everything back following the skeleton
# ---------------------------------------------------------------------------------------------

def unit_text(unit: dict, use_source: bool = False):
    """(text, whether there was a translation). Without a translation, returns the source text and False."""
    if not use_source and unit["ko"] is not None:
        return unit["ko"], True
    source, _ = unmask(unit["en"], unit["masks"])
    return source, use_source


def assemble(doc: dict, use_source: bool = False):
    out, missing = [], []

    def text_of(uid):
        text, ok = unit_text(doc["units"][uid], use_source)
        if not ok and not use_source:
            missing.append(uid)
        return text

    for e in doc["skeleton"]:
        t = e["t"]
        if t == "raw":
            out.append(e["text"])
        elif t == "asset":
            out.append(doc["assets"][e["id"]]["body"])
        elif t == "line":
            out.append(e["prefix"] + text_of(e["id"]) + e["suffix"])
        elif t == "para":
            parts = [e["lead"]]
            for k, uid in enumerate(e["ids"]):
                parts.append(text_of(uid))
                if k < len(e["seps"]):
                    parts.append(e["seps"][k] if use_source else " ")
            parts.append(e["trail"])
            out.append(e["prefix"] + "".join(parts))
        elif t == "row":
            cells = []
            for c in e["cells"]:
                cells.append(c if isinstance(c, str) else c["lead"] + text_of(c["id"]) + c["trail"])
            out.append("|".join(cells))
    return "\n".join(out), missing


# ---------------------------------------------------------------------------------------------
# Batches
# ---------------------------------------------------------------------------------------------

def groups(doc: dict):
    """Groups that must be sent together to keep their context -- one paragraph, one list item, one table row."""
    for e in doc["skeleton"]:
        if e["t"] == "para":
            yield list(e["ids"])
        elif e["t"] == "line":
            yield [e["id"]]
        elif e["t"] == "row":
            ids = [c["id"] for c in e["cells"] if not isinstance(c, str)]
            if ids:
                yield ids


def glossary_for(glossary: dict, text: str, patterns: dict) -> dict:
    normalized = Lemma.normalize(text)
    return {term: ko for term, ko in glossary.items() if patterns[term].matches(normalized)}


# Style guide -- an English rendering of tr-agent's `styleGuide` setting. Override it with segment --style-guide; it is stored
# in units.json and goes into the translation and review templates as the same sentence (when it was written separately in the
# two places, reviewer translations once came back in polite style (`합니다`체) -- E23).
STYLE_GUIDE = "Technical document style. Concise and clear. Plain declarative form (`-다`), no honorifics."


def render(template, fields):
    """Fill the {name} slots of a prompt template. Other braces in the template, such as {{...}}, are left alone."""
    for key, value in fields.items():
        template = template.replace("{" + key + "}", value)
    return template


def write_batch(out_dir, name, doc, ids, glossary, patterns, template):
    payload = {"batch": name, "input": {u: doc["units"][u]["en"] for u in ids}}
    if glossary:
        text = " ".join(unmask(doc["units"][u]["en"], doc["units"][u]["masks"])[0] for u in ids)
        payload["glossary"] = glossary_for(glossary, text, patterns)
    feedback = {u: doc["units"][u]["feedback"] for u in ids if doc["units"][u].get("feedback")}
    if feedback:
        payload["feedback"] = feedback
    save(os.path.join(out_dir, name + ".in.json"), payload)
    if template is not None:
        prompt = render(template, {
            "input_json": json.dumps(payload["input"], ensure_ascii=False, indent=2),
            "style_json": json.dumps(doc["style_guide"], ensure_ascii=False),
            "glossary": json.dumps(payload.get("glossary", {}), ensure_ascii=False),
            # A reject applies to a whole batch, so every unit carries the same feedback -- the prompt carries each distinct feedback once
            "feedback": json.dumps(list(dict.fromkeys(feedback.values())), ensure_ascii=False)})
        with open(os.path.join(out_dir, name + ".prompt.txt"), "w", encoding="utf-8") as f:
            f.write(prompt)
    return payload


def make_batches(doc, budget, ids=None, size_of=None):
    """Batch without breaking a paragraph, list item or table row. Only a group that exceeds the budget by itself is split into units."""
    keep = set(doc["order"]) if ids is None else set(ids)
    if size_of is None:
        size_of = lambda u: len(doc["units"][u]["en"])
    batches, cur, size = [], [], 0
    for g in groups(doc):
        g = [u for u in g if u in keep]
        if not g:
            continue
        gsize = sum(size_of(u) for u in g)
        if gsize > budget:
            for u in g:
                if cur and size + size_of(u) > budget:
                    batches.append(cur)
                    cur, size = [], 0
                cur.append(u)
                size += size_of(u)
            continue
        if cur and size + gsize > budget:
            batches.append(cur)
            cur, size = [], 0
        cur.extend(g)
        size += gsize
    if cur:
        batches.append(cur)
    return batches


def next_round(out_dir) -> int:
    """The round number for batch names. The first round is b0001..., a round asking again for missing units is g02_0001..., reviewer translation is g02_x0001..."""
    rounds = [int(os.path.basename(p)[1:3]) for p in glob.glob(os.path.join(out_dir, "g[0-9][0-9]_*.in.json"))]
    return max(rounds, default=1) + 1


# ---------------------------------------------------------------------------------------------
# Merging
# ---------------------------------------------------------------------------------------------

ALLOW_UNSIGNED = False   # turned on only inside selftest (tests that write answer files directly to imitate model output). Cannot be turned on from the command line
UNSIGNED = []            # answers not used because they carry no provenance stamp (batch names)


def file_sha256(path) -> str:
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def signed(out_path) -> bool:
    """Check that the answer file X.out.json was written by the model-calling tool. The calling tool leaves X.out.meta.json next to the answer
    ({prompt_sha256, out_sha256, model, ...}). If the stamp is missing, or the hash of the prompt asked (X.prompt.txt) or of the answer differs, the answer is not used.
    This catches files in which the session model read the prompt and made up the answer itself, and answers edited after they were received (2026-12-08: gemma-4-31b broke
    the written rule "stop if there is no calling tool" two times out of two, translated directly and reported "done" -- words alone did not stop it)."""
    if ALLOW_UNSIGNED:
        return True
    base = out_path[:-len(".out.json")]
    try:
        meta = load(base + ".out.meta.json")
        ok = (isinstance(meta, dict) and meta.get("prompt_sha256") == file_sha256(base + ".prompt.txt")
              and meta.get("out_sha256") == file_sha256(out_path))
    except (OSError, ValueError):
        ok = False
    if not ok and os.path.basename(base) not in UNSIGNED:
        UNSIGNED.append(os.path.basename(base))
    return ok


def parse_model_json(raw: str):
    """Extract one JSON object from model output (even inside a ```json fence or with text before or after it). None if there is none."""
    text = raw.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.S)
    if fence:
        text = fence.group(1)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    body = text[start:end + 1]
    try:
        value = json.loads(body)
    except json.JSONDecodeError:
        # When the model copies a markdown escape from the source such as `trec\_coarse` into its answer, it is an invalid escape in JSON.
        # Keep that backslash literally and read once more (the answer file is not modified). In arXiv 2512.24601 run-002 (2026-12-08)
        # one batch became unparsable because of this, and the session model edited 33 answer files trying to fix it.
        try:
            value = json.loads(re.sub(r'\\(?!["\\/bfnrt]|u[0-9a-fA-F]{4})', r'\\\\', body))
        except json.JSONDecodeError:
            # "Prose (containing {...}) + JSON at the end": reading from the first { fails. Find an object that parses, searching from the end
            # (in the 315-page book run, one term answer and one review answer had this shape, 2026-12-09).
            value = None
            decoder = json.JSONDecoder()
            for m in reversed(list(re.finditer(r"\{", text))):
                try:
                    candidate, end = decoder.raw_decode(text[m.start():])
                except json.JSONDecodeError:
                    continue
                if isinstance(candidate, dict) and not text[m.start() + end:].strip().strip("`").strip():
                    value = candidate
                    break
            if value is None:
                return None
    return value if isinstance(value, dict) else None


def stale_ids(doc, asked_input):
    """Ids whose current source differs from the source the batch asked about. After source.md is edited and segmented again,
    an id can point to a different sentence, and filling in an old batch's answer by id alone puts the translation on the wrong
    sentence (found in a review after the Nature paper run, 2026-12-03)."""
    return [u for u, v in asked_input.items()
            if u not in doc["units"] or doc["units"][u]["en"] != (v["en"] if isinstance(v, dict) else v)]


def stale_review_ids(doc, asked_input):
    """For a review batch, the reviewed translation must also match the current one, not only the source. A verdict that approved
    a different translation is not applied to the current one (this happens when an old review/ is copied into a run directory
    filled by carry)."""
    return stale_ids(doc, asked_input) + [
        u for u, v in asked_input.items()
        if u in doc["units"] and doc["units"][u]["en"] == v["en"]
        and (doc["units"][u]["ko"] is None or remask(doc["units"][u]) != v["ko"])]


def latest_batches(results_dir, doc):
    """For each unit, the batch that asked about it last. Names sort in round order, so the later one wins.
    A batch that asked about a source different from the current one does not count for that unit (stale)."""
    latest, asked, stale = {}, {}, {}
    for path in sorted(glob.glob(os.path.join(results_dir, "*.in.json"))):
        name = os.path.basename(path)[:-8]
        asked[name] = load(path)["input"]
        bad = set(stale_ids(doc, asked[name]))
        if bad:
            stale[name] = sorted(bad)
        for uid in asked[name]:
            if uid not in bad:
                latest[uid] = name
    return latest, asked, stale


def merge(doc, results_dir):
    """Fill in batch outputs. Each unit takes only the answer of the batch that asked about it last; filled units are not
    overwritten, and a unit is not filled again from a batch that already filled it. So repeated runs give the same result,
    an earlier round's answer does not undo a sentence corrected in review, and an old answer does not refill a unit emptied
    by a reject (it is filled only once a batch of a new round exists)."""
    report = {"files": 0, "unparsable": [], "stray": [], "not_string": [], "lost_placeholders": [],
              "filled": 0, "empty": [], "new": 0}
    latest, asked, stale = latest_batches(results_dir, doc)
    report["stale"] = [{"batch": b, "ids": len(u)} for b, u in stale.items()]
    for path in sorted(glob.glob(os.path.join(results_dir, "*.out.json"))):
        name = os.path.basename(path)[:-9]
        if not signed(path):
            continue
        report["files"] += 1
        with open(path, encoding="utf-8") as f:
            data = parse_model_json(f.read())
        if data is None:
            report["unparsable"].append(name)
            continue
        for key, value in data.items():
            if key not in asked.get(name, set()):
                report["stray"].append({"batch": name, "key": key, "value": str(value)[:80]})
            elif not isinstance(value, str):
                report["not_string"].append({"batch": name, "key": key})
            elif latest.get(key) == name and doc["units"][key]["ko"] is None \
                    and doc["units"][key].get("filled_by") != name:
                fill_unit(doc["units"][key], key, value, name, report)
    report["filled"] = sum(1 for u in doc["order"] if doc["units"][u]["ko"] is not None)
    report["missing"] = [u for u in doc["order"] if doc["units"][u]["ko"] is None]
    return report


def carry(old, doc):
    """Move the translations of an old translated.json onto a new units.json. Editing source.md and segmenting again shifts
    ids, so units are matched by source text (unmasked), not by id. Units whose source changed or that are new stay empty and
    go to the next round; merge filters out the old batches' answers as stale. filled_by is set to "carry" so that an emptied
    unit can be filled again by a batch of any name.
    If a change in the segmentation rules merged several old units into one new unit (initials, parentheses), the old
    translations are joined with a space and moved -- translating the merged unit again, without its surrounding context,
    made it disagree with the neighbouring sentences (Nature paper run-002: a quoted word got a different rendering from the
    one used in the rest of the document)."""
    text = {u: unmask(old["units"][u]["en"], old["units"][u]["masks"])[0] for u in old["order"]}
    by_text = {}
    for u in old["order"]:
        if old["units"][u]["ko"] is not None:
            by_text.setdefault(text[u], u)
    used, fresh, joined = set(), [], []
    for u in doc["order"]:
        unit = doc["units"][u]
        want = unmask(unit["en"], unit["masks"])[0]
        sources = [by_text[want]] if want in by_text else joined_run(old, text, want)
        if not sources:
            fresh.append(u)
            continue
        if len(sources) > 1:
            joined.append(u)
        unit["ko"] = " ".join(old["units"][x]["ko"] for x in sources)
        unit["author"] = "reviewer" if any(old["units"][x].get("author") == "reviewer" for x in sources) else "translator"
        unit["reviewed"] = all(old["units"][x].get("reviewed", False) for x in sources)
        unit["filled_by"] = "carry"
        unit["carried_from"] = sources[0] if len(sources) == 1 else sources
        used.update(sources)
    unused = [u for u in old["order"] if u not in used and old["units"][u]["ko"] is not None]
    return {"carried": len(doc["order"]) - len(fresh), "joined": joined, "fresh": fresh, "unused": unused}


def joined_run(old, text, want):
    """A run of two or more consecutive units in the old order whose sources, joined with single spaces, equal want. [] if none."""
    order = old["order"]
    for i, start in enumerate(order):
        if not want.startswith(text[start]) or old["units"][start]["ko"] is None:
            continue
        acc, run = text[start], [start]
        for nxt in order[i + 1:]:
            if len(acc) >= len(want) or old["units"][nxt]["ko"] is None:
                break
            acc = acc + " " + text[nxt]
            if not want.startswith(acc):
                break
            run.append(nxt)
        if acc == want and len(run) > 1:
            return run
    return []


def fill_unit(unit, key, value, batch, report):
    restored, lost = unmask(value, unit["masks"])
    if lost:
        report["lost_placeholders"].append({"id": key, "lost": [unit["masks"][k] for k in lost]})
    if restored.strip() == "":
        report["empty"].append(key)
        return
    unit["ko"] = restored
    unit["filled_by"] = batch
    rescue = "_x" in batch
    unit["author"] = "reviewer" if rescue else "translator"
    unit["reviewed"] = rescue  # a reviewer translation is not reviewed again; a new translation goes through review again
    report["new"] += 1


# ---------------------------------------------------------------------------------------------
# Review -- pairs source and translation side by side and applies the result (approve / patch / reject)
# ---------------------------------------------------------------------------------------------

MAX_REJECT = 2        # tr-agent's standard setting (`maxReject`). The second reject hands the unit to reviewer translation
NO_REJECT_SCORE = 4   # tr-agent iss025 design (not yet applied there): no reject at score 4 or above
REJECTING = ("REJECT", "FEEDBACK")  # FEEDBACK is how tr-agent's review prompt marks a reject
ACCEPTING = ("APPROVED", "PATCH")


def remask(unit) -> str:
    """Mask the translation again with the same placeholders as the source before sending it to review."""
    text = unit["ko"]
    for key, original in unit["masks"].items():
        text = text.replace(original, key)
    return text


def write_review_batches(doc, out_dir, budget, glossary, patterns, template):
    todo = [u for u in doc["order"] if doc["units"][u]["ko"] is not None and not doc["units"][u].get("reviewed")]
    size_of = lambda u: len(doc["units"][u]["en"]) + len(doc["units"][u]["ko"])
    plan = make_batches(doc, budget, ids=todo, size_of=size_of)
    start = len(glob.glob(os.path.join(out_dir, "r*.in.json")))
    for k, ids in enumerate(plan):
        name = "r%04d" % (start + k + 1)
        payload = {"batch": name, "input": {u: {"en": doc["units"][u]["en"], "ko": remask(doc["units"][u])} for u in ids}}
        for u in ids:       # tell the reviewer what the code checks caught (review-flags)
            if doc["units"][u].get("flags"):
                payload["input"][u]["flags"] = doc["units"][u]["flags"]
        if glossary:
            text = " ".join(unmask(doc["units"][u]["en"], doc["units"][u]["masks"])[0] for u in ids)
            payload["glossary"] = glossary_for(glossary, text, patterns)
        save(os.path.join(out_dir, name + ".in.json"), payload)
        if template is not None:
            prompt = render(template, {
                "trans_json": json.dumps(payload["input"], ensure_ascii=False, indent=2),
                "style": doc["style_guide"],
                "glossary": json.dumps(payload.get("glossary", {}), ensure_ascii=False)})
            with open(os.path.join(out_dir, name + ".prompt.txt"), "w", encoding="utf-8") as f:
                f.write(prompt)
    return plan


def apply_review(doc, review_dir):
    """Apply review outputs {decision, score, cause, feedback, patches}. Applied batches are recorded so they are not applied twice."""
    rep = {"approved": 0, "patched": [], "rejected": [], "rescue": [], "source": [], "kept": [], "unparsable": [],
           "unknown": [], "stray": [], "stale": []}
    applied = set(doc.setdefault("applied_reviews", []))
    for path in sorted(glob.glob(os.path.join(review_dir, "r*.out.json"))):
        name = os.path.basename(path)[:-9]
        # Remembering by name alone silently skips r0001 from another folder as "already applied" (twice in the chapter 4 test, 2026-12-09).
        # The key includes a hash of what was asked. An old record holding only the name is not a key -- if read again, the old verdict is caught as stale.
        key = name + ":" + file_sha256(os.path.join(review_dir, name + ".in.json"))[:12]
        if key in applied:
            continue
        if not signed(path):
            continue  # stays unreviewed
        asked_input = load(os.path.join(review_dir, name + ".in.json"))["input"]
        if stale_review_ids(doc, asked_input):
            rep["stale"].append(name)  # a batch that reviewed a source or translation different from the current one -- an old review from before re-segmenting or carry
            continue
        ids = list(asked_input)
        with open(path, encoding="utf-8") as f:
            verdict = parse_model_json(f.read())
        if verdict is None:
            rep["unparsable"].append(name)  # stays unreviewed -- the next review-batches batches it again
            continue
        if str(verdict.get("decision", "")).upper() not in ACCEPTING + REJECTING:
            rep["unknown"].append(name)  # an unreadable verdict does not count as approval (tr-agent iss002: approval by default)
            continue
        apply_verdict(doc, name, ids, verdict, rep)
        doc["applied_reviews"].append(key)
        applied.add(key)
    return rep


def apply_verdict(doc, name, ids, verdict, rep):
    decision = str(verdict.get("decision", "")).upper()
    score = verdict.get("score")
    if verdict.get("cause") == "source":
        rep["source"].append(name)
    if decision in REJECTING and isinstance(score, (int, float)) and score >= NO_REJECT_SCORE:
        rep["kept"].append({"batch": name, "score": score, "feedback": str(verdict.get("feedback", ""))[:120]})
        decision = "APPROVED"
    patches = verdict.get("patches") if isinstance(verdict.get("patches"), dict) else {}
    if decision in REJECTING:
        for uid in ids:
            reject_unit(doc["units"][uid], uid, str(verdict.get("feedback", "")), rep)
        return
    for key, value in patches.items():
        if key not in ids or not isinstance(value, str):
            rep["stray"].append({"batch": name, "key": key})
            continue
        restored, _ = unmask(value, doc["units"][key]["masks"])
        if restored.strip():
            doc["units"][key].setdefault("history", []).append({"ko": doc["units"][key]["ko"], "by": "patch"})
            doc["units"][key]["ko"] = restored
            rep["patched"].append(key)
    for uid in ids:
        doc["units"][uid]["reviewed"] = True
        doc["units"][uid].pop("flags", None)
    rep["approved"] += 1


def reject_unit(unit, uid, feedback, rep):
    unit.setdefault("history", []).append({"ko": unit["ko"], "by": "rejected", "feedback": feedback[:300]})
    unit["rejects"] = unit.get("rejects", 0) + 1
    unit["feedback"] = feedback[:300]
    unit["ko"] = None
    unit["reviewed"] = False
    if unit["rejects"] >= MAX_REJECT:
        unit["rescue"] = True
        rep["rescue"].append(uid)
    else:
        rep["rejected"].append(uid)


# ---------------------------------------------------------------------------------------------
# Checks -- count only, do not interpret (a check that interprets is not a defense -- tr-agent ISS-046)
# ---------------------------------------------------------------------------------------------

INLINE_CODE = re.compile(r"`[^`\n]+`")
URL = re.compile(r"https?://[^\s)>\]]+|\]\(([^)\s]+)\)")
NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
HANGUL = re.compile(r"[가-힣]")
LATIN_WORDS = re.compile(r"[A-Za-z]{2,}")
UNIT_ID = re.compile(r"\bu\d{5}\b")
# Polite style (`합니다`체) = a syllable with the final consonant ㅂ + 니다/니까 (합니다, 입니다, 습니다, 됩니까). Looking only
# at `니다` counts `아니다` ("is not", plain style) as polite (all 4 hits in the Nature paper test were that, 2026-12-03).
B_FINAL = "".join(chr(c) for c in range(0xAC00, 0xD7A4) if (c - 0xAC00) % 28 == 17)
FORMAL_END = re.compile("(?:[" + B_FINAL + "](?:니다|니까)|세요|십시오)[.?!]?[\"'”’)]*$")
PLAIN_END = re.compile("다[.?!]?[\"'”’)]*$")


PROSE_WORD = re.compile(r"^[A-Za-z]+[,.;:!?]?$")
# Citations: "Name et al., year" is counted anywhere; "Name, year" and "Name and Name, year" only inside parentheses (so "In March, 2020" is not counted as a citation).
CITE_ETAL = re.compile(r"([A-Z][\w'’\-]+) et al\.?,? ?[\[(]?((?:19|20)\d{2}[a-z]?)")
CITE_GROUP = re.compile(r"[\[(]([^\[\]()]*(?:19|20)\d{2}[a-z]?[^\[\]()]*)[\])]")
CITE_IN_GROUP = re.compile(r"([A-Z][\w'’\-]+)(?: (?:and|&) [A-Z][\w'’\-]+)?,? ((?:19|20)\d{2}[a-z]?)")
RESIDUE_WORD = re.compile(r"(?<![A-Za-z0-9_./\-])[a-z]{4,}(?![A-Za-z0-9_./(\-])")
RESIDUE_MIN = 3   # counted when three or more lowercase English words from the source remain in one unit (144 of 551 units in the flash-next skill run, 2026-12-09)


def citations(text):
    found = [(m.group(1), m.group(2)) for m in CITE_ETAL.finditer(text)]
    for g in CITE_GROUP.finditer(text):
        found += [(m.group(1), m.group(2)) for m in CITE_IN_GROUP.finditer(g.group(1))]
    return list(dict.fromkeys(found))


def english_residue(source, target, kept=frozenset()):
    """Lowercase English words from the source left as they are in the translation. Code, URLs, math, and words the glossary keeps in the original are excluded."""
    plain = re.sub(r"`[^`\n]*`|\$[^$\n]+\$|https?://\S+|\[[^\]]*\]\([^)]*\)", " ", target)
    src_words = set(re.findall(r"[a-z]{4,}", source.lower()))
    return [w for w in dict.fromkeys(RESIDUE_WORD.findall(plain)) if w in src_words and w not in kept]


def prose_like(text: str) -> bool:
    """Is this prose rather than a line of code or identifiers -- at least four word-shaped tokens, making up 60% or more.
    A code line left as in the source is normal (of 6,640 tr-agent translation pairs, the 86 identical to the source were
    mostly code and identifiers)."""
    tokens = text.split()
    words = [w for w in tokens if PROSE_WORD.match(w)]
    return len(words) >= 4 and len(words) >= 0.6 * len(tokens)


def ends_sentence(source: str) -> str:
    m = SOURCE_ENDS.search(source.strip())
    return m.group(1) if m else ""


# It is math only if there is no space after the opening $ or before the closing $, and the closing $ is not followed by a digit (pandoc's rule). Otherwise money like `$1.50 - $2.75` matches
INLINE_MATH = re.compile(r"(?<![\\$\w])\$(?=[^\s$])[^$\n]{0,300}?(?<=[^\s\\$])\$(?![\d$])")


def check_pair(source: str, target: str, control) -> list:
    """One source-translation pair. [(level, check, description)]. Levels: error > suspect > watch."""
    found = []
    src, tgt = source.strip(), target.strip()
    if tgt == "":
        return [("error", "empty", "translation is empty")]
    if tgt == src and prose_like(src):
        found.append(("error", "untranslated", "prose, but the translation is identical to the source"))
    elif not HANGUL.search(tgt) and len(LATIN_WORDS.findall(src)) >= 4:
        found.append(("watch", "no-hangul", "no Hangul at all"))
    mark = ends_sentence(src)
    if len(src) >= MIN_SOURCE_LENGTH and mark:
        ratio = len(tgt) / len(src)
        if ratio > MAX_LENGTH_RATIO:
            found.append(("suspect", "length-ratio-high", f"{ratio:.2f}x the source -- content not in the source may have been added"))
        elif ratio < MIN_LENGTH_RATIO:
            found.append(("watch", "length-ratio-low", f"{ratio:.2f}x the source -- part may be missing"))
    if mark and not TARGET_CLOSED.search(tgt):
        found.append(("error", "punct-lost", f"lost the source's sentence-final punctuation '{mark}' (fixpunct re-attaches it)"))
    src_tags = {t.lower() for t in (m.group(0) for m in TAG.finditer(src))}
    new_tags = [m.group(0) for m in TAG.finditer(tgt) if m.group(0).lower() not in src_tags]
    if new_tags:
        found.append(("error", "tag-intrusion", "tag not in the source: " + " ".join(new_tags[:3])))
    if control is not None:
        src_hits = set(m.group(0) for m in control.finditer(src))
        new_hits = [m.group(0) for m in control.finditer(tgt) if m.group(0) not in src_hits]
        if new_hits:
            found.append(("error", "control-intrusion", "control notation not in the source: " + " ".join(new_hits[:3])))
    if PLACEHOLDER.search(tgt):
        found.append(("error", "placeholder-left", "a placeholder was left unrestored"))
    leaked = [i for i in UNIT_ID.findall(tgt) if i not in src]
    if leaked:
        found.append(("error", "id-leak", "the translation contains a unit id (suspected pair misalignment): " + " ".join(leaked[:3])))
    lost_code = [c for c in INLINE_CODE.findall(src) if c not in tgt and c[1:-1] not in tgt]
    if lost_code:
        found.append(("watch", "inline-code", "inline code from the source is missing: " + " ".join(lost_code[:3])))
    lost_math = [m for m in INLINE_MATH.findall(src) if m not in tgt]
    if lost_math:   # inline math must be carried over character for character. If the model changes a backslash or a brace, the formula breaks
        found.append(("suspect", "inline-math", "inline math from the source is not there unchanged: " + " ".join(lost_math[:2])))
    urls = [(m.group(1) or m.group(0)).rstrip(".,;:") for m in URL.finditer(src)]  # a sentence-final period is not part of the URL
    lost_url = [u for u in urls if u not in tgt]
    if lost_url:
        found.append(("watch", "url", "URL from the source is missing: " + " ".join(lost_url[:2])))
    lost_cite = [f"{name} {year}" for name, year in citations(src) if year not in tgt or name not in tgt]
    if lost_cite:
        found.append(("suspect", "citation", "citation from the source is missing: " + ", ".join(lost_cite[:3])))
    lost_num = [x for x in NUMBER.findall(src) if x not in tgt]
    if lost_num:
        found.append(("watch", "number", "number from the source is missing (unmeasured check): " + " ".join(lost_num[:3])))
    return found


def run_checks(doc, glossary=None, style="da"):
    control = compile_masks(doc.get("mask_patterns", MASK_PATTERNS))
    rows, counts = [], {}
    formal, plain, sentence_units = [], 0, 0
    kept_latin = frozenset(w for ko in (glossary or {}).values() if isinstance(ko, str) for w in re.findall(r"[a-z]{4,}", ko.lower()))
    for uid in doc["order"]:
        unit = doc["units"][uid]
        source, _ = unmask(unit["en"], unit["masks"])
        if unit["ko"] is None:
            rows.append((uid, "error", "missing", "no translation"))
            continue
        for level, name, note in check_pair(source, unit["ko"], control):
            rows.append((uid, level, name, note))
        if HANGUL.search(unit["ko"]):
            left = english_residue(source, unit["ko"], kept_latin)
            if len(left) >= RESIDUE_MIN:
                rows.append((uid, "suspect", "english-residue", "English words from the source were left untranslated: " + " ".join(left[:6])))
        if unit["kind"] in ("sent", "quote", "item") and ends_sentence(source):
            sentence_units += 1
            if FORMAL_END.search(unit["ko"].strip()):
                formal.append(uid)
            elif PLAIN_END.search(unit["ko"].strip()):
                plain += 1
    for _, level, name, _ in rows:
        counts[(level, name)] = counts.get((level, name), 0) + 1
    gloss = None
    if glossary:
        patterns = {t: TermPattern(t) for t in glossary}
        hit, miss = 0, []
        for uid in doc["order"]:
            unit = doc["units"][uid]
            if unit["ko"] is None:
                continue
            normalized = Lemma.normalize(INLINE_MATH.sub(" ", unmask(unit["en"], unit["masks"])[0]))   # characters inside math are not terms
            for term, ko in glossary.items():
                if ko and patterns[term].matches(normalized):
                    if ko in unit["ko"]:
                        hit += 1
                    else:
                        miss.append((uid, term, ko))
        gloss = {"hit": hit, "miss": miss}
    total = len(doc["order"])
    filled = sum(1 for u in doc["order"] if doc["units"][u]["ko"] is not None)
    style_rows = {"formal": formal, "plain": plain, "sentences": sentence_units, "target": style}
    return {"total": total, "filled": filled, "rows": rows, "counts": counts, "glossary": gloss, "style": style_rows}


def print_report(result, out=sys.stdout, limit=30):
    total, filled = result["total"], result["filled"]
    pct = 100.0 * filled / total if total else 0.0
    out.write(f"units {total} -- translated {filled} ({pct:.1f}%)\n")
    for level in ("error", "suspect", "watch"):
        names = sorted((n, c) for (lv, n), c in result["counts"].items() if lv == level)
        if names:
            out.write(f"  {level:8s} " + "  ".join(f"{n} {c}" for n, c in names) + "\n")
    st = result["style"]
    if st["target"] == "da" and st["formal"]:
        out.write(f"  style    sentences ending in polite style {len(st['formal'])} / units ending as a sentence {st['sentences']}"
                  f" (target: plain -다 style; counts surface endings only)\n")
    g = result["glossary"]
    if g is not None:
        seen = g["hit"] + len(g["miss"])
        rate = 100.0 * g["hit"] / seen if seen else 100.0
        out.write(f"  glossary followed {g['hit']}/{seen} ({rate:.1f}%)\n")
    # Show only a few per kind, so that hundreds of missing units do not push out the other kinds,
    # and a large document does not flood the console (and the session context). Everything is in --json.
    shown, per_kind, hidden = {}, max(1, limit // 6), 0
    for uid, level, name, note in result["rows"]:
        if level == "watch":
            continue
        if shown.get(name, 0) >= per_kind:
            hidden += 1
            continue
        out.write(f"  {uid} {level} {name}: {note}\n")
        shown[name] = shown.get(name, 0) + 1
    if hidden:
        out.write(f"  ... {hidden} more (all of them with --json)\n")


# ---------------------------------------------------------------------------------------------
# kwic -- input for the glossary prompt
# ---------------------------------------------------------------------------------------------

def kwic(doc, terms, per_term=3, window=110):
    sentences = []
    for uid in doc["order"]:
        unit = doc["units"][uid]
        text, _ = unmask(unit["en"], unit["masks"])
        sentences.append((uid, text, Lemma.normalize(text)))
    found, absent = {}, []
    for term in terms:
        pattern = TermPattern(term)
        stem = Lemma.of(term.split()[0])[:5].lower() if term.split() else term.lower()
        contexts, count = [], 0
        for uid, text, normalized in sentences:
            if not pattern.matches(normalized):
                continue
            count += 1
            if len(contexts) < per_term:
                at = text.lower().find(stem)
                at = max(0, at)
                lo, hi = max(0, at - window), min(len(text), at + window)
                contexts.append({"id": uid, "text": text[lo:hi]})
        if count == 0:
            absent.append(term)
        else:
            found[term] = {"count": count, "contexts": contexts}
    return found, absent


# ---------------------------------------------------------------------------------------------
# Glossary -- asks about usage examples 25 terms at a time ({term: {ko, polysemy}}) and collects the answers into {term: rendering}
# ---------------------------------------------------------------------------------------------

KEYWORD_WINDOW = 20000  # tr-agent T-030 §4.10: extract from the whole document in 20,000-character windows (a 3.6% sample gave only 24 terms)


def write_keyword_batches(doc, out_dir, template, window=KEYWORD_WINDOW):
    names, buf, size = [], [], 0

    def flush():
        name = "k%04d" % (len(names) + 1)
        text = "\n".join(buf)
        save(os.path.join(out_dir, name + ".in.json"), {"batch": name, "chars": len(text)})
        if template is not None:
            with open(os.path.join(out_dir, name + ".prompt.txt"), "w", encoding="utf-8") as f:
                f.write(render(template, {"text": text}))
        names.append(name)

    for uid in doc["order"]:
        text = unmask(doc["units"][uid]["en"], doc["units"][uid]["masks"])[0]
        if buf and size + len(text) > window:
            flush()
            buf, size = [], 0
        buf.append(text)
        size += len(text) + 1
    if buf:
        flush()
    return names


def merge_keywords(out_dir):
    """Combine the JSON arrays returned for each window. Entries that differ only in case count as one. Unreadable windows are listed by name."""
    terms, seen, unparsable = [], set(), []
    for path in sorted(glob.glob(os.path.join(out_dir, "k*.in.json"))):
        out = path[:-8] + ".out.json"
        raw = open(out, encoding="utf-8").read() if os.path.exists(out) and signed(out) else ""
        m = re.search(r"\[.*\]", raw, re.S)
        try:
            items = json.loads(m.group(0)) if m else None
        except json.JSONDecodeError:
            items = None
        if not isinstance(items, list):
            unparsable.append(os.path.basename(path)[:-8])
            continue
        for t in items:
            if isinstance(t, str) and t.strip() and t.strip().lower() not in seen:
                seen.add(t.strip().lower())
                terms.append(t.strip())
    return terms, unparsable


GLOSSARY_PER_CALL = 25   # tr-agent T-030 GX: asking for 252 terms at once returned prose instead of a mapping; 25 at a time works
GLOSSARY_VALUE_MAX = 20  # tr-agent measurement: normal renderings have a median of 6 characters, max 11. The 8 over 20 were all code identifiers


def write_glossary_batches(found, out_dir, template):
    terms = sorted(found)
    names = []
    for k in range(0, len(terms), GLOSSARY_PER_CALL):
        name = "t%04d" % (k // GLOSSARY_PER_CALL + 1)
        chunk = {t: found[t] for t in terms[k:k + GLOSSARY_PER_CALL]}
        save(os.path.join(out_dir, name + ".in.json"), {"batch": name, "input": chunk})
        if template is not None:
            blocks = "\n\n".join(f"### {t} ({v['count']} occurrences)\n" + "\n".join("- " + c["text"] for c in v["contexts"])
                                 for t, v in chunk.items())
            with open(os.path.join(out_dir, name + ".prompt.txt"), "w", encoding="utf-8") as f:
                f.write(render(template, {"blocks": blocks}))
        names.append(name)
    return names


def merge_glossary(out_dir):
    rep = {"asked": 0, "returned": 0, "polysemy": [], "empty": [], "long": [], "stray": [], "unparsable": []}
    glossary = {}
    for path in sorted(glob.glob(os.path.join(out_dir, "t*.in.json"))):
        name = os.path.basename(path)[:-8]
        asked = set(load(path)["input"])
        rep["asked"] += len(asked)
        out = os.path.join(out_dir, name + ".out.json")
        data = parse_model_json(open(out, encoding="utf-8").read()) if os.path.exists(out) and signed(out) else None
        if data is None:
            rep["unparsable"].append(name)
            continue
        for term, value in data.items():
            if term not in asked:
                rep["stray"].append(term)
                continue
            rep["returned"] += 1
            ko = value.get("ko", "") if isinstance(value, dict) else value if isinstance(value, str) else ""
            if isinstance(value, dict) and value.get("polysemy"):
                rep["polysemy"].append(term)
            elif not ko.strip():
                rep["empty"].append(term)
            else:
                if len(ko) > GLOSSARY_VALUE_MAX:
                    rep["long"].append(term)
                glossary[term] = ko.strip()
    return glossary, rep


# ---------------------------------------------------------------------------------------------
# Formulas -- translate formulas the converter could not read into LaTeX one at a time, and review them (formula-batches / -merge / -review-batches / -apply-review / -apply)
# ---------------------------------------------------------------------------------------------
# When docling cannot read a formula, it leaves only `<!-- formula-not-decoded -->` in the markdown (327 in the 315-page book, 2026-12-09).
# The JSON has the formula's page, bounding box and text-layer characters (`orig`, with superscripts and fractions flattened onto one line).
# For each formula the model gets an image cropped from the PDF plus the text-layer characters, and returns LaTeX -- the same shape as a translation batch.
#   The image is authoritative. Writing from the text layer alone produces errors such as superscripts turning into subscripts (1 in 3, same day).
#   The code checks only look at bracket pairs, the equation number, and whether symbols in the text layer are in the LaTeX. Whether the shape is right is compared against the image by the review model.
# Cropping calls poppler's pdftoppm (the rule of using only the Python standard library still holds).

FORMULA_PLACEHOLDER = "<!-- formula-not-decoded -->"
# Placeholders get names. Without names, pairs can only be matched as "the n-th placeholder in the source = the n-th formula from the converter",
# so moving or deleting one placeholder during clean-up misaligns everything after it. With names they can be moved, and the substitution can wait until after assembly.
FORMULA_MARK = re.compile(r"<!-- formula:(f\d{4}) -->")


def formula_mark(fid):
    return f"<!-- formula:{fid} -->"
FORMULA_NUMBER = re.compile(r"\(\s*([A-Z]?\d{1,2}(?:\s*\.\s*\d{1,3}[a-z]?)?)\s*\)\s*$")
GREEK = {"α": "alpha", "β": "beta", "γ": "gamma", "δ": "delta", "ε": "epsilon", "ϵ": "epsilon", "ζ": "zeta", "η": "eta",
         "θ": "theta", "ι": "iota", "κ": "kappa", "λ": "lambda", "μ": "mu", "ν": "nu", "ξ": "xi", "π": "pi", "ρ": "rho",
         "σ": "sigma", "τ": "tau", "υ": "upsilon", "φ": "phi", "ϕ": "phi", "χ": "chi", "ψ": "psi", "ω": "omega",
         "Γ": "Gamma", "Δ": "Delta", "Θ": "Theta", "Λ": "Lambda", "Ξ": "Xi", "Π": "Pi", "Σ": "Sigma", "Φ": "Phi",
         "Ψ": "Psi", "Ω": "Omega", "∇": "nabla", "∂": "partial", "∞": "infty", "∑": "sum", "∏": "prod", "∫": "int"}


def docling_body_texts(doc):
    """The body text items of a docling JSON, in reading order."""
    order = []

    def walk(node):
        for child in node.get("children", []):
            ref = child.get("$ref", "")
            parts = ref.strip("#/").split("/")
            if len(parts) != 2 or parts[0] not in doc:
                continue
            item = doc[parts[0]][int(parts[1])]
            if parts[0] == "texts" and item.get("content_layer", "body") == "body":
                order.append(item)
            walk(item)

    walk(doc.get("body", {}))
    return order


def is_lost_formula(item):
    return item.get("label") == "formula" and not (item.get("text") or "").strip()


def docling_formulas(doc):
    """Take the formulas docling could not read out of its JSON, in reading order (body layer, formula items with empty text)."""
    return [f for f in docling_body_texts(doc) if is_lost_formula(f)]


def formula_number(text_layer):
    """Equation number at the end of the text layer, (4.54) -> (4, 54). None if there is none."""
    m = FORMULA_NUMBER.search(text_layer or "")
    if not m:
        return None
    parts = re.findall(r"\d+", m.group(1))
    return tuple(int(x) for x in parts) if parts else None


def formula_layout_suspects(doc):
    """Formulas whose reading order does not match their position on the page: above the preceding item, or below the following item, that overlaps it horizontally on the same page.
    A sign that the converter put the formula in the wrong place (eq. 4.54 in the 315-page book: placed after eq. 4.56, but above it on the page)."""
    texts = [t for t in docling_body_texts(doc) if t.get("prov")]
    out, k = {}, 0

    def box(item):
        page, left, top, w, h = formula_box(item, doc, margin=0.0)
        return page, left, top, left + w, top + h

    for i, item in enumerate(texts):
        if not is_lost_formula(item):
            continue
        k += 1
        page, left, top, right, _ = box(item)
        why = []
        for j, word in ((i - 1, "before"), (i + 1, "after")):
            if not 0 <= j < len(texts):
                continue
            p2, l2, t2, r2, _ = box(texts[j])
            if p2 != page or min(right, r2) - max(left, l2) <= 0:
                continue
            if word == "before" and top < t2 - 3:
                why.append("in reading order it follows the previous item, but on the page it is above it")
            if word == "after" and top > t2 + 3:
                why.append("in reading order it precedes the next item, but on the page it is below it")
        if why:
            out["f%04d" % k] = why
    return out


def formula_number_suspects(order, index):
    """Places where equation numbers do not increase in document order. Legitimate cases such as formulas in footnotes are caught too -- these are candidates."""
    seq = [(fid, formula_number(index["formulas"][fid]["text_layer"])) for fid in order if fid in index["formulas"]]
    seq = [(fid, n) for fid, n in seq if n]
    out = {}
    for (a, na), (b, nb) in zip(seq, seq[1:]):
        if nb < na:
            out.setdefault(a, []).append(f"equation number is larger than that of {b}, which follows")
            out.setdefault(b, []).append(f"equation number is smaller than that of {a}, which precedes")
    return out


def mark_formulas(text, index):
    """Replace unnamed placeholders, in order, with named markers. If they are already named, leave them."""
    marked = FORMULA_MARK.findall(text)
    count = text.count(FORMULA_PLACEHOLDER)
    if marked and not count:
        return text, "already named"
    if marked and count:
        return None, f"named markers {len(marked)} and unnamed placeholders {count} are mixed"
    if count != len(index["order"]):
        return None, f"placeholders {count} and formulas {len(index['order'])} do not match"
    parts = text.split(FORMULA_PLACEHOLDER)
    out = [parts[0]]
    for fid, rest in zip(index["order"], parts[1:]):
        out += [formula_mark(fid), rest]
    return "".join(out), None


def formula_box(item, doc, margin=4.0):
    """(page, left, top, width, height) -- PDF points, origin at the top left. A docling box may have its origin at the bottom left."""
    prov = item["prov"][0]
    box, page = prov["bbox"], prov["page_no"]
    height = doc["pages"][str(page)]["size"]["height"]
    width = doc["pages"][str(page)]["size"]["width"]
    top, bottom = (height - box["t"], height - box["b"]) if box.get("coord_origin", "BOTTOMLEFT") == "BOTTOMLEFT" else (box["t"], box["b"])
    top, bottom = min(top, bottom), max(top, bottom)
    left, right = max(0.0, box["l"] - margin), min(width, box["r"] + margin)
    top, bottom = max(0.0, top - margin), min(height, bottom + margin)
    return page, left, top, right - left, bottom - top


def read_pgm(data: bytes):
    """The PGM (P5) written by pdftoppm -gray -> (width, height, pixel bytes). Lets the rows of an image be inspected with the standard library alone."""
    m = re.match(rb"P5\s+(?:#[^\n]*\n\s*)*(\d+)\s+(\d+)\s+(\d+)\s", data)
    if not m or int(m.group(3)) > 255:
        return None
    w, h = int(m.group(1)), int(m.group(2))
    pixels = data[m.end():m.end() + w * h]
    return (w, h, pixels) if len(pixels) == w * h else None


def edge_trim(ink_rows, gap=4, pad=6, side_rows=None, max_cut=22):
    """The row range left after trimming neighbouring lines caught on the top and bottom edges of an image. Takes whether each row has ink (a list of bools), splits it into bands separated by `gap` or more blank rows,
    drops the outer bands that look like neighbouring lines, and returns (top, bottom) of the rest widened by `pad`. None if there is nothing to trim or no band would be left.
    Bands taken as neighbouring lines: (1) a band touching the very top or bottom of the image that is at most `max_cut` high (only part of the glyphs caught) or also touches a side edge.
    A band touching the edge that is tall with empty sides is a line of the formula -- the box just fits the formula tightly, and dropping it loses a line (2 of the 327 in one book did this) (2) going inward from it, bands whose ink touches the left or right edge
    of the image (`side_rows`) -- a body-text line runs on past the box and so is cut at the sides, while a formula has margin in its box and does not reach the side edges. Trims from the outside only.
    When the converter's formula box takes in a body-text line, cut-off glyphs remain at the image edge and the model renders them as part of the formula too (E50: 23 of 56 images)."""
    bands, start, blank = [], None, 0
    for i, ink in enumerate(ink_rows):
        if ink:
            start = i if start is None else start
            blank = 0
        elif start is not None:
            blank += 1
            if blank >= gap:
                bands.append((start, i - blank + 1))
                start = None
    if start is not None:
        bands.append((start, len(ink_rows)))

    def foreign(band, at_edge_only=False):
        side = bool(side_rows) and any(side_rows[band[0]:band[1]])
        if band[0] == 0 or band[1] == len(ink_rows):
            return band[1] - band[0] <= max_cut or side
        return side and not at_edge_only

    keep = list(bands)
    for end in (0, -1):                      # from the top, then from the bottom: bands further in are looked at only if a band touched the edge
        if keep and foreign(keep[end], at_edge_only=True):
            keep.pop(end)
            while keep and foreign(keep[end]):
                keep.pop(end)
    if not keep or len(keep) == len(bands):
        return None
    return max(0, keep[0][0] - pad), min(len(ink_rows), keep[-1][1] + pad)


def crop_formula(pdf, box, out_png, dpi=200, trim=False):
    """Crops a box from the PDF and writes it as PNG. With trim, it first reads the box once in grayscale and crops to the range with the lines caught on the top and bottom edges trimmed off.
    Returns: False if it could not crop, True if it cropped, and the pixels trimmed (top, bottom) if it trimmed lines."""
    import subprocess
    page, left, top, w, h = box
    k = dpi / 72.0
    x, y, width, height = int(left * k), int(top * k), int(w * k) + 1, int(h * k) + 1

    def run(extra, y0, h0, stem):
        cmd = ["pdftoppm", "-f", str(page), "-l", str(page), "-r", str(dpi), "-x", str(x), "-y", str(y0),
               "-W", str(width), "-H", str(h0)] + extra + ["-singlefile", pdf, stem]
        try:
            return subprocess.run(cmd, capture_output=True, text=True).returncode == 0
        except FileNotFoundError:
            raise SystemExit("pdftoppm (poppler) is not installed. Cannot crop formula images -- install it or tell the user")

    cut = None
    if trim:
        stem = out_png[:-4] + ".trim"
        if run(["-gray"], y, height, stem) and os.path.exists(stem + ".pgm"):
            with open(stem + ".pgm", "rb") as f:
                pgm = read_pgm(f.read())
            os.remove(stem + ".pgm")
            if pgm:
                pw, ph, pixels = pgm
                rows = [min(pixels[r * pw:(r + 1) * pw]) < 200 for r in range(ph)]
                sides = [min(pixels[r * pw:r * pw + 2] + pixels[(r + 1) * pw - 2:(r + 1) * pw]) < 200 for r in range(ph)]
                span = edge_trim(rows, gap=max(2, round(dpi * 0.02)), pad=round(dpi * 0.03), side_rows=sides, max_cut=round(dpi * 0.11))
                if span:
                    cut = (span[0], ph - span[1])
                    y, height = y + span[0], span[1] - span[0]
    ok = run(["-png"], y, height, out_png[:-4]) and os.path.exists(out_png)
    return (cut or True) if ok else False


LATEX_FENCE = re.compile(r"```(?:latex|tex|math)?[ \t]*\n(.*?)\n?```", re.S)
# In JSON, \f \t \b \n \r are control characters. If the model writes a single backslash, \frac, \theta, \tag, \beta, \nabla, \right
# are read without any error as "form feed + rac", "tab + heta". So formulas are not carried in JSON but received as fenced blocks (2026-12-09).
JSON_EATEN = re.compile(r"[\x08\x0c\r\t]|\n(?=abla|u\b|eq|e\b|ot|i\b|eg|ewline|onumber|ormal|leq|geq|mid\b|parallel)")


def clean_latex(raw):
    """Take only the LaTeX out of a model answer. Accepted forms: a ```latex fenced block (the current contract), bare LaTeX, {"latex": "..."} (the old contract).
    An answer that tried to be JSON and broke, or one where reading the JSON turned backslash commands into control characters, is not accepted (None -- counted as unreadable)."""
    fenced = LATEX_FENCE.findall(raw)
    if fenced and not re.match(r"\s*\{\s*\"", fenced[-1]):
        text = fenced[-1]
    else:
        data = parse_model_json(raw)
        text = data.get("latex") if isinstance(data, dict) else None
        if isinstance(text, str):
            if JSON_EATEN.search(text):
                return None
        else:
            # Do not accept an answer that tried to be JSON and broke as bare LaTeX. If accepted, the whole `{"latex": "...` becomes the formula and leaks into the final document
            # (one formula did this in the qwen4-35b run, and passed both the code checks and review, 2026-12-09).
            if isinstance(data, dict) or re.match(r"\s*(```(?:json)?\s*)?\{", raw) or '"latex"' in raw:
                return None
            text = raw
    text = re.sub(r"^```[a-z]*\n|\n```\s*$", "", text.strip())
    text = re.sub(r"^\s*(\$\$|\\\[)\s*|\s*(\$\$|\\\])\s*$", "", text.strip())
    text = re.sub(r"[ \t]*\n[ \t]*", " ", text).replace("\t", " ")     # keep it on one line inside the $$ block
    return text.strip() or None


def parse_formula_review(raw):
    """A formula review answer. The current contract is a `DECISION: ...` line + (for PATCH) a ```latex block. The old contract ({"decision", "latex"}) is read too."""
    m = re.search(r"^\s*\**DECISION\**\s*[:：]\s*\**\s*(APPROVED|PATCH|REJECT)", raw, re.I | re.M)
    if m:
        why = re.search(r"^\s*\**WHY\**\s*[:：]\s*(.+)$", raw, re.I | re.M)
        out = {"decision": m.group(1).upper(), "why": why.group(1).strip() if why else ""}
        if out["decision"] == "PATCH":
            out["latex"] = clean_latex(raw) if LATEX_FENCE.search(raw) else None
        return out
    data = parse_model_json(raw)
    if not isinstance(data, dict):
        return None
    out = {"decision": str(data.get("decision", "")).upper(), "why": str(data.get("why", ""))}
    if isinstance(data.get("latex"), str) and data["latex"].strip():
        out["latex"] = None if JSON_EATEN.search(data["latex"]) else clean_latex("```latex\n" + data["latex"] + "\n```")
    return out


def check_latex(latex, text_layer):
    """Checks only what code can check. Returns a list of reasons (empty means pass). One starting with 'error:' is not accepted."""
    why = []
    if latex.count("{") != latex.count("}"):
        why.append("error: braces do not pair up")
    if len(re.findall(r"\\left\b", latex)) != len(re.findall(r"\\right\b", latex)):
        why.append("error: the numbers of \\left and \\right differ")
    if sorted(re.findall(r"\\begin\{(\w+\*?)\}", latex)) != sorted(re.findall(r"\\end\{(\w+\*?)\}", latex)):
        why.append("error: \\begin and \\end do not match")
    if "$$" in latex or re.search(r"[가-힣]", latex):
        why.append("error: $$ or Hangul inside the formula")
    if re.search(r"(?<!\\)&", latex) and not re.search(r"\\begin\{(aligned|alignedat|gathered|cases|array|[pbvBV]?matrix|split|smallmatrix)\}", latex):
        why.append("error: alignment mark & outside an environment -- drop the & in a one-line formula")
    if re.search(r"[\x00-\x1f]", latex):
        why.append("error: contains control characters -- commands such as \\frac or \\theta may have been broken while reading JSON")
    if re.search(r"\\begin\{(align|equation|gather|multline|eqnarray)\*?\}", latex):
        why.append("error: an environment that cannot be used inside $$ (align, equation, etc.) -- use aligned, gathered")
    for inner in re.findall(r"\\begin\{(?:aligned|gathered|cases|array)\}.*?\\end\{(?:aligned|gathered|cases|array)\}", latex, re.S):
        if "\\tag{" in inner:
            why.append("error: \\tag is inside aligned -- move it after \\end{aligned}")
            break
    m = FORMULA_NUMBER.search(text_layer or "")
    if m:
        number = re.sub(r"\s", "", m.group(1))
        tags = [re.sub(r"\s", "", t) for t in re.findall(r"\\tag\{([^}]*)\}", latex)]
        if number not in tags:
            # An error, not a watch: when the formula box takes in the next line, the model renders two lines as one formula and the number goes wrong. Review approved it looking at the image too (E49, 3 formulas)
            why.append(f"error: equation number ({number}) is not in \\tag: {tags}")
    layer_flat = re.sub(r"\s", "", text_layer or "")
    extra = [n for n in (re.sub(r"\s", "", t) for t in re.findall(r"\\tag\{([^}]*)\}|\\text\{\(([A-Z]?\d{1,2}\.\d{1,3}[a-z]?)\)\}", latex) for t in t if t)
             if text_layer and f"({n})" not in layer_flat]
    if extra:
        why.append(f"error: the LaTeX has an equation number not in the text layer: {extra} -- a line of a neighbouring formula may have been cropped into the image. Render only the formula carrying the text layer's number")
    layer_words = set(re.findall(r"[a-z]{3,}", (text_layer or "").lower()))
    prose = [w for chunk in re.findall(r"\\(?:text|textrm|textit|textbf|mbox)\s*\{([^{}]*)\}", latex) for w in re.findall(r"[A-Za-z]{3,}", chunk)
             if w.lower() not in layer_words]
    if text_layer and len(prose) >= 4:
        why.append("error: \\text holds several words not in the text layer -- a body-text sentence caught in the image was rendered as the formula: " + " ".join(prose[:6]))
    body = re.sub(r"\\tag\{[^}]*\}", "", latex)
    flat = re.sub(r"\\(?:mathrm|text|operatorname|mathbf|mathit|mathcal|mathbb|boldsymbol|textbf|textit)\b", "", body)
    layer = FORMULA_NUMBER.sub("", text_layer or "")
    layer = re.sub(r"/[A-Za-z]{3,}", " ", layer)     # /latticetop, /circledot -- glyph names of symbols missing from the font
    missing = []
    for word in set(re.findall(r"[A-Za-z]{3,}", layer)):
        if word.lower() not in re.sub(r"[^a-z]", "", flat.lower()):
            missing.append(word)
    for ch in set(layer):
        if ch in GREEK and ("\\" + GREEK[ch]) not in body and ("\\var" + GREEK[ch]) not in body and ch not in body:
            missing.append(ch)
    for num in set(re.findall(r"\d+(?:\.\d+)?", layer)):
        if num not in body:
            missing.append(num)
    if missing:
        why.append("in the text layer but not in the LaTeX: " + " ".join(sorted(missing)[:12]))
    return why


# ---------------------------------------------------------------------------------------------
# Answers of a formula-only recognition library (TexTeller) -- the library produces the characters and symbols, code normalizes the form (E50)
# Taken as is, the library's answers fail check_latex almost every time: it writes the equation number as characters instead of \\tag, and uses array/split and \\[ \\].
# The normalization rules were made by looking at the answers for two books (116 images) -- other documents may fail more often, and formulas that fail stay as images.
# ---------------------------------------------------------------------------------------------

OCR_SPACING = r"(?:\\(?:qquad|quad|hfill|[;,!: ]|hspace\{[^}]*\})|~|\s)*"


def normalize_latex(latex, text_layer):
    """Normalizes a library answer into a form that can go inside `$$`. The characters, symbols and sub/superscript structure are not touched:
    an equation number written as characters is removed and attached from the text layer as \tag, an outer array becomes aligned, the eqnarray form `& = &` becomes `&=`, old font commands ({\\bf x}) take the new form."""
    s = re.sub(r"\s*\n\s*", " ", (latex or "").strip())
    s = re.sub(r"^\\\[\s*|\s*\\\]$", "", s)                      # an answer wrapped in \\[ ... \\] (TexTeller)
    s = re.sub(r"\\(begin|end)\{split\}", r"\\\1{aligned}", s)
    s = re.sub(r"\\hfillbreak|\\hfill(?![A-Za-z])|\\nonumber(?![A-Za-z])", " ", s)
    s = re.sub(r"\\eqno(?![A-Za-z])|\\hskip\s*-?[\d.]+\s*(?:pt|em|ex|cm|mm|in)", " ", s)
    for old, new in (("bf", "mathbf"), ("rm", "mathrm"), ("cal", "mathcal"), ("it", "mathit"), ("sf", "mathsf"), ("tt", "mathtt")):
        s = re.sub(r"\{\s*\\" + old + r"(?![A-Za-z])\s*([^{}]*)\}", lambda m, new=new: "\\" + new + "{" + m.group(1).strip() + "}", s)
    m = FORMULA_NUMBER.search(text_layer or "")
    number = re.sub(r"\s", "", m.group(1)) if m else None
    s = re.sub(r"\\tag\s*\*?\s*\{[^}]*\}", "", s)
    if number:
        num = r"\s*".join(re.escape(ch) for ch in number)
        font = r"\\(?:text|textrm|mathrm|mathsf|mathbf)\s*"
        s = re.sub(OCR_SPACING + font + r"\{\s*\(\s*\$?\s*" + num + r"\s*\$?\s*\)\s*\}" + OCR_SPACING, " ", s)   # \\text{(4.36)}, \\mathrm{(2.8)}
        s = re.sub(OCR_SPACING + r"\(\s*" + font + r"\{\s*" + num + r"\s*\}\s*\)" + OCR_SPACING, " ", s)                 # (\\mathsf{4.45})
        s = re.sub(OCR_SPACING + r"\(\s*" + num + r"\s*\)" + OCR_SPACING, " ", s)         # a number written as characters (even inside a cell). Braces are not touched
    s = re.sub(OCR_SPACING + r"$", "", s)
    s = re.sub(r"^\\begin\s*\{array\}\s*\{[^}]*\}(.*)\\end\s*\{array\}$", r"\\begin{aligned}\1\\end{aligned}", s, flags=re.S)
    if s.startswith(r"\begin{aligned}"):
        s = re.sub(r"&\s*(\{\s*)?(=|<|>|\\leq?|\\geq?|\\approx|\\triangleq|\\equiv|\\propto|\\sim)(\s*\})?\s*&", r"&\2 ", s)
        s = re.sub(r"(\\\\\s*)+\\end\{aligned\}$", r"\\end{aligned}", s)
        if "\\\\" not in s:                                  # a one-line formula loses the environment
            s = s[len(r"\begin{aligned}"):-len(r"\end{aligned}")].replace("&", " ").strip()
    if number:
        s = s.rstrip() + r" \tag{" + number + "}"
    return s


def merge_formula_ocr(index, answers, library):
    """Normalizes the library answers {formula name: LaTeX}, runs the code checks and puts them into formulas.json. Formulas that have passed review are not touched.
    These are script output, not model answers, so the provenance stamp (.out.meta.json) is not checked -- instead the library that produced them is recorded,
    and they still have to pass review (formula-review-batches, model answers whose provenance stamp is checked) before going into the text."""
    rep = {"ok": 0, "watch": [], "error": [], "missing": []}
    for fid in index["order"]:
        entry = index["formulas"][fid]
        if entry.get("reviewed"):
            rep["ok"] += 1
            continue
        raw = answers.get(fid)
        if isinstance(raw, dict):
            raw = raw.get("latex")
        if not isinstance(raw, str) or not raw.strip():
            rep["missing"].append(fid)
            continue
        latex = normalize_latex(raw, entry["text_layer"])
        why = check_latex(latex, entry["text_layer"])
        entry["latex"], entry["why"], entry["by"] = latex, why, library
        if any(w.startswith("error:") for w in why):
            entry["status"] = "error"
            rep["error"].append(fid)
        elif why:
            entry["status"] = "watch"
            rep["watch"].append(fid)
        else:
            entry["status"] = "ok"
            rep["ok"] += 1
    return rep


# ---------------------------------------------------------------------------------------------
# Inline math -- code finds the broken spans, the model answers only the LaTeX for that span, and code compares the characters before inserting it (E48)
# The converter outputs inline math as flattened characters with subscripts and superscripts spread out, like `π θ ( a t | s t )`, `∑ T t =1 r t`. If the model rewrites the paragraph,
# the source sentence passes through the model's hands -- so code holds the span's position and characters, and the model is asked only for "the LaTeX of this span".
# ---------------------------------------------------------------------------------------------

INLINE_FUNCS = set("log ln exp Pr max min arg sup inf lim det ref cos sin tan".split())
INLINE_SYMBOLS = set("∑∏∫∂∇∈∉∼≈≠≤≥≪≫×·∘→←↔⇒∞±∓√⊤⊥‖∥∝∀∃∩∪⊂⊆⊕⊗⊙≻≺≽≼′∗⋆†≜≡⟨⟩µˆ˜¯ˇ˙˚")   # the last six are detached accent marks (`y ˆ θ`)
INLINE_GLYPHS = {"epsilon": "ε", "follows": "≻", "precedes": "≺", "lscript": "ℓ", "floorleft": "⌊", "floorright": "⌋", "ceilingleft": "⌈", "ceilingright": "⌉"}    # symbols missing from the font come out as /name
INLINE_SAME = str.maketrans({"ϵ": "ε", "ϕ": "φ", "ϑ": "θ", "ℓ": "l", "−": "-", "µ": "μ"})   # µ (U+00B5) is a mu that came out as the micro sign
INLINE_SKIP_LINE = re.compile(r"^\s*(\||!\[|<!--|\$\$|#{1,6}\s*$)")
INLINE_PER_CALL = 10


def inline_token_kind(token):
    """Is an inline token a piece of math. 'strong' (Greek letters, math symbols, operators), 'var' (a single letter), 'weak' (digits, brackets, function names like log), None."""
    import html
    if set(token) <= set(",.…") and ("..." in token or "…" in token):
        return "weak"                                          # ellipsis (`y 1 , ..., y N`)
    raw = html.unescape(token).rstrip(",.;:")
    glyph = re.fullmatch(r"[-+]?/([A-Za-z]+?)\d*", raw.strip("()[]{}|"))
    if glyph:
        return "strong" if glyph.group(1) in INLINE_GLYPHS else None
    core = raw.strip("()[]{}|")
    if core == "":
        return "weak" if raw or set(token) <= set(",") else None       # brackets alone, or a detached comma alone (`y 1 , ..., y N`)
    if core in ("-th", "-st", "-nd", "-rd"):
        return None                                            # `k -th` is an ordinal
    if any(ch in GREEK or ch in INLINE_SYMBOLS for ch in core):
        return "strong" if len(core) <= 12 else None
    if re.fullmatch(r"[A-Za-z]", core):
        return "var"
    if re.fullmatch(r"[A-Za-z0-9]{0,2}[=+\-<>/*^]+[A-Za-z0-9]{0,2}", core):
        return "strong"
    if re.fullmatch(r"\d+(?:\.\d+)?", core) or core in INLINE_FUNCS or core.rstrip("(") in INLINE_FUNCS or re.fullmatch(r"[A-Za-z]\([A-Za-z]?", core):
        return "weak"
    return None


def inline_math_spans(line):
    """Broken math spans in one line [(start, end, text)]. Places already in `$...$` or code are skipped. One-token spans (`θ`, `t`) read fine as they are, so they are not kept."""
    if INLINE_SKIP_LINE.match(line):
        return []
    masked = DESPACE_KEEP.sub(lambda m: "\x00" * len(m.group(0)), line)
    masked = re.sub(r"https?://\S+|<!--.*?-->", lambda m: "\x00" * len(m.group(0)), masked)
    tokens = [(m.start(), m.end(), m.group(0)) for m in re.finditer(r"\S+", masked)]
    spans, run = [], []

    def close():
        while run and set(run[-1][2]) <= set(",.…·:"):
            run.pop()
        while run and set(run[0][2]) <= set(",.…·:"):
            run.pop(0)
        if len(run) >= 3 and run[0][2] == "a" and inline_token_kind(run[1][2]) != "var":
            run.pop(0)                                      # the article a followed by a symbol (`a θ`). `a t` may be a variable, so it is left to the model
        kinds = [inline_token_kind(t[2]) or "weak" for t in run]
        letters = [t[2].strip("()[]{}|,.;:") for t, k in zip(run, kinds) if k == "var"]
        if len(run) >= 2 and ("strong" in kinds or (len(letters) >= 2 and any(x not in ("a", "A", "I") for x in letters))):
            start, end = run[0][0], run[-1][1]
            while True:                                      # punctuation and unpaired brackets stay outside the span -- in `(e.g., R t = 2 )` the closing bracket belongs to the sentence
                body = line[start:end]
                opens = sum(body.count(c) for c in "([{")
                closes = sum(body.count(c) for c in ")]}")
                if re.search(r"&[a-z]+;$", body):             # the ; of `&gt;` is not punctuation
                    break
                if body[-1:] in ",.;:" or body[-1:].isspace() or (body[-1:] in ")]}" and closes > opens):
                    end -= 1
                elif body[:1].isspace() or (body[:1] in "([{" and opens > closes):
                    start += 1
                else:
                    break
            body = line[start:end]
            balanced = all(body.count(a) == body.count(b) for a, b in ("()", "[]", "{}"))
            import html as _html
            first = _html.unescape(body.split()[0]) if body.split() else ""
            fragment = bool(re.match(r"[=≈≠≤≥<>+×∈∼≜≡:.]", first))      # `= 1`, `≥ V π`: the left-hand side is outside the span (a word)
            before = line[:start].split()[-1].rstrip(".").lower() if line[:start].split() else ""
            if before in ("figure", "fig", "figs", "table", "section", "sec", "eq", "eqs", "equation", "chapter", "algorithm", "appendix", "step", "line"):
                fragment = True                              # `Figure 5.5 (c-d)` is a reference number
            if len(body.split()) >= 2 and balanced and not fragment:   # unbalanced brackets or a leading operator mean a fragment of a formula -- leave it
                spans.append((start, end, body))
        del run[:]

    kinds_all = inline_token_kinds(tokens)
    for k, tok in enumerate(tokens):
        kind = kinds_all[k]
        if (kind is None and run and re.fullmatch(r"[A-Za-z]{2,6}", tok[2]) and tok[2].lower() not in FREQ_STOP | GC_STOP
                and k + 1 < len(tokens) and inline_token_kind(tokens[k + 1][2])):
            # A short word inside an open bracket is a subscript: `L θ t ( D mini )`. A bracket at the start of the span may be the sentence's own, so it is not counted
            # (in `( V ω (·) where ω denotes ...`, "where" went into the formula and was not translated)
            inside = "".join(t[2] for t in (run[1:] if set(run[0][2]) <= set("([{") else run))
            if sum(inside.count(c) for c in "([{") > sum(inside.count(c) for c in ")]}"):
                kind = "weak"
        if kind is None:
            close()
            continue
        run.append(tok)
        if tok[2][-1] in ".;:" and kind != "joint":          # the sentence ended
            close()
    close()
    return spans


def inline_token_kinds(tokens):
    """The kind of each token. Things that need the neighbours are decided here: a lone dot between digits is a decimal point (`0 . 9`), and a lone colon between math pieces
    is range notation (`G t : t +1`). Neither breaks a span."""
    kinds = [inline_token_kind(t[2]) if "\x00" not in t[2] else None for t in tokens]
    for k, tok in enumerate(tokens[:-1]):
        # A short capitalized name right before math is part of the formula: `Adv π ( s, a )`, `TD λ`, `KL ( p ‖ q )`. Without it, π becomes a formula on its own
        if (kinds[k] is None and re.fullmatch(r"[A-Z][A-Za-z]{1,3}", tok[2]) and tok[2].lower() not in FREQ_STOP | GC_STOP | HEAD_STOP
                and kinds[k + 1] in ("strong", "var") and not re.fullmatch(r"[aAI]", tokens[k + 1][2])):
            kinds[k] = "weak"
    for k, tok in enumerate(tokens):
        if (re.fullmatch(r"[A-Za-z0-9]{1,2}:", tok[2]) and 0 < k < len(tokens) - 1 and kinds[k - 1] in ("var", "strong")
                and kinds[k + 1] in ("var", "weak") and re.fullmatch(r"[A-Za-z0-9]{1,2}[,)]?", tokens[k + 1][2])):
            kinds[k] = "joint"                                # `r 1: T` -- range notation with the colon attached to the left token
            continue
        if tok[2] not in (".", ":") or k == 0 or k + 1 >= len(tokens) or kinds[k - 1] is None or kinds[k + 1] is None:
            continue
        if tok[2] == ":" or (re.fullmatch(r"\d+", tokens[k - 1][2]) and re.match(r"\d", tokens[k + 1][2])):
            kinds[k] = "joint"
    return kinds


def inline_atoms(text, latex=False):
    """Characters to compare: counts of Latin letters, Greek letters and digits. Code cannot see the shape (subscripts, fractions), but if characters are added or lost the model touched something outside the span."""
    import html
    if latex:
        for ch, name in GREEK.items():
            text = re.sub(r"\\(?:var)?" + name + r"(?![A-Za-z])", ch, text)
        text = re.sub(r"\\ell(?![A-Za-z])", "l", text)
        text = re.sub(r"\\(log|ln|exp|Pr|max|min|arg|sup|inf|lim|det|cos|sin|tan)(?![A-Za-z])", r"\1", text)
        text = re.sub(r"\\[A-Za-z]+|\\.", " ", text)
    else:
        text = re.sub(r"/([A-Za-z]+?)(\d*)(?![A-Za-z])", lambda m: INLINE_GLYPHS.get(m.group(1), m.group(0)), html.unescape(text))
    text = text.translate(INLINE_SAME)
    return collections.Counter(ch for ch in text if (ch.isalpha() or ch.isdigit()) and ch not in "∑∏∫∂∇ˆ˜¯ˇ˙˚")


def check_inline_latex(latex, span_text):
    why = [w for w in check_latex(latex, "") if w.startswith("error:")]
    if re.search(r"\$|\\tag\b|\\begin\b|\n", latex):
        why.append("error: inline math contains $, \\tag, \\begin or a line break")
    if re.match(r"\s*[_^]", latex):
        why.append("error: starts with a subscript or superscript -- the span started in the middle of a word (`seq x,y`)")
    import html
    plain, flat = html.unescape(span_text), re.sub(r"\\(?:left|right|big|Big|bigg|Bigg)[lr]?\b", "", latex)
    for a, b, tex_a, tex_b in (("(", ")", r"(?<!\\)\(", r"(?<!\\)\)"), ("[", "]", r"(?<!\\)\[", r"(?<!\\)\]"), ("{", "}", r"\\\{|\\lbrace\b", r"\\\}|\\rbrace\b")):
        if (plain.count(a), plain.count(b)) != (len(re.findall(tex_a, flat)), len(re.findall(tex_b, flat))):
            why.append(f"error: the number of brackets {a}{b} differs from the span -- a bracket outside the span was closed, or a bracket of the span was dropped")
            break
    have, want = inline_atoms(latex, latex=True), inline_atoms(span_text)
    if have != want:                                          # the transpose sign ⊤ appears as the letter T in the text layer (`a T ∇ θ`)
        alt = inline_atoms(re.sub(r"\\(?:top|intercal)(?![A-Za-z])|\\mathsf\{T\}", " T ", latex), latex=True)
        have = alt if alt == want else have
    if have != want and re.match(r"[aA]\s", span_text) and have == inline_atoms(span_text[1:]):
        return why + ["article"]                              # the a at the start of the span was an article (`a d -dimensional`) -- shrink the span to start after it
    if have != want:
        diff = " ".join(f"{ch}{have[ch] - want[ch]:+d}" for ch in sorted(set(have) | set(want)) if have[ch] != want[ch])
        why.append("error: differs from the span's characters (+ where the LaTeX has more): " + diff[:80])
    return why


def find_inline_math(text, doc):
    """Find spans in the source markdown and pair each with the docling item (box on the page) its paragraph sits in. Spans whose box is not found are not asked about."""
    import html

    def nows(s):
        return re.sub(r"\s+", "", html.unescape(s))

    items = []
    for item in (doc.get("texts", []) if doc else []):
        if item.get("prov") and item.get("label") not in ("formula", "page_header", "page_footer"):
            body = nows(item.get("orig") or item.get("text") or "")
            if len(body) >= 8:
                mid = len(body) // 2
                items.append((item, body, body[max(0, mid - 12):mid + 12]))
    groups, fenced, math = [], False, False
    for n, line in enumerate(text.split("\n")):
        if FENCE.match(line):
            fenced = not fenced
        elif line.strip() == "$$":
            math = not math
        if fenced or math:
            continue
        spans = inline_math_spans(line)
        if not spans:
            continue
        flat = nows(line)
        near = [(item, body) for item, body, key in items if key in flat]
        by_item = {}
        for start, end, span in spans:
            key, ctx = nows(span), nows(line[max(0, start - 20):end + 20])
            hit = [i for i, (item, body) in enumerate(near) if ctx in body] or [i for i, (item, body) in enumerate(near) if key in body]
            by_item.setdefault(hit[0] if hit else None, []).append({"start": start, "end": end, "text": span, "latex": None, "status": "todo", "why": []})
        for which, found in by_item.items():
            groups.append({"line": n, "item": near[which][0] if which is not None else None, "spans": found})
    return groups


def write_inline_batches(text, doc, pdf, out_dir, template, dpi=200, pages=None):
    lines = text.split("\n")
    index = {"pdf": pdf, "order": [], "groups": {}, "noimage": 0}
    for group in find_inline_math(text, doc):
        item = group.pop("item")
        if item is None:
            index["noimage"] += len(group["spans"]) if pages is None else 0
            continue
        box = formula_box(item, doc, margin=6.0)
        if pages and not pages[0] <= box[0] <= pages[1]:
            continue
        for k in range(0, len(group["spans"]), INLINE_PER_CALL):
            gid = "m%04d" % (len(index["order"]) + 1)
            part = group["spans"][k:k + INLINE_PER_CALL]
            png = os.path.join(out_dir, "p%d_%d.png" % (box[0], int(box[2])))
            if not os.path.exists(png) and not crop_formula(pdf, box, png, dpi):      # paragraph images are not trimmed
                index["noimage"] += len(part)
                continue
            line, marked, last = lines[group["line"]], [], 0
            for i, sp in enumerate(part):
                sp["n"] = i + 1
                marked.append(line[last:sp["start"]] + f"⟦{i + 1}: {sp['text']}⟧")
                last = sp["end"]
            marked.append(line[last:])
            index["order"].append(gid)
            index["groups"][gid] = {"id": gid, "line": group["line"], "page": box[0], "image": os.path.basename(png), "spans": part}
            save(os.path.join(out_dir, gid + ".in.json"), {"id": gid, "spans": {str(sp["n"]): sp["text"] for sp in part}})
            if template is not None:
                with open(os.path.join(out_dir, gid + ".prompt.txt"), "w", encoding="utf-8") as f:
                    f.write(render(template, {"text": "".join(marked).strip(), "spans": "\n".join(f"{sp['n']}: {sp['text']}" for sp in part)}))
                with open(os.path.join(out_dir, gid + ".prompt.files"), "w", encoding="utf-8") as f:
                    f.write(os.path.basename(png) + "\n")
    return index


def parse_inline_answer(raw):
    """`number: LaTeX` lines. If there are fenced blocks, only the last block is read. JSON is not accepted (backslashes break)."""
    blocks = re.findall(r"```[a-z]*[ \t]*\n(.*?)\n?```", raw, re.S)
    body = blocks[-1] if blocks else raw
    out = {}
    for line in body.split("\n"):
        m = re.match(r"\s*\[?(\d+)\]?\s*[:.)]\s*(.+?)\s*$", line)
        if m:
            value = m.group(2).strip()
            value = re.sub(r"^\$+\s*|\s*\$+$", "", value)
            out[int(m.group(1))] = value
    return out


def merge_inline(index, out_dir):
    rep = {"ok": 0, "skip": 0, "rejected": [], "noanswer": []}
    for gid in index["order"]:
        group = index["groups"][gid]
        out = os.path.join(out_dir, gid + ".out.json")
        answers = parse_inline_answer(open(out, encoding="utf-8").read()) if os.path.exists(out) and signed(out) else {}
        for sp in group["spans"]:
            if sp["status"] == "ok":
                rep["ok"] += 1
                continue
            if sp["why"] and sp["why"][0].startswith("review"):   # a span rejected by review is not revived from the rendering answer
                rep["rejected"].append(f"{gid}.{sp['n']}")
                continue
            latex = answers.get(sp["n"])
            if latex is None:
                sp["status"] = "todo"
                rep["noanswer"].append(f"{gid}.{sp['n']}")
            elif latex.upper() == "SKIP":
                sp["status"], sp["why"] = "skip", []
                rep["skip"] += 1
            else:
                why = check_inline_latex(latex, sp["text"])
                if why == ["article"]:
                    cut = len(sp["text"]) - len(sp["text"][1:].lstrip())
                    sp["start"], sp["text"], why = sp["start"] + cut, sp["text"][cut:], []
                sp["latex"], sp["why"] = latex, why
                sp["status"] = "rejected" if why else "ok"
                if why:
                    rep["rejected"].append(f"{gid}.{sp['n']}")
                else:
                    rep["ok"] += 1
    return rep


def write_inline_review_batches(index, src_dir, out_dir, template):
    """Review questions comparing accepted spans against the image. One paragraph image per question, asking about that paragraph's spans. Sent to a model other than the one that rendered them."""
    import shutil
    names = []
    for gid in index["order"]:
        group = index["groups"][gid]
        spans = [sp for sp in group["spans"] if sp["status"] == "ok" and not sp.get("reviewed")]
        if not spans:
            continue
        items = "\n".join(f"{sp['n']}: span text: {sp['text']}\n   LaTeX: {sp['latex']}" for sp in spans)
        save(os.path.join(out_dir, gid + ".in.json"), {"id": gid, "spans": {str(sp["n"]): sp["latex"] for sp in spans}})
        if os.path.abspath(src_dir) != os.path.abspath(out_dir):
            shutil.copyfile(os.path.join(src_dir, group["image"]), os.path.join(out_dir, group["image"]))
        if template is not None:
            with open(os.path.join(out_dir, gid + ".prompt.txt"), "w", encoding="utf-8") as f:
                f.write(render(template, {"items": items}))
            with open(os.path.join(out_dir, gid + ".prompt.files"), "w", encoding="utf-8") as f:
                f.write(group["image"] + "\n")
        names.append(gid)
    return names


def apply_inline_review(index, out_dir):
    """OK stays; a corrected LaTeX is accepted only after passing the character check again (if it fails, the source stays as is -- an answer the reviewer called wrong is not used); REJECT keeps the source as is."""
    rep = {"approved": 0, "patched": [], "rejected": [], "bad_patch": [], "noanswer": []}
    for gid in index["order"]:
        group = index["groups"][gid]
        path = os.path.join(out_dir, gid + ".in.json")
        if not os.path.exists(path):
            continue
        asked = load(path)["spans"]
        out = os.path.join(out_dir, gid + ".out.json")
        answers = parse_inline_answer(open(out, encoding="utf-8").read()) if os.path.exists(out) and signed(out) else {}
        for sp in group["spans"]:
            if str(sp["n"]) not in asked or sp["status"] != "ok" or sp.get("reviewed") or asked[str(sp["n"])] != sp["latex"]:
                continue
            verdict = answers.get(sp["n"])
            tag = f"{gid}.{sp['n']}"
            if verdict is None:
                rep["noanswer"].append(tag)
            elif verdict.upper() == "OK":
                sp["reviewed"] = True
                rep["approved"] += 1
            elif verdict.upper() == "REJECT":
                sp["status"], sp["why"] = "rejected", ["review: rejected"]
                rep["rejected"].append(tag)
            else:
                why = [w for w in check_inline_latex(verdict, sp["text"]) if w != "article"]
                if why:
                    sp["status"], sp["why"] = "rejected", ["review: the reviewer's corrected answer failed the character check: " + "; ".join(why)]
                    rep["bad_patch"].append(tag)
                else:
                    sp["before_review"], sp["latex"], sp["reviewed"] = sp["latex"], verdict, True
                    rep["patched"].append(tag)
    return rep


def apply_inline(text, index):
    """Replace only accepted spans with `$...$`. Characters outside the spans are not touched -- turning each `$...$` back into the span's characters must give the source."""
    lines = text.split("\n")
    by_line = {}
    for gid in index["order"]:
        group = index["groups"][gid]
        for sp in group["spans"]:
            if lines[group["line"]][sp["start"]:sp["end"]] != sp["text"]:
                return None, f"{gid}: the source differs from when the spans were found (line {group['line'] + 1}) -- run inline-math again"
            if sp["status"] == "ok":
                by_line.setdefault(group["line"], []).append(sp)
    done = 0
    for n, spans in by_line.items():
        line = lines[n]
        for sp in sorted(spans, key=lambda s: -s["start"]):
            line = line[:sp["start"]] + "$" + sp["latex"] + "$" + line[sp["end"]:]
            done += 1
        lines[n] = line
    return "\n".join(lines), done


def write_formula_batches(doc_json, pdf, out_dir, template, dpi=200):
    doc = load(doc_json)
    items = docling_formulas(doc)
    layout = formula_layout_suspects(doc)
    index = {"pdf": pdf, "doc": doc_json, "order": [], "formulas": {}}
    failed = []
    for k, item in enumerate(items):
        fid = "f%04d" % (k + 1)
        box = formula_box(item, doc)
        png = os.path.join(out_dir, fid + ".png")
        cropped = crop_formula(pdf, box, png, dpi, trim=True) if not os.path.exists(png) else True
        if not cropped:
            failed.append(fid)
        layer = re.sub(r"\s+", " ", item.get("orig") or "").strip()
        entry = {"id": fid, "page": box[0], "box": [round(v, 1) for v in box[1:]], "text_layer": layer,
                 "image": os.path.basename(png), "latex": None, "status": "todo", "why": [], "reviewed": False,
                 "layout_why": layout.get(fid, [])}
        if isinstance(cropped, tuple):
            entry["trimmed"] = list(cropped)          # pixels trimmed from the top and bottom of the image (neighbouring lines caught on the edge)
        index["order"].append(fid)
        index["formulas"][fid] = entry
        save(os.path.join(out_dir, fid + ".in.json"), {"id": fid, "page": box[0], "text_layer": layer, "image": entry["image"]})
        if template is not None:
            with open(os.path.join(out_dir, fid + ".prompt.txt"), "w", encoding="utf-8") as f:
                f.write(render(template, {"text_layer": layer or "(none)"}))
            with open(os.path.join(out_dir, fid + ".prompt.files"), "w", encoding="utf-8") as f:
                f.write(entry["image"] + "\n")
    return index, failed


def merge_formulas(index, out_dir):
    rep = {"ok": 0, "watch": [], "error": [], "missing": [], "unparsable": []}
    for fid in index["order"]:
        entry = index["formulas"][fid]
        if entry.get("reviewed"):
            rep["ok"] += 1
            continue
        out = os.path.join(out_dir, fid + ".out.json")
        if not (os.path.exists(out) and signed(out)):
            rep["missing"].append(fid)
            continue
        latex = clean_latex(open(out, encoding="utf-8").read())
        if latex is None:
            rep["unparsable"].append(fid)
            continue
        why = check_latex(latex, entry["text_layer"])
        entry["latex"], entry["why"] = latex, why
        if any(w.startswith("error:") for w in why):
            entry["status"] = "error"
            rep["error"].append(fid)
        elif why:
            entry["status"] = "watch"
            rep["watch"].append(fid)
        else:
            entry["status"] = "ok"
            rep["ok"] += 1
    return rep


def write_formula_review_batches(index, src_dir, out_dir, template):
    """One review per formula. Gives the image, the text-layer characters, the LaTeX received, and the reasons left by the code checks."""
    names = []
    for fid in index["order"]:
        entry = index["formulas"][fid]
        if entry.get("reviewed") or not entry.get("latex") or entry.get("status") == "rejected":
            continue        # a rejected formula is reviewed after it is rendered again (after formula-batches is run again)
        name = "r" + fid[1:]
        save(os.path.join(out_dir, name + ".in.json"), {"id": fid, "latex": entry["latex"], "why": entry["why"]})
        if template is not None:
            with open(os.path.join(out_dir, name + ".prompt.txt"), "w", encoding="utf-8") as f:
                f.write(render(template, {"latex": entry["latex"], "text_layer": entry["text_layer"] or "(none)",
                                          "flags": "\n".join("- " + w for w in entry["why"]) or "(none)"}))
            with open(os.path.join(out_dir, name + ".prompt.files"), "w", encoding="utf-8") as f:
                f.write(os.path.relpath(os.path.join(src_dir, entry["image"]), out_dir) + "\n")
        names.append(name)
    return names


def apply_formula_review(index, out_dir):
    rep = {"approved": 0, "patched": [], "rejected": [], "bad_patch": [], "stale": [], "unknown": []}
    for path in sorted(glob.glob(os.path.join(out_dir, "r*.in.json"))):
        name = os.path.basename(path)[:-8]
        asked = load(path)
        entry = index["formulas"].get(asked["id"])
        out = os.path.join(out_dir, name + ".out.json")
        if entry is None or entry.get("reviewed") or not (os.path.exists(out) and signed(out)):
            continue
        if asked["latex"] != entry["latex"]:
            rep["stale"].append(name)       # the LaTeX changed after it was reviewed -- the old verdict is not used
            continue
        data = parse_formula_review(open(out, encoding="utf-8").read())
        decision = data["decision"] if data else ""
        if decision == "APPROVED":
            if any(w.startswith("error:") for w in entry["why"]):
                rep["bad_patch"].append(asked["id"])   # what the code checks cannot accept is not accepted even if review approves it
                continue
            entry["reviewed"], entry["status"] = True, "ok"
            rep["approved"] += 1
        elif decision == "PATCH":
            latex = data.get("latex")
            why = check_latex(latex, entry["text_layer"]) if latex else ["error: could not read the corrected formula"]
            if any(w.startswith("error:") for w in why):
                rep["bad_patch"].append(asked["id"])
                continue
            entry.update(latex=latex, why=why, reviewed=True, status="ok", patched=True)
            rep["patched"].append(asked["id"])
        elif decision == "REJECT":
            entry.update(status="rejected", reviewed=False, feedback=str(data.get("why", ""))[:300])
            rep["rejected"].append(asked["id"])
        else:
            rep["unknown"].append(name)
    return rep


def apply_formulas(text, index, image_prefix):
    """Find markers by name and replace them. A reviewed formula becomes a $$ block; otherwise an image (and it stays on the list).
    An old source with only unnamed placeholders is paired in order (then the counts must be equal)."""
    def body(fid):
        entry = index["formulas"][fid]
        if entry.get("reviewed") and entry.get("latex"):
            return "$$\n" + entry["latex"] + "\n$$", True
        return f"![수식 {fid}]({image_prefix}{entry['image']})", False

    found = FORMULA_MARK.findall(text)
    fallback = []
    if not found:
        count = text.count(FORMULA_PLACEHOLDER)
        if count != len(index["order"]):
            return None, (f"placeholders {count} and formulas {len(index['order'])} do not match -- a placeholder was deleted from the source or the order changed."
                          " Naming them with formula-batches --mark keeps them aligned even when moved")
        text, _ = mark_formulas(text, index)
        found = list(index["order"])
    unknown = sorted(set(found) - set(index["formulas"]))
    missing = [fid for fid in index["order"] if fid not in found]
    twice = sorted({fid for fid in found if found.count(fid) > 1})
    if unknown or missing or twice:
        return None, (f"markers do not match -- names not in the list {unknown[:5]}, formulas not in the source {missing[:5]}, names that occur twice {twice[:5]}")

    def swap(m):
        new, ok = body(m.group(1))
        if not ok:
            fallback.append(m.group(1))
        return new

    return FORMULA_MARK.sub(swap, text), fallback


# Formula positions -- ask the model only about suspicious markers, and move the one marker line as the answer says (formula-positions / formula-move)

FORMULA_POS_WINDOW = 10  # 10 blocks before and after. With 6, the right place was outside the window even within one page (eq. 4.54)


def md_blocks(text):
    """Blocks separated by blank lines. A fenced code block or a $$ block is one whole block."""
    blocks, cur, fence = [], [], None
    for line in text.split("\n"):
        m = FENCE.match(line)
        if fence is None and (m or line.strip() == "$$"):
            fence = m.group(1) if m else "$$"
            cur.append(line)
            continue
        if fence is not None:
            cur.append(line)
            if (fence == "$$" and line.strip() == "$$") or (fence != "$$" and line.strip().startswith(fence)):
                fence = None
            continue
        if line.strip():
            cur.append(line)
        elif cur:
            blocks.append("\n".join(cur))
            cur = []
    if cur:
        blocks.append("\n".join(cur))
    return blocks


def formula_position_suspects(text, index):
    """Number inversions seen in the order the markers sit in the current source + mismatches between the converter's reading order and page coordinates. Those already decided are left out."""
    order = FORMULA_MARK.findall(text)
    why = formula_number_suspects(order, index)
    for fid in order:
        entry = index["formulas"].get(fid, {})
        if entry.get("layout_why") and not entry.get("moved"):
            why.setdefault(fid, [])
            why[fid] = entry["layout_why"] + why[fid]
    return {fid: w for fid, w in why.items() if not index["formulas"].get(fid, {}).get("pos_checked")}


def write_formula_position_batches(text, index, src_dir, out_dir, template, render_page):
    blocks = md_blocks(text)
    where = {m.group(1): i for i, b in enumerate(blocks) for m in [FORMULA_MARK.fullmatch(b.strip())] if m}
    suspects = formula_position_suspects(text, index)
    names = []
    for fid in index["order"]:
        if fid not in suspects or fid not in where:
            continue
        at = where[fid]
        lo, hi = max(0, at - FORMULA_POS_WINDOW), min(len(blocks), at + FORMULA_POS_WINDOW + 1)
        listing, numbered = [], {}
        for i in range(lo, hi):
            if i == at:
                listing.append(">>> THE EQUATION IS CURRENTLY PLACED HERE <<<")
                continue
            other = FORMULA_MARK.fullmatch(blocks[i].strip())
            n = len(numbered) + 1
            numbered[str(n)] = blocks[i]
            if other:
                label = f"(another display equation: {index['formulas'].get(other.group(1), {}).get('text_layer', '')[:70]})"
            else:
                flat = re.sub(r"\s+", " ", re.sub(r"data:image/[^)]*", "", blocks[i]))
                label = flat if len(flat) <= 190 else flat[:110] + " [...] " + flat[-70:]
            listing.append(f"[{n}] {label}")
        entry = index["formulas"][fid]
        name = "p" + fid[1:]
        save(os.path.join(out_dir, name + ".in.json"),
             {"id": fid, "why": suspects[fid], "blocks": numbered,
              "before": blocks[at - 1] if at else None, "after": blocks[at + 1] if at + 1 < len(blocks) else None})
        if template is not None:
            page_png = render_page(entry["page"])
            with open(os.path.join(out_dir, name + ".prompt.txt"), "w", encoding="utf-8") as f:
                f.write(render(template, {"text_layer": entry["text_layer"] or "(none)", "listing": "\n".join(listing),
                                          "why": "\n".join("- " + w for w in suspects[fid]), "page": str(entry["page"])}))
            with open(os.path.join(out_dir, name + ".prompt.files"), "w", encoding="utf-8") as f:
                f.write(os.path.relpath(page_png, out_dir) + "\n")
                f.write(os.path.relpath(os.path.join(src_dir, entry["image"]), out_dir) + "\n")
        names.append(name)
    return names


def move_formulas(text, index, out_dir):
    """Apply the verdicts. KEEP only records that it was decided; MOVE moves the marker block to right after the block pointed to.
    If the marker was splitting a sentence (the block before ends without sentence-final punctuation and the one after starts lowercase), the two blocks left at the old place are joined."""
    rep = {"kept": [], "moved": [], "joined": [], "stale": [], "unknown": []}
    for path in sorted(glob.glob(os.path.join(out_dir, "p*.in.json"))):
        name = os.path.basename(path)[:-8]
        asked = load(path)
        fid = asked["id"]
        entry = index["formulas"].get(fid)
        out = os.path.join(out_dir, name + ".out.json")
        if entry is None or entry.get("pos_checked") or not (os.path.exists(out) and signed(out)):
            continue
        data = parse_model_json(open(out, encoding="utf-8").read())
        decision = str(data.get("decision", "")).upper() if isinstance(data, dict) else ""
        if decision == "KEEP":
            entry["pos_checked"] = True
            rep["kept"].append(fid)
            continue
        target = asked["blocks"].get(str(data.get("after"))) if decision == "MOVE" and isinstance(data, dict) else None
        if target is None:
            rep["unknown"].append(name)
            continue
        blocks = md_blocks(text)
        at = [i for i, b in enumerate(blocks) if b.strip() == formula_mark(fid)]
        to = [i for i, b in enumerate(blocks) if b == target]
        if len(at) != 1 or len(to) != 1:
            rep["stale"].append(name)       # the source changed after the question was asked
            continue
        at, to = at[0], to[0]
        before = blocks[at - 1] if at else ""
        after = blocks[at + 1] if at + 1 < len(blocks) else ""
        join = (at and at + 1 < len(blocks) and to not in (at - 1,) and not FORMULA_MARK.fullmatch(before.strip())
                and not BLOCK_START.match(before) and not BLOCK_START.match(after)
                and not re.search(r"[.?!:;]\s*$", before) and re.match(r"\s*[a-z(]", after))
        mark = blocks[at]
        new = []
        for i, b in enumerate(blocks):
            if i == at:
                continue
            if join and i == at + 1:
                new[-1] = new[-1] + " " + b
                if to == at + 1:
                    new.append(mark)
                continue
            new.append(b)
            if i == to and not (join and to == at - 1):
                new.append(mark)
        candidate = "\n\n".join(new) + ("\n" if text.endswith("\n") else "")
        # Verify: apart from the marker, the characters other than whitespace must be the same, and the marker must still occur exactly once
        if (re.sub(r"\s", "", candidate.replace(mark, "")) != re.sub(r"\s", "", text.replace(mark, ""))
                or candidate.count(mark) != 1):
            rep["stale"].append(name)
            continue
        text = candidate
        entry.update(pos_checked=True, moved=True)
        rep["moved"].append(fid)
        if join:
            rep["joined"].append(fid)
    return text, rep


# ---------------------------------------------------------------------------------------------
# Glossary conflict check (glossary-check / glossary-fix)
# ---------------------------------------------------------------------------------------------
# The glossary is built by asking 25 terms at a time separately, so compounds containing the same word get different renderings in different calls
# (1,184 entries for the 315-page book: fine-tuning -> 파인튜닝 / supervised fine-tuning -> 지도 미세조정 / instruction fine-tuning -> 지시 미세 조정).
# The translation followed the glossary 97% of the time, so the glossary's inconsistencies became the text's inconsistencies as they were (2026-12-09).
# This check produces candidates, not verdicts. Whether something was rendered differently because the meaning differs is decided by the model (glossary-check writes question files).
#   A  the same English word rendered as different Korean depending on the entry. kind:
#        head     same English last word, different Korean last word (beam search -> 빔 서치 / tree search -> 트리 탐색)
#        first    same English first word, different Korean first word
#        gram     some entry does not use the Korean piece most of the group uses
#        rest     the pieces left after removing the other words' renderings differ (groups of only two entries)
#        spacing  differs only in spaces or hyphens (강화 학습 / 강화학습)
#        abbr     the abbreviation and the spelled-out form have different renderings
#   B  different English terms that got the same rendering (inference, reasoning -> 추론)
#   C  renderings mixing in Chinese characters or kana
# Measured (two glossaries never seen during development; reference = the groups found by opus and haiku reading the whole glossary): 61 of 71 groups (86%) were produced as candidates.
# Of 187 candidates, 77 overlapped the reference -- the model has to filter out the rest. All 228 planted defects were produced. Evidence: E41.

GC_STOP = set("of the a an and or in on for to with by from as at is via vs non per into over under between than its not".split())
GC_SUFFIX = ("izations", "ization", "isations", "isation", "ations", "ation", "izers", "izer", "ized", "izing", "ize",
          "isms", "ism", "ings", "ing", "ates", "ate", "ed", "ers", "er", "al", "ly", "ive", "ity")
GC_FUNCTION_KO = {"based": "기반", "driven": "기반", "level": "수준", "aware": "인식", "free": "없는"}
GC_PREP = re.compile(r"\b(of|per|for|in|on|with|to|by|from|at|as)\b")   # a term containing a preposition has its word order reversed in Korean
GC_AFFIX = "도성화적형식률력"


def gc_stem(w):
    if w.endswith("ies") and len(w) > 5:
        w = w[:-3] + "y"
    elif w.endswith("s") and not w.endswith("ss") and len(w) > 4:
        w = w[:-1]
    for suf in GC_SUFFIX:          # strip only once -- stripping twice puts generalization and generation in one group
        if w.endswith(suf) and len(w) - len(suf) >= 4:
            w = w[: -len(suf)]
            break
    if w.endswith("e") and len(w) > 5:
        w = w[:-1]
    return w


def gc_en_words(term):
    """English words, with abbreviations in parentheses removed and hyphens treated as word boundaries too."""
    term = re.sub(r"\([^)]*\)", " ", term.lower())
    return [w for w in re.findall(r"[a-z][a-z0-9]*", term.replace("-", " ")) if w not in GC_STOP]


def gc_en_stems(term):
    words = gc_en_words(term)
    out = {gc_stem(w) for w in words if len(w) >= 3}
    for hy in re.findall(r"[a-z]+(?:-[a-z]+)+", term.lower()):   # fine-tuning is also taken as one word
        out.add(gc_stem(hy.replace("-", "")))
    return out


def gc_ko_tokens(ko):
    ko = re.sub(r"\([^)]*\)", " ", ko)
    return [t for t in re.findall(r"[가-힣]+", ko)]


def gc_squash(ko):
    return re.sub(r"[^가-힣]", "", re.sub(r"\([^)]*\)", "", ko))


def gc_ngrams(s, lo=2, hi=6):
    return {s[i:j] for i in range(len(s)) for j in range(i + lo, min(len(s), i + hi) + 1)}


def gc_keeps_english(raw, st):
    return any(gc_stem(w) == st for w in re.findall(r"[a-z]{3,}", raw.lower()))


def gc_cluster(tokens_by_term, relation):
    """Group together what can be seen as the same rendering. If relation(a, b) is true, they are in the same group."""
    groups = []
    for term, tok in tokens_by_term:
        for g in groups:
            if any(relation(tok, t) for _, t in g):
                g.append((term, tok))
                break
        else:
            groups.append([(term, tok)])
    return groups


def gc_same_tail(a, b):
    return a.endswith(b) or b.endswith(a)


def gc_same_head(a, b):
    if a == b:
        return True
    short, long_ = sorted((a, b), key=len)
    return long_.startswith(short) and not (len(long_) == len(short) + 1 and long_[-1] in GC_AFFIX)


def glossary_conflicts(glossary):
    entries = [(en, ko) for en, ko in glossary.items() if isinstance(ko, str)]
    translated = [(en, ko) for en, ko in entries if HANGUL.search(ko)]
    raw = dict(translated)
    sq = {en: gc_squash(ko) for en, ko in translated}
    grams = {en: gc_ngrams(sq[en]) for en, _ in translated}
    by_stem = collections.defaultdict(list)
    for en, _ in translated:
        for st in gc_en_stems(en):
            by_stem[st].append(en)
    gram_total = collections.Counter(g for en in grams for g in grams[en])

    primary = {}
    for st, members in by_stem.items():
        if len(members) < 2:
            continue
        inside = collections.Counter(g for en in members for g in grams[en])
        cands = [(c, len(g), g) for g, c in inside.items() if c >= 2 and c / gram_total[g] >= 0.6]
        if cands:
            primary[st] = max(cands)[2]

    def rest_of(en, st, strict=True):
        """What is left of this entry after removing the other words' renderings. If strict, None when the other words could not all be removed."""
        left = sq[en]
        for w in gc_en_words(en):
            if w in GC_FUNCTION_KO:
                left = left.replace(GC_FUNCTION_KO[w], " ", 1)
        for other in gc_en_stems(en) - {st}:
            if len(other) < 3:
                continue
            if other in primary and primary[other] in left:
                left = left.replace(primary[other], " ", 1)
            elif strict and not any(other == gc_stem(h.replace("-", "")) for h in re.findall(r"[a-z]+(?:-[a-z]+)+", en.lower())):
                return None
        pieces = [p for p in left.split() if p]
        return "".join(pieces) if pieces else None

    found = {}

    def add(st, kind, variants):
        variants = {k: sorted(set(v)) for k, v in variants.items() if v}
        if len(variants) < 2:
            return
        if st not in found:
            found[st] = {"word": st, "kind": kind, "variants": variants}
            return
        # When one word is caught by several rules, merge them into one group (it can diverge at the last word and at the first word as well)
        cur = found[st]
        if kind not in cur["kind"].split("+"):
            cur["kind"] += "+" + kind
        for k, v in variants.items():
            cur["variants"][k] = sorted(set(cur["variants"].get(k, [])) | set(v))

    for st, members in by_stem.items():
        members = [en for en in members if not gc_keeps_english(raw[en], st)]
        if len(members) < 2:
            continue
        # head: English last word <-> Korean last word
        last = [(en, gc_ko_tokens(raw[en])[-1]) for en in members
                if gc_en_words(en) and gc_stem(gc_en_words(en)[-1]) == st and gc_ko_tokens(raw[en]) and not GC_PREP.search(en.lower())
                and not re.search(r"[A-Za-z0-9]\s*$", re.sub(r"\([^)]*\)\s*$", "", raw[en]).strip())]
        g = gc_cluster(last, gc_same_tail)
        if len(g) >= 2:
            add(st, "head", {min((t for _, t in grp), key=len): [e for e, _ in grp] for grp in g})
        # first: English first word <-> Korean first word (among terms of two or more words)
        first = [(en, gc_ko_tokens(raw[en])[0]) for en in members
                 if len(gc_en_words(en)) >= 2 and gc_stem(gc_en_words(en)[0]) == st and len(gc_ko_tokens(raw[en])) >= 2 and not GC_PREP.search(en.lower())
                 and not re.match(r"\s*[A-Za-z0-9]", raw[en])]
        g = gc_cluster(first, gc_same_head)
        if len(g) >= 2:
            add(st, "first", {min((t for _, t in grp), key=len): [e for e, _ in grp] for grp in g})
        # gram: entries that do not use the piece most of them use
        if st in primary:
            key = primary[st]
            variants = collections.defaultdict(list)
            for en in members:
                if key in sq[en]:
                    variants[key].append(en)
                else:
                    r = rest_of(en, st, strict=False)
                    if r and len(r) >= 2:
                        variants[r].append(en)
            add(st, "gram", variants)
            continue        # if there is a common piece, rest is not looked at
        # rest: small groups without a common piece -- a candidate if the remainders share no characters
        rests = [(en, rest_of(en, st)) for en in members]
        rests = [(en, r) for en, r in rests if r and len(r) >= 2]
        if len(rests) >= 2:
            g = gc_cluster(rests, lambda a, b: bool(gc_ngrams(a, 2, 2) & gc_ngrams(b, 2, 2)) or a in b or b in a)
            if len(g) >= 2:
                add(st, "rest", {grp[0][1]: [e for e, _ in grp] for grp in g})

    A = list(found.values())

    # spacing: the same once spaces or hyphens are removed, but written differently (4 or more Hangul characters)
    forms = collections.defaultdict(lambda: collections.defaultdict(set))
    for en, ko in translated:
        toks = re.findall(r"[가-힣]+|[ \-]+|[^가-힣 \-]+", re.sub(r"\([^)]*\)", " ", ko))
        runs, cur = [], []
        for t in toks:
            if HANGUL.match(t) or (re.fullmatch(r"[ \-]+", t) and cur):
                cur.append(t)
            else:
                if cur:
                    runs.append(cur)
                cur = []
        if cur:
            runs.append(cur)
        for run in runs:
            words = [(i, t) for i, t in enumerate(run) if HANGUL.match(t)]
            for a in range(len(words)):
                for b in range(a, min(len(words), a + 3)):
                    seg = run[words[a][0]: words[b][0] + 1]
                    joined = "".join(t for t in seg if HANGUL.match(t))
                    if 3 <= len(joined) <= 12 and len(seg) > 1 or 4 <= len(joined) <= 12:
                        forms[joined]["".join("-" if "-" in t else (" " if t.strip() == "" else t) for t in seg)].add(en)
    spaced_keys = {j for j, f in forms.items() if len(f) >= 2}
    seen = set()
    for joined in sorted(spaced_keys, key=len, reverse=True):
        if any(joined in s for s in seen):
            continue
        seen.add(joined)
        A.append({"word": joined, "kind": "spacing", "variants": {f: sorted(e) for f, e in forms[joined].items()}})

    # abbr: abbreviation and spelled-out form
    def initials(t):
        return "".join(w[0] for w in re.findall(r"[A-Za-z]+", t.replace("-", " "))).lower()

    for en, ko in translated:
        a = re.sub(r"[^A-Za-z]", "", en)
        if en.isupper() or (a.isupper() and 2 <= len(a) <= 6 and len(en) <= 8):
            for full, ko2 in translated:
                if full != en and len(full) > len(en) + 3 and initials(re.sub(r"\([^)]*\)", "", full)) == a.lower() \
                        and gc_squash(ko) and gc_squash(ko2) and gc_squash(ko) != gc_squash(ko2):
                    A.append({"word": en, "kind": "abbr", "variants": {ko: [en], ko2: [full]}})
                    break

    # B: different English terms, same rendering
    def en_key(t):
        return "".join(sorted(gc_stem(w) for w in gc_en_words(t))) or t.lower()

    rev = collections.defaultdict(list)
    for en, ko in translated:
        rev[re.sub(r"\s+", " ", re.sub(r"\([^)]*\)", "", ko).strip())].append(en)
    B = []
    for ko, ens in rev.items():
        reps = {}
        for en in ens:
            reps.setdefault(en_key(en), en)
        reps = list(reps.values())
        reps = [e for e in reps if not any(o != e and initials(re.sub(r"\([^)]*\)", "", o)) == re.sub(r"[^a-z]", "", e.lower()) for o in reps)]
        if len(reps) >= 2:
            B.append({"ko": ko, "terms": reps})
    C = [{"term": en, "ko": ko} for en, ko in entries if re.search(r"[\u4e00-\u9fff\u3040-\u30ff]", ko)]
    return {"A": A, "B": B, "C": C}

GLOSSARY_CHECK_PER_CALL = 15


def write_glossary_check_batches(glossary, conflicts, out_dir, template, kwic=None):
    """Write the conflict candidates as question files, 15 groups each. The model answers only the entries to change, as {English term: new rendering}."""
    groups = []
    for a in conflicts["A"]:
        groups.append({"kind": a["kind"], "word": a["word"],
                       "variants": {k: {t: glossary[t] for t in v} for k, v in a["variants"].items()}})
    for b in conflicts["B"]:
        groups.append({"kind": "same-korean", "word": b["ko"], "variants": {b["ko"]: {t: glossary[t] for t in b["terms"]}}})
    for c in conflicts["C"]:
        groups.append({"kind": "non-hangul", "word": c["term"], "variants": {c["ko"]: {c["term"]: c["ko"]}}})
    names = []
    for k in range(0, len(groups), GLOSSARY_CHECK_PER_CALL):
        name = "c%04d" % (k // GLOSSARY_CHECK_PER_CALL + 1)
        chunk = groups[k:k + GLOSSARY_CHECK_PER_CALL]
        save(os.path.join(out_dir, name + ".in.json"), {"batch": name, "input": chunk})
        if template is not None:
            blocks = []
            for n, g in enumerate(chunk, 1):
                lines = [f"### {n}. [{g['kind']}] {g['word']}"]
                for terms in g["variants"].values():
                    for t, ko in terms.items():
                        line = f"- {json.dumps(t, ensure_ascii=False)} -> {json.dumps(ko, ensure_ascii=False)}"
                        ctx = (kwic or {}).get(t, {}).get("contexts") or []
                        if ctx:      # usage examples are needed to tell whether the meaning is the same (inference and reasoning were both 추론, and the model left them as they were)
                            line += "   | used as: ..." + re.sub(r"\s+", " ", ctx[0]["text"])[:140] + "..."
                        lines.append(line)
                blocks.append("\n".join(lines))
            with open(os.path.join(out_dir, name + ".prompt.txt"), "w", encoding="utf-8") as f:
                f.write(render(template, {"blocks": "\n\n".join(blocks)}))
        names.append(name)
    return names


def apply_glossary_fixes(glossary, out_dir):
    """Terms that were not asked about, empty renderings, and renderings mixing in Chinese characters are not accepted."""
    rep = {"asked": 0, "changed": [], "same": 0, "stray": [], "bad": [], "unparsable": []}
    for path in sorted(glob.glob(os.path.join(out_dir, "c*.in.json"))):
        name = os.path.basename(path)[:-8]
        asked = {t for g in load(path)["input"] for terms in g["variants"].values() for t in terms}
        rep["asked"] += len(asked)
        out = os.path.join(out_dir, name + ".out.json")
        data = parse_model_json(open(out, encoding="utf-8").read()) if os.path.exists(out) and signed(out) else None
        if not isinstance(data, dict):
            rep["unparsable"].append(name)
            continue
        fixes = data.get("fix", data) if isinstance(data.get("fix", data), dict) else {}
        for term, ko in fixes.items():
            if term not in asked or term not in glossary:
                rep["stray"].append(term)
            elif not isinstance(ko, str) or not ko.strip() or re.search(r"[\u4e00-\u9fff\u3040-\u30ff]", ko) \
                    or len(ko) > max(GLOSSARY_VALUE_MAX, 2 * len(glossary[term])):
                rep["bad"].append(term)
            elif ko.strip() == glossary[term]:
                rep["same"] += 1
            else:
                rep["changed"].append((term, glossary[term], ko.strip()))
                glossary[term] = ko.strip()
    return rep


# ---------------------------------------------------------------------------------------------
# Style -- collects only sentences ending in polite style (`합니다`체), sends them 10 at a time, receives "number:sentence" lines
# ---------------------------------------------------------------------------------------------

STYLE_PER_CALL = 10  # tr-agent T-027: 10 sentences at a time, temperature 0, reasoning off
STYLE_LINE = re.compile(r"^\s*(\d+)\s*:\s?(.*)$")


def style_targets(doc):
    """tr-agent sent all target prose and damaged 2-4% of sentences that were already correct. Here only sentences ending in
    polite style are sent ([designed only], not measured)."""
    out = []
    for uid in doc["order"]:
        unit = doc["units"][uid]
        if unit["ko"] and unit["kind"] in ("sent", "quote", "item") and "\n" not in unit["ko"] \
                and ends_sentence(unmask(unit["en"], unit["masks"])[0]) and FORMAL_END.search(unit["ko"].strip()):
            out.append(uid)
    return out


def write_style_batches(doc, out_dir, template):
    targets = style_targets(doc)
    names = []
    for k in range(0, len(targets), STYLE_PER_CALL):
        name = "s%04d" % (k // STYLE_PER_CALL + 1)
        ids = targets[k:k + STYLE_PER_CALL]
        lines = {str(n + 1): remask(doc["units"][u]) for n, u in enumerate(ids)}
        save(os.path.join(out_dir, name + ".in.json"), {"batch": name, "input": lines, "ids": dict(zip(lines, ids))})
        if template is not None:
            sentences = "\n".join(f"{n}:{t}" for n, t in lines.items())
            with open(os.path.join(out_dir, name + ".prompt.txt"), "w", encoding="utf-8") as f:
                f.write(render(template, {"sentences": sentences}))
        names.append(name)
    return names


def parse_style_output(raw):
    data = parse_model_json(raw)
    if data is not None:
        return {str(k): v for k, v in data.items() if isinstance(v, str)}
    return {m.group(1): m.group(2) for m in (STYLE_LINE.match(line) for line in raw.splitlines()) if m}


def merge_style(doc, out_dir):
    """Replace only lines whose number matches and that are not empty. With no answer or a missing line, the original sentence stays (same as tr-agent)."""
    rep = {"changed": 0, "same": 0, "kept": 0, "missing_out": []}
    for path in sorted(glob.glob(os.path.join(out_dir, "s*.in.json"))):
        batch = load(path)
        out = path[:-8] + ".out.json"
        if not os.path.exists(out) or not signed(out):
            rep["missing_out"].append(batch["batch"])
            continue
        lines = parse_style_output(open(out, encoding="utf-8").read())
        for n, uid in batch["ids"].items():
            unit = doc["units"][uid]
            new, lost = unmask(lines.get(n, ""), unit["masks"])
            if not new.strip() or lost:
                rep["kept"] += 1
            elif new.strip() == unit["ko"].strip():
                rep["same"] += 1
            else:
                unit.setdefault("history", []).append({"ko": unit["ko"], "by": "style"})
                unit["ko"] = new.strip()
                rep["changed"] += 1
    return rep


# ---------------------------------------------------------------------------------------------
# selftest
# ---------------------------------------------------------------------------------------------

FIXTURE = """# 1 Introduction

Large language models (LLMs) translate text. They were trained on data
that spans many domains, see Fig. 3 for details. The model emits <|endoftext|> at
the end of a sequence and keeps {{name}} as it is.

## 1.1 Agent Definition

- An agent observes the environment and
  chooses an action.
- 2. A second item with `run_agent()` inside.

> A quoted sentence that wraps
> across two lines. Another one here.

```python
def run_agent(env):
    return env.step()
```

| Goals | Tasks | create_image |
|---|---|---|
| Reach the target | Plan the route | 42 |

![Figure 1](images/fig1.png)

<!-- image -->

Visit https://example.com/docs for the full guide.
"""


def write_out(directory, name, data):
    """Imitate model output. A string is written as is (output with a fence or leading text)."""
    with open(os.path.join(directory, name + ".out.json"), "w", encoding="utf-8") as f:
        f.write(data if isinstance(data, str) else json.dumps(data, ensure_ascii=False))


def selftest_review(doc, tdir, expect):
    """One review cycle: approve + patch, a reject with a high score (not accepted), reject -> translate again -> reject again -> reviewer translation."""
    with tempfile.TemporaryDirectory() as rdir:
        plan = write_review_batches(doc, rdir, 300, {}, {}, None)
        expect(len(plan) >= 3, f"at least three review batches: {len(plan)}")
        patched_id = plan[0][0]
        write_out(rdir, "r0001", {"decision": "PATCH", "score": 4, "cause": "translation",
                                  "patches": {patched_id: "고친 문장이다."}})
        write_out(rdir, "r0002", {"decision": "FEEDBACK", "score": 5, "cause": "translation", "feedback": "오타 하나"})
        write_out(rdir, "r0003", "```json\n" + json.dumps({"decision": "REJECT", "score": 2, "cause": "source",
                                                          "feedback": "의미가 틀렸다"}) + "\n```")
        for k in range(3, len(plan)):
            write_out(rdir, "r%04d" % (k + 1), {"decision": "APPROVED", "score": 5})
        rep = apply_review(doc, rdir)
        expect(rep["patched"] == [patched_id], f"applies patches: {rep['patched']}")
        expect([k["batch"] for k in rep["kept"]] == ["r0002"], f"a reject with score 5 is not accepted: {rep['kept']}")
        expect(rep["source"] == ["r0003"] and rep["rejected"] == plan[2], f"counts rejects and source causes: {rep}")
        expect(all(doc["units"][u]["ko"] is None for u in plan[2]), "rejected units have their translation emptied")
        merge(doc, tdir)
        expect(all(doc["units"][u]["ko"] is None for u in plan[2]), "merge before the next round does not refill rejected translations")
        write_out(rdir, "r9999", {"verdict": "ok"})
        save(os.path.join(rdir, "r9999.in.json"), {"batch": "r9999", "input": {
            plan[1][0]: {"en": doc["units"][plan[1][0]]["en"], "ko": remask(doc["units"][plan[1][0]])}}})
        expect(apply_review(doc, rdir)["unknown"] == ["r9999"], "review output without a verdict does not count as approval")
        os.remove(os.path.join(rdir, "r9999.in.json"))
        os.remove(os.path.join(rdir, "r9999.out.json"))
        target = plan[1][0]
        for name, change in (("r9997", {"en": "Some other sentence."}), ("r9998", {"ko": "다른 번역이다."})):
            asked = {"en": doc["units"][target]["en"], "ko": remask(doc["units"][target])}
            asked.update(change)
            save(os.path.join(rdir, name + ".in.json"), {"batch": name, "input": {target: asked}})
            write_out(rdir, name, {"decision": "PATCH", "score": 4, "patches": {target: "옛 판정의 수정이다."}})
        before = doc["units"][target]["ko"]
        stale_rep = apply_review(doc, rdir)
        expect(stale_rep["stale"] == ["r9997", "r9998"] and doc["units"][target]["ko"] == before,
               f"an old review whose source or translation differs from the current one is not applied: {stale_rep['stale']}")
        for name in ("r9997", "r9998"):
            os.remove(os.path.join(rdir, name + ".in.json"))
            os.remove(os.path.join(rdir, name + ".out.json"))
        expect(apply_review(doc, rdir)["approved"] == 0, "the same review output is not applied twice")
        with tempfile.TemporaryDirectory() as rdir2:    # the same name (r0001) in a different folder is a different review
            for u in plan[1][:1]:
                doc["units"][u]["reviewed"] = False
            plan2 = write_review_batches(doc, rdir2, 300, {}, {}, None)
            write_out(rdir2, "r0001", {"decision": "APPROVED", "score": 5})
            expect(plan2 and apply_review(doc, rdir2)["approved"] == 1, "r0001 in a different folder is not skipped as \"already applied\"")
        for rnd, verdict in ((2, "REJECT"), (3, None)):
            todo = [u for u in doc["order"] if doc["units"][u]["ko"] is None]
            rescue = rnd == 3
            name = ("g%02d_x0001" if rescue else "g%02d_0001") % next_round(tdir)
            write_batch(tdir, name, doc, todo, {}, {}, None)
            write_out(tdir, name, {u: "다시 번역한 문장이다." for u in todo})
            merge(doc, tdir)
            expect(all(doc["units"][u]["ko"] == "다시 번역한 문장이다." for u in todo), f"{name} fills the empty units")
            expect(doc["units"][patched_id]["ko"] == "고친 문장이다.", "an earlier round's answer does not undo a sentence patched in review")
            if verdict:
                again = write_review_batches(doc, rdir, 300, {}, {}, None)
                expect(sorted(sum(again, [])) == sorted(todo), f"only retranslated units are reviewed again: {again}")
                first = len(glob.glob(os.path.join(rdir, "r*.in.json"))) - len(again)
                for k in range(len(again)):
                    write_out(rdir, "r%04d" % (first + k + 1), {"decision": verdict, "score": 1, "feedback": "또 틀렸다"})
                expect(apply_review(doc, rdir)["rescue"] == todo, "the second reject hands the units to reviewer translation")
        expect(all(doc["units"][u].get("author") == "reviewer" and doc["units"][u]["reviewed"] for u in plan[2]),
               "reviewer translations keep author=reviewer and are not reviewed again")


def selftest_glossary_style(doc, expect):
    with tempfile.TemporaryDirectory() as kdir:
        names = write_keyword_batches(doc, kdir, "{text}", window=300)
        expect(len(names) >= 2, f"splits into windows: {names}")
        write_out(kdir, "k0001", 'Terms: ["agents", "LLM"]')
        write_out(kdir, "k0002", '["llm", "Fig"]')
        terms, unparsable = merge_keywords(kdir)
        expect(terms == ["agents", "LLM", "Fig"] and unparsable == names[2:], f"combines the answers of the windows: {terms} {unparsable}")
    with tempfile.TemporaryDirectory() as gdir:
        found, absent = kwic(doc, ["agents", "zebra crossing"])
        expect(list(found) == ["agents"] and absent == ["zebra crossing"], f"filters out terms absent from the text: {absent}")
        write_glossary_batches(found, gdir, "{blocks}")
        expect("### agents" in open(os.path.join(gdir, "t0001.prompt.txt"), encoding="utf-8").read(), "fills the usage examples into the template")
        write_out(gdir, "t0001", {"agents": {"ko": "에이전트", "polysemy": False}, "made": {"ko": "만듦"}})
        glossary, rep = merge_glossary(gdir)
        expect(glossary == {"agents": "에이전트"} and rep["stray"] == ["made"], f"collects the glossary answers: {glossary} {rep}")
    with tempfile.TemporaryDirectory() as sdir:
        uid = next(u for u in doc["order"] if doc["units"][u]["kind"] == "sent" and not doc["units"][u]["masks"])
        doc["units"][uid]["ko"] = "테스트 문장입니다."
        write_style_batches(doc, sdir, "{sentences}")
        batch = load(os.path.join(sdir, "s0001.in.json"))
        expect(list(batch["ids"].values()) == [uid], f"sends only sentences ending in polite style: {batch['ids']}")
        write_out(sdir, "s0001", "1:테스트 문장이다.\n")
        rep = merge_style(doc, sdir)
        expect(rep["changed"] == 1 and doc["units"][uid]["ko"] == "테스트 문장이다.", f"applies the style correction: {rep}")


def selftest_signed(expect):
    """Provenance stamp: an answer without a stamp, an answer to a different prompt, and an answer edited after it was received are not used."""
    global ALLOW_UNSIGNED
    was, ALLOW_UNSIGNED = ALLOW_UNSIGNED, False
    try:
        with tempfile.TemporaryDirectory() as d:
            base = os.path.join(d, "b0001")
            with open(base + ".prompt.txt", "w", encoding="utf-8") as f:
                f.write("prompt")
            with open(base + ".out.json", "w", encoding="utf-8") as f:
                f.write('{"u00001": "answer"}')
            del UNSIGNED[:]
            expect(not signed(base + ".out.json") and UNSIGNED == ["b0001"], "an answer without a provenance stamp is not used")
            save(base + ".out.meta.json", {"prompt_sha256": file_sha256(base + ".prompt.txt"),
                                           "out_sha256": file_sha256(base + ".out.json")})
            expect(signed(base + ".out.json"), "an answer stamped by the calling tool is used")
            with open(base + ".out.json", "w", encoding="utf-8") as f:
                f.write('{"u00001": "edited answer"}')
            expect(not signed(base + ".out.json"), "an answer edited after it was received is not used")
            save(base + ".out.meta.json", {"prompt_sha256": "0" * 64, "out_sha256": file_sha256(base + ".out.json")})
            expect(not signed(base + ".out.json"), "an answer to a different prompt is not used")
        got = parse_model_json('```json\n{"u1": "trec\\_coarse split", "u2": "line\\nbreak \\"quote\\""}\n```')
        expect(got == {"u1": "trec\\_coarse split", "u2": 'line\nbreak "quote"'},
               f"an answer with an invalid escape (\\_) is read with the backslash kept, and valid escapes are left alone: {got}")
    finally:
        ALLOW_UNSIGNED = was
        del UNSIGNED[:]


def selftest_despace(expect):
    """Converter spaces: join what should be joined; leave sentence boundaries, code and math alone."""
    cases = [
        ("at https://github . com/a/rlm . Next", "at https://github.com/a/rlm. Next"),
        ("URL https://github . com/ anomalyco/opencode .", "URL https://github.com/anomalyco/opencode."),
        ("https: //arxiv . org/abs/ 2412 . 15204 .", "https://arxiv.org/abs/2412.15204."),
        ("https://arxiv . org/pdf/2310.00785 . pdf .", "https://arxiv.org/pdf/2310.00785.pdf."),
        ("Visit https://example.com . then we", "Visit https://example.com. then we"),
        ("go to https://a.com/ and more", "go to https://a.com/ and more"),
        ("the ( RLM ) model , RLM-Qwen3-8B , ok .", "the (RLM) model, RLM-Qwen3-8B, ok."),
        ("a@mit . edu", "a@mit.edu"),
        ("keep `a , b ( x )` and $x , y$ .", "keep `a , b ( x )` and $x , y$."),
        ("wait . . . and | . | and a : b", "wait . . . and | . | and a : b"),
    ]
    for src, want in cases:
        got = despace_line(src, {})
        expect(got == want, f"despace: {src!r} -> {got!r} (wanted {want!r})")
    ko = despace_line("P 가 주어지면 M 의 값 . https://a.com/rlm 에서 본다 .", {}, korean=True)
    expect(ko == "P가 주어지면 M의 값. https://a.com/rlm 에서 본다.", f"despace particles: a particle after a URL is not attached: {ko!r}")
    ko = despace_line("이는 a) 이 모델과 (b) 이 값과 f(x) 가 다르다.", {}, korean=True)
    expect(ko == "이는 a) 이 모델과 (b) 이 값과 f(x)가 다르다.", f"despace particles: a word after an enumeration marker is not attached: {ko!r}")
    ko = despace_line("식 (1) 은 그림 (a) 는 모델 (M) 의 단계 2) 에서 (3) 이 성능 함수", {}, korean=True)
    expect(ko == "식 (1)은 그림 (a)는 모델 (M)의 단계 2)에서 (3) 이 성능 함수", f"despace particles: after an enumeration marker, particles other than 「이」 are still attached: {ko!r}")
    md = "x ( a ) .\n```\ncode ( a ) .\n```\n$$\nx , y\n$$\ny ."
    out = despace_markdown(md, {})
    expect(out == "x (a).\n```\ncode ( a ) .\n```\n$$\nx , y\n$$\ny.", f"despace: fenced and math blocks are left as they are: {out!r}")
    expect(same_but_spaces(md, out) and not same_but_spaces("a_b", "ab"), "despace verification: notices when characters other than spaces change")


def selftest_checks_added(expect):
    """Added on 2026-12-09: trailing JSON, review keys, citations, English residue, conversion numbers, stand-alone term candidates, spaces in percentages."""
    got = parse_model_json('I compared {"a": 1} and decided.\n\n{"decision": "APPROVED", "score": 5}')
    expect(got == {"decision": "APPROVED", "score": 5}, f"reads JSON that comes after prose: {got}")
    expect(citations("as in Press et al. [2022] and [Gu et al., 2022, Sun and Wu, 2025]; In March, 2020 we") ==
           [("Press", "2022"), ("Gu", "2022"), ("Sun", "2025")], f"counts citations: {citations('as in Press et al. [2022] and [Gu et al., 2022, Sun and Wu, 2025]; In March, 2020 we')}")
    rows = check_pair("This follows Press et al. [2022] closely.", "이는 앞선 연구를 따른다.", None)
    expect(any(r[1] == "citation" for r in rows), f"notices when a citation is dropped in translation: {rows}")
    expect(not any(r[1] == "citation" for r in check_pair("This follows Press et al. [2022].", "이는 Press et al. [2022]를 따른다.", None)),
           "does not flag when the citation is there")
    left = english_residue("a general inference framework that recursively calls the `rlm_query` function",
                           "general 추론 framework 를 recursively 호출하는 `rlm_query` function")
    expect(left == ["general", "framework", "recursively", "function"], f"counts English words left over (code excluded): {left}")
    expect(english_residue("the Claude Code baseline", "Claude Code 베이스라인") == [], "proper names are not counted")
    missing = convert_missing_numbers("| a | 38.7 | 26.0 |\n\nThe gain is 28 . 3% here. See (4.3).",
                                      [(7, "GPT-5 (base)   38.7 26.0 37.0\n4.2 Instruction Alignment\nThe gain is 28.3% here.\nx = y (4.3)")])
    expect([m[0] for m in missing] == ["37.0"] and missing[0][2][0][0] == 7, f"reports table values dropped in conversion, with the page (equation numbers and section headings excluded): {missing}")
    expect(despace_line("up 28 . 3% and 5 . 2 % but 3 . Next", {}) == "up 28.3% and 5.2 % but 3. Next", f"joins only the decimal-point spaces of percentages: {despace_line('up 28 . 3% and 5 . 2 % but 3 . Next', {})!r}")
    doc = Segmenter(MASK_PATTERNS).run("The task is hard. Each task has a task id. A task may fail. Tasks differ. One task per user.")
    heads = keyword_heads(["downstream tasks", "cloze task", "planning tasks", "fine-tuning", "long-context LLM", "context window"], doc)
    expect([h[0] for h in heads] == ["task"], f"offers the last word of several compounds as a stand-alone term candidate: {heads}")
    expect(keyword_heads(["downstream tasks", "cloze task", "planning tasks", "task"], doc) == [], "does not add it if a stand-alone entry already exists")
    # Inline math -- finding spans, comparing characters, inserting
    line = "The policy log π θ ( a t | s t ), given state s t. We set (e.g., R t = 2 ) here. It is a d -dimensional vector and the k -th item of $x , y$."
    got = [sp[2] for sp in inline_math_spans(line)]
    expect(got == ["log π θ ( a t | s t )", "s t", "R t = 2", "a d"], f"inline math spans: {got}")
    expect(inline_math_spans("An ordinary sentence with a word, (a) list and Section 4.") == [], "no spans in an ordinary sentence")
    expect(check_inline_latex(r"\log \pi_\theta(a_t \mid s_t)", "log π θ ( a t | s t )") == [], "LaTeX with the same characters is accepted")
    expect(any("differs from the span's characters" in w for w in check_inline_latex(r"\pi_\theta(a_t \mid s_{t+1})", "π θ ( a t | s t )")), "LaTeX with added characters is not accepted")
    expect(check_inline_latex("d", "a d") == ["article"], "an answer leaving out the article a at the start of the span is accepted with the span shortened")
    expect(parse_inline_answer("```text\n1: \\pi_\\theta\n2: SKIP\n3: $a_t$\n```") == {1: "\\pi_\\theta", 2: "SKIP", 3: "a_t"}, "reads inline math answers")
    index = {"order": ["m0001"], "groups": {"m0001": {"line": 0, "spans": [
        {"n": 1, "start": 11, "end": 32, "text": "log π θ ( a t | s t )", "latex": r"\log \pi_\theta(a_t \mid s_t)", "status": "ok", "why": []},
        {"n": 2, "start": line.index("s t."), "end": line.index("s t.") + 3, "text": "s t", "latex": None, "status": "skip", "why": []}]}}}
    expect(any("brackets" in w for w in check_inline_latex(r"\partial \theta_t", ") ∂θ t")), "LaTeX that dropped a bracket of the span is not accepted")
    expect(check_inline_latex(r"\left(\frac{1}{d}\right) \{x_1\}", "( 1 d ) { x 1 }") == [], "\\left( and \\{ are counted as brackets")
    expect([sp[2] for sp in inline_math_spans("each sample ( x , y ˆ θ + ) , x is drawn")] == ["( x , y ˆ θ + ) , x"], "a span is not broken at a detached accent mark")
    got = [sp[2] for sp in inline_math_spans("The term ∂L θ t ( D mini ) ∂θ t is the gradient and r ( x, y k is cut.")]
    expect(got == ["∂L θ t ( D mini ) ∂θ t"], f"a short word inside an open bracket goes into the span, and a span with unpaired brackets is not produced: {got}")
    got = [sp[2] for sp in inline_math_spans("- Value Function ( V ω (·) where ω denotes the parameters).")]
    expect(got == ["V ω (·)"], f"words inside the sentence's own brackets are not put into the formula: {got}")
    got = [sp[2] for sp in inline_math_spans("we set γ = 0 . 9 and Q ∗ ( s, a ) = 1 with y t ≈ G t : t +1 and γ = 0.99, where Adv π ( s, a ) = 1 holds")]
    expect(got == ["γ = 0 . 9", "Q ∗ ( s, a ) = 1", "y t ≈ G t : t +1", "γ = 0.99", "Adv π ( s, a ) = 1"], f"a span is not broken at a decimal point, colon or asterisk, and a short capitalized name before math goes into the span: {got}")
    expect(inline_math_spans("as shown in Figure 5.5 (c-d) and Section 2 . 3 above") == [], "reference numbers are not spans")
    got = [sp[2] for sp in inline_math_spans("the policy is good and = 1 : A while ≥ V π holds")]
    expect(got == [], f"fragments starting with an operator are not produced: {got}")
    expect(check_inline_latex(r"\gamma = 0.9", "γ = 0 . 9") == [], "accepts the answer for a span containing a decimal")
    expect(despace_line("we set γ = 0 . 9 here , and stop .", {}) == "we set γ = 0 . 9 here, and stop.", f"the space before a decimal point is not removed: {despace_line('we set γ = 0 . 9 here , and stop .', {})!r}")
    sdoc = Segmenter(MASK_PATTERNS).run("Text here.\n\n<sup>3</sup> This footnote is a full sentence.\n\n<div>\nThis block holds a long English sentence that nobody will ever translate.\n</div>")
    expect(len(sdoc["order"]) == 2 and [a for a, _ in prose_in_assets(sdoc)] == ["a0001"], f"<sup> at the start of a line is a paragraph, and an HTML block containing English sentences is reported: {sdoc['order']} {prose_in_assets(sdoc)}")
    gdoc = Segmenter(MASK_PATTERNS).run("It is $\\gamma \\max_a Q$ here. " * 8 + "Each reward is new. " * 7)
    expect([w for w, _, _ in frequent_words([], gdoc)] == ["reward"], f"commands inside inline math are not counted as words: {[w for w, _, _ in frequent_words([], gdoc)]}")
    got = [sp[2] for sp in inline_math_spans("so a t = µ θ ( s t ), and GAE ( r 1: T, v 1: T, γ, λ ) is used")]
    expect(got == ["a t = µ θ ( s t )", "( r 1: T, v 1: T, γ, λ )"], f"mu as the micro sign, and a range colon attached on the left: {got}")
    expect(check_inline_latex(r"\boldsymbol{a}^{\top} \nabla_{\theta}", "a T ∇ θ") == [], "the transpose sign is counted as the letter T")
    jc = {}
    got = despace_line("$V_k$은 크고 $x_n$는 작다. $s'$를 $\\pi_\\theta$을 따라 $x_1$로, $x_3$로, $\\theta_{\\text{ref}}$을 쓴다. $f(x)$ 와 $\\epsilon$와 같다.", jc, korean=True)
    expect(got == "$V_k$는 크고 $x_n$은 작다. $s'$을 $\\pi_\\theta$를 따라 $x_1$로, $x_3$으로, $\\theta_{\\text{ref}}$을 쓴다. $f(x)$와 $\\epsilon$과 같다." and jc.get("math-josa") == 6,
           f"a particle after math is matched to the final consonant of the last symbol (left alone if it ends in a word): {got!r} {jc}")
    expect([math_final(x) for x in ("$\\gamma^t$", "$V^*$", "$\\frac{a}{b}$", "$\\max$", "$x_n$", "$\\ell$", "$\\gamma = 0.9$")] == [None, "", None, None, "x", "ㄹ", ""],
           "math ending in a superscript, a fraction or a word is reported as having an unknown final consonant")
    rows = [True] * 3 + [False] * 5 + [True] * 20 + [False] * 6 + [True] * 12 + [False] * 5 + [True] * 4
    expect(edge_trim(rows, gap=4, pad=2) == (6, 48), f"trims the bands touching the top and bottom edges of the image: {edge_trim(rows, gap=4, pad=2)}")
    sides = [False] * 34 + [True] * 12 + [False] * 9
    expect(edge_trim(rows, gap=4, pad=2, side_rows=sides) == (6, 30), f"also trims a body-text line cut at the sides, inside a band touching the edge: {edge_trim(rows, gap=4, pad=2, side_rows=sides)}")
    expect(edge_trim([False] * 4 + [True] * 10 + [False] * 6 + [True] * 8 + [False] * 4, side_rows=[True] * 32) is None, "without a band touching the top or bottom edge, touching a side alone does not trim")
    expect(edge_trim([False] * 4 + [True] * 10 + [False] * 4) is None and edge_trim([True] * 10) is None, "leaves the image as is if no band touches the edge or no band would be left")
    tall = [False] * 3 + [True] * 30 + [False] * 6 + [True] * 50
    expect(edge_trim(tall) is None, "a tall band with empty sides is a line of the formula and is not trimmed, even if it touches the edge")
    expect(read_pgm(b"P5\n# c\n3 2\n255\n" + bytes([0, 255, 255, 255, 255, 255])) == (3, 2, bytes([0, 255, 255, 255, 255, 255])), "reads PGM")
    expect(any("body-text sentence" in w for w in check_latex(r"V(s) = 1 \\text{error. Applying the Bellman operator to a state is called} \\tag{2.6}", "V ( s ) = 1 (2.6)")), "an answer that rendered a body-text sentence caught in the image is not accepted")
    expect(not any("body-text sentence" in w for w in check_latex(r"x = 1 \\text{ if } y > 0 \\text{ and otherwise zero} \\tag{2.6}", "x = 1 if y > 0 and otherwise zero (2.6)")), "words that are in the text layer are not taken as a body-text sentence")
    new, done = apply_inline(line, index)
    expect(done == 1 and new.startswith(r"The policy $\log \pi_\theta(a_t \mid s_t)$, given state s t. We set"), f"inserts only accepted spans: {new!r}")
    index["groups"]["m0001"]["spans"][0]["start"] = 10
    expect(apply_inline(line, index)[0] is None, "does not insert if the source has changed")
    expect([n for _, n, _ in check_pair("We use $a_t$ here.", "여기서 $a\\_t$ 를 쓴다.", None)].count("inline-math") == 1, "catches a translation that altered inline math")
    expect("inline-math" not in [n for _, n, _ in check_pair("We use $a_t$ here.", "여기서 $a_t$ 를 쓴다.", None)], "does not flag inline math left unchanged")
    mdoc = Segmenter(MASK_PATTERNS).run("The policy $\\pi_\\theta(a_t \\mid s_t)$ costs $1.50 - $2.75 per call.")
    munit = mdoc["units"][mdoc["order"][0]]
    expect(list(munit["masks"].values()) == ["$\\pi_\\theta(a_t \\mid s_t)$"] and "\\pi" not in munit["en"], f"inline math is masked before sending (money is not): {munit}")
    expect(INLINE_MATH.findall("It costs $1.50 - $2.75 per call, or $x$ and $a_t + 1$.") == ["$x$", "$a_t + 1$"], f"money is not math: {INLINE_MATH.findall('It costs $1.50 - $2.75 per call, or $x$ and $a_t + 1$.')}")
    fdoc2 = Segmenter(MASK_PATTERNS).run("RLMs are new. " * 7 + "The Baseline differs. " + "Each baseline is new. " * 6)
    expect([w for w, _, _ in frequent_words(["RLM"], fdoc2)] == ["baseline"], f"the plural of a stand-alone entry is not produced, and a sentence-initial capital is lowercased: {[w for w, _, _ in frequent_words(['RLM'], fdoc2)]}")
    # Frequent words with no stand-alone entry -- occurrences inside compounds are not counted, and only the chosen ones are added
    fdoc = Segmenter(MASK_PATTERNS).run("\n\n".join(["Each task has a reward model. The task is hard, and reinforcement learning helps the task."] * 4
                              + ["A parameter is tuned. Parameters of the task differ."] * 3))
    freq = frequent_words(["reinforcement learning", "reward model", "parameter"], fdoc, per_10k=8.0, min_count=6)
    expect([w for w, _, _ in freq][:1] == ["task"] and freq[0][1] == 15, f"produces frequent stand-alone words with their counts: {[(w, n) for w, n, _ in freq]}")
    expect(not {"learning", "reward", "model", "parameter", "parameters", "the", "each"} & {w for w, _, _ in freq},
           f"words inside compounds, words with a stand-alone entry, and function words are not produced: {[w for w, _, _ in freq]}")
    with tempfile.TemporaryDirectory() as tmp:
        write_frequent_batches([("task", 15, []), ("hard", 6, [])], tmp, "{blocks}")
        answer = '{"terms": ["Task", "policy"]}'
        with open(os.path.join(tmp, "q0001.out.json"), "w", encoding="utf-8") as f:
            f.write(answer)
        fterms = ["reward model"]
        frep = merge_frequent(fterms, tmp)
        expect(fterms == ["reward model", "task"] and frep["stray"] == ["policy"], f"adds only the chosen words and does not accept words that were not asked about: {fterms} {frep}")


def selftest_formula(expect):
    """Formulas: take the LaTeX out of the answer, catch the defects code can see, and put only reviewed ones into the source."""
    expect(clean_latex('{"latex": "a^2 \\\\tag{1.1}"}') == "a^2 \\tag{1.1}", "formula: takes the LaTeX out of a JSON answer")
    expect(clean_latex("```latex\n\\begin{aligned}\n a &= \\frac{1}{2} \\\\\n b &= \\theta\n\\end{aligned} \\tag{2.1}\n```")
           == "\\begin{aligned} a &= \\frac{1}{2} \\\\ b &= \\theta \\end{aligned} \\tag{2.1}", "formula: takes the LaTeX of a fenced block as is (backslashes untouched)")
    expect(clean_latex('{"latex": "\\frac{a}{b} \\theta \\tag{1}"}') is None,
           "formula: an answer where reading the JSON turned \\frac, \\theta into control characters is not accepted")
    got = parse_formula_review("DECISION: PATCH\nWHY: superscript, not subscript\n```latex\nx^k \\tag{6.6}\n```")
    expect(got == {"decision": "PATCH", "why": "superscript, not subscript", "latex": "x^k \\tag{6.6}"}, f"formula: reads a review answer (decision line + fenced block): {got}")
    expect(parse_formula_review("DECISION: APPROVED\nWHY: matches")["decision"] == "APPROVED"
           and parse_formula_review('{"decision": "REJECT", "why": "not an equation"}')["decision"] == "REJECT", "formula: reads approvals and old-style review answers too")
    expect(any("control characters" in w for w in check_latex("a \x0crac{1}{2}", "")), "formula: a formula containing control characters is not accepted")
    expect(any("& outside" in w for w in check_latex("r &= \\mathrm{Reward}(x, y), \\tag{4.33}", "r = Reward(x, y) (4.33)"))
           and not any("& outside" in w for w in check_latex("\\begin{aligned} a &= b \\\\ &= c \\end{aligned} \\tag{1.1}", "a = b = c (1.1)"))
           and not any("& outside" in w for w in check_latex("a \\& b", "a & b")), "formula: catches the alignment mark & outside an environment")
    expect(clean_latex("```latex\n$$\nx_i\n$$\n```") == "x_i", "formula: also reads bare LaTeX wrapped in a fence and $$")
    expect(clean_latex('{"latex": "\\frac{a}{b} \\, c \\tag{1}"') is None and clean_latex('{"latex": "a \\_ \\q b" "x"}') is None,
           "formula: an answer that tried to be JSON and broke is not accepted as a formula (counted as unreadable)")
    raw = "\\[\n\\begin{split}\na&\\ =\\ b\\\\\n&\\ =\\ c,\\qquad\\quad(4.22)\n\\end{split}\n\\]"
    got = normalize_latex(raw, "a = b = c , (4.22)")
    expect(check_latex(raw, "a = b = c , (4.22)") != [] and "\\tag{4.22}" in got and "split" not in got and "(4.22)" not in got.replace("\\tag{4.22}", "")
           and not any(w.startswith("error:") for w in check_latex(got, "a = b = c , (4.22)")),
           f"formula: a library answer (\\[ \\], split, the number written as characters) passes the code checks once normalized: {got}")
    expect(normalize_latex("{\\bf x} = y \\eqno", "x = y") == "\\mathbf{x} = y", "formula: normalization replaces old font commands and \\eqno, and attaches no \\tag when there is no number")
    idx = {"order": ["f0001", "f0002", "f0003"], "formulas": {
        "f0001": {"id": "f0001", "text_layer": "a = b (1.1)", "image": "f0001.png", "latex": None, "why": [], "reviewed": False, "status": "new"},
        "f0002": {"id": "f0002", "text_layer": "x k", "image": "f0002.png", "latex": "x_k", "why": [], "reviewed": True, "status": "ok"},
        "f0003": {"id": "f0003", "text_layer": "y = z (1.2)", "image": "f0003.png", "latex": None, "why": [], "reviewed": False, "status": "new"}}}
    rep = merge_formula_ocr(idx, {"f0001": {"latex": "a = b \\qquad (1.1)"}, "f0002": "WRONG", "f0003": "y = z }"}, "TexTeller")
    expect(idx["formulas"]["f0001"]["latex"] == "a = b \\tag{1.1}" and idx["formulas"]["f0001"]["by"] == "TexTeller" and not idx["formulas"]["f0001"]["reviewed"]
           and idx["formulas"]["f0002"]["latex"] == "x_k" and rep["error"] == ["f0003"],
           f"formula: library answers are normalized and stored but left unreviewed, reviewed formulas are not touched, and broken answers are not accepted: {rep}")
    layer = "ˆ a sc = arg max a ∈ A ∑ N k =1 1 (Extract(ˆ y k ) = a ) , (6.6)"
    good = "\\hat{a}_{sc} = \\arg\\max_{a\\in A}\\sum_{k=1}^{N}\\mathbb{1}(\\mathrm{Extract}(\\hat{\\mathbf{y}}^k)=a), \\tag{6.6}"
    expect(check_latex(good, layer) == [], f"formula: a correct formula passes: {check_latex(good, layer)}")
    expect(any("number" in w for w in check_latex(good.replace("6.6", "6.7"), layer)), "formula: notices a different equation number")
    expect(any(w.startswith("error:") for w in check_latex(good + "}", layer)), "formula: unpaired braces are not accepted")
    expect(any("Extract" in w for w in check_latex(good.replace("\\mathrm{Extract}", "f"), layer)), "formula: notices a missing word from the text layer")
    expect(check_latex("\\theta + 1", "θ + 1 /circledot") == [], "formula: glyph names (/circledot) are not counted as missing symbols")
    index = {"order": ["f0001", "f0002", "f0003"], "formulas": {
        "f0001": {"id": "f0001", "text_layer": "a = b (1.1)", "image": "f0001.png", "latex": "a = b \\tag{1.1}", "why": [], "reviewed": False, "status": "ok"},
        "f0002": {"id": "f0002", "text_layer": "x k", "image": "f0002.png", "latex": "x_k", "why": [], "reviewed": False, "status": "ok"},
        "f0003": {"id": "f0003", "text_layer": "y", "image": "f0003.png", "latex": "y", "why": [], "reviewed": False, "status": "ok"}}}
    with tempfile.TemporaryDirectory() as src, tempfile.TemporaryDirectory() as rdir:
        names = write_formula_review_batches(index, src, rdir, "{latex}|{text_layer}|{flags}")
        expect(names == ["r0001", "r0002", "r0003"] and os.path.exists(os.path.join(rdir, "r0001.prompt.files")), "formula: one review question per formula, with the image listed")
        write_out(rdir, "r0001", {"decision": "APPROVED"})
        write_out(rdir, "r0002", "DECISION: PATCH\nWHY: 위첨자다\n```latex\nx^k\n```")
        write_out(rdir, "r0003", {"decision": "REJECT", "why": "그림이 잘렸다"})
        rep = apply_formula_review(index, rdir)
        expect(rep["approved"] == 1 and rep["patched"] == ["f0002"] and rep["rejected"] == ["f0003"] and index["formulas"]["f0002"]["latex"] == "x^k",
               f"formula: applies approve, patch and reject: {rep}")
    P = FORMULA_PLACEHOLDER
    marked, note = mark_formulas(f"A\n\n{P}\n\nB\n\n{P}\n\nC\n\n{P}\n", index)
    expect(marked == "A\n\n<!-- formula:f0001 -->\n\nB\n\n<!-- formula:f0002 -->\n\nC\n\n<!-- formula:f0003 -->\n" and note is None,
           f"formula: names the placeholders: {marked!r}")
    expect(mark_formulas(f"A {P}", index)[0] is None, "formula: does not name placeholders when their count differs")
    moved = "C\n\n<!-- formula:f0003 -->\n\nA\n\n<!-- formula:f0001 -->\n\nB\n\n<!-- formula:f0002 -->\n"
    text2, fb2 = apply_formulas(moved, index, "formulas/")
    expect(text2.startswith("C\n\n![수식 f0003](formulas/f0003.png)\n\nA\n\n$$\na = b") and fb2 == ["f0003"],
           f"formula: finds and inserts by name even when markers are moved: {text2!r}")
    expect(apply_formulas(moved.replace("<!-- formula:f0002 -->", ""), index, "")[0] is None
           and apply_formulas(moved + "<!-- formula:f0001 -->", index, "")[0] is None, "formula: stops when a name is missing or occurs twice")
    numbered = {"order": ["f0001", "f0002", "f0003"], "formulas": {
        "f0001": {"text_layer": "a (4.53)", "page": 1}, "f0002": {"text_layer": "b (4.56)", "page": 1, "layout_why": []},
        "f0003": {"text_layer": "c (4.54)", "page": 1, "layout_why": ["on the page it is above it"]}}}
    src = ("We update the value\n\n<!-- formula:f0003 -->\n\nmodel as before.\n\nFirst:\n\n<!-- formula:f0001 -->\n\n"
           "The loss is:\n\nThen:\n\n<!-- formula:f0002 -->\n\nEnd.\n")
    sus = formula_position_suspects(src, numbered)
    expect(set(sus) == {"f0003", "f0001"} and "f0002" not in sus, f"formula: suspects formulas with reversed numbers and formulas off from their page coordinates: {sus}")
    with tempfile.TemporaryDirectory() as pdir:
        names = write_formula_position_batches(src, numbered, pdir, pdir, None, lambda page: "")
        asked = load(os.path.join(pdir, "p0003.in.json"))
        target = [k for k, v in asked["blocks"].items() if v == "The loss is:"][0]
        write_out(pdir, "p0003", {"decision": "MOVE", "after": int(target)})
        write_out(pdir, "p0001", {"decision": "KEEP"})
        new, rep = move_formulas(src, numbered, pdir)
        expect(rep["moved"] == ["f0003"] and rep["kept"] == ["f0001"] and rep["joined"] == ["f0003"]
               and "We update the value model as before." in new and "The loss is:\n\n<!-- formula:f0003 -->\n\nThen:" in new,
               f"formula: moves only the one marker line and joins the sentence the marker was splitting: {rep} {new!r}")
        expect(formula_position_suspects(new, numbered) == {}, f"formula: a formula already decided is not asked about again: {formula_position_suspects(new, numbered)}")
    text, fallback = apply_formulas(f"A\n\n{P}\n\nB\n\n{P}\n\nC\n\n{P}\n", index, "formulas/")
    expect(text == "A\n\n$$\na = b \\tag{1.1}\n$$\n\nB\n\n$$\nx^k\n$$\n\nC\n\n![수식 f0003](formulas/f0003.png)\n" and fallback == ["f0003"],
           f"formula: inserts only reviewed formulas as $$ and leaves the rest as images: {text!r}")
    expect(apply_formulas(f"A {P}", index, "")[0] is None, "formula: stops when the placeholder count differs")
    doc = Segmenter(MASK_PATTERNS).run("Before.\n\n<!-- formula:f0001 -->\n\nAfter.")
    expect(assemble(doc, use_source=True)[0] == "Before.\n\n<!-- formula:f0001 -->\n\nAfter." and len(doc["order"]) == 2,
           "formula: a named marker does not become a translation unit and comes back unchanged at assembly")
    doc = Segmenter(MASK_PATTERNS).run("Before.\n\n$$\nx^k \\tag{1}\n$$\n\nAfter.")
    expect(assemble(doc, use_source=True)[0] == "Before.\n\n$$\nx^k \\tag{1}\n$$\n\nAfter." and len(doc["order"]) == 2,
           "formula: a $$ block does not become a translation unit and comes back unchanged")


def selftest_glossary_check(expect):
    """Glossary conflicts: planted inconsistencies are produced; proper names kept in English and consistent groups are not."""
    g = {"fine-tuning": "파인튜닝", "full fine-tuning": "전체 파인튜닝", "supervised fine-tuning": "지도 미세조정",
         "beam search": "빔 서치", "tree search": "트리 탐색", "greedy search": "탐욕 탐색",
         "context window": "문맥 윈도우", "context length": "문맥 길이", "context compression": "컨텍스트 압축",
         "reinforcement learning": "강화 학습", "offline reinforcement learning": "오프라인 강화학습",
         "attention mask": "어텐션 마스크", "attention weight": "어텐션 가중치", "cross-attention": "교차 어텐션",
         "REPL": "REPL", "Python REPL": "Python REPL", "REPL environment": "REPL 환경",
         "inference": "추론", "reasoning": "추론", "NLP": "자연어 처리", "natural language processing": "자연어 처리",
         "logical deduction": "論理的 연역"}
    res = glossary_conflicts(g)
    words = {a["word"]: a for a in res["A"]}
    expect("tuning" in words or "finetuning" in words, f"glossary-check: produces a last word whose renderings diverge (fine-tuning): {sorted(words)}")
    expect("search" in words, f"glossary-check: 서치 and 탐색: {sorted(words)}")
    expect("context" in words, f"glossary-check: first word (문맥, 컨텍스트): {sorted(words)}")
    expect(any(a["kind"] == "spacing" and "강화학습" in a["word"] for a in res["A"]), "glossary-check: differs only in spacing (강화 학습, 강화학습)")
    expect("attention" not in words and "repl" not in words, f"glossary-check: consistent groups and proper names kept in English are not produced: {sorted(words)}")
    expect(any(set(b["terms"]) == {"inference", "reasoning"} for b in res["B"]) and not any("NLP" in b["terms"] for b in res["B"]),
           f"glossary-check: different terms with the same rendering are produced; an abbreviation and its spelled-out form are not: {res['B']}")
    expect([c["term"] for c in res["C"]] == ["logical deduction"], f"glossary-check: rendering mixing in Chinese characters: {res['C']}")
    with tempfile.TemporaryDirectory() as d:
        names = write_glossary_check_batches(g, res, d, "{blocks}")
        expect(len(names) == 1 and "supervised fine-tuning" in open(os.path.join(d, "c0001.prompt.txt"), encoding="utf-8").read(),
               "glossary-check: writes the candidates as question files")
        write_out(d, "c0001", {"fix": {"supervised fine-tuning": "지도 파인튜닝", "beam search": "빔 탐색",
                                         "never asked": "x", "context compression": "文脈 압축"}})
        g2 = dict(g)
        rep = apply_glossary_fixes(g2, d)
        expect(g2["supervised fine-tuning"] == "지도 파인튜닝" and g2["beam search"] == "빔 탐색" and len(rep["changed"]) == 2,
               f"glossary-fix: changes only the renderings of terms that were asked about: {rep}")
        expect(rep["stray"] == ["never asked"] and rep["bad"] == ["context compression"] and g2["context compression"] == "컨텍스트 압축",
               f"glossary-fix: terms not asked about and answers mixing in Chinese characters are not accepted: {rep}")


def selftest() -> int:
    global ALLOW_UNSIGNED
    failures = []
    selftest_signed(lambda cond, label: failures.append(label) if not cond else None)
    selftest_despace(lambda cond, label: failures.append(label) if not cond else None)
    ALLOW_UNSIGNED = True   # the tests below write answer files directly to imitate model output
    selftest_glossary_check(lambda cond, label: failures.append(label) if not cond else None)
    selftest_formula(lambda cond, label: failures.append(label) if not cond else None)
    selftest_checks_added(lambda cond, label: failures.append(label) if not cond else None)

    def expect(cond, label):
        if not cond:
            failures.append(label)

    # Lemma -- the examples from tr-agent's comments
    for word, lemma in [("losses", "loss"), ("classes", "class"), ("boxes", "box"), ("analysis", "analysis"),
                        ("analyses", "analysis"), ("matrices", "matrix"), ("layers", "layer"),
                        ("parameters", "parameter"), ("bias", "bias"), ("encoding", "encoding")]:
        expect(Lemma.of(word) == lemma, f"Lemma.of({word}) == {lemma}")
    expect(TermPattern("layers").matches(Lemma.normalize("Each layer has weights.")), "a plural term finds the singular in the text")
    expect(not TermPattern("class").matches(Lemma.normalize("A classification task.")), "class does not match classification")

    # Sentence splitting -- abbreviations and ordinals
    _, sents, _, _ = split_sentences("Proofs are in App. B of the paper. See Sec. 2.1 for details. Then stop.")
    expect(sents == ["Proofs are in App. B of the paper.", "See Sec. 2.1 for details.", "Then stop."], f"no split after paper abbreviations: {sents}")
    _, sents, _, _ = split_sentences("We write it as RLM(m), e.g. RLM(GPT-5), i.e. One model. Then stop.")
    expect(sents == ["We write it as RLM(m), e.g. RLM(GPT-5), i.e. One model.", "Then stop."], f"no split after e.g. / i.e.: {sents}")
    _, sents, _, _ = split_sentences("E.g. Claude is one, cf. Table 2 for more. I.e. The same holds. Lists, sets, etc. The rest. Then stop.")
    expect(sents == ["E.g. Claude is one, cf. Table 2 for more.", "I.e. The same holds.", "Lists, sets, etc.", "The rest.", "Then stop."],
           f"no split after E.g. / I.e. / cf., but split after etc.: {sents}")
    _, sents, _, _ = split_sentences("Compare ours vs. Baseline here. Dr. Smith agreed. Then stop.")
    expect(sents == ["Compare ours vs. Baseline here.", "Dr. Smith agreed.", "Then stop."], f"no split after an abbreviation before a capital letter: {sents}")
    _, sents, _, _ = split_sentences("See Fig. 3 for details. Then stop.")
    expect(sents == ["See Fig. 3 for details.", "Then stop."], f"no split after an abbreviation: {sents}")

    kept_src = "One.\n\n<!-- notranslate -->\n1. Foo, A. Title. Journal (2020).\n\n2. Bar, B. Other.\n<!-- /notranslate -->\n\nTwo."
    kept = Segmenter(MASK_PATTERNS).run(kept_src)
    expect([kept["units"][u]["en"] for u in kept["order"]] == ["One.", "Two."]
           and [a["kind"] for a in kept["assets"].values()] == ["keep"]
           and assemble(kept, use_source=True)[0].strip() == kept_src,
           "a notranslate span does not become translation units and comes back character for character")
    expect([Lemma.of(w) for w in ("APIs", "GUIs", "LLMs", "Fig", "AS", "analysis", "classes")]
           == ["api", "gui", "llm", "fig", "as", "analysis", "class"], "strips the plural of uppercase acronyms and leaves other words alone")
    expect(TermPattern("GPT-2").matches(Lemma.normalize("uses GPT-2 here"))
           and not TermPattern("GPT-2").matches(Lemma.normalize("uses GPT-4 here"))
           and not TermPattern("20 questions").matches(Lemma.normalize("asks questions"))
           and TermPattern("layer").matches(Lemma.normalize("two layers")), "a term containing digits matches the digits too")
    expect([bool(FORMAL_END.search(k)) for k in ("아니다.", "합니다.", "입니까?", "있습니다", "범위가 아니다", "하세요.")]
           == [False, True, True, True, False, True], "아니다 (\"is not\") is not polite style")
    expect(not [f for f in check_pair("See http://x.org/a.", "http://x.org/a 를 본다.", compile_masks(MASK_PATTERNS)) if f[1] == "url"],
           "a period after a URL is not counted as part of the URL")
    expect(split_sentences("We thank A. Smith, B. Jones and C. Brown. Next one.")[1]
           == ["We thank A. Smith, B. Jones and C. Brown.", "Next one."], "no split at initials")
    expect(split_sentences("It holds (This is easy. For example, X.) Then more. Unclosed (yes. Still splits.")[1]
           == ["It holds (This is easy. For example, X.) Then more.", "Unclosed (yes.", "Still splits."],
           "no split inside parentheses that close")
    expect(broken_headings("## A\nB\n\ntext\n## C\n\n```\n# x\ny\n```\n## D\n- item") == [1],
           "finds headings broken by a line break; # inside code and headings followed by a list do not count")
    # round-trip -- segmenting and joining again without translating changes no character except whitespace
    doc = Segmenter(MASK_PATTERNS).run(FIXTURE)
    old = json.loads(json.dumps(doc))
    for u in old["order"]:
        old["units"][u]["ko"] = "번역 " + u
    moved = Segmenter(MASK_PATTERNS).run("A brand new opening sentence.\n\n" + FIXTURE)
    crep = carry(old, moved)
    expect(len(crep["fresh"]) == 1 and moved["units"][crep["fresh"][0]]["en"] == "A brand new opening sentence."
           and all(moved["units"][u]["ko"] == "번역 " + moved["units"][u]["carried_from"]
                   and moved["units"][u]["en"] == old["units"][moved["units"][u]["carried_from"]]["en"]
                   for u in moved["order"] if u not in crep["fresh"])
           and any(u != moved["units"][u]["carried_from"] for u in moved["order"] if u not in crep["fresh"]),
           f"carry matches shifted ids by source text and moves the translations: {crep['fresh']} {crep['unused'][:3]}")
    pair = next((a, b) for a, b in zip(old["order"], old["order"][1:])
                if old["units"][a]["kind"] == old["units"][b]["kind"] == "sent"
                and not old["units"][a]["masks"] and not old["units"][b]["masks"])
    merged = json.loads(json.dumps(doc))
    merged["units"][pair[0]]["en"] += " " + merged["units"][pair[1]]["en"]
    merged["order"].remove(pair[1])
    del merged["units"][pair[1]]
    crep = carry(old, merged)
    expect(crep["joined"] == [pair[0]] and not crep["fresh"] and not crep["unused"]
           and merged["units"][pair[0]]["ko"] == "번역 %s 번역 %s" % pair,
           f"carry joins the translations of the old pieces onto a merged unit: {crep}")
    tpl = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "templates")
    with tempfile.TemporaryDirectory() as d:
        write_batch(d, "b0001", doc, doc["order"][:3], {}, {}, read_template(os.path.join(tpl, "translate.txt")))
        with open(os.path.join(d, "b0001.prompt.txt"), encoding="utf-8") as f:
            rendered = json.loads(f.read())
    expect(rendered["style"] == doc["style_guide"] and len(rendered["translate-input"]) == 3,
           "the translation template parses as JSON and the style guide is filled from units.json")
    for uid in doc["order"][:3]:
        doc["units"][uid]["feedback"] = "u00002 meaning reversed"
    with tempfile.TemporaryDirectory() as d:
        write_batch(d, "g02_0001", doc, doc["order"][:3], {}, {}, read_template(os.path.join(tpl, "translate.txt")))
        with open(os.path.join(d, "g02_0001.prompt.txt"), encoding="utf-8") as f:
            again = json.loads(f.read())
    for uid in doc["order"][:3]:
        del doc["units"][uid]["feedback"]
    expect(again["reference-feedback"] == ["u00002 meaning reversed"], "batch reject feedback appears only once in the retranslation prompt")
    review = render(read_template(os.path.join(tpl, "review.txt")), {"style": doc["style_guide"]})
    expect(doc["style_guide"] in review and "{style}" not in review, "the review template gets the same style guide")
    rebuilt, _ = assemble(doc, use_source=True)
    # multi-line quotes are joined into one line, so compare without the > line prefix and whitespace
    squash = lambda s: re.sub(r"\s+", "", re.sub(r"(?m)^\s*>", "", s))
    expect(squash(rebuilt) == squash(FIXTURE), "round-trip: apart from whitespace and quote prefixes, the characters equal the source")
    kinds = {}
    for u in doc["order"]:
        kinds[doc["units"][u]["kind"]] = kinds.get(doc["units"][u]["kind"], 0) + 1
    expect(kinds.get("heading") == 2, f"2 headings: {kinds}")
    expect(kinds.get("item") == 2, f"2 list items (including a continuation line): {kinds}")
    expect(kinds.get("cell") == 4, f"4 table cells to translate (identifier create_image and number 42 excluded): {kinds}")
    expect(sorted(a["kind"] for a in doc["assets"].values()) == ["code", "html", "image"], f"blocks not to translate: {doc['assets']}")
    masked_unit = [u for u in doc["order"] if "{{M1}}" in doc["units"][u]["en"]]
    expect(len(masked_unit) == 1 and len(doc["units"][masked_unit[0]]["masks"]) == 2,
           f"masked the control token and the existing placeholder: {masked_unit}")

    # A clean translation -- 0 errors
    def fake_ko(uid):
        unit = doc["units"][uid]
        body = re.sub(r"[A-Za-z]+", "테스트", unit["en"])  # '테스트' ("test") for every word
        body = re.sub(r"\{\{테스트(\d+)\}\}", r"{{M\1}}", body)  # placeholders stay as they are
        for code in INLINE_CODE.findall(unmask(unit["en"], unit["masks"])[0]):
            body += " " + code
        for m in URL.finditer(unmask(unit["en"], unit["masks"])[0]):
            body += " " + (m.group(1) or m.group(0))
        for num in NUMBER.findall(unmask(unit["en"], unit["masks"])[0]):
            body += " " + num
        mark = ends_sentence(unit["en"])
        return body.rstrip(".?! ") + mark if mark else body

    with tempfile.TemporaryDirectory() as tmp:
        for k, ids in enumerate(make_batches(doc, 200)):
            write_batch(tmp, "b%04d" % (k + 1), doc, ids, {}, {}, None)
            with open(os.path.join(tmp, "b%04d.out.json" % (k + 1)), "w", encoding="utf-8") as f:
                json.dump({u: fake_ko(u) for u in ids}, f, ensure_ascii=False)
        clean = json.loads(json.dumps(doc))
        rep = merge(clean, tmp)
        expect(not rep["missing"] and not rep["stray"] and not rep["lost_placeholders"], f"clean merge: {rep}")
        result = run_checks(clean)
        errors = [r for r in result["rows"] if r[1] in ("error", "suspect")]
        expect(not errors, f"0 errors on a clean translation: {errors[:3]}")

        # Plant defects -- one per check
        masked_id = masked_unit[0]
        sent = [u for u in doc["order"] if doc["units"][u]["kind"] in ("sent", "quote") and u != masked_id
                and ends_sentence(doc["units"][u]["en"]) and len(doc["units"][u]["en"]) >= MIN_SOURCE_LENGTH]
        planted = {
            sent[0]: ("punct-lost", lambda ko: ko.rstrip(".?!")),
            sent[1]: ("length-ratio-high", lambda ko: ko + " 덧붙인 내용" * 20),
            sent[2]: ("tag-intrusion", lambda ko: ko[:-1] + " <script>x</script>."),
            masked_id: ("placeholder-lost", lambda ko: PLACEHOLDER.sub("", ko)),
        }
        for path in glob.glob(os.path.join(tmp, "*.out.json")):
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            for uid, (_, change) in planted.items():
                if uid in data:
                    data[uid] = change(data[uid])
            if path.endswith("b0001.out.json"):
                data["u99999"] = "만든 키"  # a key that was not asked for
                victim = next(iter(data))
                data.pop(victim)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
        broken = json.loads(json.dumps(doc))
        rep = merge(broken, tmp)
        expect(any(s["key"] == "u99999" for s in rep["stray"]), "catches a key that was not asked for")
        expect(len(rep["missing"]) == 1, f"catches the one missing id: {rep['missing']}")
        expect(any(x["id"] == masked_id for x in rep["lost_placeholders"]), "catches a placeholder that did not come back")
        result = run_checks(broken)
        caught = {(u, n) for u, _, n, _ in result["rows"]}
        expect((sent[0], "punct-lost") in caught, "catches lost sentence-final punctuation")
        expect((sent[1], "length-ratio-high") in caught, "catches the length upper bound")
        expect((sent[2], "tag-intrusion") in caught, "catches tag intrusion")
        expect(any(n == "missing" for _, _, n, _ in result["rows"]), "counts a unit without a translation as an error")
        fixed = apply_fixpunct(broken)
        expect(fixed >= 1 and not any(r[2] == "punct-lost" for r in run_checks(broken)["rows"]), "fixpunct re-attaches the punctuation")
        base_filled = sum(1 for u in broken["order"] if broken["units"][u]["ko"] is not None)
        shifted = json.loads(json.dumps(doc))
        moved = sent[3]
        shifted["units"][moved]["en"] = "A different sentence that this id points to after re-segmenting."
        rep = merge(shifted, tmp)
        expect(shifted["units"][moved]["ko"] is None and sum(x["ids"] for x in rep["stale"]) == 1
               and rep["filled"] == base_filled - 1,
               f"after re-segmenting, old answers are withheld only from units whose source changed: {rep['stale']}")
        selftest_review(clean, tmp, expect)
        selftest_glossary_style(clean, expect)

    if failures:
        for f in failures:
            print("FAIL", f)
        return 1
    print("selftest OK")
    return 0


# ---------------------------------------------------------------------------------------------
# Converter space clean-up (despace)
# ---------------------------------------------------------------------------------------------
# The PDF converter (docling) inserts spaces where the font changes (math font, monospace, bold) and around the dots and slashes of URLs:
# `https://github . com/ a/b`, `( RLM )`, `RLM-Qwen3-8B ,`. The translation model copies them as they are (「있다 .」, 「P 가」).
# On arXiv 2512.24601v3, the run without this stage in source clean-up left 48 URLs broken in the final document (run-006, 2026-12-09).
# Only spaces are removed -- so it can be verified as "the same characters once spaces are removed", and if the verification fails nothing is written.
# Not fixed: `\_` (a normal markdown escape), `&lt;` (the characters would change), decimals like `3 . 5` (cannot be told apart from a sentence end), the space before a colon.

DESPACE_KEEP = re.compile(r"`[^`\n]*`|\$[^$\n]+\$")          # inline code and math are not touched
DESPACE_OPEN, DESPACE_CLOSE = "\ue000", "\ue001"
URL_HEAD = re.compile(r"https?:(\s?)//")
URL_TLDS = set("com org net edu gov io ai co uk de fr jp kr cn dev app cc me info xyz eu ch nl ca au us in ru tv".split())
URL_EXTS = set("pdf html htm txt md json xml git php asp aspx zip gz tar csv bib ps".split())
HOST_LABEL = re.compile(r" \. ([a-z0-9-]{1,24})")
PATH_TOKEN = re.compile(r"/ ([A-Za-z0-9][^\s]*)")
EMAIL_SPACED = re.compile(r"([\w.+-]+@[\w-]+)((?: \. [A-Za-z0-9-]+)+)")
PAREN_SPACED = re.compile(r"\( ([^\s()]+) \)")
PERCENT_SPACED = re.compile(r"(\d) ?\. (\d+ ?%)")   # 28 . 3% -- when a percentage follows, it cannot be confused with a sentence end
# A ` . ` between digits is a decimal point (`γ = 0 . 9`) -- removing it splits into `0. 9`, which reads like a sentence end (RL overview book run, 13 places, 2026-12-10)
PUNCT_SPACED = re.compile(r"(?<=[^\s.,;:|\-*>#])(?!(?<=\d) \. \d) ([.,;])(?=\s|$)(?! ?\.)", re.M)
JOSA = ("은|는|이|가|을|를|의|에|와|과|도|로|으로|에서|에는|에도|에서는|으로는|이다|이며|보다|처럼|까지|부터|만")
JOSA_SPACED = re.compile(r"(?<=[A-Za-z0-9)\]" + DESPACE_CLOSE + r"]) (" + JOSA + r")(?=[\s,.;:)\]]|$)", re.M)


def _despace_url(line: str, count: dict) -> str:
    """Follow one URL from the left, removing only spaces where the URL clearly continues."""
    out, pos = [], 0
    while True:
        m = URL_HEAD.search(line, pos)
        if not m:
            break
        out.append(line[pos:m.start()])
        url, i, before = "http" + ("s" if line[m.start() + 4] == "s" else "") + "://", m.end(), None
        spaced = bool(m.group(1))
        in_host = True
        while i < len(line):
            ch = line[i]
            if not ch.isspace():
                if ch == "/":
                    in_host = False
                url += ch
                i += 1
                continue
            rest = line[i:]
            if in_host:
                h = HOST_LABEL.match(rest)
                # Join only if the next piece is a top-level domain, or the URL continues after it (`a.com . then we` is not joined)
                if h and (h.group(1) in URL_TLDS or rest[h.end():h.end() + 1] == "/" or HOST_LABEL.match(rest[h.end():])):
                    url += "." + h.group(1)
                    i += h.end()
                    spaced = True
                    continue
                break
            d = re.match(r" \. (?=\d)", rest)
            if d and url[-1].isdigit():                       # 2412 . 15204
                url += "."
                i += d.end()
                spaced = True
                continue
            e = re.match(r" \. ([a-z]{2,4})(?=[\s.,;)\]]|$)", rest)
            if e and e.group(1) in URL_EXTS:                  # ... /2310.00785 . pdf
                url += "." + e.group(1)
                i += e.end()
                spaced = True
                continue
            t = PATH_TOKEN.match(url[-1] + rest) if url.endswith("/") else None
            if t:
                core = t.group(1).rstrip(".,;:)]")
                # `/ anomalyco/opencode`, `/ 2412.15204` are joined; `/ and more` is not
                if re.search(r"[/\d._\-=?&%#~]", core):
                    url += t.group(1)
                    i += t.end() - 1
                    spaced = True
                    continue
            break
        if spaced:
            count["url"] = count.get("url", 0) + 1
        out.append(url)
        pos = i
    out.append(line[pos:])
    return "".join(out)


# Particles after math -- the translation model sees inline math only as a placeholder, so it picks particles without knowing the final consonant (`$V_k$은`, 37 places in the RL overview book run, E49).
# The final consonant is decided by how the formula's last symbol is read aloud. Endings whose reading is unknown (words, fractions, unknown commands) are not touched.
MATH_JOSA = re.compile(r"(\$[^$\n]+\$)(은|는|이|가|을|를|과|와|으로|로)(?=[\s,.;:)\]]|$)", re.M)
JOSA_PAIR = {"은": ("은", "는"), "는": ("은", "는"), "이": ("이", "가"), "가": ("이", "가"), "을": ("을", "를"), "를": ("을", "를"),
             "과": ("과", "와"), "와": ("과", "와"), "으로": ("으로", "로"), "로": ("으로", "로")}
# Final consonant: "" none, "ㄹ" rieul, "x" any other final consonant
LETTER_FINAL = {"l": "ㄹ", "r": "ㄹ", "m": "x", "n": "x"}                       # 엘, 알, 엠, 엔. The names of the other letters end in a vowel
DIGIT_FINAL = {"0": "x", "1": "ㄹ", "2": "", "3": "x", "4": "", "5": "", "6": "x", "7": "ㄹ", "8": "ㄹ", "9": ""}
COMMAND_FINAL = {"epsilon": "x", "varepsilon": "x", "upsilon": "x", "omicron": "x", "ell": "ㄹ", "prime": "x", "infty": ""}


def math_final(latex):
    """The final consonant when the formula's last symbol is read aloud. None if unknown."""
    body = latex.strip("$ ")
    while True:
        trimmed = re.sub(r"(\\right\s*[)\]|.]|\\[,;!: ]|[)\]}|\s])$", "", body)
        if trimmed == body:
            break
        body = trimmed
    raw = latex.strip("$ ").rstrip()
    if re.search(r"\\[dt]?frac\b", raw) and raw.endswith("}"):
        return None                                           # ends in a fraction -- read as 「b 분의 a」, it ends with the numerator
    sup = re.search(r"\^(\{[^{}]*\}|\\[A-Za-z]+|.)[)\]}\s]*$", raw)
    if sup:                                                   # ends in a superscript: unknown whether it is read as 「제곱」 or is a label. Only the asterisk is known (스타)
        return "" if sup.group(1).strip("{}") in ("*", "\\ast", "\\star") else None
    if body.endswith("'") or body.endswith("\\prime"):
        return "x"                                            # 프라임 (prime)
    m = re.search(r"\\([A-Za-z]+)$", body)
    if m:
        name = m.group(1)
        if name in COMMAND_FINAL:
            return COMMAND_FINAL[name]
        return "" if name in GREEK.values() or name[3:] in GREEK.values() and name.startswith("var") else None
    if re.search(r"\\(?:text|mathrm|operatorname|textit|textbf|mathit)\{[A-Za-z]{2,}$", body) or re.search(r"[A-Za-z]{2,}$", re.sub(r"\\[A-Za-z]+", " ", body)[-3:]) and re.search(r"\{[A-Za-z]{2,}$", body):
        return None                                           # ends in a word (ref, max) -- reading unknown
    last = body[-1:] if body else ""
    if last.isdigit():
        return DIGIT_FINAL[last]
    if last.isascii() and last.isalpha():
        return LETTER_FINAL.get(last.lower(), "")
    if last in GREEK:
        return COMMAND_FINAL.get(GREEK[last], "")
    return None


def fix_math_josa(text, count):
    def repl(m):
        final = math_final(m.group(1))
        if final is None:
            return m.group(0)
        with_final, without = JOSA_PAIR[m.group(2)]
        if with_final == "으로":
            want = "으로" if final == "x" else "로"            # after the final consonant ㄹ, 「로」
        else:
            want = with_final if final else without
        if want != m.group(2):
            count["math-josa"] = count.get("math-josa", 0) + 1
        return m.group(1) + want
    return MATH_JOSA.sub(repl, text)


def despace_line(line: str, count: dict, korean: bool = False) -> str:
    kept = []

    def keep(m):
        kept.append(m.group(0))
        return f"{DESPACE_OPEN}{len(kept) - 1}{DESPACE_CLOSE}"

    def sub(name, pattern, repl, text):
        text, n = pattern.subn(repl, text)
        if n:
            count[name] = count.get(name, 0) + n
        return text

    def josa(m):
        token = text[:m.start()].split()[-1] if text[:m.start()].split() else ""
        if "://" in token or "@" in token:            # attaching a particle to a URL makes the link swallow the particle
            return m.group(0)
        # The 「이」 in the enumeration marker 「a) 이 모델」 is not a particle but the next word (RLM paper run, 2026-12-09). 「이」 is the only one also used as a word on its own,
        # so only it is excluded -- 「식 (1) 은」, 「그림 (a) 는」 are attached (2026-12-10). The 「이」 in 「식 (1) 이 성립」 cannot be told apart, so it stays spaced
        if m.group(1) == "이" and re.fullmatch(r"\(?[A-Za-z0-9]{1,2}\)", token):
            return m.group(0)
        count["josa"] = count.get("josa", 0) + 1
        return m.group(1)

    text = DESPACE_KEEP.sub(keep, line)
    text = _despace_url(text, count)
    text = sub("email", EMAIL_SPACED, lambda m: m.group(1) + m.group(2).replace(" ", ""), text)
    text = sub("paren", PAREN_SPACED, r"(\1)", text)
    text = sub("percent", PERCENT_SPACED, r"\1.\2", text)
    text = sub("punct", PUNCT_SPACED, r"\1", text)
    if korean:
        text = JOSA_SPACED.sub(josa, text)
    text = re.sub(DESPACE_OPEN + r"(\d+)" + DESPACE_CLOSE, lambda m: kept[int(m.group(1))], text)
    return fix_math_josa(text, count) if korean else text


def despace_markdown(text: str, count: dict, korean: bool = False) -> str:
    """Fix only lines outside fenced code and `$$` math blocks."""
    out, fenced, math = [], False, False
    for line in text.split("\n"):
        if FENCE.match(line):
            fenced = not fenced
        elif not fenced and line.strip() == "$$":
            math = not math
        elif not fenced and not math:
            line = despace_line(line, count, korean)
        out.append(line)
    return "\n".join(out)


def same_but_spaces(a: str, b: str) -> bool:
    return re.sub(r"\s", "", a) == re.sub(r"\s", "", b)


def despace_doc(doc: dict, count: dict) -> list:
    """translated.json: fixes the translations (ko), spans carried over untranslated (keep -- bibliography), and lines that are not units (raw).
    The source (en), code blocks and figures are left alone."""
    changed = []
    for uid in doc["order"]:
        unit = doc["units"][uid]
        if unit.get("ko"):
            new = despace_markdown(unit["ko"], count, korean=True)
            if new != unit["ko"]:
                changed.append((uid, unit["ko"], new))
                unit["ko"] = new
    for aid, asset in doc.get("assets", {}).items():
        if asset.get("kind") == "keep":               # notranslate span (bibliography): carried over as in the source, so it is fixed here
            new = despace_markdown(asset["body"], count)
            if new != asset["body"]:
                changed.append((aid, asset["body"], new))
                asset["body"] = new
    raw = [e for e in doc["skeleton"] if e["t"] == "raw"]
    new_raw = despace_markdown("\n".join(e["text"] for e in raw), count).split("\n") if raw else []
    if len(new_raw) == len(raw):                      # only when each raw item is one line (if the line count differs, leave it)
        for k, (e, new) in enumerate(zip(raw, new_raw)):
            if new != e["text"]:
                changed.append((f"raw{k}", e["text"], new))
                e["text"] = new
    return changed


def cmd_despace(a):
    count = {}
    if a.path.endswith(".json"):
        doc = load(a.path)
        changed = despace_doc(doc, count)
    else:
        with open(a.path, encoding="utf-8") as f:
            before = f.read()
        after = despace_markdown(before, count, korean=a.korean)
        changed = [(f"line {k + 1}", x, y) for k, (x, y) in enumerate(zip(before.split("\n"), after.split("\n"))) if x != y]
    bad = [c for c in changed if not same_but_spaces(c[1], c[2])]
    names = {"url": "spaces in URLs", "email": "email addresses", "paren": "spaces inside parentheses", "percent": "spaces around decimal points (percentages)", "punct": "spaces before punctuation",
             "josa": "particles spaced after Latin letters or digits"}
    print("converter spaces: " + (", ".join(f"{names[k]} {count[k]}" for k in names if count.get(k)) or "none")
          + f" -- places changed {len(changed)}")
    for where, x, y in changed[:a.show]:
        i = next((k for k in range(min(len(x), len(y))) if x[k] != y[k]), 0)
        print(f"  {where}: …{x[max(0, i - 30):i + 30]}…  ->  …{y[max(0, i - 30):i + 28]}…")
    if bad:
        print(f"verification failed: places where characters other than spaces changed {len(bad)} ({bad[0][0]}). Nothing was written")
        return 1
    if not a.out:
        print("(not written because --out was not given)")
        return 0
    if a.path.endswith(".json"):
        save(a.out, doc)
    else:
        with open(a.out, "w", encoding="utf-8") as f:
            f.write(after)
    print(f"wrote: {a.out} (the same characters once spaces are removed)")
    return 0



def apply_fixpunct(doc) -> int:
    fixed = 0
    for uid in doc["order"]:
        unit = doc["units"][uid]
        if unit["ko"] is None or unit["ko"].strip() == "":
            continue
        source, _ = unmask(unit["en"], unit["masks"])
        mark = ends_sentence(source)
        if mark and not TARGET_CLOSED.search(unit["ko"].strip()):
            unit["ko"] = unit["ko"].strip() + mark
            fixed += 1
    return fixed


# ---------------------------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------------------------

def load(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)


# `<sup>3</sup> This footnote ...` is a paragraph. Seen as an HTML block it is not translated and the checks do not count it (8 footnotes were left in English in the RL overview book run, 2026-12-10)
INLINE_TAG_START = re.compile(r"^\s*<(sup|sub|b|i|em|strong|u|mark|small|span|a|code|kbd|abbr|cite|q)\b[^>]*>(?!\s*$)", re.I)


def prose_in_assets(doc, min_words=8):
    """Blocks not translated (HTML) that contain English sentences -- they are left out of the translation. [(asset id, opening)]"""
    found = []
    for aid, asset in doc.get("assets", {}).items():
        if asset.get("kind") != "html" or asset["body"].lstrip().startswith("<!--"):
            continue
        plain = re.sub(r"<[^>]+>", " ", asset["body"])
        if len(re.findall(r"\b[A-Za-z]{2,}\b", plain)) >= min_words:
            found.append((aid, " ".join(plain.split())[:70]))
    return found


def kind_counts(doc) -> dict:
    kinds = {}
    for u in doc["order"]:
        kinds[doc["units"][u]["kind"]] = kinds.get(doc["units"][u]["kind"], 0) + 1
    return kinds


def read_glossary(path):
    glossary = load(path) if path else {}
    return glossary, {t: TermPattern(t) for t in glossary}


def read_template(path):
    if not path:
        return None
    with open(path, encoding="utf-8") as f:
        return f.read()


BLOCK_START = re.compile(r"^\s*([#>|!<]|[-*+]\s|\d+[.)]\s|```|~~~|\$\$)")


def broken_headings(text):
    """Places where a text line follows a heading line with no blank line between them (line numbers, from 1). When a
    converter breaks a long heading with a line break, markdown sees a heading + a paragraph, and one heading becomes two units
    (seen in a 14-page scanned paper; shaped like `## "MAPS, MODELS AND` / `MEASUREMENTS"`).
    These are candidates to join during clean-up, not a defect verdict."""
    lines = text.split("\n")
    found, fenced = [], False
    for i, line in enumerate(lines[:-1]):
        if FENCE.match(line):
            fenced = not fenced
        if fenced or not HEADING.match(line):
            continue
        nxt = lines[i + 1]
        if nxt.strip() and not BLOCK_START.match(nxt):
            found.append(i + 1)
    return found


def cmd_segment(a):
    with open(a.source, encoding="utf-8") as f:
        text = f.read()
    doc = Segmenter([] if a.no_mask else MASK_PATTERNS).run(text)
    doc["style_guide"] = a.style_guide
    doc["source"] = os.path.abspath(a.source)
    save(a.out, doc)
    masked = sum(1 for u in doc["order"] if doc["units"][u]["masks"])
    chars = sum(len(doc["units"][u]["en"]) for u in doc["order"])
    print(f"units {len(doc['order'])} {kind_counts(doc)} -- blocks not to translate {len(doc['assets'])}"
          f" -- masked units {masked} -- source {chars} chars")
    print(f"  style guide: {a.style_guide}")
    prose = prose_in_assets(doc)
    if prose:
        print(f"  HTML blocks not to translate contain English sentences in {len(prose)} places -- as is, they will be left out of the translation. In clean-up, strip the tags or turn them into paragraphs:")
        for aid, head in prose[:8]:
            print(f"    {aid}: {head}")
    broken = broken_headings(text)
    if broken:
        print(f"  {len(broken)} line(s) directly follow a heading with no blank line -- the heading may have been broken by a line break."
              f" Check the source and join them during clean-up: lines {broken[:10]}")
    return 0


def cmd_kwic(a):
    doc, terms = load(a.units), load(a.terms)
    terms = list(terms) if isinstance(terms, (list, dict)) else []
    found, absent = kwic(doc, terms, a.per_term, a.window)
    save(a.out, {"terms": found, "absent": absent})
    print(f"terms {len(terms)} -- in the text {len(found)} -- absent {len(absent)} (no rendering is asked for absent terms)")
    return 0


def cmd_batches(a):
    """The first time, batch the whole document as b0001...; otherwise batch only untranslated units as the next round (g02_...).
    Units that reached the reject limit are batched separately as g02_x... -- those batches go to the review model (reviewer translation)."""
    doc = load(a.units)
    glossary, patterns = read_glossary(a.glossary)
    template = read_template(a.template)
    os.makedirs(a.out_dir, exist_ok=True)
    blank = [u for u in doc["order"] if doc["units"][u]["ko"] is not None and not doc["units"][u]["ko"].strip()]
    if blank:
        print(f"  units whose translation is an empty string {len(blank)}: {' '.join(blank[:10])} -- to translate them again, empty them with retranslate --ids")
    todo = [u for u in doc["order"] if doc["units"][u]["ko"] is None]
    if not todo:
        print("no untranslated units -- nothing to batch")
        return 0
    if len(todo) == len(doc["order"]) and not glob.glob(os.path.join(a.out_dir, "*.in.json")):
        named = [("b%04d" % (k + 1), ids) for k, ids in enumerate(make_batches(doc, a.budget))]
    else:
        r = next_round(a.out_dir)
        normal = [u for u in todo if not doc["units"][u].get("rescue")]
        rescue = [u for u in todo if doc["units"][u].get("rescue")]
        named = [("g%02d_%04d" % (r, k + 1), ids) for k, ids in enumerate(make_batches(doc, a.budget, ids=normal))]
        named += [("g%02d_x%04d" % (r, k + 1), ids) for k, ids in enumerate(make_batches(doc, a.budget, ids=rescue))]
    for name, ids in named:
        write_batch(a.out_dir, name, doc, ids, glossary, patterns, template)
    sizes = [sum(len(doc["units"][u]["en"]) for u in ids) for _, ids in named]
    rescue_n = sum(1 for name, _ in named if "_x" in name)
    print(f"batches {len(named)} ({named[0][0]} ~ {named[-1][0]}) -- units {sum(len(ids) for _, ids in named)}"
          f" -- source chars max {max(sizes)} / mean {sum(sizes) // len(sizes)}")
    if rescue_n:
        print(f"  reviewer translation batches {rescue_n} (_x in the name) -- send them to the review model to translate")
    return 0


def cmd_retranslate(a):
    """Empty the translations of the units named so the next batches asks for them again. The old translation stays in history."""
    doc = load(a.translated)
    ids = [x for x in re.split(r"[\s,]+", a.ids or "") if x]
    if a.ids_file:
        with open(a.ids_file, encoding="utf-8") as f:
            ids += [x for x in re.split(r"[\s,]+", f.read()) if x]
    unknown = [u for u in ids if u not in doc["units"]]
    done = 0
    for uid in ids:
        unit = doc["units"].get(uid)
        if unit is None:
            continue
        if unit["ko"] is None:      # even if already empty, it must be possible to change the note for the translator
            if a.feedback:
                unit["feedback"] = a.feedback[:300]
            continue
        unit.setdefault("history", []).append({"ko": unit["ko"], "by": "retranslate", "feedback": (a.feedback or "")[:300]})
        unit["ko"], unit["reviewed"] = None, False
        if a.feedback:
            unit["feedback"] = a.feedback[:300]
        unit.pop("flags", None)
        done += 1
    save(a.out, doc)
    print(f"units whose translation was emptied {done} -- batches puts them in the next round" + (f" -- unknown ids {len(unknown)}: {' '.join(unknown[:10])}" if unknown else ""))
    return 1 if unknown else 0


def cmd_review_flags(a):
    """Send units caught by the code checks back to review. What they were caught for goes into the review question with them (flags in the input).
    Nine units the review model approved as "terminology consistent" had all been caught by the terminology check (chapter 4 test, 2026-12-09)."""
    doc = load(a.translated)
    glossary = load(a.glossary) if a.glossary else None
    result = run_checks(doc, glossary, "none")
    kinds = set(a.kinds.split(","))
    flags = {}
    if "term" in kinds and result["glossary"]:
        for uid, term, ko in result["glossary"]["miss"]:
            flags.setdefault(uid, []).append(f'glossary: "{term}" should be "{ko}"')
    names = {"citation": "citation", "english": "english-residue", "number": "number"}
    for uid, level, name, note in result["rows"]:
        for kind, check in names.items():
            if kind in kinds and name == check:
                flags.setdefault(uid, []).append({"citation": "a citation in 'en' is missing in 'ko': ",
                                                  "english": "English words left untranslated in 'ko': ",
                                                  "number": "a number in 'en' is missing in 'ko': "}[kind] + note.split(": ", 1)[-1])
    for uid, notes in flags.items():
        doc["units"][uid]["flags"] = notes[:6]
        doc["units"][uid]["reviewed"] = False
    save(a.out, doc)
    by = collections.Counter(n.split(":")[0] for notes in flags.values() for n in notes)
    print(f"units to send back to review {len(flags)} ({', '.join(f'{k} {v}' for k, v in by.most_common()) or 'none'}) -- review-batches will batch them")
    return 0


CONVERT_NUMBER = re.compile(r"(?<![\w.])\d+\.\d+%?|(?<![\w.])\d+%")


def convert_missing_numbers(md_text, page_texts):
    """Decimals and percentages in the PDF text layer that are not in the converted markdown. Things that may legitimately be missing, like tick labels inside figures, are caught too -- these are candidates."""
    md = re.sub(r"data:image/[a-z]+;base64,[A-Za-z0-9+/=]+", "", md_text)
    md = re.sub(r"(\d)\s*\.\s*(\d)", r"\1.\2", md)      # spaces the converter inserted around decimal points
    have = collections.Counter(CONVERT_NUMBER.findall(md))
    need = collections.Counter()
    where = {}
    for page, text in page_texts:
        for line in text.split("\n"):
            flat = " ".join(line.split())
            for m in CONVERT_NUMBER.finditer(line):
                tok = m.group(0)
                if line[max(0, m.start() - 1):m.start()] == "(" and line[m.end():m.end() + 1] == ")":
                    continue        # (4.3) -- an equation number. Formulas that could not be read are handled by the formula stage
                if re.match(re.escape(tok) + r"\s+[A-Z]", flat) or re.search(r"[A-Za-z]\s+" + re.escape(tok) + r"$", flat) and len(flat) < 60:
                    continue        # 4.2 Instruction Alignment -- section headings and running heads repeated on every page
                need[tok] += 1
                where.setdefault(tok, []).append((page, flat[:90]))
    return [(tok, need[tok] - have[tok], where[tok]) for tok in need if need[tok] > have[tok]]


def cmd_convert_check(a):
    import subprocess
    with open(a.markdown, encoding="utf-8") as f:
        md = f.read()
    try:
        info = subprocess.run(["pdfinfo", a.pdf], capture_output=True, text=True).stdout
        pages = int(re.search(r"Pages:\s+(\d+)", info).group(1))
        texts = [(n, subprocess.run(["pdftotext", "-f", str(n), "-l", str(n), "-layout", a.pdf, "-"],
                                    capture_output=True, text=True).stdout) for n in range(1, pages + 1)]
    except (FileNotFoundError, AttributeError):
        print("pdfinfo or pdftotext is missing, or the PDF could not be read (poppler)")
        return 1
    missing = convert_missing_numbers(md, texts)
    by_page = collections.Counter(p for _, n, places in missing for p, _ in places[:n] or places[:1])
    print(f"PDF {pages} pages -- decimals and percentages in the text layer but not in the conversion output: {len(missing)} kinds ({sum(n for _, n, _ in missing)} places)")
    for tok, n, places in sorted(missing, key=lambda x: (x[2][0][0], x[0]))[:a.show]:
        print(f"  page {places[0][0]}: {tok} ({n} missing) -- {places[0][1]}")
    if missing:
        print("  This includes things that may legitimately be missing, like tick labels in figures and running heads. Values that were in tables or the text go back into the source (source.md). Pages with the most (page: count): "
              + ", ".join(f"{p}: {c}" for p, c in by_page.most_common(5)))
    return 0


HEAD_STOP = set("the and for with from that this into over under between based using new use used high low large small more most less "
                "first second other such each per non via general different various multiple single".split())


def keyword_heads(terms, doc, min_terms=3, min_count=5, limit=40):
    """Last words of several compounds that have no stand-alone entry and occur often in the text. Without a stand-alone entry in the glossary, each translation batch
    renders them its own way (chapter 4 test: task as 과제 37, 태스크 22, 작업 30 -- the glossary only had compounds such as `downstream tasks`).
    Only the last word is looked at -- the head of an English compound is its last word, and including leading words (long, self, fine) adds useless entries.
    Hyphenated words (fine-tuning) are not split."""
    def last_word(term):
        words = re.findall(r"[A-Za-z][A-Za-z\-]*", re.sub(r"\([^)]*\)", " ", term))
        return (words[-1].lower(), len(words)) if words else ("", 0)

    have = {gc_stem(last_word(t)[0].replace("-", "")) for t in terms if last_word(t)[1] == 1}
    tail, surface = collections.Counter(), {}
    for t in terms:
        w, n = last_word(t)
        if n < 2 or len(w) < 4 or w in HEAD_STOP or w in GC_STOP:
            continue
        st = gc_stem(w.replace("-", ""))
        tail[st] += 1
        single = w[:-1] if w.endswith("s") and not w.endswith("ss") and len(w) > 4 else w
        if st not in surface or len(single) < len(surface[st]):
            surface[st] = single
    body = " ".join(unmask(doc["units"][u]["en"], doc["units"][u]["masks"])[0] for u in doc["order"]).lower()
    counts = collections.Counter(gc_stem(w.replace("-", "")) for w in re.findall(r"[a-z][a-z\-]{3,}", body))
    picked = [(surface[st], n, counts[st]) for st, n in tail.most_common()
              if st not in have and counts[st] >= min_count and (n >= min_terms or (n >= 2 and counts[st] >= 30))]
    return picked[:limit]


def cmd_keyword_heads(a):
    terms = load(a.terms)
    doc = load(a.units)
    picked = keyword_heads(terms, doc, a.min_terms, a.min_count)
    save(a.out, terms + [w for w, _, _ in picked])
    print(f"terms {len(terms)} -- words added as stand-alone entries {len(picked)}: "
          + ", ".join(f"{w} (compounds {n}, text {c})" for w, n, c in picked[:25]))
    return 0


# Words that occur often but have no stand-alone glossary entry (E47). `keyword-heads` only looks at the last words of several compounds -- in the 20-page test `task` never
# occurred in a compound (13 times in the text), so it was not caught and diverged into 과제 7, 작업 6. Widening the criterion and adding by code alone mixes in common words (in the RL overview book,
# 242 such as approach, form, simple). So code only produces candidates by frequency, and the model picks which are terms.
FREQ_STOP = set("""
a an the and or but nor so yet if then else than that this these those there here it its they them their we our us you your he she his her i me my
is are was were be been being am do does did done doing have has had having can could may might must shall should will would
not no yes of in on at by for to from with without within into onto over under between among through during before after above below about against
as such also only just very more most less least much many few some any each every all both either neither other another same own
which who whom whose what when where why how while because since although though unless until whether
one two three four five six seven eight nine ten first second third next last new old
use uses used using make makes made making take takes taken taking give gives given giving get gets got getting see sees seen seeing show shows shown showing
need needs needed want wants wanted let lets say says said call calls called find finds found work works worked
however therefore thus hence moreover furthermore instead otherwise often usually typically generally simply already still even well too rather quite
example examples case cases way ways thing things kind kinds part parts number numbers time times result results fact order form forms
different similar various several certain possible important simple general specific large small high low good better best long short further
note notes consider considered following follows based called e.g i.e etc fig figure table section chapter eq equation et al
""".split())
FREQ_PER_CALL = 40


def frequent_words(terms, doc, per_10k=8.0, min_count=6, limit=80):
    """Words that occur often in the text but have no stand-alone entry among the term candidates. Occurrences inside the candidates' compounds are not counted -- the learning in
    `reinforcement learning` gets its rendering from the compound's entry. Returns: [(word, count on its own, [usage examples ...])] in order of count."""
    def words_of(term):
        return re.findall(r"[A-Za-z][A-Za-z\-]*", re.sub(r"\([^)]*\)", " ", term))

    def stem(w):
        return gc_stem(w.lower().replace("-", ""))

    have = {stem(words_of(t)[0]) for t in terms if len(words_of(t)) == 1}
    have |= {words_of(t)[0].lower() for t in terms if len(words_of(t)) == 1}
    multi = sorted({" ".join(w.lower() for w in words_of(t)) for t in terms if len(words_of(t)) > 1}, key=len, reverse=True)
    covered = re.compile(r"\b(?:" + "|".join(re.escape(m).replace(r"\ ", r"[\s\-]+") for m in multi) + r")(?:e?s)?\b") if multi else None
    count, surface, contexts, total = collections.Counter(), {}, {}, 0
    for uid in doc["order"]:
        text = unmask(doc["units"][uid]["en"], doc["units"][uid]["masks"])[0]
        # LaTeX commands in inline math (\gamma, \max) and glyph names (/epsilon) are not words -- counting them makes gamma, lambda, max term candidates
        text = re.sub(r"/[A-Za-z]+\d*", lambda m: " " * len(m.group(0)), INLINE_MATH.sub(lambda m: " " * len(m.group(0)), text))
        low = text.lower()
        total += len(re.findall(r"[a-z][a-z\-]{2,}", low))
        alone = covered.sub(lambda m: " " * len(m.group(0)), low) if covered else low
        for m in re.finditer(r"(?<![a-z\-])[a-z][a-z\-]{2,}(?![a-z\-])", alone):
            w = m.group(0).strip("-")
            if len(w) < 3 or w in FREQ_STOP or w in GC_STOP or w in HEAD_STOP:
                continue
            st = stem(w)
            if st in have or w in have or re.sub(r"e?s$", "", w) in have:   # if RLM is there, RLMs is not asked again (it produced a spelled-out rendering of the abbreviation)
                continue
            count[st] += 1
            surface.setdefault(st, collections.Counter())[text[m.start():m.end()].strip("-")] += 1
            if len(contexts.setdefault(st, [])) < 2 and not any(c["id"] == uid for c in contexts[st]):
                lo, hi = max(0, m.start() - 90), min(len(text), m.end() + 90)
                contexts[st].append({"id": uid, "text": text[lo:hi].strip()})
    floor = max(min_count, per_10k * total / 10000.0)
    picked = []
    for st, n in count.most_common():
        if n < floor or len(picked) >= limit:
            break
        forms = surface[st]
        lowered = collections.Counter()
        for form, k in forms.items():                           # a sentence-initial capital is the same word. Words always capitalized (acronyms, names) stay as they are
            lowered[form.lower() if forms.get(form.lower()) else form] += k
        forms = lowered
        word = forms.most_common(1)[0][0]                       # the most used form (training, not train)
        for end in ("es", "s"):                                 # if that is a plural and the singular is used too, take the singular
            if word.endswith(end) and forms.get(word[:-len(end)]):
                word = word[:-len(end)]
                break
        if sum(ch.isupper() for ch in word) >= 2:
            continue                                            # acronyms (DPO, RLMs) are not asked about -- the glossary question gave them a spelled-out rendering (직접 선호도 최적화)
        picked.append((word, n, contexts[st]))
    return picked


def write_frequent_batches(picked, out_dir, template, per_call=FREQ_PER_CALL):
    names = []
    for i in range(0, len(picked), per_call):
        name = "q%04d" % (len(names) + 1)
        part = picked[i:i + per_call]
        blocks = "\n\n".join(f"{w} ({n} times)\n" + "\n".join(f"  - ...{c['text']}..." for c in ctx) for w, n, ctx in part)
        save(os.path.join(out_dir, name + ".in.json"), {"batch": name, "words": [w for w, _, _ in part]})
        if template is not None:
            with open(os.path.join(out_dir, name + ".prompt.txt"), "w", encoding="utf-8") as f:
                f.write(render(template, {"blocks": blocks}))
        names.append(name)
    return names


def merge_frequent(terms, out_dir):
    """Add only the words the model picked to the term candidates. Words not asked about (stray) are not accepted -- this blocks the model from inventing words outside the list."""
    rep = {"asked": 0, "picked": [], "stray": [], "unparsable": []}
    have = {t.lower() for t in terms}
    for path in sorted(glob.glob(os.path.join(out_dir, "q*.in.json"))):
        asked = {w.lower(): w for w in load(path)["words"]}
        rep["asked"] += len(asked)
        out = path[:-8] + ".out.json"
        data = parse_model_json(open(out, encoding="utf-8").read()) if os.path.exists(out) and signed(out) else None
        items = data.get("terms") if isinstance(data, dict) else data if isinstance(data, list) else None
        if not isinstance(items, list):
            rep["unparsable"].append(os.path.basename(path)[:-8])
            continue
        for w in items:
            key = w.strip().lower() if isinstance(w, str) else ""
            if key not in asked:
                rep["stray"].append(str(w))
            elif key not in have:
                have.add(key)
                terms.append(asked[key])
                rep["picked"].append(asked[key])
    return rep


def cmd_keyword_frequent(a):
    terms, doc = load(a.terms), load(a.units)
    picked = frequent_words(terms, doc, a.per_10k, a.min_count, a.limit)
    print(f"terms {len(terms)} -- frequent words with no stand-alone entry {len(picked)}: "
          + ", ".join(f"{w}({n})" for w, n, _ in picked[:a.show]) + (" ..." if len(picked) > a.show else ""))
    if a.out_dir:
        os.makedirs(a.out_dir, exist_ok=True)
        names = write_frequent_batches(picked, a.out_dir, read_template(a.template))
        print(f"question files {len(names)} -> {a.out_dir} ({FREQ_PER_CALL} words each). After sending them to the model, add only the chosen ones with keyword-frequent-merge")
    print("  the candidates are not terms -- common words are mixed in. Only the ones the model picks are added to the term candidates")
    return 0


def cmd_keyword_frequent_merge(a):
    terms = load(a.terms)
    rep = merge_frequent(terms, a.out_dir)
    save(a.out, terms)
    print(f"words asked {rep['asked']} -- added as terms {len(rep['picked'])}: {', '.join(rep['picked'][:40])}")
    for key in ("stray", "unparsable"):
        if rep[key]:
            print(f"  {key} {len(rep[key])}: {' '.join(rep[key][:10])}")
    return 1 if rep["unparsable"] else 0


def cmd_merge(a):
    doc = load(a.units)
    rep = merge(doc, a.results_dir)
    save(a.out, doc)
    print(f"output files {rep['files']} -- newly filled {rep['new']} -- filled {rep['filled']}/{len(doc['order'])}"
          f" -- missing {len(rep['missing'])} -- empty values {len(rep['empty'])}")
    for key in ("unparsable", "stray", "not_string", "lost_placeholders"):
        if rep[key]:
            print(f"  {key} {len(rep[key])}: {json.dumps(rep[key][:5], ensure_ascii=False)}")
    if rep["stale"]:
        print(f"  stale {len(rep['stale'])}: {json.dumps(rep['stale'][:5], ensure_ascii=False)}"
              " -- these batches asked about a source different from the current one (old batches from before re-segmenting). Their answers were not used for those units")
    if rep["missing"]:
        print("  batch the missing units again with `batches <this output file>` (only those units go out)")
    return 1 if (rep["missing"] or rep["unparsable"]) else 0


def cmd_carry(a):
    old, doc = load(a.old), load(a.units)
    rep = carry(old, doc)
    save(a.out, doc)
    print(f"carried units {rep['carried']}/{len(doc['order'])} (joined from old pieces {len(rep['joined'])})"
          f" -- units to translate fresh {len(rep['fresh'])}"
          f" -- unused old translations {len(rep['unused'])}")
    for label, ids, d in (("joined unit", rep["joined"], doc), ("new unit", rep["fresh"], doc),
                          ("unused old unit", rep["unused"], old)):
        for u in ids[:12]:
            print(f"  {label} {u}: {d['units'][u]['en'][:90]}")
    if rep["unused"]:
        print("  unused old units had their source changed or deleted. Compare them with the new units and confirm the change was intended")
    return 0


def cmd_review_batches(a):
    doc = load(a.translated)
    glossary, patterns = read_glossary(a.glossary)
    os.makedirs(a.out_dir, exist_ok=True)
    plan = write_review_batches(doc, a.out_dir, a.budget, glossary, patterns, read_template(a.template))
    print(f"review batches {len(plan)} -- units {sum(len(x) for x in plan)}")
    return 0


def cmd_apply_review(a):
    doc = load(a.translated)
    rep = apply_review(doc, a.review_dir)
    save(a.out, doc)
    print(f"approved batches {rep['approved']} -- patches {len(rep['patched'])} -- rejected units {len(rep['rejected'])}"
          f" -- units handed to reviewer translation {len(rep['rescue'])}")
    if rep["kept"]:
        print(f"  batches not rejected (score {NO_REJECT_SCORE} or above) {len(rep['kept'])}: "
              f"{json.dumps(rep['kept'][:3], ensure_ascii=False)}")
    if rep["source"]:
        print(f"  batches that put the cause on the source {len(rep['source'])}: {' '.join(rep['source'][:10])}"
              f" -- open that passage in the conversion output before translating again")
    for key in ("unparsable", "unknown", "stray", "stale"):
        if rep[key]:
            print(f"  {key} {len(rep[key])}: {json.dumps(rep[key][:5], ensure_ascii=False)}"
                  + (" -- left unreviewed; review-batches batches them again" if key != "stray" else ""))
    if rep["rejected"] or rep["rescue"]:
        print("  batch the rejected units again with `batches <this output file>` (the review reason goes along as feedback)")
    return 0


def cmd_keyword_batches(a):
    doc = load(a.units)
    os.makedirs(a.out_dir, exist_ok=True)
    names = write_keyword_batches(doc, a.out_dir, read_template(a.template), a.window)
    print(f"windows for term candidates {len(names)} ({a.window} chars per window, whole document)")
    return 0


def cmd_keyword_merge(a):
    terms, unparsable = merge_keywords(a.out_dir)
    extra = load(a.seed) if a.seed else []
    for t in extra:
        if t.lower() not in {x.lower() for x in terms}:
            terms.append(t)
    save(a.out, terms)
    print(f"term candidates {len(terms)} (seeds included {len(extra)}) -- unreadable windows {len(unparsable)} {' '.join(unparsable[:10])}")
    return 1 if unparsable or not terms else 0


def cmd_glossary_batches(a):
    found = load(a.kwic)["terms"]
    os.makedirs(a.out_dir, exist_ok=True)
    names = write_glossary_batches(found, a.out_dir, read_template(a.template))
    print(f"terms {len(found)} -- batches to ask {len(names)} ({GLOSSARY_PER_CALL} per batch)")
    return 0


def cmd_glossary_merge(a):
    glossary, rep = merge_glossary(a.out_dir)
    save(a.out, glossary)
    print(f"terms asked {rep['asked']} -- answered {rep['returned']} -- glossary {len(glossary)}"
          f" -- dropped as polysemous {len(rep['polysemy'])} -- empty answers {len(rep['empty'])}")
    for key in ("long", "stray", "unparsable"):
        if rep[key]:
            print(f"  {key} {len(rep[key])}: {' '.join(rep[key][:10])}")
    if rep["long"]:
        print(f"  renderings longer than {GLOSSARY_VALUE_MAX} chars -- unless they are code identifiers, an explanation came back instead of a mapping. Open them")
    if not glossary:
        print("  the glossary is empty -- stop and find the cause (an empty glossary once went unnoticed through three runs)")
        return 1
    return 1 if rep["unparsable"] else 0


def cmd_formula_batches(a):
    os.makedirs(a.out_dir, exist_ok=True)
    index, failed = write_formula_batches(a.doc_json, a.pdf, a.out_dir, read_template(a.template), a.dpi)
    old = load(a.out) if os.path.exists(a.out) else None
    if old:     # when run again, keep the LaTeX received and the review results, and ask again only for rejected ones
        for fid, entry in index["formulas"].items():
            prev = old["formulas"].get(fid)
            if prev and prev.get("text_layer") == entry["text_layer"] and prev.get("status") != "rejected":
                index["formulas"][fid] = prev
    save(a.out, index)
    print(f"formulas not read {len(index['order'])} -> {a.out_dir} (one question per formula; the images are listed in .prompt.files)")
    trimmed = [f for f in index["order"] if index["formulas"][f].get("trimmed")]
    if trimmed:
        print(f"  formulas with neighbouring lines trimmed off the image edges {len(trimmed)}: {' '.join(trimmed[:12])}{' ...' if len(trimmed) > 12 else ''}"
              f" (the converter's formula box took in body-text lines. Open a few of the trimmed images)")
    if failed:
        print(f"  formulas whose image could not be cropped {len(failed)}: {' '.join(failed[:10])}")
    if not index["order"]:
        print("  no formulas left unread -- skip this stage")
        return 0
    code = 1 if failed else 0
    if a.mark:
        with open(a.mark, encoding="utf-8") as f:
            text = f.read()
        marked, note = mark_formulas(text, index)
        if marked is None:
            print(f"  could not name them: {note} ({a.mark})")
            return 1
        if note:
            print(f"  {a.mark}: {note}")
        else:
            with open(a.mark_out or a.mark, "w", encoding="utf-8") as f:
                f.write(marked)
            print(f"  named {len(index['order'])} placeholders -> {a.mark_out or a.mark} (in the form <!-- formula:f0001 -->. They may be moved during clean-up, but not deleted)")
        suspects = formula_position_suspects(marked, index)
        if suspects:
            print(f"  formulas with a suspicious position {len(suspects)}: {' '.join(sorted(suspects)[:12])} -- ask the model with formula-positions")
    else:
        print("  --mark <markdown> was not given, so the placeholders were not named. Then the placeholders cannot be moved or deleted")
    return code


def cmd_inline_math(a):
    with open(a.source, encoding="utf-8") as f:
        text = f.read()
    doc = load(a.doc_json) if a.doc_json else None
    groups = find_inline_math(text, doc)
    total = sum(len(g["spans"]) for g in groups)
    print(f"broken inline math spans {total} (paragraphs {len({g['line'] for g in groups})})")
    for g in groups[:a.show]:
        print(f"  {g['line'] + 1}: " + " ‖ ".join(sp["text"] for sp in g["spans"][:6]))
    if not a.out_dir:
        print("  --out-dir was not given, so only counted")
        return 0
    if not (doc and a.pdf and a.out):
        print("  writing question files needs --doc-json, --pdf and --out (paragraph images are cropped)")
        return 1
    os.makedirs(a.out_dir, exist_ok=True)
    pages = tuple(int(x) for x in a.pages.split("-")) if a.pages else None
    index = write_inline_batches(text, doc, a.pdf, a.out_dir, read_template(a.template), a.dpi, pages)
    index["source"] = a.source
    save(a.out, index)
    asked = sum(len(index["groups"][g]["spans"]) for g in index["order"])
    print(f"question files {len(index['order'])} -> {a.out_dir} (spans {asked}; paragraph images in .prompt.files). After sending them to a model that reads images, inline-math-apply")
    if index["noimage"]:
        print(f"  spans not asked because the paragraph box was not found {index['noimage']} -- left as they are")
    return 0


def cmd_inline_math_apply(a):
    index = load(a.index)
    with open(a.source, encoding="utf-8") as f:
        text = f.read()
    rep = merge_inline(index, a.out_dir)
    new, done = apply_inline(text, index)
    save(a.index, index)
    if new is None:
        print(done)
        return 1
    with open(a.out, "w", encoding="utf-8") as f:
        f.write(new)
    total = sum(len(index["groups"][g]["spans"]) for g in index["order"])
    print(f"spans {total} -- replaced with `$...$` {done} -- skipped by the model {rep['skip']} -- not accepted {len(rep['rejected'])} -- no answer {len(rep['noanswer'])} -> {a.out}")
    for gid in index["order"]:
        for sp in index["groups"][gid]["spans"]:
            if sp["status"] == "rejected" and a.show > 0:
                a.show -= 1
                print(f"  {gid}.{sp['n']} {sp['text']!r} -> {sp['latex']!r}: {'; '.join(sp['why'])}")
    print("  Spans not accepted and spans skipped stay as in the source. Code cannot see whether the shape (subscripts, fractions) matches the image -- compare a sample against the images")
    return 1 if rep["noanswer"] else 0


def cmd_inline_math_review(a):
    index = load(a.index)
    if a.apply:
        rep = apply_inline_review(index, a.out_dir)
        save(a.index, index)
        print(f"review: approved {rep['approved']} -- patched {len(rep['patched'])} -- rejected {len(rep['rejected'])}"
              f" -- corrected answers that failed the character check {len(rep['bad_patch'])} -- no answer {len(rep['noanswer'])}")
        for gid in index["order"]:
            for sp in index["groups"][gid]["spans"]:
                if sp.get("before_review") and a.show > 0:
                    a.show -= 1
                    print(f"  {gid}.{sp['n']} {sp['before_review']}  ->  {sp['latex']}")
        return 1 if rep["noanswer"] else 0
    os.makedirs(a.out_dir, exist_ok=True)
    names = write_inline_review_batches(index, a.src_dir, a.out_dir, read_template(a.template))
    print(f"review questions {len(names)} -> {a.out_dir} (one paragraph image with that paragraph's spans). After sending them to a model that reads images, other than the one that rendered them, --apply")
    return 0


def cmd_formula_merge(a):
    index = load(a.formulas)
    rep = merge_formulas(index, a.out_dir)
    save(a.out, index)
    print(f"formulas {len(index['order'])} -- received {rep['ok'] + len(rep['watch']) + len(rep['error'])}"
          f" (passed the code checks {rep['ok']}, watch {len(rep['watch'])}, not accepted {len(rep['error'])})"
          f" -- no answer {len(rep['missing'])} -- unreadable answers {len(rep['unparsable'])}")
    for key in ("error", "watch"):
        for fid in rep[key][:a.show]:
            print(f"  {key} {fid}: {'; '.join(index['formulas'][fid]['why'])}")
    return 1 if rep["unparsable"] else 0


def cmd_formula_ocr_merge(a):
    index = load(a.formulas)
    data = load(a.answers)
    library = a.library or (data.get("lib") if isinstance(data, dict) else None) or "ocr"
    answers = data.get("results", data) if isinstance(data, dict) else {}
    rep = merge_formula_ocr(index, answers, library)
    save(a.out, index)
    print(f"formulas {len(index['order'])} ({library}) -- received {rep['ok'] + len(rep['watch']) + len(rep['error'])}"
          f" (passed the code checks {rep['ok']}, watch {len(rep['watch'])}, not accepted {len(rep['error'])}) -- no answer {len(rep['missing'])}")
    for key in ("error", "watch"):
        for fid in rep[key][:a.show]:
            print(f"  {key} {fid}: {'; '.join(index['formulas'][fid]['why'])}")
    return 0


def cmd_formula_review_batches(a):
    index = load(a.formulas)
    os.makedirs(a.out_dir, exist_ok=True)
    names = write_formula_review_batches(index, a.src_dir, a.out_dir, read_template(a.template))
    print(f"review questions {len(names)} -> {a.out_dir}")
    return 0


def cmd_formula_apply_review(a):
    index = load(a.formulas)
    rep = apply_formula_review(index, a.out_dir)
    save(a.out, index)
    done = sum(1 for f in index["formulas"].values() if f.get("reviewed"))
    print(f"approved {rep['approved']} -- patched {len(rep['patched'])} -- rejected {len(rep['rejected'])}"
          f" -- patches not accepted {len(rep['bad_patch'])} -- no verdict {len(rep['unknown'])} -- reviewed formulas {done}/{len(index['order'])}")
    for key in ("patched", "rejected", "bad_patch", "stale", "unknown"):
        if rep[key]:
            print(f"  {key} {len(rep[key])}: {' '.join(rep[key][:15])}")
    return 0


def cmd_formula_positions(a):
    import subprocess
    index = load(a.formulas)
    with open(a.source, encoding="utf-8") as f:
        text = f.read()
    suspects = formula_position_suspects(text, index)
    print(f"formulas {len(index['order'])} -- with a suspicious position {len(suspects)}")
    for fid in sorted(suspects)[:a.show]:
        print(f"  {fid} (page {index['formulas'][fid]['page']}): {'; '.join(suspects[fid])}")
    if not a.out_dir or not suspects:
        return 0
    os.makedirs(a.out_dir, exist_ok=True)

    def render_page(page):
        png = os.path.join(a.out_dir, "page%04d.png" % page)
        if not os.path.exists(png):
            try:
                subprocess.run(["pdftoppm", "-f", str(page), "-l", str(page), "-r", "110", "-png", "-singlefile",
                                a.pdf or index["pdf"], png[:-4]], capture_output=True)
            except FileNotFoundError:
                raise SystemExit("pdftoppm (poppler) is not installed. Cannot make page images")
        return png

    names = write_formula_position_batches(text, index, a.src_dir, a.out_dir, read_template(a.template), render_page)
    print(f"question files {len(names)} -> {a.out_dir} (the page image and the formula image are sent together). After receiving the answers, apply them with formula-move")
    return 0


def cmd_formula_move(a):
    index = load(a.formulas)
    with open(a.source, encoding="utf-8") as f:
        text = f.read()
    new, rep = move_formulas(text, index, a.out_dir)
    with open(a.out, "w", encoding="utf-8") as f:
        f.write(new)
    save(a.formulas_out or a.formulas, index)
    print(f"kept {len(rep['kept'])} -- moved {len(rep['moved'])} (places where a split sentence was joined {len(rep['joined'])})"
          f" -- not applied {len(rep['stale'])} -- no verdict {len(rep['unknown'])}")
    for key in ("moved", "stale", "unknown"):
        if rep[key]:
            print(f"  {key}: {' '.join(rep[key][:15])}")
    return 0


def cmd_formula_apply(a):
    index = load(a.formulas)
    with open(a.source, encoding="utf-8") as f:
        text = f.read()
    new, fallback = apply_formulas(text, index, a.image_prefix)
    if new is None:
        print(fallback)
        return 1
    with open(a.out, "w", encoding="utf-8") as f:
        f.write(new)
    print(f"formulas {len(index['order'])} -- inserted as LaTeX {len(index['order']) - len(fallback)} -- left as images {len(fallback)}")
    left = formula_position_suspects(text, index)
    if left:
        print(f"  formulas with a suspicious position that were not decided {len(left)}: {' '.join(sorted(left)[:12])} (formula-positions)")
    if fallback:
        print(f"  formulas left as images (not reviewed; list them in the report): {' '.join(fallback[:20])}")
    return 0


def cmd_glossary_check(a):
    glossary = load(a.glossary)
    conflicts = glossary_conflicts(glossary)
    kinds = {}
    for c in conflicts["A"]:
        kinds[c["kind"]] = kinds.get(c["kind"], 0) + 1
    print(f"terms {len(glossary)} -- candidates with diverging renderings {len(conflicts['A'])}"
          f" ({', '.join(f'{k} {v}' for k, v in sorted(kinds.items())) or 'none'})"
          f" -- different terms with the same rendering {len(conflicts['B'])} -- Chinese characters or kana {len(conflicts['C'])}")
    for c in conflicts["A"][:a.show]:
        print(f"  [{c['kind']}] {c['word']}: " + " / ".join(f"{k} <- {', '.join(v[:3])}{' ...' if len(v) > 3 else ''}"
                                                          for k, v in c["variants"].items()))
    for c in conflicts["B"][:a.show]:
        print(f"  [same rendering] {c['ko']} <- {', '.join(c['terms'])}")
    for c in conflicts["C"]:
        print(f"  [Chinese characters, kana] {c['term']} -> {c['ko']}")
    if a.json:
        save(a.json, conflicts)
    if a.out_dir:
        os.makedirs(a.out_dir, exist_ok=True)
        names = write_glossary_check_batches(glossary, conflicts, a.out_dir, read_template(a.template),
                                             load(a.kwic) if a.kwic else None)
        print(f"question files {len(names)} -> {a.out_dir} ({GLOSSARY_CHECK_PER_CALL} candidate groups each). After sending them to the model, apply with glossary-fix")
    print("  Candidates are not verdicts -- things rendered differently because the meaning differs (탐색 and 검색) are mixed in. Change only what the model's answer or your own reading supports")
    return 0


def cmd_glossary_fix(a):
    glossary = load(a.glossary)
    before = len(glossary_conflicts(glossary)["A"])
    rep = apply_glossary_fixes(glossary, a.out_dir)
    save(a.out, glossary)
    after = len(glossary_conflicts(glossary)["A"])
    print(f"terms asked {rep['asked']} -- renderings changed {len(rep['changed'])} -- unchanged {rep['same']}"
          f" -- candidates with diverging renderings {before} -> {after}")
    for term, old, new in rep["changed"][:a.show]:
        print(f"  {term}: {old} -> {new}")
    for key in ("stray", "bad", "unparsable"):
        if rep[key]:
            print(f"  {key} {len(rep[key])}: {' '.join(rep[key][:10])}")
    return 1 if rep["unparsable"] else 0


def cmd_style_batches(a):
    doc = load(a.translated)
    os.makedirs(a.out_dir, exist_ok=True)
    names = write_style_batches(doc, a.out_dir, read_template(a.template))
    print(f"sentences ending in polite style {len(style_targets(doc))} -- batches {len(names)} ({STYLE_PER_CALL} sentences per batch)")
    return 0


def cmd_style_merge(a):
    doc = load(a.translated)
    rep = merge_style(doc, a.out_dir)
    save(a.out, doc)
    print(f"changed {rep['changed']} -- unchanged {rep['same']} -- original kept (no answer) {rep['kept']}"
          f" -- batches without output {len(rep['missing_out'])}")
    print("  run fixpunct next -- style correction may have removed sentence-final punctuation again")
    return 0


def cmd_fixpunct(a):
    doc = load(a.translated)
    n = apply_fixpunct(doc)
    save(a.out, doc)
    print(f"re-attached sentence-final punctuation: {n}")
    return 0


def cmd_check(a):
    doc = load(a.translated)
    result = run_checks(doc, load(a.glossary) if a.glossary else None, a.style)
    print_report(result, limit=a.limit)
    reviewer = [u for u in doc["order"] if doc["units"][u].get("author") == "reviewer"]
    unreviewed = [u for u in doc["order"] if doc["units"][u]["ko"] is not None and not doc["units"][u].get("reviewed")]
    if reviewer:
        print(f"  reviewer translations {len(reviewer)}: {' '.join(reviewer[:20])} (list them in the final report)")
    if unreviewed and len(unreviewed) < len(doc["order"]):
        print(f"  units not reviewed {len(unreviewed)}")
    prose = prose_in_assets(doc)
    if prose:
        print(f"  watch: HTML blocks not to translate contain English sentences in {len(prose)} places: " + " | ".join(f"{aid} {head[:40]}" for aid, head in prose[:5]))
    if a.json:
        save(a.json, {**result, "counts": {f"{k[0]}:{k[1]}": v for k, v in result["counts"].items()},
                      "reviewer": reviewer, "unreviewed": unreviewed})
    return 1 if any(r[1] == "error" for r in result["rows"]) else 0


def cmd_assemble(a):
    doc = load(a.translated)
    text, missing = assemble(doc, use_source=a.source_only)
    if os.path.dirname(a.out):
        os.makedirs(os.path.dirname(a.out), exist_ok=True)
    with open(a.out, "w", encoding="utf-8") as f:
        f.write(text)
    if missing:
        print(f"units left in the source language for lack of a translation {len(missing)}: {' '.join(missing[:20])}")
        return 1
    print(f"wrote: {a.out}")
    return 0


def build_parser():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("segment", help="markdown -> units.json")
    s.add_argument("source")
    s.add_argument("--out", required=True)
    s.add_argument("--no-mask", action="store_true", help="do not mask control notation")
    s.add_argument("--style-guide", default=STYLE_GUIDE,
                   help="style guide inserted into both the translation and review templates (append per-document decisions, such as how to handle proper nouns, here)")
    s = sub.add_parser("kwic", help="term list -> usage examples (KWIC)")
    s.add_argument("units")
    s.add_argument("terms", help="JSON array, or a {term: rendering} dict")
    s.add_argument("--out", required=True)
    s.add_argument("--per-term", type=int, default=3)
    s.add_argument("--window", type=int, default=110)
    s = sub.add_parser("keyword-batches", help="whole document -> windows asking for term candidates (20,000 chars each)")
    s.add_argument("units")
    s.add_argument("--out-dir", required=True)
    s.add_argument("--window", type=int, default=KEYWORD_WINDOW)
    s.add_argument("--template", help="term extraction prompt template -- fills {text}")
    s = sub.add_parser("keyword-merge", help="term arrays returned per window -> terms.json")
    s.add_argument("out_dir")
    s.add_argument("--out", required=True)
    s.add_argument("--seed", help="JSON array of terms known in advance, such as a book's index -- added to the candidates")
    s = sub.add_parser("glossary-batches", help="usage examples -> glossary question files (25 terms each)")
    s.add_argument("kwic", help="output of kwic")
    s.add_argument("--out-dir", required=True)
    s.add_argument("--template", help="glossary prompt template -- fills {blocks}")
    s = sub.add_parser("glossary-merge", help="glossary answers -> glossary.json (counts polysemous words, empty answers, long renderings)")
    s.add_argument("out_dir")
    s.add_argument("--out", required=True)
    s = sub.add_parser("formula-batches", help="formulas docling could not read in its JSON -> an image and a question file per formula")
    s.add_argument("doc_json", help="the JSON of the docling conversion")
    s.add_argument("--pdf", required=True)
    s.add_argument("--out-dir", required=True)
    s.add_argument("--out", required=True, help="formulas.json")
    s.add_argument("--template")
    s.add_argument("--dpi", type=int, default=200)
    s.add_argument("--mark", help="name the formula placeholders in this markdown (the conversion output before clean-up, or source.md)")
    s.add_argument("--mark-out", help="where to write the named markdown (if not given, --mark is overwritten)")
    s = sub.add_parser("inline-math", help="find broken inline math spans (with --out-dir, also writes paragraph images and question files)")
    s.add_argument("source", help="the cleaned-up source markdown")
    s.add_argument("--doc-json")
    s.add_argument("--pdf")
    s.add_argument("--out-dir")
    s.add_argument("--out", help="inline.json")
    s.add_argument("--pages", help="ask only about paragraphs in this page range (e.g. 50-69). For testing on a part")
    s.add_argument("--template", help="templates/inline_math.txt -- fills {text}, {spans}")
    s.add_argument("--dpi", type=int, default=200)
    s.add_argument("--show", type=int, default=8)
    s = sub.add_parser("inline-math-apply", help="check the characters of inline math answers (number: LaTeX lines), then insert them into the source as `$...$`")
    s.add_argument("source")
    s.add_argument("--index", required=True)
    s.add_argument("--out-dir", required=True)
    s.add_argument("--out", required=True)
    s.add_argument("--show", type=int, default=10)
    s = sub.add_parser("inline-math-review", help="write review questions comparing accepted inline math against the images (with --apply, applies the answers)")
    s.add_argument("--index", required=True)
    s.add_argument("--src-dir", help="where the paragraph images are (the --out-dir of inline-math)")
    s.add_argument("--out-dir", required=True)
    s.add_argument("--template", help="templates/inline_math_review.txt -- fills {items}")
    s.add_argument("--apply", action="store_true")
    s.add_argument("--show", type=int, default=20)
    s = sub.add_parser("formula-merge", help="formula answers -> formulas.json (checks bracket pairs, equation numbers, missing symbols)")
    s.add_argument("formulas")
    s.add_argument("out_dir")
    s.add_argument("--out", required=True)
    s.add_argument("--show", type=int, default=20)
    s = sub.add_parser("formula-ocr-merge", help="answers of a formula-only recognition library (TexTeller) -> normalization -> formulas.json (the same code checks as formula-merge)")
    s.add_argument("formulas")
    s.add_argument("answers", help="{formula name: LaTeX}, or the {lib, results} written by run_texteller.py")
    s.add_argument("--out", required=True)
    s.add_argument("--library", help="name of the library that produced the answers (default: lib in the answer file)")
    s.add_argument("--show", type=int, default=20)
    s = sub.add_parser("formula-review-batches", help="review questions comparing the LaTeX received against the image (one per formula)")
    s.add_argument("formulas")
    s.add_argument("--src-dir", required=True, help="the folder with the formula images (the --out-dir of formula-batches)")
    s.add_argument("--out-dir", required=True)
    s.add_argument("--template")
    s = sub.add_parser("formula-apply-review", help="apply formula reviews (approve, patch, reject)")
    s.add_argument("formulas")
    s.add_argument("out_dir")
    s.add_argument("--out", required=True)
    s = sub.add_parser("formula-positions", help="find formulas with a suspicious position (with --out-dir, also writes question files for the model)")
    s.add_argument("source")
    s.add_argument("formulas")
    s.add_argument("--src-dir", help="the folder with the formula images (the --out-dir of formula-batches)")
    s.add_argument("--out-dir")
    s.add_argument("--pdf")
    s.add_argument("--template")
    s.add_argument("--show", type=int, default=20)
    s = sub.add_parser("formula-move", help="apply the formula position verdicts (moves only the one marker line)")
    s.add_argument("source")
    s.add_argument("out_dir")
    s.add_argument("--formulas", required=True)
    s.add_argument("--formulas-out")
    s.add_argument("--out", required=True)
    s = sub.add_parser("formula-apply", help="replace formula markers with reviewed LaTeX (unreviewed ones become images). Used on source.md and on the assembled translation")
    s.add_argument("source")
    s.add_argument("formulas")
    s.add_argument("--out", required=True)
    s.add_argument("--image-prefix", default="formulas/", help="path prefixed to the link when a formula is left as an image")
    s = sub.add_parser("glossary-check", help="find candidates with diverging renderings in the glossary (with --out-dir, also writes question files for the model)")
    s.add_argument("glossary")
    s.add_argument("--out-dir")
    s.add_argument("--template")
    s.add_argument("--json", help="all candidates as JSON")
    s.add_argument("--kwic", help="kwic.json -- if given, one usage example from the document goes into the question for each entry")
    s.add_argument("--show", type=int, default=15)
    s = sub.add_parser("glossary-fix", help="apply the answers to glossary-check questions ({English term: new rendering}) to the glossary")
    s.add_argument("out_dir")
    s.add_argument("--glossary", required=True)
    s.add_argument("--out", required=True)
    s.add_argument("--show", type=int, default=20)
    s = sub.add_parser("batches", help="translation batch input files (the whole document the first time, then only untranslated units)")
    s.add_argument("units", help="units.json the first time, translated.json after that")
    s.add_argument("--out-dir", required=True)
    s.add_argument("--budget", type=int, default=3200, help="max source characters per batch (default 3200, about 800 tokens)")
    s.add_argument("--glossary", help="{term: rendering} JSON -- each batch carries only the terms that occur in it")
    s.add_argument("--template", help="prompt template -- fills {input_json} {glossary} {feedback} and writes .prompt.txt")
    s = sub.add_parser("retranslate", help="empty the translations of the units named and send them back to translation")
    s.add_argument("translated")
    s.add_argument("--ids", help="unit ids separated by commas or spaces")
    s.add_argument("--ids-file")
    s.add_argument("--feedback", help="a note for the translator when translating again")
    s.add_argument("--out", required=True)
    s = sub.add_parser("review-flags", help="send units caught by the code checks back to review (glossary not followed, English residue, missing citations)")
    s.add_argument("translated")
    s.add_argument("--glossary")
    s.add_argument("--kinds", default="term,english,citation", help="from term,english,citation,number")
    s.add_argument("--out", required=True)
    s = sub.add_parser("convert-check", help="check that decimals and percentages in the PDF text layer are in the converted markdown (dropped table cells)")
    s.add_argument("markdown")
    s.add_argument("--pdf", required=True)
    s.add_argument("--show", type=int, default=40)
    s = sub.add_parser("keyword-heads", help="add words that occur in several compounds as stand-alone term candidates (before kwic)")
    s.add_argument("terms")
    s.add_argument("units")
    s.add_argument("--out", required=True)
    s.add_argument("--min-terms", type=int, default=3)
    s.add_argument("--min-count", type=int, default=5)
    s = sub.add_parser("keyword-frequent", help="find frequent words with no stand-alone entry (with --out-dir, also writes question files asking the model whether they are terms)")
    s.add_argument("terms")
    s.add_argument("units")
    s.add_argument("--out-dir")
    s.add_argument("--template", help="templates/keyword_frequent.txt -- fills {blocks}")
    s.add_argument("--per-10k", type=float, default=8.0, help="at least this many times per 10,000 words of text")
    s.add_argument("--min-count", type=int, default=6)
    s.add_argument("--limit", type=int, default=80)
    s.add_argument("--show", type=int, default=30)
    s = sub.add_parser("keyword-frequent-merge", help="add the words picked in the answers to keyword-frequent questions ({terms: [...]}) to the term candidates")
    s.add_argument("terms")
    s.add_argument("--out-dir", required=True)
    s.add_argument("--out", required=True)
    s = sub.add_parser("merge", help="batch outputs -> translated.json")
    s.add_argument("units", help="units.json the first time, translated.json after that")
    s.add_argument("results_dir")
    s.add_argument("--out", required=True)
    s = sub.add_parser("carry", help="old translated.json -> new units.json (moves translations onto units with the same source)")
    s.add_argument("old", help="translated.json from before the edit")
    s.add_argument("units", help="units.json segmented again from the edited source.md")
    s.add_argument("--out", required=True)
    s = sub.add_parser("review-batches", help="review batch input files (units that have a translation and have not been reviewed yet)")
    s.add_argument("translated")
    s.add_argument("--out-dir", required=True)
    s.add_argument("--budget", type=int, default=3200, help="max source + translation characters per batch")
    s.add_argument("--glossary")
    s.add_argument("--template", help="review prompt template -- fills {trans_json} {glossary}")
    s = sub.add_parser("apply-review", help="apply review outputs (approve, patch, reject, reject limit)")
    s.add_argument("translated")
    s.add_argument("review_dir")
    s.add_argument("--out", required=True)
    s = sub.add_parser("style-batches", help="sentences ending in polite style -> style correction question files (10 sentences each)")
    s.add_argument("translated")
    s.add_argument("--out-dir", required=True)
    s.add_argument("--template", help="style prompt template -- fills {sentences}")
    s = sub.add_parser("style-merge", help="apply style correction answers (number:sentence lines or JSON)")
    s.add_argument("translated")
    s.add_argument("out_dir")
    s.add_argument("--out", required=True)
    s = sub.add_parser("despace", help="remove spaces the converter inserted (without --out, only counts)")
    s.add_argument("path", help="source.md or translated.json (for .json, fixes the translations and the lines not translated)")
    s.add_argument("--out")
    s.add_argument("--korean", action="store_true", help="when the markdown is a translation: also attach particles spaced after Latin text")
    s.add_argument("--show", type=int, default=12, help="how many changed places to show")
    s = sub.add_parser("fixpunct", help="re-attach lost sentence-final punctuation (run last)")
    s.add_argument("translated")
    s.add_argument("--out", required=True)
    s = sub.add_parser("check", help="deterministic checks")
    s.add_argument("translated")
    s.add_argument("--glossary")
    s.add_argument("--style", default="da", choices=["da", "none"], help="target style (default da: plain declarative -다)")
    s.add_argument("--json", help="write the full result as JSON")
    s.add_argument("--limit", type=int, default=30)
    s = sub.add_parser("assemble", help="translated.json -> markdown")
    s.add_argument("translated")
    s.add_argument("--out", required=True)
    s.add_argument("--source-only", action="store_true", help="join the source back without translations (round-trip test)")
    sub.add_parser("selftest", help="test that planted defects are caught")
    # There is no command-line option that accepts answers without a provenance stamp. One was added twice, and both times gemma-4-31b attached it
    # on its own (2026-12-08): when it showed in the help, after editing answer files (run-002); when hidden from the help, by grepping this source (run-003).
    return p


COMMANDS = {
    "segment": cmd_segment, "kwic": cmd_kwic, "batches": cmd_batches, "merge": cmd_merge, "carry": cmd_carry,
    "review-batches": cmd_review_batches, "apply-review": cmd_apply_review, "fixpunct": cmd_fixpunct,
    "despace": cmd_despace,
    "keyword-batches": cmd_keyword_batches, "keyword-merge": cmd_keyword_merge,
    "glossary-batches": cmd_glossary_batches, "glossary-merge": cmd_glossary_merge,
    "glossary-check": cmd_glossary_check, "glossary-fix": cmd_glossary_fix,
    "retranslate": cmd_retranslate, "review-flags": cmd_review_flags, "convert-check": cmd_convert_check,
    "keyword-heads": cmd_keyword_heads, "inline-math": cmd_inline_math, "inline-math-apply": cmd_inline_math_apply, "inline-math-review": cmd_inline_math_review, "keyword-frequent": cmd_keyword_frequent, "keyword-frequent-merge": cmd_keyword_frequent_merge,
    "formula-batches": cmd_formula_batches, "formula-merge": cmd_formula_merge, "formula-ocr-merge": cmd_formula_ocr_merge,
    "formula-review-batches": cmd_formula_review_batches, "formula-apply-review": cmd_formula_apply_review,
    "formula-positions": cmd_formula_positions, "formula-move": cmd_formula_move,
    "formula-apply": cmd_formula_apply,
    "style-batches": cmd_style_batches, "style-merge": cmd_style_merge,
    "check": cmd_check, "assemble": cmd_assemble, "selftest": lambda a: selftest(),
}


UNSIGNED_NOTICE = """  answers without a provenance stamp {n}: {names}
    These answers were not used. They were not written by the model-calling tool (there is no .out.meta.json next to the answer, or the hash of the prompt or of the answer differs).
    Only the calling tool writes answer files -- answers that the model of this session wrote itself after reading the prompt are not accepted.
    What to do: delete those .out.json files and send the prompts again through the calling tool (the environment's subagent-call skill).
    If you were editing an answer because it could not be read (unparsable): do not edit the answer file; show the user the batch name and that part of the answer.
    If there is no calling tool: stop here and report to the user "there is no model-calling tool". Do not report this stage as done."""


def main(argv=None) -> int:
    a = build_parser().parse_args(argv)
    code = COMMANDS[a.cmd](a)
    if UNSIGNED:
        print(UNSIGNED_NOTICE.format(n=len(UNSIGNED), names=" ".join(UNSIGNED[:10])))
        return 1
    return code


if __name__ == "__main__":
    sys.exit(main())
