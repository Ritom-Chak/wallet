import os
from typing import Optional

from fastapi import FastAPI, Header, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StrictInt

from app.store import Store, WalletError

# Cap a single operation at 1 crore rupees (10^9 paise). Keeps balances far
# away from SQLite's 64-bit integer limit and catches fat-fingered amounts.
MAX_AMOUNT = 1_000_000_000


class AmountIn(BaseModel):
    # StrictInt: reject 10.5, "100", true. Money is whole paise only.
    amount: StrictInt = Field(gt=0, le=MAX_AMOUNT)


class TransferIn(AmountIn):
    from_account: str
    to_account: str


def create_app(db_path: Optional[str] = None) -> FastAPI:
    store = Store(db_path or os.environ.get("WALLET_DB", "wallet.db"))
    app = FastAPI(title="Wallet")
    app.state.store = store

    @app.exception_handler(WalletError)
    def wallet_error(_: Request, exc: WalletError):
        return JSONResponse(status_code=exc.status_code, content={"error": str(exc)})

    def reply(response: Response, result, status_code=200):
        _, body, replayed = result
        response.status_code = status_code
        if replayed:
            response.headers["Idempotent-Replayed"] = "true"
        return body

    # Endpoints are sync `def`, so FastAPI runs them in a threadpool; each call
    # opens its own SQLite connection.

    @app.post("/accounts", status_code=201)
    def create_account(response: Response, idempotency_key: Optional[str] = Header(None)):
        return reply(response, store.create_account(idempotency_key), 201)

    @app.get("/accounts/{account_id}")
    def get_account(account_id: str):
        return store.get_account(account_id)

    @app.post("/accounts/{account_id}/deposits")
    def deposit(
        account_id: str,
        body: AmountIn,
        response: Response,
        idempotency_key: Optional[str] = Header(None),
    ):
        return reply(response, store.deposit(account_id, body.amount, idempotency_key))

    @app.post("/transfers", status_code=201)
    def transfer(body: TransferIn, response: Response, idempotency_key: Optional[str] = Header(None)):
        result = store.transfer(body.from_account, body.to_account, body.amount, idempotency_key)
        return reply(response, result, 201)

    @app.get("/health")
    def health():
        return {"ok": True}

    return app
