# Putting the arena online

One small server is enough: 2 CPUs and 4 GB of memory, with Docker installed. You also need a domain whose DNS record points at it. Open ports 80 and 443, and SSH for yourself. Nothing else.

```bash
git clone https://github.com/inboxpraveen/kill-my-agent && cd kill-my-agent
python3 scripts/make_env.py arena.example.com   # your domain
docker compose up -d --build
```

The script writes `.env` with fresh passwords and your operator key, and switches this folder to public mode. Keep a copy of that file somewhere safe. Caddy gets the HTTPS certificate by itself.

To use a real model, fill in the `KMA_MODEL_` lines in `.env` first. Set a hard spending limit at the model provider as well, because `KMA_DAILY_TOKENS` is only as good as the token counts the provider reports.

## What public mode changes

| | On your machine | Public |
|---|---|---|
| Approving refunds | Anyone | Only with the operator key |
| New runs | No limit | 10 a minute per visitor, 30 unfinished at once |
| Database and API ports | Open to your machine | Closed. Only Caddy is reachable |
| Passwords | The defaults in this repo | Yours, set on every start |
| Real model | No total limit | 1,000,000 tokens in 24 hours, unless you change it |
| Backups | None | One a day in `backups/`, kept for two weeks |

## Being the operator

Open the page, press **Operator** at the bottom and enter `KMA_OPERATOR_KEY`. Your browser forgets it when you close the tab. You can then:

- **approve or decline** refunds over the limit
- **finish the payment** on a run that ended `NEEDS_HUMAN`. It asks the provider first and reuses the same key, so it can't pay twice
- **close** a `NEEDS_HUMAN` run that never had a refund
- **hide the text** of a run that is abusive or personal. The steps, amounts and verdict stay public
- **void a break** that wasn't the agent's doing. It stays on the scoreboard, with your reason next to it

## Updating

```bash
git pull && docker compose up -d --build
```

New database files run by themselves before anything else starts. An approved refund that is pending during the update has two minutes, so an update that takes longer can cause a rule 3 break. Void it and say why.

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
