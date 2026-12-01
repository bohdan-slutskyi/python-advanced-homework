"""Shared booking list query values, independent of user group membership."""

from django.db.models import TextChoices


class BookingRole(TextChoices):
    TENANT = "tenant", "Tenant"
    LANDLORD = "landlord", "Landlord"


class BookingScope(TextChoices):
    ACTIVE = "active", "Active"
    COMPLETED = "completed", "Completed"
    HISTORY = "history", "History"
