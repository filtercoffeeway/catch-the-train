"""Entry point: python -m catchthetrain"""
from __future__ import annotations

import logging
import os

import httpx
from telegram import Update
from telegram.ext import Application

from . import config
from .bart import Bart
from .bot import COMMANDS, CommuteBot
from .gtfs import TimetableSource
from .planner import Planner
from .predict import Predictor
from .realtime import Realtime
from .state import Store


def main() -> None:
    logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
    # httpx logs full request URLs at INFO, which include the bot token.
    logging.getLogger("httpx").setLevel(logging.WARNING)

    cfg = config.load()
    http = httpx.AsyncClient(timeout=20)
    store = Store(cfg.db_path)
    # Static GTFS is cached next to the DB so restarts don't re-download it.
    timetable = TimetableSource(http, cfg.tz, os.path.join(os.path.dirname(os.path.abspath(cfg.db_path)),
                                                           "google_transit.zip"))
    predictor = Predictor(timetable, Realtime(http, cfg.tz))
    bot = CommuteBot(cfg, Planner(Bart(cfg.bart_key, cfg.tz, http), predictor), store)

    async def post_init(app: Application) -> None:
        await app.bot.set_my_commands(COMMANDS)
        timetable.current()  # start loading the timetable in the background

    async def post_shutdown(app: Application) -> None:
        await http.aclose()

    app = (Application.builder().token(cfg.telegram_token).concurrent_updates(True)
           .post_init(post_init).post_shutdown(post_shutdown).build())
    bot.register(app)
    logging.info("catchthetrain running; %d users, db=%s", store.user_count(), cfg.db_path)
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
