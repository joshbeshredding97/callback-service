"""Check whether your own perps account has approved the configured builder address (Hyperliquid public data).

Usage: python verify_builder.py 0xYOUR_PUBLIC_FOMO_PERPS_ADDRESS   (public address only, never a private key)"""
import asyncio
import re
import sys

from whale import config
from whale.hl import Hyperliquid


async def main(addr):
    if not re.fullmatch(r"0x[0-9a-fA-F]{40}", addr):
        sys.exit("Give a PUBLIC wallet address (0x + 40 hex characters). Never paste a private key.")
    hl = Hyperliquid()
    fee = await hl.info({"type": "maxBuilderFee", "user": addr, "builder": config.BUILDER})
    await hl.close()
    print(f"builder {config.BUILDER}: max fee approved by {addr} = {fee} (tenths of a basis point)")
    print("MATCH: this account has approved the builder." if fee else
          "NO MATCH: this account has not approved the builder. Have you placed a perps trade on FOMO with it?")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else ""))
