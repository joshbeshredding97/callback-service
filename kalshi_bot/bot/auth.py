"""Kalshi API request signing (RSA-PSS SHA-256 or Ed25519)."""
from __future__ import annotations

import base64
import time
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa


class KalshiSigner:
    def __init__(self, key_id: str, private_key_path: str):
        self.key_id = key_id
        pem = Path(private_key_path).expanduser().read_bytes()
        self.key = serialization.load_pem_private_key(pem, password=None)
        if not isinstance(self.key, (rsa.RSAPrivateKey, ed25519.Ed25519PrivateKey)):
            raise ValueError("Kalshi keys must be RSA or Ed25519")

    def headers(self, method: str, path: str, timestamp_ms: int | None = None) -> dict[str, str]:
        """`path` is the full URL path (for example /trade-api/v2/margin/fee_tiers), no query."""
        ts = str(timestamp_ms if timestamp_ms is not None else int(time.time() * 1000))
        message = (ts + method.upper() + path.split("?")[0]).encode()
        if isinstance(self.key, ed25519.Ed25519PrivateKey):
            signature = self.key.sign(message)
        else:
            signature = self.key.sign(
                message,
                padding.PSS(mgf=padding.MGF1(hashes.SHA256()),
                            salt_length=padding.PSS.DIGEST_LENGTH),
                hashes.SHA256(),
            )
        return {
            "KALSHI-ACCESS-KEY": self.key_id,
            "KALSHI-ACCESS-TIMESTAMP": ts,
            "KALSHI-ACCESS-SIGNATURE": base64.b64encode(signature).decode(),
        }
