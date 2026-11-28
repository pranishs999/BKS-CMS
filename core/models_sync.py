"""Synchronization models for Live Sync Dashboard.

These models track synchronization state between CMS editorial tables
and farmer-facing Supabase tables.
"""

import uuid
from django.conf import settings
from django.db import models
from django.utils import timezone


class SyncMetadata(models.Model):
    """Track synchronization metadata for each record."""
    
    SYNC_STATUS_CHOICES = [
        ("synced", "Synced"),
        ("pending", "Pending"),
        ("failed", "Failed"),
        ("conflict", "Conflict"),
        ("not_published", "Not Published"),
        ("never_synced", "Never Synced"),
    ]
    
    CONTENT_TYPE_CHOICES = [
        ("crop", "Crop"),
        ("livestock", "Livestock"),
        ("helpline", "Helpline"),
        ("media", "Media"),
    ]
    
    OPERATION_CHOICES = [
        ("insert", "Insert"),
        ("update", "Update"),
        ("delete", "Delete"),
        ("noop", "No Operation"),
    ]
    
    # Source record identification
    content_type = models.CharField(max_length=20, choices=CONTENT_TYPE_CHOICES)
    source_id = models.CharField(max_length=100)
    destination_id = models.CharField(max_length=100, blank=True, default="")
    
    # Synchronization state
    sync_status = models.CharField(max_length=20, choices=SYNC_STATUS_CHOICES, default="never_synced")
    last_operation = models.CharField(max_length=10, choices=OPERATION_CHOICES, default="noop")
    last_sync_at = models.DateTimeField(null=True, blank=True)
    last_source_updated_at = models.DateTimeField(null=True, blank=True)
    last_destination_updated_at = models.DateTimeField(null=True, blank=True)
    
    # Error tracking
    error_count = models.PositiveIntegerField(default=0)
    last_error = models.TextField(blank=True, default="")
    last_error_at = models.DateTimeField(null=True, blank=True)
    
    # Conflict tracking
    has_conflict = models.BooleanField(default=False)
    conflict_details = models.JSONField(default=dict, blank=True)
    
    # Metadata
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        db_table = "sync_metadata"
        unique_together = ("content_type", "source_id")
        indexes = [
            models.Index(fields=["content_type", "sync_status"]),
            models.Index(fields=["sync_status"]),
            models.Index(fields=["last_sync_at"]),
        ]
        ordering = ["-updated_at"]
    
    def __str__(self):
        return f"{self.content_type}:{self.source_id} ({self.sync_status})"


class SyncJob(models.Model):
    """Track synchronization jobs (bulk or single)."""
    
    JOB_TYPE_CHOICES = [
        ("full", "Full Sync"),
        ("module", "Module Sync"),
        ("single", "Single Record"),
        ("retry", "Retry Failed"),
        ("dry_run", "Dry Run"),
    ]
    
    STATUS_CHOICES = [
        ("pending", "Pending"),
        ("running", "Running"),
        ("completed", "Completed"),
        ("failed", "Failed"),
        ("cancelled", "Cancelled"),
    ]
    
    job_type = models.CharField(max_length=20, choices=JOB_TYPE_CHOICES)
    module = models.CharField(max_length=50, blank=True, default="")  # crop, livestock, helpline, etc.
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="pending")
    
    # Progress tracking
    total_records = models.PositiveIntegerField(default=0)
    processed_records = models.PositiveIntegerField(default=0)
    successful_records = models.PositiveIntegerField(default=0)
    failed_records = models.PositiveIntegerField(default=0)
    conflicted_records = models.PositiveIntegerField(default=0)
    
    # Initiator
    initiated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="sync_jobs",
    )
    
    # Configuration
    dry_run = models.BooleanField(default=False)
    force = models.BooleanField(default=False)  # Force sync even if already synced
    
    # Error tracking
    error_log = models.JSONField(default=list, blank=True)
    
    # Timestamps
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        db_table = "sync_job"
        indexes = [
            models.Index(fields=["status"]),
            models.Index(fields=["initiated_by", "created_at"]),
        ]
        ordering = ["-created_at"]
    
    def __str__(self):
        return f"{self.get_job_type_display()} ({self.module}) - {self.status}"
    
    @property
    def progress_percent(self) -> float:
        if self.total_records == 0:
            return 0.0
        return (self.processed_records / self.total_records) * 100
    
    @property
    def is_terminal(self) -> bool:
        return self.status in ("completed", "failed", "cancelled")


class SyncHistory(models.Model):
    """Immutable history of synchronization operations."""
    
    OPERATION_CHOICES = [
        ("insert", "Insert"),
        ("update", "Update"),
        ("delete", "Delete"),
        ("noop", "No Operation"),
        ("conflict", "Conflict Detected"),
        ("retry", "Retry"),
    ]
    
    RESULT_CHOICES = [
        ("success", "Success"),
        ("failed", "Failed"),
        ("skipped", "Skipped"),
    ]
    
    job = models.ForeignKey(
        SyncJob,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="history",
    )
    
    content_type = models.CharField(max_length=20)
    source_id = models.CharField(max_length=100)
    destination_id = models.CharField(max_length=100, blank=True, default="")
    
    operation = models.CharField(max_length=10, choices=OPERATION_CHOICES)
    result = models.CharField(max_length=10, choices=RESULT_CHOICES)
    
    # Change details
    source_data = models.JSONField(default=dict, blank=True)  # What was in source
    destination_data = models.JSONField(default=dict, blank=True)  # What was in destination
    changes = models.JSONField(default=dict, blank=True)  # What changed
    
    # Error details
    error_message = models.TextField(blank=True, default="")
    
    # Initiator
    initiated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    is_system = models.BooleanField(default=False)  # True if automated
    
    # Timing
    duration_ms = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        db_table = "sync_history"
        indexes = [
            models.Index(fields=["job", "created_at"]),
            models.Index(fields=["content_type", "source_id", "created_at"]),
            models.Index(fields=["created_at"]),
        ]
        ordering = ["-created_at"]
    
    def __str__(self):
        return f"{self.content_type}:{self.source_id} - {self.operation} ({self.result})"


class SyncConfiguration(models.Model):
    """Global synchronization configuration."""
    
    # Module enable/disable
    sync_crops_enabled = models.BooleanField(default=True)
    sync_livestock_enabled = models.BooleanField(default=True)
    sync_helpline_enabled = models.BooleanField(default=True)
    sync_media_enabled = models.BooleanField(default=False)  # Not implemented yet
    
    # Automatic synchronization
    auto_sync_enabled = models.BooleanField(default=False)
    auto_sync_interval_minutes = models.PositiveIntegerField(default=30)
    auto_sync_last_run = models.DateTimeField(null=True, blank=True)
    
    # Conflict resolution
    conflict_resolution_strategy = models.CharField(
        max_length=20,
        choices=[
            ("manual", "Manual Resolution"),
            ("source_wins", "Source Wins"),
            ("destination_wins", "Destination Wins"),
        ],
        default="manual",
    )
    
    # Retry configuration
    max_retry_attempts = models.PositiveIntegerField(default=3)
    retry_delay_minutes = models.PositiveIntegerField(default=5)
    
    # Verification
    verify_after_sync = models.BooleanField(default=True)
    
    # Metadata
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    
    class Meta:
        db_table = "sync_configuration"
    
    def __str__(self):
        return "Sync Configuration"
    
    @classmethod
    def get_config(cls):
        config, _ = cls.objects.get_or_create(pk=1)
        return config


# Django signals for automatic sync metadata updates
from django.db.models.signals import post_save, post_delete
from django.dispatch import receiver
from .models import CropEntry, LivestockEntry, HelplineContactEntry, MediaAsset


def _update_sync_metadata(content_type: str, source_id: str, destination_id: str = "", 
                          source_updated_at=None, sync_status: str = "pending",
                          last_operation: str = "update", error: str = ""):
    """Helper to update sync metadata."""
    try:
        with connection.cursor() as cursor:
            cursor.execute("""
                INSERT INTO sync_metadata (content_type, source_id, destination_id, 
                    sync_status, last_operation, last_sync_at, last_source_updated_at,
                    last_destination_updated_at, error_count, last_error, last_error_at,
                    updated_at, created_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW(), NOW())
                ON CONFLICT (content_type, source_id) DO UPDATE SET
                    destination_id = COALESCE(EXCLUDED.destination_id, sync_metadata.destination_id),
                    sync_status = EXCLUDED.sync_status,
                    last_operation = EXCLUDED.last_operation,
                    last_sync_at = CASE WHEN EXCLUDED.sync_status = 'synced' THEN EXCLUDED.last_sync_at ELSE sync_metadata.last_sync_at END,
                    last_source_updated_at = COALESCE(EXCLUDED.last_source_updated_at, sync_metadata.last_source_updated_at),
                    last_destination_updated_at = COALESCE(EXCLUDED.last_destination_updated_at, sync_metadata.last_destination_updated_at),
                    error_count = CASE WHEN EXCLUDED.error_count > 0 THEN sync_metadata.error_count + 1 ELSE sync_metadata.error_count END,
                    last_error = COALESCE(EXCLUDED.last_error, sync_metadata.last_error),
                    last_error_at = COALESCE(EXCLUDED.last_error_at, sync_metadata.last_error_at),
                    updated_at = NOW()
            """, [
                content_type, source_id, destination_id,
                sync_status, last_operation, 
                timezone.now() if sync_status == "synced" else None,
                source_updated_at, None,  # last_destination_updated_at will be set on successful sync
                1 if error else 0, error if error else "", 
                timezone.now() if error else None
            ])
    except Exception:
        # Silently fail - don't break the main operation
        pass


# These will be connected when the app is ready
def connect_sync_signals():
    """Connect signals for automatic sync metadata tracking."""
    from django.db import connection
    
    # We'll handle this in the sync service instead of signals
    # to avoid issues with bulk operations and transactions
    pass