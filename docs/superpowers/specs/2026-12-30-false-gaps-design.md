# No invented gaps in answers about many files

Approved on 2026-12-30.

## Problem

Answers about many files listed "evidence gaps" that didn't exist, and a note said that passages were "used as
notes" without saying which files, why, or whether anything was lost. Every file had been read to the end, and
the answers were correct.

Two causes:

- Files that had been read with nothing found were still passed on in full. They took most of the room, so the
  files that did have the answer arrived in pieces.
- The model that writes the answer wasn't told what had been read. It took the edges of those pieces for missing
  text.

## What changed

1. **Only text that matters is passed on.** A file that was read completely and has nothing on the question is left
   out, except for passages that the search found directly. If no file has anything, all of them are passed on as
   before. The overview from the knowledge graph is left out only if every file was read completely. Files with
   something on the question go first, the smallest first, so that as many as possible arrive in full.
2. **The model is told what was read.** A record above the evidence has one line for each group of files. Passages say
   which part of their file they are. A gap is only something the question asks for that the files don't say, or a file
   that wasn't read completely.
3. **Notes say how many files, why, what was done, and which ones.** Sauron counts, not the model. If everything was
   read and everything about the question was passed on, there is no note. The wordings are in
   [What can limit an answer](../../answer-limits.md#questions-that-read-whole-files).

This applies to overviews, comparisons and totals. Questions that only search for passages work as before; their notes
got clearer wording too.

## Not part of this

- The check of the summaries before reading keeps every file if the model's reply is unclear. Relying on it more would
  save time, but would skip files on their summary alone.
- The strategies themselves, the size of the source text, and how files are read when they are uploaded.
