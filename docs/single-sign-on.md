# Single sign-on: people use their company account

People sign in to Sauron's control panel and to [My documents](my-documents.md) with the account they already have. What they may see follows from their groups in the company. Sauron speaks OpenID Connect, so it works with Keycloak, PingFederate, Microsoft Entra ID, Okta and others. Several services can be used at once, each with a button of its own.

Sauron never sees anybody's password or smart card. The service checks those, in its own way.

## What you need

- Somebody who can create a client (also called an application) in the sign-in service.
- An address at which administrators' browsers reach the control panel. It should begin with `https://`, because without encryption others on the same network could take over a session.
- Sauron's server has to reach the service. Browsers have to reach both.

## Set it up

Open **Settings → Single sign-on** in the control panel and select **Set it up**. Nothing changes for anybody until the last step.

1. **Connect.** Sauron shows the return addresses. Enter them in the service exactly as they are. Then enter the address of the service, the client ID and the client secret. **Check the connection** says in plain words what is wrong, if anything is.
2. **Try it.** Sign in once yourself. Sauron shows every field that arrived, and suggests the one with your groups.
3. **Map groups.** For each company group, choose what it gives in Sauron. A group that isn't mapped gives nothing, even if Sauron has one of the same name.
4. **Switch on.** Choose the groups that open the control panel. This only works if you are in one of them, so you can't lock yourself out.

Afterwards, new company groups appear on the same page and under **Settings → Groups** as soon as somebody brings them.

The return addresses look like this:

| For | Address |
|---|---|
| The control panel | `https://sauron.example.org/admin/signed-in` |
| My documents | `https://sauron.example.org/my-documents/signed-in`, or wherever [its address](my-documents.md#the-address) is |
| [Chat widgets](chat-widgets.md) with sign-in | `https://sauron.example.org/widgets/signed-in`, or wherever [their address](chat-widgets.md#the-address) is |

If you change one of these addresses in Sauron later, enter the new one in the service too. Otherwise the service refuses to send people back.

### Keycloak

1. In your realm, create a client of the type OpenID Connect with **Client authentication** on and **Standard flow** only. Under **Valid redirect URIs**, enter the return addresses.
2. Open **Client scopes**, then the scope that ends in `-dedicated`. Choose **Add mapper → By configuration → Group Membership** and enter `groups` as the token claim name.
3. The secret is under **Credentials**. The address of the service ends in `/realms/` and the name of the realm, such as `https://login.example.org/realms/company`.

With **Full group path** on, groups arrive as `/network`, otherwise as `network`. Both work, but choose one: Sauron compares the whole value, letter by letter.

### PingFederate

1. Create an OAuth client with the grant type **Authorization Code**, PKCE, a client secret, and the return addresses as redirect URIs.
2. Add the attribute with the groups, often `memberOf`, to its OpenID Connect policy, and have it sent in the ID token or the user information.
3. The address of the service is PingFederate's base URL.

Groups from a directory arrive as long names, such as `CN=Network,OU=Groups,DC=example,DC=org`. Sauron shows the short one and compares the long one.

### Microsoft Entra ID

1. Create an app registration for Sauron, and enter the return addresses as redirect URIs of the type **Web**.
2. Under **Token configuration**, choose **Add groups claim**, then **Groups assigned to the application**. Under **Enterprise applications**, assign the groups that should use Sauron.
3. The address of the service is `https://login.microsoftonline.com/<directory ID>/v2.0`. Microsoft's government and national clouds have addresses of their own.

Microsoft sends IDs instead of names. Give each group a readable name in the step **Map groups**. If somebody is in more than 200 groups and you don't limit them to the assigned ones, Microsoft leaves all of them out. Sauron says so to the person, and gives them no access.

### Certificates

If your organization issues its own certificates, choose the one of its authority under **Certificate**. It counts only for this service. Certificate errors can't be ignored here, and **Ignore certificate errors** under **Settings → Models** has no effect on it: whoever could pretend to be the sign-in service could be anybody.

## Services that only speak SAML

Sauron itself doesn't speak SAML yet. Put a service between them that speaks both, such as Keycloak: it signs people in with SAML at the old service, and hands them on to Sauron with OpenID Connect. PingFederate and Microsoft speak both by themselves.

## Chats in Open WebUI

Open WebUI tells Sauron who asks and which groups they are in. Sauron can't check that: it has to trust whoever has the key of the connection. Open WebUI can instead hand on each person's own sign-in. Sauron then checks it with the service and uses the groups that you mapped. This works with Open WebUI 0.14.3, if people sign in there with the same service.

Under **Settings → Single sign-on → Open WebUI**:

1. In Open WebUI, open **Admin Panel → Settings → Connections** and the connection to Sauron. Set **Auth** to **OAuth**. Leave the headers as they are: the key for Sauron stays in `X-API-Key`. If Sauron is also there as a tool, do the same with that connection.
2. Let people ask for a few days. Nothing changes for them. Sauron shows who came with their own sign-in, who didn't, and why.
3. Accept Open WebUI when its first sign-in has arrived. Sauron refuses sign-ins that were made for other programs.
4. Select **Require the person's own sign-in**. From then on, questions without one are refused, and group names from Open WebUI don't count.

Before you require it:

- **People who have only a password in Open WebUI** and no company account can't ask Sauron any more. The page lists them.
- **The groups have to arrive with Open WebUI's sign-in too**, in the same field and the same form. With Keycloak, add the same **Group Membership** mapper to Open WebUI's client. If they aren't in its token, Sauron asks the service for them.
- **Microsoft** makes tokens for one program at a time, and Open WebUI gets one for Microsoft's own services, which nobody else can check. In Sauron's app registration, add a scope such as `ask` under **Expose an API**, and set `requestedAccessTokenVersion` to `2` in the manifest. Then start Open WebUI with `MICROSOFT_OAUTH_SCOPE="openid email profile offline_access api://<client ID of Sauron>/ask"`, and have people sign in there again.
- **Downloads of original files through Open WebUI** ([a feature of the earlier, changed Open WebUI](original-downloads.md)) stop working, because Open WebUI names the groups for them.

Programs that use [Sauron's own signed tokens](API_APPLICATIONS.md) go on as before. Anybody who has an API key can have such a token made, for any person and group. So give keys only to programs that you trust, and delete those you don't need.

## How long a sign-in lasts

After 60 minutes, the next page goes past the service again. People who are still signed in there don't notice. Changed groups and closed accounts reach Sauron at the latest then. Change the time under **Sessions and access**.

What you change in Sauron counts at once: another mapping, a service that is switched off, or an emergency account that is turned off.

**Sign out** ends the session in Sauron. It doesn't sign people out of the service, where other programs may depend on it.

## The emergency account

The account with a password stays for the case that no service can be reached. It has a page of its own, `/admin/emergency`, and each use is in the audit log.

- **A new installation has no built-in password.** Set `ADMIN_PASSWORD`, or look in Sauron's log after the first start: Sauron makes one and writes it there once.
- **After five wrong passwords** in a row from one address, the next try has to wait, longer each time. The number is adjustable. Behind a proxy, everybody comes from the proxy's address unless you set `FORWARDED_ALLOW_IPS` to it.
- **It can be switched off** where passwords aren't allowed. Sign in with a company account to do that.

If nobody gets in any more, use a command on the server, and restart Sauron afterwards:

```bash
docker compose exec api python -m src.auth.emergency on        # switch it on, with its password as before
docker compose exec api python -m src.auth.emergency password  # and give it a new password, which is shown once
```

## Set it up with variables

For automated installations, everything can come from the environment instead. What somebody changes in the control panel wins, for each value on its own. Other values follow the variables at each start.

| Variable | Meaning |
|---|---|
| `SSO_ADDRESS`, `SSO_CLIENT_ID`, `SSO_CLIENT_SECRET` | As under **Connect**. The secret is never written to Sauron's database |
| `SSO_NAME` | The name on the button, such as `Keycloak` |
| `SSO_GROUPS_FIELD` | The field with the groups. `groups` if you leave it out |
| `SSO_GROUPS` | What company groups give, as JSON: `{"/network": ["network"], "/field-service": ["field"]}`. Groups that Sauron doesn't have yet are made |
| `SSO_PANEL_GROUPS` | Company groups that open the control panel, as JSON: `["/sauron-admins"]` |
| `SSO_PROGRAMS` | Programs whose sign-ins are accepted with questions, as JSON: `["open-webui"]` |
| `SSO_SCOPES` | What Sauron asks for. `openid profile email` if you leave it out |
| `SSO_CERTIFICATE_FILE` | Path of your organization's certificate inside the container |
| `SSO_ON` | `true` switches it on. Without it, an administrator goes on at **Try it** |
| `CONTROL_PANEL_ADDRESS` | The address of the control panel, without `/admin` |
| `REQUIRE_OWN_SIGN_IN` | `true` requires the person's own sign-in for questions |

A mistake is written to Sauron's log, names the variable, and changes nothing. A service that comes from variables can be switched off in the control panel, but not removed: it would be back at the next start.

## If something is wrong

The page **Single sign-on** shows the last problem of each service.

| What you see | Likely cause |
|---|---|
| The service shows an error about the redirect address | The return address isn't entered there exactly as Sauron shows it, for example `http` instead of `https` |
| "The service can't be reached" | Sauron's server can't get there. It doesn't help if your browser can |
| The certificate isn't trusted | Your organization issues its own. See [Certificates](#certificates) |
| No groups arrive | The service has to be told to send them, for the client of Sauron |
| "You're signed in, but have no access yet" | None of the person's groups is mapped to anything. The page shows their groups, to pass on to you |
| A person lost access after a group was renamed | The new name has to be mapped. It waits under **Settings → Groups** |
| "The sign-in has expired" each time | The clocks of the servers differ by more than a minute |
| Each sign-in ends on "Sign in again" | The browser refuses cookies, or comes back at another address than the one it started from |
| "A security filter" or a page of your proxy appears after the sign-in | The filter refuses the return address, because it holds the service's address as a parameter. Make an exception for `/admin/signed-in`, `/my-documents/signed-in` and `/widgets/signed-in` |

## What has been tried

Every way through a sign-in, and every refusal, is tested against a made-up service that keeps to the standard.

With a real Keycloak, these were tried by hand: the whole setup, signing in to the control panel and to My documents, being refused without a mapped group, taking a group away from somebody who is signed in, using another account, and signing out. The client there had no secret and used PKCE. A client with a secret, and sign-ins that Open WebUI hands on, haven't been tried with a real service yet.

The instructions for PingFederate and Microsoft follow their documentation. They haven't been tried with a real one yet.
