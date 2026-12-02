# wallet

A small wallet service. Accounts hold a balance in paise, and money moves between them.

Python 3.12 · FastAPI · SQLite · Docker

## Run it

```bash
docker compose up --build
```

The API is at http://localhost:8000. Interactive docs are at http://localhost:8000/docs.

## Test it

```bash
docker compose run --rm --build test
```

## Try it in Postman

With the server running, use **Import** in Postman to load [`postman/wallet.postman_collection.json`](postman/wallet.postman_collection.json). Then right-click the collection, choose **Run collection**, and click **Run**. It runs 10 requests in order: it creates two accounts, deposits, makes a transfer, replays that transfer with the same idempotency key, attempts an overdraw (refused), sends a bad amount, and reads both balances. Each request saves the IDs the next one needs and checks its own response.

## API

All amounts are **whole paise**, a positive integer up to 1,000,000,000 per request. `10.5`, `"100"`, `0` and negative numbers are rejected with `422`.

| Method | Path | Body | Success |
|---|---|---|---|
| `POST` | `/accounts` | – | `201 {"id", "balance": 0}` |
| `GET` | `/accounts/{id}` | – | `200 {"id", "balance"}` |
| `POST` | `/accounts/{id}/deposits` | `{"amount"}` | `200 {"id", "balance"}` |
| `POST` | `/transfers` | `{"from_account", "to_account", "amount"}` | `201 {"id", "from_account", "to_account", "amount"}` |

Errors come back as `{"error": "..."}`:
- `404`: the account doesn't exist.
- `409`: insufficient funds. Nothing moved.
- `400`: a transfer to the same account.
- `422`: bad input, or an idempotency key reused with a different body.

Every `POST` accepts an optional `Idempotency-Key` header.

```bash
A=$(curl -s -XPOST localhost:8000/accounts | jq -r .id)
B=$(curl -s -XPOST localhost:8000/accounts | jq -r .id)
curl -XPOST localhost:8000/accounts/$A/deposits -H 'content-type: application/json' -d '{"amount": 10000}'
curl -XPOST localhost:8000/transfers -H 'content-type: application/json' -H 'Idempotency-Key: abc' \
     -d "{\"from_account\":\"$A\",\"to_account\":\"$B\",\"amount\":2500}"
curl localhost:8000/accounts/$B
```

## How it stays correct

All the logic is in [`app/store.py`](app/store.py); [`app/main.py`](app/main.py) is only the HTTP layer.

- **No negative balances.** The check and the debit are one statement: `UPDATE accounts SET balance = balance - :amt WHERE id = :id AND balance >= :amt`. If no row changed, the transfer is refused. A `CHECK (balance >= 0)` constraint on the table is a second guard.
- **Transfers are atomic.** The debit, the credit and the transfer record share one transaction. Either all of them happen or none do.
- **Concurrency.** Every write opens its transaction with `BEGIN IMMEDIATE`, which takes SQLite's write lock up front. Writers run one at a time, so two transfers can't both read the same "enough money" balance.
- **Idempotency.** The key lookup, the work and saving the response are in the same transaction as the money movement. A crash can't move the money without recording the key. A replay returns the original response with an `Idempotent-Replayed: true` header. A reused key with a different body is rejected. Refused requests (such as `409`) aren't stored, because they changed nothing. A retry checks again, so it can succeed after a top-up.
- **Survives a restart.** SQLite runs in WAL mode on a named Docker volume (`wallet-data`).

## What the tests cover

See [`tests/test_wallet.py`](tests/test_wallet.py) (18 tests):
- Core: a transfer that works, a transfer that's refused (balances unchanged), an exact-balance transfer down to 0, bad amounts, unknown accounts, and a self-transfer.
- Idempotency: the same key twice moves money once; a deposit replays the same way; a reused key with a different body is rejected; a refused request is not cached.
- Concurrency:
  - 16 threads make 800 random transfers between 5 accounts. Total money is unchanged and no balance goes negative.
  - 20 threads race to spend the same 100 paise. Exactly one wins.
  - 20 threads retry with the same key. One transfer happens.
- Persistence: a fresh app on the same DB file sees the earlier balances.

**I checked that the concurrency tests can fail.** I swapped in a racy version of the store (read the balance in Python, then write it back, without `BEGIN IMMEDIATE`). All three concurrency tests failed. I also smoke-tested the real container with curl:
- deposit
- transfer
- the same transfer replayed with its idempotency key
- a refused transfer
- `docker compose restart`, then confirmed the balances were still there

## What I'd change

**Use a ledger instead of a mutable `balance` column.** Each transfer would write two entries (a debit and a credit), and a balance would be the sum of an account's entries, or a cached sum checked against it. That gives a full audit trail. "No money appears or disappears" becomes a query you can run in production at any time, not something a test checks once. It is also the standard double-entry model that finance teams expect.

Other things I'd do with more time:
- Move to Postgres with row-level locks (`SELECT … FOR UPDATE`, locking both accounts in ID order to avoid deadlocks). SQLite's single writer is correct, but it limits throughput.
- Add an expiry to idempotency keys, and scope keys per client.
- Add authentication, and pagination of transfer history.
