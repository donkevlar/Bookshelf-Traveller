import asyncio
import sys
import os
import logging

from bookshelfAPI import bookshelf_user_login
from dotenv import load_dotenv

# Used only for DOCKER HEALTHCHECK, do not import into MAIN or ANY EXTENSION
load_dotenv()

logger = logging.getLogger("bot")

async def check_database_connection():
    """Check SQLite database connection"""
    try:
        import aiosqlite
        logger.debug('Checking SQLite connection...')
        db_path = 'db/wishlist.db'
        os.makedirs(os.path.dirname(db_path), exist_ok=True)

        async with aiosqlite.connect(db_path, timeout=1) as conn:
            await conn.execute('SELECT 1')
        logger.debug('SQLite connection successful')
        return True
    except Exception as e:
        logger.error(f'Database connection check failed: {e}')
        return False


async def main():
    try:
        # Leave time inside Docker's ten-second deadline for database cleanup.
        result = bookshelf_user_login(
            token=os.getenv('bookshelfToken'), timeout=(2, 2))
        if not result or not result.get('token'):
            print('HEALTHCHECK FAILED: Audiobookshelf connection failed', file=sys.stderr)
            return 1

        db_check = await asyncio.wait_for(check_database_connection(), timeout=2)
        if not db_check:
            print('HEALTHCHECK FAILED: Database connection failed', file=sys.stderr)
            return 1

        print('HEALTHCHECK SUCCEEDED!')
        return 0
    except Exception as error:
        print('HEALTHCHECK FAILED:', error, file=sys.stderr)
        return 1


if __name__ == "__main__":
    logger.debug('RUNNING HEALTHCHECK')
    sys.exit(asyncio.run(main()))
