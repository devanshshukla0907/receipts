# Deploying Receipts for everyone (AWS EC2)

Public mode turns the local tool into a hosted service: people sign in with GitHub,
pick a PR, and Receipts runs it in a sandbox on **our** server. Nobody installs
anything or gives us access to their computer.

```
browser ──HTTPS──> Caddy :443 ──> receipts (127.0.0.1:8000, systemd, user "receipts")
                                     │
                                     ├── SQLite + encrypted tokens   /var/lib/receipts
                                     ├── docker --runtime=runsc      (PR code, gVisor, no network)
                                     └── AI: Gemini → Groq/Bedrock → (optional) Ollama
```

## 1. Prerequisites

| Item | Choice |
|---|---|
| Instance | Ubuntu 24.04, **t3.large** (2 vCPU, 8 GB, ~$60/month). t3.medium is enough for a demo. |
| Disk | 40 GB gp3 (Docker images + clones). |
| Security group | 22 (your IP only), 80, 443. Nothing else. |
| Domain | An A record pointing at the instance's Elastic IP. |

## 2. GitHub OAuth app

github.com → Settings → Developer settings → OAuth Apps → New:

* Homepage URL: `https://YOUR_DOMAIN`
* Authorization callback URL: `https://YOUR_DOMAIN/auth/callback`

Copy the client ID and generate a client secret.

## 3. Install

```bash
ssh ubuntu@YOUR_DOMAIN
git clone https://github.com/<you>/receipts.git && cd receipts
sudo DOMAIN=YOUR_DOMAIN REPO=https://github.com/<you>/receipts.git bash deploy/ec2-setup.sh
sudo nano /etc/receipts/env      # OAuth id/secret, IRTG_ADMINS, IRTG_GEMINI_API_KEY
sudo systemctl restart receipts
```

For a private repo, use a deploy key or a read-only token in `REPO`. Update later by
re-running the same command.

## 4. The two AI options

Each user chooses in Settings → Your account:

1. **Models provided by us (default).** The server calls Google **Gemini Flash** with our
   key (`IRTG_GEMINI_API_KEY`). It is cheap, fast and has a free tier. If Gemini is rate
   limited or down, the next configured provider is tried (Groq, Bedrock, any
   OpenAI-compatible API). Each user gets `IRTG_DAILY_AI_CALLS` calls per day.
   Optional: run Ollama on the server (CPU, a small model such as `qwen2.5:3b`) and set
   `IRTG_PLATFORM_OLLAMA_URL`. That costs no API money but is slow.
2. **Their own key.** Users paste their own Gemini/Groq/OpenAI/Bedrock key. It is stored
   encrypted, used only for their analyses, and has no platform limit.

**Fully local models** are for people who self-host: run Receipts on your own machine
with Ollama (see [SETUP.md](../SETUP.md)). Then nothing leaves your computer.

Rough cost of option 1: a Receipts explanation is about 4k input and 600 output tokens.
Even on Gemini's paid tier that is a fraction of a cent per analysis. Check current
prices on Google's pricing page before launch.

## 5. What protects us

* **PR code only runs in Docker with gVisor** (`IRTG_SANDBOX_RUNTIME=runsc`): a user-space
  kernel, no network, read-only root, dropped capabilities, CPU/memory/PID limits.
  Local mode and local paths are rejected in public mode.
* **The web process is not in a container with the Docker socket.** It runs as a normal
  systemd service with hardening flags and listens only on 127.0.0.1.
* **Per-user isolation**: every analysis has an owner; other users get 404.
* **Quotas**: `IRTG_DAILY_ANALYSES`, `IRTG_MAX_CONCURRENT_PER_USER`, `IRTG_DAILY_AI_CALLS`.
* **Sessions**: random 256-bit cookie, stored as a SHA-256 hash, HttpOnly, Secure, SameSite=Lax.
  OAuth `state` is checked. API writes need the `X-Receipts` header (CSRF).
* **Secrets**: GitHub tokens and API keys are encrypted with `IRTG_WEB_SECRET_KEY`.
  Back that key up; without it stored tokens cannot be read.
* **Admin-only** (`IRTG_ADMINS`): global settings, audit log, request log, sandbox test,
  clearing history.

## 6. Known limits

* The OAuth `repo` scope is broad (GitHub OAuth apps have no read-only repo scope). A
  GitHub App with per-repo, read-only permissions is the better next step.
* One server. More users means a bigger instance or a job queue with worker machines.
* gVisor reduces kernel attack surface; it is not a formal guarantee. Keep the host patched.

## 7. Operations

```bash
journalctl -u receipts -f              # logs
sudo systemctl restart receipts        # after editing /etc/receipts/env
sudo sqlite3 /var/lib/receipts/web.sqlite3 .dump > backup.sql   # backup (plus the env file)
```
