# "My documents": owners manage files from Open WebUI

**Status:** proposed 2026-12-29. Replaces the documents panel and the manager groups in
`2026-12-25-openwebui-document-management-design.md`.

## Why

Documents can only be added in Sauron's admin site, behind one shared admin sign-in. The people who
know the documents work in Open WebUI. A few of them, the owners, should keep their datasets up to
date from there. Everyone else only asks questions.

## Who may do what

An administrator puts the owners into one group in Open WebUI, called `owners`.

> A person manages a dataset if they are in `owners` **and** in one of the groups the dataset is
> shared with.

| | Sees the dataset's files | Adds, replaces, deletes, reads again | Changes groups, creates, moves, turns off |
|---|---|---|---|
| In `owners` and in a group of the dataset | Yes | Yes | No |
| In `owners`, but in no group of the dataset | No, not even its name | No | No |
| In a group of the dataset, not in `owners` | In answers, as today | No | No |
| Sauron administrator | Yes | Yes | Yes |

- `owners` by itself opens nothing. It can't be chosen as a group of a dataset or document.
- A document that has its own groups is shown only to owners who are in one of those.
- A dataset that is turned off, or has no groups, is left to the administrator.
- The group's name is a setting in Sauron and is empty at first. An update therefore gives nobody new
  rights, even where a group called `owners` already exists for something else.

**The same rule applies to the programming interface.** Until now, anyone who could read a document
could delete it there, and an upload could name any group. Tokens with the `ALL` group keep full
access. Other scripts that upload or delete need a user in `owners`.

## What an owner sees

They type `my documents` to Sauron, or click it as a suggested question, and get a link:

```text
+------------------------------------------------------------------+
| My documents                               Signed in as alice    |
| Dataset: [ Network guides v ]     Can be read by: network, field |
|                                                                  |
|   Drop files here or [ Choose files ]                            |
|                                                                  |
|  Being read                                                      |
|   routing-guide.pdf    Reading page pictures, 12 of 40           |
|   notes.xyz            Failed: this file type isn't supported    |
|                                                                  |
|  Documents (42)                               [ Search names   ] |
|   site-plan.vsdx    Dec 3, alice    Ready   [Read again][Delete] |
|   runbook.docx      Dec 9, raj      Ready   [Read again][Delete] |
+------------------------------------------------------------------+
```

- "Can be read by" is always visible, so nobody shares a file more widely than they meant to.
- If a file with the same name is there already, the page asks whether to replace it or keep both.
  The old one keeps answering until the new one has been read completely.
- Deleting asks first and names the file. It can't be undone.
- Warnings about parts of a file that couldn't be read stay visible with the file.
- Someone who isn't an owner gets a short answer instead of a link: ask an owner or an administrator.

Only the whole message counts (`my documents`, `manage my documents`, `upload documents`). "How do I
upload a document to the controller?" stays a normal question.

## Approaches considered

| Approach | Trade-off | Decision |
|---|---|---|
| **A page from Sauron, opened by a link in the chat** | Shows the real state of each file, handles every file type, needs nothing installed in Open WebUI. It is a page of its own | **Proposed** |
| The same page as a panel inside the chat | Needs a tool call, which the Sauron model doesn't make | Replaced by the link |
| Open WebUI's Knowledge pages, copied to Sauron | Familiar. No reader for Visio, shows files as ready that Sauron hasn't read, and Sauron needs a key to everyone's files | Rejected |
| Attaching files in a chat | Quick for one file, no way to manage them | Rejected |
| A list of manager groups for each dataset | Can make someone owner of one dataset and reader of another. One more thing to set up for each | Replaced by the one `owners` group |

## How it works

- **Link:** made by Sauron itself, never by the model. It works once, for 10 minutes, and only after
  a click on "Continue", so a preview can't use it up. It is removed from the history before that
  goes to a model.
- **Session:** the link opens one for an hour, in that browser, for this page only. The person's groups
  are those Open WebUI sent with the message, so leaving `owners` takes effect within an hour. The
  groups of the dataset are checked again at every action.
- **Address:** the browser-facing address that pictures already use, with one more path to let
  through. The page stays off until that address, its signing secret and the owners group are set.
- **Uploads:** the existing queue, reading process and file types. New: 100 MB per file, as a
  setting. Each upload is kept in the database, so one that a restart breaks off says "Interrupted,
  please upload again" instead of disappearing.
- **Duplicates** are looked for only among documents the person can see.
- **Record:** who added, replaced, read again or deleted which file, and when. Administrators see it
  in the admin site.

## Not included

Creating datasets, changing who can read them, moving documents, folders, and approval of uploads.

## Known limits

- Someone in `owners` manages **every** dataset they can read. Being owner of one and only a reader of
  another isn't possible with one group. If that is needed, a dataset can later name its own owners
  group.
- If a dataset is shared with two groups, owners from either can change it for both.
- Whoever opens a link first gets its session, so it shouldn't be passed on.

## How we'll know it works

- Tests cover each row of the table through the page and the programming interface, also for documents
  with their own groups, datasets that are off, and a person without groups.
- Used, expired and altered links are refused, and so are requests from other sites.
- With two real Open WebUI users in different groups, neither sees or changes the other's dataset.
- An upload, a replacement and a restart in between are tried on a copy of real data.

## Order of work

1. The rule, in one place, and the programming interface.
2. Uploads that survive in the database, and the record.
3. The page, the link and the setup guide.
