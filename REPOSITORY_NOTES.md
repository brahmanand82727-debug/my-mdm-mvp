# Repository notes — my-mdm-mvp

## Visibility policy (non-sensitive MVP repos)
- Keep non-sensitive MVP repos **PUBLIC by default**.
- Only go private when the repo contains (or may contain) credentials, customer data,
  or other material that must not be public.
- Before flipping visibility Public, confirm NO secrets exist in HEAD or history:

    git ls-tree -r HEAD --name-only | grep -iE '\.env$|\.jks$|\.keystore$'
    git log --all --pretty=format: --name-only | grep -iE '\.env$|\.jks$|\.keystore$'

  If either lists a secret, do NOT make public; remove it from history first.

## Always keep these gitignored (never commit)
- `.env`, `.env.*` — tokens/keys (Telegram bot token, admin JWT secret, MDM_SELF_BASE_URL etc.)
- `*.jks`, `*.keystore` — Android release signing keystores
- `local.properties` (local SDK paths)
- `*.db` / `*.sqlite` (runtime data; keep a `*.example` template)

## Runtime targets (this setup)
- MDM backend: `0.0.0.0:8123` (http://127.0.0.1:8123), DB `/home/pummy/mdm_e2e.db`
- Install/verify devices: `192.168.1.15:5555` ONLY for this task's changes.
  Do not touch `192.168.1.8:5555` / `192.168.1.4:5555` or ports `8000`/`8091`
  (those are unrelated apps).
- Secret env vars are never printed/committed; `.env` stays mode 600 and gitignored.