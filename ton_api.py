import asyncio
import base64
import logging
from contextlib import asynccontextmanager
from typing import NoReturn
from pip._internal.cli.main import main

try:
    import fastapi as _
    import multipart as _
except ImportError:
    main(["install", "fastapi"])
    main(["install", "python-multipart"])
finally:
    from fastapi import FastAPI, Form

try:
    import pytoniq as _
except ImportError:
    main(["install", "pytoniq"])
finally:
    from pytoniq_core.boc.builder import Builder
    from pytoniq.contract.wallets.wallet import WalletV4R2, Address
    from pytoniq.liteclient.balancer import LiteBalancer

try:
    import uvicorn as _
except ImportError:
    main(["install", "uvicorn"])
finally:
    import uvicorn

from FragmentAPI.utils import from_nano


logging.basicConfig(level=logging.WARNING)
logger = logging.getLogger(__name__)


def get_ref_id(payload: bytes) -> str:
    return payload.split(b"\n\n")[-1].decode()


class TonAPI:
    def __init__(self, trust_level: int = 1) -> None:
        self.queue_task: asyncio.Task | None = None
        self.queue = asyncio.Queue()
        self.provider = LiteBalancer.from_mainnet_config(trust_level=trust_level)
    
    
    async def start_up(self) -> None:
        await self.provider.start_up()
        self.queue_task = asyncio.create_task(self.process_queue())
    
    
    async def close(self) -> None:
        self.queue_task.cancel()
        await self.provider.close_all()
        
    
    async def _get_seqno(self, wallet: WalletV4R2) -> int:
        attempts = 5
        for _ in range(attempts):
            try:
                seqno = await wallet.get_seqno()
                return seqno
            except Exception as exc:
                logger.exception("Error while getting seqno: %s", exc)
                await asyncio.sleep(0.5)
        else:
            raise exc
        
    
    async def _get_transactions(self, wallet: WalletV4R2) -> list:
        attempts = 5
        for _ in range(attempts):
            try:
                transactions = await ton_api.provider.get_transactions(wallet.address, 40)
                return transactions
            except Exception as exc:
                logger.exception("Error while getting transactions: %s", exc)
                await asyncio.sleep(0.5)
        else:
            raise exc
            
            
    async def process_queue(self) -> NoReturn:
        while True:
            batch = []
            futures = []
            seed_phrase = None

            while not self.queue.empty():
                if len(batch) >= 4:
                    break
                destination, nano_amount, payload, seed, future = await self.queue.get()
                seed_phrase = seed
                batch.append((destination, nano_amount, payload))
                futures.append(future)

            if not batch:
                await asyncio.sleep(0.1)
                continue

            try:
                transaction_hash = await self._transfer_process(batch, seed_phrase)
                for future in futures:
                    future.set_result(transaction_hash)
            except Exception as exc:
                for future in futures:
                    future.set_exception(exc)
                logger.exception("Ошибка при обработке пакета переводов: %s", exc)
            finally:
                for _ in batch:
                    self.queue.task_done()


    async def _transfer_process(self, transfers: list[tuple[str, int, str]], seed_phrase: str) -> str | None:
        wallet = await WalletV4R2.from_mnemonic(self.provider, seed_phrase)
        old_seqno = await self._get_seqno(wallet)

        wallet_messages = []
        for destination, nano_amount, payload in transfers:
            message = WalletV4R2.create_wallet_internal_message(
                destination=Address(destination),
                value=nano_amount,
                body=Builder().one_from_boc(payload)
            )
            wallet_messages.append(message)

        await wallet.raw_transfer(msgs=wallet_messages)

        new_seqno = await self._get_seqno(wallet)
        while new_seqno == old_seqno:
            await asyncio.sleep(0.3)
            new_seqno = await self._get_seqno(wallet)

        base64_payload = base64.b64decode(payload)
        target_ref_id = get_ref_id(base64_payload)
        
        transaction_hash = None
        transactions = await self._get_transactions(wallet)
        for transaction in transactions:
            bytes_payload = transaction.in_msg.body.to_boc()
            ref_id = get_ref_id(bytes_payload)
            
            if ref_id == target_ref_id:
                transaction_hash = transaction.in_msg.serialize().hash.hex()
                break
        
        return transaction_hash


    async def transfer(self, destination: str, nano_amount: int, payload: str, seed_phrase: str) -> str | None:
        future = asyncio.Future()
        self.queue.put_nowait((destination, nano_amount, payload, seed_phrase, future))
        
        while not future.done():
            await asyncio.sleep(0.2)
        
        if (exception := future.exception()):
            raise exception
        
        return future.result()


    async def get_balance(self, seed_phrase: str) -> float:
        wallet = await WalletV4R2.from_mnemonic(self.provider, seed_phrase)
        balance = await wallet.get_balance()
        normal_balance = from_nano(balance)
        return normal_balance


ton_api = TonAPI()


@asynccontextmanager
async def lifespan(_):
    await ton_api.start_up()
    logger.warning("API started")
    yield
    await ton_api.close()
    logger.warning("API stopped")


app = FastAPI(lifespan=lifespan)


@app.get("/")
async def root():
    return {"status": "ok"}


@app.post("/transfer")
async def transfer(
    seed_phrase: str = Form(...),
    destination: str = Form(...),
    nano_amount: int = Form(...),
    payload: str = Form(...)
) -> dict:
    logger.warning("Transfer request: %s %s %s %s", seed_phrase, destination, nano_amount, payload)
    try:
        transaction_hash = await ton_api.transfer(destination, nano_amount, payload, seed_phrase)
        logger.info("Transfer result: %s", transaction_hash)
        return {"status": "ok", "transaction_hash": transaction_hash}
    except Exception as exc:
        logger.exception("Error while transfer: %s", exc)
        return {"status": "error", "message": str(exc)}



@app.post("/get_balance")
async def get_balance(seed_phrase: str = Form(...)) -> dict:
    try:
        balance: float = await ton_api.get_balance(seed_phrase)
    except Exception as exc:
        return {"status": "error", "message": str(exc)}
    else:
        return {"status": "ok", "balance": balance}


if __name__ == "__main__":
    uvicorn.run(app="ton_api:app")
