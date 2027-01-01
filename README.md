# chatters_council

Standalone multi-agent Telegram group chat council that coordinates LLM personas for debates, consensus voting, token telemetry, and paper or webhook trade execution. Runs on the owner's own machine as a self-hosted service.

## Setup

1. Install dependencies:
   ```bash
   python3 -m venv venv
   ./venv/bin/pip install -r requirements.txt
   ```
2. Copy `.env.example` to `.env` and configure your Telegram bot tokens, `GROUP_CHAT_ID`, `ADMIN_USER_IDS`, and `OPENROUTER_API_KEY`.
3. `EXECUTION_MODE` defaults to `paper` (local `data/paper_wallet.json`, no external daemon required). Set `EXECUTION_MODE=webhook` and `EXECUTION_WEBHOOK_URL` only if forwarding trades to an external executor.

## Running on Your Machine (Self-Hosted Server)

Start the supervised local server (`server.py` with explicit lifecycle FSM and automatic crash recovery):
```bash
./start.sh
```

Install as a persistent background service on Linux (`systemd --user`) or macOS (`launchd`):
```bash
./install_service.sh
./install_service.sh --status
./install_service.sh --uninstall
```

On Linux, keep the user service running after logout:
```bash
loginctl enable-linger "$USER"
```

Check local health status (bound to `127.0.0.1` only, default port `8082`):
```bash
curl http://127.0.0.1:8082/health
```

## Core Commands

- `/menu` or `/help`: Show council commands.
- `/debate <topic>`: Run a multi-agent debate.
- `/vote <proposal>`: Run a structured consensus vote.
- `/status`: Show active council bots, mode, open positions, and vault status.
- `/stop` or `/cancel`: Halt active runs or autopilot loops.

## Tests

```bash
pytest -q tests/
```
