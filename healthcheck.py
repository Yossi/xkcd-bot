"""Docker healthcheck: healthy if a check cycle has finished recently.

bot.py touches HEARTBEAT_FILE after every check cycle (successful or not),
so a stale file means the event loop has hung or the scheduler has died.
"""
import os
import sys
import time

path = os.environ.get("HEARTBEAT_FILE", "/tmp/heartbeat")
interval = int(os.environ.get("CHECK_INTERVAL_SECONDS", "1800"))
max_age = 3 * interval + 300

try:
    age = time.time() - os.path.getmtime(path)
except OSError:
    sys.exit(1)  # no heartbeat yet
sys.exit(0 if age < max_age else 1)
