# Use Sauron as a model in Open WebUI

People pick **sauron** in the Open WebUI model list and ask questions about your documents. Sauron's checked answer is shown as it was written, with numbered sources and the relevant diagrams beside the text. It works with a standard Open WebUI install, version 0.11.0 or newer. It was built and tested against 0.14.3.

Use this instead of the [MCP tool connection](MCP_OPENAPI_SETUP.md) when people mainly want answers from documents. With the tool connection, Open WebUI's own model rewrites Sauron's answer and can drop sources, commands or diagrams.

## Before you start

- Open WebUI's **server** must be able to reach Sauron. People's browsers don't need to.
- In Sauron, **Trust OpenWebUI user headers** must be on (**Settings → All Settings**). It is on by default.
- Group names in Open WebUI must match the groups on your Sauron documents exactly, including capitals. They can contain accents but not commas. This doesn't apply once you require the [person's own sign-in](single-sign-on.md#chats-in-open-webui): then the mapping in Sauron counts.

## 1. Create a key in Sauron

In **Settings → Security → Programs and their API keys**, add a program such as `openwebui-model`, create a key and copy it. It is shown once.

Anyone who has this key can ask as any user, so keep it on the Open WebUI server. Don't reuse it for other apps.

## 2. Add the connection in Open WebUI

In **Admin Panel → Settings → Connections**, add an OpenAI API connection:

| Field | Value |
|---|---|
| URL | `http://<sauron-address>:8880/v1` |
| Auth | **None** |
| Headers | The text below, with your key |

```json
{
  "X-API-Key": "<application key>",
  "X-Sauron-Username": "{{USER_EMAIL}}",
  "X-Sauron-User-Groups": "{{USER_GROUPS}}",
  "X-Sauron-Task": "{{TASK}}",
  "X-OpenWebUI-Chat-Id": "{{CHAT_ID}}"
}
```

Copy the parts in double braces exactly. Open WebUI fills them in for each question. All five are needed:

| Header | What it does |
|---|---|
| `X-API-Key` | Proves the request comes from your Open WebUI |
| `X-Sauron-Username` | Records who asked |
| `X-Sauron-User-Groups` | Limits answers to documents that person may read |
| `X-Sauron-Task` | Turns on progress, sources, diagrams and follow-up questions. It also stops chat titles from searching your documents |
| `X-OpenWebUI-Chat-Id` | Keeps the questions of one chat together in model server logs |

Leave Auth at **None** for now. **OAuth** hands on each person's own sign-in, which Sauron can check, while it can't check the names in these headers. Choose it after you have set up [single sign-on](single-sign-on.md#chats-in-open-webui) in Sauron. **Bearer** and **Session** don't work.

## 3. Give people access

Open WebUI shows a new model to administrators only. In **Admin Panel → Settings → Models**, open **sauron** and share it with the groups that should use it.

On the same page:

- Leave **Citations** and **Status Updates** on. They show the sources and the progress.
- Turn **File Upload** and **Vision** off. Sauron answers from the documents stored in Sauron. It can't read pictures, and text from an attached file would be mixed into the search. To add a file for everyone, use [My documents](my-documents.md).

## 4. Turn on diagrams

1. On the Open WebUI server, set `ENABLE_CHAT_RESPONSE_BASE64_IMAGE_URL_CONVERSION=true` and restart it.
2. In Sauron, turn on **Send diagrams to Open WebUI** (**Settings → All Settings**, or `OPENWEBUI_INLINE_DIAGRAMS=true`).

Do them in that order. Without the first step, each diagram is stored in the chat as very long text, which makes chats slow.

Open WebUI saves the diagrams with the chat, so they are still there when it is reopened. That also means a person keeps the diagrams already in their chats if they later lose access to the document. If that isn't acceptable, leave this setting off. Sauron then uses [expiring links](inline-diagrams.md) if you have set them up.

## 5. Check it

Sign in as someone who is **not** an administrator, start a new chat with **sauron**, and ask something your documents answer. You should see:

1. Progress, one step after another: "Reading your question", "Searching your documents", "Found 16 passages in 2 documents. Working out the answer", "Writing a draft", "Checking quotes and sources". A broad question also shows how much of your documents it has read. Select the progress line to see every step.
2. A **Thinking** section. Open it to see which documents Sauron is using and the draft as it is written.
3. The checked answer below it, all at once, with numbered sources. Selecting one shows the passage.
4. Any relevant diagram, right after the paragraph it belongs to.

Then ask a follow-up such as "explain step 2". Finally, ask the same question as someone in a different group. They should get nothing from documents they can't read.

## 6. Let people manage files (optional)

People who look after documents can upload, replace and delete them without Sauron's admin pages. They write `my documents` to **sauron** and get a link to their page. See [My documents](my-documents.md).

## Good to know

- **The draft is not the answer.** It is what the model is writing, before Sauron has checked its quotes and sources, so parts of it can be wrong. It is marked as a draft and stays in the **Thinking** section, which is closed unless someone opens it. If a quote doesn't match the documents, Sauron writes the answer again and says so. If one still doesn't match, only that quote is left out: a note marks the place, and the end of the answer says how many there were. A person can keep the section open with **Settings → Interface → Always Expand Details** in Open WebUI. To send no drafts, turn off **Show drafts in Open WebUI** (**Settings → All Settings**, or `OPENWEBUI_SHOW_DRAFT=false`).
- **The answer appears all at once** because Sauron checks it against the sources first. This can take a minute or two with a model that thinks at length. **Settings → Models → Thinking level** can shorten it; see [thinking](thinking.md).
- **Changing the model Sauron uses:** choose it in **Settings → Models** and select **Test the model** before you save. That asks the chosen model a short question the way Sauron does. If the model refuses an optional setting, such as a fixed seed, Sauron leaves it out and carries on. Passages from your documents are sent to whichever model you choose, so check where it runs first.
- **Broad questions**, such as "compare every site", make Sauron read each matching document to the end, in sections. It then answers from the passages where it found something. This takes longer than a question about one fact.
- **Page numbers:** sources from PDFs name the page, such as "page 4", or "pages 4–5" when the passage runs over a page break. Pages are counted from the first page of the file, as a PDF viewer does, so they can differ from the number printed on the page. If a passage's page isn't known for certain, the source gives the passage number instead. For PDFs loaded before this was added, see [adding page numbers](original-downloads.md#adding-page-numbers-to-pdfs-and-visio-drawings-already-loaded).
- **Evidence limitations** at the end of an answer lists anything that could not be read or included. If the model runs out of room for the answer, you get an error, never half an answer. The room is **Settings → Models → Longest answer**.
- **If the model server is briefly busy or restarting**, Sauron waits a few seconds and asks again, up to three times.
- **What was said before in a chat counts.** For each message, Sauron works out three things: what to look up, how the answer should look, and what the person said about their situation. So "explain step 2", "the same table for the switches" and "always answer in German" all work, and a site or version only has to be named once.
  - **Subjects don't mix.** Only what to look up is searched for. A question that names its own subject is searched as typed.
  - **Check how a message was understood** in the **Thinking** section: "Understood as: ...". It appears only if Sauron added something. If it is wrong, say it in other words or name the subject.
  - **Earlier answers are never a source.** They only tell what a message means.
  - **Very long chats:** all of a person's messages count, up to 16,000 characters, and the last four answers. A document's edition is chosen by the version, environment or product named in the last eight messages. For a new subject, a new chat is still the cleanest start.
  - **Messages of more than 1,000 characters**, such as pasted output, are searched as typed together with the earlier questions.
- **Suggested questions** under an answer come from the model, on Open WebUI's request. Sauron adds what it can do in a chat, so they stay with the documents and don't offer to delete, open or export a file. Whoever changes the prompt for them in Open WebUI keeps that part. Open WebUI's administrator can turn suggestions off.
- **Stop** ends the search, the answer being written, and all later steps. A shorter request that is running at that moment, such as reading one section of a document, finishes on the model server and its result is thrown away.
- **Nothing loads from other sites.** Sauron sends sources without web addresses, and turns any outside picture in an answer or passage into a plain link.
- **Other apps** can use the same address without `X-Sauron-Task`. They get the answer and sources as plain Markdown, and can set `"stream": true`.

## If something is wrong

| What you see | Likely cause |
|---|---|
| **sauron** isn't in the list for some people | The model isn't shared with their group (step 3) |
| Every answer fails after a model change | The model refuses something Sauron needs. **Settings → Models → Test the model** shows its reason |
| "Not everything was read, so this answer may be incomplete" | The model failed or was too slow for part of the files named there. Ask again, or ask about one of them alone |
| Error 403 | The key is wrong, revoked, or its application is inactive |
| Error 401 | Auth isn't **None**, or `X-Sauron-Username` is missing |
| "I could not find enough usable evidence in the documents you have access to" for some people | Their group names don't match the documents, or they are in no group |
| "Open WebUI did not fill in the X-Sauron-Task header" | The header value is mistyped, or Open WebUI is older than 0.11.0 |
| No progress and sources as plain text at the end | `X-Sauron-Task` is missing or misspelled |
| Chat titles look like answers from your documents | `X-Sauron-Task` is missing or misspelled |
| Very long text instead of a diagram | `ENABLE_CHAT_RESPONSE_BASE64_IMAGE_URL_CONVERSION` isn't on (step 4) |
