"""
Signals reveivers of Richie Open edX synchronization
"""
import contextlib
import logging

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.dispatch import receiver

from xmodule.modulestore.django import SignalHandler
from common.djangoapps.student.signals import ENROLL_STATUS_CHANGE
from common.djangoapps.student.models import EnrollStatusChange

log = logging.getLogger(__name__)

# The sync task reads the course data when it runs, so a single pending task already covers every
# enrollment made before it starts.
ENROLLMENT_SYNC_PENDING_KEY = "richie_openedx_sync.enrollment_sync_pending.{course_id}"
# Every enrollment skipped by the marker is committed before the marker expires, and the task
# starts a few seconds later, so that clock differences between Redis, the LMS and the Celery
# workers never start it too early.
ENROLLMENT_SYNC_COUNTDOWN_MARGIN = 5


def _get_enrollment_debounce_seconds():
    """
    Read `RICHIE_OPENEDX_SYNC_ENROLLMENT_DEBOUNCE_SECONDS`, anything that is not a positive number
    disables the debounce.
    """
    value = getattr(settings, "RICHIE_OPENEDX_SYNC_ENROLLMENT_DEBOUNCE_SECONDS", 0)
    try:
        return max(int(value), 0)
    except (TypeError, ValueError):
        log.warning(
            "Invalid RICHIE_OPENEDX_SYNC_ENROLLMENT_DEBOUNCE_SECONDS %r, "
            "the debounce is disabled",
            value,
        )
        return 0


def _schedule_enrollment_sync(course_id, window):
    """
    Queue the synchronization of a course after an enrollment, at most once per window: the first
    enrollment of a course schedules one task that starts after the window and the next ones are
    skipped until the marker expires.

    It runs after the enrollment is committed, so an error here can't undo the enrollment. It is
    logged instead, and the marker is dropped so the next enrollment of the course tries again.
    """
    from .tasks import sync_course_run_information_to_richie

    key = ENROLLMENT_SYNC_PENDING_KEY.format(course_id=course_id)
    try:
        added = cache.add(key, 1, timeout=window)
    except Exception:  # pylint: disable=broad-except
        log.exception("Could not debounce the synchronization of the course %s", course_id)
        added = None

    # django-redis returns `None` instead of raising when `DJANGO_REDIS_IGNORE_EXCEPTIONS` is on,
    # which Tutor sets for Open edX. Only an explicit `False` means a synchronization is already
    # pending, anything else is an unavailable cache and must never lose the synchronization.
    if added is False:
        return

    try:
        sync_course_run_information_to_richie.apply_async(
            kwargs={"course_id": course_id},
            countdown=window + ENROLLMENT_SYNC_COUNTDOWN_MARGIN,
        )
    except Exception:  # pylint: disable=broad-except
        log.exception("Could not schedule the synchronization of the course %s", course_id)
        if added:
            with contextlib.suppress(Exception):
                cache.delete(key)


@receiver(
    SignalHandler.course_published, 
    dispatch_uid='richie_openedx_sync.signals.sync_openedx_to_richie_after_course_published')
def sync_openedx_to_richie_after_course_published(sender, course_key, **kwargs):
    """
    On updating course schedule and details on studio, update course run information on richie
    """
    from .tasks import sync_course_run_information_to_richie
    # course_key is a CourseKey object and course_id its sting representation
    sync_course_run_information_to_richie.delay(course_id=str(course_key))
    return (
        'Open edX synchronization of a course data to Richie has been triggered, '
        'from course_published signal.'
    )

@receiver(
    ENROLL_STATUS_CHANGE, 
    dispatch_uid='richie_openedx_sync.signals.sync_openedx_to_richie_after_enrollment_status_change')
def sync_openedx_to_richie_after_enrollment_status_change(
    sender,
    event=None,
    course_id=None,
    **kwargs):
    """
    On updating course enrollment changes and the change is of `enroll` type, then update course
    run information on richie
    """

    if event != EnrollStatusChange.enroll:
        return (
            'Open edX synchronization of a course data to Richie has been skipped, '
            'because the event status change is not about enroll'
        )

    course_id = str(course_id)
    window = _get_enrollment_debounce_seconds()

    if not window:
        from .tasks import sync_course_run_information_to_richie
        sync_course_run_information_to_richie.delay(course_id=course_id)
        return (
            'Open edX synchronization of a course data to Richie has been triggered, '
            'from enrollment status change signal.'
        )

    # The signal is sent inside the enrollment transaction. Deciding after the commit means every
    # enrollment skipped because of the pending marker is already committed, and so counted, when
    # the delayed task runs.
    transaction.on_commit(lambda: _schedule_enrollment_sync(course_id, window))
    return (
        'Open edX synchronization of a course data to Richie has been scheduled, '
        'from enrollment status change signal.'
    )
