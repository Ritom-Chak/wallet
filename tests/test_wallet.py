import random
import threading

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.store import InsufficientFunds, Store


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "wallet.db")


@pytest.fixture
def client(db_path):
    return TestClient(create_app(db_path))


def new_account(client, balance=0):
    acc = client.post("/accounts").json()
    if balance:
        client.post(f"/accounts/{acc['id']}/deposits", json={"amount": balance})
    return acc["id"]


def balance(client, account_id):
    return client.get(f"/accounts/{account_id}").json()["balance"]


# ---- core --------------------------------------------------------------


def test_transfer_that_works(client):
    a = new_account(client, 10_000)
    b = new_account(client)

    r = client.post("/transfers", json={"from_account": a, "to_account": b, "amount": 2_500})

    assert r.status_code == 201
    assert balance(client, a) == 7_500
    assert balance(client, b) == 2_500


def test_transfer_refused_when_it_would_go_below_zero(client):
    a = new_account(client, 1_000)
    b = new_account(client)

    r = client.post("/transfers", json={"from_account": a, "to_account": b, "amount": 1_001})

    assert r.status_code == 409
    assert r.json() == {"error": "insufficient funds"}
    # Nothing moved.
    assert balance(client, a) == 1_000
    assert balance(client, b) == 0


def test_transfer_of_exact_balance_leaves_zero(client):
    a = new_account(client, 1_000)
    b = new_account(client)
    r = client.post("/transfers", json={"from_account": a, "to_account": b, "amount": 1_000})
    assert r.status_code == 201
    assert balance(client, a) == 0


@pytest.mark.parametrize("amount", [0, -5, 10.5, "100", True, None])
def test_bad_amounts_rejected(client, amount):
    a = new_account(client, 1_000)
    b = new_account(client)
    r = client.post("/transfers", json={"from_account": a, "to_account": b, "amount": amount})
    assert r.status_code == 422
    r = client.post(f"/accounts/{a}/deposits", json={"amount": amount})
    assert r.status_code == 422
    assert balance(client, a) == 1_000


def test_unknown_accounts_and_self_transfer(client):
    a = new_account(client, 1_000)
    assert client.get("/accounts/nope").status_code == 404
    assert client.post("/accounts/nope/deposits", json={"amount": 1}).status_code == 404
    r = client.post("/transfers", json={"from_account": a, "to_account": "nope", "amount": 1})
    assert r.status_code == 404
    r = client.post("/transfers", json={"from_account": "nope", "to_account": a, "amount": 1})
    assert r.status_code == 404
    r = client.post("/transfers", json={"from_account": a, "to_account": a, "amount": 1})
    assert r.status_code == 400
    assert balance(client, a) == 1_000


# ---- stretch: idempotency ------------------------------------------------


def test_same_idempotency_key_moves_money_once(client):
    a = new_account(client, 10_000)
    b = new_account(client)
    body = {"from_account": a, "to_account": b, "amount": 1_000}
    headers = {"Idempotency-Key": "txn-123"}

    first = client.post("/transfers", json=body, headers=headers)
    second = client.post("/transfers", json=body, headers=headers)

    assert first.status_code == second.status_code == 201
    assert first.json() == second.json()  # same transfer id
    assert second.headers["Idempotent-Replayed"] == "true"
    assert balance(client, a) == 9_000
    assert balance(client, b) == 1_000


def test_idempotent_deposit(client):
    a = new_account(client)
    for _ in range(3):
        client.post(f"/accounts/{a}/deposits", json={"amount": 500}, headers={"Idempotency-Key": "dep-1"})
    assert balance(client, a) == 500


def test_idempotency_key_reused_with_different_body_is_rejected(client):
    a = new_account(client, 10_000)
    b = new_account(client)
    headers = {"Idempotency-Key": "k"}
    client.post("/transfers", json={"from_account": a, "to_account": b, "amount": 100}, headers=headers)
    r = client.post("/transfers", json={"from_account": a, "to_account": b, "amount": 999}, headers=headers)
    assert r.status_code == 422
    assert balance(client, a) == 9_900


def test_refused_request_is_not_cached_under_its_key(client):
    """A refused transfer changed nothing, so a retry after topping up should go through."""
    a = new_account(client, 100)
    b = new_account(client)
    body = {"from_account": a, "to_account": b, "amount": 500}
    headers = {"Idempotency-Key": "retry-me"}
    assert client.post("/transfers", json=body, headers=headers).status_code == 409
    client.post(f"/accounts/{a}/deposits", json={"amount": 400})
    assert client.post("/transfers", json=body, headers=headers).status_code == 201
    assert balance(client, a) == 0


# ---- stretch: concurrency -----------------------------------------------


def run_threads(n, target):
    barrier = threading.Barrier(n)
    errors = []

    def wrapped(i):
        barrier.wait()  # release them all at once
        try:
            target(i)
        except Exception as e:  # surface crashes, not just wrong totals
            errors.append(e)

    threads = [threading.Thread(target=wrapped, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return errors


def test_concurrent_transfers_conserve_money(db_path):
    store = Store(db_path)
    accounts = [store.create_account()[1]["id"] for _ in range(5)]
    for acc in accounts:
        store.deposit(acc, 1_000)
    start_total = store.total_balance()
    assert start_total == 5_000

    def worker(i):
        rng = random.Random(i)
        for _ in range(50):
            src, dst = rng.sample(accounts, 2)
            try:
                store.transfer(src, dst, rng.randint(1, 400))
            except InsufficientFunds:
                pass  # expected under contention; must not move money

    errors = run_threads(16, worker)

    assert errors == []
    assert store.total_balance() == start_total
    assert all(store.get_account(a)["balance"] >= 0 for a in accounts)


def test_concurrent_overdraw_only_one_wins(db_path):
    store = Store(db_path)
    src = store.create_account()[1]["id"]
    dst = store.create_account()[1]["id"]
    store.deposit(src, 100)
    wins = []

    def worker(_):
        try:
            store.transfer(src, dst, 100)
            wins.append(1)
        except InsufficientFunds:
            pass

    assert run_threads(20, worker) == []
    assert len(wins) == 1
    assert store.get_account(src)["balance"] == 0
    assert store.get_account(dst)["balance"] == 100


def test_concurrent_retries_with_same_key_apply_once(db_path):
    store = Store(db_path)
    src = store.create_account()[1]["id"]
    dst = store.create_account()[1]["id"]
    store.deposit(src, 10_000)
    results = []

    def worker(_):
        results.append(store.transfer(src, dst, 100, idempotency_key="same")[1]["id"])

    assert run_threads(20, worker) == []
    assert len(set(results)) == 1
    assert store.get_account(dst)["balance"] == 100


# ---- stretch: persistence -----------------------------------------------


def test_data_survives_restart(db_path):
    first = TestClient(create_app(db_path))
    a = new_account(first, 4_200)
    del first

    restarted = TestClient(create_app(db_path))
    assert balance(restarted, a) == 4_200
