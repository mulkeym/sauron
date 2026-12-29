# Sauron documents and diagrams in Open WebUI

**Status:** approved 2026-12-25. Step 1 is built on `feat/openwebui-documents`, following `docs/superpowers/plans/2026-12-25-sauron-model-in-openwebui.md`. It is not merged yet. Steps 2 to 4 are not started.

`2026-12-29-my-documents-design.md` replaces step 3, the documents panel, and refines the manager groups of step 2.

## Why

Users keep asking how they will upload and manage documents. Today the only way is Sauron's admin site, behind one shared admin login, so letting someone upload means giving them everything.

The main use is new engineers asking technical questions about internal SD-WAN deployment documents: Visio diagrams, PDFs and runbooks. They need accurate answers with sources and the relevant diagrams alongside.

Today that is weakened twice. Sauron writes an answer and checks its quotes, then Open WebUI's own model rewrites it and can drop citations, commands or diagrams. And diagrams depended on a patch to Open WebUI that a base install doesn't have; the expiring links that replaced it break when a chat is reopened.

## Goals

- A signed-in Open WebUI user can upload, track and delete documents in the datasets they manage, without a second login.
- It works with the stock Open WebUI image, so the fork can be retired.
- Being able to read a document no longer means being able to delete it.
- Engineers see Sauron's checked answer unchanged, with each diagram beside the text that cites it and sources they can open.
- Diagrams and sources still appear when the chat is reopened later.

## Not in this version

- Creating datasets or changing who can read them. That stays in Sauron's admin site.
- Replacing a file in place. Users upload the new one and delete the old one.
- Saving a file attached to a chat message straight into Sauron.
- Folders, bulk moves, or editing document details.
- Mixing general knowledge into Sauron's answers. The Sauron model answers from documents only.
- Opening the original file from an answer. See section 5.

**It has failed if** someone can add to, delete from, or see file names in a dataset they don't manage, or if it needs changes to Open WebUI's code.

## What users see

**Asking a question:** the engineer picks **Sauron** in the model list and asks.

```text
Each WAN edge connects to both transports [Network-design.pdf, page 12].

  [ image: WAN edge topology, page 12 ]

If a tunnel goes down, traffic fails over [Runbook.docx, page 4].

  [ image: Failover sequence, page 4 ]

2 Sources
```

Selecting a source shows the exact passage it came from.

**Managing documents:** a user types "manage my documents" in chat and this appears in the conversation:

```text
+--------------------------------------------------------------+
| My documents            Dataset: [ Contracts v ]   Open in tab|
|                                                              |
|   Drop files here or [ Choose files ]                        |
|   Readable by: contracts, executives                         |
|                                                              |
|  Uploading                                                   |
|   FY27-award.pdf     Reading text...                         |
|   notes.xyz          Failed: file type not supported         |
|                                                              |
|  Documents (42)                          [ Search names    ] |
|   Base-contract.docx   Added Dec 3 by alice@corp    [Delete] |
|   Mod-004.pdf          Added Dec 9 by raj@corp      [Delete] |
+--------------------------------------------------------------+
```

- "Readable by" is always visible, so nobody shares a file more widely than they meant to.
- Delete asks for confirmation and names the file.
- Someone who manages no datasets sees a message telling them to ask an administrator.

On Open WebUI versions before 0.13.0, or if the panel doesn't appear, chat gives a personal link that opens the same screen in a browser tab.

## Approaches considered

### Managing documents

| Approach | Trade-off | Decision |
|---|---|---|
| Documents page inside the Open WebUI fork | Best fit visually. The fork is 4,647 commits behind, and its Sauron edits hit 14 conflicts across 6 files | Rejected |
| **Screen served by Sauron, shown in chat or by link** | Works with stock Open WebUI. Users' browsers must be able to reach Sauron | **Chosen, 2026-12-25** |
| Sync from Open WebUI's Knowledge pages | Familiar, but files are indexed twice, and sync runs after the fact with no retry | Rejected |
| Attach a file in chat and save it to Sauron | Good for single files, not for managing them. Needs a Python tool because MCP tools never receive attachments | Possible later addition |

### Answering questions

| Approach | Trade-off | Decision |
|---|---|---|
| **Sauron as a model in Open WebUI** | The checked answer is shown unchanged, with native sources and saved diagrams. Documents only | **Recommended**, because engineers mainly use Open WebUI for Sauron documents |
| Sauron returns passages and images; Open WebUI writes the answer | Better for mixed general chat, but the final answer is no longer checked and depends on which model the user picked | Rejected for this use |
| Tool answer plus a separate diagram panel | Works, but diagrams sit apart from the text and the answer is still rewritten | Replaced by the first row |

## How it works

### 1. Who can manage what

Each dataset gets a list of **manager groups**, set in Sauron's admin site. The names match Open WebUI groups, as reader groups already do.

| Action | Who |
|---|---|
| See a dataset in the panel | Its managers |
| Upload | Its managers. The file gets the dataset's default reader groups; the uploader cannot choose others |
| Delete | Managers of the dataset the document is in |
| Create a dataset, set its groups | Sauron admin |
| Manage documents that belong to no dataset | Sauron admin |

- Existing datasets start with no managers, so nothing opens up until an admin acts.
- Uploading to a dataset with no default reader groups is refused with a clear message.
- The admin site can create and deactivate datasets but not edit them, so this adds an edit form.

The same rules apply to the existing REST API, which today lets uploaders assign any group, lets any reader delete, and shows every user's upload status to any connected app. A Sauron token with the `ALL` group keeps full access. **This changes behavior:** `sauron-demo-chat` and any scripts that upload or delete will need their groups set as managers.

### 2. Opening the panel

- `tool_manage_documents` opens the panel. It returns only a short text note, so no credential reaches the model.
- The panel then asks Sauron, through Open WebUI, for a pass. Open WebUI makes that request as the person currently viewing, so someone opening a shared chat gets their own access, not the author's.
- The pass lasts 15 minutes, is held only in page memory and is renewed the same way. A change to someone's groups therefore takes effect within 15 minutes.
- `tool_get_documents_link` returns the fallback link. It works once, within 10 minutes. The page exchanges it only when the user clicks Continue, so link previews can't use it up.

### 3. Panel API

- A small set of routes under `/api/v1/panel/`: list datasets, list documents, upload, upload status, delete.
- These routes accept only the panel's pass. They never accept an admin session, an application key or a cookie, and the pass works nowhere else.
- The `ALL` group is always removed.
- Cross-site access is opened for these routes only, because the chat panel runs in an isolated frame.

### 4. Uploads

- Uploads use the existing ingestion queue and the same file types as the admin upload page.
- New limit: 100 MB per file, adjustable in settings. There is no limit today.
- Each upload is recorded in a new table with who, which dataset, and the outcome. The queue lives only in memory, so today a restart loses jobs silently. After this, they show as "Interrupted, please upload again".
- The duplicate check compares files within the same dataset only. Today it searches everything, which blocks legitimate copies and reveals the names of files the user may not be allowed to see.
- Users see plain error messages. Technical detail goes to the server log.

### 5. Sauron as a model

Open WebUI connects to Sauron's existing `/v1` address as a model connection. It sends the user's email, groups and the kind of request as headers.

- **Answer:** Sauron searches, writes and checks the answer as it does now, then sends it. Text appears once it is checked, not word by word. Added 2026-12-28: the draft is shown while it is written, marked as a draft, in Open WebUI's "Thinking" section. It never becomes part of the answer.
- **Progress:** the first real questions took 40 to 133 seconds, so Sauron shows what it is doing meanwhile: "Reading your question", "Searching your documents", "Writing and checking the answer".
- **Sources:** sent in the form Open WebUI shows natively, numbered to match the text. They carry the document name, page and passage, and **never a web address**. With an address, or a name that starts with `http`, the browser asks Google for the site's icon and includes the full address.
- **Diagrams:** sent inside the answer, each whole and in one piece, directly after the paragraph that cites it. Open WebUI saves them as files in the chat. The choice of diagrams doesn't change (2 by default, 5 at most, 3 MB each).
- **Follow-ups:** Sauron already uses earlier questions. It will also use its own earlier answers, so "explain step 2" works. It does this by first rewriting the follow-up as a complete question, which adds one short model call to follow-ups only. Image links are removed from that history first.
- **Titles, tags and suggestions:** Open WebUI also sends these jobs to the chosen model. Sauron recognizes them from the header and answers directly, without a document search.
- **Group names:** Open WebUI joins them with commas and encodes accented letters. Sauron must decode them; today it doesn't, so those groups never match. A comma inside a name can't be told apart from two groups, so "Field, executives" would count as `executives`. The setup guide will say not to use commas.
- **Safety switch:** sending diagrams this way is a Sauron setting, off by default, because Open WebUI must be set to save them.

**Trade-off:** a saved diagram belongs to the chat. Someone who later loses access to the document keeps the diagrams, text and passages already in their old chats.

**Original files:** the current link points to a page that exists only in the fork, and Sauron has no per-user sign-in to protect a lasting link. In this version the documents panel gets a Download button for managers, using a short-lived link. Engineers who only read see the passage and page number.

The MCP tools stay for the documents panel and for people who use other models. Their diagrams keep today's expiring links.

## Setup for administrators

- Set Sauron's browser-facing address (the setting diagrams already use) and one new signing secret. The documents panel and downloads stay off until both are set. Answers from the Sauron model don't need them.
- Add Sauron as a model connection with authentication set to None, an application key, and the user, group and task headers.
- Give engineers access to the Sauron model. Open WebUI shows new models to administrators only.
- Set `ENABLE_CHAT_RESPONSE_BASE64_IMAGE_URL_CONVERSION=true` in Open WebUI so diagrams are saved, then turn on diagrams in Sauron.
- If Open WebUI uses HTTPS, Sauron must too, or browsers will block the panel.
- Open WebUI needs a permanent `WEBUI_SECRET_KEY`, which the setup guide already requires.
- `openwebui.sh` will install a fixed release, starting with 0.14.3, instead of whatever `main` is that day.

## What has been checked

On 2026-12-25, a throwaway page using the same frame restrictions and security policy as current Open WebUI was tested in Chrome 159. A 40 MB upload, progress updates, listing and deleting all worked. A bad pass was refused, and other sites stayed blocked. A 1600x900 image handed to the panel as data displayed correctly, while a direct web link to the same image was blocked.

The same day, a real, unmodified Open WebUI 0.14.3 was tested with a stand-in for Sauron's model connection:

| Check | Result |
|---|---|
| Diagrams beside the text, 11 KB and 2.9 MB | Shown and saved as chat files |
| Sources | Shown as clickable names; selecting one shows the passage |
| Chat reopened | All diagrams and sources still there |
| Saved diagram fetched without signing in | Refused |
| User and groups | Sent with every request |
| Follow-up question | Includes the earlier answer, with short image links rather than image data |
| Title, tag and suggestion jobs | Sent to the model, and identified by the header |
| Source with a web address | Full address sent to Google for an icon. Without an address, nothing is sent |

The user's first real upload (one PDF, one Visio file) on the rebuilt test servers showed:

| Finding | Cause | Plan |
|---|---|---|
| 5 of the Visio file's 6 main pages have no picture | Drop shadows make each page too slow to draw. Without them: about 2 seconds each, otherwise identical | Leave shadows out |
| The knowledge graph step failed for both files | It sends a made-up key when none is set, and Harbor refuses it | Send no key |
| Answers took 40 to 133 seconds | The model thinks at its highest level by default. In a short test, "low" took about a third of the time | Add a thinking level setting, then compare answers before choosing |

After Sauron's model connection was built, its real endpoint was tested in Open WebUI 0.11.0, the oldest supported version, with made-up documents and answers:

| Check | Result |
|---|---|
| Progress while waiting | Shown for each step |
| Two passages from the same page | Separate sources, each opening its own passage |
| Diagram cited just before a code block | Shown above the code, not inside it |
| Interface and VLAN numbers in brackets | Shown as written, not as sources |
| Outside pictures in an answer or passage | Shown as links. The browser contacted no other site |
| Follow-up question | Searched as a complete question, recorded as typed |
| Chat title | Written without a document search |
| Stop | Ends the answer, and Sauron records it as stopped |

The finished version was then tested in Open WebUI 0.14.3 with real documents and the real model, on 2026-12-26:

| Check | Result |
|---|---|
| Diagram question, "low" thinking | 81 s. The right page's picture appeared beside the text that cites it |
| Follow-up question | 74 s. Correct page and picture, plus one unrelated picture (see below) |
| Sources | Each opened its own passage |
| Stop | Recorded by Sauron, and the model went idle within seconds |
| Chat reopened | All pictures and sources still there |
| Contact with other sites | None |

Two problems with how files are read showed up. Neither is fixed here, and both fixes need the files uploaded again:

- **Visio:** every page's text ends with the same note about connectors. When an answer cites a copy of that note, it brings that page's picture with it, related or not. Most stored shape lines also have no text (81% in the test file), which clutters search and the source pop-ups.
- **PDF:** some PDFs contain no space characters, so words run together.

Three thinking levels were compared on real documents, with one run for each question. That is too few to choose a level:

| Question | Low | Medium | Default |
|---|---|---|---|
| Short lookup | 16 s | 29 s | 25 s |
| Broad question | 89 s | 67 s | 116 s |
| Question about a diagram | 78 s | 83 s | Not measured |

Not checked yet:
- Shared chats: whether other people can see the saved diagrams
- The documents panel in a real Open WebUI install
- Choosing files by hand, or drag and drop
- Edge, Firefox or Safari
- Sauron on a different network from Open WebUI. Browsers may restrict this, and the link is the fallback

## Order of work

1. **Sauron as a model:** first the three fixes above, as their own pull request. Then answers, progress, sources, diagrams, follow-ups and the group-name fix. This serves the main use first.
2. **Permissions:** manager groups, the dataset edit form, and the REST API fixes.
3. **Documents panel:** the panel, the link, downloads and upload tracking. Starts with a check against the 0.14.3 test install.
4. **Retire the fork:** remove the fork-only settings, pin the Open WebUI version, update the setup guide.

Each step is its own pull request.

## How we'll know it works

- Automated tests cover every row of the permissions table for a manager, a reader, an outsider and someone in `ALL`, through both the panel and the REST API.
- Tests confirm that expired, altered, reused and wrong-purpose passes are refused.
- With two real Open WebUI users in different groups, neither can see or change the other's dataset, including through a shared chat.
- 20 to 30 real engineer questions, each with a known answer, source and diagram, are run before and after step 1. Answers, sources and diagrams must be at least as good as before.
- A chat reopened after 24 hours still shows its diagrams and sources.
- No request leaves for another site when an answer is shown.
- Two users in different groups asking the same question each get answers only from documents they can read.
- A restart in the middle of an upload shows "Interrupted" rather than losing the file silently.

## Known limits

- Anyone holding a Sauron application key can claim any user or group, because Sauron trusts that key. This is already true today. Keep the key on the Open WebUI server only.
- A person in two datasets that hold the same file may see it cited twice.

## Left to the builder

Route and table names, panel styling within the look above, the polling interval, and how old upload records are cleaned up.
