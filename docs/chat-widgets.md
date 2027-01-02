# Chat widgets: ask Sauron from another website

A widget puts a chat button on a website, such as an intranet page. People ask their questions there and get the same answers as elsewhere, with sources, quotes and diagrams. They don't need Open WebUI.

You manage widgets on the page **Widgets** of the control panel. Each one searches only the datasets you choose.

## Your first widget

1. **Enter the address.** On the page **Widgets**, enter the address where your visitors' browsers reach Sauron, and select **Check**. If you leave it empty, widgets use the address of [My documents](my-documents.md#the-address). See [the address](#the-address) for what a proxy has to pass on.
2. **Decide who can use it.** For widgets with sign-in, set up [single sign-on](single-sign-on.md) first, and enter the third return address in your sign-in service. For widgets without sign-in, read [Without sign-in](#without-sign-in) first.
3. **Add the widget.** Select **New widget**, give it a name, choose its datasets, and enter the sites that may show it, one per line, for example `https://www.example.org`. The preview shows the chat as you change it.
4. **Switch it on.** Until then, nobody can use it.
5. **Add it to the site.** Copy the code from the page of the widget.

Changes that you save later show up without pasting the code again. That includes the name, because the address of the widget stays the same.

## The code

**For a website,** paste this line once, before `</body>`:

```html
<script src="https://sauron.example.org/widgets/chat.js" data-widget="handbook" async></script>
```

It adds the button. The chat itself is a page of Sauron in a frame, so the website can't read questions, answers or sign-ins, and its styles can't break the chat.

If the website has a content security policy, add Sauron's address to `script-src`, `connect-src` and `frame-src`. The browser's console names what is missing.

**For SharePoint,** choose **SharePoint** above the code. You get a frame to paste into an **Embed** web part. The chat then stands in the page, without a button. An administrator of the site has to allow Sauron's address for embedded content first, and Sauron needs HTTPS. This follows Microsoft's documentation. It hasn't been tried in a real SharePoint yet.

The same code works on other sites that only take frames.

## The address

It can be the address of My documents or have a name of its own, such as `https://chat.example.org`. Websites with HTTPS can only show widgets from an address with HTTPS.

Everything for widgets is under `/widgets`. A proxy has to pass on that path, and nothing else. In Caddy, with a name for widgets only:

```caddyfile
chat.example.org {
    handle /widgets/* {
        reverse_proxy sauron:8080
    }
}
```

With a name that Sauron shares with Open WebUI, add `/sauron/widgets/*` to the paths [in the guide to My documents](my-documents.md#the-address), and enter `https://chat.example.org/sauron`.

Some proxies and security filters change more than the path. Make these exceptions for `/widgets`:

- **Headers.** Don't add `X-Frame-Options`, `Content-Security-Policy` or `Cross-Origin-Resource-Policy` there. Sauron sends its own, with the sites of each widget. With the ones of the proxy, browsers refuse to show the chat.
- **Waiting.** Answers arrive piece by piece and can take minutes. Sauron sends a sign of life every 15 seconds, so usual time limits are fine, but the proxy must not collect the answer first. Sauron tells nginx so itself.
- **Return address.** After a sign-in, `/widgets/signed-in` comes with the address of the sign-in service as a parameter, which some filters refuse.

Widgets only use GET and POST, and send questions as a normal web form.

You can also set the address with `WIDGETS_ADDRESS`. What you save in the control panel wins.

## Who gets which answers

| The widget is for | It searches |
|---|---|
| **People who sign in** | Its datasets, and of these only what the person's groups may see |
| **Anyone, without signing in** | Those of its datasets that are open to everyone, without files that have groups of their own |

A widget never adds rights. Somebody who has none of the datasets is told so, with their name and groups to pass on to you.

Changes count at the next question: a dataset you close, a mapping you take away, or a widget you switch off.

Tables of outside databases belong to no dataset, so widgets don't use them.

Diagrams follow the answer, each by itself and in a small version, so a slow connection holds up neither the answer nor the next question. The large version is loaded when somebody enlarges one. Both are checked against the same rights as the answer.

Everything else a chat sends is compressed, and browsers keep its files until there is a new version of Sauron. A proxy in front needs no settings for that.

**Sites that may show it** isn't access control. Browsers refuse to show the chat on other sites, but its address is public and anybody who reaches it can open it directly. Sign-in, datasets and networks decide about access.

## Signing in

**Sign in to ask** opens a small window with your sign-in service, because these services refuse to be shown in a frame. Afterwards the chat goes on where it was. A sign-in lasts [as long as one to My documents](single-sign-on.md#how-long-a-sign-in-lasts), 60 minutes at the start, and ends with the browser tab.

If the browser or the service cuts the connection between the two windows, the chat goes on in the small window.

Your service has to allow the return address of widgets. **Settings → Single sign-on** shows it, for example `https://sauron.example.org/widgets/signed-in`. The service must be reachable for the visitors' browsers.

## Without sign-in

Two things have to come together:

1. **The dataset is open.** Tick **Open to everyone** on the page of the [dataset](datasets.md#open-to-everyone). The page shows how many files that concerns.
2. **The widget includes it.** Only open datasets can be chosen for a widget without sign-in.

Open means open: everybody gets answers from these files, in Open WebUI too. Use it only for documents that anybody may read.

### From where

New widgets start with **Only from these networks**. Enter the IP addresses or networks that may use the widget, for example `10.20.0.0/16`.

**From anywhere** lets everyone ask who reaches the address. If that is the whole internet, use it only for documents that you would also publish. For sensitive places, consider a second Sauron that holds nothing but public documents.

### Behind a proxy

Every visitor then seems to come from the proxy. The proxy writes the real address into the header `X-Forwarded-For`, but so could anybody. So name your own proxies under **Settings → All settings → Proxies in front of Sauron** (`TRUSTED_PROXIES`). Sauron believes the header only from them.

- **Check** on the page **Widgets** shows which address Sauron sees for you. Use it from a computer in one of the networks.
- Name only the proxies, not a whole network that visitors come from as well.
- The proxy has to write the header itself, as Caddy does. nginx needs `proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;`. Without it, nginx hands on whatever the visitor wrote.
- With Docker, everybody can seem to come from Docker's own address, such as `172.17.0.1`. Sauron can't tell visitors apart then. Put a proxy in front, outside of that Docker network, or don't limit the widget to networks.
- Don't set `FORWARDED_ALLOW_IPS` to `*`. Anybody could then claim any address, so widgets for certain networks stay closed.

If Sauron can't tell where somebody comes from, a widget for certain networks stays closed for them.

## Limits

Each widget has three, so that it can't keep the model from everybody else:

| Limit | At the start |
|---|---|
| Questions per person and hour | 30 |
| Questions per day in all | 1,000 |
| Answered at the same time | 2 |

Further questions wait in line, and people see their place. When a limit is reached, the chat says when it goes on. Questions that Sauron refuses don't count.

Without sign-in, a "person" is a browser tab and its network address. Somebody who wants to can get around that, so choose the limit for the whole day with the model in mind.

Under **Settings → All settings → Chat widgets** you can change how long a question may be (4,000 letters) and how many people can wait (20).

## What is kept

- **Questions and answers** appear under **Questions** with the name of the widget and the person, or "Visitor". They are deleted after the days set under **Settings → System**, 90 at the start. Visitors are told so, and asked not to enter personal details.
- **The chat** itself is kept in the browser tab and ends with it. Sauron doesn't store it.
- **Backups and the server's own log** can hold the wording of questions too. Sauron doesn't delete these. How long the log is kept depends on your server, for example on the log settings of Docker.
- **Changes** to widgets, and opening or closing a dataset, are in the **Audit log**.

## If something is wrong

| You see | Likely reason |
|---|---|
| No button on the website | The widget is off or deleted, or the website's content security policy stops it. The browser's console says which |
| The button is there, but the browser refuses to show the chat | The site isn't under **Sites that may show it**, exactly as in the browser's address bar, or a proxy adds `X-Frame-Options` |
| **Check** says that something answers, but not this Sauron | The proxy doesn't pass on `/widgets`, or leads somewhere else |
| The service shows an error about the redirect address | The return address of widgets is missing there |
| "This chat opens only from certain networks, and you are outside of them", although the network is listed | Sauron sees another address. See [Behind a proxy](#behind-a-proxy) |
| The chat is missing in SharePoint | The site doesn't allow Sauron's address for embedded content, or the address has no HTTPS |

## What has been tried

Websites, frames, sign-in windows, strict policies, narrow windows, light and dark are tested in a real Chromium with a made-up website and a made-up sign-in service. Firefox, Safari and a real SharePoint haven't been tried yet.
