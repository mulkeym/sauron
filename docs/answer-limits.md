# What can limit an answer

An answer is complete, or it says what was left out. Notes about this are shown under
**Evidence limitations** below the answer.

| What | Limit | What happens at the limit |
|---|---|---|
| Lists of files and "list all diagrams" | none for files; diagrams until the source text below is full | a note gives the number left out |
| Search for diagrams about a subject | the 10 that fit best | the answer gives the total and how to see all |
| Length of an answer | `llm_max_output_tokens`, 32,768 tokens | no answer is shown, and the message says why |
| Source text for one answer | `llm_max_context`, 200,000 characters | for a question about many documents, see [below](#questions-that-read-whole-files); otherwise a note gives the number of passages that didn't fit |
| Rows of a table query | as many as fit in the source text | a note gives the numbers |
| A table query that stops early by itself | chosen by the model | a note says that there may be more rows |
| Tables in PDFs | stored as tables from three rows of data on | smaller ones stay in the text of their page. Documents loaded before this was so lack them until they are [read again](original-downloads.md#reading-a-document-again) |
| PDF tables that run over several pages | joined to one table if only running titles and page numbers stand between the parts, and the column titles are repeated, or are bold while the rows are not | otherwise each part counts as a table of its own, without a note. In documents loaded before this was so, the parts are joined once they are [read again](original-downloads.md#reading-a-document-again) |
| Stored tables that fit a question | all of them together a fifth of the source text, 40,000 characters | of a longer table, only the rows that match best are used, and a note gives the numbers |
| Passages for a normal question | 30, or 15 / 60 with the profile's search depth on Focused / Thorough | the best matching ones are used, without a note |
| Lists and the sentence that introduces them | kept in one passage if they fit into it: 1,024 characters for a part of a question, 2,048 for the question itself | of a longer list, the passages beside the one found come along, together about 2,000 characters before and after it. A list that runs on further can lack its end, without a note. Documents loaded before this was so keep their passages until they are [read again](original-downloads.md#reading-a-document-again) |
| Documents for a question about many documents | those that match best | a note gives the number that was not looked at |
| Reading long documents | half of `async_query_timeout_seconds` | a note names the documents that were not read completely, with the number of sections |
| Summaries of the files that were read | 60% of the source text, 120,000 characters | they are shortened once more, and a note says so |
| Parts of a question searched on their own | the profile's `max_subtasks`, 3 | a note says how many parts there were |
| Pictures beside an answer | `answer_max_images`, 2 | the other pictures stay reachable through the sources |

## Questions that read whole files

For an overview, a comparison or a total, Sauron reads the matching files from beginning to end, section by
section, and writes down what each one says about the question. The model that writes the answer then gets:

1. a record of what was read: one line for each group of files, with those that have nothing on the question
2. these summaries, and the passages they come from
3. the full text of the files that have something on the question, smallest first, as far as it fits

A file that was read completely and has nothing on the question isn't passed on, except for passages that the
search found directly. The overview from the knowledge graph is left out if every file was read completely.

| Note below the answer | What it means |
|---|---|
| none | Every file was read completely, and everything about the question reached the model |
| "The 8 files used for this answer are too large together for the model to take in at once. ..." | All of them were read. The note names those the model got as a summary instead of the full text. The cited source has the exact wording |
| "The summaries of 40 files were still too large, so Sauron shortened them once more. ..." | Small details may be missing. Ask a narrower question |
| "Not everything was read, so this answer may be incomplete: ..." | The model failed or was too slow for part of the files named there. Ask about one of them alone |
| "3 of 9 files were not read, because their summaries don't fit the question: ..." | Sauron looked only at the summaries of these files. Ask about one of them directly if it should be included |
