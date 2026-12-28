# Managing datasets

Approved 2026-12-28.

## Why

Sauron answers only from documents shared with a group the person belongs to. Those groups were
kept on each document and on each table read from it, and a dataset only supplied a starting
value. Changing a dataset, or a document, left the rest as it was. Turning a dataset off only hid
its name.

## What changes

**A dataset has its own page:** name, description, on or off, who can use it, its documents,
upload, move and delete. Before saving, the page says what will change: "engineering gains access
to 17 tables".

**The dataset decides who can use its documents.** Saving its groups updates every document in it,
every passage in the search index and every table read from those documents. New uploads, API
uploads and crawled pages take the dataset's groups too.

**One document can differ.** Its page row then says "Own groups", and changes to the dataset leave
it alone. The page offers to include such documents, but never does so by itself, because that
could open a document someone had restricted.

**Off means off.** Documents in a dataset that is off are left out of answers, search, lists,
diagrams, tables and the knowledge graph, for everyone, until it is turned on again. Nothing is
deleted.

## Rules

- A table always has the groups of the document it was read from.
- Access is narrowed first and widened last: search index narrowed, then one database transaction,
  then the tables in memory, then the search index widened. A failure in between can leave someone
  without access until the save is repeated or Sauron restarts. It can't leave access that was
  taken away.
- One change to access runs at a time.
- A document that finishes loading after its dataset changed gets the new groups.
- Moving a document asks whether to use the new dataset's groups or keep the present ones.

## Existing installations

- A new column, `documents.own_groups`, is added at the first start. Documents whose groups differ
  from their dataset's are marked as having their own, so nobody gains or loses a document.
- Tables that differ from their document are not changed at startup. The dataset's page shows
  them, and saving it fixes them.
- **Datasets that were "deactivated" before now really are off**, so their documents drop out of
  answers. Turn them on again on the dataset's page.

## Considered

- *Work out access from the dataset at question time.* The search index filters by the groups
  stored with each passage, so every search would need rewriting. Rejected.
- *Groups per category.* Categories are assigned by a model, which shouldn't decide access.
  A category's groups stay a fallback for uploads outside a dataset, or into one without groups.

## Not included

Deleting a dataset, letting non-administrators manage documents, and doing any of this from inside
Open WebUI.
