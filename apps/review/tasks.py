"""Background tasks for the review app.

``run_idea_expiry_cycle`` moves each expired idea from **Ideas** to
**Discarded** (EXE-282). ``apps.review.apps.ReviewConfig`` registers it to
repeat every ``IDEA_EXPIRY_INTERVAL_SECONDS``, so an idea leaves **Ideas**
within an hour of midnight New York time on the day after its last current day.
"""

import logging

from background_task import background

logger = logging.getLogger(__name__)

IDEA_EXPIRY_INTERVAL_SECONDS = 60 * 60  # hourly


RESULTS_INTERVAL_SECONDS = 6 * 60 * 60  # every 6 hours


@background(schedule=0)
def read_youtube_results():
    """Read and store the results of each posted YouTube item (EXE-289)."""
    from . import results

    stored = results.read_youtube_results()
    if stored:
        logger.info("Stored results for %d posted YouTube items", stored)


@background(schedule=0)
def run_idea_expiry_cycle():
    """Move the expired ideas to Discarded. ``ideas.expire_due`` stays callable directly from tests."""
    from . import ideas

    moved = ideas.expire_due()
    if moved:
        logger.info("Moved %d expired ideas to Discarded", moved)
