from typing import Literal
import base64
from pytoniq_core.boc.builder import Builder

def from_nano(value: int | str) -> float:
    return round(int(value) / 10 ** 9, 9)

def to_nano(value: float | str) -> int:
    return int(float(value) * (10 ** 9))

def fix_payload(payload: str) -> str:
    padding = len(payload) % 4
    if padding > 0:
        payload += '=' * (4 - padding)
    return payload

def add_recepient_to_payload(payload: str, recepient: str, category: Literal["stars", "premium"]) -> str:
    fixed_payload = Builder().one_from_boc(payload).to_bytes().decode()
    if category == "stars":
        fixed_payload = fixed_payload.replace("Stars", f"Stars for {recepient}")
    else:
        fixed_payload = fixed_payload.replace("Premium", f"Premium for {recepient}")
    fixed_payload = Builder().store_bytes(b'\x00\x00\x00\x00').store_bytes(fixed_payload.encode()).end_cell().to_boc()
    fixed_payload = base64.b64encode(fixed_payload).decode()
    fixed_payload = fix_payload(fixed_payload)
    return fixed_payload