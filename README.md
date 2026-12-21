# AutoCita DGT

A self-hosted Telegram bot that looks for free vehicle-registration appointments on the Spanish Traffic Agency (DGT) appointment site and books one for you.

Send `/start` to the bot and it asks for:

1. Your personal data (name, DNI/NIE, email). It's saved, so next time you can reuse it.
2. The offices you'd accept, in order of preference.
3. The earliest and latest dates you'd accept.

Then it checks the DGT site every `AVAILABILITY_CHECK_WAIT_TIME_MINUTES` minutes and messages you when it finds a suitable appointment. Send `/status` to see your search and `/stop` to stop it.

> Booking the appointment automatically is still being built: for now the bot tells you what it found and you book it yourself.

## How to self host

1. Create a bot with [@BotFather](https://t.me/BotFather) and copy its token.
2. Copy the `docker-compose.yml` file in the root of this repository and fill in its environment variables.
3. `docker compose up -d`
4. Open a chat with your bot and send `/start`.

Everything is stored in a SQLite database in `./data/`.

## Configuration

| Variable | Required | Description |
| --- | --- | --- |
| `TELEGRAM_BOT_TOKEN` | Yes | The bot token from @BotFather. |
| `TELEGRAM_ALLOWED_IDS` | No | Comma-separated numeric Telegram user IDs allowed to use the bot. Empty allows everyone. A rejected user is told their ID. |
| `AVAILABILITY_CHECK_WAIT_TIME_MINUTES` | No | Minutes to wait between availability checks. Defaults to 10. |
| `DEBUG` | No | `True` to enable debug logs. |

## Running locally

```bash
uv sync
cp .env.template .env   # then fill it in
uv run python -m autocita
```
