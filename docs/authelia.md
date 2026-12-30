# The Authelia variant

Before Authentik, this stack used [Authelia](https://www.authelia.com/) with a
[configurator](https://github.com/shuricksumy/authelia-webui) in the browser. It works well and needs far less memory,
so it is kept, complete, on the branch
[`authelia`](https://github.com/shuricksumy/homelab-gateway-stack/tree/authelia): the same profile, the same script,
its own guide. `main` is the Authentik version.

## Which one

| | Authentik (`main`) | Authelia (branch `authelia`) |
| :-- | :-- | :-- |
| Signing in | a code by email or a passkey; a password only for admins who want one | username and password, then a second factor |
| On a public computer | codes and passkeys cannot be used again | the password can be recorded; the second factor still protects you |
| Mail server | required, the codes are sent with it | optional |
| Memory for the login | about 600 MB, a 4 GB server | under 100 MB, a 2 GB server is enough |
| Rules | in the profile: `groups`, `open_paths` | one list of rules, edited in the browser |
| Users | in Authentik's own admin pages | in the configurator |
| Runs | server, worker, PostgreSQL | Authelia, Redis, the configurator |

**Take Authelia** for a small server, few people, and rules you like to see in one list. **Take Authentik** if you
sign in from computers that are not yours, or do not want the family to have passwords.

## Use it

```bash
git clone -b authelia https://github.com/shuricksumy/homelab-gateway-stack.git
```

Then follow the README and `docs/guide.md` **of that branch**: the profile is slightly different (`access` in `[hosts]`,
a password per person, no `[[apps]]`, no `open_paths`).

| Overview | Access rules |
| :-- | :-- |
| <img src="screenshots/authelia-configurator-overview.png" alt="Authelia configurator: overview"> | <img src="screenshots/authelia-configurator-rules.png" alt="Authelia configurator: access rules"> |

## The same rules in both

Home Assistant: the phone app's paths open, everything else for two groups. In Authelia (`access_control`, first match
wins; Traefik's route needs the `authelia` middleware, otherwise no rule applies):

```yaml
access_control:
  default_policy: deny
  rules:
    - domain: homeassistant.example.com
      resources: ['^/api/.*', '^/auth/token$', '^/manifest\.json$'] # shortened
      policy: bypass
    - domain: homeassistant.example.com
      subject: ['group:admins', 'group:family']
      policy: two_factor
```

In Authentik's version (`gateway.toml`):

```toml
[[services]]
name   = "homeassistant"
port   = 8123
groups = ["admins", "family"]
open_paths = ["/api/", "=/auth/token", "=/manifest.json"]   # shortened
```

The full list of paths is in `stack/gateway.example.toml`.

## Good to know

- The branch is a snapshot: new features go to `main`. **Update the pinned versions yourself**, the login first
  (`[versions]` in the profile).
- Its optional ZeroTier part does not start as it is: an address clashes with the Docker network's own gateway. Copy
  `stack/templates/compose/zerotier.yml` from `main` without the `OAUTH_*` lines and `extra_hosts`.
- Do not run both variants on one server from these templates: they use the same names and addresses.
- Changing from Authelia to Authentik: [the guide, §7](guide.md#coming-from-another-login-authelia-keycloak-).
