# Debug imports and startup
import os
import sys
import logging
import asyncio
from datetime import datetime

# Setup logging
logging.basicConfig(
	level=logging.INFO,
	format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
	datefmt='%Y-%m-%d %H:%M:%S'
)
logger = logging.getLogger(__name__)

logger.info("=" * 50)
logger.info("Starting Ticket Genie Bot Runner (Asyncio Version)")
logger.info("=" * 50)
logger.info(f"Python version: {sys.version}")
logger.info(f"Working directory: {os.getcwd()}")
logger.info(f"Current time: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")

# Check environment variables
logger.info("Checking environment variables...")
supabase_url = os.environ.get('SUPABASE_URL')
supabase_key = os.environ.get('SUPABASE_SERVICE_KEY')
fillaseat_token = os.environ.get('FILLASEAT_DISCORD_BOT_TOKEN')
houseseats_token = os.environ.get('HOUSESEATS_DISCORD_BOT_TOKEN')

logger.info(f"SUPABASE_URL: {'✓ SET' if supabase_url else '✗ NOT SET'}")
logger.info(f"SUPABASE_SERVICE_KEY: {'✓ SET' if supabase_key else '✗ NOT SET'}")
logger.info(f"FILLASEAT_DISCORD_BOT_TOKEN: {'✓ SET' if fillaseat_token else '✗ NOT SET'}")
logger.info(f"HOUSESEATS_DISCORD_BOT_TOKEN: {'✓ SET' if houseseats_token else '✗ NOT SET'}")

try:
	logger.info("Importing required modules...")
	
	# Fix for macOS asyncio loop issues if running locally
	if sys.platform == 'darwin':
		try:
			asyncio.set_event_loop_policy(asyncio.DefaultEventLoopPolicy())
		except Exception:
			pass
	
	# Create and set the event loop BEFORE importing bot modules
	# This ensures the bots use the correct loop from the start
	loop = asyncio.new_event_loop()
	asyncio.set_event_loop(loop)
	
	logger.info("Importing bot modules...")
	import house_seats_bot
	import fill_a_seat_bot
	from notifications import queue_enabled, run_delivery_worker
	
	logger.info("All imports successful!")
	
	async def main():
		if not fillaseat_token or not houseseats_token:
			logger.critical("Bot tokens are missing! Exiting.")
			return 1

		logger.info("Starting bots...")

		# We use bot.start() instead of bot.run() because bot.run() is blocking and creates its own loop handling
		# running multiple bots in the same process requires sharing the asyncio loop
		tasks = {
			asyncio.create_task(house_seats_bot.bot.start(houseseats_token)): "HouseSeats",
			asyncio.create_task(fill_a_seat_bot.bot.start(fillaseat_token)): "FillASeat",
		}

		if queue_enabled():
			from supabase_client import SupabaseDB

			destinations = {
				"houseseats": house_seats_bot.kit,
				"fillaseat": fill_a_seat_bot.kit,
			}
			task = asyncio.create_task(run_delivery_worker(SupabaseDB(), destinations))
			tasks[task] = "Notification delivery worker"

		# bot.start() only returns or raises when a bot has stopped for good. Then
		# exit with an error, so Docker's restart policy brings both back up.
		done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
		for task in done:
			error = task.exception()
			if error:
				logger.critical(f"{tasks[task]} bot stopped with an error: {error}", exc_info=error)
			else:
				logger.critical(f"{tasks[task]} bot stopped unexpectedly")
		return 1

	if __name__ == "__main__":
		exit_code = 0
		try:
			exit_code = loop.run_until_complete(main()) or 0
		except KeyboardInterrupt:
			logger.info("Received shutdown signal (Ctrl+C). Exiting...")
		except Exception as e:
			logger.critical(f"Fatal error during startup: {e}", exc_info=True)
			logger.critical("Bot runner failed to start - exiting with code 1")
			sys.exit(1)
		finally:
			logger.info("Cleaning up...")
			loop.close()
		sys.exit(exit_code)

except Exception as e:
	logger.critical(f"Fatal error during import or setup: {e}", exc_info=True)
	sys.exit(1)
