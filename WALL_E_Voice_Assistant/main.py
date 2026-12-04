"""WALL-E launcher."""
import asyncio
from dotenv import load_dotenv

load_dotenv(override=True)

try:
    import uvloop
    uvloop.install()
except ImportError:
    pass

from walle_direct_gemini import run_session


if __name__ == "__main__":
    try:
        asyncio.run(run_session())
    except KeyboardInterrupt:
        print("WALL-E stopped.")
