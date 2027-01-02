# What can limit an answer

An answer is complete, or it says what was left out. Notes about this are shown under
**Evidence limitations** below the answer.

| What | Limit | What happens at the limit |
|---|---|---|
| Lists of files and "list all diagrams" | none for files; diagrams until the source text below is full | a note gives the number left out |
| Search for diagrams about a subject | the 10 that fit best | the answer gives the total and how to see all |
| Length of an answer | `llm_max_output_tokens`, 32,768 tokens | no answer is shown, and the message says why |
| Source text for one answer | `llm_max_context`, 200,000 characters | if the passages found need more than 60% of it, the model gets notes on all of them, see [below](#how-a-question-is-searched); otherwise a note gives the number of passages that didn't fit |
| Rows of a table query | as many as fit in the source text | a note gives the numbers |
| A table query that stops early by itself | chosen by the model | a note says that there may be more rows |
| Tables in PDFs | stored as tables from three rows of data on | smaller ones stay in the text of their page. Documents loaded before this was so lack them until they are [read again](original-downloads.md#reading-a-document-again) |
| PDF tables that run over several pages | joined to one table if only running titles and page numbers stand between the parts, and the column titles are repeated, or are bold while the rows are not | otherwise each part counts as a table of its own, without a note. In documents loaded before this was so, the parts are joined once they are [read again](original-downloads.md#reading-a-document-again) |
| Stored tables that fit a question | all of them together a fifth of the source text, 40,000 characters | of a longer table, only the rows that match best are used, and a note gives the numbers |
| Passages for a question | none, see [below](#how-a-question-is-searched) | |
| Time for searching | `search_time_limit_seconds`, 900 seconds (15 minutes); 0 sets no limit | the answer uses what was found by then, and a note says how far the search got |
| Time for the rest of an answer, in the Playground, in previews and for questions sent in the background | `async_query_timeout_seconds`, 600 seconds; doesn't count if the search has no limit | no answer is shown, and the message says why |
| Lists and the sentence that introduces them | kept in one passage if they fit into it: 1,024 characters for a part of a question, 2,048 for the question itself | of a longer list, the passages beside the one found come along, together about 2,000 characters before and after it. A list that runs on further can lack its end, without a note. Documents loaded before this was so keep their passages until they are [read again](original-downloads.md#reading-a-document-again) |
| Notes on the passages found | 60% of the source text, 120,000 characters | they are shortened once more, and a note says so |
| Parts of a question searched on their own | the profile's `max_subtasks`, 3 | a note says how many parts there were |
| Pictures beside an answer | `answer_max_images`, 2 | the other pictures stay reachable through the sources |

## How a question is searched

A fixed number of passages is too many for one question and too few for another. So Sauron goes on as long as
it finds something:

1. It collects the passages closest to the question, by meaning and by words: 120 to begin with. Each part of a
   question with several parts is searched for as well.
2. The [reranker](models.md#reranker) puts them in order by how well they fit.
3. The chat model checks them from the top, 12 at a time, and names those with something for the answer. It goes on
   at least to the bend where the scores stop falling fast, and then until 24 in a row have nothing.
4. If some of them were far down in what step 1 collected, there may be more. Then twice as many are collected, and
   again, until the later ones have nothing.

A question about one fact is done after a few dozen passages. The time for a long list depends on how many
passages belong to it, not on the size of the library.

Stored tables are searched while the model checks passages. In what the model gets for the answer, the summary of a
file stands once, not with every passage, and doesn't count as text of the passages.

If the passages found are too long together for the model, it first reads them file by file and makes notes on
what each file says about the question. Every note names its passage, so the answer can cite and quote it.
Questions for instructions or commands never get notes: they need the exact wording.

The model that writes the answer is told what was searched, so it doesn't have to guess whether something is missing.

| Note below the answer | What it means |
|---|---|
| none | The search went on until nothing more was found, and all of it reached the model |
| "The search stopped at its time limit of 15 minutes, so this answer may be incomplete. ..." | Ask a narrower question, or raise the limit under **Settings → Models** |
| "The 180 passages found in 12 files are too long together for the model to take in at once. ..." | All of them were read. The model got notes instead of the full text. The cited source has the exact wording |
| "The summaries of 40 files were still too large, so Sauron shortened them once more. ..." | Small details may be missing. Ask a narrower question |
| "Not everything was read, so this answer may be incomplete: ..." | The model failed, or the time was up, while it made notes on the files named there. Ask about one of them alone |
| "The model couldn't tell whether 12 passages fit the question. ..." | Its reply was no use, even after another try. The passages were used, so nothing is lost |
| "The reranking service didn't answer, ..." | Sauron used its built-in reranker. The answer is complete, but took longer |
| "The reranker failed, ..." | The passages were checked in the order of the search. The answer may miss something |
