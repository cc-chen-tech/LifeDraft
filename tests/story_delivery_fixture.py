"""Capture real terminal events without changing logger state between tests."""

import io
import logging
from typing import Iterator

from config.logging_config import JsonLogFormatter


def capture_delivery() -> Iterator[io.StringIO]:
    sink = io.StringIO()
    handler = logging.StreamHandler(sink)
    handler.setFormatter(JsonLogFormatter())
    logger = logging.getLogger("story.delivery")
    level = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    try:
        yield sink
    finally:
        logger.removeHandler(handler)
        logger.setLevel(level)
        handler.close()
