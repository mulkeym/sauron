# What can limit an answer

An answer is complete, or it says what was left out. Notes about this are shown under
**Evidence limitations** below the answer.

| What | Limit | What happens at the limit |
|---|---|---|
| Lists of files and "list all diagrams" | none for files; diagrams until the source text below is full | a note gives the number left out |
| Search for diagrams about a subject | the 10 that fit best | the answer gives the total and how to see all |
| Length of an answer | `llm_max_output_tokens`, 32,768 tokens | no answer is shown, and the message says why |
| Source text for one answer | `llm_max_context`, 200,000 characters | a note gives the number of passages left out |
| Rows of a table query | as many as fit in the source text | a note gives the numbers |
| A table query that stops early by itself | chosen by the model | a note says that there may be more rows |
| Tables in PDFs | stored as tables from three rows of data on | smaller ones stay in the text of their page. Documents loaded before this was so lack them until they are [read again](original-downloads.md#reading-a-document-again) |
| PDF tables that run over several pages | joined to one table if only running titles and page numbers stand between the parts, and the column titles are repeated, or are bold while the rows are not | otherwise each part counts as a table of its own, without a note. In documents loaded before this was so, the parts are joined once they are [read again](original-downloads.md#reading-a-document-again) |
| Stored tables that fit a question | all of them together a fifth of the source text, 40,000 characters | of a longer table, only the rows that match best are used, and a note gives the numbers |
| Passages for a normal question | 30, or 15 / 60 with the profile's search depth on Focused / Thorough | the best matching ones are used, without a note |
| Lists and the sentence that introduces them | kept in one passage if they fit into it: 1,024 characters for a part of a question, 2,048 for the question itself | of a longer list, the passages beside the one found come along, together about 2,000 characters before and after it. A list that runs on further can lack its end, without a note. Documents loaded before this was so keep their passages until they are [read again](original-downloads.md#reading-a-document-again) |
| Documents for a question about many documents | those that match best | a note gives the number that was not looked at |
| Reading long documents | half of `async_query_timeout_seconds` | a note names the documents that were not read to the end |
| Parts of a question searched on their own | the profile's `max_subtasks`, 3 | a note says how many parts there were |
| Pictures beside an answer | `answer_max_images`, 2 | the other pictures stay reachable through the sources |
