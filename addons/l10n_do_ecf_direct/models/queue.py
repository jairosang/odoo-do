import logging
from datetime import timedelta

from odoo import fields
from odoo.exceptions import LockError

_logger = logging.getLogger(__name__)

# Minutes between attempts, the last one being repeated
RETRY_DELAYS = (1, 1, 2, 5, 10, 30, 60)
MAX_WAIT = timedelta(days=4)  # more than the 72 hours that a contingency can last


def get_delay(attempts):
    return RETRY_DELAYS[min(attempts, len(RETRY_DELAYS)) - 1]


def process_queue(records, domain, process, postpone):
    """Process each record in its own transaction, from a scheduled action.

    :param process: function processing a record, which is locked
    :param postpone: function called with a record that failed unexpectedly
    """
    cron = records.env['ir.cron']
    cron._commit_progress(remaining=len(records))
    for record in records:
        try:
            record.lock_for_update()
            record.invalidate_recordset()
            if record.filtered_domain(domain):
                process(record)
        except LockError:
            cron._rollback_progress()
        except Exception:
            cron._rollback_progress()
            _logger.exception("Could not process %s", record)
            postpone(record)
        if not cron._commit_progress(1):
            break


def get_next_try(record, minutes, cron_xmlid):
    """Time of the next attempt, waking up the scheduled action then."""
    next_try = fields.Datetime.now() + timedelta(minutes=minutes)
    record.env.ref(cron_xmlid)._trigger(next_try)
    return next_try
