# Security

## Threat model

Receipts **executes the code in a pull request**. Treat every PR as hostile.

| Where it runs | Protection |
|---|---|
| GitHub Actions (`.github/workflows/receipts.yml`) | `pull_request` trigger: read-only token, no secrets for fork PRs, ephemeral runner. Comments are posted by a separate `workflow_run` job that never runs PR code and verifies the PR head SHA before posting. |
| Docker (`Dockerfile`, `docker-compose.yml`) | `--network none`, non-root user, memory/CPU limits. Only the checkout is mounted. |
| Your laptop (`receipts check`, subprocess backend) | **No isolation.** Only run on PRs you would be willing to run yourself, or use the Docker backend. |

Do **not** use `pull_request_target` with Receipts: it gives PR code a write token.
GitHub also disables it by default for public repositories from 2026-11-02.

Report text is PR-controlled. The markdown renderer escapes HTML, backticks, table
pipes and `@`-mentions before anything reaches a comment.

Known limits: the subprocess backend is not a sandbox; Docker is not a VM boundary
(gVisor `--runtime=runsc` is the recommended upgrade for high-risk use).

## Reporting a vulnerability

Please use GitHub's private vulnerability reporting ("Security" tab, "Report a
vulnerability"). Do not open a public issue. We aim to reply within 7 days.
