#!/usr/bin/env python3
"""
parse_sct.py — Separate the prose of a U.S. Supreme Court opinion from its citations.

Reads opinions as JSON files (the text as CourtListener supplies it) and
writes two files for each case:

  <CaseName>-<docket>.csv            one row per element of the opinion
  <CaseName>-<docket>-redline.html   the opinion, showing what the parser
                                     removed (struck through) and inserted
                                     (green: spoken footnote cues)

Each CSV row is one "element" of an opinion:
  [0] corrections      always empty — reserved for the human reviewer
  [1] counter          incrementing record number (per case)
  [2] case_name        from JSON metadata
  [3] docket_number    from JSON metadata
  [4] author           opinion author (e.g. "Justice Alito", "Justice Thomas
                       (concurring)", "Per Curiam")
  [5] heading          a section heading numeral ("II", "A", "1")
  [6] sentence         a substantive sentence (embedded reporter cites removed;
                       trailing footnote reference reported as "Footnote N")
  [7] citation         a citation sentence
  [8] footnote_sentence  substantive sentence inside a footnote
  [9] footnote_citation  citation sentence inside a footnote

Each row fills [1]-[4] plus exactly one of [5]-[9].

Usage:
    python3 parse_sct.py --file path.json
    python3 parse_sct.py --input DIR
Either takes --output DIR; without it, files go to _Output/ beside this script.
"""

import argparse
import csv
import json
import os
import re
import sys


# --------------------------------------------------------------------------
# Constants and regexes
# --------------------------------------------------------------------------

WATERMARK = "Page Proof Pending Publication"
RE_WATERMARK = re.compile(r"^\s*Page\s+Proof\s+Pending\s+Publication\s*$")

# The same watermark is often broken over several lines of a page: "Page" at
# the left margin, then "Proof", "Pending" and "Publication" dropped into the
# lines below, sometimes glued to a word ("muchProof"). All four have to turn
# up in that order, close together, so that the ordinary words are left alone.
RE_SPLIT_WATERMARK = re.compile(
    r"^(Page)\b(?:(?!Page|Proof).){0,200}?(Proof)(?:(?!Pending).){0,200}?"
    r"(Pending)(?:(?!Publication).){0,200}?(Publication)", re.M | re.S)

# Running heads that mark pages we process or skip.
RE_HEAD_COURT = re.compile(r"^Opinion of the Court$", re.I)
RE_HEAD_PERCURIAM = re.compile(
    r"^(?:Per Curiam|Order(?: in Pending Case)?|Decree)$", re.I)
RE_HEAD_STATEMENT = re.compile(
    r"^Statement of (?P<name>[A-Za-z’'\- ]+?),\s*(?:C\.\s*)?J\.$", re.I)
RE_HEAD_JUSTICE = re.compile(
    r"^(?P<name>[A-Za-z’'\- ]+?),\s*(?:C\.\s*)?J\.,\s*(?P<role>.+)$"
)
RE_HEAD_OPINION_OF = re.compile(
    r"^Opinion of (?P<name>[A-Za-z’'\- ]+?),\s*(?:C\.\s*)?J\.$", re.I
)
# An opinion written jointly: "BREYER, SOTOMAYOR, and KAGAN, JJ., dissenting",
# "Opinion of Stevens and Souter, JJ."
_SURNAME = r"[A-Z][A-Za-z’'\-]+"
_JOINT_NAMES = (_SURNAME + r"(?:(?:,?\s+and\s+|,\s*)" + _SURNAME + r")+")
RE_NAME_SEP = re.compile(r",?\s+and\s+|,\s*")
RE_HEAD_JOINT = re.compile(
    r"^(?P<names>" + _JOINT_NAMES + r"),\s*JJ\.,\s*(?P<role>.+)$")
RE_HEAD_JOINT_OPINION_OF = re.compile(
    r"^Opinion of (?P<names>" + _JOINT_NAMES + r"),\s*JJ\.$")
RE_SEPARATE_ROLE = re.compile(
    r"concurring|dissenting|respecting|statement|in chambers", re.I)
RE_HEAD_APPENDIX = re.compile(r"^Appendix", re.I)
RE_HEAD_SYLLABUS = re.compile(r"^Syllabus$", re.I)

# The lowercase bits of an all-capitals case name ("v. McKESSON CORP.",
# "UNITED STATES ex rel. ..."), removed before testing whether a line is the
# second line of a long name that wrapped in the page header.
RE_CAPTION_LOWERCASE = re.compile(
    r"\bv\.|\bvs\.|\bet al\.|\bex rel\.|\b(?:Mc|Mac|De|Di|Du|La|Le)(?=[A-Z])")

# Page header (first line of a page): "528   MAHMOUD v. TAYLOR",
# "Cite as: ...", or "(Slip Opinion)   Cite as: ..."
RE_PAGE_HEADER = re.compile(
    r"^\s*(\d{1,4}\s+\S.*|Cite as:\s.*|\(Slip Opinion\).*|"
    r"\(Preliminary Print\).*)$"
)

# Footnote marker: a line that is only a number, indented at most 5 spaces.
RE_FOOTNOTE_MARKER = re.compile(r"^\s{1,5}(\d{1,2})\s*$")

# Star footnote (front-matter counsel/amici notes): "  *Briefs of amici..."
# A capital or an opening quotation mark has to follow: "*3" is a page number
# in an online cite, and "* * *" is a divider.
RE_STAR_FOOTNOTE = re.compile(r"^\s{0,5}\*\s?(?=[A-Z“‘`\"\[])")

# ... and the ones that are about counsel, which are not opinion text. The
# rest are the justice's own notes (Trump v. Cook, Justice Jackson's).
RE_COUNSEL_NOTE = re.compile(
    r"Briefs? of\b|Together with\b|"
    r".{0,1500}?\bf(?:i)?led (?:a )?briefs?\b.{0,300}?\bamic", re.S)

# The "*" in the body that a justice's own note hangs on is changed to this
# character, so that it can't be mistaken for any other asterisk.
STAR_REF = "\ue000"
RE_BODY_STAR = re.compile(r"(?<=[A-Za-z0-9.,;:?!’”\"'\)\]])\*(?![\d*])")

# Slip-opinion footnote zone delimiter: a line of em-dashes/underscores
RE_FN_DELIMITER = re.compile(r"^\s*[—–_-]{4,}\s*$")

# Slip-opinion footnote marker: number then text on the same line
RE_FN_INLINE_MARKER = re.compile(r"^\s{0,5}(\d{1,2})\s+\S")

# Leaked HTML markup from CourtListener ("</pre><span class=...>")
RE_HTML_TAG = re.compile(r"</?[a-zA-Z][^>\n]{0,200}>")

# After a period, this pattern means the period belonged to a journal-name
# abbreviation, not a sentence end: up to two more abbreviated words and
# then a journal designator ("L. Rev.", "L. J.", "J. Legis.", "Rev. 1756")
RE_JOURNAL_AHEAD = re.compile(
    r"\s+(?:[A-Z][A-Za-z’']{0,10}\.\s+){0,2}"
    r"(?:L\.\s?Rev\.|L\.\s?J\.|J\.\s?(?:L\.|Legal|Legis|Econ|Pol|Int)|"
    r"Rev\.\s?\d|J\.\s?\d)"
)

# Section heading: a centered Roman numeral, letter, or number ("II","A","a","1").
RE_HEADING_TOKEN = re.compile(r"^([IVXLC]{1,6}|[A-Ha-h]|\d{1,2})$")

# Author announcement lines at the start of an opinion body.
RE_AUTHOR_DELIVERED = re.compile(
    r"(?:CHIEF\s+|Chief\s+)?(?:JUSTICE|Justice)\s+(?P<name>[A-Z][A-Za-z’'\-]+)"
    r"(?:,\s*with whom.*?)?"
    r"\s*(?:,\s*)?(?P<role>delivered the opinion of the Court|"
    r"announced the judgment of the Court.*?|"
    r"concurring in (?:the judgment|part).*?|"
    r"concurring.*?|dissenting.*?)[.,]",
    re.S,
)

# The same announcement for one justice or several: "JUSTICE BREYER, JUSTICE
# SOTOMAYOR, and JUSTICE KAGAN, dissenting."
_BYLINE_NAME = (r"(?:CHIEF\s+|Chief\s+)?(?:JUSTICE|Justice)\s+"
                r"[A-Z][A-Za-z’'\-]+")
RE_BYLINE = re.compile(
    r"(?P<who>" + _BYLINE_NAME
    + r"(?:(?:\s*,\s*and|\s*,|\s+and)\s+" + _BYLINE_NAME + r")*)"
    r"(?:,\s*with\s+whom.{0,300}?)?"
    r"[,\s]*(?P<role>delivered the opinion of the Court|"
    r"announced the judgment of the Court|"
    r"concurring[^.]{0,100}(?=\.)|dissenting[^.]{0,100}(?=\.))",
    re.S,
)

# The title that opens an appendix, on a line of its own
RE_APPENDIX_TITLE = re.compile(r"^\s*APPENDI(?:X|CES)\b")

# Reporter citation core: "431 U. S. 563", "597 U. S., at 522", "31 F. 4th 100"...
_REPORTERS = (
    r"U\.\s?S\.C\.\s?App\.|U\.\s?S\.\s?C\.|U\.\s?S\.|S\.\s?Ct\.|"
    r"L\.\s?Ed\.\s?2d|L\.\s?Ed\.|F\.\s?Supp\.\s?[23]d|F\.\s?Supp\.|"
    r"F\.\s?4th|F\.\s?3d|F\.\s?2d|F\.|"
    r"So\.\s?[23]d|P\.\s?[23]d|N\.\s?E\.\s?[23]d|N\.\s?W\.\s?[23]d|"
    r"S\.\s?E\.\s?[23]d|S\.\s?W\.\s?[23]d|A\.\s?[23]d|"
    r"Wall\.|How\.|Cranch|Dall\.|Pet\.|Wheat\.|Black(?=,?\s+(?:at\s+)?\d)|Stat\."
)
RE_REPORTER_CITE = re.compile(
    r"(?<![\d$][,.:])(?<!\d)\d{1,4}\s+(?:" + _REPORTERS + r")"
    r"(?:,?\s+(?:at\s+)?\d{1,5}(?:\s*[–\-]\s*\d{1,5})?)*"  # page / pin cites
    r"(?:,\s*(?:and\s+)?n{1,2}\.\s*\d+(?:\s*[–\-]\s*\d+)?)*"  # ", n. 4"
)


def _load_reporters():
    """reporters.txt as regex alternatives, longest name first. Spaces are
    optional, because the Court prints "N. Y. 2d" and others "N.Y.2d"."""
    alts = []
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "reporters.txt")
    with open(path, encoding="utf-8") as f:
        names = [ln.strip() for ln in f if ln.strip() and ln[0] != "#"]
    for name in sorted(names, key=len, reverse=True):
        parts = re.findall(r"[^\s.]+\.?|\.", name)
        alt = parts[0] and re.escape(parts[0])
        for prev, part in zip(parts, parts[1:]):
            # after a full stop the space is optional; between two plain
            # words ("Ohio App.") it is not
            alt += (r"\s?" if prev.endswith(".") else r"\s") + re.escape(part)
        alts.append(alt.replace("'", "[’']"))
    return "|".join(alts)


# The names in reporters.txt include short, common abbreviations ("Md.",
# "A."), so they count only when a page number follows as well. The court
# and year go with them: "6 Abb. N. Cas. 474, 479-495 (NY Sup. Ct. 1879)".
# A number followed by another abbreviation is the volume of a parallel
# cite, not a page: "96 Md. 232, 236-239, 53 A. 923".
_LISTED_PAGE = (r"\d{1,5}[ab]?\b(?:\s*[–\-]\s*\d{1,5}[ab]?\b)?"
                r"(?!\s+[A-Z][\w’']*\.)")
_LISTED_NOTE = r"(?:,\s*(?:and\s+)?n{1,2}\.\s*\d+(?:\s*[–\-]\s*\d+)?)*"
_LISTED_PAGES = (
    r"(?:,?\s+(?:at\s+)?(?:" + _LISTED_PAGE + r"|_{2,}))"
    r"(?:,\s*(?:at\s+)?(?:" + _LISTED_PAGE + r"|_{2,}))*" + _LISTED_NOTE
)
_LISTED_YEAR = r"(?:,?\s*\([^()]{0,40}\b(?:1[5-9]|20)\d\d\))?(?:\s*\([Tt]able\))?"
_STAR_PAGES = (r"(?:,\s*(?:at\s+)?\*\d+(?:\s*[–\-]\s*\*?\d+)?)*"
               + _LISTED_NOTE)
RE_LISTED_CITE = re.compile(
    r"\b(?P<core>\d{1,4}\s+(?:" + _load_reporters() + r"))"
    + _LISTED_PAGES + _LISTED_YEAR
    # Westlaw and Lexis: "2022 WL 1062315, *3 (WDNY, Sept. 14, 2021)"
    + r"|\b(?P<wl>\d{4}\s+(?:WL|(?:[A-Z][\w.]*\s+){1,4}LEXIS)\s+\d+)"
    + _STAR_PAGES + _LISTED_YEAR
)

# Non-case authorities: if a sentence names one of these AND ends with a
# locator (pin cite / paragraph / page numbers, optionally followed by
# parentheticals), it is a citation, not prose. A substantive sentence
# like "The Federalist No. 70 makes clear that..." keeps its prose ending
# and is unaffected.
RE_NONCASE_AUTHORITY = re.compile(
    r"\bThe Federalist\b|\bCong\.\s?(?:Globe|Rec\.)|\bAnnals of Cong|"
    r"\bDeclaration of Independence\b|\bArticles of Confederation\b|"
    r"\bL\.\s?Rev\.|\bL\.\s?J\.|\bJ\.\s?Legis|¶|"
    r"\bH\.\s?R\.\s?Rep\.|\bS\.\s?Rep\.|\bH\.\s?R\.\s?Doc\.|"
    r"\bExec\.\s?Order\b|\bFed\.\s?Reg\.|\bProc\.\s?No\."
)

# "Act of Feb. 4, 1887, 24 Stat. 379." — statute session-law citations
RE_ACT_OF = re.compile(r"^Act of [A-Z][a-z]{2,4}\.?\s?\d{1,2},\s?\d{4}\b")
RE_CITE_TAIL = re.compile(
    r"(?:\d+[a-z]?|\d+\s?[–\-]\s?\d+[a-z]?|_{2,})\s*"
    r"(?:\([^()]{0,300}\)\s*){0,3}\.$"
)

# Generic scholarly/historical citation test ("G. Wood, The Creation of the
# American Republic, 1776–1787, p. 136 (1998)."): a citation-style locator
# marker plus NO finite verb outside parentheticals and quotes. Titles are
# capitalized, so a lowercase finite verb marks real prose.
RE_CITE_MARKER = re.compile(
    r"\([^()]{0,40}\d{4}\)|,\s*pp?\.\s|,\s*pt\.\s|,\s*col\.\s|,\s*ch\.\s|"
    r"\bid\.,\s*at\s|\(slip op\.|;\s*see\b|\bNo\.\s*\d|"
    # ", at N" close to the sentence start is a short-form pin cite
    # ("Rep., at 728", "Hearings on S. 715, at 687"); deeper in, it is
    # too often prose, so it does not count as a marker there
    r"^[“”\"'‘’ (]{0,3}[A-Z][\w.,’'&§ \-]{0,30},\s*at\s+[\d_]|"
    r"\bFed\.\s?Reg\.|\bSess\."
)
RE_FINITE_VERB = re.compile(
    r"\b(?:is|are|was|were|be|been|being|has|have|had|do|does|did|will|"
    r"would|shall|should|may|might|must|can|could|hold|holds|held|"
    r"explain|explains|explained|argue|argues|argued|conclude|concludes|"
    r"concluded|note|notes|noted|observe|observes|observed|reason|reasons|"
    r"reasoned|state|states|stated|say|says|said|write|writes|wrote|"
    r"recognize|recognizes|recognized|reject|rejects|rejected|agree|"
    r"agrees|agreed|find|finds|found|require|requires|required|remain|"
    r"remains|remained|apply|applies|applied|mean|means|meant|make|makes|"
    r"made|give|gives|gave|take|takes|took|come|comes|came|go|goes|went|"
    r"seem|seems|seemed|suggest|suggests|suggested|contend|contends|"
    r"contended|assert|asserts|asserted|claim|claims|claimed|decide|"
    r"decides|decided|provide|provides|provided|become|becomes|became|"
    r"describe|describes|described|discuss|discusses|discussed|address|"
    r"addresses|addressed|consider|considers|considered|include|includes|"
    r"included|involve|involves|involved|permit|permits|permitted|allow|"
    r"allows|allowed|prohibit|prohibits|prohibited|turn|turns|turned|"
    r"depend|depends|depended|begin|begins|began|adopt|adopts|adopted|"
    r"identify|identifies|identified|affirm|affirms|affirmed|reverse|"
    r"reverses|reversed|vacate|vacates|vacated|deny|denies|denied|"
    r"emphasize|emphasizes|emphasized|use|uses|used|appear|appears|"
    r"appeared|show|shows|showed|sue|sues|sued|file|files|filed|seek|"
    r"seeks|sought|rule|rules|ruled|issue|issues|issued|enact|enacts|"
    r"enacted|pass|passes|passed|create|creates|created|establish|"
    r"establishes|established|order|orders|ordered|receive|receives|"
    r"received|pay|pays|paid|sell|sells|sold|run|runs|ran|lead|leads|"
    r"led|keep|keeps|kept|leave|leaves|left|get|gets|got|know|knows|"
    r"knew|think|thinks|thought|believe|believes|believed|want|wants|"
    r"wanted|need|needs|needed|tell|tells|told|ask|asks|asked|call|"
    r"calls|called|try|tries|tried|feel|feels|felt|live|lives|lived|"
    r"work|works|worked|offer|offers|offered|serve|serves|served|help|"
    r"helps|helped|exist|exists|existed|occur|occurs|occurred|follow|"
    r"follows|followed|grant|grants|granted|intend|intends|intended|"
    r"confirm|confirms|confirmed|invite|invites|invited|factor|factors|"
    r"factored|read|reads|attempt|attempts|attempted|justify|justifies|"
    r"justified|originate|originates|originated|fall|falls|fell)\b"
)

# Lowercase personal pronouns and demonstratives mark prose even when the
# sentence's verb is missing from RE_FINITE_VERB ("this Court honored the
# Convention's choice..."). Citations never contain them outside
# parentheticals (which are removed before this test), and Bluebook titles
# capitalize them, so lowercase occurrences are a reliable prose signal.
RE_PROSE_PRONOUN = re.compile(
    r"\b(?:we|our|us|he|she|it|its|his|her|hers|they|their|them|"
    r"this|these|those|who|whom|whose|you|your)\b"
)

# A web address, including the spaces pdftotext inserts where a URL wrapped
# across lines ("https://www. montgomerymag.com/...", "press-releases/2019
# /02/25/..."): a space continues the URL when the text before it ends in,
# or the text after it starts with, a URL joiner (/ . _ % -). Without the
# continuation, fragments like "who-we-are" leak out as prose verbs.
RE_URL = re.compile(
    r"(?:https?://|www\.)[^\s,;()]*"
    r"(?:(?:(?<=[/._%\-])\s+|\s+(?=[/._%\-]))[^\s,;()]+)*"
)

# Signals that a sentence is a pure citation.
CITE_STARTERS = (
    "See also", "See, e. g.", "See, e.g.", "See,", "See id.", "See ibid",
    "See", "Ibid", "Id.", "But see", "But cf.", "Cf.", "Accord", "Compare",
    "Contra", "E. g.", "E.g.",
    "Brief for", "Supp. Brief", "Brief in Opposition", "App.", "Tr. of Oral Arg",
    "Pet. for Cert", "Reply Brief", "Record", "Amdt.", "Art.",
    "U. S. Const",
)

# Abbreviations after which a period does NOT end a sentence.
ABBREVIATIONS = {
    "v", "vs", "u", "s", "c", "j", "jj", "cj", "jr", "sr", "mr", "mrs", "ms",
    "dr", "prof", "hon", "rev", "gen", "sen", "rep", "gov", "atty",
    "inc", "co", "corp", "ltd", "assn", "assoc", "bros", "dept", "dist",
    "div", "ed", "eds", "e", "g", "i", "etc", "cf", "et", "al",
    "no", "nos", "art", "amdt", "amend", "cl", "sec", "secs", "stat", "supp",
    "ann", "ch", "chs", "p", "pp", "n", "nn", "l", "univ", "acad", "inst",
    "comm", "commn", "cong", "sess", "reg", "fed", "cir", "ct", "sup", "app",
    "crim", "civ", "proc", "evid", "prac", "tit", "pt", "vol", "op", "misc",
    "tr", "aff", "affs", "decl", "doc", "docs", "ex", "exs", "fig", "st",
    "ave", "blvd", "mt", "ft", "bros", "cert", "arg", "pet", "educ", "natl",
    "intl", "soc", "sci", "med", "mgmt", "serv", "servs", "bd", "cty", "sch",
    "amdts", "const", "pub", "regs", "ins", "exec", "mfg", "pol", "pharm",
    "hosp", "mktg", "indus", "elec", "tel", "transp", "sav", "mut", "bldg",
    "rel", "util", "constr", "auth", "admin", "dept", "assn", "lt", "sgt", "col", "capt", "maj",
    "cmdr", "adm", "cpl", "pvt", "cls", "subd", "subsec",
    # months
    "jan", "feb", "mar", "apr", "jun", "jul", "aug", "sept", "sep", "oct",
    "nov", "dec",
    # states / places commonly abbreviated in cites
    "ala", "alas", "ariz", "ark", "cal", "calif", "colo", "conn", "del",
    "fla", "ga", "haw", "ill", "ind", "kan", "ky", "la", "me", "md", "mass",
    "mich", "minn", "miss", "mo", "mont", "neb", "nev", "okla", "ore", "pa",
    "tenn", "tex", "vt", "va", "wash", "wis", "wyo", "torr",
    # "Goodell v. Jackson ex dem. Smith, 20 Johns. 693 (N. Y. Ct. Corr. Errors"
    "dem", "corr",
}

# Abbreviations recognized only when capitalized: their lowercase forms are
# ordinary words that legitimately end sentences ("I am.", "the wall.",
# "the bus."), but as capitalized cite tokens they are always abbreviations
# ("2 Am. Jur.", "17 Wheat. 316", "131 Harv. L. Rev. 1756"). Harvested from
# the 200-case corpus by harvest_abbreviations.py (journal names, old
# reporters, record cites), plus predictable journal/reporter names.
CAP_ABBREVIATIONS = {
    "abb", "am", "appx", "eng", "barb", "burr", "bus", "ca", "cas", "chi",
    "colum", "cos", "dall", "eq", "exh", "geo", "harv", "hist", "nw",
    "pr", "rcd", "rec", "res", "rich", "rptr", "stan", "stats", "temp",
    "vern", "ves", "wall", "wend", "wheat",
    "vand", "buff", "brook", "legis", "phil", "mag", "bull", "wkly",
    "econ", "wm", "duq", "urb", "denv", "hous", "jur",
    "how", "binn", "cow", "den", "hill", "johns", "paige", "sand",
    "watts", "yeates", "lofft",
}

FIELDNAMES = [
    "corrections",   # column A: left empty by the parser; a human reviewer
                     # flags and fixes errors here (audited later to
                     # improve the parser)
    "counter", "case_name", "docket_number", "author",
    "heading", "sentence", "citation", "footnote_sentence", "footnote_citation",
]


# --------------------------------------------------------------------------
# Ligature repair (pdftotext dropped "fi"/"fl" ligatures: "fve" -> "five")
# --------------------------------------------------------------------------

# Everyday words that the system dictionary does not have.
_EXTRA_WORDS = {"contend", "began", "became", "earlier", "purportedly", "airline",
                "offshore", "girlfriend", "meantime", "longstanding",
                "marketplace", "worldwide", "anymore", "airborne",
                "fax", "confer", "classify", "refile", "refiling", "fleeing",
                "rifles", "muffler", "mufflers", "firearm", "wildfire",
                "firefighter", "factfinder", "oilfield", "nonfinal",
                "nonofficer", "decertified", "preratification",
                "postratification"}

# Dictionary words that, in a damaged opinion, are really another word with a
# letter missing: "fled" is "filed", "fling" is "filing", "rife" is "rifle".
# Words that are common both ways (food/flood, favor/flavor, fat/flat) are left
# alone, because guessing would do as much harm as good.
_DAMAGED_WORDS = {"fled", "fling", "refling", "fred", "rife", "refect",
                  "refection", "fight", "fag", "fow", "fash", "fip", "furry",
                  "fatly", "foppy", "funk", "stife", "feet", "feeting",
                  "feeing"}
RE_MEASURE = re.compile(r"(?:\d|\b(?:one|two|three|four|five|fve|six|seven|eight|"
                        r"nine|ten|hundred|thousand|few|many|square|cubic))"
                        r"[\s-]+$", re.I)          # "six feet" is not "six fleet"

# What a damaged opinion is full of, and a healthy one never has.
RE_LOST_LIGATURE = re.compile(
    r"\b(?:frst|fve|fnd\w*|fnal\w*|fling|fled|fle|offc\w+|affrm\w*|"
    r"reaffrm\w*|defn[ei]\w*|specifc\w*|beneft\w*|signifc\w*|suffc\w+|"
    r"confict\w*|refect\w*|identifed|justifed)\b", re.I)


# a word, or a word broken by a hyphen at the end of a line
RE_LETTERS = re.compile(r"[A-Za-z]+")
RE_LETTERS_OR_BROKEN = re.compile(
    r"\b([A-Za-z]+)(-[ \t]*\n\s*)([a-z]+)\b|[A-Za-z]+")


def _load_dictionary():
    words = set()
    for path in ("/usr/share/dict/words",):
        if os.path.exists(path):
            with open(path, encoding="utf-8", errors="ignore") as f:
                for w in f:
                    words.add(w.strip().lower())
            words |= _EXTRA_WORDS
    return words

_DICT = _load_dictionary()
_REPAIR_CACHE = {}

def _is_word(word):
    """Is this lowercase word in the dictionary, as it stands or as a plural,
    a past tense or an -ing form? (The dictionary has few of those.)"""
    if word in _DICT:
        return True
    for ending, bases in (("ies", ("y",)), ("ied", ("y",)), ("iers", ("y",)),
                          ("es", ("", "e")), ("s", ("",)),
                          ("ed", ("", "e")), ("ing", ("", "e")),
                          ("ings", ("", "e")), ("er", ()), ("ers", ()),
                          ("ly", ("",))):
        if word.endswith(ending) and len(word) - len(ending) >= 2:
            stem = word[:-len(ending)]
            if any(len(stem + b) >= 3 and stem + b in _DICT for b in bases):
                return True
            # "fitted" -> "fit", "trafficking" -> "traffic"
            if ending in ("ed", "ing", "er", "ers") and len(stem) > 3 and (
                    stem[-1] == stem[-2] or stem.endswith("ck")) \
                    and stem[:-1] in _DICT:
                return True
    return False


def _is_damaged_form(word):
    """One of the damaged words, or a form of one: "rifes", "fipped"."""
    return any(word in (w, w + "s", w + "es", w + "d", w + "ed", w + "ing",
                        w + w[-1] + "ed") for w in _DAMAGED_WORDS)


def _missing_letter(word):
    """(position, letter) to put back into a damaged word, or None when the
    word is fine as it is or there is no single answer."""
    lower = word.lower()
    if lower in _REPAIR_CACHE:
        return _REPAIR_CACHE[lower]
    fix = None
    if "f" in lower and (lower not in _DICT or _is_damaged_form(lower)):
        found = [(i + 1, ins) for i, ch in enumerate(lower) if ch == "f"
                 for ins in ("i", "l")]
        found = [(i, ins, lower[:i] + ins + lower[i:]) for i, ins in found]
        listed = [c for c in found if c[2] in _DICT]
        # A word in the dictionary beats one that is only a form of a word,
        # so "shuffing" is "shuffling" although "shuff" is a word too.
        if listed:
            found = listed
        elif _is_word(lower) and not _is_damaged_form(lower):
            found = []
        else:
            found = [c for c in found if _is_word(c[2])]
        if len(found) == 1:
            fix = found[0][:2]
    _REPAIR_CACHE[lower] = fix
    return fix


def lost_ligatures(text):
    """Did this opinion's PDF lose its "fi" and "fl" ligatures? It is all or
    nothing: a damaged opinion has hardly an "fi" left in it."""
    return len(RE_LOST_LIGATURE.findall(text)) > text.count("fi")


def repair_ligatures(text):
    """Put back the "i" or "l" that was dropped after "f", using a dictionary.
    An opinion that lost nothing is returned untouched."""
    if not _DICT or not lost_ligatures(text):
        return text

    def fix_word(m):
        word = m.group(0)
        # names, and all-capitals words, which never had a ligature
        if word.isupper() or word in ("Fred", "Funk"):
            return word
        if len(word) < 3 and word not in ("ft", "fx", "fy", "fb"):
            return word
        if word == "feet" and RE_MEASURE.search(m.string, max(0, m.start() - 12),
                                                m.start()):
            return word
        fix = _missing_letter(word)
        return word[:fix[0]] + fix[1] + word[fix[0]:] if fix else word

    def fix_broken(m):
        """A word broken over two lines, judged whole: "bene-" / "ft"."""
        left, gap, right = m.groups()
        fix = _missing_letter(left + right)
        if not fix:
            if _is_word((left + right).lower()):
                return m.group(0)
            return "".join(RE_LETTERS.sub(fix_word, part) if len(part) > 2
                           else part for part in m.groups())   # two words
        at, letter = fix
        if at <= len(left):
            left = left[:at] + letter + left[at:]
        else:
            right = right[:at - len(left)] + letter + right[at - len(left):]
        return left + gap + right

    return RE_LETTERS_OR_BROKEN.sub(
        lambda m: fix_broken(m) if m.group(1) else fix_word(m), text)


# --------------------------------------------------------------------------
# Page model
# --------------------------------------------------------------------------

class Page:
    __slots__ = ("head", "body_lines", "footnotes", "continuation", "carry_open")

    def __init__(self):
        self.head = None          # running head text, or None
        self.body_lines = []      # body text lines (headers/footnotes removed)
        self.footnotes = []       # list of (number, [lines])
        self.continuation = []    # lines continuing previous page's footnote
        self.carry_open = False   # True if last footnote on page is unfinished


def _byline_names(who):
    """'JUSTICE BREYER, JUSTICE SOTOMAYOR' -> ['BREYER', 'SOTOMAYOR']"""
    return [n.upper() for n in re.findall(
        r"(?:JUSTICE|Justice)\s+([A-Z][A-Za-z’'\-]+)", who)]


def _joint_key(names):
    """'BREYER, SOTOMAYOR, and KAGAN' -> 'BREYER|SOTOMAYOR|KAGAN'"""
    return "|".join(n.upper() for n in RE_NAME_SEP.split(names))


def classify_head(head):
    """Return (kind, info) for a running head."""
    if head is None:
        return ("other", None)
    h = head.strip()
    if RE_HEAD_SYLLABUS.match(h):
        return ("syllabus", None)
    if RE_HEAD_APPENDIX.match(h):
        return ("appendix", h)
    if RE_HEAD_COURT.match(h):
        return ("opinion", ("COURT", None))
    if RE_HEAD_PERCURIAM.match(h):
        return ("opinion", ("PER CURIAM", None))
    m = RE_HEAD_JOINT_OPINION_OF.match(h)
    if m:
        return ("opinion", (_joint_key(m.group("names")), "opinion"))
    m = RE_HEAD_JOINT.match(h)
    if m:
        role = m.group("role").strip()
        if RE_SEPARATE_ROLE.match(role):
            return ("opinion", (_joint_key(m.group("names")), role))
    m = RE_HEAD_OPINION_OF.match(h) or RE_HEAD_STATEMENT.match(h)
    if m:
        return ("opinion", (m.group("name").strip().upper(), "opinion"))
    m = RE_HEAD_JUSTICE.match(h)
    if m:
        role = m.group("role").strip()
        if RE_SEPARATE_ROLE.match(role):
            return ("opinion", (m.group("name").strip().upper(), role))
    return ("other", h)


def find_running_head(lines):
    """Locate the running head within the first few non-blank lines.

    Returns (index_of_head_line, head_text) or (None, None).
    """
    seen = 0
    for i, line in enumerate(lines):
        if not line.strip():
            continue
        seen += 1
        text = line.strip()
        if seen == 1:
            # first non-blank line should be the page header (number/caption)
            if not RE_PAGE_HEADER.match(line):
                return (None, None)
            continue
        kind, _ = classify_head(text)
        if kind != "other" or RE_HEAD_SYLLABUS.match(text):
            return (i, text)
        # caption continuation lines (long case names wrap in the header)
        caption = RE_CAPTION_LOWERCASE.sub("", text)
        if seen <= 4 and (caption.isupper()
                          or re.match(r"^[A-Z0-9&.,’'\- ]+$", caption)):
            continue
        return (None, None)
    return (None, None)


def strip_split_watermark(raw):
    """Take a broken-up watermark out of one page. Each word is replaced by
    spaces, so that what is left keeps its column (a heading stays centered);
    a line that held nothing else is dropped."""
    spans = [m.span(g) for m in RE_SPLIT_WATERMARK.finditer(raw)
             for g in range(1, 5)]
    if not spans:
        return raw
    out, pos = [], 0
    for line in raw.split("\n"):
        end = pos + len(line)
        hits = [(a - pos, b - pos) for a, b in spans if pos <= a and b <= end]
        for a, b in hits:
            line = line[:a] + " " * (b - a) + line[b:]
        if line.strip() or not hits:
            out.append(line)
        pos = end + 1
    return "\n".join(out)


def looks_terminal(line):
    """Does this line end a sentence (used for footnote-spill detection)?"""
    return bool(re.search(r"[.?!]['\"’”\)\]]*\s*$", line))


def parse_page(raw, carry_expected, carry_fn=None):
    """Split one page into header / body / footnotes / continuation.

    carry_fn is the number (as a string) of the last footnote seen, which
    is the one that spills over if any does.
    """
    page = Page()
    lines = raw.split("\n")

    head_idx, head = find_running_head(lines)
    page.head = head
    start = head_idx + 1 if head_idx is not None else 0
    content = lines[start:]

    # strip watermark lines (spacing between the words varies); when the
    # watermark shares a line with real text (e.g. a heading letter), blank
    # out just the watermark, preserving column positions
    cleaned = []
    for l in content:
        if RE_WATERMARK.match(l):
            continue
        if "Pending" in l:
            l = re.sub(r"Page\s+Proof\s+Pending\s+Publication",
                       lambda m: " " * len(m.group(0)), l)
            if not l.strip():
                continue
        cleaned.append(l)
    content = cleaned

    # trim trailing blank lines
    while content and not content[-1].strip():
        content.pop()

    # Two footnote layouts:
    #   slip opinions:  a "——————" delimiter line, then "1 Footnote text..."
    #   official print: a bare footnote number on its own line ("  1")
    # Slip pages also carry decorative rules (centered underscore lines in
    # caption blocks, under the NOTICE paragraph). Footnote delimiters are
    # em-dash/hyphen lines at low indent. The delimiter is the dash line
    # followed by a footnote marker — or, when a footnote is spilling over
    # from the previous page, the first dash line regardless of what
    # follows (the body can be just a few lines when a footnote dominates).
    delim_idx = None
    dash_lines = [i for i, l in enumerate(content) if RE_FN_DELIMITER.match(l)]
    fn_candidates = [
        i for i in dash_lines
        if "_" not in content[i]
        and len(content[i]) - len(content[i].lstrip()) < 10
    ]
    for i in fn_candidates:
        following = next((l for l in content[i + 1:] if l.strip()), "")
        if (RE_FN_INLINE_MARKER.match(following)
                or RE_STAR_FOOTNOTE.match(following)):
            delim_idx = i
            break
    # The rule is the evidence, not how the last page ended: a footnote can
    # break off at "Armstrong v." or "Ibid." and look finished when it isn't
    # (Trump v. Cook, notes 2 and 3, were read as body text for that reason).
    if delim_idx is None and (carry_expected or carry_fn) and fn_candidates:
        delim_idx = fn_candidates[0]
    # remaining dash lines are decorative rules — drop them from the body
    if dash_lines:
        content = [
            l for j, l in enumerate(content)
            if not (RE_FN_DELIMITER.match(l)
                    and (delim_idx is None or j < delim_idx))
        ]
        if delim_idx is not None:
            delim_idx -= sum(1 for j in dash_lines if j < delim_idx)

    inline_markers = delim_idx is not None
    if inline_markers:
        body = content[:delim_idx]
        fn_zone = content[delim_idx + 1:]
        # unmarked lines at the top of the zone continue the previous
        # page's spilled footnote; when we know which footnote is spilling,
        # only its successor (or a new opinion's footnote 1) can end the
        # continuation — other number-leading lines are wrapped text
        lead = []
        while fn_zone:
            if RE_STAR_FOOTNOTE.match(fn_zone[0]):
                break
            m = RE_FN_INLINE_MARKER.match(fn_zone[0])
            if m:
                num = int(m.group(1))
                # carry_fn can be out of date (a note the parser missed), so
                # allow a small gap, and trust a marker that opens the zone
                # unless a footnote is known to be spilling
                last = (int(carry_fn) if carry_fn and carry_fn.isdigit()
                        else None)
                if carry_expected:
                    plausible = last is None or num in (last + 1, 1)
                else:
                    plausible = (last is None or not lead
                                 or num == 1 or last < num <= last + 3)
                if plausible:
                    break
            lead.append(fn_zone.pop(0))
        if lead:
            page.continuation = lead
    else:
        fn_start = None
        for i, line in enumerate(content):
            if RE_FOOTNOTE_MARKER.match(line) or (
                    line[:1] == " " and RE_STAR_FOOTNOTE.match(line)):
                fn_start = i
                break
        body = content if fn_start is None else content[:fn_start]
        fn_zone = [] if fn_start is None else content[fn_start:]
        # continuation of a spilled footnote: an unmarked block at the very
        # bottom of the body (print layout has no delimiter line)
        if carry_expected:
            cont = _take_trailing_block(body)
            if cont:
                page.continuation = cont

    page.body_lines = body

    # parse the footnote zone into numbered footnotes ("*" for star notes)
    current_num, current_lines = None, []
    for line in fn_zone:
        if inline_markers:
            m = RE_FN_INLINE_MARKER.match(line)
            # Footnote numbers are sequential within an opinion, so within
            # one page's zone a real marker is always previous + 1. A line
            # that merely *starts* with a number is a wrapped continuation
            # ("16 Papers of Alexander Hamilton 145 ..." inside footnote 7).
            if m and (current_num is None
                      or (current_num == "*" and m.group(1) == "1")
                      or (current_num.isdigit()
                          and int(m.group(1)) == int(current_num) + 1)):
                if current_num is not None:
                    page.footnotes.append((current_num, current_lines))
                current_num = m.group(1)
                current_lines = [line.lstrip()[len(m.group(1)):].strip()]
                continue
        else:
            m = RE_FOOTNOTE_MARKER.match(line)
            if m:
                if current_num is not None:
                    page.footnotes.append((current_num, current_lines))
                current_num, current_lines = m.group(1), []
                continue
        if RE_STAR_FOOTNOTE.match(line) and current_num is None:
            current_num, current_lines = "*", [line.lstrip()[1:]]
        else:
            current_lines.append(line)
    if current_num is not None:
        page.footnotes.append((current_num, current_lines))

    # is the last footnote on this page unfinished?
    zone_tail = page.footnotes[-1][1] if page.footnotes else page.continuation
    tail_text = ""
    for l in reversed(zone_tail):
        if l.strip():
            tail_text = l.rstrip()
            break
    if zone_tail and tail_text and not looks_terminal(tail_text):
        page.carry_open = True
    return page


def _take_trailing_block(body):
    """Remove and return the last blank-line-separated block from body lines."""
    while body and not body[-1].strip():
        body.pop()
    if not body:
        return []
    # find last blank line
    idx = None
    for i in range(len(body) - 1, -1, -1):
        if not body[i].strip():
            idx = i
            break
    if idx is None:
        return []
    block = body[idx + 1:]
    del body[idx:]
    return block


# --------------------------------------------------------------------------
# Text assembly: lines -> flowing text
# --------------------------------------------------------------------------

# How this opinion spells its words when they don't break across lines:
# {"optout": n} and {"opt-out": n}. parse_case() fills it in.
_JOINED, _HYPHENATED = {}, {}
RE_LINE_END_HYPHEN = re.compile(r"[A-Za-z0-9]+-[ \t]*\n\s*[A-Za-z]+")


def note_spellings(text):
    """Record the opinion's own spellings, for _keep_hyphen()."""
    _JOINED.clear()
    _HYPHENATED.clear()
    text = RE_LINE_END_HYPHEN.sub(" ", text).lower()
    for word in re.findall(r"[a-z0-9]+", text):
        _JOINED[word] = _JOINED.get(word, 0) + 1
    for a, b in re.findall(r"(?<![\w-])([a-z0-9]+)-(?=([a-z]+))", text):
        _HYPHENATED[a + b] = _HYPHENATED.get(a + b, 0) + 1


def _keep_hyphen(before, after):
    """A line ends in a hyphen: part of the word ("time-consuming"), or only
    there because the line ran out ("consti-tutional")?

    The opinion's own spelling elsewhere decides. Failing that, the halves are
    joined if that makes a word, and the hyphen stays if each half is one.
    """
    m, n = re.search(r"([A-Za-z0-9]+)-$", before), re.match(r"\w+", after)
    if not m or not n:
        return False
    a, b = m.group(1), n.group(0)
    if b[0].isdigit():
        return True                                # "mid-1990s"
    whole = (a + b).lower()
    joined, hyphenated = _JOINED.get(whole, 0), _HYPHENATED.get(whole, 0)
    if joined or hyphenated:
        return hyphenated > joined
    if a.isdigit():
        return True                                # "14-year"
    if len(a) < 2 or len(b) < 2 or not a.isalpha() or (
            a[0].isupper() and not a.isupper()):   # a name: "Strick-land"
        return False
    return (not _is_word(whole)
            and _is_word(a.lower()) and _is_word(b.lower()))


def join_lines(lines):
    """Join wrapped lines into flowing text, handling hyphenation."""
    out = ""
    for line in lines:
        text = line.strip()
        if not text:
            continue
        if out.endswith("-") and not out.endswith("--"):
            # end-of-line hyphenation: join without a space
            out = (out if _keep_hyphen(out, text) else out[:-1]) + text
        elif out:
            out += " " + text
        else:
            out = text
    return out


# --------------------------------------------------------------------------
# Sentence splitting
# --------------------------------------------------------------------------

RE_SEE_AHEAD = re.compile(r"See(?:,?\s+(?:also|generally|e\.\s?g\.|id\.)|\s+[\d§(“])")
_WORD_ABBREVS = {"no", "art", "me", "ill", "miss", "mass", "wash", "pet", "app", "fig"}


def split_sentences(text):
    """Split flowing text into sentences.

    Returns a list of (sentence_text, footnote_ref or None).
    A period is not a boundary after a known abbreviation or single initial.
    A digit run right after the final period is a footnote reference.
    """
    sentences = []
    start = 0
    i = 0
    n = len(text)
    # Inside “curly” quotes, periods do not end sentences. Depth is clamped
    # to 1: multi-paragraph block quotes re-open “ on every paragraph but
    # close only once, and true nested quotes use single ‘ ’ marks.
    quote_depth = 0
    quote_open_pos = 0
    while i < n:
        ch = text[i]
        if ch == "“":
            if quote_depth == 0:
                quote_open_pos = i
            quote_depth = 1
        elif ch == "”":
            quote_depth = 0
        if ch in ".?!":
            # gather trailing quotes/brackets; SCOTUS style separates the
            # closing marks with spaces ("competition.’ ”"), so a space
            # followed by another closing curly quote stays in the run
            j = i + 1
            closes_quote = False
            while j < n:
                if text[j] in "'\"’”)]":
                    if text[j] == "”":
                        closes_quote = True
                    j += 1
                elif text[j] == " " and j + 1 < n and text[j + 1] in "’”":
                    j += 1
                else:
                    break
            # footnote reference digits immediately after
            k = j
            while k < n and text[k].isdigit():
                k += 1
            if k == j and text[k:k + 1] == STAR_REF:
                k += 1
            fnref = text[j:k] if k > j else None
            # boundary only if followed by whitespace/end
            at_end = k >= n
            followed_by_space = (k < n and text[k] in " \n\t")
            if not (at_end or followed_by_space):
                i += 1
                continue
            # a period inside an open quotation is part of the quote —
            # unless the quote has been "open" implausibly long (an
            # unbalanced “ in the source text)
            if quote_depth > 0 and i - quote_open_pos > 2000:
                quote_depth = 0
            if quote_depth > 0 and not closes_quote and not at_end:
                i += 1
                continue
            # next non-space character
            nxt = k
            while nxt < n and text[nxt] in " \n\t":
                nxt += 1
            # spaced ellipsis ". . ." — not a boundary
            if nxt < n and text[nxt] == "." and not fnref:
                i += 1
                continue
            # decimals like "$3.6 billion" look like footnote refs; a real
            # footnote ref ends the sentence, so the next word is capitalized
            if fnref and nxt < n and text[nxt].islower():
                i += 1
                continue
            # digits after a period that itself follows a digit are the
            # tail of a decimal or dotted section number ("16 CFR §0.8",
            # "Rule 23.1"), not a footnote reference — a §-number always
            # (except U. S. C. sections, which are integers, so trailing
            # digits there are a real reference: "33 U. S. C. §1364.14"),
            # and any digit.digit unless a new sentence visibly starts
            if fnref and i > 0 and text[i - 1].isdigit():
                sect = re.search(r"§\s?[\d.]*\d\.$", text[max(0, i - 12):i + 1])
                usc = re.search(r"U\.\s?S\.\s?C\.[^§]{0,10}§[\d.]*\d\.$",
                                text[max(0, i - 30):i + 1])
                starts_new = (nxt >= n
                              or text[nxt].isupper() or text[nxt] in "“\"‘")
                if (sect and not usc) or not starts_new:
                    i += 1
                    continue
            if ch == "." and not fnref:
                before = text[start:i]
                mword = re.search(r"([A-Za-z]+)$", before)
                word = mword.group(1) if mword else ""
                lw = word.lower()
                # a letter run after an apostrophe or digit is the tail of a
                # real word ("Humphrey’s.", "the 1800s."), never the "S."
                # abbreviation — without this, every possessive-final
                # sentence glues onto the next one
                prev_ch = (before[mword.start(1) - 1]
                           if mword and mword.start(1) > 0 else "")
                # (at the very start of the text prev_ch is "", which Python
                # counts as being in any string: "F. Douglass, ..." opening a
                # footnote was cut into "F." and the rest until Jan 2027)
                plain_word = prev_ch != "" and (prev_ch in "’'"
                                                or prev_ch.isdigit())
                if (lw in _WORD_ABBREVS and word.islower() or word == "SEC") \
                        and nxt < n and text[nxt] not in "§0123456789":
                    plain_word = True
                # "...in Wong Kim Ark. See 169 U. S., at 688": a capital "See"
                # after a whole word starts a new sentence
                if len(word) > 2 and RE_SEE_AHEAD.match(text, nxt):
                    plain_word = True
                # "..., 105th Cong., 1st Sess. Unless and until Congress ..."
                if word == "Sess" and re.match(r"(?!Laws)[A-Z][a-z]+,? [a-z]+ ",
                                               text[nxt:nxt + 60]):
                    plain_word = True
                # "..., Comment c. Snooping counts."
                if re.search(r"\bComment [a-z]$", before) and nxt < n \
                        and text[nxt].isupper():
                    plain_word = True
                if lw == "so" and prev_ch != "’" and nxt < n and re.match(r"[23]d\b", text[nxt:]):
                    i += 1
                    continue
                if not plain_word and (
                        lw in ABBREVIATIONS
                        or (len(word) == 1 and word.isupper())
                        or (word[:1].isupper() and lw in CAP_ABBREVIATIONS)
                        or (word == "Arts" and nxt < n
                            and text[nxt].isdigit())):      # "Arts. 11, 26"
                    i += 1
                    continue
                # any token directly before a journal designator is an
                # abbreviation ("Ford. L. Rev.", "Notre Dame J. L. Ethics"),
                # even if we have never seen the journal before
                if RE_JOURNAL_AHEAD.match(text, k):
                    i += 1
                    continue
                # "Title XVI. of the Act" — a Roman numeral after Title/
                # Part/Article etc. is part of the cite, not a sentence end,
                # but only when the cite visibly continues (lowercase word,
                # section sign, or digit); "Article III. See ..." is a real
                # sentence end
                if re.fullmatch(r"[IVXLC]+", word) and nxt < n \
                        and (text[nxt].islower() or text[nxt] in "§0123456789"):
                    prev = re.search(
                        r"(\w+)\s+" + word + r"$", before)
                    if prev and prev.group(1).lower() in (
                            "title", "titles", "part", "parts", "article",
                            "articles", "art", "tit", "pt", "ch", "chapter",
                            "cl", "cls", "clause"):
                        i += 1
                        continue
            if nxt < n and not fnref and text[nxt].islower():
                # sentences don't start lowercase; likely an abbreviation
                i += 1
                continue
            if nxt < n and text[nxt] == "(" and nxt + 1 < n \
                    and text[nxt + 1].islower():
                # "Ibid. (emphasis added)" — a lowercase parenthetical
                # belongs to the preceding citation, not a new sentence
                i += 1
                continue
            sent = text[start:j].strip()
            if sent and re.search(r"[A-Za-z0-9]", sent):
                sentences.append((sent, fnref))
            # account for quote marks consumed in the trailing run
            for c in text[i + 1:j]:
                if c == "”":
                    quote_depth = 0
                elif c == "“":
                    if quote_depth == 0:
                        quote_open_pos = i
                    quote_depth = 1
            start = k
            i = k
        else:
            i += 1
    rest = text[start:].strip()
    if rest and re.search(r"[A-Za-z0-9]", rest):
        sentences.append((rest, None))
    return sentences


# --------------------------------------------------------------------------
# Sentence classification
# --------------------------------------------------------------------------

_CITE_WORDS = frozenset(
    "a accord again also an and ante at but cf de e ex for g generally id "
    "ibid in infra la n nn of on op post re rel see slip supra the to v "
    "von".split())


_APPARATUS = frozenset("""as amended aff affd revd rev cert denied reprinted codified
abrogated overruled grounds other by with nom sub slip quoting citing dissenting concurring part
judgment opinion plurality curiam parte added compare et seq per eds ed trans supp seq et al ff cl pt vol no nos pp p nn""".split())


def is_citation_sentence(sent, in_footnote=False):
    s = sent.lstrip("“”\"'‘’ (")
    for starter in CITE_STARTERS:
        if s.startswith(starter + " ") or s.startswith(starter) and (
            len(s) == len(starter) or s[len(starter)] in " .,;:"
        ):
            return True
    if re.match(r"^\d", s):          # "52 U. S. C. §2022 (2022)."
        return True
    if s.startswith("§") or s.startswith("Ante,") or s.startswith("Post,"):
        return True
    if in_footnote:
        # footnote source citations: "(Aug. 29, 2024)" date parens,
        # record cites — these are references, not substantive text
        if re.search(r"\([A-Z][a-z]{2,4}\.?\s+\d{1,2},\s+\d{4}\)", s):
            return True
        if re.match(r"^(Brief for|App\.|Tr\. of Oral Arg|ECF|Record|"
                    r"Pet\. for Cert|Reply Brief)", s):
            return True
    # prose has lowercase finite verbs outside parentheticals; citations
    # (capitalized titles, locators, signals) do not. Quotations stay in:
    # a quote often carries the sentence's only verb, while citation
    # quotes sit inside parentheticals, which are removed here.
    core = s
    for _ in range(3):  # nested parentheticals need repeated passes
        reduced = re.sub(r"\([^()]*\)", " ", core)
        if reduced == core:
            break
        core = reduced
    core = RE_URL.sub(" ", core)   # "/who-we-are/" is not a verb
    # a sentence that names a case and has ordinary lowercase words outside
    # the name and the cite is prose, whether or not its verb is on the list
    has_name = bool(re.search(r" v\. ", core))
    low = re.findall(r"(?<![\w’'.])[a-z][a-z’']*(?![\w.])", core)
    prosey = (any(w not in _CITE_WORDS and w not in _APPARATUS for w in low)
              or (has_name and re.match(
                  r"(?:Take|Consider|Recall|Or|And|But|Start|First|Second|Third|The|This|That|We|In)\b(?! re\b)", core)
                  and re.match(r"(?:Take|Consider|Recall)\b", core)))
    # a trial-court docket number or ECF number marks a court filing
    if re.search(r"\bECF\b|\bNo\. ?(?:\d+:)?\d+[–−-] ?(?:cv|cr|mc|md)\b", sent):
        prosey = False
    # a trial-court docket number or ECF number marks a court filing
    if re.search(r"\bECF\b|\bNo\. ?(?:\d+:)?\d+[–−-] ?(?:cv|cr|mc|md)\b", sent):
        prosey = False
    verb_free = not (RE_FINITE_VERB.search(core)
                     or RE_PROSE_PRONOUN.search(core))
    # a web address marks a source citation, in body text as well as
    # footnotes ("MCPS, May 25, 2023, Business Meeting, at 35:33–35:44,
    # https://..."), but only when nothing else in the sentence is prose:
    # "Three of the seven Board members were voted out ..., see ABC 7
    # News, ..., https://..., and ..." keeps its words, and
    # strip_embedded_citations() takes the cite out of the middle
    if RE_URL.search(s) and verb_free:
        return True
    # short-form cites: "Carter 1200.", "Yoder, at 218.", "Wilson, Study of
    # Administration 212.", "Story §1531, at 389.", "Manners & Menand 5."
    # A trailing year after a preposition ("...ratified that Plan in 1984.")
    # is prose, not a pin cite.
    if re.match(r"^[A-Z][\w.,’'&§\- ]{0,60}?(?:§§?\s?[\d\w.()–\-]+)?,?\s*"
                r"(?:at\s+)?\d{1,5}(?:\s*[–\-]\s*\d{1,5})?"
                r"(?:,\s*\d{1,5}(?:\s*[–\-]\s*\d{1,5})?)*\.$", s) \
            and len(s.split()) <= 8 and verb_free and not prosey \
            and not re.search(r"\b(?:in|of|to|since|until|by|before|after|"
                              r"during|from)\s+1[5-9]\d\d\.$|"
                              r"\b(?:in|of|to|since|until|by|before|after|"
                              r"during|from)\s+20\d\d\.$", s):
        return True
    # a work pin-cited "at N", with or without a parenthetical: "Webster's
    # Third New International Dictionary, at 913 (defining “from” as ...)."
    # The verb list is too short to trust here ("We demanded ... in NFIB,
    # 595 U. S., at 118." is prose), so every word outside parentheses must
    # be capitalized or one of the few lowercase words a citation uses.
    if verb_free and re.search(r",\s*at\s+" + _PGLIST + _PARENS + r"\.$", s) \
            and all(w in _CITE_WORDS
                    for w in re.findall(r"(?<![\w’'])[a-z][a-z’']*", core)):
        return True
    # "Restatement (Second) of Torts §652D, Comment a."
    if s.startswith("Restatement (") and verb_free and not prosey:
        return True
    # non-case authorities ending in a locator: "The Federalist No. 70,
    # pp. 423–424 (C. Rossiter ed. 1961).", "Declaration of Independence
    # ¶¶2, 30.", "Cong. Globe, 31st Cong., 1st Sess., 1126 (1850).",
    # "W. Quigley, ..., 31 U. Rich. L. Rev. 111, 169 (1997) (Quigley)."
    if RE_NONCASE_AUTHORITY.search(s) and RE_CITE_TAIL.search(s) \
            and verb_free:
        return True
    # session laws: "Act of Feb. 4, 1887, 24 Stat. 379."
    if RE_ACT_OF.match(s):
        return True
    # scholarly works, historical documents, newspapers: a citation-style
    # tail and locator marker, and no finite verb
    if RE_CITE_TAIL.search(s) and RE_CITE_MARKER.search(s) and verb_free \
            and not (prosey and has_name):
        return True
    # sentence that is nothing but a reporter cite plus connective tissue
    has_cite = RE_REPORTER_CITE.search(sent) or RE_LISTED_CITE.search(sent)
    stripped = RE_LISTED_CITE.sub("", RE_REPORTER_CITE.sub("", sent))
    stripped = re.sub(r"\(\s*\d{4}\s*\)", "", stripped)      # (1977)
    stripped = re.sub(r"\(.*?\)", "", stripped)              # parentheticals
    stripped = re.sub(r"\b(at|n|nn|id|ibid|supra|infra|ante|post)\b\.?", "",
                      stripped, flags=re.I)
    words = re.findall(r"[A-Za-z]{2,}", stripped)
    if len(words) <= 2 and has_cite and not prosey:
        return True
    # pure case citation: "North Carolina v. Rice, 404 U. S. 244 (1971)."
    if " v. " in sent and has_cite and len(words) <= 8 and not prosey:
        return True
    return False


RE_MIDSENT_FNREF = re.compile(
    r"(?<=[a-z’”\"\)\]])(\d{1,2})(?=[\s,;:—–\)\]]|$)|(" + STAR_REF + ")"
)

def extract_midsentence_fnrefs(sent):
    """Pull footnote superscripts glued mid-sentence ("an alien1 who...").

    Returns (cleaned_sentence, [ref_numbers]). Only digits attached directly
    to a lowercase letter, closing quote, or bracket are treated as refs —
    real numbers in text are preceded by a space.
    """
    refs = []

    def grab(m):
        refs.append(m.group(1) or m.group(2))
        return ""

    cleaned = RE_MIDSENT_FNREF.sub(grab, sent)
    return cleaned, refs


# Building blocks for the embedded-citation stripper. A citation fragment
# hangs off a comma, semicolon, colon, or closing quote (_ANCHOR — captured
# and restored, so patterns can chain) and must end where punctuation
# resumes (_END), so mid-phrase prose is never clipped.
_PAREN = r"\((?:[^()]|\((?:[^()]|\([^()]*\))*\))*\)"   # balanced, ≤2 deep
_PARENS = r"(?:\s*" + _PAREN + r")*"
_PG = r"(?:_{2,}|\d{1,5})(?:\s*[–\-]\s*(?:_{2,}|\d{1,5}))?"
_PGLIST = _PG + r"(?:,\s*(?:and\s+)?" + _PG + r")*"
_NREF = r"(?:,\s*(?:and\s+)?nn?\.\s*\d+(?:\s*[–\-]\s*\d+)?)*"
_SEE = (r"(?:[Ss]ee,?\s+(?:e\.\s?g\.,?\s+)?(?:also\s+)?|[Bb]ut\s+see\s+|"
        r"[Ss]ee\s+generally\s+|[Cc]f\.\s+)?")
_SEE_REQ = r"[Ss]ee(?:,\s*e\.\s?g\.,)?(?:\s+also)?\s+"
_ANCHOR = r"([,;:](?!\d)[’”\"'\)\]]*|[’”])"
# the em dash ends a set-off pin cite ("ante, at 14—no matter"); the en
# dash does NOT belong here — it joins ranges and section numbers
# ("§1–§5", "Part III–A") that must stay whole
# a period counts as an end only when it does not continue a dotted
# number ("§1.07(b)" must not end at the ".") and no number follows it
# ("The Federalist No. 77" must not end at "No."):
_END = r"(?=\s*(?:[,;:\)\]’”—]|\.(?!\w|\s+\d))|$)"
# for bare (signal-less) § fragments: no em dash (", §12302—which
# allows..." is a subject appositive) and no closing paren/bracket
# (ending there would leave half of the §'s own "(a)(4)" behind)
_END_BARESECT = r"(?=\s*(?:[,;:’”]|\.(?!\w))|$)"

# Citation-furniture parentheticals, removed wherever they appear:
# "(quoting ...)", "(emphasis deleted)", "(slip op., at 14)", "(same)",
# "(SOTOMAYOR, J., dissenting)", "(opinion of GORSUCH, J.)"
RE_FURNITURE_PAREN = re.compile(
    r"\s*\(\s*(?:quoting\b|citing\b|internal quotation|emphasis\b|"
    r"alterations?\b|footnote\s+omitted|citations?\s+omitted|cleaned\s+up|"
    r"same\b|slip\s+op\.|per\s+curiam|opinion\s+of\b|plurality\b|"
    r"majority\s+opinion|collecting\b|archived\s+at\b|"
    r"online\s+source\s+archived\b|"
    r"[A-Z][A-Za-z’' \-]{1,30},\s*(?:C\.\s*)?JJ?\.,\s*"
    r"(?:dissenting|concurring))"
    r"(?:[^()]|\((?:[^()]|\([^()]*\))*\))*\)"
)

_EMBEDDED_CITE_PATTERNS = [re.compile(p) for p in (
    # id./ibid. cites: ", id., at 34", "; see also id., at 305 (...)",
    # ", 9 id., at 333 (1910)", ", id., No. 77, at 459", "” Ibid."
    _ANCHOR + r"\s*" + _SEE + r"(?:\d{1,3}\s+)?(?:[Ii]d\.|[Ii]bid\.)"
    r"(?:,\s*(?:No\.\s*\d+,\s*)?(?:at\s+)?" + _PGLIST + _NREF + r")?"
    + _PARENS + _END,
    # ante/post/supra/infra pin cites: "Ante, at 25 (quoting ...)",
    # "Post, at 2, 5 (...);, 5–12, 27–30, 34–46 (...)"
    _ANCHOR + r"\s*" + _SEE + r"(?:[Aa]nte|[Pp]ost|[Ss]upra|[Ii]nfra),"
    r"\s*at\s*" + _PGLIST + _NREF + _PARENS
    + r"(?:[;,]+\s*" + _PGLIST + _PARENS + r")*" + _END,
    # briefs and record documents: ", see Brief for Petitioners 25–26",
    # ", Brief for Respondent 22 (alterations omitted)", ", Reply Brief 10–11"
    _ANCHOR + r"\s*" + _SEE +
    r"(?:Reply\s+Brief|(?:Reply\s+)?Brief\s+(?:for|in)\s+"
    r"[A-Z][\w.,’'&\- ]{0,70}?)\s+" + _PGLIST + _NREF + _PARENS + _END,
    # signal + full case cite (reporter already hollowed out): ", see
    # United States v. Rahimi, (2024) (BARRETT, J., concurring)",
    # "; see also Trump v. Wilcox, ___, ___ (2025) (...)"
    _ANCHOR + r"\s*" + _SEE_REQ +
    r"[A-Z][\w.,’'&\- ]{0,80}?\s+v\.\s+"
    r"[A-Z][\w.’'&\-]*(?:\s+[A-Z][\w.’'&\-]*){0,6},\s*"
    r"(?:___,?\s*)*(?:\(\d{4}\))?" + _PARENS + _END,
    # semicolon-chained case cites: "; Free Enterprise Fund v. Public
    # Company Accounting Oversight Bd., (2010)"
    r"(;)\s*[A-Z][\w.,’'&\- ]{0,80}?\s+v\.\s+"
    r"[A-Z][\w.’'&\-]*(?:\s+[A-Z][\w.’'&\-]*){0,6},?\s*"
    r"(?:___,?\s*)*\(\d{4}\)" + _PARENS + _END,
    # record and rule cites: ", see, e. g., App. 8, 10–12", ", see Fed.
    # Rule Civ. Proc. 9"
    _ANCHOR + r"\s*" + _SEE_REQ + r"(?:App\.|Fed\.\s*Rules?\s+"
    r"(?:(?:Civ|Crim|App)\.\s*(?:Proc\.)?|Evid\.))\s*"
    + _PGLIST + r"(?:\([a-z0-9]{1,3}\))*" + _PARENS + _END,
    # signal + short case name: ", see Payne.", "; see Cook, at ___ (...)"
    _ANCHOR + r"\s*" + _SEE_REQ +
    r"[A-Z][\w.’'\-]+(?:\s+[A-Z][\w.’'\-]+){0,4}"
    r"(?:,\s*(?:at\s+)?" + _PGLIST + r")?(?:,\s*(?:___,?\s*)+)?"
    + _PARENS + _END + r"(?!,\s*(?:Inc|Corp|Co|LLC|Ltd|L\. ?P|N\. ?A|S\. ?A|Jr)\b)",
    # volume + work + page: ", 1 Annals of Cong. 382 (Rep. Clymer)",
    # ", see 5 J. Marshall, The Life of George Washington 199–200 (1807)",
    # ", 3 J. Story, Commentaries ... §1537, p. 395 (1833) (Story)"
    _ANCHOR + r"\s*" + _SEE + r"\d{1,3}\s+(?=(?:(?:of|the|and|on|in|for|to|de|la|von|van)\s+)*[A-Z])"
    r"(?:(?:[A-Z][\w.’'&\-]*|of|the|and|on|in|for|to|de|la|von|van)[ ,]+)"
    r"{1,10}"
    r"(?:§§?\s?[\d\w.()–\-]+,?\s+)?(?:pp?\.\s*)?" + _PGLIST + _NREF
    + _PARENS + _END,
    # newspaper cites: ", Boston Globe, Dec. 14, 1926, p. 5, cols. 1–2"
    _ANCHOR + r"\s*[A-Z][\w.,’'&\- ]{0,40}?,\s*"
    r"(?:Jan|Feb|Mar|Apr|May|June?|July?|Aug|Sept?|Oct|Nov|Dec)\.?\s+"
    r"\d{1,2},\s+\d{4},\s*pp?\.\s*\d+"
    r"(?:,\s*cols?\.(?:\s*\d+(?:[–\-]\d+)?)?)?" + _PARENS + _END,
    # statutory fragments with a signal: ", see §§7511–7513",
    # ", see §§5841(a), (c), (e)" — the signal makes it safe to end at
    # an em dash too
    _ANCHOR + r"\s*" + _SEE_REQ +
    r"(?:§§?\s?(?:\([a-z0-9]{1,3}\)|\d)[\w.()–\-]*"
    r"(?:,\s*(?:and\s+)?(?:\([a-z0-9]{1,3}\)|\d)[\w.()–\-]*)*"
    r"|chs?\.\s*\d+(?:,\s*(?:and\s+)?\d+)*)" + _PARENS + _END,
    # numbered papers: ", see, e.g., The Federalist No. 77, at 458 (...)"
    _ANCHOR + r"\s*" + _SEE_REQ + r"(?:The\s+)?Federalist\s+No\.\s*\d+"
    r"(?:,\s*(?:at\s+|pp?\.\s*)?" + _PGLIST + r")?" + _PARENS + _END,
    # bare statutory fragments: ",” §57b(b)", ", ch. 876"
    _ANCHOR + r"\s*" + _SEE +
    r"(?:§§?\s?(?:\([a-z0-9]{1,3}\)|\d)[\w.()–\-]*"
    r"(?:,\s*(?:and\s+)?(?:\([a-z0-9]{1,3}\)|\d)[\w.()–\-]*)*"
    r"|chs?\.\s*\d+(?:,\s*(?:and\s+)?\d+)*)" + _PARENS + _END_BARESECT,
    # orphaned subsection lists left by other strips: ", (3), (d)(2),"
    _ANCHOR + r"\s*(?:\([a-z0-9]{1,3}\))+"
    r"(?:,\s*(?:and\s+)?(?:\([a-z0-9]{1,3}\))+)*" + _END,
    # generic trailing pin cite: "The Federalist No. 39, at 242,"
    _ANCHOR + r"\s*at\s+" + _PGLIST + _NREF + _PARENS + _END,
)]

# short-form work cite glued after a closing quote, at sentence end or
# set off by a comma/semicolon: "...fourth branch.’ ” Roosevelt Committee
# 36." / "...fourth branch,’ ” Roosevelt Committee 36, but ..."
RE_TRAILING_SHORTFORM = re.compile(
    r"([’”])\s+[A-Z][\w.,’'&§ \-]{0,60}?\s(?:at\s+)?\d{1,5}"
    r"(?:\s*[–\-]\s*\d{1,5})?(?:,\s*\d{1,5}(?:\s*[–\-]\s*\d{1,5})?)*"
    r"(?:\s*\.$|(?=[,;]))"
)

# a source cite with a web address, set off inside prose: "...voted out
# during the most recent election, see ABC 7 News, K. Lynn, Montgomery
# County Voters Elect ... (Nov. 12, 2024), https://wjla.com/..., and two of
# the seven books ..." The span from the signal to the URL may hold commas
# (author, title, date) but no semicolon; _url_cite_repl leaves it alone if
# it reads as prose rather than a title.
RE_EMBEDDED_URL_CITE = re.compile(
    _ANCHOR + r"\s*" + _SEE_REQ + r"([A-Z][^;]{0,300}?)"
    + RE_URL.pattern + _PARENS + _END
)
# any other set-off web address: "the FEC's online database,
# www.fec.gov/data, each of ..."
RE_EMBEDDED_URL = re.compile(
    _ANCHOR + r"\s*" + RE_URL.pattern + _PARENS + _END
)


def _url_cite_repl(m):
    span = re.sub(r"\([^()]*\)", " ", m.group(2))
    if RE_FINITE_VERB.search(span) or RE_PROSE_PRONOUN.search(span):
        return m.group(0)
    return m.group(1)


# --- Citations recognized by their shape ---------------------------------
# The patterns above each know one form of citation. Treatises, dictionaries,
# the Congressional Globe and letters come in too many forms to list (Trump v.
# Barbara, Jan 2027), but they share a shape. They follow a comma or a closing
# quote, they start like a source ("J. Worcester, Dictionary ...", "Cong.
# Globe", "see ..."), they have no ordinary lowercase word outside their
# parentheses, and they end in a page, a section or a year.
_SHAPE_SIGNAL = (
    r"(?:(?:[Bb]ut\s+)?[Ss]ee(?:\s+also|\s+generally)?(?:,\s*e\.\s?g\.)?,?|"
    r"[Cc]f\.|[Cc]ontra,?|[Aa]ccord,?|[Qq]uoting|[Cc]iting)\s+")
_SHAPE_AUTHOR = (r"(?:[A-Z]\.\s?)+(?:(?:de|von|van|la|du)\s+)?"
                 r"[A-Z][\w’'\-]+")
RE_SHAPE_START = re.compile(
    r"(?P<sig>" + _SHAPE_SIGNAL + r")?(?P<body>"
    # "J. Worcester, D...", "2 A. Scalia & B. Garner, R..."
    r"(?:\d{1,3}\s+)?" + _SHAPE_AUTHOR + r"(?:(?:,\s*" + _SHAPE_AUTHOR
    + r")*,?\s*&\s*" + _SHAPE_AUTHOR + r")?(?:,\s*[JS]r\.)?,\s+[A-Z“‘\d]"
    r"|(?:Cong\.\s?(?:Globe|Rec\.)|\d+\s+Cong\.\s?Rec\.|"
    r"\d+\s+Annals\s+of\s+Cong|Tr\.\s+of\s+Oral\s+Arg|Letter\s+from\s+[A-Z]|"
    r"(?P<act>Act\s+of\s+[A-Z][a-z]{2,4}\.?\s\d{1,2},\s\d{4},\s"
    r"(?:ch\.|§|\d+\sStat)))"
    # anything else needs a signal or a closing quote in front of it
    r"|(?P<weak>[Aa]nte|[Pp]ost|[Ss]upra|[Ii]nfra|[Ii]d\.|[A-Z\d§“]))")
RE_SHAPE_AUTHOR_FIRST = re.compile(r"(?:\d+\s+)?" + _SHAPE_AUTHOR + ",")
RE_SHAPE_ANCHOR = re.compile(
    r"[,;:]\s+(?=\S)|[,;.]?’?\s?”\s+(?=\S)|,\s?’\s+(?=\S)")
# the lowercase words a title or a citation may contain
_SHAPE_WORDS = frozenset("""a an and as at by for from in into of on or the to
with under upon between against over ante post supra infra id ibid n nn p pp pt
ch col cols cl art vol no nos ed eds rev trans comp comps tit sess cong st nd
rd th d see also cf e g de la von van et al seq v ex rel dem slip op note
hereinafter passim""".split())
RE_SHAPE_LOCATOR = re.compile(
    r"(?:\d+[a-z]?|[–-]\s?\d+|§+\s?[\d\w.()–-]+|_{2,}|\bpassim)$")
_SHAPE_YEAR = r"\((?:[^()]*\D)?(?:1[5-9]|20)\d\d\)"
RE_SHAPE_YEAR = re.compile(_SHAPE_YEAR)
RE_SHAPE_STRONG = re.compile(
    _SHAPE_YEAR + r"|,\s*pp?\.\s?\d|\bSess\.|Oral Arg\. \d|\bDigest \d|"
    r"Cong\. ?(?:Rec|Globe)|\bat \d|§|\bStat\. \d")
RE_SHAPE_DATE_END = re.compile(
    r"[,\s](?:Jan|Feb|Mar|Apr|May|June|July|Aug|Sept|Oct|Nov|Dec)\.?\s\d{1,2}$")
# "Plessy, 163 U. S., at 559" after a quote: the case name is kept, because it
# tells the listener who is quoted; the older patterns take the rest
RE_SHAPE_CASE = re.compile(
    r"\d+ (?:U\. ?S\.(?! ?C)|S\. ?Ct\.|F\.|Wall\.|How\.|Pet\.|Cranch|"
    r"Wheat\.|Dall\.)")
RE_SHAPE_CHAIN = re.compile(
    r";\s+(?:" + _SHAPE_SIGNAL + r"|id\.,|\d+\s|" + _SHAPE_AUTHOR + ")")
# ", and Justice Story, see ...": prose goes on, or another cite starts
RE_SHAPE_NEXT = re.compile(
    r",\s+(?:(?:[Ss]ee|[Cc]f\.)\s|(?:and\s+)?(?:Chief |Associate )?(?:Justice|"
    r"Chancellor|Judge|Senator|Representative|Professor|President)\s)")
RE_SHAPE_LEADIN = re.compile(
    r"(?:for example|for instance|such as|including|e\. ?g\.),?\s*$")
# what may trail the cite: ", and n. 4", ", cols. 1–2", ", 9"
RE_SHAPE_TRAIL = re.compile(
    r"(?:,\s*(?:and\s+)?nn?\.\s?\d+(?:[–-]\d+)?(?:,\s*\d+(?![\w ]))*|"
    r",\s*cols?\.(?:\s*\d+(?:[–-]\d+)?)?|"
    r",\s*\d+(?:[–-]\d+)?(?=\s*[—);.,]))+")


def _shape_end(s, start, body, signal, depth):
    """Where the citation that starts at `start` ends, or None."""
    level = depth[start]
    end = None
    i, n = body, len(s)

    def has_locator(stop):
        span = s[start:stop]
        core = re.sub(r"\s*" + _PAREN, "", span).rstrip()
        return ((RE_SHAPE_LOCATOR.search(core) or RE_SHAPE_YEAR.search(span))
                and not RE_SHAPE_DATE_END.search(core))

    while i < n:
        c = s[i]
        if depth[i] < level:          # the parenthesis around it closes
            return i if has_locator(i) else end
        if depth[i] == level:
            if c.islower() and not re.match(r"[\w’']", s[i - 1]):
                word = re.match(r"[a-z’'\-]*", s[i:]).group()
                if not word or word.strip("’'") not in _SHAPE_WORDS:
                    return end
                i += len(word)
                continue
            if c == "—":
                return i if has_locator(i) else end
            if c == "“" and not signal:
                return end
            if c in ",;:" or (c == "."
                              and re.match(r"\.[)”’\s]*$", s[i:])):
                if has_locator(i):
                    end = i
                if end is not None and (
                        (c == ";" and not RE_SHAPE_CHAIN.match(s, i))
                        or (c == "," and RE_SHAPE_NEXT.match(s, i))):
                    return end
        i += 1
    return n if has_locator(n) else end


def shaped_citations(s):
    """[(start, end)] of the citations inside a sentence, found by shape."""
    depth, quoted = [], []            # of each character; quotes are “ ”
    d = q = 0
    for c in s:
        if c == ")":
            d = max(0, d - 1)
        depth.append(d)
        quoted.append(q)
        if c == "(":
            d += 1
        elif c in "“”":
            q = c == "“"
    found, last = [], -1
    for a in RE_SHAPE_ANCHOR.finditer(s):
        start = a.end()
        if start < last or quoted[start]:
            continue
        m = RE_SHAPE_START.match(s, start)
        if not m:
            continue
        signal, after_quote = bool(m.group("sig")), "”" in a.group()
        if m.group("weak") and not signal and not (
                after_quote and m.group("weak")[0].isupper()):
            continue
        end = _shape_end(s, start, m.start("body"), signal, depth)
        if end is None:
            continue
        if RE_SHAPE_LEADIN.search(s[:start]):
            last = end                # "see, for example, D. Faust, ...; ..."
            continue
        span = s[start:end]
        if m.group("act"):            # a statute's cite ends at its Stat. page
            stat = re.search(r"\bStat\. \d+(?:[–-]\s?\d+)?", span)
            if not stat:
                continue
            end = start + stat.end()
            span = s[start:end]
        if not signal and (" v. " in span
                           or (RE_SHAPE_CASE.search(span)
                               and not RE_SHAPE_AUTHOR_FIRST.match(span))):
            continue
        if not RE_SHAPE_STRONG.search(span) and (
                not (signal or after_quote)
                or (m.group("weak") and not (
                    after_quote and "," in span
                    and re.search(r"[A-Za-z]\.? \d+(?:[–-]\s?\d+)?$", span)))):
            continue
        trail = RE_SHAPE_TRAIL.match(s, end)
        if trail:
            end = trail.end()
        found.append((start, end))
        last = end
    return found


def strip_shaped_citations(s):
    for start, end in reversed(shaped_citations(s)):
        s = s[:start] + s[end:]
    return re.sub(r",((?:\s?[’”])+)\s*—", r"\1—", s)   # '...decide,” —it'


def strip_embedded_citations(sent):
    """Remove citation matter embedded in a substantive sentence.

    Reporter data ("431 U. S. 563"), id./ibid. and ante/post pin cites,
    §/ch. fragments, see-clauses, volume-work-page cites, and citation-
    furniture parentheticals ("(quoting ...)") are all page furniture when
    read aloud. Case names stay (spoken attribution), but the year
    parenthetical left behind by a hollowed-out reporter cite goes: "In
    Scarborough v. United States, 431 U. S. 563 (1977), this Court..."
    -> "In Scarborough v. United States, this Court..."
    """
    sent = strip_shaped_citations(sent)
    # the one reporter without a volume number: "..., Lofft. 1, 98 Eng. Rep."
    sent = re.sub(r",\s*Lofft\.?\s+\d+(?=,)", "", sent)
    out = RE_REPORTER_CITE.sub("", sent)
    out = RE_FURNITURE_PAREN.sub("", out)
    # web addresses before the other patterns, which would otherwise pick
    # at the cite's pieces ("Business Meeting, at 35:33" -> "Meeting:33")
    out = RE_EMBEDDED_URL_CITE.sub(_url_cite_repl, out)
    out = RE_EMBEDDED_URL.sub(r"\1", out)
    # stripping one fragment can expose another ("see Seila Law, ; Free
    # Enterprise Fund v. ..."), so run the pattern set to a fixpoint
    def _strip_patterns(out):
        for _ in range(3):
            prev = out
            for pat in _EMBEDDED_CITE_PATTERNS:
                out = pat.sub(r"\1", out)
            if out == prev:
                break
        return out

    out = _strip_patterns(out)
    # the long reporter list goes last, so it only touches what the
    # patterns above (which also take a cite's signal and parentheticals)
    # leave behind. Those patterns may already have taken the page ("96 Md., at
    # 239" -> "96 Md."), so find the cites in the original sentence and
    # then remove what is left of each.
    listed = out
    for m in RE_LISTED_CITE.finditer(sent):
        core = m.group("core") or m.group("wl")
        listed = re.sub(r"\b" + re.escape(core) + r"(?!\w)(?:" + _LISTED_PAGES
                        + r")?" + _STAR_PAGES + _LISTED_YEAR, "", listed)
    if listed != out:
        out = _strip_patterns(listed)
        # a signal with nothing left to point to: "...College; see also."
        out = re.sub(r"[;,]\s*(?:[Ss]ee(?:\s+also)?|[Cc]f\.)(?:,\s*e\.\s?g\.,?)?"
                     r"\s*(?=[.;,]|$)", "", out)
        # "Dept. of Transp., 2024 WL 4267183." -> not "Transp.."
        out = re.sub(r"(?<=\w)\.[\s,;]*\.$", ".", out)
        # "...for days,” 2025 WL 890401." -> "...for days.”"
        out = re.sub(r"[.,]([\s’”\"']*[’”\"'])[\s,;]*\.$", r".\1", out)
    def _shortform_repl(m):
        if RE_FINITE_VERB.search(m.group(0)):
            return m.group(0)
        tail = "." if m.group(0).rstrip().endswith(".") else ""
        return m.group(1) + tail

    out = RE_TRAILING_SHORTFORM.sub(_shortform_repl, out)
    # a hollowed-out reporter cite leaves a bare year behind the case name
    # ("Payne v. Tennessee, (1991), and..."): the name is spoken
    # attribution and stays, the dangling ", (1991)" goes
    out = re.sub(r",\s*\((?:1[5-9]\d\d|20\d\d)\)(?=[\s,.;:)\]—]|$)", "", out)
    # residue cleanup: hollow parens, stranded punctuation runs
    out = re.sub(r"\(\s*\)", "", out)
    out = re.sub(r",\s*\)", ")", out)
    out = re.sub(r"\(\s*[,;]\s*", "(", out)
    out = re.sub(r"(?:[,;]\s*)+(—)", r"\1", out)
    out = re.sub(r"\s{2,}", " ", out)
    out = re.sub(r"\s+([,;:])", r"\1", out)
    out = re.sub(r",\s*(?=[,;:])", "", out)
    out = re.sub(r";(?=[;:,])", "", out)
    out = re.sub(r"[\s,;:]+\.$", ".", out)
    out = re.sub(r"^\s*[,;:]\s*", "", out)
    # doubled punctuation around a closing quote: 'regulation,”, but'
    out = re.sub(r"([,;])([”’\"'])\s*[,;]\s*", r"\1\2 ", out)
    # a stripped trailing cite can take the final period with it
    out = re.sub(r"(?<=[A-Za-z]\.)\.$", "", out.strip())
    if out and out[-1] in ",;:":
        out = out[:-1] + "."
    elif re.search(r"[,;:][”’\"']+$", out):
        out = re.sub(r"[,;:]([”’\"']+)$", r".\1", out)
    # '...the common law,”.' -> '...the common law.”'
    out = re.sub(r",((?:\s?[’”])+)\.$", r".\1", out)
    return re.sub(r"(?<=[a-z])\.\.$", ".", out)           # "et seq.."


# --------------------------------------------------------------------------
# Opinion segmentation and record emission
# --------------------------------------------------------------------------

def find_announcement(body_lines):
    """Find the line index where a new opinion's author announcement begins.

    Opinions can start mid-page ("Justice Sotomayor, with whom ... join,
    dissenting." follows the tail of the previous opinion on the same page).
    Returns the line index or None.
    """
    for i, line in enumerate(body_lines):
        if re.match(r"^\s{0,4}(?:Per Curiam|PER CURIAM)\.?\s*$", line):
            return i
        if re.match(r"^\s{0,4}Statement of (?:CHIEF |Chief )?"
                    r"(?:JUSTICE|Justice) [A-Z]", line):
            return i
        if re.match(r"^\s{0,4}(?:CHIEF\s+JUSTICE|Chief\s+Justice|JUSTICE|"
                    r"Justice)\s+[A-Z]", line):
            # join with de-hyphenation: announcements wrap mid-word
            # ("JUSTICE BARRETT, with whom JUSTICE KAGAN joins, con-\ncurring")
            if RE_BYLINE.match(join_lines(body_lines[i:i + 5])):
                return i
    return None


def _opening_on_page(lines):
    """For a page whose running head can't be read: does a separate opinion
    start here?

    The Court's text sometimes has two running heads printed over each other
    on an opinion's first page (Dobbs: the Chief Justice's concurrence and
    the joint dissent), so the head is gibberish while the caption block and
    the announcement below it are clean. Returns (opinion key, index of the
    announcement line), or (None, None).
    """
    cap = next((i for i, l in enumerate(lines)
                if l.strip().startswith("SUPREME COURT OF THE UNITED STATES")),
               None)
    if cap is None:
        return (None, None)
    ann = find_announcement(lines[cap:])
    if ann is None:
        return (None, None)
    ann += cap
    text = join_lines(lines[ann:ann + 5])
    if re.match(r"per curiam", text, re.I):
        return (("PER CURIAM", None), ann)
    m = RE_BYLINE.match(text)
    role = " ".join(m.group("role").split())
    if role.startswith(("delivered", "announced")):
        return (("COURT", None), ann)
    # the running heads say "in judgment" for the announcement's "in the"
    role = role.replace("in the judgment", "in judgment")
    return (("|".join(_byline_names(m.group("who"))), role), ann)


def _unsigned_order(lines, continuing, nothing_yet):
    """The text on a page of an unsigned order, or None if it isn't one.

    An order of the Court has no running head, only the page header, on its
    first page (caption, "ON APPLICATION FOR STAY", date in brackets) and on
    those after it. Without this the whole order in Trump v. Illinois was
    left out, and only the separate opinions were read.
    """
    top = next((i for i, l in enumerate(lines) if l.strip()), None)
    if top is None or not RE_PAGE_HEADER.match(lines[top]):
        return None
    if continuing:
        return lines[top + 1:]
    if not nothing_yet or not any(
            l.strip().startswith("SUPREME COURT OF THE UNITED STATES")
            for l in lines[top + 1:top + 12]):
        return None
    date = next((i for i, l in enumerate(lines)
                 if re.match(r"\s*\[[A-Z][a-z]+ \d{1,2}, \d{4}\]\s*$", l)),
                None)
    return None if date is None else lines[date + 1:]


def _ending_before_appendix(lines):
    """For a page whose running head can't be read: the end of the opinion,
    if an appendix begins lower down on it (Dobbs, page 79, where the head
    is the appendix's printed over the opinion's). Returns the lines through
    "It is so ordered.", or None."""
    # drop the page header and the unreadable head below it
    i = 0
    while i < len(lines) and not lines[i].strip():
        i += 1
    i += 1
    while i < len(lines) and not lines[i].strip():
        i += 1
    while i < len(lines) and lines[i].strip():
        i += 1
    lines = lines[i:]
    end = next((i for i, l in enumerate(lines)
                if l.strip().endswith("It is so ordered.")), None)
    if end is None or not any(RE_APPENDIX_TITLE.match(l)
                              for l in lines[end + 1:]):
        return None
    return lines[:end + 1]


def derive_author(opinion_key, body_text):
    """Determine the author label for an opinion."""
    name, role = opinion_key
    if name == "PER CURIAM":
        return "Per Curiam"
    m = RE_AUTHOR_DELIVERED.search(body_text[:600])
    if name == "COURT":
        # a Court opinion can be joint too (Casey)
        joint = RE_BYLINE.search(body_text[:600])
        if joint and joint.group("role").startswith(("delivered", "announced")):
            names = _byline_names(joint.group("who"))
            if len(names) > 1:
                return _joint_label(names)
        if m:
            n = m.group("name").strip()
            if n.isupper():
                n = n.title()
            prefix = ("Chief Justice "
                      if re.search(r"CHIEF|Chief", m.group(0)[:12])
                      else "Justice ")
            return prefix + n
        if body_text.strip().lower().startswith("per curiam"):
            return "Per Curiam"
        return "The Court"
    if "|" in name:
        label = _joint_label(name.split("|"))
    else:
        label = f"Justice {name.title()}"
    if role and role != "opinion":
        role_clean = role.rstrip(".").strip()
        return f"{label} ({role_clean})"
    return label


def _joint_label(names):
    """['BREYER', 'SOTOMAYOR', 'KAGAN'] -> 'Justices Breyer, Sotomayor, and
    Kagan'. A joint opinion is known by "Justices "."""
    names = [n.title() for n in names]
    if len(names) == 2:
        return f"Justices {names[0]} and {names[1]}"
    return "Justices " + ", ".join(names[:-1]) + f", and {names[-1]}"


class RecordWriter:
    def __init__(self, case_name, docket):
        self.rows = []
        self.counter = 0
        self.case_name = case_name
        self.docket = docket
        self.author = ""
        # parallel record stream for the redline: (field, value, original,
        # author). original is the text as it stood in the source opinion;
        # "" marks pure insertions ("Footnote 3", "End of note.")
        self.redline = []

    def emit(self, field, value, original=None):
        self.counter += 1
        row = {
            "counter": self.counter,
            "case_name": self.case_name,
            "docket_number": self.docket,
            "author": self.author,
            "heading": "", "sentence": "", "citation": "",
            "footnote_sentence": "", "footnote_citation": "",
        }
        row[field] = value
        self.rows.append(row)
        self.redline.append(
            (field, value, value if original is None else original,
             self.author))


def emit_footnote(writer, num, text):
    """Parse footnote text into [7]/[8] records.

    A footnote with any substantive text is bracketed by "Footnote N" and
    "End of note." records (in the footnote_sentence column) so the reader
    knows to speak it; a citation-only footnote gets no bracket and is
    skipped entirely.
    """
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return
    parts = []
    for sent, _ref in split_sentences(text):
        if is_citation_sentence(sent, in_footnote=True):
            parts.append(("footnote_citation", sent, sent))
        else:
            parts.append(("footnote_sentence",
                          strip_embedded_citations(sent), sent))
    has_substance = any(k == "footnote_sentence" for k, _, _ in parts)
    if has_substance:
        # a note marked "*" has no number to read out
        writer.emit("footnote_sentence",
                    "Footnote." if num.startswith("*") else f"Footnote {num}",
                    original="")
    for kind, value, original in parts:
        writer.emit(kind, value, original=original)
    if has_substance:
        writer.emit("footnote_sentence", "End of note.", original="")


def process_opinion(writer, opinion_key, body_lines, footnotes):
    """Emit records for one opinion: headings, sentences, cites, footnotes."""
    body_text_probe = join_lines(body_lines[:12])
    writer.author = derive_author(opinion_key, body_text_probe)

    emitted_fns = set()
    para_buf = []
    stars = iter([num for num in footnotes if num.startswith("*")])

    def flush():
        if not para_buf:
            return
        text = join_lines(para_buf)
        para_buf.clear()
        if not text:
            return
        for sent, fnref in split_sentences(text):
            # keep the superscript digits
            original = (sent + (fnref or "")).replace(STAR_REF, "*")
            lead = re.match(r"(\d{1,2})\s+(?=[“‘\[]?[A-Z])", sent)
            if lead and lead.group(1) in footnotes \
                    and lead.group(1) not in emitted_fns \
                    and not RE_REPORTER_CITE.match(sent) \
                    and not RE_LISTED_CITE.match(sent):
                rest = re.sub(r"\([^()]*\)", " ", sent[lead.end():])
                if (RE_FINITE_VERB.search(rest) or RE_PROSE_PRONOUN.search(rest)):
                    emit_footnote(writer, lead.group(1), footnotes[lead.group(1)])
                    emitted_fns.add(lead.group(1))
                    sent = sent[lead.end():]
            sent, mid_refs = extract_midsentence_fnrefs(sent)
            all_refs = mid_refs + ([fnref] if fnref else [])
            if is_citation_sentence(sent):
                writer.emit("citation", sent, original=original)
            else:
                writer.emit("sentence", strip_embedded_citations(sent),
                            original=original)
            for ref in all_refs:
                if ref == STAR_REF:
                    ref = next(stars, None)
                if ref in footnotes and ref not in emitted_fns:
                    emit_footnote(writer, ref, footnotes[ref])
                    emitted_fns.add(ref)

    for line in body_lines:
        stripped = line.strip()
        indent = len(line) - len(line.lstrip())
        if stripped and indent >= 8 and RE_HEADING_TOKEN.match(stripped):
            flush()
            writer.emit("heading", stripped)
        elif stripped:
            para_buf.append(line)
        # blank lines: paragraph breaks — no flush needed; sentences span them
    flush()

    # any footnotes never referenced in the text (missed refs): emit at end
    for num in sorted(footnotes, key=lambda x: int(x.lstrip("*"))):
        if num not in emitted_fns:
            emit_footnote(writer, num, footnotes[num])


def tidy_case_name(name):
    """CourtListener copies the Court's "Revisions: 5/04/26" note into the
    names of revised opinions."""
    return re.sub(r"\s+Revisions?:.*$", "", name or "", flags=re.S)


def parse_case(data):
    """Parse one loaded JSON; returns (RecordWriter, warnings). Tidies the
    case name in `data` too, for callers that use it afterwards."""
    warnings = []
    meta = data.setdefault("metadata", {})
    if meta.get("case_name"):
        meta["case_name"] = tidy_case_name(meta["case_name"])
    case_name = meta.get("case_name", "Unknown")
    docket = meta.get("docket_number", "")

    ops = data.get("opinions") or []
    if not ops or not ops[0].get("text_available") or not ops[0].get("text"):
        return None, ["no opinion text available"]
    text = ops[0]["text"]
    text = RE_HTML_TAG.sub("", text)
    text = text.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
    text = repair_ligatures(text)
    note_spellings(text)

    pages = text.split("\x0c")
    writer = RecordWriter(case_name, docket)

    current_key = None
    from_announcement = False  # current_key came from a page with no head
    last_kept = False
    in_appendix = False
    unread = []             # PDF pages left out although nothing says why
    body_lines = []
    footnotes = {}          # number -> text
    open_fn = None          # number of the footnote continuing across pages
    open_fn_kept = False    # does the open footnote belong to kept content?
    carry = False           # is a footnote spilling onto the next page?
    star_count = 0          # justices' own notes marked "*", so far
    in_order = False        # inside an unsigned order, whose pages have no head

    def close_opinion():
        nonlocal body_lines, footnotes
        if current_key is not None and body_lines:
            process_opinion(writer, current_key, body_lines, footnotes)
        body_lines = []
        footnotes = {}

    for pageno, raw in enumerate(pages, 1):
        if not raw.strip():
            continue
        raw = strip_split_watermark(raw)
        head_idx, head = find_running_head(raw.split("\n"))
        kind, info = classify_head(head.strip() if head else None)
        keep = (kind == "opinion")

        # run the page parser on every page so footnote-spill tracking works
        # across skipped pages (front-matter amici notes spill into opinions)
        page = parse_page(raw, carry_expected=carry,
                          carry_fn=open_fn)

        opening = None
        only_footnotes = None      # None: all of the page's footnotes
        if kind == "other":
            opening, ann = _opening_on_page(page.body_lines)
            if not opening:
                order = _unsigned_order(page.body_lines,
                                        in_order and last_kept,
                                        current_key is None)
            if opening:
                keep, info = True, opening
                page.body_lines = page.body_lines[ann:]
            elif order:
                keep, info = True, ("PER CURIAM", None)
                page.body_lines = order
            elif last_kept and current_key is not None:
                ending = _ending_before_appendix(page.body_lines)
                if ending:
                    keep, info = True, current_key
                    page.body_lines = ending
                    # the other footnotes on the page are the appendix's
                    only_footnotes = set(re.findall(
                        r"[a-z’”\"\.,;:?!\)\]](\d{1,2})(?=\s|$)",
                        join_lines(ending)))
                    in_appendix = True

        if keep and not opening and only_footnotes is None:
            in_appendix = False
            # the next readable head has the Court's own wording of the role
            if from_announcement and info[0] == current_key[0]:
                current_key = info
                from_announcement = False

        if not keep and kind == "other" and current_key is not None:
            if any(RE_APPENDIX_TITLE.match(l) for l in page.body_lines):
                in_appendix = True
            elif not in_appendix and not re.search(r"Reporter[’']s Note",
                                                   raw[:300]):
                unread.append(pageno)
        last_kept = keep
        in_order = bool(kind == "other" and keep and not opening
                        and info == ("PER CURIAM", None))

        if keep and info != current_key:
            # Lines before the new author announcement are either the tail
            # of the previous opinion (print format: opinions can end and
            # begin on the same page) or the case-caption block that slip
            # opinions repeat on every separate opinion's first page. The
            # caption starts at a standalone "SUPREME COURT OF THE UNITED
            # STATES" line (or the NOTICE block above it) — drop from there.
            ann = find_announcement(page.body_lines)
            if ann is not None and ann > 0:
                pre = page.body_lines[:ann]
                cap = next(
                    (j for j, l in enumerate(pre)
                     if l.strip().startswith("SUPREME COURT OF")
                     or l.strip().startswith("NOTICE: ")),
                    None)
                if cap is not None:
                    pre = pre[:cap]
                if current_key is not None:
                    body_lines.extend(pre)
                page.body_lines = page.body_lines[ann:]
            close_opinion()
            current_key = info
            from_announcement = bool(opening)
            # a footnote open at an opinion boundary belongs to prior content
            open_fn_kept = False

        # continuation of a spilled footnote: keep or discard by owner
        if page.continuation and open_fn is not None:
            if open_fn_kept and keep:
                footnotes[open_fn] = (
                    footnotes.get(open_fn, "") + " "
                    + join_lines(page.continuation)
                ).strip()
            # else: continuation of skipped material — drop it

        if keep:
            for i, (num, fn_lines) in enumerate(page.footnotes):
                if num != "*":
                    continue
                # the Court marks every such note "*", so number them here
                own = not RE_COUNSEL_NOTE.match(join_lines(fn_lines))
                if own:
                    star_count += 1
                    page.footnotes[i] = (f"*{star_count}", fn_lines)
                for j, line in enumerate(page.body_lines):
                    if RE_BODY_STAR.search(line):
                        page.body_lines[j] = RE_BODY_STAR.sub(
                            STAR_REF if own else "", line, count=1)
                        break
            body_lines.extend(page.body_lines)
            body_lines.append("")  # page boundary = paragraph break at most

            for num, fn_lines in page.footnotes:
                if num == "*":
                    continue  # counsel/amici star notes are not opinion text
                if only_footnotes is not None and num not in only_footnotes:
                    continue
                fn_text = join_lines(fn_lines)
                if num in footnotes:
                    footnotes[num] += " " + fn_text
                else:
                    footnotes[num] = fn_text

        # update spill state
        if page.footnotes:
            open_fn = page.footnotes[-1][0]
            open_fn_kept = (keep and open_fn != "*"
                            and (only_footnotes is None
                                 or open_fn in only_footnotes))
            carry = page.carry_open
        elif page.continuation:
            carry = page.carry_open
        elif carry:
            # expected a continuation but found none — give up
            carry = False
            open_fn = None

    close_opinion()

    if not writer.rows:
        warnings.append("no opinion content found (no 'Opinion of the Court' "
                        "or per curiam pages)")
        return None, warnings
    if unread:
        shown = ", ".join(str(n) for n in unread[:12])
        warnings.append(
            f"{len(unread)} page(s) left out because the running head could "
            f"not be read (PDF page {shown}"
            f"{', ...' if len(unread) > 12 else ''}): check that no opinion "
            "text is missing")
    return writer, warnings


# --------------------------------------------------------------------------
# Redline output
# --------------------------------------------------------------------------

import difflib
import html as _htmlmod


def _word_diff_html(original, final):
    """Render original -> final as HTML with <del>/<ins> word spans."""
    esc = _htmlmod.escape
    ow, nw = original.split(), final.split()
    sm = difflib.SequenceMatcher(None, ow, nw, autojunk=False)
    parts = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            parts.append(esc(" ".join(ow[i1:i2])))
        else:
            if i2 > i1:
                parts.append("<del>" + esc(" ".join(ow[i1:i2])) + "</del>")
            if j2 > j1:
                parts.append("<ins>" + esc(" ".join(nw[j1:j2])) + "</ins>")
    return " ".join(p for p in parts if p)


_REDLINE_CSS = """
body { font: 17px/1.65 Georgia, 'Times New Roman', serif; color: #111;
       max-width: 46em; margin: 2em auto; padding: 0 1.2em;
       background: #fff; }
h1 { font-size: 1.35em; margin-bottom: 0.1em; }
h2 { font-size: 1.1em; margin: 1.6em 0 0.6em; border-bottom: 1px solid #999;
     padding-bottom: 0.2em; }
.docket { color: #555; margin-top: 0; }
.legend { font: 14px/1.5 -apple-system, 'Helvetica Neue', sans-serif;
          background: #f5f5f5; border: 1px solid #ddd; border-radius: 6px;
          padding: 0.7em 1em; margin: 1.2em 0 2em; }
del { color: #b0261c; text-decoration: line-through;
      text-decoration-color: #b0261c99; }
ins { color: #14691b; background: #e8f7e8; text-decoration: none;
      padding: 0 0.15em; border-radius: 2px; }
.heading { text-align: center; font-weight: bold; margin: 1.2em 0 0.5em; }
.fn { margin: 0.7em 0 0.7em 1.8em; padding: 0.35em 0.9em;
      border-left: 3px solid #8fbf8f; background: #f7fcf7;
      font-size: 0.94em; }
p { margin: 0.7em 0; }
"""


def render_redline(writer):
    """Build the HTML redline of the parsed opinion, as a string.

    Everything the read-aloud program skips (citation sentences, embedded
    citation matter, footnote reference digits) is shown struck through;
    inserted speech cues ("Footnote 3", "End of note.") are shown as
    additions. Footnotes appear at the point where they are spoken, inside
    a shaded block. Page furniture (running heads, caption blocks, the
    syllabus) is omitted entirely, not struck.
    """
    esc = _htmlmod.escape
    out = []
    out.append("<!DOCTYPE html>\n<html><head><meta charset='utf-8'>")
    out.append(f"<title>{esc(writer.case_name)} — redline</title>")
    out.append(f"<style>{_REDLINE_CSS}</style></head><body>")
    out.append(f"<h1>{esc(writer.case_name)}</h1>")
    out.append(f"<p class='docket'>No. {esc(writer.docket)} — "
               "parser redline</p>")
    out.append("<div class='legend'><del>Struck text</del> is removed "
               "before reading aloud (citations, reporter numbers, pin "
               "cites, footnote markers). <ins>Green text</ins> is added "
               "by the parser (spoken footnote cues; footnotes are moved "
               "to the sentence that references them). Page headers, "
               "caption blocks, and the syllabus are omitted entirely.</div>")

    cur_author = None
    para = []          # accumulating body spans
    fn_block = []      # accumulating footnote spans

    def flush_para():
        if para:
            out.append("<p>" + " ".join(para) + "</p>")
            para.clear()

    def flush_fn():
        if fn_block:
            out.append("<div class='fn'>" + " ".join(fn_block) + "</div>")
            fn_block.clear()

    for field, value, original, author in writer.redline:
        if author != cur_author:
            flush_para()
            flush_fn()
            cur_author = author
            out.append(f"<h2>{esc(author)}</h2>")
        if field.startswith("footnote_"):
            flush_para()
            if original == "":                       # inserted cue
                fn_block.append(f"<ins>{esc(value)}</ins>")
                if value == "End of note.":
                    flush_fn()
            elif field == "footnote_citation":
                fn_block.append(f"<del>{esc(original)}</del>")
            else:
                fn_block.append(_word_diff_html(original, value))
            continue
        flush_fn()
        if field == "heading":
            flush_para()
            out.append(f"<div class='heading'>{esc(value)}</div>")
        elif field == "citation":
            para.append(f"<del>{esc(original)}</del>")
        else:                                        # sentence
            para.append(_word_diff_html(original, value))
    flush_para()
    flush_fn()
    out.append("</body></html>")
    return "\n".join(out)


def write_redline(writer, outpath):
    """Write the HTML redline to a file."""
    with open(outpath, "w", encoding="utf-8") as f:
        f.write(render_redline(writer))


# --------------------------------------------------------------------------
# Driver
# --------------------------------------------------------------------------

def output_stem(case_name, docket):
    name = re.sub(r"[^A-Za-z0-9]", "", case_name)
    dock = re.sub(r"[^A-Za-z0-9\-]", "", docket or "nodocket")
    return f"{name}-{dock}"


def output_filename(case_name, docket):
    return output_stem(case_name, docket) + ".csv"


def process_file(path, outdir):
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    writer, warnings = parse_case(data)
    for w in warnings:
        print(f"  ! {os.path.basename(path)}: {w}")
    if writer is None:
        return None
    meta = data.get("metadata", {})
    outname = output_filename(meta.get("case_name", "Unknown"),
                              meta.get("docket_number", ""))
    outpath = os.path.join(outdir, outname)
    with open(outpath, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDNAMES)
        w.writeheader()
        w.writerows(writer.rows)
    write_redline(writer, outpath[:-4] + "-redline.html")
    return outpath, len(writer.rows)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    base = os.path.dirname(os.path.abspath(__file__))
    ap.add_argument("--input", default=None,
                    help="folder of opinion JSON files")
    ap.add_argument("--output", default=None,
                    help="CSV output folder (default: _Output)")
    ap.add_argument("--file", help="process a single JSON file instead")
    args = ap.parse_args()

    if not (args.file or args.input):
        ap.print_help()
        return

    in_dir = args.input or os.path.join(base, "_Input")
    out_dir = args.output or os.path.join(base, "_Output")
    os.makedirs(out_dir, exist_ok=True)

    if args.file:
        files = [args.file]
    else:
        if not os.path.isdir(in_dir):
            if args.input:
                sys.exit(f"Input folder not found: {in_dir}")
            files = []
        else:
            files = sorted(
                os.path.join(in_dir, f)
                for f in os.listdir(in_dir)
                if f.lower().endswith(".json")
            )
    if not files:
        if args.input:
            print(f"No JSON files found in {in_dir}")
        return

    ok = skipped = 0
    for path in files:
        try:
            result = process_file(path, out_dir)
        except Exception as e:  # keep the batch going
            print(f"  ! {os.path.basename(path)}: ERROR {e}")
            skipped += 1
            continue
        if result is None:
            skipped += 1
        else:
            outpath, nrows = result
            print(f"  ✓ {os.path.basename(path)} -> "
                  f"{os.path.basename(outpath)} ({nrows} records, "
                  f"+ redline)")
            ok += 1
    print(f"\nDone: {ok} parsed, {skipped} skipped.")


if __name__ == "__main__":
    main()
