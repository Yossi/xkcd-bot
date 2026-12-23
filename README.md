# xkcd-bot

A private Telegram bot that periodically checks [xkcd](https://xkcd.com/) and sends newly published comics to approved users.
Made almost entirely by AI. Including this README.

The bot sends each comic as one message: the image (when available) with a caption containing the publication date, comic number and linked title together on the first line, followed by spoiler-wrapped alt text and an Explain xkcd link. Telegram displays an attached image above its caption. Images too large to read as inline photos are attached as files instead. The title of #880 links to [3d.xkcd.com](https://3d.xkcd.com/). If that text is too long for a Telegram caption (1024 characters), the image is sent alone and followed by a second message with the text, so the most recent message in the chat always begins with the date, number and title (which is what the chat list previews). If an image cannot be sent, the message includes a 🚨 See main site 🚨 link to the comic in the image's place. None of the links show a preview. It also supports on-demand comic lookup and navigation.

## Features

- Delivers every new xkcd comic to approved users
- Maintains a separate delivery position and navigation cursor for each user
- Protects access with an approve/reject request flow
- Supports pausing and resuming notifications
- Handles animated GIFs and transparent images, sends oversized images as files, and links to incompatible ones
- Alerts the admin about repeated failures, unexpected errors, and users who block the bot

## Commands

### Everyone

| Command | Description |
| --- | --- |
| `/start` or `/help` | Show available commands |
| `/latest` | Send the latest comic |
| `/random` | Send a random comic |
| `/xkcd 927` | Send a specific comic by number |
| `/prev` | Send the comic before the user's last viewed comic |
| `/next` | Send the comic after the user's last viewed comic |
| `/pause` | Pause new-comic notifications |
| `/resume` | Resume notifications and skip comics released while paused |

Comic #404 doesn't exist on xkcd (that's the joke), so the bot makes one up: the title "Not Found", the date 2008-04-01, the text "This comic not found." where the image would be, and "This message intentionally left blank." as the alt text. It is reachable with `/xkcd 404`, `/prev` and `/next`, but `/random` never picks it.

### Admin only

| Command | Description |
| --- | --- |
| `/users` | Review users and approve or remove access (paged, pending requests first) |
| `/status` | Show delivery and bot health status |

New users receive a waiting message. The admin receives an approval request with **Approve** and **Reject** buttons. Until a user is approved, and after they are rejected, their messages are ignored.

## Requirements

- Python 3.15 or Docker
- A Telegram bot token
- A numeric Telegram chat/user ID for the admin

To create a bot and obtain a token, use [@BotFather](https://t.me/BotFather). You can find a numeric Telegram user ID with a bot such as [@userinfobot](https://t.me/userinfobot).

## Configuration

Copy `.env.example` to `.env` and fill in the required values:

```env
BOT_TOKEN=123456:replace-me
ADMIN_CHAT_ID=123456789
```

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `BOT_TOKEN` | Yes | - | Telegram bot token from BotFather |
| `ADMIN_CHAT_ID` | Yes | - | Numeric Telegram user ID of the bot owner |
| `CHECK_INTERVAL_SECONDS` | No | `1800` | Seconds between xkcd checks |
| `STATE_FILE` | No | `/data/state.json` | JSON file used for state and delivery progress |
| `HEARTBEAT_FILE` | No | `/tmp/heartbeat` | File touched after each check cycle |
| `ALERT_AFTER_FAILURES` | No | `3` | Consecutive failures before alerting the admin |
| `INITIAL_BACKFILL` | No | `0` | Comics sent to the admin during the first run |
| `MAIN_SITE_ONLY` | No | - | Comma-separated comic numbers to link instead of downloading |

Example:

```env
CHECK_INTERVAL_SECONDS=1800
ALERT_AFTER_FAILURES=3
INITIAL_BACKFILL=10
MAIN_SITE_ONLY=1110,1608
```

`INITIAL_BACKFILL` applies only to the admin and only once; approved users start at the latest comic when they are approved.

## Run with Docker Compose

The included compose file runs the bot as a persistent container and mounts a host directory for state:

```yaml
volumes:
  - /mnt/tank/apps/xkcd-bot:/data
```

Update that host path if needed, then start the bot:

```sh
docker compose up -d
```

Environment values should be provided by your container platform or in a `.env` file next to `docker-compose.yml`. Do not commit the real `.env` file.

The compose file uses `ghcr.io/yossi/xkcd-bot:latest`. For an independently hosted copy, change the image name to the lowercase GHCR repository for your account or organization.

Logs and container status:

```sh
docker compose logs -f xkcd-bot
docker compose ps
```

### Build locally

```sh
docker build -t xkcd-bot .
docker run --rm \
  -e BOT_TOKEN="123456:replace-me" \
  -e ADMIN_CHAT_ID="123456789" \
  -v "$PWD/data:/data" \
  xkcd-bot
```

The container runs as UID `568`, matching the default `apps` ownership convention used by the compose setup. The mounted `/data` directory must be writable by that UID.

## Run locally

Create a virtual environment and install dependencies:

```sh
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt
```

Set the environment variables and run:

```powershell
$env:BOT_TOKEN="123456:replace-me"
$env:ADMIN_CHAT_ID="123456789"
$env:STATE_FILE="$PWD/state.json"
$env:HEARTBEAT_FILE="$PWD/heartbeat"
.venv/Scripts/python bot.py
```

The bot uses Telegram polling, so stop any other running copy that uses the same bot token; Telegram allows only one active polling instance per token.

## State and delivery behavior

State is stored in `STATE_FILE` as JSON. It includes:

- The latest comic observed by the bot
- Approved, pending, and rejected users
- Per-user pause, active, and delivery status
- The last comic sent to each user
- The last comic each user saw, which `/prev` and `/next` move from. A newly pushed comic moves it only for users who are up to date; someone browsing older comics keeps their place

The state file is updated atomically through a temporary file.

When a comic fetch or delivery fails, the bot keeps delivery progress and retries it on a later check. A comic is marked as delivered after sending succeeds; a blocked bot marks that user's account inactive until they message the bot again. Delivery is at-least-once: if sending fails partway through a comic, the whole comic is sent again on the next check, so a message may occasionally repeat.

## Image handling

A still image is sent as an inline photo only if it fits all of these limits:

- At most 10 MB
- Width plus height at most 10,000 pixels
- Aspect ratio at most 20:1
- Longer side at most 2133 pixels. Telegram scales photos down to roughly 1280 pixels, and shrinking below 60% makes text hard to read

Otherwise it is sent as a file, at full resolution, with the same caption. Images over 50 MB can't be uploaded by a bot and are linked from the xkcd main site.

Animated GIFs are sent as animations. Transparency is flattened onto white because Telegram's dark theme can otherwise render transparent areas as black.

Special or interactive comics (those with a non-image file, with `extra_parts` other than `social_preview`, or listed in `MAIN_SITE_ONLY`) are linked from the xkcd main site, as are images that can't be decoded or that Telegram rejects. `social_preview` is only a crop used for link previews, so it is ignored and never sent. The log records why a comic fell back to the link.

## Testing

Run the end-to-end simulation:

```sh
python tests/test_sim.py
```

The test replaces the Telegram HTTP layer and xkcd responses with mocks, so it does not require network access or a real bot token.

Types are checked with `mypy --strict`:

```sh
pip install -r requirements-dev.txt
mypy --strict bot.py xkcd.py store.py healthcheck.py tests/test_sim.py
```

The GitHub Actions workflow builds the Docker image, type-checks it, runs this simulation inside it, and then publishes the image to GHCR for pushes to `main` and manual runs. Pull requests build and test the image but do not publish it; a PR's image is published only after it is merged.

## Updates and deployment

Dependabot opens weekly pull requests for the Python libraries, the Docker base image, and the GitHub Actions versions. Merging one pushes to `main`, which tests and publishes a new `:latest` image (each image is also tagged with its commit SHA, which can be used to roll back).

Deployment is whatever pulls `:latest` on a schedule. The author's setup is a Dockhand auto-update on a TrueNAS box, so a push reaches the running container a few minutes after the build finishes.

## Healthcheck

The Docker healthcheck passes while `HEARTBEAT_FILE` was updated recently. Its maximum age is three check intervals plus five minutes.

The healthcheck and the bot also have separate failure reporting:

- Docker health becomes unhealthy if check cycles stop
- The bot alerts the admin once after `ALERT_AFTER_FAILURES` consecutive failed checks (xkcd unreachable, or deliveries failing), then sends a recovery message when a check succeeds again

## Project structure

| File | Purpose |
| --- | --- |
| `bot.py` | Telegram handlers, scheduled checks, access control, and configuration |
| `xkcd.py` | xkcd API calls, image validation, retries, and Telegram delivery |
| `store.py` | JSON persistence and per-user delivery state |
| `healthcheck.py` | Docker heartbeat healthcheck |
| `requirements-dev.txt` | Tools used only by CI and local checks (mypy) |
| `Dockerfile` | Container build |
| `docker-compose.yml` | Container deployment example |
| `tests/test_sim.py` | End-to-end simulated test |
| `.github/workflows/docker.yml` | CI: test the image, publish it to GHCR |
| `.github/dependabot.yml` | Weekly dependency update PRs |