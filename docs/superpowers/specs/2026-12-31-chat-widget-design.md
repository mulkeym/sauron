# Chat widgets

Mockup: `2026-12-31-chat-widget-mockup.html`. Builds on `2026-12-31-single-sign-on-design.md`.

## Why

People should ask Sauron from the websites they already use, such as a SharePoint page, without Open WebUI.
Administrators manage these chats in the control panel, decide which datasets each one searches, and may let people
use one without signing in.

## Goals

- A page **Widgets** in the control panel: add, change, switch off and delete widgets.
- One line of code to paste into a website. The chat itself runs on Sauron.
- An address for widgets that can be set, like the one of "My documents".
- Each widget searches only its own datasets.
- Sign-in with the services under Single sign-on, or no sign-in.
- The same answers as elsewhere: progress, sources, quotes, diagrams and all notices about gaps.

## Not goals

- A SharePoint web part without a second sign-in. It can only be tested in Microsoft 365.
- Uploading files in the widget. "My documents" does that.
- Keeping chats on the server. A chat ends with the browser tab.

## Approaches

**How the chat gets into the page**

1. **A small script that shows a page of Sauron in a frame (chosen).** The website's scripts can't read questions, answers
   or sign-ins, and its styles can't break the chat. SharePoint's Embed web part takes only frames, so the same page
   works there without the script.
2. A script that builds the chat inside the website. It blends in better, but the website can read everything in it, and
   SharePoint doesn't take it.
3. A SharePoint web part only. Nothing for other websites.

**How people without a sign-in get to documents**

1. **The dataset is opened (proposed).** A dataset says itself that it is open to everyone, and all checks stay as
   they are. A widget has to include it as well.
2. The widget overrides the groups of its datasets. One setting less, but a dataset can be public without its page saying so.
3. A second Sauron for public documents. The strongest separation, and still possible with 1. Recommended for
   sensitive deployments with widgets for the whole internet.

## The address

- Setting `widgets_address` (`WIDGETS_ADDRESS`), on the page Widgets. What is saved in the control panel wins over the
  environment. Empty means the public address of Sauron, which "My documents" uses.
- Everything for widgets is under `/widgets` there, pictures included, so a proxy has to pass on only this path.
- "Check" asks Sauron at this address from the administrator's browser. An address with http gets a notice, because
  websites with https can't show it.
- People come back from the sign-in service to `/widgets/signed-in`. This is a third return address to enter at the
  service. Single sign-on shows it with the other two.

## A widget

Name, title, greeting, up to three suggested questions, datasets, who can use it, networks, sites, limits, color,
button, corner, light or dark, on or off. Its address is made from its first name and stays when the name changes, so that pasted code
keeps working. It can't be switched on without a dataset, or without a site. Changes are in the audit log.

**Sites:** sent as `frame-ancestors`, so browsers refuse to show the chat elsewhere. This is not access control: anyone who reaches
the address can open it. Access is decided by sign-in, datasets and networks.

## Who sees what

- **Signed in:** the datasets of the widget, and of these only what the person's groups may see. A widget never adds rights.
- **Not signed in:** the datasets of the widget that are open to everyone. Files with groups of their own stay closed.
- "Open to everyone" is a reserved reader group that every person has, in Open WebUI too. It is never `ALL`, which sees
  everything. It can't be given by a sign-in service, by Open WebUI or by hand.
- Opening a dataset shows how many files that concerns. "My documents" says so before an upload.

Today only the Playground can limit a question, and only to one dataset. The limit becomes a list of datasets and goes through the one place that
decides which documents a question may use (`resolve_query_scope`), for passages, tables, diagrams, lists of files, knowledge graph
and saved answers. Tables of outside databases belong to no dataset and are left out of widgets.

## Sign-in inside a frame

Sign-in services refuse frames, and browsers keep cookies of frames apart. So:

1. "Sign in to ask" opens a small window at Sauron, which goes on to the sign-in service.
2. Back at Sauron, the window gives the chat a code that works once, and only to a page at Sauron's own address.
3. The chat exchanges it for a session of 60 minutes and keeps it in the tab. This session needs no cookie, so it works in every browser.

If the sign-in service cuts the connection between the two windows, the chat opens in the small window instead.

## Limits

All can be changed for each widget: questions per person and hour, questions per day, and questions answered at
the same time. Others wait in line and see their place. How long a question and the line may be is under Advanced.

- Without sign-in, a "person" is a browser tab and its network address. People behind one address share it, so the
  limits for the whole widget are the ones that protect the model.
- Networks are checked with the visitor's address. Behind a proxy, Sauron needs the proxy's word for it, and believes
  only proxies that the administrator lists. The page shows the address Sauron sees for the administrator, so a wrong set-up is noticed.
- New widgets without sign-in start with "Only from these networks". "From anywhere" shows a warning.

## Questions

They appear under Questions with the name of the widget, and the person or "Visitor". They are deleted after the days set there.
Visitors are told so, and asked not to enter personal details.

## Errors

The chat says what happened and what to do: signed out, limit reached (with the time), waiting, Sauron can't be reached, widget switched off.
An answer that can't be completed says so, as everywhere.

## How it is tested

- A page at another address shows the widget in a real browser: button, frame, sign-in window, sites that aren't allowed.
- Rights: for each way a document could show up, a widget with one dataset never shows anything of another.
- The user's own sign-in service, on the test server.
- SharePoint can't be tested here. A page that takes only frames stands in for it. **Not proven with SharePoint.**

## Order of work

1. Datasets as a limit for questions.
2. Widgets with sign-in: address, page in the control panel, chat, script, limits. Useful by itself.
3. Open datasets and widgets without sign-in, with networks.
