"""Background tasks for the review app.

``run_idea_expiry_cycle`` runs the day's clearing of the Ideas boards once per New York day (EXE-330), then moves
each expired idea from **Ideas** to **Discarded** (EXE-282). ``apps.review.apps.ReviewConfig`` registers it to
repeat every ``IDEA_EXPIRY_INTERVAL_SECONDS``, so the clearing runs within an hour of midnight New York time, and an
idea leaves **Ideas** within an hour of midnight on the day after its last current day. The clearing runs first, so
an idea that expires overnight stays in **Discarded**, reading "Expired on", until the next day's clearing.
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
    """Run the day's clearing, then move the expired ideas to Discarded. Both stay callable directly from tests."""
    from . import ideas

    cleared = ideas.clear_due()
    if cleared:
        logger.info("Cleared %d ideas from the Ideas boards", cleared)
    moved = ideas.expire_due()
    if moved:
        logger.info("Moved %d expired ideas to Discarded", moved)
    stopped = ideas.fail_stopped_posts()
    if stopped:
        logger.info("Marked %d LinkedIn posts whose writer stopped as not written", stopped)
