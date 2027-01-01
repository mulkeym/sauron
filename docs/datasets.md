# Datasets

A dataset is a set of documents that the same people can use. Open **Datasets** in Sauron's admin
pages and select one to manage it.

## Who can use it

Choose the groups under **Who can use it** and select **Save**. The box above the button says what
saving will do, for example "engineering gains access to 2 documents and 17 tables."

The choice covers:

- every document in the dataset, with its text and diagrams
- the tables read from those documents
- documents added later, by upload, through the API or by a connector

A group's name must be exactly the one your sign-in system or Open WebUI sends. Capital letters
count, and `engineers` is not `engineering`. To use a group that isn't offered, type it and select
**Add group**. The page warns about names that aren't in Sauron's own list of groups. That is only
a reminder to check the spelling.

With no group chosen, nobody can use the dataset's documents.

## Open to everyone

Tick **Open to everyone** if anybody may read the dataset. Groups then no longer matter for reading it, in Open WebUI
too, and [chat widgets without sign-in](chat-widgets.md#without-sign-in) can search it.

- The page shows how many files that concerns and which widgets use the dataset.
- Files that are added later are open as well. My documents says so before an upload.
- Documents with their own groups stay closed.
- The groups under **Who can use it** stay as they are and count again as soon as you close the dataset.
- Managing still takes a group under **Managed by**.

Nobody can be given this by a sign-in service, by Open WebUI or by typing a group. It is only set here, and the **Audit log** keeps who opened or closed what.

## Who can manage it

Choose groups under **Managed by** to let people add, replace and delete the dataset's files without
Sauron's admin pages. They have to be in a group that can use the dataset as well. They do it from
Open WebUI: see [My documents](my-documents.md). With no group chosen, only administrators can.

## Documents with their own groups

**Access**, next to a document, lets it differ from its dataset. The document is then marked **Own
groups**, and changes to the dataset leave it alone. Choose **Same as the dataset** to undo that.

When a dataset has such documents, the page offers to give them the dataset's groups too. It never
does so by itself.

Groups typed during an upload, or set on a connector, also count as the document's own if they
differ from the dataset's. Leave them blank to follow the dataset.

## Turning a dataset off

Clear **On** and save. Its documents, diagrams and tables are left out of every answer and search,
for everyone, until you turn it on again. Nothing is deleted.

Before this page existed, "Deactivate" only hid a dataset's name. Datasets deactivated back then
are now really off. Turn on any that you still need.

## Moving and deleting

**Move** puts a document in another dataset. It gets the groups of that dataset, unless you choose
to keep the ones it has. The page shows who gains or loses access first.

**Delete** removes a document, its search text and its tables. It can't be undone. **Audit log** keeps who added, replaced and deleted which file.

## If a save doesn't finish

Sauron takes access away first and gives it last. After a save that failed halfway, someone may be
missing access, but nobody keeps access that you removed. Save again to complete it.
