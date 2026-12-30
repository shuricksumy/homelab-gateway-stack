# The guide

Everything in one place: how the gateway works, how to set it up from one profile, each part,
the tunnels home, security, and keeping it running.

**Contents**

1. [What is in the box](#1-what-is-in-the-box)
2. [How it works](#2-how-it-works)
3. [Before you start](#3-before-you-start)
4. [The profile: gateway.toml](#4-the-profile-gatewaytoml)
5. [Setup and bootstrap](#5-setup-and-bootstrap)
6. [First steps after bootstrap](#6-first-steps-after-bootstrap)
7. [The parts, one by one](#7-the-parts-one-by-one)
8. [Tunnels home](#8-tunnels-home)
9. [Security](#9-security)
10. [Operations and troubleshooting](#10-operations-and-troubleshooting)
11. [What was tested](#11-what-was-tested)

---

## 1. What is in the box

| Part | Role | Reached at | Profile switch |
| :-- | :-- | :-- | :-- |
| **Traefik** | the front door: HTTPS, certificates, routing, the routes into the tunnels | ports 80, 443 | always |
| **Authentik** + PostgreSQL | the login: codes by email, passkeys, second factor, who may open what | `auth.example.com` (public) | always |
| **trapdoor** ([repo](https://github.com/shuricksumy/trapdoor)) | WireGuard for your devices and the home server | `trapdoor.example.com:8443` (VPN), UDP 51820 | `trapdoor` |
| **Headscale** + **Headplane** + **Tailscale** | the second tunnel, your own tailnet | `headscale.example.com` (public), `/admin` (VPN) | `headscale` |
| **CrowdSec** | bans from Traefik's and Authentik's logs | (no UI) | `crowdsec` |
| **Traefik Manager** | routes in a browser | `traefik.example.com:8443` (VPN) | `traefik_manager` |
| **AdGuard Home** | DNS for VPN clients: split DNS, ad blocking | `adguard.example.com:8443` (VPN) | `adguard` |
| **foyer** ([repo](https://github.com/shuricksumy/foyer)) | start page | `start.example.com:8443` (VPN) | `foyer` |
| **ZeroTier** + ZTNET | optional third path | `ztnet.example.com:8443` (VPN), UDP 9993 | `zerotier` |

```
homelab-gateway-stack/
  stack/                          what you run
    gateway.example.toml          the profile: copy to gateway.toml
    setup.sh, setup.py            generate · check · bootstrap
    templates/                    compose files, scripts, Authentik's login flows (blueprints)
  deploy/                         generated (gitignored): what docker compose runs
  docs/                           this guide, diagrams, screenshots
```

## 2. How it works

<p align="center"><img src="images/overview.svg" width="100%" alt="Overview of the gateway"></p>

### The networks and the fixed addresses

Everything Traefik talks to is on one Docker network, `edge` (`172.28.0.0/24` by default). The
containers that a route, an allow-list or a trusted-proxy setting points at have **fixed
addresses** in the lower half of it; Docker hands out the upper half to everything else, so the
fixed ones are always free.

| Address | Container | Who relies on it |
| :-- | :-- | :-- |
| `.2` | Traefik | the web UIs trust `X-Forwarded-For` only from it |
| `.20` | Traefik Manager | the allow-list of Traefik's API |
| `.30` | trapdoor's VPN container | Traefik's and AdGuard's routes to the WireGuard range and the home LAN |
| `.40` | Tailscale node | the routes to `100.64.0.0/10` |
| `.41` | ZeroTier member | the routes to the ZeroTier range |
| `.53` | AdGuard Home | the DNS server VPN clients get |

| Range | What |
| :-- | :-- |
| `10.66.0.0/24` | trapdoor WireGuard: your devices (`.2`, `.3`, …) and the home server (`.10`) |
| `100.64.0.0/10` | the tailnet: the gateway (`100.64.0.1`) and the home server |
| `192.168.1.0/24` | the home LAN, behind the home server's WireGuard client |

### Routes inside Traefik

Traefik's container runs `routes.sh` every 30 seconds next to Traefik itself (its entrypoint
starts the loop, then Traefik). Traefik has `NET_ADMIN` for exactly this. AdGuard does the same,
because VPN clients ask it directly:

```
10.66.0.0/24    via 172.28.0.30   trapdoor (WireGuard)
192.168.1.0/24  via 172.28.0.30   the home LAN, behind the home client
100.64.0.0/10   via 172.28.0.40   the Tailscale node
```

> An earlier setup ran this script from a scheduler (deck-chores) through container labels.
> Tested with Docker Engine 28, the current deck-chores releases crash on bursts of Docker events,
> and the scheduler needs the Docker socket. A loop inside the container needs neither.

### NAT on the tunnel's end, none on the VPN side

- **Traefik → home:** the tunnel container masquerades Traefik's requests into the tunnel
  (`wg0.up.sh` in trapdoor, `tunnel-nat.sh` in the Tailscale and ZeroTier containers). The home
  server sees `10.66.0.1` or `100.64.0.1` and answers through the tunnel.
- **Your devices → admin pages:** no NAT. A phone at `10.66.0.2` reaches Traefik at
  `172.28.0.2` with its own address, so the VPN allow-list and
  Authentik both see who it really is. trapdoor masquerades VPN clients only toward the
  internet (`gw_priority` makes the default network the way out).

### Entry points

| Entry point | Port | Reachable from | Serves |
| :-- | :-- | :-- | :-- |
| `web` | 80, published | internet | redirect to HTTPS |
| `websecure` | 443, published | internet (and VPN) | the login, Headscale, your public services |
| `internal` | 8443, **not published** | VPN clients only (through the tunnels) | every admin page |
| `tmapi` | 8081, not published | Traefik Manager's address only | Traefik's API |

### One request, step by step

```mermaid
sequenceDiagram
    autonumber
    participant V as Visitor
    participant T as Traefik
    participant C as CrowdSec
    participant A as Authentik
    participant TS as Tailscale node
    participant WG as trapdoor
    participant H as Home server
    V->>T: GET https://photos.example.com
    T->>C: banned? (cached list, refreshed every 60 s)
    C-->>T: no
    T->>A: forward-auth: who is this, may they open photos?
    A-->>T: 302 to the login page (first visit), then 200 with the username
    alt Tailscale health check passes
        T->>TS: http://100.64.0.10:2283
        TS->>H: through the tailnet (masqueraded)
    else Tailscale is down
        T->>WG: http://10.66.0.10:2283
        WG->>H: through WireGuard (masqueraded)
    end
    H-->>V: the page, back the same way
```

## 3. Before you start

**The server.** A cloud VM with a public IPv4 address and 4 GB RAM (Authentik with its database
takes about 700 MB), Debian or Ubuntu, Docker Engine with Compose **2.33 or newer**
(`docker compose version`).

**The cloud firewall:** allow in TCP 22 (SSH, ideally from your address only), TCP 80, TCP 443,
UDP 51820. Later UDP 9993 for ZeroTier. Nothing for the admin pages.

**DNS records**, `A` to the server's address, **only for the public names**:

| Name | Record | Why |
| :-- | :-- | :-- |
| `auth.example.com` | `A 203.0.113.10` | the login |
| `headscale.example.com` | `A 203.0.113.10` | Tailscale clients talk to it |
| one per public service (`homeassistant`, `photos`, …) | `A 203.0.113.10` | your services |
| `trapdoor`, `traefik`, `adguard`, `start`, `ztnet` | **none** | VPN-only: AdGuard answers them for VPN clients |

**A mailbox that can send mail** (SMTP). People sign in with a code sent to them, so without it
nobody but you gets in. Use an app password made for this server only.

**A DNS API token** for certificates (recommended): the VPN-only names are not reachable from
the internet, so Let's Encrypt checks them through DNS. Cloudflare: a token with *Zone · DNS ·
Edit* for the zone. Other providers: their name and variables in Traefik's ACME provider list.
Without a token, `challenge = "http"` gets certificates for the public names only.

## 4. The profile: gateway.toml

`stack/gateway.example.toml` is a complete, commented example. Copy it to `gateway.toml`
(gitignored) and change what you need. Every key:

| Section · key | Default | Meaning |
| :-- | :-- | :-- |
| `[gateway]` `domain` | – | every name is `<host>.<domain>` |
| `public_ip` | – | the server's public IPv4 (WireGuard endpoint) |
| `email` | – | Let's Encrypt account, default sender of the codes |
| `timezone` | `UTC` | |
| `http_port`, `https_port` | `80`, `443` | only for a test on a machine where they are taken |
| `[certificates]` `challenge` | `dns` | `dns`, `http`, or `none` (self-signed, for a local test) |
| `dns_provider`, `dns_env` | `cloudflare`, `{}` | Traefik's provider name and its variables (the token) |
| `staging` | `false` | Let's Encrypt's test CA while you experiment |
| `[parts]` | all on, `zerotier` off | `trapdoor`, `headscale`, `crowdsec`, `traefik_manager`, `adguard`, `foyer`, `zerotier` |
| `[hosts]` | see table in §1 | `login`, `headscale`, `trapdoor`, `traefik`, `adguard`, `start`, `ztnet`: a name under the domain, or a full name |
| `[network]` `edge` | `172.28.0.0/24` | the Docker network (at least a `/26`); change it if it is taken |
| `wireguard`, `wireguard_port` | `10.66.0.0/24`, `51820` | trapdoor's WireGuard range and port |
| `tailscale` | `100.64.0.0/10` | Headscale's range |
| `zerotier` | `10.147.17.0/24` | |
| `home_lan` | `""` | the home LAN, reached through the home server's WireGuard client |
| `[home]` `wireguard` | `.10` of the WireGuard range | the home server's trapdoor address (bootstrap creates it) |
| `tailscale` | `100.64.0.10` | the home server's tailnet address (`headscale nodes list`) |
| `[[users]]` `name`, `display_name`, `email`, `groups`, `password` | | one entry per person, created once. `email` gets the sign-in codes. At least one in `admins`; the first also becomes trapdoor's and AdGuard's admin, and `password` is only for those two (empty = generated) |
| `[[services]]` `name`, `port` | – | one entry per home service: `https://<host>.<domain>` |
| `host` | `name` | |
| `title`, `icon` | | for the start page (an icon name of foyer's `icons/`) |
| `health` | `/` | a path that answers 200 **without a login** |
| `login` | `true` | the login gate in front; `false`: none at all, the app is on its own |
| `open_paths` | `[]` | paths without the gate, for phone apps and webhooks: `/api/` = everything below, `=/manifest.json` = exactly this. Only where the app checks its own tokens |
| `open_rule` | `""` | the same as a [Traefik rule](https://doc.traefik.io/traefik/routing/routers/#rule), for what a path cannot say |
| `groups` | `["admins"]` | who may open it (with `login`) |
| `public` | `true` | `false`: VPN-only, on the internal entry point |
| `tailscale`, `wireguard` | `[home]` | the addresses through each tunnel; two = failover |
| `prefer` | `tailscale` | which tunnel first |
| `address` | | instead of the tunnels: a device on `home_lan` |
| `scheme` | `http` | |
| `[[apps]]` `name`, `redirect_uris` | – | an app that signs in with OpenID Connect (§7); the name is its client ID |
| `title`, `url`, `groups` | name, first redirect's site, `["admins"]` | the tile, and who may use it |
| `user_id` | `hashed_user_id` | the ID the app gets for a person (§7, *Coming from another login*) |
| `[smtp]` `address`, `username`, `password`, `sender` | | the sign-in codes: `submissions://host:465` or `submission://host:587` |
| `[versions]` | pinned | override one image version, e.g. `trapdoor = "0.4"` |

## 5. Setup and bootstrap

```bash
cd stack
sudo ./setup.sh                 # generate ../deploy (sudo: sets the owners the containers need)
sudo ./setup.sh check           # docker compose config; with the stack running, also the login's files
cd ../deploy && docker compose up -d
sudo ../stack/setup.sh bootstrap   # waits for Authentik's first start (a few minutes)
```

`setup.sh` uses the host's Python 3.11+, or runs itself in a small container when the host's
Python is older. It needs Docker: AdGuard's password hash is made with the httpd image.

**What `setup.sh` (generate) writes into `deploy/`:**

| File | Written | Notes |
| :-- | :-- | :-- |
| `secrets.env` | once, then kept | every generated secret and password (mode 600) |
| `.env`, `compose.*.yml`, `dns-provider.env` | every run | `COMPOSE_FILE` lists the enabled parts |
| `traefik/traefik.yml`, `traefik/dynamic/{core,admin,headscale,security,traefik-manager}.yml` | every run | |
| `traefik/dynamic/profile-services.yml` | every run | your `[[services]]` with failover |
| `traefik/dynamic/services.yml` | **once** | yours and Traefik Manager's: never overwritten |
| `authentik/blueprints/*.yaml` | every run | flows, gates, apps: Authentik applies a changed file by itself. People and groups in them are created **once** and are yours afterwards |
| `authentik/secrets/oidc/<app>` | **once** | one client secret per `[[apps]]` entry |
| `data/adguard/conf/AdGuardHome.yaml` | **once** | AdGuard's own afterwards |
| `headscale/`, `headplane/`, `foyer/config.yaml`, `home/` | every run | |

So: edit the profile, run `setup.sh` again, `docker compose up -d`. Changes made in the web UIs
survive.

**What `bootstrap` does** (safe to run again; it skips what exists):

1. Authentik: waits until every blueprint is applied and makes a one-time sign-in link for the first
   admin.
2. trapdoor: creates the admin (the first `admins` user, same password), the WireGuard server
   `wg0` (DNS = AdGuard; clients' allowed IPs = the VPN, the edge network, the home LAN), turns
   on its scripts (NAT into the tunnel, clients' DNS redirected to AdGuard), creates the client
   `home` (config: `deploy/home/wg-gateway.conf`) and one for your first device
   (`deploy/clients/<you>-device.conf`).
3. Headscale: creates the user `gateway`, logs this server's Tailscale node in, writes a 24-hour
   key for the home server to `deploy/home/.env`, and a Headplane API key to
   `deploy/secrets/headplane-api-key.txt`.
4. Prints every address and every login.

<p align="center"><img src="images/setup-flow.svg" width="100%" alt="Profile, setup, compose, bootstrap"></p>

## 6. First steps after bootstrap

1. **Your first device on the VPN.** Bootstrap made a client for it:
   `deploy/clients/<you>-device.conf`. Import that file in the WireGuard app (phone: *Add tunnel →
   Import from file*; or `qrencode -t ansiutf8 < you-device.conf` on the server and scan it).
   Every admin page opens by name from then on; more devices: trapdoor → Clients → *Add client*.
2. **Your sign-in.** Open the one-time link bootstrap printed (it works once, for 30 minutes; a new
   one: `docker compose exec authentik-worker ak create_recovery_key 30 <you>`). In **Settings → MFA
   Devices** add a passkey or an authenticator app, **and** recovery codes. Do it now: admins without
   a second factor are refused at the next sign-in. Everybody else just signs in with their username
   and the code from their mailbox.
3. **The home server.** Copy `deploy/home/` there and follow its `README.md`: WireGuard with
   `wg-gateway.conf`, Tailscale with `compose.tailscale.yml`, and the trusted proxies for your
   apps. Then check `[home] tailscale` against `docker compose exec headscale headscale nodes list`.
4. **Traefik Manager.** Its one-time password is in `docker compose logs traefik-manager`. In its
   setup wizard the Traefik API URL is `http://172.28.0.2:8081` and **skip "Self route"**
   ([authelia-webui's notes](https://github.com/shuricksumy/authelia-webui/blob/main/docs/traefik-manager.md)).
5. **Headplane:** `https://headscale.example.com:8443/admin`, with the key from
   `deploy/secrets/headplane-api-key.txt`.

**Check that it works:**

```bash
docker compose ps                                              # all up, health checks healthy
docker compose exec traefik ip route                           # one route per tunnel range
docker compose exec trapdoor-vpn wg show wg0                   # home and your phone: recent handshakes
docker compose exec traefik wget -qO- -T 5 http://10.66.0.10:8123/manifest.json   # home through WireGuard
docker compose exec traefik wget -qO- -T 5 http://100.64.0.10:8123/manifest.json  # home through Tailscale
```

- Off the VPN: the admin names do not resolve, and `https://203.0.113.10:8443` times out.
- On the VPN: every admin page asks for the login (admins: two factors), then its own.
- Stop Tailscale at home: within 15 s the services still answer, over WireGuard.

## 7. The parts, one by one

### 🌐 Traefik

Static config `deploy/traefik/traefik.yml` (read at start: `docker compose up -d
--force-recreate traefik` after a change); routes in `deploy/traefik/dynamic/` (reloaded by
themselves). **Do not edit generated files by hand** except `services.yml`: change the profile.

### 🔐 Authentik

The login at `auth.example.com`. **Nobody gets a password**, so there is nothing to steal on a public
computer, to guess, or to reuse. Only admins can choose to add one for themselves:

| Who | Signs in with |
| :-- | :-- |
| everyone | username, then a code sent to their mailbox |
| members of `admins` | the same **plus** an authenticator app, a passkey or a recovery code |
| an admin who has set a password | username, then that password instead of the emailed code, **plus** the same second factor |
| anyone with a passkey | the passkey button: one touch, no code (on a public computer: scan the QR code with the phone, never save a passkey there) |
| `akadmin` | the password in `secrets.env`, only from the VPN: the emergency door |

**Everything is a file.** `stack/templates/blueprints/` holds the login flows, commented line by
line; `setup.sh` adds the gates, apps and people from the profile. Some choices worth knowing:

- *An admin without a second factor is refused, not enrolled on the spot.* Otherwise a stolen mailbox
  would be enough to become admin. New admins start with a one-time link.
- *A password is optional, and only for admins.* It saves waiting for the mail, or helps when the mail
  server is down. Add an authenticator app and recovery codes first, then set it in **Settings → User
  details**. On a public computer use the passkey instead: a typed password can be recorded there. For
  everybody else a password changes nothing, they still get the code. The price: whoever types an
  admin's username sees a password field, and so knows it is an admin.
- *Adding a passkey asks for a fresh email code.* A passkey is a complete login; without this, a
  session left open on a public computer could be turned into permanent access.
- *Someone can find out whether a username exists.* Hiding it breaks the first sign-in by email.
- *Sessions last 4 hours*, 30 days with "stay signed in".

**Gates and apps** are two different things, and a service can have both:

| | `[[services]]` with `login` | `[[apps]]` |
| :-- | :-- | :-- |
| What | Traefik asks Authentik before anything reaches the site | the app asks Authentik who you are (OpenID Connect) |
| Good for | apps without a login, and as a wall in front of any app | landing in your own account in the app |
| Who may | `groups` of the service | `groups` of the app |
| Phone apps | need `open_paths` | use the app's own sign-in |

A **public** name you route yourself (Traefik Manager) with the `authentik` middleware is for admins
only, until it gets its own `[[services]]` entry. A VPN-only name (`:8443`) always needs an entry
(`public = false`): without one, Authentik answers *404*.

**People:** *Admin interface → Directory*. The groups are the ones in the profile. The profile only
creates people once; a changed email or group there does nothing later, change it in Authentik.
A second admin takes a few more steps: [Adding another admin](#adding-another-admin).

**Locked out?** On the server: `docker compose exec authentik-worker ak create_recovery_key 30 <name>`
prints a path that signs that person in once: open it as `https://auth.example.com/recovery/...`.

#### Apps with their own sign-in

Every app gets the same values: issuer `https://auth.example.com/application/o/<name>/`, client ID
`<name>`, the secret from `deploy/authentik/secrets/oidc/<name>`. What each one wants on top:

| App | `redirect_uris` | In the app |
| :-- | :-- | :-- |
| **Immich** | `/auth/login`, `/user-settings`, `/api/oauth/mobile-redirect` | *Administration → OAuth*: scope `openid email profile`, *profile signing algorithm* **none**, mobile redirect override = the third address |
| **Nextcloud** (app `oidc_login`) | `/apps/oidc_login/oidc` | `oidc_login_provider_url` = the issuer **without** the last slash; `oidc_login_code_challenge_method` `S256`; map `id` to `preferred_username`. It caches the login server for a day: after a change, `occ config:app:delete oidc_login` for `well-known`, `last_updated_well_known`, `jwks`, `last_updated_jwks` |
| **Home Assistant** ([auth_oidc](https://github.com/christiaangoossens/hass-oidc-auth)) | `/auth/oidc/callback` | discovery address = the issuer + `.well-known/openid-configuration`; roles: admin = `admins`, user = your family group |
| **Traccar** | `/api/session/openid/callback` | `openid.authUrl`, `openid.tokenUrl`, `openid.userInfoUrl` = `https://auth.example.com/application/o/` + `authorize/`, `token/`, `userinfo/`; it finds accounts by email |

Test with one person before you switch off the app's password login, and keep one local admin in
every app.

**The app's server must reach `auth.example.com` itself**, not only your browser. An app on the
gateway should go straight to Traefik: `extra_hosts: ["auth.example.com:172.28.0.2"]`, as the
generated Traefik Manager and ZTNET have it. Out and back in through a CDN fails in a confusing way: the CDN
shows the app a bot check, and the app only says "provider unavailable". If Traefik serves a
certificate that public CAs did not sign (Cloudflare's *origin* certificate, for example), the app also
needs that CA: `NODE_EXTRA_CA_CERTS` for Node.js; `REQUESTS_CA_BUNDLE` for Python, where the file
must hold the public CAs too.

**Email addresses are reported as verified.** Authentik's own default says *unverified*, and careful
apps then refuse to link an existing account. Here it is true: people sign in with a code sent to that
address, and only admins can change it. If you let people change their own address in Authentik, take
the mapping *Custom - Verified email* out again (`apps_blueprint` in `setup.py`).

#### One login for the admin tools

The admin pages are behind Authentik, but most tools then show a login of their own. How to get rid of
the second one:

| Tool | How | Result |
| :-- | :-- | :-- |
| **AdGuard Home** | nothing to do: it has no OpenID Connect, so Traefik signs in to it with a user of its own (`authentik`) after Authentik let you through | opens directly |
| **Traefik Manager** | an `[[apps]]` entry, then its *Settings → Authentication* | opens directly |
| **ZTNET** | an `[[apps]]` entry named `ztnet`, that is all | one click, *Sign in with OAuth* |
| **Headplane** | by hand, needs 0.8 or later (below) | one click |
| **trapdoor** | supports it (`TD_OIDC_*`), not wired up here: [its guide](https://github.com/shuricksumy/trapdoor/blob/main/docs/guide.md) | one click |

```toml
[[apps]]
name   = "traefik-manager"
title  = "Traefik Manager"
groups = ["admins"]
redirect_uris = ["https://traefik.example.com:8443/auth/oidc/callback"]

[[apps]]
name   = "ztnet"
title  = "ZTNET"
groups = ["admins"]
redirect_uris = ["https://ztnet.example.com:8443/api/auth/callback/oauth"]
```

Then `setup.sh`, `docker compose up -d`, and:

- **Traefik Manager:** provider URL = the issuer, client ID `traefik-manager`, the secret from
  `deploy/authentik/secrets/oidc/traefik-manager`, allowed groups `admins`, automatic login on. Its own
  password keeps working.
- **ZTNET:** on a new installation, sign in with Authentik *first*: the first account becomes its
  administrator. An account you already have is linked by email, but only if ZTNET itself has that address
  marked as verified.
- **AdGuard Home:** a deployment made before this existed keeps its login page, because AdGuard owns its
  configuration. To switch, stop AdGuard, add a second entry under `users:` in
  `deploy/data/adguard/conf/AdGuardHome.yaml` with the name `authentik` and a bcrypt hash of
  `ADGUARD_GATE_PASSWORD` from `secrets.env`, start it, and run `setup.sh`. AdGuard's own *Log out* does
  nothing now: sign out of Authentik.
- **Headplane:** the version pinned here signs in with an API key. From 0.8 on, it needs `server.base_url`,
  a Headscale API key of its own (`headscale.api_key_path`) and an `oidc:` section; the redirect is
  `<base_url>/admin/oidc/callback`. The first person to sign in becomes its owner. `setup.sh` writes
  `headplane/config.yaml` on every run, so put the lines into `gen_headscale` in `setup.py`. When the API
  key expires, the sign-in stops: note the date. Upgrade Headscale one minor version at a time.

#### Adding another admin

A second admin account of your own is worth having: if something is wrong with the first, it can repair it.
The order matters: **second factor first, group last.** An admin without a second factor is refused.

1. **You:** *Admin interface → Directory → Users → New User*, type *Internal User*, with username, name
   and email. No password and no group yet. Don't change the username later: some apps find the account by it.
2. **The new person**, in a private window: signs in with the username and the emailed code. In
   **Settings → MFA Devices → Enroll** they add an authenticator app or a passkey, **and** recovery codes
   (*Static tokens*).
3. **You:** *Directory → Groups → admins → Users → Add Existing User*. This opens every admin page, and
   Authentik's own admin interface too: an admin can change every login, yours included.
4. **Test:** sign out, sign in again. It asks for the emailed code, then the second factor.

Added to the group too early? Take the person out, do step 2, add them again.

Give the account an address of its own, not the one Authentik sends from (`[smtp] sender`). Otherwise each
code shows up twice in that mailbox (sent and received), and whoever reads it may also find everybody
else's codes in its *Sent* folder.

Apps with their own list of users don't know the new admin yet:

- **ZTNET:** the first *Sign in with OAuth* creates an ordinary user. As the first admin, set its role to
  *Admin* and add it to your organization, if your networks belong to one. If you closed sign-up
  (`OAUTH_ALLOW_NEW_USERS=false`), create the user by hand with the same email. ZTNET then refuses to link
  it (*"already belongs to an account that uses a password"*) until the address is verified: sign in with
  the password once and verify it in the user settings, or, if you know that the address is right:

  ```bash
  docker compose exec ztnet-postgres psql -U ztnet -d ztnet \
    -c "update \"User\" set \"emailVerified\" = true where email = 'new-admin@example.com'"
  ```
- **Headplane** (0.8 or later, with Authentik): a new person has no rights (with `default_role: member`),
  and *Change role* stays grey until the account is linked. As the owner, in *Users*: add a Headscale user,
  then in the new account's menu *Link Headscale user*, then *Change role → Admin*. One Headscale user
  cannot be linked to two accounts. With the pinned version there is nothing to do: it has only the API key.

#### Open paths and who may enter

Authelia users know one list of rules with `bypass` and `subject`. Here it is two keys of a service:

| Authelia | Here |
| :-- | :-- |
| `policy: bypass` with `resources` | `open_paths`, `open_rule`: Traefik routes without the gate |
| `subject: group:family` | `groups`: checked by Authentik |
| `policy: two_factor` | always on for `admins` |
| `default_policy: deny` | a site without its own entry is for `admins` only |

A rule only works if the route asks the login at all: a service with `login = false`, or a route of your own
without the `authentik` middleware, is open whatever the groups say. Test from outside, without a session:
a closed path redirects to the login, an open one answers by itself (an API: 401).

#### Before you put a site behind the login

**Look for programs that use its public address**: scripts, automations, monitoring, home-screen widgets.
They cannot sign in. They get *403*, many in a row, and CrowdSec bans the address they come from, which
is **your own home**, so every site is suddenly blocked. (It happened to us: an n8n workflow cleaned up
n8n itself through the public name.) Point them at the local address (`http://localhost:5678`), or open just
the path they need. After a move, look at `cscli alerts list` for a day. Banned already? Fix the program
*first*, then remove the ban; many mobile providers change your address, so there may be more than one.

#### Coming from another login (Authelia, Keycloak, …)

Move one site at a time, both logins can run side by side. The trap is that people get **new, empty
accounts**, because apps remember a person by the ID the old login sent:

- **By username or email** (Nextcloud, Traccar): keep those the same, nothing else to do.
- **By ID** (Immich): copy each person's old ID into the attribute `upn` of their user in Authentik,
  and give the app `user_id = "user_upn"`. Authelia keeps the IDs in the table
  `user_opaque_identifier` of its database.
- **By ID and login server** (Home Assistant's auth_oidc stores `sha256("<issuer>.<id>")`): the ID
  alone is not enough. Stop Home Assistant, back up `.storage/auth`, add a second `auth_oidc`
  credential with the new value to each user, start it again.

Back up the app's settings first, check one account, then the rest.

**This stack used Authelia before**, and that version is [still available](authelia.md). To update an existing deployment: add `[smtp]` and the emails to
the profile, remove `access` from `[hosts]`, copy `deploy/`, run `setup.sh`, then
`docker compose up -d --remove-orphans` and `setup.sh bootstrap`. Rules made in the configurator are
not converted: put them in the profile as `groups` and `open_paths`. `deploy/authelia/` stays where it
is until you delete it.

### 🚇 trapdoor

The VPN: one client per device, QR codes, live sessions, traffic history, access rules (which
client may reach which network), scheduled backups. The home server is just another client, with
the home LAN behind it. Deep dive: [trapdoor's guide](https://github.com/shuricksumy/trapdoor/blob/main/docs/guide.md).
Coming from openvpn-ui or WGDashboard: trapdoor's guide has a migration section.

### 🔁 Headscale, Headplane, Tailscale

Your own tailnet. The gateway's node (`100.64.0.1`) is the second tunnel's endpoint; the home
server joins with the key from bootstrap. Tailscale connects the two machines directly when it can,
so this path does not load the gateway's VPN at all. Headplane manages nodes, users and ACLs.

### 🛡️ CrowdSec

Reads Traefik's access log and Authentik's log (Docker sends it over the server's own loopback, so
no Docker socket is needed), bans by scenario (scanners, brute force, CVE
probes), and pulls the community blocklist. Traefik's bouncer plugin enforces bans on every public
router; your VPN ranges and the home LAN are never banned. Useful commands:

```bash
docker compose exec crowdsec cscli decisions list            # who is banned
docker compose exec crowdsec cscli alerts list --since 168h  # what happened this week
docker compose exec crowdsec cscli decisions delete -i <ip>  # unban
```

More layers (a firewall bouncer for every port, Cloudflare in front, static blocklists):
authelia-webui's [hardening.md](https://github.com/shuricksumy/authelia-webui/blob/main/docs/hardening.md),
[firewall-bouncer.md](https://github.com/shuricksumy/authelia-webui/blob/main/docs/firewall-bouncer.md),
[blocking.md](https://github.com/shuricksumy/authelia-webui/blob/main/docs/blocking.md).

### 🗺️ Traefik Manager

Routes, services and middlewares in a browser, with a route map and a backup before every change.
It edits `services.yml` only: the generated files (and the protection of the admin pages) are out
of its reach. Pick the `authentik` middleware for anything that should need a login.

### 🧭 AdGuard Home

DNS for VPN clients. Behind Authentik it opens without a second login (Traefik signs in for you; the
first admin's own login exists too), and has the rewrites of every gateway name to
Traefik's internal address, all generated. trapdoor additionally redirects VPN clients' plain DNS
to it and blocks DNS-over-TLS, so apps cannot go around it.

### 🏁 foyer

The start page at `start.example.com:8443`: your services and every admin page, generated from
the profile. trapdoor opens inside it (it allows being framed by this page only). Options: [foyer's README](https://github.com/shuricksumy/foyer).

### 🕸️ ZeroTier (optional)

`zerotier = true` adds ZTNET (web UI), PostgreSQL and a ZeroTier controller that is also a member
of its own network. In ZTNET, create a network with the range of `[network] zerotier`, then
`docker compose exec zerotier zerotier-cli join <network-id>` and authorize the gateway there.
Use it as a third path or for a second site (`address`/`tailscale`/`wireguard` of a service can
point anywhere Traefik has a route to).

## 8. Tunnels home

Three pieces make a tunnel work; miss one and requests time out while every tunnel looks up:

| | What | Where | Symptom when missing |
| :-- | :-- | :-- | :-- |
| ① | a **route** in Traefik to the tunnel's range | `routes.sh` (`TUNNEL_ROUTES` in `.env`) | Traefik sends the request to the internet |
| ② | **NAT** on the tunnel's end | `wg0.up.sh`, `tunnel-nat.sh` | the home server answers a network it does not know: timeouts |
| ③ | the **app trusts the proxy** | the app's settings at home | *400 Bad Request* |

**Trusted proxies at home** (with NAT, requests come from the gateway's tunnel address):

| Path | Source the app sees | Trust |
| :-- | :-- | :-- |
| WireGuard | `10.66.0.1` | `10.66.0.0/24` |
| Tailscale | `100.64.0.1` | `100.64.0.0/10` |

Home Assistant, `configuration.yaml`:

```yaml
http:
  use_x_forwarded_for: true
  trusted_proxies: [10.66.0.0/24, 100.64.0.0/10]
```

**Failover.** Each service with two tunnel addresses becomes three Traefik services:

```yaml
homeassistant:
  failover: {service: homeassistant-ts, fallback: homeassistant-wg}
homeassistant-ts:
  loadBalancer:
    servers: [{url: "http://100.64.0.10:8123"}]
    healthCheck: {path: /manifest.json, interval: 15s, timeout: 3s}
homeassistant-wg:
  loadBalancer:
    servers: [{url: "http://10.66.0.10:8123"}]
    healthCheck: {path: /manifest.json, interval: 15s, timeout: 3s}
```

Traefik uses the first while its health check passes, switches within one interval when it fails,
and switches back. The health path must answer 200 without a login: `/manifest.json` (Home
Assistant), `/api/server/ping` (Immich), `/status.php` (Nextcloud), `/identity` (Plex).

**Devices on the home LAN** (a router, a NAS): set `home_lan`, then a service with
`address = "192.168.1.1"`. The home server forwards into its LAN (`deploy/home/README.md`).

**Adding a service:** add a `[[services]]` entry, `setup.sh`, `docker compose up -d`, a public DNS
record if it is public, the trusted proxies in the app. Check from the gateway with the
`docker compose exec traefik wget …` lines in §6.

## 9. Security

```mermaid
flowchart LR
    R[Request] --> L1[Cloud firewall<br/>80, 443, VPN ports]
    L1 --> L2[CrowdSec bouncer<br/>banned: 403]
    L2 --> L3{Admin page?}
    L3 -- no --> L6
    L3 -- yes --> L4[Entry point :8443<br/>VPN clients only]
    L4 --> L5[VPN allow-list<br/>source in a VPN range]
    L5 --> L6[Authentik<br/>who + which group]
    L6 --> L7[The app's own login]
```

| Host | From the internet | From the VPN |
| :-- | :-- | :-- |
| `auth.`, `headscale.` | yes | yes |
| your public services | yes (login gate, except `open_paths` and `login = false`) | yes |
| `trapdoor.`, `traefik.`, `adguard.`, `start.`, `ztnet.`, Headplane | **no**: no DNS record, port not published | yes, behind the allow-list, Authentik (admins, two factors), their own login |

- **No Docker socket** in any container.
- **The password page of `akadmin` is closed twice** to everyone outside the VPN: in Traefik and in
  Authentik itself.
- **`open_paths` are holes on purpose.** Open only paths where the app asks for its own token, and try
  one without a token: it has to answer 401.
- **Traefik Manager cannot weaken its own protection**: it edits `services.yml` only.
- **The `adguard-login` middleware is a key.** It signs in to AdGuard for anybody who gets that far, so it
  may only stand after `authentik` on a route.
- **Every web UI trusts `X-Forwarded-For` from Traefik's address only.**
- **Fails open where it is safe** (CrowdSec down: sites stay up), **closed where it matters**
  (Authentik down: every gated page is closed; `open_paths` keep working).
- **Secrets stay out of git:** the profile, `deploy/` and keys are gitignored; `secrets.env` and
  the files in `authentik/secrets/` are mode 600.

## 10. Operations and troubleshooting

**Updates.** Versions are pinned in `setup.py` (`VERSIONS`) and can be overridden in
`[versions]`. Change one, `setup.sh`, `docker compose pull && docker compose up -d`, then the
checks of §6. Authentik: read its release notes, dump the database first (below), and go
through every major release in order; it cannot go back. [renovate-config](https://github.com/shuricksumy/renovate-config) can keep the
pins up to date.

**Backups.** Authentik's database is dumped every night at 03:20 into
`deploy/data/authentik/backups/` (7 days; one now: `docker compose exec authentik-backup sh
/backup-loop.sh once`). Copy to another machine: the profile, `deploy/secrets.env`,
`deploy/authentik/`, `deploy/data/` (Headscale,
Tailscale, trapdoor, AdGuard, Traefik Manager). trapdoor also has scheduled, encrypted backups
(Account page; the passphrase is `TD_BACKUP_PASSPHRASE` in `secrets.env`).

```bash
sudo tar -czf ~/gateway-$(date +%F).tgz -C "$(pwd)/.." stack/gateway.toml deploy \
  --exclude=deploy/data/authentik/postgres --exclude=deploy/data/logs --exclude=deploy/data/crowdsec/data
```

**Disk and memory.** Every container rotates its Docker log (15 MB × 3). Prune old images weekly
(`docker image prune -a -f --filter until=168h`). Add a 1–2 GB swap file on a small VM.

| Symptom | Likely cause | Fix |
| :-- | :-- | :-- |
| a home service: *503 no available server* | both tunnels' health checks fail | the checks of §6 from the gateway; the home side's `wg show`, `tailscale status` |
| a home service times out, the tunnel has a recent handshake | the NAT rule is missing | `docker compose exec trapdoor-vpn iptables -t nat -S` shows `! -s 10.66.0.0/24 -o wg0 -j MASQUERADE`; trapdoor → Server → Scripts state `ok` |
| *400 Bad Request* from the app | it does not trust the tunnel | §8, trusted proxies |
| admin page: name does not resolve | the device does not use AdGuard | the VPN client's DNS is `172.28.0.53`; check *Allowed IPs* include the edge network |
| admin page: *403* on the VPN | NAT between the VPN and the edge network | `docker compose exec trapdoor-vpn ip route`: the default route must use the default network (`gw_priority`, Compose 2.33+) |
| DNS works for Traefik's names but nothing answers | AdGuard has no route back | `docker compose exec adguard ip route` lists the tunnel ranges |
| every site *403* for one visitor | banned | `cscli decisions list -i <ip>`, `cscli decisions delete -i <ip>` |
| every site *403*, and it is your own home | a program at home got many *403*s from a gated site | `cscli alerts inspect <id> -d` shows its user agent; §7, *Before you put a site behind the login* |
| an app: *provider unavailable*, *account not linked* | it cannot reach the login; the address is not verified on its side | §7, *Apps with their own sign-in* |
| no sign-in code arrives | mail settings, spam folder | `docker compose logs authentik-worker \| grep -i mail`; test: `docker compose exec authentik-worker ak test_email <address>` |
| *No (allowed) MFA authenticator configured* | an admin without a second factor | a one-time link (§7, *Locked out?*), then add one |
| a page on `:8443` you routed yourself: *404* | it has no gate | a `[[services]]` entry with `public = false` (§7) |
| every gated page: *502* or *404* for a minute | Authentik is starting | wait; `docker compose ps authentik-server` |
| a changed blueprint does nothing | it has an error | `setup.sh check` names the file; `docker compose logs authentik-worker` |
| certificates do not arrive | DNS token, rate limit | `docker compose logs traefik \| grep -i acme`; `staging = true` while testing |
| Traefik ignores a static change | read at start only | `docker compose up -d --force-recreate traefik` |
| all routes 404, or changes do nothing | one invalid **or unreadable** file in `traefik/dynamic/` stops the whole file provider | `docker compose logs traefik \| grep ERR` |

## 11. What was tested

`setup.sh` was run with the example profile on a local Docker (challenge `none`, ports moved, a test
mailbox) and the stack started with every part except ZeroTier (second run: below). Checked with Authentik:

- every compose file combination passes `docker compose config`; Authentik applies every blueprint;
- all containers start; a second `bootstrap` changes nothing; a second `setup.sh` keeps the secrets
  and does not undo a name or email changed in Authentik;
- a family member signs in with the emailed code; a wrong code is refused; an admin with only an email
  code is refused; the one-time link signs the admin in, and only once;
- the family member reaches the photos, but no admin page and none of Authentik's admin functions;
- the gates: closed pages ask for a login, also with `/api/../` tricks; `open_paths` pass;
- the admin pages: `403` from outside the VPN; on the VPN the login, then the page;
- the password page: `403` outside the VPN, opens on the VPN;
- an OpenID Connect sign-in as the example app `immich` returns the right person and groups; a wrong
  secret is refused;
- CrowdSec reads Authentik's log; the database dump is written and readable.

The admin tools' sign-in, in a second run with every part, ZeroTier's web page included:

- AdGuard Home opens without its own login for an admin, also with an old AdGuard cookie; it stays closed
  outside the VPN, without a sign-in and to the family member; asked directly, it still wants a login;
- `ztnet`, `traefik-manager` and `immich` get the right person, groups and a verified address; the
  family member is refused for the two admin tools;
- ZTNET offers the sign-in even if it starts before Authentik;
- a deployment made before this existed keeps AdGuard's login page after `setup.sh`;
- run as root, Traefik can read every generated file, other users cannot read AdGuard's password.

The optional admin password, in a third run with only Authentik:

- an admin with a password gets the password step and no emailed code, then still needs the second
  factor; a wrong password, an app password and a wrong authenticator code are refused;
- an admin with a password but no second factor is refused; one without a password, or whose password
  was removed, gets the emailed code;
- a family member gets the emailed code, also with a password set;
- the login page never offers the password of `akadmin`.

On a real server, with newer versions than the pinned ones: Traefik Manager, ZTNET, AdGuard Home and
Headplane, each signed in to by a person.

From an earlier run, before Authentik, and not repeated: a real WireGuard client through the published
port (AdGuard answers it, the admin names resolve to Traefik), and a simulated home server answering
over the WireGuard fallback while Tailscale was not running.

Not tested here: real certificates (needs your domain), adding a passkey with a real device, a CrowdSec
ban of a real attacker, ZeroTier end to end, updating a deployment that used Authelia, and a real home
network. Do the checks of §6 on yours.
