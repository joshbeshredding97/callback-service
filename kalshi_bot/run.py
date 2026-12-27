#!/usr/bin/env python3
"""Entry point.  python run.py [serve|verify|test-telegram]"""
import asyncio
import sys

from bot.cli import main

if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main(sys.argv[1:])))
    except KeyboardInterrupt:
        sys.exit(130)
