"""Run both bots in one Railway service, with a shared data directory."""
import os
import signal
import socket
import subprocess
import sys
import time

children = []
stopping = False


def stop(signum=None, frame=None):
    global stopping
    stopping = True
    for child in children:
        if child.poll() is None:
            child.terminate()


def main():
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    # Complete schema migrations before either process opens the shared database.
    import bot
    from storage import SettingsStore
    admins = bot._parse_allowed_user_ids(os.getenv("BOT_ADMIN_IDS", ""))
    if not admins:
        first = next((int(x.strip()) for x in os.getenv("ALLOWED_USER_IDS", "").split(",")
                      if x.strip().isdigit() and int(x.strip()) > 0), None)
        admins = {first} if first else set()
    store = SettingsStore(str(bot.DATABASE_PATH), initial_user_ids=bot.ALLOWED_USER_IDS,
                          admin_user_ids=admins)
    store.close()
    if not os.getenv("TELEGRAM_API_ID", "").strip() or not os.getenv("TELEGRAM_API_HASH", "").strip():
        raise SystemExit("Set TELEGRAM_API_ID and TELEGRAM_API_HASH for the local Bot API server.")
    os.makedirs("/tmp/telegram-api", exist_ok=True)
    api = subprocess.Popen([
        "telegram-bot-api", "--local", "--http-ip-address=127.0.0.1",
        "--http-port=8081", "--dir=/tmp/telegram-api", "--verbosity=0",
    ])
    children.append(api)
    try:
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline and api.poll() is None and not stopping:
            try:
                with socket.create_connection(("127.0.0.1", 8081), timeout=1):
                    break
            except OSError:
                time.sleep(0.5)
        else:
            raise RuntimeError("Local Telegram Bot API did not start.")
        children.append(subprocess.Popen([sys.executable, "bot.py"]))
    except BaseException:
        stop()
        api.wait(timeout=10)
        raise
    if os.getenv("ANYVOICE_BOT_TOKEN", "").strip():
        children.append(subprocess.Popen([sys.executable, "anyvoice.py"]))
    else:
        print("AnyVoice disabled: set ANYVOICE_BOT_TOKEN to enable it.", flush=True)
    try:
        while not stopping:
            for child in children:
                if child.poll() is not None:
                    print(f"Bot process exited with status {child.returncode}", flush=True)
                    return 1
            time.sleep(0.5)
        return 0
    finally:
        stop()
        for child in children:
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


if __name__ == "__main__":
    sys.exit(main())
