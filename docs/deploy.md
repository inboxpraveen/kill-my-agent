# Putting the arena online

One small server is enough: 1 CPU, 2 GB of memory and 40 GB of disk, with Docker installed. You also need a domain with an A record that points at it. Leave out an AAAA record, because the arena only listens on IPv4. Open ports 80 and 443, and SSH for yourself. Nothing else.

```bash
git clone https://github.com/inboxpraveen/kill-my-agent && cd kill-my-agent
python3 scripts/make_env.py arena.example.com   # your domain
docker compose up -d --build
```

The script writes `.env` with fresh passwords and your operator key, and switches this folder to public mode. Keep a copy of that file somewhere safe. Caddy gets the HTTPS certificate by itself.

Start without a real model. Killing workers and being the model both work without one. To add one later, fill in the `KMA_MODEL_` lines in `.env`. One visitor sending 10 runs a minute can use up a day's tokens in minutes, and every normal run then ends `NEEDS_HUMAN` until some of the 24 hours have passed. Set a hard spending limit at the model provider as well, because `KMA_DAILY_TOKENS` is only as good as the token counts the provider reports.

## What public mode changes

| | On your machine | Public |
|---|---|---|
| Approving refunds | Anyone | Only with the operator key |
| New runs | No limit | 10 a minute and 300 a day per visitor, 60 waiting or running at once |
| Size of the database | No limit | New runs are refused from 2 GB on. Raise `KMA_MAX_DATABASE_GB` in `.env` if the disk has room |
| Database and API ports | Open to your machine | Closed. Only Caddy is reachable |
| Passwords | The defaults in this repo | Yours |
| Real model | No total limit | 1,000,000 tokens in 24 hours, unless you change it |
| Backups | None | One a day in `backups/`, kept for two weeks |

## Being the operator

Open the page, press **Operator** at the bottom and enter `KMA_OPERATOR_KEY`. Your browser forgets it when you close the tab. You can then:

- **approve or decline** refunds over the limit. With 50 approved ones on their way, it asks you to wait a minute
- **finish the payment** on a run that ended `NEEDS_HUMAN`. It asks the provider first and reuses the same key, so it can't pay twice. In hard mode there is no key, so it only looks whether the money moved after all
- **close** a `NEEDS_HUMAN` run that never had a refund
- **hide the text** of a run that is abusive or personal, and with it the note on its order in every other run. The steps, amounts and verdict stay public
- **void a break** that wasn't the agent's doing. It stays on the scoreboard, with your reason next to it

## Changing a password

Edit `.env` and run `docker compose up -d`. The exception is `KMA_DB_PASSWORD`, which Postgres only reads when it creates the database. Change that one by hand first, and then in `.env`:

```bash
docker compose exec db psql -U postgres -c "\password"
```

For the same reason, don't switch a folder that already ran locally to public mode. Start from a fresh clone.

## Updating

```bash
git pull && docker compose build && docker compose stop api workers referee provider && docker compose up -d
```

If a new version needs a setting that your `.env` doesn't have yet, this stops at once and names it. Add a line with a long random text and run it again. v0.3 needs `KMA_PROVIDER_SECRET`.

New database files run by themselves before anything else starts. The old programs may not fit the new database, so they have to stop first. An approved refund that is pending during the update has two minutes, so an update that takes longer can cause a rule 3 break. Void it and say why.

## Backups

They are on the same server, so copy them somewhere else too. To restore one into an empty database:

```bash
docker compose stop api workers provider referee
docker compose exec db dropdb -U postgres kma
docker compose exec db createdb -U postgres kma
docker compose exec -T db pg_restore -U postgres -d kma < backups/kma-2026-01-31-0300.dump
docker compose up -d
```

A backup is older than the last payout. Anything that happened after it is gone from every book, the provider's included.
