# Nifty Options — Client VM Executor

Trading bot deployed to each client's GCP VM by the Nifty Client Portal.

## What runs on the VM

- **09:05 IST** — Sharekhan token refresh + instrument master cache (`scripts/auto_morning.sh`)
- **09:15 IST** — Read signal from the client's Google Sheet → place entry order
- **15:25 IST** — Exit open position

## Layout

| Path | Purpose |
|------|---------|
| `connector/` | Sharekhan API client |
| `executor/` | Entry/exit order logic |
| `scripts/` | Token refresh, morning prep, systemd wrappers |
| `systemd/` | Timer/service unit templates (rendered at deploy time) |
| `CLIENT_RUNBOOK.md` | Troubleshooting on the VM |

## Configuration

All secrets are injected at deploy time via `/etc/default/nifty-options-order` (never committed):

- `SHAREKHAN_API_KEY`, `SHAREKHAN_SECRET_KEY`
- `SK_LOGIN_ID`, `SK_MEMBER_PWD`, `SK_TOTP_SECRET`
- `FUTURES_SIGNAL_SHEET_ID`
- `GOOGLE_APPLICATION_CREDENTIALS` → `config/credentials.json` (per-client service account, written on VM only)

## Local operator tools

Signal publishing from a master sheet, client registry, and multi-VM monitoring are **not** part of this repo. Run those from your private operator workspace.