# Spotube Local Telegram Bot Fallback

When Spotube's primary plugin and built-in NewPipe YouTube fallback both return no stream, Spotube checks `http://127.0.0.1:8765/resolve`.

## Setup

1. Create a Python virtual environment and install dependencies:
   ```bash
   cd tools/tg_fallback
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt
   ```
2. Copy `.env.example` to `.env` and fill in your `TG_API_ID` and `TG_API_HASH` from https://my.telegram.org.
3. Run the server (first run will prompt for your phone number / Telegram login code):
   ```bash
   python server.py
   ```
