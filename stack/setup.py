#!/usr/bin/env python3
"""Homelab gateway: turns one profile (gateway.toml) into a ready-to-run deployment.

    ./setup.sh                    generate ../deploy from gateway.toml (safe to run again)
    ./setup.sh bootstrap          after `docker compose up -d`: first users, VPN server, tunnel keys
    ./setup.sh check              validate the generated deployment

Standard library only (Python 3.11+ for tomllib). AdGuard's password hash is made with the httpd
image, so Docker must be available. setup.sh runs this file in a
container when the host's Python is older.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import ipaddress
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tarfile
import time
import tomllib
from pathlib import Path

HERE = Path(__file__).resolve().parent
TEMPLATES = HERE / "templates"

# Pinned versions. A profile may override any of them in [versions].
VERSIONS = {
    "traefik": "v3.7.15",
    "authentik": "2026.11.1",
    "authentik_postgres": "16-alpine",
    "trapdoor": "0.4",
    "headscale": "0.26.1",
    "headplane": "0.6.1",
    "tailscale": "v1.84.0",
    "crowdsec": "v1.8.1",
    "traefik_manager": "1.15.2",
    "adguard": "v0.107.63",
    "nginx": "1.29-alpine",
    "zerotier": "1.14.2",
    "ztnet": "latest",
    "crowdsec_bouncer_plugin": "v1.8.1",
    "realip_plugin": "v1.0.4",
}
FOYER_REPO = "https://github.com/shuricksumy/foyer.git"
FOYER_TARBALL = "https://codeload.github.com/shuricksumy/foyer/tar.gz/refs/heads/main"

# Fixed addresses on the edge network: the n-th host of EDGE_SUBNET.
EDGE_HOSTS = {"traefik": 2, "traefik_manager": 20, "trapdoor": 30, "tailscale": 40, "zerotier": 41, "adguard": 53}

PARTS = ("trapdoor", "headscale", "crowdsec", "traefik_manager", "adguard", "foyer", "zerotier")


class ProfileError(Exception):
    pass


# ── output helpers ───────────────────────────────────────────────────────────────────────────

def say(msg: str) -> None:
    print(f"  {msg}")


def step(msg: str) -> None:
    print(f"\n▸ {msg}")


def write(path: Path, text: str, mode: int = 0o644, once: bool = False) -> bool:
    """Writes a generated file. once=True: only when missing (files the stack edits itself)."""
    if once and path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(mode)
    return True


def run(cmd: list[str], **kw) -> str:
    res = subprocess.run(cmd, capture_output=True, text=True, **kw)
    if res.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd[:4])}...: {res.stderr.strip() or res.stdout.strip()}")
    return res.stdout


def yq(value: str) -> str:
    """A YAML double-quoted string."""
    return json.dumps(value)


# ── the profile ──────────────────────────────────────────────────────────────────────────────

def load_profile(path: Path) -> dict:
    if not path.exists():
        raise ProfileError(f"{path} not found: cp gateway.example.toml gateway.toml, then edit it")
    p = tomllib.loads(path.read_text())
    g = p.setdefault("gateway", {})
    for key in ("domain", "public_ip", "email"):
        if not g.get(key):
            raise ProfileError(f"[gateway] {key} is required")
    if not re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", g["domain"]):
        raise ProfileError(f"[gateway] domain {g['domain']!r} does not look like a domain")
    ipaddress.ip_address(g["public_ip"])
    g.setdefault("timezone", "UTC")
    g.setdefault("http_port", 80)
    g.setdefault("https_port", 443)

    c = p.setdefault("certificates", {})
    c.setdefault("challenge", "dns")
    if c["challenge"] not in ("dns", "http", "none"):
        raise ProfileError("[certificates] challenge must be dns, http or none")
    c.setdefault("dns_provider", "cloudflare")
    c.setdefault("dns_env", {})
    c.setdefault("staging", False)

    h = p.setdefault("hosts", {})
    for key, default in {
        "login": "auth", "trapdoor": "trapdoor", "traefik": "traefik",
        "adguard": "adguard", "start": "start", "headscale": "headscale", "ztnet": "ztnet",
    }.items():
        h[key] = fqdn(h.get(key, default), g["domain"])

    parts = p.setdefault("parts", {})
    for part in PARTS:
        parts.setdefault(part, part != "zerotier")
    unknown = set(parts) - set(PARTS)
    if unknown:
        raise ProfileError(f"[parts] unknown: {', '.join(sorted(unknown))}")

    n = p.setdefault("network", {})
    n.setdefault("edge", "172.28.0.0/24")
    n.setdefault("wireguard", "10.66.0.0/24")
    n.setdefault("wireguard_port", 51820)
    n.setdefault("tailscale", "100.64.0.0/10")
    n.setdefault("zerotier", "10.147.17.0/24")
    n.setdefault("home_lan", "")
    for key in ("edge", "wireguard", "tailscale", "zerotier") + (("home_lan",) if n["home_lan"] else ()):
        ipaddress.ip_network(n[key])
    edge = ipaddress.ip_network(n["edge"])
    if edge.num_addresses < 64:
        raise ProfileError("[network] edge needs at least a /26")
    n["ip"] = {k: str(edge.network_address + v) for k, v in EDGE_HOSTS.items()}
    n["dynamic"] = str(list(edge.subnets())[1])  # upper half: addresses Docker hands out

    home = p.setdefault("home", {})
    home.setdefault("wireguard", str(ipaddress.ip_network(n["wireguard"]).network_address + 10))
    home.setdefault("tailscale", "100.64.0.10")

    v = dict(VERSIONS)
    v.update(p.get("versions", {}))
    p["versions"] = v

    users = p.setdefault("users", [])
    if not users:
        raise ProfileError("add at least one [[users]] entry (yourself, in group admins)")
    for u in users:
        if not re.fullmatch(r"[a-z0-9._-]{2,32}", u.get("name", "")):
            raise ProfileError(f"user name {u.get('name')!r}: 2-32 of a-z 0-9 . _ -")
        u.setdefault("display_name", u["name"])
        if "@" not in u.get("email", ""):
            raise ProfileError(f"user {u['name']}: email is required, the sign-in codes go there")
        u.setdefault("groups", [])
        for grp in u["groups"]:
            group_name(grp, f"user {u['name']}")
    if not any("admins" in u["groups"] for u in users):
        raise ProfileError("at least one user needs the group 'admins'")

    for s in p.setdefault("services", []):
        if not re.fullmatch(r"[a-z0-9-]{2,40}", s.get("name", "")):
            raise ProfileError(f"service name {s.get('name')!r}: 2-40 of a-z 0-9 -")
        if not s.get("port"):
            raise ProfileError(f"service {s['name']}: port is required")
        if s["name"] == "admin" or s["name"].startswith("admin-"):
            raise ProfileError(f"service {s['name']}: names starting with 'admin' are used by the gateway's own pages")
        s["host"] = fqdn(s.get("host", s["name"]), g["domain"])
        s.setdefault("title", s["name"].replace("-", " ").title())
        s.setdefault("scheme", "http")
        s.setdefault("health", "/")
        s.setdefault("address", "")  # a fixed address instead of the tunnels (e.g. a LAN device)
        if s["address"]:  # a device on the home LAN: reached through the route to home_lan
            s.setdefault("tailscale", "")
            s.setdefault("wireguard", "")
            ip = ipaddress.ip_address(s["address"])
            if not n["home_lan"] or ip not in ipaddress.ip_network(n["home_lan"]):
                raise ProfileError(f"service {s['name']}: address {ip} is not in [network] home_lan")
        s.setdefault("tailscale", home["tailscale"] if parts["headscale"] else "")
        s.setdefault("wireguard", home["wireguard"] if parts["trapdoor"] else "")
        s.setdefault("prefer", "tailscale")
        s.setdefault("login", True)
        s.setdefault("public", True)
        s.setdefault("groups", ["admins"])
        for grp in s["groups"]:
            group_name(grp, f"service {s['name']}")
        s.setdefault("open_paths", [])
        s.setdefault("open_rule", "")
        for path in s["open_paths"]:
            if not re.fullmatch(r"=?/[A-Za-z0-9._~/-]*", path) or path == "/":
                raise ProfileError(f"service {s['name']}: open_paths {path!r}: a path like /api/ or =/manifest.json")
        s.setdefault("icon", "")
        if not (s["tailscale"] or s["wireguard"] or s["address"]):
            raise ProfileError(f"service {s['name']}: no tailscale, wireguard or address")

    for a in p.setdefault("apps", []):
        if not re.fullmatch(r"[a-z0-9-]{2,40}", a.get("name", "")):
            raise ProfileError(f"app name {a.get('name')!r}: 2-40 of a-z 0-9 -")
        if not a.get("redirect_uris"):
            raise ProfileError(f"app {a['name']}: redirect_uris is required (the app's documentation has them)")
        a.setdefault("title", a["name"].replace("-", " ").title())
        a.setdefault("url", "/".join(a["redirect_uris"][0].split("/")[:3]) + "/")
        a.setdefault("groups", ["admins"])
        for grp in a["groups"]:
            group_name(grp, f"app {a['name']}")
        a.setdefault("user_id", "hashed_user_id")
        if a["user_id"] not in ("hashed_user_id", "user_username", "user_email", "user_upn"):
            raise ProfileError(f"app {a['name']}: user_id must be hashed_user_id, user_username, user_email or user_upn")
    for kind in ("services", "apps"):
        names = [x["name"] for x in p[kind]]
        if len(names) != len(set(names)):
            raise ProfileError(f"[[{kind}]] two entries have the same name")

    m = p.setdefault("smtp", {})
    for key in ("address", "username", "password"):
        m.setdefault(key, "")
    m.setdefault("sender", f"Gateway <{g['email']}>")
    url = re.fullmatch(r"(submissions|submission|smtp)://([^/:]+)(?::(\d+))?/?", m["address"]) if m["address"] else None
    if m["address"] and not url:
        raise ProfileError("[smtp] address: submissions://host:465 (TLS) or submission://host:587 (STARTTLS)")
    m["scheme"], m["host"], port = url.groups() if url else ("smtp", "localhost", "25")
    m["port"] = port or {"submissions": "465", "submission": "587", "smtp": "25"}[m["scheme"]]
    return p


def group_name(name: str, where: str) -> None:
    if not re.fullmatch(r"[a-z0-9_-]{2,40}", name):
        raise ProfileError(f"{where}: group {name!r}: 2-40 of a-z 0-9 _ -")


def fqdn(name: str, domain: str) -> str:
    return name if "." in name else f"{name}.{domain}"


# ── secrets ──────────────────────────────────────────────────────────────────────────────────

def load_env(path: Path) -> dict:
    env = {}
    if path.exists():
        for line in path.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip("'")
    return env


def secrets_for(p: dict, out: Path) -> dict:
    """Generated once, kept in deploy/secrets.env; the profile's password wins."""
    path = out / "secrets.env"
    s = load_env(path)
    gen = {
        "AUTHENTIK_SECRET_KEY": lambda: secrets.token_urlsafe(60),
        "AUTHENTIK_POSTGRES_PASSWORD": lambda: secrets.token_urlsafe(32),
        "AUTHENTIK_ADMIN_PASSWORD": lambda: secrets.token_urlsafe(24),
        "TD_AGENT_TOKEN": lambda: secrets.token_hex(32),
        "TD_WEB_API_TOKEN": lambda: secrets.token_hex(32),
        "TD_BACKUP_PASSPHRASE": lambda: secrets.token_urlsafe(24),
        "CROWDSEC_BOUNCER_KEY": lambda: secrets.token_hex(32),
        "HEADPLANE_COOKIE_SECRET": lambda: secrets.token_hex(16),  # exactly 32 characters
        "ZTNET_POSTGRES_PASSWORD": lambda: secrets.token_hex(24),
        "ZTNET_NEXTAUTH_SECRET": lambda: secrets.token_urlsafe(32),
        "ADGUARD_GATE_PASSWORD": lambda: secrets.token_urlsafe(32),  # Traefik signs in to AdGuard with it
    }
    for key, make in gen.items():
        s.setdefault(key, make())
    # The first admin's own login for trapdoor and AdGuard Home. Authentik's people have no passwords.
    admin = next(u for u in p["users"] if "admins" in u["groups"])
    key = f"PASSWORD_{admin['name'].upper().replace('-', '_').replace('.', '_')}"
    if admin.get("password"):
        s[key] = admin["password"]
    s.setdefault(key, secrets.token_urlsafe(12))
    admin["password"] = s[key]
    s.setdefault("TS_AUTHKEY", "")
    body = "# Generated by setup.sh, kept between runs. Keep this file private (mode 600).\n"
    body += "".join(f"{k}={v}\n" for k, v in s.items())
    write(path, body, 0o600)
    return s


def bcrypt_hash(out: Path, user: dict) -> str:
    """bcrypt for AdGuard Home's login, cached."""
    cache = out / "secrets" / "hashes.json"
    data = json.loads(cache.read_text()) if cache.exists() else {}
    fp = hashlib.sha256(f"{user['name']}:{user['password']}".encode()).hexdigest()
    if data.get(f"bcrypt:{user['name']}", {}).get("fp") != fp:
        line = run(["docker", "run", "--rm", "httpd:2.4-alpine", "htpasswd", "-nbB", user["name"], user["password"]])
        data[f"bcrypt:{user['name']}"] = {"fp": fp, "hash": line.strip().split(":", 1)[1]}
        write(cache, json.dumps(data, indent=1), 0o600)
    return data[f"bcrypt:{user['name']}"]["hash"]


def oidc_secret(out: Path, name: str) -> str:
    """The client secret of an app in [[apps]], made once."""
    path = out / "authentik" / "secrets" / "oidc" / name
    write(path, secrets.token_hex(32), 0o600, once=True)
    return path.read_text().strip()


# ── generators ───────────────────────────────────────────────────────────────────────────────

def tls_of(p: dict) -> str:
    return "{certResolver: le}" if p["certificates"]["challenge"] != "none" else "{}"


def vpn_cidrs(p: dict) -> list[str]:
    n, parts = p["network"], p["parts"]
    out = []
    if parts["trapdoor"]:
        out.append(n["wireguard"])
    if parts["headscale"]:
        out.append(n["tailscale"])
    if parts["zerotier"]:
        out.append(n["zerotier"])
    return out


def admin_hosts(p: dict) -> list[tuple[str, str, str]]:
    """(key, host, title) of every VPN-only admin page that is enabled."""
    h, parts = p["hosts"], p["parts"]
    out = []
    if parts["trapdoor"]:
        out.append(("trapdoor", h["trapdoor"], "VPN (trapdoor)"))
    if parts["traefik_manager"]:
        out.append(("traefik", h["traefik"], "Routes (Traefik Manager)"))
    if parts["adguard"]:
        out.append(("adguard", h["adguard"], "DNS (AdGuard Home)"))
    if parts["foyer"]:
        out.append(("start", h["start"], "Start page"))
    if parts["zerotier"]:
        out.append(("ztnet", h["ztnet"], "ZeroTier (ZTNET)"))
    return out


def env_quote(value: str) -> str:
    """A literal value in .env: single quotes keep Compose from expanding $."""
    if "'" in value or "\n" in value:
        raise ProfileError("[smtp] username and sender cannot contain a single quote")
    return f"'{value}'"


def gen_env(p: dict, s: dict, out: Path) -> None:
    g, n, h, v, parts = p["gateway"], p["network"], p["hosts"], p["versions"], p["parts"]
    files = ["compose.core.yml"] + [f"compose.{part.replace('_', '-')}.yml" for part in PARTS if parts[part]]
    routes = []
    if parts["trapdoor"]:
        routes.append(f"{n['wireguard']}={n['ip']['trapdoor']}")
        if n["home_lan"]:
            routes.append(f"{n['home_lan']}={n['ip']['trapdoor']}")
    if parts["headscale"]:
        routes.append(f"{n['tailscale']}={n['ip']['tailscale']}")
    if parts["zerotier"]:
        routes.append(f"{n['zerotier']}={n['ip']['zerotier']}")
    m = p["smtp"]
    env = {
        "COMPOSE_FILE": ":".join(files),
        "DOMAIN": g["domain"], "TZ": g["timezone"],
        "HTTP_PORT": g["http_port"], "HTTPS_PORT": g["https_port"],
        "HOST_LOGIN": h["login"], "HOST_TRAPDOOR": h["trapdoor"],
        "HOST_ZTNET": h["ztnet"], "HOST_TRAEFIK_MANAGER": h["traefik"],
        "EDGE_SUBNET": n["edge"], "EDGE_DYNAMIC_RANGE": n["dynamic"], "WG_PORT": n["wireguard_port"],
        "IP_TRAEFIK": n["ip"]["traefik"], "IP_TRAEFIK_MANAGER": n["ip"]["traefik_manager"],
        "IP_TRAPDOOR": n["ip"]["trapdoor"], "IP_TAILSCALE": n["ip"]["tailscale"],
        "IP_ZEROTIER": n["ip"]["zerotier"], "IP_ADGUARD": n["ip"]["adguard"],
        "TUNNEL_ROUTES": " ".join(routes), "VPN_CIDRS": ",".join(vpn_cidrs(p)) or "127.0.0.1/32",
        "SMTP_HOST": m["host"], "SMTP_PORT": m["port"], "SMTP_USERNAME": env_quote(m["username"]),
        "SMTP_FROM": env_quote(m["sender"]), "SMTP_USE_SSL": str(m["scheme"] == "submissions").lower(),
        "SMTP_USE_TLS": str(m["scheme"] == "submission").lower(),
        "FRAME_ANCESTORS": f"https://{h['start']}:8443" if parts["foyer"] else "",
    }
    if parts["zerotier"]:  # ZTNET signs in with Authentik once the profile has an app "ztnet"; empty: off
        on = any(app["name"] == "ztnet" for app in p["apps"])
        env["ZTNET_OAUTH_ID"] = "ztnet" if on else ""
        env["ZTNET_OAUTH_SECRET"] = oidc_secret(out, "ztnet") if on else ""
    env.update({f"{k.upper()}_VERSION": val for k, val in v.items()})
    secret_keys = ["AUTHENTIK_SECRET_KEY", "AUTHENTIK_POSTGRES_PASSWORD", "AUTHENTIK_ADMIN_PASSWORD", "TD_AGENT_TOKEN", "TD_WEB_API_TOKEN",
                   "TD_BACKUP_PASSPHRASE", "CROWDSEC_BOUNCER_KEY", "ZTNET_POSTGRES_PASSWORD",
                   "ZTNET_NEXTAUTH_SECRET", "TS_AUTHKEY"]
    env.update({k: s[k] for k in secret_keys})
    body = "# Generated by setup.sh from gateway.toml: change the profile and run setup.sh again.\n"
    body += "".join(f"{k}={val}\n" for k, val in env.items())
    write(out / ".env", body, 0o600)
    dns_env = "".join(f"{k}={val}\n" for k, val in p["certificates"]["dns_env"].items())
    write(out / "dns-provider.env", "# Token(s) of your DNS provider for certificates (from gateway.toml)\n" + dns_env, 0o600)
    for f in files:
        shutil.copy(TEMPLATES / "compose" / f.removeprefix("compose."), out / f)


def gen_traefik(p: dict, s: dict, out: Path) -> None:
    g, c, h, n, parts, v = p["gateway"], p["certificates"], p["hosts"], p["network"], p["parts"], p["versions"]
    t = out / "traefik"
    tls = tls_of(p)
    cs = parts["crowdsec"]
    static = [
        "# Traefik static configuration, generated by setup.sh. Read at start only:",
        "# after a change, docker compose up -d --force-recreate traefik",
        "entryPoints:",
        "  web:",
        '    address: ":80"',
        "    http:",
        "      redirections:",
        "        entryPoint: {to: websecure, scheme: https}",
        "  websecure: # public",
        '    address: ":443"',
    ]
    static += ["    http:", "      aliasHeadersStrategy: delete # X_Auth_User must not pass as X-Auth-User"]
    if cs:
        static.append("      middlewares: [realip@file, crowdsec@file] # before every router, so before the login")
    static += [
        "  internal: # VPN-only: never published; VPN clients reach Traefik's edge address directly",
        '    address: ":8443"',
        "    http:",
        "      aliasHeadersStrategy: delete",
    ]
    if parts["traefik_manager"]:
        static += ["  tmapi: # Traefik's API for Traefik Manager only; never published", '    address: ":8081"']
    static += ["", "api:", "  dashboard: false", ""]
    if c["challenge"] != "none":
        static += ["certificatesResolvers:", "  le:", "    acme:", f"      email: {g['email']}",
                   "      storage: /letsencrypt/acme.json"]
        if c["staging"]:
            static.append("      caServer: https://acme-staging-v02.api.letsencrypt.org/directory")
        if c["challenge"] == "dns":
            static += ["      dnsChallenge: # the VPN-only names are not reachable from the internet",
                       f"        provider: {c['dns_provider']}"]
        else:
            static += ["      httpChallenge: {entryPoint: web} # VPN-only names get no certificate"]
        static.append("")
    static += ["providers:", "  file:", "    directory: /etc/traefik/dynamic", "    watch: true", "",
               "log:", "  level: INFO", "", "accessLog:", "  filePath: /var/log/traefik/access.log",
               "  format: json"]
    if cs:
        static += ["", "experimental:", "  plugins:", "    bouncer:",
                   "      moduleName: github.com/maxlerebourg/crowdsec-bouncer-traefik-plugin",
                   f"      version: {v['crowdsec_bouncer_plugin']}", "    realip:",
                   "      moduleName: github.com/xethlyx/traefik-real-ip",
                   f"      version: {v['realip_plugin']}"]
    write(t / "traefik.yml", "\n".join(static) + "\n")
    shutil.copy(TEMPLATES / "scripts" / "routes.sh", t / "routes.sh")

    d = t / "dynamic"
    for old in ("security.yml", "traefik-manager.yml", "headscale.yml", "admin.yml"):
        (d / old).unlink(missing_ok=True)  # parts that were switched off
    vpn = vpn_cidrs(p) or ["127.0.0.1/32"]
    core = f"""# Generated by setup.sh: the login (Authentik) and the shared middlewares.
http:
  routers:
    authentik: # the login site: public
      rule: Host(`{h['login']}`)
      entryPoints: [websecure]
      service: authentik
      middlewares: [login-headers]
      tls: {tls}
    authentik-emergency: # the password page of akadmin: VPN clients only
      rule: Host(`{h['login']}`) && PathRegexp(`(?i)default-authentication-flow`)
      entryPoints: [websecure]
      priority: 15000
      service: authentik
      middlewares: [vpn-only, login-headers]
      tls: {tls}
    authentik-callback: # after signing in, every protected name comes back through this path
      rule: PathPrefix(`/outpost.goauthentik.io/`)
      entryPoints: [websecure, internal]
      priority: 20000
      service: authentik
      tls: {tls}
  middlewares:
    authentik: # the login gate; who may pass: authentik/blueprints/gateway-gates.yaml
      forwardAuth:
        address: http://authentik-server:9000/outpost.goauthentik.io/auth/traefik
        trustForwardHeader: true
        maxResponseBodySize: 4194304
        authResponseHeaders: [X-authentik-username, X-authentik-groups, X-authentik-email, X-authentik-name, X-authentik-uid]
    login-headers:
      headers:
        stsSeconds: 15552000
        contentTypeNosniff: true
    vpn-only: # VPN clients reach Traefik without NAT, so this is their own address
      ipAllowList:
        sourceRange: {json.dumps(vpn)}
  services:
    authentik: {{loadBalancer: {{servers: [{{url: "http://authentik-server:9000"}}]}}}}
"""
    write(d / "core.yml", core)

    admin = {"trapdoor": "http://trapdoor-web:8080", "adguard": "http://adguard:3000",
             "start": "http://foyer:80", "ztnet": "http://ztnet:3000"}
    auto_login = adguard_auto_login(p, s, out)
    routers, services = [], []
    for key, host, _ in admin_hosts(p):
        if key not in admin:
            continue
        gate = "vpn-only, authentik" + (", adguard-login" if key == "adguard" and auto_login else "")
        routers.append(f"""    {key}:
      rule: Host(`{host}`)
      entryPoints: [internal]
      service: {key}
      middlewares: [{gate}]
      tls: {tls}""")
        services.append(f'    {key}: {{loadBalancer: {{servers: [{{url: "{admin[key]}"}}]}}}}')
    if routers:
        write(d / "admin.yml", "# Generated by setup.sh: the VPN-only admin pages.\nhttp:\n  routers:\n"
              + "\n".join(routers) + "\n  services:\n" + "\n".join(services) + "\n")

    if parts["headscale"]:
        write(d / "headscale.yml", f"""# Generated by setup.sh. Headscale must be public (every Tailscale client talks to it);
# Headplane, its admin UI, is VPN-only.
http:
  routers:
    headscale:
      rule: Host(`{h['headscale']}`)
      entryPoints: [websecure]
      service: headscale
      tls: {tls}
    headplane:
      rule: Host(`{h['headscale']}`) && PathPrefix(`/admin`)
      entryPoints: [internal]
      service: headplane
      middlewares: [vpn-only, authentik]
      tls: {tls}
  services:
    headscale: {{loadBalancer: {{servers: [{{url: "http://headscale:8080"}}]}}}}
    headplane: {{loadBalancer: {{servers: [{{url: "http://headplane:3000"}}]}}}}
""")

    if cs:
        trusted = ["127.0.0.1/32", n["edge"]] + vpn_cidrs(p) + ([n["home_lan"]] if n["home_lan"] else [])
        write(d / "security.yml", f"""# Generated by setup.sh: CrowdSec's bouncer and realip, first on the public entry point.
# Background: authelia-webui's docs/hardening.md.
http:
  middlewares:
    realip:
      plugin:
        realip:
          trustedIPs: &cdn
            - 192.0.2.0/24 # your CDN's ranges if one is in front; this placeholder trusts nothing
    crowdsec:
      plugin:
        bouncer:
          enabled: true
          logLevel: INFO
          crowdsecMode: stream
          crowdsecLapiScheme: http
          crowdsecLapiHost: crowdsec:8080
          crowdsecLapiKeyFile: /etc/traefik/crowdsec-bouncer.key
          updateMaxFailure: -1 # CrowdSec down: let traffic through
          forwardedHeadersTrustedIPs: *cdn
          clientTrustedIPs: {json.dumps(trusted)} # never banned
""")
        write(t / "crowdsec-bouncer.key", s["CROWDSEC_BOUNCER_KEY"], 0o600)
        write(out / "crowdsec" / "acquis.yaml", "filenames: [/var/log/traefik/access.log]\nlabels: {type: traefik}\n"
              "---\n# Authentik's log, from Docker's syslog driver over loopback (compose.crowdsec.yml)\n"
              "source: syslog\nlisten_addr: 0.0.0.0\nlisten_port: 4514\nmax_message_len: 32768\nlabels: {type: syslog}\n")

    if parts["traefik_manager"]:
        write(d / "traefik-manager.yml", f"""# Generated by setup.sh. Kept out of services.yml on purpose: Traefik Manager edits only
# that file, so it cannot remove its own protection or widen its API access.
http:
  routers:
    traefik-manager:
      rule: Host(`{h['traefik']}`)
      entryPoints: [internal]
      service: traefik-manager
      middlewares: [vpn-only, authentik]
      tls: {tls}
    traefik-manager-api:
      rule: PathPrefix(`/api`)
      entryPoints: [tmapi]
      service: api@internal
      middlewares: [traefik-manager-only]
  middlewares:
    traefik-manager-only:
      ipAllowList:
        sourceRange: ["{n['ip']['traefik_manager']}/32"]
  services:
    traefik-manager: {{loadBalancer: {{servers: [{{url: "http://traefik-manager:5000"}}]}}}}
""")
        # Comments only: an empty `http:` map is an error that stops Traefik's whole file provider.
        write(d / "services.yml", "# Your own routes, edited in Traefik Manager (or by hand). setup.sh never overwrites\n"
              "# this file; the services of gateway.toml are in profile-services.yml.\n", once=True)

    gen_profile_services(p, d)


ADGUARD_GATE_USER = "authentik"


def adguard_auto_login(p: dict, s: dict, out: Path) -> bool:
    """AdGuard Home has no OpenID Connect: behind Authentik, Traefik signs in to it with a user of its own."""
    path = out / "traefik" / "dynamic" / "adguard-login.yml"
    conf = out / "data" / "adguard" / "conf" / "AdGuardHome.yaml"
    # AdGuard owns its config after the first start. One made before this user existed keeps its login page.
    known = not conf.exists() or re.search(rf"^\s*- name: {ADGUARD_GATE_USER}(\s|$)", conf.read_text(), re.M)
    if not p["parts"]["adguard"] or not known:
        path.unlink(missing_ok=True)
        return False
    basic = base64.b64encode(f"{ADGUARD_GATE_USER}:{s['ADGUARD_GATE_PASSWORD']}".encode()).decode()
    text = f"""# Generated by setup.sh. AdGuard Home has no OpenID Connect, so Traefik signs in to it for whoever
# Authentik let through. Use this middleware only AFTER authentik: alone it opens AdGuard to everyone.
http:
  middlewares:
    adguard-login:
      headers:
        customRequestHeaders:
          Authorization: "Basic {basic}"
          Cookie: "" # an old AdGuard cookie in the browser would win over the line above
"""
    if path.exists() and path.read_text() == text:
        return True
    # Traefik runs as root without the right to read other users' private files, and one unreadable
    # file stops its whole file provider: so group root, in place before Traefik sees the file.
    root = hasattr(os, "geteuid") and os.geteuid() == 0
    tmp = out / "traefik" / ".adguard-login.new"
    write(tmp, text, 0o640 if root else 0o644)
    if root:
        os.chown(tmp, 1000, 0)
    tmp.replace(path)
    return True


def gen_profile_services(p: dict, d: Path) -> None:
    tls = tls_of(p)
    routers, services = [], []
    for sv in p["services"]:
        name = sv["name"]
        mw = (["vpn-only"] if not sv["public"] else []) + (["authentik"] if sv["login"] else [])
        r = [f"    {name}:", f"      rule: Host(`{sv['host']}`)",
             f"      entryPoints: [{'websecure' if sv['public'] else 'internal'}]",
             f"      service: {name}", f"      tls: {tls}"]
        if mw:
            r.insert(4, f"      middlewares: {json.dumps(mw)}")
        routers.append("\n".join(r))
        if sv["login"] and (sv["open_paths"] or sv["open_rule"]):
            # In Traefik, not in Authentik: phone apps keep working while Authentik restarts.
            alts = [f"Path(`{x[1:]}`)" if x.startswith("=") else f"PathPrefix(`{x}`)" for x in sv["open_paths"]]
            alts += [f"({sv['open_rule']})"] if sv["open_rule"] else []
            routers.append("\n".join([
                f"    {name}-open: # no login gate here: the app checks its own tokens on these paths",
                "      rule: " + yq(f"Host(`{sv['host']}`) && (" + " || ".join(alts) + ")"),
                f"      entryPoints: [{'websecure' if sv['public'] else 'internal'}]",
                "      priority: 10000", f"      service: {name}"]
                + ([] if sv["public"] else ["      middlewares: [vpn-only]"]) + [f"      tls: {tls}"]))
        hc = f"healthCheck: {{path: {yq(sv['health'])}, interval: 15s, timeout: 3s}}"
        paths = {}
        if sv["address"]:
            paths["lan"] = sv["address"]
        if sv["tailscale"]:
            paths["ts"] = sv["tailscale"]
        if sv["wireguard"]:
            paths["wg"] = sv["wireguard"]
        if len(paths) == 1:
            (addr,) = paths.values()
            services.append(f"    {name}:\n      loadBalancer:\n        servers: [{{url: \"{sv['scheme']}://{addr}:{sv['port']}\"}}]\n"
                            f"        passHostHeader: true\n        {hc}")
            continue
        first, second = ("ts", "wg") if sv["prefer"] == "tailscale" else ("wg", "ts")
        if "lan" in paths:
            first, second = "lan", ("ts" if "ts" in paths else "wg")
        services.append(f"    {name}: # {first} first, {second} while {first} is down\n"
                        f"      failover: {{service: {name}-{first}, fallback: {name}-{second}}}")
        for key in (first, second):
            services.append(f"    {name}-{key}:\n      loadBalancer:\n        servers: [{{url: \"{sv['scheme']}://{paths[key]}:{sv['port']}\"}}]\n"
                            f"        passHostHeader: true\n        {hc}")
    body = ("# Generated by setup.sh from [[services]] in gateway.toml: change the profile, not this file.\n"
            "# Each service with two tunnels: the preferred one while its health check passes, the\n"
            "# other while it fails (docs/guide.md, Tunnels home).\n")
    if routers:
        body += "http:\n  routers:\n" + "\n".join(routers) + "\n  services:\n" + "\n".join(services) + "\n"
    write(d / "profile-services.yml", body)  # comments only without services: `http: {}` is an error


def gen_authentik(p: dict, s: dict, out: Path) -> None:
    """The login: flows (templates), gates, apps and people as blueprints Authentik applies itself."""
    a = out / "authentik"
    bp = a / "blueprints"
    sec = a / "secrets"
    write(sec / "smtp_password", p["smtp"]["password"], 0o600)
    for app in p["apps"]:  # one client secret per app, kept between runs
        oidc_secret(out, app["name"])
    for d in ("data", "postgres", "backups"):
        (out / "data" / "authentik" / d).mkdir(parents=True, exist_ok=True)
    shutil.copy(TEMPLATES / "scripts" / "authentik-backup.sh", out / "scripts" / "authentik-backup.sh")

    bp.mkdir(parents=True, exist_ok=True)
    for f in sorted((TEMPLATES / "blueprints").glob("*.yaml")):
        publish(bp / f.name, f.read_text())
    publish(bp / "gateway-people.yaml", people_blueprint(p))
    publish(bp / "gateway-gates.yaml", gates_blueprint(p))
    publish(bp / "gateway-apps.yaml", apps_blueprint(p))


def publish(path: Path, text: str) -> None:
    """Authentik applies a blueprint as soon as the file changes, so replace it in one step."""
    if path.exists() and path.read_text() == text:
        return
    tmp = path.with_name(f".{path.name}.new")
    write(tmp, text)
    tmp.replace(path)


FLOWS = """      authorization_flow: !Find [authentik_flows.flow, [slug, default-provider-authorization-implicit-consent]]
      invalidation_flow: !Find [authentik_flows.flow, [slug, default-provider-invalidation-flow]]
"""


def all_groups(p: dict) -> list[str]:
    names = {g for u in p["users"] for g in u["groups"]}
    names |= {g for x in p["services"] + p["apps"] for g in x["groups"]}
    return ["admins"] + sorted(names - {"admins"})


def people_blueprint(p: dict) -> str:
    body = """# Generated by setup.sh: the groups and people of gateway.toml. "created" means once: afterwards
# they are yours to change in Authentik (Admin interface > Directory), setup.sh leaves them alone.
# Nobody gets a password: people sign in with an emailed code or a passkey.
version: 1
metadata:
  name: Custom - People
entries:
"""
    for g in all_groups(p):
        body += f"  - model: authentik_core.group\n    id: group-{g}\n    state: {'present' if g == 'admins' else 'created'}\n"
        body += f"    identifiers: {{name: {yq(g)}}}\n"
        if g == "admins":
            body += "    attrs: {is_superuser: true} # may open Authentik's own admin interface\n"
    for u in p["users"]:
        refs = ", ".join(f"!KeyOf group-{g}" for g in u["groups"])
        body += f"""  - model: authentik_core.user
    state: created
    identifiers: {{username: {yq(u['name'])}}}
    attrs:
      name: {yq(u['display_name'])}
      email: {yq(u['email'])}
      groups: [{refs}]
"""
    return body


def access_bindings(target: str, groups: list[str]) -> str:
    return "".join(f"""  - model: authentik_policies.policybinding
    identifiers:
      target: !KeyOf {target}
      group: !Find [authentik_core.group, [name, {yq(g)}]]
      order: {i}
""" for i, g in enumerate(groups))


def gates_blueprint(p: dict) -> str:
    """Login gates (Traefik's forward-auth): one per admin page and per service with login."""
    body = f"""# Generated by setup.sh: the login gates in front of websites (Traefik's middleware "authentik").
# gate-admin covers public names under the domain that have no gate of their own: admins only, so a
# route you add by hand is closed to everyone else until you say otherwise. It does not match names
# with a port, so every page on :8443 has its own gate (without one, Authentik answers 404).
version: 1
metadata:
  name: Custom - Gates
entries:
  - model: authentik_blueprints.metaapplyblueprint
    attrs:
      identifiers: {{name: Custom - People}}
      required: true
  - model: authentik_blueprints.metaapplyblueprint
    attrs:
      identifiers: {{name: Custom - Login with email code}}
      required: true
  - model: authentik_providers_proxy.proxyprovider
    id: gate-admin
    identifiers: {{name: gate-admin}}
    attrs:
      mode: forward_domain
      external_host: {yq('https://' + p['hosts']['login'])}
      cookie_domain: {yq(p['gateway']['domain'])}
{FLOWS}      access_token_validity: hours=4
  - model: authentik_core.application
    id: app-admin
    identifiers: {{slug: gate-admin}}
    attrs:
      name: Everything else
      provider: !KeyOf gate-admin
      policy_engine_mode: any
      meta_hide: true
""" + access_bindings("app-admin", ["admins"])
    refs = ["!KeyOf gate-admin"]
    pages = [(f"admin-{key}", host, title, False, ["admins"]) for key, host, title in admin_hosts(p)]
    if p["parts"]["headscale"]:
        pages.append(("admin-headplane", p["hosts"]["headscale"], "Tailnet (Headplane)", False, ["admins"]))
    pages += [(sv["name"], sv["host"], sv["title"], sv["public"], sv["groups"]) for sv in p["services"] if sv["login"]]
    for name, host, title, public, groups in pages:
        gid = f"gate-{name}"
        url = f"https://{host}" + ("" if public else ":8443")
        launch = url + ("/admin" if name == "admin-headplane" else "/")
        refs.append(f"!KeyOf {gid}")
        body += f"""  - model: authentik_providers_proxy.proxyprovider
    id: {gid}
    identifiers: {{name: {gid}}}
    attrs:
      mode: forward_single
      external_host: {yq(url)}
{FLOWS}      access_token_validity: hours=4
  - model: authentik_core.application
    id: app-{name}
    identifiers: {{slug: {gid}}}
    attrs:
      name: {yq(title)}
      provider: !KeyOf {gid}
      policy_engine_mode: any
      meta_launch_url: {yq(launch)}
""" + access_bindings(f"app-{name}", groups)
    return body + f"""  - model: authentik_outposts.outpost # the part of Authentik that answers Traefik; it serves only what is listed
    identifiers: {{managed: goauthentik.io/outposts/embedded}}
    attrs:
      providers: [{', '.join(refs)}]
"""


def apps_blueprint(p: dict) -> str:
    """Apps that sign people in themselves, with OpenID Connect ([[apps]])."""
    body = """# Generated by setup.sh from [[apps]]: apps that sign in with OpenID Connect.
# In the app: issuer https://<login host>/application/o/<name>/, client id <name>, secret from
# authentik/secrets/oidc/<name>. App by app: docs/guide.md, Apps with their own sign-in.
version: 1
metadata:
  name: Custom - Apps
entries:
  - model: authentik_blueprints.metaapplyblueprint
    attrs:
      identifiers: {name: Custom - People}
      required: true
  # Authentik reports every address as unverified; some apps then refuse to link an existing account.
  # Here it is verified: people sign in with a code sent to it, and only admins can change it.
  - model: authentik_providers_oauth2.scopemapping
    id: email-verified
    identifiers: {name: Custom - Verified email}
    attrs:
      scope_name: email
      expression: |
        return {"email": request.user.email, "email_verified": True}
"""
    scope = "        - !Find [authentik_providers_oauth2.scopemapping, [managed, goauthentik.io/providers/oauth2/scope-%s]]\n"
    for app in p["apps"]:
        n = app["name"]
        uris = "".join(f"        - {{matching_mode: strict, url: {yq(u)}}}\n" for u in app["redirect_uris"])
        body += f"""  - model: authentik_providers_oauth2.oauth2provider
    id: provider-{n}
    identifiers: {{name: {n}}}
    attrs:
      client_type: confidential
      client_id: {n}
      client_secret: !File /secrets/oidc/{n}
      redirect_uris:
{uris}      grant_types: [authorization_code]
{FLOWS}      signing_key: !Find [authentik_crypto.certificatekeypair, [name, authentik Self-signed Certificate]]
      sub_mode: {app['user_id']}
      issuer_mode: per_provider
      include_claims_in_id_token: true
      property_mappings:
{''.join(scope % x for x in ('openid', 'profile'))}        - !KeyOf email-verified
  - model: authentik_core.application
    id: app-{n}
    identifiers: {{slug: {n}}}
    attrs:
      name: {yq(app['title'])}
      provider: !KeyOf provider-{n}
      policy_engine_mode: any
      meta_launch_url: {yq(app['url'])}
""" + access_bindings(f"app-{n}", app["groups"])
    return body


def gen_headscale(p: dict, s: dict, out: Path) -> None:
    h, n = p["hosts"], p["network"]
    write(out / "headscale" / "config.yaml", f"""# Generated by setup.sh. Compare with config-example.yaml of Headscale {p['versions']['headscale']}.
server_url: https://{h['headscale']}
listen_addr: 0.0.0.0:8080
metrics_listen_addr: 127.0.0.1:9090
grpc_listen_addr: 127.0.0.1:50443
noise:
  private_key_path: /var/lib/headscale/noise_private.key
prefixes:
  v4: {n['tailscale']}
  v6: fd7a:115c:a1e0::/48
  allocation: sequential
derp:
  server:
    enabled: false
  urls: [https://controlplane.tailscale.com/derpmap/default]
  auto_update_enabled: true
  update_frequency: 24h
database:
  type: sqlite
  sqlite:
    path: /var/lib/headscale/db.sqlite
    write_ahead_log: true
dns:
  magic_dns: true
  base_domain: tailnet.internal
  override_local_dns: false
log:
  level: info
""")
    write(out / "headplane" / "config.yaml", f"""# Generated by setup.sh. Compare with config.example.yaml of Headplane {p['versions']['headplane']}.
server:
  host: 0.0.0.0
  port: 3000
  cookie_secret: {yq(s['HEADPLANE_COOKIE_SECRET'])}
  cookie_secure: true
headscale:
  url: http://headscale:8080
  public_url: https://{h['headscale']}
  config_path: /etc/headscale/config.yaml
  config_strict: true
integration:
  docker:
    enabled: false
""", 0o600)


def gen_adguard(p: dict, gate_password: str, out: Path) -> None:
    """AdGuard Home's config, once: afterwards AdGuard owns it (its web UI edits it)."""
    path = out / "data" / "adguard" / "conf" / "AdGuardHome.yaml"
    if path.exists():
        return
    admin = next(u for u in p["users"] if "admins" in u["groups"])
    hosts = [host for _, host, _ in admin_hosts(p)] + [p["hosts"]["login"]]
    hosts += [sv["host"] for sv in p["services"]]
    if p["parts"]["headscale"]:
        hosts.append(p["hosts"]["headscale"])
    rewrites = "".join(f"    - domain: {host}\n      answer: {p['network']['ip']['traefik']}\n      enabled: true\n"
                       for host in sorted(set(hosts)))
    write(path, f"""# Generated once by setup.sh; AdGuard Home rewrites it with its own defaults on start.
http:
  address: 0.0.0.0:3000
users:
  - name: {admin['name']}
    password: {bcrypt_hash(out, admin)}
  - name: {ADGUARD_GATE_USER} # Traefik signs in with it (traefik/dynamic/adguard-login.yml)
    password: {bcrypt_hash(out, {"name": ADGUARD_GATE_USER, "password": gate_password})}
dns:
  bind_hosts: [0.0.0.0]
  port: 53
  upstream_dns: [https://dns.quad9.net/dns-query, https://cloudflare-dns.com/dns-query]
  bootstrap_dns: [9.9.9.9, 1.1.1.1]
filtering:
  rewrites: # every gateway name points at Traefik's internal address for VPN clients
{rewrites}schema_version: 29
""", 0o600)


def gen_foyer(p: dict, out: Path) -> None:
    app = out / "data" / "foyer"
    if not (app / "index.html").exists():
        say("downloading foyer (the start page)")
        tmp = out / "data" / "foyer-src"
        shutil.rmtree(tmp, ignore_errors=True)
        if shutil.which("git"):
            run(["git", "clone", "-q", "--depth", "1", FOYER_REPO, str(tmp)])
        else:  # curl is on nearly every server; Python's own HTTPS may lack CA certificates
            tmp.mkdir(parents=True)
            data = subprocess.run(["curl", "-fsSL", FOYER_TARBALL], capture_output=True, check=True).stdout
            with tarfile.open(fileobj=io.BytesIO(data)) as tar:
                tar.extractall(tmp, filter="data")
            (inner,) = list(tmp.iterdir())
            tmp = inner
        app.mkdir(parents=True, exist_ok=True)
        for name in ("index.html", "css", "js", "icons"):  # only what the page needs, never .git
            src = tmp / name
            (shutil.copytree if src.is_dir() else shutil.copy)(src, app / name)
        shutil.rmtree(out / "data" / "foyer-src", ignore_errors=True)

    have = {f.stem for f in (app / "icons").glob("*.svg")}

    def icon(name: str) -> str:  # an icon foyer does not have shows as a broken image
        return yq("local:" + (name if name in have else "server"))

    items = []
    for sv in p["services"]:
        port = "" if sv["public"] else ":8443"
        items.append(f"""      - name: {yq(sv['title'])}
        icon: {icon(sv['icon'])}
        embed: false
        link: {{ type: domain, value: "https://{sv['host']}{port}" }}""")
    icons = {"trapdoor": "wireguard", "traefik": "traefik-manager", "adguard": "adguard",
             "start": "home", "ztnet": "zerotier"}
    admin = [f"""      - name: "Login and people (Authentik)"
        icon: {icon("authentik")}
        embed: false
        link: {{ type: domain, value: "https://{p['hosts']['login']}/if/admin/" }}"""]
    for key, host, title in admin_hosts(p):
        if key == "start":
            continue
        admin.append(f"""      - name: {yq(title)}
        icon: {icon(icons[key])}
        embed: {'true' if key == 'trapdoor' else 'false'}
        link: {{ type: domain, value: "https://{host}:8443" }}""")
    if p["parts"]["headscale"]:
        admin.append(f"""      - name: "Tailnet (Headplane)"
        icon: {icon("headscale")}
        embed: false
        link: {{ type: domain, value: "https://{p['hosts']['headscale']}:8443/admin" }}""")
    groups = []
    if items:
        groups.append("  - name: Services\n    icon: local:home\n    items:\n" + "\n".join(items))
    groups.append("  - name: Gateway\n    icon: local:server\n    items:\n" + "\n".join(admin))
    write(out / "foyer" / "config.yaml", "# Generated by setup.sh from gateway.toml. Options: foyer's own config.yaml.\n"
          f"title: {yq(p['gateway']['domain'])}\ntheme: dark\ngroups:\n" + "\n".join(groups) + "\n")


def gen_trapdoor(p: dict, out: Path) -> None:
    w = out / "data" / "trapdoor" / "wireguard"
    for d in ("openvpn", "wireguard", "amneziawg", "web"):
        (out / "data" / "trapdoor" / d).mkdir(parents=True, exist_ok=True)
    for f in ("wg0.up.sh", "wg0.down.sh"):
        shutil.copy(TEMPLATES / "scripts" / f, w / f)
        (w / f).chmod(0o755)


def gen_traefik_manager(p: dict, out: Path) -> None:
    vendor = out / "data" / "traefik-manager" / "vendor"
    for d in ("config", "backups", "vendor"):
        (out / "data" / "traefik-manager" / d).mkdir(parents=True, exist_ok=True)
    image = f"ghcr.io/chr0nzz/traefik-manager:{p['versions']['traefik_manager']}"
    for f in ("dagre.min.js", "qrcode.min.js"):
        if not (vendor / f).exists():  # the image ships them root-only: readable copies
            (vendor / f).write_text(run(["docker", "run", "--rm", "--entrypoint", "cat", image, f"/app/static/vendor/{f}"]))
            (vendor / f).chmod(0o644)


def gen_home(p: dict, out: Path) -> None:
    n, parts = p["network"], p["parts"]
    trust = [n["wireguard"]] if parts["trapdoor"] else []
    trust += [n["tailscale"]] if parts["headscale"] else []
    hm = out / "home"
    write(hm / "README.md", f"""# The home side

Copy this folder to your home server. It only dials out; nothing opens on the home router.

1. **WireGuard** (trapdoor): `wg-gateway.conf` appears here after `setup.sh bootstrap`.
   ```sh
   sudo apt install wireguard && sudo cp wg-gateway.conf /etc/wireguard/
   sudo systemctl enable --now wg-quick@wg-gateway
   ```
2. **Tailscale** (Headscale): after `setup.sh bootstrap`, `.env` here holds a one-time key.
   ```sh
   docker compose -f compose.tailscale.yml up -d
   ```
3. **Trust the gateway** in your apps, or they answer 400. Home Assistant, `configuration.yaml`:
   ```yaml
   http:
     use_x_forwarded_for: true
     trusted_proxies: {json.dumps(trust)}
   ```
""")
    if parts["headscale"]:
        write(hm / "compose.tailscale.yml", f"""# The home server's Tailscale node, joined to the gateway's Headscale.
services:
  tailscale:
    image: tailscale/tailscale:{p['versions']['tailscale']}
    container_name: tailscale-home
    hostname: home
    restart: unless-stopped
    network_mode: host
    cap_add: [NET_ADMIN, NET_RAW]
    devices: [/dev/net/tun]
    environment:
      TS_AUTHKEY: ${{TS_AUTHKEY}}
      TS_STATE_DIR: /var/lib/tailscale
      TS_USERSPACE: "false"
      TS_ACCEPT_DNS: "false"
      TS_EXTRA_ARGS: --login-server=https://{p['hosts']['headscale']}
    volumes:
      - ./tailscale-state:/var/lib/tailscale
""")


def fix_owners(p: dict, out: Path) -> None:
    """Containers run as fixed users; set owners when we can (as root on the server)."""
    if not hasattr(os, "geteuid") or os.geteuid() != 0:
        say("not root: skipping ownership (on the server, run setup.sh with sudo)")
        return
    own = {"authentik": 1000, "data/authentik/data": 1000, "data/authentik/backups": 1000, "data/trapdoor/web": 10001}
    if p["parts"]["traefik_manager"]:
        own.update({"data/traefik-manager": 1000, "traefik/dynamic": 1000})
    for rel, uid in own.items():
        path = out / rel
        path.mkdir(parents=True, exist_ok=True)
        for root, dirs, files in os.walk(path):
            for x in [root] + [os.path.join(root, f) for f in dirs + files]:
                os.chown(x, uid, 0 if x.endswith("/adguard-login.yml") else uid)  # Traefik reads it as group root
    key = out / "traefik" / "crowdsec-bouncer.key"
    if key.exists():
        os.chown(key, 0, 0)


# ── commands ─────────────────────────────────────────────────────────────────────────────────

def generate(args) -> None:
    p = load_profile(args.profile)
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    print(f"Generating {out} from {args.profile.name}")
    step("secrets")
    s = secrets_for(p, out)
    say("secrets.env (kept between runs)")
    step("compose and .env")
    gen_env(p, s, out)
    (out / "scripts").mkdir(exist_ok=True)
    shutil.copy(TEMPLATES / "scripts" / "tunnel-nat.sh", out / "scripts" / "tunnel-nat.sh")
    for d in ("data/letsencrypt", "data/logs/traefik"):
        (out / d).mkdir(parents=True, exist_ok=True)
    say(".env: " + load_env(out / ".env")["COMPOSE_FILE"])
    step("Traefik")
    gen_traefik(p, s, out)
    say(f"{len(p['services'])} service(s) from the profile, routes: {load_env(out / '.env')['TUNNEL_ROUTES'] or 'none'}")
    step("Authentik")
    gen_authentik(p, s, out)
    say(f"{len(p['users'])} people, {sum(x['login'] for x in p['services'])} service(s) behind the login, {len(p['apps'])} app(s) with their own sign-in")
    if not p["smtp"]["address"]:
        say("WARNING: no [smtp]: nobody can receive a sign-in code. Only one-time links and passkeys work.")
    if p["parts"]["trapdoor"]:
        step("trapdoor")
        gen_trapdoor(p, out)
    if p["parts"]["headscale"]:
        step("Headscale and Headplane")
        gen_headscale(p, s, out)
    if p["parts"]["adguard"]:
        step("AdGuard Home")
        gen_adguard(p, s["ADGUARD_GATE_PASSWORD"], out)
    if p["parts"]["foyer"]:
        step("foyer")
        gen_foyer(p, out)
    if p["parts"]["traefik_manager"]:
        step("Traefik Manager")
        gen_traefik_manager(p, out)
    step("home side")
    gen_home(p, out)
    fix_owners(p, out)
    print(f"""
Done. Next:
  cd {out}
  docker compose up -d
  {HERE / 'setup.sh'} bootstrap      # first users, the VPN server, the tunnel keys""")


def compose(out: Path, *args: str, check: bool = True) -> str:
    res = subprocess.run(["docker", "compose", *args], cwd=out, capture_output=True, text=True)
    if check and res.returncode != 0:
        raise RuntimeError(f"docker compose {' '.join(args)}: {res.stderr.strip()}")
    return res.stdout


def edge_curl(out: Path, *args: str) -> str:
    """curl from a throwaway container on the edge network (works wherever setup.sh runs)."""
    return run(["docker", "run", "--rm", "--network", "edge", "curlimages/curl:8.11.1", "-fsS", "--max-time", "20", *args])


def wait_healthy(out: Path, service: str, timeout: int = 120) -> None:
    end = time.time() + timeout
    while time.time() < end:
        cid = compose(out, "ps", "-q", service, check=False).strip()
        if cid:
            st = run(["docker", "inspect", "-f", "{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}", cid]).strip()
            if st in ("healthy", "running"):
                return
        time.sleep(3)
    raise RuntimeError(f"{service} is not healthy after {timeout}s: docker compose logs {service}")


BLUEPRINT_SQL = ("select replace(path,'custom/',''), status from authentik_blueprints_blueprintinstance "
                 "where path like 'custom/%' order by 1")


def blueprint_status(out: Path) -> dict[str, str]:
    """{file: status} of our blueprints; empty while the database is still being set up."""
    txt = compose(out, "exec", "-T", "authentik-postgres", "psql", "-U", "authentik", "-Atc", BLUEPRINT_SQL, check=False)
    return dict(line.split("|", 1) for line in txt.splitlines() if "|" in line)


def wait_blueprints(out: Path, timeout: int = 600) -> None:
    want = {f.name for f in (out / "authentik" / "blueprints").glob("*.yaml") if not f.name.startswith(".")}
    for service in ("authentik-server", "authentik-worker"):
        wait_healthy(out, service, timeout)
    end, retried = time.time() + timeout, False
    while True:
        st = blueprint_status(out)
        bad = sorted(f for f in want if st.get(f) != "successful")
        if not bad:
            return
        # One that depends on another may lose the race at the first start: apply it again, once.
        if not retried and want <= set(st) and all(st[f] == "error" for f in bad):
            retried = True
            for f in bad:
                compose(out, "exec", "-T", "authentik-worker", "ak", "apply_blueprint", f"custom/{f}", check=False)
            continue
        if time.time() > end or (retried and any(st.get(f) == "error" for f in bad)):
            raise RuntimeError("blueprints not applied: " + ", ".join(f"{f} ({st.get(f, 'not seen')})" for f in bad)
                               + "; see docker compose logs authentik-worker")
        time.sleep(5)


def one_time_link(out: Path, host: str, user: str) -> str:
    """Signs a person in once, without a code: how a new admin gets to add a second factor."""
    txt = compose(out, "exec", "-T", "authentik-worker", "ak", "create_recovery_key", "30", user)
    found = re.search(r"/recovery/use-token/[^\s\"']+", txt)
    if not found:
        raise RuntimeError("authentik-worker did not return a one-time link")
    return f"https://{host}{found.group(0)}"


def bootstrap(args) -> None:
    p = load_profile(args.profile)
    out = args.out.resolve()
    s = secrets_for(p, out)
    n, parts, h = p["network"], p["parts"], p["hosts"]
    admin = next(u for u in p["users"] if "admins" in u["groups"])
    done = []

    step("Authentik (the first start takes a few minutes)")
    wait_blueprints(out)
    say("flows, gates, apps and people are in place")
    link = one_time_link(out, h["login"], admin["name"])

    if parts["trapdoor"]:
        step("trapdoor")
        wait_healthy(out, "trapdoor-web")
        users = compose(out, "exec", "-T", "trapdoor-web", "trapdoor", "user", "list")
        if not re.search(rf"^{re.escape(admin['name'])}\s", users, re.M):
            subprocess.run(["docker", "compose", "exec", "-T", "trapdoor-web", "trapdoor", "user", "add", admin["name"]],
                           cwd=out, input=admin["password"] + "\n", text=True, check=True, capture_output=True)
            say(f"admin {admin['name']} created (password: secrets.env)")
        api = ["-H", f"Authorization: Bearer {s['TD_WEB_API_TOKEN']}", "-H", "Content-Type: application/json"]
        servers = json.loads(edge_curl(out, *api, "http://trapdoor-web:8080/api/v1/servers"))
        if not any(x.get("id") == "wg0" for x in servers):
            body = {"type": "wireguard", "id": "wg0", "name": "Gateway", "port": n["wireguard_port"],
                    "public_host": p["gateway"]["public_ip"], "public_port": n["wireguard_port"], "subnet": n["wireguard"],
                    "dns": [n["ip"]["adguard"]] if parts["adguard"] else [],
                    "allowed_ips": [n["wireguard"], n["edge"]] + ([n["home_lan"]] if n["home_lan"] else []),
                    "keepalive": 25}
            edge_curl(out, *api, "-d", json.dumps(body), "http://trapdoor-web:8080/api/v1/servers")
            say(f"WireGuard server wg0: {n['wireguard']}, UDP {n['wireguard_port']}")
        # Saving the scripts settings once makes trapdoor's vpn container run them for wg0: the
        # presets (clients' DNS to AdGuard) and the own wg0.up.sh (NAT into the tunnel).
        sc = json.loads(edge_curl(out, *api, "http://trapdoor-web:8080/api/v1/servers/wg0/scripts"))
        want = {"dns_redirect": n["ip"]["adguard"] if parts["adguard"] else "", "block_dot": parts["adguard"],
                "isolate": sc.get("isolate", False), "up": sc.get("up", ""), "down": sc.get("down", "")}
        if sc.get("state") in (None, "", "pending") or sc.get("dns_redirect", "") != want["dns_redirect"]:
            edge_curl(out, *api, "-X", "PUT", "-d", json.dumps(want), "http://trapdoor-web:8080/api/v1/servers/wg0/scripts")
            say("scripts on: NAT into the tunnel" + (", clients' DNS to AdGuard" if parts["adguard"] else ""))
        peers = json.loads(edge_curl(out, *api, "http://trapdoor-web:8080/api/v1/servers/wg0/peers"))
        if not any(x.get("name") == "home" for x in peers):
            body = {"name": "home", "address": p["home"]["wireguard"], "allowed_ips": [n["wireguard"]], "keepalive": 25,
                    "notes": "the home server: the tunnel Traefik reaches home through"}
            if n["home_lan"]:
                body["lan"] = [n["home_lan"]]
            edge_curl(out, *api, "-d", json.dumps(body), "http://trapdoor-web:8080/api/v1/servers/wg0/peers")
            say(f"client 'home' at {p['home']['wireguard']}")
        conf = edge_curl(out, *api, "http://trapdoor-web:8080/api/v1/servers/wg0/peers/home/conf")
        write(out / "home" / "wg-gateway.conf", conf, 0o600)
        done.append("home/wg-gateway.conf: the home server's WireGuard config")
        # Your first device: the admin pages (trapdoor's own too) need the VPN.
        first = f"{admin['name']}-device"
        if not any(x.get("name") == first for x in peers):
            edge_curl(out, *api, "-d", json.dumps({"name": first, "notes": "first device, made by setup.sh bootstrap"}),
                      "http://trapdoor-web:8080/api/v1/servers/wg0/peers")
            say(f"client '{first}' for your first device")
        conf = edge_curl(out, *api, f"http://trapdoor-web:8080/api/v1/servers/wg0/peers/{first}/conf")
        write(out / "clients" / f"{first}.conf", conf, 0o600)
        done.append(f"clients/{first}.conf: import it in the WireGuard app (your first device)")

    if parts["headscale"]:
        step("Headscale")
        wait_healthy(out, "headscale")
        def hs(*a: str) -> str:
            return compose(out, "exec", "-T", "headscale", "headscale", *a, "-o", "json")
        users = json.loads(hs("users", "list") or "[]") or []
        uid = next((u["id"] for u in users if u.get("name") == "gateway"), None)
        if uid is None:
            uid = json.loads(hs("users", "create", "gateway"))["id"]
            say("user 'gateway' created")
        nodes = json.loads(hs("nodes", "list") or "[]") or []
        if not any(x.get("given_name") == "gateway" or x.get("name") == "gateway" for x in nodes):
            key = json.loads(hs("preauthkeys", "create", "--user", str(uid), "--expiration", "1h"))["key"]
            env = (out / ".env").read_text()
            (out / ".env").write_text(re.sub(r"^TS_AUTHKEY=.*$", f"TS_AUTHKEY={key}", env, flags=re.M))
            compose(out, "up", "-d", "tailscale")
            say("the gateway's Tailscale node is logging in")
        home_key = json.loads(hs("preauthkeys", "create", "--user", str(uid), "--expiration", "24h"))["key"]
        write(out / "home" / ".env", f"TS_AUTHKEY={home_key}\n", 0o600)
        apikey = compose(out, "exec", "-T", "headscale", "headscale", "apikeys", "create", "--expiration", "90d").strip()
        write(out / "secrets" / "headplane-api-key.txt", apikey + "\n", 0o600)
        done.append("home/.env: a Tailscale key for the home server (valid 24 h)")
        done.append("secrets/headplane-api-key.txt: Headplane's login (90 days)")

    step("summary")
    print(f"""
  Public:     https://{h['login']}            the login: username, then the code from your mailbox""")
    for sv in p["services"]:
        if sv["public"]:
            print(f"              https://{sv['host']}   {sv['title']}")
    print("  VPN-only (import clients/<you>-device.conf in the WireGuard app first):")
    for _, host, title in admin_hosts(p):
        print(f"              https://{host}:8443   {title}")
    for sv in p["services"]:
        if not sv["public"]:
            print(f"              https://{sv['host']}:8443   {sv['title']}")
    print("\n  Passwords (also in secrets.env; signing in at the login site needs none):")
    if parts["trapdoor"] or parts["adguard"]:
        print(f"              {admin['name']:<12} {admin['password']}   trapdoor's own login; AdGuard's too, if it ever asks")
    print(f"              {'akadmin':<12} {s['AUTHENTIK_ADMIN_PASSWORD']}   emergencies only, on the VPN:")
    print(f"              {'':<12} https://{h['login']}/if/flow/default-authentication-flow/")
    print("\n  Files for you:")
    for d in done:
        print(f"              {d}")
    print(f"""
  Your first sign-in, {admin['name']}: this link works once, for 30 minutes. Then add a passkey or an
  authenticator app AND recovery codes (Settings > MFA Devices): without one, admins are refused.
              {link}""")


def check(args) -> None:
    p = load_profile(args.profile)
    out = args.out.resolve()
    step("docker compose config")
    compose(out, "config", "-q")
    say("ok")
    step("Authentik blueprints")
    if not compose(out, "ps", "-q", "--status", "running", "authentik-worker", check=False).strip():
        say("not running: start the stack, then run check again to see that Authentik accepts them")
        return
    wait_blueprints(out)
    for f, st in blueprint_status(out).items():
        say(f"{f}: {st}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", nargs="?", default="generate", choices=["generate", "bootstrap", "check"])
    ap.add_argument("--profile", type=Path, default=HERE / "gateway.toml")
    ap.add_argument("--out", type=Path, default=HERE.parent / "deploy")
    args = ap.parse_args()
    try:
        {"generate": generate, "bootstrap": bootstrap, "check": check}[args.command](args)
    except (ProfileError, RuntimeError, ValueError) as e:
        sys.exit(f"\nsetup: {e}")


if __name__ == "__main__":
    main()
