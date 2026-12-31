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
- Any sign-in service that speaks OpenID Connect, such as Keycloak, PingFederate, Microsoft Entra ID or Okta, and
  several at the same time. Sauron follows the standard; what differs between services is a setting or a small
  extra part.
- SAML as a backup, for organizations whose sign-in service doesn't speak OpenID Connect.
- Open WebUI hands on each person's own sign-in, so the same mapping applies there.

## Not goals

- User accounts and passwords in Sauron, apart from one emergency account.
- Rights for single people. Rights belong to groups, as everywhere in Sauron.
- Copying all users and groups from the sign-in service (SCIM).
- The chat page and the SharePoint widget. They get their own designs; see "What comes after".

## Approaches

1. **Sauron checks sign-ins itself (proposed).** It works the same in every deployment, and the widget
   needs it anyway. The libraries (PyJWT, cryptography, joserfc, httpx) are already in the image, so
   there is nothing new to scan.
2. A ready-made sign-in proxy in front of Sauron. Less code here, but one more program to run, update
   and scan in each deployment. Sauron would again have to believe headers, and a widget with two
   sign-in services doesn't fit it well.
3. Leave sign-in to Open WebUI. Nothing to build, but no Sauron without Open WebUI.

Within the first approach, one common core is proposed instead of a connector for each service. With connectors, every
new service would be new code to secure, and an organization with an unusual setup would have to wait for one.

## One core, and a few special parts

The core is the same for every service: read its public description, send people there, check what comes back, find
the groups in it, apply the mapping. Everything else is used only where a service needs it:

| What differs | How it is handled | For example |
|---|---|---|
| Where the groups are, and what the field is called | The wizard shows every field that arrived, and the administrator picks one. Sauron looks in the sign-in itself and in the service's user information | `groups`, `memberOf`, `roles` |
| What a group looks like | The mapping always keeps the whole value. Only the display is shortened | A name, a path, a name with its domain (`EXAMPLE\Network`), a directory name (`CN=Network Team,OU=…`), an ID |
| Too many groups to send | Noticed and explained, no access | Microsoft, above 200 |
| A certificate of the organization's own | Uploaded in the wizard, for this service only. Certificate errors can't be ignored here | Sign-in services inside a company network |
| Access tokens that can't be read | Sauron asks the service about them (token introspection) | PingFederate, depending on its settings |
| Instructions for the administrator | Text for Keycloak, PingFederate and Microsoft, and a general one | |

If a service forbids shared secrets, Sauron can later sign with a key of its own (`private_key_jwt`). That isn't
part of this step.

### When one service hides behind another

Microsoft 365 often hands the sign-in itself to a service of the organization, such as PingFederate or AD FS. People are
sent there, use a password or a smart card, and are sent back. Sauron has no part in that: the card stays between the
browser and that service. What matters is **where Sauron is registered**, because that service issues the sign-in:

| Registered with | Good for | Groups |
|---|---|---|
| Microsoft | The SharePoint web part can sign people in silently later | Those in Microsoft, as IDs |
| The service behind it | Independent of Microsoft. Works for every other website and for Open WebUI too | Whatever its administrator adds |

Both are only an address in the wizard, and both can be on together. A person is known by the service and their ID there.
People from two services are never merged because of the same name or mail address.

### SAML, for older infrastructure

SAML 2.0 is the older standard for the same purpose. It only replaces the first part of the core: how a sign-in arrives
and how it is checked. Everything after that is shared: finding the groups, the mapping, sessions, the wizard's other
steps, the audit log.

| | OpenID Connect | SAML |
|---|---|---|
| Control panel and "My documents" | Yes | Yes |
| Chat page and widget (later) | Yes | Yes |
| Open WebUI passes on the person's own sign-in | Yes | **No.** SAML has nothing that could be passed on |

So with SAML, Open WebUI keeps telling Sauron who asks and which groups the person is in, as today, and Sauron can't check
the groups. Open WebUI 0.14.3 can sign people in with SAML at the same service, and take the groups from there. Their
names then have to match those in Sauron, and can't contain commas.

**The other way, without SAML in Sauron,** is a bridge: Keycloak or PingFederate can accept SAML on one side and offer OpenID
Connect on the other. Then everything in the table is a yes, at the price of one more service to run. The documentation
describes it for those who already have one, or who need the groups in Open WebUI checked.

**Library.** Three were compared on 2026-12-31:

| | Last release | Known holes without a fix | Decision |
|---|---|---|---|
| `python3-saml` | October 2023 | CVE-2026-152871, critical | No. Sauron wouldn't use the affected function, but every scan would report it |
| `pysaml2` | September 2026 | CVE-2026-142217, high | No |
| `signxml` | December 2026 | None | **Yes.** It builds on `lxml` and `cryptography`, which Sauron has already |

`signxml` only checks signatures. The rest of the check is Sauron's own code, kept small, with these rules:

- Only what the signature covers is read, and only from the copy that the library returns after checking it. Copying a signed
  part into a forged message, the usual attack on SAML, then has no effect.
- Checked each time: issuer, recipient, audience, time limits, that it answers a request Sauron made, and that it wasn't used
  before. Sign-ins that Sauron didn't ask for are refused.
- Only the certificates from the service's description count, never one that comes with the message. External parts and
  document types in the XML are refused.
- SHA-1 signatures and encrypted sign-ins are refused, with a message that says what to change in the service.

The library is only loaded when a SAML service is set up. It adds two packages to the image, `signxml` and its helper
`tsp-client`, both without compiled parts.

**What is different in the wizard:** no client ID or secret. The administrator gives the address of the service's description
(its metadata) or uploads the file, and hands over the address of Sauron's own. If the description came as a file, Sauron
warns 30 days before its certificate expires, because a new one doesn't arrive by itself.

**What needs care when building it:** the sign-in arrives as a form sent from another site. The browser doesn't send
Sauron's cookie with it, and Sauron's protection against requests from other sites has to let exactly these two addresses
through. A security filter in front may refuse the large form field.

## From a sign-in to rights

> A person gets the Sauron groups that their company groups are mapped to. Nothing else.

| Group in the sign-in service | Groups in Sauron |
|---|---|
| `network` | `network` |
| `field-service` | `network`, `field` |
| `wiki-editors` | (none: no access through this group) |

- **A company group without a mapping gives access to nothing.** That also holds if it has the same
  name as a group in Sauron. Sauron suggests equal names (ignoring case, a leading `/`, a domain in front and the rest
  of a directory name), and an administrator accepts them.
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
- Most services send groups only after their administrator has added them. If none arrive, the wizard says so and shows
  where to turn it on.
- **Keycloak** sends names or paths, **PingFederate** whatever was set up there, often names of a directory. A group
  that is renamed there loses its mapping: people lose access until somebody maps the new name. That is the safe
  direction.
- **Microsoft** sends IDs such as `3f2a…`, not names. The mapping keeps the ID, and the administrator gives it
  a readable name. Above 200 groups Microsoft leaves the groups out completely. Sauron notices, tells the
  person and the administrator why, and gives no access through groups. The wizard recommends to send only
  the groups assigned to Sauron, which avoids this.

## The wizard

Under **Settings → Single sign-on**. Nothing changes for anybody until the last step.

1. **Connect.** The address of the service, the client ID and the secret, and its certificate if it has one of its own.
   With SAML, it is the service's description instead of ID and secret.
   Sauron shows the addresses to enter there, ready to copy, and instructions for Keycloak, PingFederate, Microsoft or
   any other service. "Check the connection" reads the service's public description and names what is wrong in
   plain words.
2. **Try it.** The administrator signs in as themselves. Sauron shows every field that arrived, suggests the one with the
   groups, and the administrator confirms or changes that.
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
- After 60 minutes, the next page that is opened goes past the sign-in service again, with either standard. People who are still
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
- Where passwords aren't allowed at all, it can be switched off. Then only a command on the server brings it back.

## Open WebUI

Open WebUI 0.14.3 can send a person's own access token with each question (authentication type
"OAuth" of the connection). Sauron then checks the token itself and applies the mapping.

- Sauron still needs both: the API key says which program asks, the token says who. The key already has a header of
  its own (`X-API-Key`) in the documented setup, so the token doesn't take its place.
- Sauron checks a readable token itself. If the service issues others, it asks the service about each new one.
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
- Every token is checked: signature with the service's current keys (or the service's own answer about it), issuer,
  audience, expiry. Only asymmetric algorithms are accepted, whatever the token itself names.
- Sauron keeps no tokens of the service. Sessions are stored as keyed hashes, like those of "My documents".
- The secret is kept like the other keys for outside services and never shown again.
- Sign-ins, refused sign-ins, changes of mappings and switching on or off go to the audit log.
- Addresses that people are sent to after a sign-in come from the settings, never from the request.
- "Ignore certificate errors", which exists for model servers, never applies to sign-in services.
- Microsoft requires https for the address of the control panel, others may accept http. The wizard warns
  then, because a sign-in could be intercepted on the way.

## Testing on our own servers

| | How | What is proven once it is built |
|---|---|---|
| The core, mapping, wizard | The real Keycloak of the test environment, with a client of its own | Proven |
| One service behind another | A second realm in Keycloak that the first one hands the sign-in to | Proven for the redirects |
| SAML | The same Keycloak can also act as a SAML service | Proven with Keycloak, with step 5 |
| Forged SAML sign-ins | Known attacks as tests: moved signatures, foreign certificates, repeated and expired sign-ins, comments in names | Part of every build |
| Tokens that Sauron has to ask about | Keycloak can answer such questions too | Proven with Keycloak |
| What Microsoft and PingFederate send | A small stand-in in the tests: IDs, directory names, a single value instead of a list, other field names, more than 200 groups, changed keys, wrong audience | Built to the documentation, **not proven with either** |
| Smart cards | Nothing to test in Sauron, the sign-in service handles them | |
| SharePoint's page around the widget (later) | A local page at another address with Sauron in a frame | Later |

The first installation with another service needs a short test with its administrator. "Try it" in the wizard shows what
arrives before anything is switched on.

## What comes after

1. **Chat page:** Sauron's own page with answers, sources, diagrams and progress, for signed-in people, with
   a limit of questions per person that can be changed in the control panel.
2. **Widget:** the chat page in a frame, for sites that the administrator allows by address. The first sign-in
   opens a small window, because sign-in services usually don't show theirs inside other pages.
3. **SharePoint web part:** the same page without a second sign-in. It can only be tested in Microsoft 365.

What is needed for them is decided here: several services at once, tokens that Sauron checks itself, mappings
by service, and sessions that aren't tied to the control panel.

## Order of work

1. The core: checking sign-ins, finding the groups, the mapping, with the stand-in for the other services.
2. Sessions, emergency account and the sign-in pages.
3. The wizard and the page **Groups**.
4. Open WebUI with the person's own token.
5. SAML as a second way in.

5 is released on its own, so that the others don't wait for it. 1 to 3 are useful by themselves. They are released together with 4, so that a person sees the same documents in
"My documents" and in Open WebUI.
