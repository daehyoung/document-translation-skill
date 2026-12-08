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
  batches   units.json -> batch input files (b0001.in.json ...)
  merge     batch outputs ({id: translation}) -> translated.json; missing ids go to the next batch
  carry     old translated.json -> new units.json; moves translations onto units with the same source (after editing source.md and segmenting again)
  review-batches / apply-review
            send source and translation side by side to review; apply approve / patch / reject (two rejects -> reviewer translation)
  style-batches / style-merge
            send only sentences ending in polite style (`합니다`체), 10 at a time, to be corrected to plain declarative style (`-다`) (optional)
  fixpunct  re-attach lost sentence-final punctuation, using the mark from the source (after every LLM stage, last)
  check     deterministic checks -> report (exit code 1 if there are errors)
  assemble  translated.json -> translated markdown
  selftest  test that planted defects are caught and that segmenting and joining again loses no source character (round-trip)

Python 3.9+, standard library only.  Run: python3 -I tr_tool.py <command> ...
"""
from __future__ import annotations

import argparse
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
            elif HTML_START.match(line):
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
        if name in applied:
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
        doc["applied_reviews"].append(name)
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
    urls = [(m.group(1) or m.group(0)).rstrip(".,;:") for m in URL.finditer(src)]  # a sentence-final period is not part of the URL
    lost_url = [u for u in urls if u not in tgt]
    if lost_url:
        found.append(("watch", "url", "URL from the source is missing: " + " ".join(lost_url[:2])))
    lost_num = [x for x in NUMBER.findall(src) if x not in tgt]
    if lost_num:
        found.append(("watch", "number", "number from the source is missing (unmeasured check): " + " ".join(lost_num[:3])))
    return found


def run_checks(doc, glossary=None, style="da"):
    control = compile_masks(doc.get("mask_patterns", MASK_PATTERNS))
    rows, counts = [], {}
    formal, plain, sentence_units = [], 0, 0
    for uid in doc["order"]:
        unit = doc["units"][uid]
        source, _ = unmask(unit["en"], unit["masks"])
        if unit["ko"] is None:
            rows.append((uid, "error", "missing", "no translation"))
            continue
        for level, name, note in check_pair(source, unit["ko"], control):
            rows.append((uid, level, name, note))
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
            normalized = Lemma.normalize(unmask(unit["en"], unit["masks"])[0])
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


def selftest() -> int:
    global ALLOW_UNSIGNED
    failures = []
    selftest_signed(lambda cond, label: failures.append(label) if not cond else None)
    ALLOW_UNSIGNED = True   # the tests below write answer files directly to imitate model output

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
    if a.json:
        save(a.json, {**result, "counts": {f"{k[0]}:{k[1]}": v for k, v in result["counts"].items()},
                      "reviewer": reviewer, "unreviewed": unreviewed})
    return 1 if any(r[1] == "error" for r in result["rows"]) else 0


def cmd_assemble(a):
    doc = load(a.translated)
    text, missing = assemble(doc, use_source=a.source_only)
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
    s = sub.add_parser("batches", help="translation batch input files (the whole document the first time, then only untranslated units)")
    s.add_argument("units", help="units.json the first time, translated.json after that")
    s.add_argument("--out-dir", required=True)
    s.add_argument("--budget", type=int, default=3200, help="max source characters per batch (default 3200, about 800 tokens)")
    s.add_argument("--glossary", help="{term: rendering} JSON -- each batch carries only the terms that occur in it")
    s.add_argument("--template", help="prompt template -- fills {input_json} {glossary} {feedback} and writes .prompt.txt")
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
    "keyword-batches": cmd_keyword_batches, "keyword-merge": cmd_keyword_merge,
    "glossary-batches": cmd_glossary_batches, "glossary-merge": cmd_glossary_merge,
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
