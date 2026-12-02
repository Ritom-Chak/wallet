"""Storage and money-moving logic. No HTTP in here, so tests can drive it directly.

Every write runs inside `BEGIN IMMEDIATE`, which takes SQLite's write lock up
front. Writers are therefore serialised, and the balance check and the debit
happen in one statement (`UPDATE ... WHERE balance >= amount`), so two
concurrent transfers can never both see the same "enough money" balance.
"""

import hashlib
import json
import sqlite3
import uuid
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id         TEXT PRIMARY KEY,
    balance    INTEGER NOT NULL DEFAULT 0 CHECK (balance >= 0),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
CREATE TABLE IF NOT EXISTS transfers (
    id           TEXT PRIMARY KEY,
    from_account TEXT NOT NULL REFERENCES accounts(id),
    to_account   TEXT NOT NULL REFERENCES accounts(id),
    amount       INTEGER NOT NULL CHECK (amount > 0),
    created_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
CREATE TABLE IF NOT EXISTS idempotency_keys (
    key          TEXT PRIMARY KEY,
    request_hash TEXT NOT NULL,
    status_code  INTEGER NOT NULL,
    response     TEXT NOT NULL
);
"""


class WalletError(Exception):
    status_code = 400


class NotFound(WalletError):
    status_code = 404


class InsufficientFunds(WalletError):
    status_code = 409


class IdempotencyConflict(WalletError):
    """Same Idempotency-Key reused with a different request body."""

    status_code = 422


class Store:
    def __init__(self, path: str):
        self.path = path
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        # One connection per operation: sqlite3 connections are not meant to be
        # shared across threads, and opening one is cheap.
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    @contextmanager
    def _write_tx(self):
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    # ---- idempotency -----------------------------------------------------

    def _idempotent(self, key, op, payload, fn):
        """Run fn(conn) once per key. A replay returns the stored response.

        The key lookup, the work, and saving the response share one
        transaction, so a crash can't leave the money moved but the key
        unrecorded (or the other way round). Only successes are stored: a
        refused request changed nothing, so retrying it simply re-checks.
        """
        with self._write_tx() as conn:
            if key is None:
                return 200, fn(conn), False
            request_hash = hashlib.sha256(
                json.dumps([op, payload], sort_keys=True).encode()
            ).hexdigest()
            row = conn.execute(
                "SELECT request_hash, status_code, response FROM idempotency_keys WHERE key = ?",
                (key,),
            ).fetchone()
            if row:
                if row["request_hash"] != request_hash:
                    raise IdempotencyConflict(
                        "Idempotency-Key was already used with a different request"
                    )
                return row["status_code"], json.loads(row["response"]), True
            result = fn(conn)
            conn.execute(
                "INSERT INTO idempotency_keys (key, request_hash, status_code, response) VALUES (?, ?, ?, ?)",
                (key, request_hash, 200, json.dumps(result)),
            )
            return 200, result, False

    # ---- operations ------------------------------------------------------

    def create_account(self, idempotency_key=None):
        def work(conn):
            account_id = str(uuid.uuid4())
            conn.execute("INSERT INTO accounts (id) VALUES (?)", (account_id,))
            return {"id": account_id, "balance": 0}

        return self._idempotent(idempotency_key, "create_account", {}, work)

    def deposit(self, account_id: str, amount: int, idempotency_key=None):
        def work(conn):
            cur = conn.execute(
                "UPDATE accounts SET balance = balance + ? WHERE id = ?",
                (amount, account_id),
            )
            if cur.rowcount == 0:
                raise NotFound(f"account {account_id} not found")
            return _account(conn, account_id)

        payload = {"account_id": account_id, "amount": amount}
        return self._idempotent(idempotency_key, "deposit", payload, work)

    def transfer(self, from_id: str, to_id: str, amount: int, idempotency_key=None):
        if from_id == to_id:
            raise WalletError("cannot transfer to the same account")

        def work(conn):
            if not _exists(conn, to_id):
                raise NotFound(f"account {to_id} not found")
            # Check and debit in one statement: the row only changes if the
            # money is there.
            cur = conn.execute(
                "UPDATE accounts SET balance = balance - ? WHERE id = ? AND balance >= ?",
                (amount, from_id, amount),
            )
            if cur.rowcount == 0:
                if not _exists(conn, from_id):
                    raise NotFound(f"account {from_id} not found")
                raise InsufficientFunds("insufficient funds")
            conn.execute(
                "UPDATE accounts SET balance = balance + ? WHERE id = ?",
                (amount, to_id),
            )
            transfer_id = str(uuid.uuid4())
            conn.execute(
                "INSERT INTO transfers (id, from_account, to_account, amount) VALUES (?, ?, ?, ?)",
                (transfer_id, from_id, to_id, amount),
            )
            return {
                "id": transfer_id,
                "from_account": from_id,
                "to_account": to_id,
                "amount": amount,
            }

        payload = {"from": from_id, "to": to_id, "amount": amount}
        return self._idempotent(idempotency_key, "transfer", payload, work)

    def get_account(self, account_id: str):
        conn = self._connect()
        try:
            if not _exists(conn, account_id):
                raise NotFound(f"account {account_id} not found")
            return _account(conn, account_id)
        finally:
            conn.close()

    def total_balance(self) -> int:
        conn = self._connect()
        try:
            return conn.execute("SELECT COALESCE(SUM(balance), 0) FROM accounts").fetchone()[0]
        finally:
            conn.close()


def _exists(conn, account_id) -> bool:
    return conn.execute("SELECT 1 FROM accounts WHERE id = ?", (account_id,)).fetchone() is not None


def _account(conn, account_id):
    row = conn.execute("SELECT id, balance FROM accounts WHERE id = ?", (account_id,)).fetchone()
    return {"id": row["id"], "balance": row["balance"]}
