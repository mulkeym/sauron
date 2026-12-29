# "My documents": managing files from Open WebUI

**Status:** approved 2026-12-29, together with the mockup. Replaces the documents panel in
`2026-12-25-openwebui-document-management-design.md`.

## Why

Documents can only be added in Sauron's admin site, behind one shared admin sign-in. The people who
know the documents work in Open WebUI. A few of them should keep their datasets up to date from there,
and may manage one dataset while only reading another. Everyone else only asks questions.

## Who may do what

Every dataset has two lists of groups, both set by an administrator on its page in Sauron:

| Dataset | Can be read by | Managed by |
|---|---|---|
| Network guides | `network`, `field` | `network-owners` |
| Security guides | `network`, `security` | `security-owners` |
| Archive | `network` | (nobody) |

> A person manages a dataset if they are in one of its managing groups **and** in one of the groups
> that can read it.

Someone in `network` and `network-owners` manages Network guides, only reads Security guides, and
only reads Archive.

| | Sees the dataset's files | Adds, replaces, deletes, reads again | Changes groups, creates, moves, turns off |
|---|---|---|---|
| In a managing and a reading group | Yes | Yes | No |
| In a managing group only | No, not even its name | No | No |
| In a reading group only | In answers, as today | No | No |
| Sauron administrator | Yes | Yes | Yes |

- Both lists hold groups, never single people.
- A second group is needed only where someone other than the administrator manages the dataset. One
  managing group can serve several datasets.
- "Managed by" is empty at first, so an update gives nobody new rights.
- A managing group alone doesn't let anyone read. Its members' "My documents" page says that a group
  that can read is missing, without naming the dataset.
- A document that has its own groups is shown only to managers who are in one of those.
- A dataset that is turned off, or has no reading groups, is left to the administrator.

**The same rule applies to the programming interface.** Until now, anyone who could read a document
could delete it there, and an upload could name any group. Tokens with the `ALL` group keep full
access. Other scripts that upload or delete need a user in both groups.

## Where the groups come from

Sauron takes them from Open WebUI with every message and keeps no memberships of its own. For the
proof of concept an administrator maintains them in Open WebUI. Later a company sign-in (OIDC or
OAuth) can fill them there, and nothing changes in Sauron as long as the names stay the same.

Read in the code of Open WebUI 0.14.3, to check when that switch is made:

- Groups are matched by name. Some sign-in services send IDs instead of names, so they have to be set
  to send names. Names can't contain commas.
- With group management on, a sign-in takes people out of every group that the sign-in service doesn't
  name. The groups must exist there before the switch, or people lose access.
- Memberships change at the next sign-in, not at once.
- **If the sign-in service sends no groups at all for someone, they keep the ones they had.** So everyone
  needs at least one group there, such as `employees`, or the account must be turned off in Open WebUI.

## What a manager of documents sees

They type `my documents` to Sauron, or click it as a suggested question, and get a link to the page.
`2026-12-29-my-documents-mockup.html` shows it, with made-up files, and can be clicked through.

It works like the file managers people know: datasets on the left, files in a list that can be
searched, sorted and selected, details of one file on the right.

- **Upload** with the button, or by dropping files anywhere on the list. Uploads appear in the list
  itself, not in a separate queue.
- **Every file shows its status, during and after the upload:** uploading, waiting, being read (with the
  page), being prepared for search, ready, pages missing, couldn't be read, or interrupted. It says
  "Ready" as soon as answers can use the file, and a problem stays until someone deals with it.
- **The page strip is the one thing of its own.** It has a mark for each page, filled once Sauron has
  read it. In the details it stays, and shows which pages have pictures and which couldn't be read.
- **"Needs attention"** collects files that failed or were read with gaps, each with what to do next.
- **Who gets answers from the files** stands under the dataset's name and in every question before a
  file is deleted, so nobody shares a file more widely than they meant to.
- **A file with the same name:** skip, keep both, or replace. When replaced, the old one keeps answering
  until the new one has been read completely.
- **Deleting** asks first and names the files. It can't be undone.
- **Read again and Download** need the original file. They are only offered for files whose original
  Sauron keeps (setting "Private original-document storage").
- Someone who manages nothing gets a short answer instead of a link: ask an administrator.

**Look:** neutral grays like Open WebUI, light and dark, one blue-green for actions and progress, amber
and red only for problems. Fonts of the system, and no files from other sites. It works with the
keyboard, on a phone, and with reduced motion.

**To be recorded for it:** size, number of pages, and the warnings of each file, which are lost after
reading today. While a PDF is read, Sauron must report each page; for Visio it does already. Files that
are loaded already show "not known" until they are read again.

Only the whole message counts (`my documents`, `manage my documents`, `upload documents`). "How do I
upload a document to the controller?" stays a normal question.

## Approaches considered

| Approach | Trade-off | Decision |
|---|---|---|
| **A page from Sauron, opened by a link in the chat** | Shows the real state of each file, handles every file type, needs nothing installed in Open WebUI. It is a page of its own | **Proposed** |
| The same page as a panel inside the chat | Needs a tool call, which the Sauron model doesn't make | Replaced by the link |
| Open WebUI's Knowledge pages, copied to Sauron | Familiar. No reader for Visio, shows files as ready that Sauron hasn't read, and Sauron needs a key to everyone's files | Rejected |
| Attaching files in a chat | Quick for one file, no way to manage them | Rejected |
| **Managing groups for each dataset** | Manage one, read another. Works with a company sign-in. One more group for each circle of managers | **Chosen by the user, 2026-12-29** |
| One group `owners` for all datasets | Only one group, but its members manage every dataset they can read | Rejected |
| Single people, by email | No new groups, but a list to maintain by hand beside the company sign-in | Rejected by the user |

## How it works

- **Link:** made by Sauron itself, never by the model. It works once, for 10 minutes, and only after
  a click on "Continue", so a preview can't use it up. It is removed from the history before that
  goes to a model.
- **Session:** the link opens one for an hour, in that browser, for this page only. The person's groups
  are those Open WebUI sent with the message, so a change there takes effect within an hour. The two
  lists of the dataset are checked again at every action.
- **Address:** the browser-facing address that pictures already use, with one more path to let
  through. The page stays off until that address and its signing secret are set.
- **Uploads:** the existing queue, reading process and file types. New: 100 MB per file, as a
  setting. Each upload is kept in the database, so one that a restart breaks off says "Interrupted,
  please upload again" instead of disappearing.
- **Duplicates** are looked for only among documents the person can see.
- **Record:** who added, replaced, read again or deleted which file, and when. Administrators see it
  in the admin site.

## Not included

Creating datasets, changing who can read them, moving documents, folders, and approval of uploads.

## Known limits

- Managers change a dataset for everyone who can read it, also for groups they aren't in.
- An administrator can name a managing group whose members can't read the dataset. Sauron doesn't know
  memberships until someone writes, so it can only point this out to that person.
- Whoever opens a link first gets its session, so it shouldn't be passed on.

## How we'll know it works

- Tests cover each row of the table through the page and the programming interface, also for documents
  with their own groups, datasets that are off, and a person without groups.
- Used, expired and altered links are refused, and so are requests from other sites.
- With real Open WebUI users: one manages the first dataset and only reads the second, another the other
  way round. The page offers neither of them the dataset they only read.
- An upload, a replacement and a restart in between are tried on a copy of real data.

## Order of work

1. "Managed by" on the dataset's page, the rule in one place, and the programming interface.
2. Uploads that survive in the database, and the record.
3. The page, the link and the setup guide.
