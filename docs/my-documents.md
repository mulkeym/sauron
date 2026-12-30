# My documents: let people manage files from Open WebUI

People who look after a dataset write **my documents** to Sauron in Open WebUI. Sauron answers with a link to a page where they can upload, replace, delete and download files, and see what Sauron has read. They need no Sauron account and no access to its admin pages.

It works with a standard Open WebUI install.

## Who can do what

Each dataset has two choices of groups on its page in Sauron (**Datasets**, then the dataset):

| | May ask questions about the files | May add, replace and delete files |
|---|---|---|
| In a group under **Who can use it** | Yes | No |
| Also in a group under **Managed by** | Yes | Yes |
| Only in a group under **Managed by** | No | No |

Managing takes both, because the page shows what is in the files. A group can manage one dataset, several, or all of them, so you don't need two groups for every dataset. For example:

| Dataset | Who can use it | Managed by |
|---|---|---|
| Network guides | `engineers`, `field` | `network-owners` |
| Site surveys | `field` | `network-owners` |
| Security guides | `engineers`, `security` | `security-owners` |

Someone in `engineers` and `network-owners` manages Network guides, reads Security guides, and doesn't see Site surveys at all.

A dataset without managing groups is managed by administrators only, on Sauron's own pages. That is how all datasets start.

Groups come from Open WebUI, exactly as they are written there. If Open WebUI gets its groups from your sign-in system, membership follows that system, but only at a person's next sign-in.

## Set it up

You need [Sauron as a model in Open WebUI](openwebui-model.md) first.

1. **Give Sauron an address that people's browsers can reach.** Set `FIGURE_PUBLIC_BASE_URL` to it, and `FIGURE_LINK_SIGNING_SECRET` to a random text of at least 32 characters. They are the same two settings as for [diagram links](inline-diagrams.md#configuration), also under **Settings → Answers & Evidence → Inline diagrams**. Until both are set, the page doesn't exist and answers with "404".
2. **Let the page through your reverse proxy.** Its address is the one above followed by `/my-documents`. Use HTTPS. Pass on only this path and the diagram links, and keep the rest of Sauron closed from outside. With Open WebUI and Sauron on one name, in Caddy:

   ```caddyfile
   chat.example.org {
       @sauron path /sauron/my-documents/* /sauron/api/v1/figure-links/*
       handle @sauron {
           uri strip_prefix /sauron
           reverse_proxy sauron:8080
       }
       handle {
           reverse_proxy open-webui:8080
       }
   }
   ```

   Here `FIGURE_PUBLIC_BASE_URL` is `https://chat.example.org/sauron`. Proxies and security filters, such as nginx, BunkerWeb or ModSecurity, limit the size of one request, but you don't have to raise that. The page sends files over 8 MB in pieces, and smaller pieces if those are refused. Requests of 512 KB must get through. The page only uses GET and POST and sends files as a normal web form, so the usual rules let it through.
3. **Keep the originals.** Set `SOURCE_ORIGINALS_DIR` to a private folder on storage that lasts. Without it, files can't be downloaded or read again.
4. **Choose the managing groups** under **Managed by** on the page of each dataset.
5. **Make it easy to find.** In Open WebUI, **Admin Panel → Settings → Models → sauron**, add `My documents` as a suggested prompt.

The largest file is 100 MB, also if it is sent in pieces. Change it with **Largest upload in My documents** under **Settings → All Settings** (`DOCUMENTS_PAGE_MAX_MB`).

## Use it

Write `my documents` as the whole message. `Manage my documents` and `upload documents` work too. Open the link and select **Continue**.

The link is for the person who asked. It works once, within 10 minutes, and opens the page in that browser for one hour. After that, write `my documents` again. Files that were uploaded are still read when the page is closed. If the connection breaks off while a large file is on its way, the page carries on from there, by itself or with **Try again**.

Drop files on the list, or select **Upload files**. Every file has a status from that moment on:

| Status | Meaning |
|---|---|
| Uploading, 40% | It is on its way to Sauron |
| Waiting to be read | Sauron reads one file at a time |
| Reading page 12 of 60, Looking at picture 3 of 8 | It is being read now |
| Preparing it for search | It has been read and will be ready soon |
| Ready | Answers use it |
| 2 pages missing, Read with gaps | Answers use it, but something in it couldn't be read. Select the file to see what, and what to do |
| Not replaced | The new version couldn't be used. The earlier one still answers |
| Not added | The same file is already in Sauron |
| Couldn't be read | Answers don't use it. Select the file to see why |
| Interrupted | Sauron was restarted before the file was read. Upload it again |

Select a file to see its pages, the pictures that can appear with answers, and who changed it when. **Not known** under Contents means the file was read before Sauron kept this. **Read again** fills it in.

- **Replace** keeps the earlier version in use until the new one has been read completely.
- **Read again** reads the same file once more, for example after an update of Sauron.
- **Delete** takes effect at once, for everyone, and can't be undone.
- A file whose name is there already isn't overwritten: Sauron asks whether to skip it, keep both or replace.

Someone who looks after a dataset sees only the files that they can read. A file with [groups of its own](datasets.md#documents-with-their-own-groups) shows them.

## Good to know

- **Who did what** is under **Settings → Audit Logs**, "Changes to files", also after a file is deleted.
- **Access is checked again at every step.** If you change the managing groups of a dataset, this counts at once for pages that are open. A change of someone's own groups in Open WebUI counts from their next link. The page they have open works for the rest of its hour.
- **Treat a link like a key** until it has been used. Sauron stores no link that could be read back, and leaves links out when it passes a chat's history to a model.
- **Programs** can do the same through the API, with the same rules. See [below](#uploading-with-a-program).
- **Web pages** that Sauron collects itself have no original, so they can't be downloaded or read again here.

## Uploading with a program

`POST /api/v1/ingest/async` with `file` and `dataset_id` adds a file to a dataset, and `DELETE /api/v1/documents/{doc_id}` removes one. Both take a managing group of the dataset as well as a reading one. An upload without a dataset takes the group `ALL`. `GET /api/v1/datasets` lists the datasets a person can read, and says in `can_manage` which ones they manage.

## If something is wrong

| What you see | Likely cause |
|---|---|
| "The page for managing documents isn't set up yet" | The address or the signing secret is missing (step 1) |
| "You don't manage any dataset" | The person is in no managing group, or its name is spelled differently in Open WebUI. Capital letters count |
| "You are in a group that manages documents, but in none that can read them" | Add the person to a group under **Who can use it** |
| The link opens Open WebUI, or a page that isn't found | The proxy doesn't pass `/my-documents` to Sauron (step 2) |
| "This link has been used or is too old" | Each link works once, within 10 minutes. Write `my documents` again |
| **Continue** leads to "This request didn't come from the page itself" | The address in step 1 isn't the one people's browsers use, for example `http` instead of `https` |
| "The server in front of Sauron doesn't let a file of this size through" | The proxy or security filter refuses even requests of 512 KB. Raise its limit (step 2) |
| "A security filter in front of Sauron refused this" | Look in the filter's log for the rule, and make an exception for `/my-documents` |
| No connection to Sauron | Sauron is being restarted or the network is down. The page goes on by itself |
| Sauron answers `my documents` like a question | The message has other words in it, or a system prompt or filter in Open WebUI changes it |
