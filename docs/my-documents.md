# My documents: let people manage files from Open WebUI

People who look after a dataset write **my documents** to Sauron in Open WebUI. Sauron answers with a link to a page where they can upload, replace, delete and download files, and see what Sauron has read. They need no access to the control panel. With [single sign-on](single-sign-on.md), they can also open the page directly and sign in with their company account.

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

A dataset can also be [open to everyone](datasets.md#open-to-everyone). Anybody then gets answers from its files. The page says so, and only the groups under **Managed by** may change them.

A dataset without managing groups is managed by administrators only, on Sauron's own pages. That is how all datasets start.

For people who come with a link from a chat, the groups come from Open WebUI, exactly as they are written there. If Open WebUI gets its groups from your sign-in system, membership follows that system, but only at a person's next sign-in. For people who sign in with their company account, [the mapping in Sauron](single-sign-on.md) counts. It also counts for links once you require the person's own sign-in for questions.

## Set it up

You need [Sauron as a model in Open WebUI](openwebui-model.md) first.

1. **Turn it on.** In Sauron, open **Settings → My documents**, enter the address where people's browsers reach Sauron, and select **Turn on**. Sauron makes the signing secret for the links itself. The page then shows the address of My documents, to copy or open. It is also on the **Datasets** page. Which address to enter depends on what is in front of Sauron: see [below](#the-address).
2. **Check it.** Open the address shown there. You should see "Open this page from Open WebUI", or the buttons to sign in, and the address in the browser should stay the same.
3. **Keep the originals.** Set **Private original-document storage** under **Settings → All Settings** (`SOURCE_ORIGINALS_DIR`) to a private folder on storage that lasts, with Docker Compose for example `/app/data/originals`. Without it, files can't be downloaded or read again.
4. **Choose the managing groups** under **Managed by** on the page of each dataset.
5. **Make it easy to find.** In Open WebUI, **Admin Panel → Settings → Models → sauron**, add `My documents` as a suggested prompt.

The largest file is 100 MB, also if it is sent in pieces. Change it under **Settings → My documents**.

## The address

My documents works with or without a reverse proxy. It only has to be an address that people's browsers can reach, not just Open WebUI. The name of a container, such as `http://sauron:8080`, won't do.

| What is in front of Sauron | Address to enter | My documents is then at |
|---|---|---|
| Nothing | `http://sauron.example.org:8880` | `http://sauron.example.org:8880/my-documents/` |
| A reverse proxy with a name for Sauron | `https://sauron.example.org` | `https://sauron.example.org/my-documents/` |
| A reverse proxy that shares Open WebUI's name | `https://chat.example.org/sauron` | `https://chat.example.org/sauron/my-documents/` |

You can also set the address with `FIGURE_PUBLIC_BASE_URL`, and the secret with `FIGURE_LINK_SIGNING_SECRET` (at least 32 characters). What you save in the control panel wins over them, also after a restart. As long as you save nothing else there, or if you empty the address again, Sauron uses the one from the environment. [Links to diagrams](inline-diagrams.md#configuration) use the same address and secret.

**With nothing in front,** there is nothing else to set up. Two things to know:

- Without HTTPS, others on the same network could intercept links and files. That may be acceptable in a closed network. The control panel reminds you of it.
- People's browsers then reach all of Sauron, including the sign-in to the control panel. Choose a strong password for the emergency account.

If you start Sauron yourself instead of using the image, add `--timeout-keep-alive 330` to the `uvicorn` command. Without it, Sauron closes idle connections after five seconds, and a click at that moment can fail.

**With a name of its own,** pass everything on, or only `/my-documents` and `/api/v1/figure-links` if the control panel should stay inside. If you use the control panel through the proxy, set `FORWARDED_ALLOW_IPS` in Sauron's environment to the proxy's IP address or network, such as `10.0.0.0/24`. Sauron then knows who comes from where, and one person's wrong passwords don't make everybody else wait.

**With a shared name,** pass on only these two paths and keep the rest of Sauron closed from outside. In Caddy:

```caddyfile
chat.example.org {
    @sauron path /sauron/my-documents /sauron/my-documents/* /sauron/api/v1/figure-links/*
    handle @sauron {
        uri strip_prefix /sauron
        reverse_proxy sauron:8080
    }
    handle {
        reverse_proxy open-webui:8080
    }
}
```

Proxies and security filters, such as nginx, BunkerWeb or ModSecurity, limit the size of one request, but you don't have to raise that. The page sends files over 8 MB in pieces, and smaller pieces if those are refused. Requests of 512 KB must get through. The page only uses GET and POST and sends files as a normal web form, so the usual rules let it through.

## Use it

There are two ways in:

- **From Open WebUI**, with a link that Sauron gives you in the chat.
- **From Sauron itself**, with your company account, if [single sign-on](single-sign-on.md) is switched on. Sauron's own address, without anything behind it, lets you choose between **My documents** and **Control panel**. The control panel has **My documents** in its menu and on its sign-in page.

For the first way, write `my documents` as the whole message. `Manage my documents` and `upload documents` work too. Open the link and select **Continue**.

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

- **Who did what** is under **Audit log**, "Changes to files", also after a file is deleted.
- **Access is checked again at every step.** If you change the managing groups of a dataset, this counts at once for pages that are open. A change of someone's own groups in Open WebUI counts from their next link. The page they have open works for the rest of its hour. For people who signed in with their company account, it counts when Sauron [checks them again](single-sign-on.md#how-long-a-sign-in-lasts).
- **Treat a link like a key** until it has been used. Sauron stores no link that could be read back, and leaves links out when it passes a chat's history to a model.
- **Programs** can do the same through the API, with the same rules. See [below](#uploading-with-a-program).
- **Web pages** that Sauron collects itself have no original, so they can't be downloaded or read again here.

## Uploading with a program

`POST /api/v1/ingest/async` with `file` and `dataset_id` adds a file to a dataset, and `DELETE /api/v1/documents/{doc_id}` removes one. Both take a managing group of the dataset as well as a reading one. An upload without a dataset takes the group `ALL`. `GET /api/v1/datasets` lists the datasets a person can read, and says in `can_manage` which ones they manage.

## If something is wrong

| What you see | Likely cause |
|---|---|
| "The page for managing documents isn't set up yet" | Turn it on under **Settings → My documents** (step 1) |
| "You don't manage any dataset" | The person is in no managing group, or its name is spelled differently in Open WebUI. Capital letters count. After a sign-in with a company account: none of their company groups is mapped to a managing group |
| "You are in a group that manages documents, but in none that can read them" | Add the person to a group under **Who can use it** |
| The link opens nothing | People's browsers can't reach the [address](#the-address), for example because it is `localhost` or the name of a container, or because a firewall blocks the port |
| The link opens Open WebUI, or a page that isn't found | The proxy doesn't pass `/my-documents` to Sauron |
| "This link has been used or is too old" | Each link works once, within 10 minutes. Write `my documents` again |
| The sign-in service shows an error about the redirect address | The address of My documents was changed, or never entered there. Enter the one that Sauron shows under **Settings → Single sign-on** |
| **Continue** leads to "Sauron's address isn't right" | The address in the settings isn't the one people's browsers end up at, for example `http` instead of `https`. The message shows both |
| "The server in front of Sauron doesn't let a file of this size through" | The proxy or security filter refuses even requests of 512 KB. Raise its limit |
| "A security filter in front of Sauron refused this" | Look in the filter's log for the rule, and make an exception for `/my-documents` |
| No connection to Sauron | Sauron is being restarted or the network is down. The page goes on by itself |
| Sauron answers `my documents` like a question | The message has other words in it, or a system prompt or filter in Open WebUI changes it |
