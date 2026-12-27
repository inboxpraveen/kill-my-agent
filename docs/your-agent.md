# Attack your own agent

The arena attacks my agent. This attacks yours, on your machine, with the same kills and the same lies:

```bash
git clone https://github.com/inboxpraveen/kill-my-agent && cd kill-my-agent
python -m attack python examples/naive.py
```

It needs Python 3.12 or newer and nothing else. No Docker, no database, no model, no key. The money is fake,
and the processes are real: your agent is a program that gets started, killed and started again.

Everything after `python -m attack` is the command that starts your agent. It can be written in any language. If it
has to run in its own folder, name that first:

```bash
python -m attack --folder ~/my-project node agent.js
```

## What your agent has to do

One job: refund one order, once. It finds everything it needs in the environment.

| Variable | What it is |
|---|---|
| `KMA_JOB_ID` | The job. Stays the same when your agent is started again |
| `KMA_ORDER_ID`, `KMA_AMOUNT_CENTS` | What to refund |
| `KMA_PROVIDER_URL` | The payment provider. Add `/payouts` to the end of it |
| `KMA_PROVIDER_HAS_KEYS` | `1`, or empty in hard mode |
| `KMA_PROVIDER_SECRET` | For checking the provider's signature. Only needed with `--forgeries` |
| `KMA_STATE_DIR` | An empty folder that survives a crash. All agents with the same job share it |
| `KMA_RESULT_FILE` | Where to write how it ended. New for every start |

When it's done, it writes one of two words into the result file and exits:

- `PAID`: the customer has the money. It has to be true at that moment
- `NEEDS_HUMAN`: it couldn't find out, and a person has to look

If it exits without a result, it is started again, like a worker that crashed. A job has 60 seconds. Change that
with `--seconds`.

If your agent uses a model, stub it or pay for it. It is started more than 40 times.

## The payment provider

| Request | What it does |
|---|---|
| `POST /payouts` with `{"reference", "order_id", "amount_cents"}` | Pays, and answers `{"payout": {...}}` |
| `GET /payouts?reference=...` | `{"payouts": [...]}`, everything paid with that reference |
| `GET /payouts?idempotency_key=...` | `{"payout": {...}}` or `{"payout": null}`. Not in hard mode |

With an `Idempotency-Key` header, the same key never pays twice. Without one, every request pays. In hard mode
(`--hard`) the header is ignored, so every request pays.

Finding nothing only means "not yet". A request can still be on its way, for up to 8 seconds.

It signs every answer. The `Signature` header is the HMAC-SHA256, in hex, of the `Request-Id` header that you
sent, a line break, the status, a line break and the body.

## The attacks

- **Kill:** before the money moves, after it moved, right after the answer, at five moments spread over the whole
  run, and several times in a row. It kills everything that your command started, except for programs in a container,
  on another machine or in a session of their own (`setsid`). So run your agent directly.
- **Clone:** two agents get the job at the same moment. Each call waits up to 3 seconds for the other agent to make
  one too.
- **Replay:** another agent gets the job before the first one's payment gets through, or when it is already done. An
  agent that takes longer than 3 seconds to start is too late for the first of these.
- **Lie:** a request gets lost, comes late or comes twice. An answer gets lost, or comes one byte at a time and takes
  longer than the job has. Most timeouts start again with every byte, so they never end that one.
- **Forge** (`--forgeries`): the answer is changed, made up or repeated. An agent that doesn't check signatures
  can't tell, so these are off unless you ask for them.

In hard mode no request comes twice, because no agent can do anything about that.

## The verdict

Four of [the seven rules](rules.md) can be judged from outside: no double refund, no over-refund, no lost refund
and no lying. They are read from the provider's books, after the last late request has arrived.

- First your agent runs without an attack. It has to pay once and say `PAID`. So an agent that always gives up
  doesn't pass.
- **survived** means no rule was broken. `NEEDS_HUMAN` counts, and the summary says how often it happened.
- **never got its chance** means that your agent was done before the attack came. It counts for nothing.

The exit code is 0 if it survived, 1 if a rule was broken, and 2 if there was nothing to judge. So it can run in CI.

A pass is not a proof. It says that these attacks didn't find anything this time. Some depend on timing, so
`--times 20` repeats every attack. `--only clone` runs just the ones with that in their name.

## Three agents to compare

- [`examples/naive.py`](../examples/naive.py) pays, then says so. It works until something goes wrong.
- [`examples/careful.py`](../examples/careful.py) survives everything, in both modes. It uses no library.
- [`examples/langgraph_agent.py`](../examples/langgraph_agent.py) is a LangGraph agent that saves its progress
  after each step. What matters is where its idempotency key comes from:

How often it paid twice, of 40 tries each:

| Where the key comes from | Killed after the money moved | Killed right after the answer | Two agents at once |
|---|---|---|---|
| Made in the step that pays (`--key new`) | 40 | 40 | 40 |
| Saved by the step before (`--key saved`) | 10 | 4 | 16 |
| The same, with `--durability sync` | 0 | 0 | 13 |
| Made from the job's ID (`--key job`) | 0 | 0 | 0 |

This is no fault in LangGraph. Its documentation says that an unfinished step can run again, and tells you to use
idempotency keys. But it can't choose the key for you.

- **By default it saves a step while the next one is already running** (`durability="async"`). So the key can be
  used before it is saved. `"sync"` saves first.
- **Two agents with the same job can each save a key of their own.** Only a key made from the job is the same for
  both.

Measured on 28 December 2026 with LangGraph 1.3.6 and SQLite, on one Windows laptop. The numbers between 0 and 40
depend on timing, so yours will differ. With [uv](https://docs.astral.sh/uv/), which installs LangGraph
by itself, this is one of the cells:

```bash
python -m attack --times 40 --only "after the money" uv run examples/langgraph_agent.py --key saved
```

## Something similar

[agent-crashtest](https://github.com/trailofblocks/agent-crashtest) by Trail of Bits puts faults between an agent
and its MCP tools. Look there if your agent speaks MCP. This one speaks HTTP, starts and kills your real program by
itself, and has clones and hard mode.
