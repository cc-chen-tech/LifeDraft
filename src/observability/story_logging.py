"""Keep ordinary story worker logs safe before they reach any logging handler.

A formatter cannot protect records seen by other handlers or by the default
plaintext logger. Dedicated diagnostic, delivery and model loggers have their
own schemas and are never registered here.
"""
from __future__ import annotations

import logging
import sys
from typing import get_args

from .diagnostics import exception_metadata

_STANDARD_FIELDS = frozenset(logging.LogRecord("", 0, "", 0, "", (), None).__dict__)


def _protect(record: logging.LogRecord, *, legacy: bool) -> bool:
    # Only diagnostics with an explicit schema may publish extra fields.
    for key in record.__dict__.keys() - _STANDARD_FIELDS:
        del record.__dict__[key]
    error = record.exc_info[1] if record.exc_info else None
    if legacy:
        # Legacy helpers interpolate free-form values before calling the logger.
        # Keep the call site instead of attempting to redact arbitrary prose.
        record.msg = f"story_step {record.funcName} ({record.filename}:{record.lineno})"
        record.args = ()
        if error is None and record.levelno >= logging.WARNING:
            error = sys.exc_info()[1]
    record.exc_info = record.exc_text = record.stack_info = None
    if error is not None:
        try:
            record.__dict__.update(exception_metadata(error))
            if legacy and "provider_code" in record.__dict__:
                # Image routes previously embedded this classification in the
                # same line as provider-authored values. Only retain known labels.
                from src.ai.image_exceptions import ImageProviderCategory

                category = getattr(error, "category", None)
                if type(category) is str and category in get_args(ImageProviderCategory):
                    record.__dict__["provider_category"] = category
                    record.msg = f"{record.msg} category={category}"
        except Exception:
            # A provider exception may expose properties that raise on access.
            # A log filter must never turn a handled error into a new failure.
            record.__dict__["exception_type"] = type(error).__name__
        if isinstance(record.msg, str) and "error_type=" not in record.msg:
            record.msg = f"{record.msg} error_type={type(error).__name__}"
    return True


def _legacy_step(record: logging.LogRecord) -> bool:
    return _protect(record, legacy=True)


def _reviewed_step(record: logging.LogRecord) -> bool:
    return _protect(record, legacy=False)


def protect_story_logs(package: str, *, legacy: str, reviewed: str = "") -> None:
    """Bind only named producers. Logger filters do not propagate to children."""
    for name in legacy.split():
        logging.getLogger(f"{package}.{name}").addFilter(_legacy_step)
    for name in reviewed.split():
        logging.getLogger(f"{package}.{name}").addFilter(_reviewed_step)
