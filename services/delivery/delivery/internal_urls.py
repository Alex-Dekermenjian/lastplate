"""LP-94: internal endpoints, mounted at /internal/ (Reservations only)."""

from django.urls import path

from . import internal_views

urlpatterns = [
    path("jobs", internal_views.jobs, name="internal-jobs"),
    path("jobs/<uuid:ref>", internal_views.job_detail, name="internal-job"),
    path("jobs/<uuid:ref>/cancel", internal_views.job_cancel, name="internal-job-cancel"),
    # LP-95: the restaurant moves the job one step forward (through Reservations).
    path("jobs/<uuid:ref>/advance", internal_views.job_advance, name="internal-job-advance"),
]
