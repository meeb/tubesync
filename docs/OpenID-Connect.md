# OpenID Connect

TubeSync can use your OpenID Connect provider for the login, such as Authelia,
Authentik or Pocket ID, instead of the password prompt of the browser.

## Setup

1. Create a confidential client at your provider, with the authorization code flow and
   PKCE (`S256`). The redirect URI is the address of your TubeSync followed by
   `/oidc/callback`, such as `https://tubesync.example.com/oidc/callback`.
2. Limit who can use this client. Everyone who can sign in has full access to TubeSync.
3. Add these variables to your container:

```yml
      - TUBESYNC_OIDC_ISSUER=https://id.example.com
      - TUBESYNC_OIDC_CLIENT_ID=tubesync
      - TUBESYNC_OIDC_CLIENT_SECRET=some-long-secret
```

Your provider shows its `issuer` at `/.well-known/openid-configuration`. Copy it exactly,
including the slash at the end if there is one. It has to start with `https://`.

TubeSync does not start when only some of the three are set, so that it is never open
by accident.

## Keeping a password

Without `HTTP_USER` and `HTTP_PASS` your provider is the only way in.

If you set them as well, browsers still go to your provider, but scripts can use the
password. The browser also asks for it while TubeSync can't reach your provider, so you
are not locked out. Pick a strong one, because it always works.

## Optional settings

| Name | Description | Example |
|------|-------------|---------|
| `TUBESYNC_OIDC_ALLOWED_SUBJECTS` | Only let these accounts in (`sub` claims, comma-separated) | `248289761001,some-other-subject` |
| `TUBESYNC_OIDC_PUBLIC_URL` | Address of your TubeSync, if it is not detected correctly | `https://tubesync.example.com` |
| `TUBESYNC_OIDC_CA_FILE` | CA certificate (PEM), if your provider uses a private CA | `/config/oidc-ca.pem` |

## Good to know

- A login lasts 8 hours.
- "Sign out" only signs you out of TubeSync, not at your provider.
- The accounts for the Django admin are separate.
- With `DJANGO_URL_PREFIX` the prefix is also part of the redirect URI, such as
  `https://example.com/somepath/oidc/callback`.

## If it doesn't work

The container log has the reason, look for `OpenID Connect`.

- **Your provider complains about the redirect URI:** TubeSync probably doesn't know that
  it is behind HTTPS. Set `TUBESYNC_OIDC_PUBLIC_URL`.
- **"The login provider is not available":** the container can't reach your provider, or
  doesn't trust its certificate. For a private CA set `TUBESYNC_OIDC_CA_FILE`.
- **"This account can not access TubeSync":** your account is not in
  `TUBESYNC_OIDC_ALLOWED_SUBJECTS`. The log shows the `sub` that was refused.
