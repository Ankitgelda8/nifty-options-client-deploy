# Client Runbook – Nifty Options Order Executor

## What This System Does

This system automatically places **Nifty options orders** on your Sharekhan account based on signals published daily to a Google Sheet.

- **09:05 IST** – Token refresh + master data download
- **09:15 IST** – Reads signal from Google Sheet → places entry order (BUY CE or BUY PE)
- **15:25 IST** – Places exit order to close the position

---

## Daily Operation

The system runs fully automatically. You don't need to do anything on a daily basis.

### How to check if it ran today

SSH into your VM:
```bash
gcloud compute ssh YOUR_USER@YOUR_VM --zone asia-south1-a --project YOUR_PROJECT
```

Check timers:
```bash
systemctl list-timers | grep nifty
```

Check today's entry log:
```bash
tail -20 ~/nifty_options/logs/entry.log
```

Check today's exit log:
```bash
tail -20 ~/nifty_options/logs/exit.log
```

Check current state (open position, last dates):
```bash
cat ~/nifty_options/state/futures_signal_order_state.json | python3 -m json.tool
```

---

## Troubleshooting

### "Token file not found"
The morning refresh didn't run. Manually refresh:
```bash
cd ~/nifty_options
source .venv/bin/activate
python3 scripts/refresh_token.py
```

### "No master cache found"
Run the morning script manually:
```bash
cd ~/nifty_options
bash scripts/auto_morning.sh
```

### "Entry already executed today"
This is normal — the system is idempotent. It won't place duplicate orders.

### "No open position. Nothing to exit."
Either no entry was made today (NO_TRADE signal) or the position was already closed.

### Timer not firing
Check if timers are enabled:
```bash
sudo systemctl status nifty-options-entry.timer
sudo systemctl status nifty-options-exit.timer
```

Re-enable if needed:
```bash
sudo systemctl enable --now nifty-options-entry.timer
sudo systemctl enable --now nifty-options-exit.timer
```

### Test a dry run (no real orders)
```bash
cd ~/nifty_options
source .venv/bin/activate
python3 -m executor.futures_signal_order_executor --mode entry
# (no --live flag = dry run)
```

---

## Verify Exit Path

Before market close, you can verify the exit path will work:
```bash
cd ~/nifty_options
source .venv/bin/activate
python3 -m executor.verify_exit_path
```

---

## Important Files

| File | Purpose |
|------|---------|
| `cache/sharekhan_token.json` | Today's auth token (refreshed daily) |
| `cache/sharekhan_master_NF_*.json` | Instrument master data |
| `state/futures_signal_order_state.json` | Position tracking + history |
| `logs/entry.log` | Entry order logs |
| `logs/exit.log` | Exit order logs |
| `logs/auto_morning.log` | Morning refresh logs |
| `config/credentials.json` | Google Sheets service account |

---

## Emergency: Manual Order Closure

If the system fails to exit and you have an open position, you must close it manually through:
1. Sharekhan web/app trading portal
2. Or call Sharekhan support

---

## Support

Contact your system administrator for any issues not covered above.
