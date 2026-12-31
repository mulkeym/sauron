# Single sign-on and group mapping

**Status:** proposed 2026-12-31, not approved. Mockup next to this file: `2026-12-31-single-sign-on-mockup.html`.

## Why

Sauron lets Open WebUI say who asks and which groups the person is in. It can't check that itself, so
people can only ask Sauron through Open WebUI. Later, people should also chat with their documents from a
SharePoint page. For that, Sauron has to sign people in and decide what they may see.

Single sign-on also ends two weaknesses of today: the control panel has one shared account, whose
built-in password is public, and new installations start with eleven example groups that belong to nobody.

## Goals

- People sign in to the control panel and to "My documents" with their company account.
- An administrator sets this up with a wizard, without editing files, and can't lock everybody out.
- Groups of the company are mapped to groups of Sauron, in one place.
- Several sign-in services at the same time. Keycloak and Microsoft Entra ID (Microsoft 365) are the
  first two; others that speak OpenID Connect should work too.
- Open WebUI hands on each person's own sign-in, so the same mapping applies there.

## Not goals

- User accounts and passwords in Sauron, apart from one emergency account.
- Rights for single people. Rights belong to groups, as everywhere in Sauron.
- SAML. Copying all users and groups from the sign-in service (SCIM).
- The chat page and the SharePoint widget. They get their own designs; see "What comes after".

## Approaches

1. **Sauron checks sign-ins itself (proposed).** It works the same in every deployment, and the widget
   needs it anyway. The libraries (PyJWT, cryptography, joserfc, httpx) are already in the image, so
   there is nothing new to scan.
2. A ready-made sign-in proxy in front of Sauron. Less code here, but one more program to run, update
   and scan in each deployment. Sauron would again have to believe headers, and a widget with two
   sign-in services doesn't fit it well.
3. Leave sign-in to Open WebUI. Nothing to build, but no Sauron without Open WebUI.

## From a sign-in to rights

> A person gets the Sauron groups that their company groups are mapped to. Nothing else.

| Group in Keycloak or Microsoft | Groups in Sauron |
|---|---|
| `network` | `network` |
| `field-service` | `network`, `field` |
| `wiki-editors` | (none: no access through this group) |

- **A company group without a mapping gives access to nothing.** That also holds if it has the same
  name as a group in Sauron. Sauron suggests equal names (ignoring case and Keycloak's leading `/`),
  and an administrator accepts them.
- One company group can give several Sauron groups, and several can give the same one.
- `ALL` can't be chosen and is never taken from a sign-in.
- A mapping belongs to one sign-in service. `network` in Keycloak and `network` elsewhere are two groups.
- Who may open the control panel is a mapping too: one or more company groups have that right. It
  is independent of what these people may read in chats.
- Who manages a dataset stays as it is: its managing groups, on its page.

### What a sign-in service tells, and what it doesn't

- A sign-in brings the groups of **that person** only. There is no list of all groups. Sauron remembers
  each group it has seen, without remembering whose it was, and shows new ones as waiting. Groups can
  also be typed in beforehand.
- **Keycloak** sends names or paths, and only if its administrator adds groups to the sign-in. If none
  arrive, the wizard says so and shows where to turn it on. A group renamed there loses its mapping: people
  lose access until somebody maps the new name. That is the safe direction.
- **Microsoft** sends IDs such as `3f2a…`, not names. The mapping keeps the ID, and the administrator gives it
  a readable name. Above 200 groups Microsoft leaves the groups out completely. Sauron notices, tells the
  person and the administrator why, and gives no access through groups. The wizard recommends to send only
  the groups assigned to Sauron, which avoids this.

## The wizard

Under **Settings → Single sign-on**. Nothing changes for anybody until the last step.

1. **Connect.** Keycloak, Microsoft or another service; its address, the client ID and the secret.
   Sauron shows the addresses to enter there, ready to copy, and short instructions for that service.
   "Check the connection" fetches its public data and names what is wrong in plain words.
2. **Try it.** The administrator signs in as themselves. Sauron shows the name and the groups that arrived.
3. **Map groups.** The groups that arrived, with suggestions. More can be typed in.
4. **Switch on.** Choose who may open the control panel. It can only be switched on if the person who
   tried it has this right, and if the emergency account has a password of its own.

A service can be switched off or changed later. Changes to its address or client start again at "Try it",
while the version in use keeps working. Its settings can also come from the environment for automated
installations. What is saved in the control panel wins, as for all settings.

## Signing in

- After a sign-in, people come back to the page they wanted: `/admin/signed-in` for the control panel or
  `/my-documents/signed-in`, each at its own address. A proxy that only passes on `/my-documents` needs no
  change, and the control panel can stay inside the network. The wizard shows both addresses to enter in
  the sign-in service.
- The sign-in page of the control panel shows one button for each service, and "Use the emergency account".
- "My documents" shows the same buttons to people without a session. The link from Open WebUI keeps working. It
  carries the groups that Open WebUI names, until Open WebUI is switched over too (see below).
- People whose groups give them nothing are told so, with the names of their groups and whom to ask. They
  aren't sent back to the sign-in in a circle.
- After 60 minutes, the next page that is opened goes past the sign-in service again. People who are still
  signed in there don't notice. This is how changed groups and closed accounts reach Sauron. The
  time can be changed in the control panel.
- Sessions survive a restart of Sauron. Today everybody is signed out.
- The audit log and answer profiles name the person who made a change, instead of `admin`.

## The emergency account

- The local account stays for the case that the sign-in service is down. It has its own page, and
  each use is recorded in the audit log.
- New installations have no built-in password any more. Without `ADMIN_PASSWORD`, Sauron makes one at the
  first start and writes it to its log once.
- Installations that still use the built-in password show a warning on the overview until it is changed.
- After five wrong passwords, the next try has to wait, longer each time. The limit is adjustable.

## Open WebUI

Open WebUI 0.14.3 can send a person's own access token with each question (authentication type
"OAuth" of the connection). Sauron then checks the token itself and applies the mapping.

- Sauron still needs both: the API key says which program asks, the token says who. The key already has a header of
  its own (`X-API-Key`) in the documented setup, so the token doesn't take its place.
- With Microsoft, Open WebUI has to ask for a token made for Sauron. The one it gets by default is meant for
  Microsoft's own services, and nobody else can check it. The wizard gives the line to add there.
- An administrator chooses which programs' tokens are accepted. A token made for another program is refused.
- Before the switch, Sauron shows how many people already come with their own sign-in, and who doesn't.
- As long as this isn't switched on, the group names from Open WebUI count as they do today. The page says so.
- When it is switched on, names without a token are refused. Otherwise, the check could be bypassed.
- People with a password in Open WebUI and no company account can't ask Sauron any more. The page says that
  before switching on.
- Scripts that use Sauron's own signed tokens keep working as today.

## Groups in the control panel

ACL groups move from **Security** to a page of their own, **Settings → Groups**.

- Each Sauron group shows which company groups lead to it, and how many documents and datasets use it.
- "Waiting" lists company groups that have been seen but aren't mapped.
- New installations start without example groups and example people. Existing ones keep theirs. A
  button removes those that nothing uses, after showing which ones.
- Groups that nothing uses can be deleted. Today they can only be turned off.

## Security

- Authorization code flow with PKCE, `state` and `nonce`. The implicit and password flows aren't used.
- Every token is checked: signature with the service's current keys, issuer, audience, expiry. Only
  asymmetric algorithms are accepted, whatever the token itself names.
- Sauron keeps no tokens of the service. Sessions are stored as keyed hashes, like those of "My documents".
- The secret is kept like the other keys for outside services and never shown again.
- Sign-ins, refused sign-ins, changes of mappings and switching on or off go to the audit log.
- Addresses that people are sent to after a sign-in come from the settings, never from the request.
- Microsoft requires https for the address of the control panel. Keycloak also accepts http. The wizard warns
  then, because a sign-in could be intercepted on the way.

## Testing without Microsoft 365

| | How | Status after step 1 |
|---|---|---|
| Keycloak | The real one of the test environment, with a client of its own | Proven |
| Microsoft sign-ins | A small stand-in in the tests that sends what Microsoft documents: IDs instead of names, more than 200 groups, changed keys, wrong audience | Built to the documentation, **not proven with Microsoft** |
| SharePoint's page around the widget (later) | A local page at another address with Sauron in a frame | Not part of step 1 |

The first installation in a real Microsoft 365 needs an hour with an administrator there. The wizard's "Try it"
shows whether the groups arrive before anything is switched on.

## What comes after

1. **Chat page:** Sauron's own page with answers, sources, diagrams and progress, for signed-in people, with
   a limit of questions per person that can be changed in the control panel.
2. **Widget:** the chat page in a frame, for sites that the administrator allows by address. The first sign-in
   opens a small window, because Keycloak and Microsoft don't show theirs inside other pages.
3. **SharePoint web part:** the same page without a second sign-in. It can only be tested in Microsoft 365.

What is needed for them is decided here: several services at once, tokens that Sauron checks itself, mappings
by service, and sessions that aren't tied to the control panel.

## Order of work

1. Checking tokens and the mapping, with the stand-in for Microsoft.
2. Sessions, emergency account and the sign-in pages.
3. The wizard and the page **Groups**.
4. Open WebUI with the person's own token.

1 to 3 are useful by themselves. They are released together with 4, so that a person sees the same documents in
"My documents" and in Open WebUI.
