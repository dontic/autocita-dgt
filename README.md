# AutoCita DGT

A self-hosted Telegram bot that looks for free vehicle-registration appointments on the Spanish Traffic Agency (DGT) appointment site and books one for you.

Send `/start` to the bot and it asks for:

1. Your personal data (name, DNI/NIE, email). It's saved, so next time you can reuse it.
2. The offices you'd accept, in order of preference.
3. The earliest and latest dates you'd accept.
4. If you already have an appointment (the bot asks if it doesn't know about one), how a new one should beat it: a more preferred office, an earlier date, or both.

Then it checks the DGT site every `AVAILABILITY_CHECK_WAIT_TIME_MINUTES` minutes and, when it finds a suitable appointment, books it for you (replacing your current one if you have one) and tells you. Send `/status` to see your search and `/stop` to stop it.

## Deployment

The bot runs as a single Docker container. It uses long polling, so it needs outbound internet access but no open ports, domain or HTTPS certificate. Images for `linux/amd64` and `linux/arm64` (e.g. a Raspberry Pi) are published on Docker Hub as [`dontic/autocita-dgt`](https://hub.docker.com/r/dontic/autocita-dgt).

### Docker Compose (recommended)

1. Create a bot with [@BotFather](https://t.me/BotFather) and copy its token.
2. Find your numeric Telegram user ID (e.g. with [@userinfobot](https://t.me/userinfobot)), so you can restrict the bot to yourself. If you leave `TELEGRAM_ALLOWED_IDS` empty, anyone who finds the bot can use it; a rejected user is told their ID, so you can also get it by messaging the bot once.
3. Download [`docker-compose.yml`](docker-compose.yml) into an empty folder and fill in its environment variables (see [Configuration](#configuration)). If you'd rather keep the token out of the compose file, copy [`.env.template`](.env.template) to `.env` next to it, fill that in and use `env_file: .env` instead of the `environment` section.
4. Start it:

   ```bash
   docker compose up -d
   docker compose logs -f   # check it started
   ```

5. Open a chat with your bot and send `/start`.

### Docker CLI

```bash
docker run -d --name autocita-dgt --restart unless-stopped \
  -v "$PWD/data:/app/data" \
  -e TELEGRAM_BOT_TOKEN=<your_bot_token> \
  -e TELEGRAM_ALLOWED_IDS=<your_user_id> \
  dontic/autocita-dgt:latest
```

### Data and backups

Everything (personal data, searches, booked appointments) is stored in a SQLite database at `./data/autocita.db`. Back up that folder to keep it; deleting it resets the bot. Searches in progress resume automatically when the container restarts.

### Updating

```bash
docker compose pull
docker compose up -d
```

Images are tagged `latest`, the exact version (`1.2.3`), the minor version (`1.2`) and the major version (`1`). Pin one of the version tags in `docker-compose.yml` if you'd rather not get every release automatically.

### Building the image yourself

```bash
docker build -t autocita-dgt .
```

Then use `image: autocita-dgt` in `docker-compose.yml`.

### Things to keep in mind

- Run a single instance per IP address and don't lower `AVAILABILITY_CHECK_WAIT_TIME_MINUTES` too much: the DGT site temporarily blocks IPs that send many requests in a short time.
- The DGT allows one pending appointment per person (and seemingly per email). When the bot finds a better slot it cancels your current appointment only if the DGT refuses the new one because of it.

### Publishing a release (maintainers)

The [`Build Docker image`](.github/workflows/build-docker.yml) workflow builds the image for amd64 and arm64 and pushes it to Docker Hub when a numeric semver tag is pushed:

```bash
git tag 1.2.3
git push origin 1.2.3
```

It needs the repository secrets `DOCKER_USERNAME` and `DOCKER_PASSWORD` (a Docker Hub access token with Read & Write scope). Pull requests into `main` that touch the image build it without pushing, and the workflow can also be run by hand from the Actions tab.

## Configuration

| Variable | Required | Description |
| --- | --- | --- |
| `TELEGRAM_BOT_TOKEN` | Yes | The bot token from @BotFather. |
| `TELEGRAM_ALLOWED_IDS` | No (recommended) | Comma-separated numeric Telegram user IDs allowed to use the bot. Empty allows everyone. A rejected user is told their ID. |
| `AVAILABILITY_CHECK_WAIT_TIME_MINUTES` | No | Minutes to wait between availability checks. Defaults to 10. |
| `DEBUG` | No | `True` to enable debug logs. |

## Running locally

```bash
uv sync
cp .env.template .env   # then fill it in
uv run python -m autocita
```
