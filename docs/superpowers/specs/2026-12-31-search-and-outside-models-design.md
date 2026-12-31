# One search for every question, and outside models for it

Approved in conversation on 2026-12-31. It continues step 2 of the
[modular design](2026-12-28-modular-sauron-design.md).

## Why

- A question for a list got either a quick search (30 passages, and nothing said so) or a complete
  reading of every file. Which one depended on its wording. Reading every file doesn't scale, and a
  fixed number of passages loses items.
- Some organizations have their own embedding and reranking services. They should be able to use them,
  and nobody should have to.

## Approaches considered

| Approach | Trade-off |
|---|---|
| Read everything when in doubt | Complete, but the time grows with the library. Rejected. |
| Best passages up to a fixed number or up to the knee of the scores | Fast. The number loses items, and scores that fall slowly have no clear knee. |
| **Rank, keep all above the knee, and let the chat model check on from there** | Time grows with the number of matches. Chosen: it missed nothing in four of four test questions. |

## The search

It answers every question about content: "lookup", "sweep" and "temporal". File lists, tables, procedures
and comparisons keep their own ways. Those that fell back to reading every file use this search instead.

1. **Find.** Get the closest passages by meaning and by words, 120 at first (60 for a focused answer profile,
   240 for a thorough one). Each part of a question with several parts is searched for on its own as well.
2. **Rank.** The reranker scores each passage with its file name and heading, without the summary that is
   repeated on every passage. Only the order of the scores counts, and where they stop falling fast, because
   every reranker has its own scale.
3. **Check.** The chat model gets the passages in batches of 12, best first, and names those that hold
   something for the answer. It goes on past the knee until two batches in a row have nothing.
4. **Go on or stop.** If something useful came from the second half of what step 1 found, there may be more.
   The next round gets twice as many. The first round is also repeated if it found nothing at all.
5. **Use.** Useful passages lead the evidence. Others above the knee fill the room that is left. If the useful
   ones don't fit into the model's input, the model makes notes on them, file by file, and every note names
   its passage.

A batch that can't be checked is kept, and the answer says so.

**Time limit.** `search_time_limit_seconds`, 900 by default, 0 for none, on the Models page. When it ends a
search, the answer uses what was found and says how far the search got. A whole answer in the Playground, in a
preview or in the background gets this time plus `async_query_timeout_seconds` for everything else, so one limit
can't cut the other short. Without a limit for the search there is none for the whole answer either.

## Outside services

| Service | Request | Without it |
|---|---|---|
| Reranking | `POST {address}/rerank` with `model`, `query`, `documents`, `top_n` | The built-in reranker. This is the default. |
| Embedding | `POST {address}/embeddings` | The built-in model. This is the default. |

- Both have an address, a model name and an API key. The key is stored like the chat model's.
- If the reranking service fails, the built-in one takes over for that question. The answer and the overview
  page say so.
- If the embedding service fails, a question gets a clear message. There is no built-in replacement, because
  the vectors of two models can't be compared.
- The texts an embedding model wants in front of a question and of a passage follow from its name, and can be
  entered. So can the longest text.
- Matching pictures and table rows to a question needs scores with a fixed meaning. Those keep the built-in
  reranker. In a test with 14 questions about diagrams, the outside one was no better at it.

## Changing the embedding model

- At every start, Sauron embeds a few stored passages again and compares the result with their stored vectors.
  That works for an index of any age, and also notices if another model answers under the same name. The name of
  the model is recorded for the control panel, and so that a built-in model needn't be loaded for the check.
- If they differ, Sauron computes the vectors again from the stored text, for the passages and for the knowledge
  graph. No file is read again, and no picture is described again.
- The new index is built beside the old one and replaces it when it is complete. After a failure the old one is
  still there, and going back to the old setting makes it usable at once.
- Until then, questions get a message with the progress, and uploads wait.

## Not in this change

- Leaving the built-in models out of the image (step 3 of the modular design).
- A table of facts that is filled at upload, for totals over thousands of files.
