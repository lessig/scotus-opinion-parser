# scotus-opinion-parser

This program separates the prose of a U.S. Supreme Court opinion from its
citations. It turns the opinion into a table of headings, sentences, citations
and footnotes, so that the sentences alone can be read, or read aloud, straight
through.

For example, here is a passage from *Barnes v. Felix*, one of the samples:

> The history of the interaction, as well as other past circumstances known to
> the officer, thus may inform the reasonableness of the use of force. The
> Court's decision in Plumhoff v. Rickard, 572 U. S. 765 (2014), well
> illustrates the point. The excessive-force claim there concerned the fatal
> shooting of a driver at the end of a "dangerous car chase" lasting more than
> five minutes. Id., at 768.

It becomes four rows:

| Row | Column | Text |
|---|---|---|
| 103 | sentence | The history of the interaction, as well as other past circumstances known to the officer, thus may inform the reasonableness of the use of force. |
| 104 | sentence | The Court's decision in Plumhoff v. Rickard, well illustrates the point. |
| 105 | sentence | The excessive-force claim there concerned the fatal shooting of a driver at the end of a "dangerous car chase" lasting more than five minutes. |
| 106 | citation | Id., at 768. |

A citation inside a sentence is removed from it. A citation that stands alone
gets a row of its own.

## Running it

You need Python 3.9 or later. There is nothing to install. From this folder:

```bash
python3 parse_sct.py --input samples --output out
```

For each case you get a CSV file and an HTML redline, which shows the opinion
with everything the parser removed struck through and everything it added in
green. `samples/expected` holds what you should see. To parse one file:

```bash
python3 parse_sct.py --file samples/case_129.json --output out
```

## Input

Each case is one JSON file:

```json
{
  "metadata": {"case_name": "Barnes v. Felix", "docket_number": "23-1239"},
  "opinions": [{"text": "...", "text_available": true}]
}
```

Only the first item in `opinions` is read. It should hold the whole decision:
the majority and every separate opinion. The text is plain text of the kind
`pdftotext -layout` makes, and that CourtListener supplies as `plain_text`. It
must keep the form feeds between pages and the spaces that indent each line,
because the parser uses both to find page headers, headings and footnotes.

This program does not download opinions and does not read PDFs. You can get the
text from the [CourtListener API](https://www.courtlistener.com/help/api/rest/).

## Output

| Column | What it holds |
|---|---|
| `corrections` | always empty, reserved for a human reviewer |
| `counter` | row number within the case |
| `case_name` | from the JSON metadata |
| `docket_number` | from the JSON metadata |
| `author` | the opinion's author, such as "Justice Alito", "Justice Thomas (concurring)" or "Per Curiam" |
| `heading` | a section heading numeral ("II", "A", "1") |
| `sentence` | a sentence of prose, with reporter citations removed |
| `citation` | a citation sentence |
| `footnote_sentence` | a sentence of prose inside a footnote |
| `footnote_citation` | a citation sentence inside a footnote |

Every row has the first five filled in, apart from `corrections`, and exactly
one of the last five. The syllabus is left out. Each footnote follows the
sentence that refers to it, between the rows "Footnote N" and "End of note." A
note the Court marks with an asterisk is headed "Footnote." with no number, and
notes about counsel are left out.
A footnote whose reference was not found comes at the end of its opinion.

## Limits

It is built for the two page layouts the Supreme Court uses, the slip opinion
and the preliminary print. It will not do well on other courts.

Its accuracy has not been measured against an opinion marked up by hand. It does
make mistakes. For instance, a case name is left behind when the citation after
it is removed, as in row 104 above.

State codes and C.F.R. citations are left in the sentences on purpose.

Many of the Court's preliminary prints lose the letters "fi" and "fl" when they
are turned into text, so that "officer" becomes "offcer". The parser detects
this and puts the letters back, using the word list at `/usr/share/dict/words`.
Macs have that file. Many Linux systems do not, and there the repair is silently
skipped, so output can differ. Some words cannot be repaired safely, because the
damaged form is a word too. In *Barnes*, "when a driver flees" stays "when a
driver fees".

A hyphen at the end of a line may belong to the word or only mark a break. The
parser goes by how the opinion spells the word elsewhere, and then by the same
word list. It is sometimes wrong ("bold-face"), and without the word list it
drops more hyphens that belong.

## If you want to find citations

Use [eyecite](https://github.com/freelawproject/eyecite). It finds citations and
identifies what they refer to. This program answers a different question: what is
left of an opinion when the citations are taken out.

## Credits

The opinion text in `samples` comes from
[CourtListener](https://www.courtlistener.com/), and most of `reporters.txt`
comes from [reporters-db](https://github.com/freelawproject/reporters-db). Both
are projects of the [Free Law Project](https://free.law/). Opinions of the Court
are in the public domain.

The code is under the BSD 2-Clause licence. See `LICENSE` and
`THIRD-PARTY-NOTICES.md`.

Offered as is. Issues are welcome but may not be answered.
