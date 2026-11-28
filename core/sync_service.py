"""Synchronization service for Live Sync Dashboard.

Handles synchronization between CMS editorial tables and farmer-facing Supabase tables.
"""

import json
import logging
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from django.conf import settings
from django.db import DatabaseError, connection, transaction
from django.utils import timezone

from .models import (
    CropEntry, LivestockEntry, HelplineContactEntry, MediaAsset,
    ContentAuditLog
)
from .models_sync import (
    SyncMetadata, SyncJob, SyncHistory, SyncConfiguration
)

logger = logging.getLogger(__name__)


@dataclass
class SyncResult:
    """Result of a single record synchronization."""
    success: bool
    source_id: str
    destination_id: str = ""
    operation: str = "noop"  # insert, update, noop
    changes: Dict[str, Any] = None
    error: str = ""
    duration_ms: int = 0


@dataclass
class SyncStats:
    """Statistics for a sync operation."""
    total: int = 0
    processed: int = 0
    successful: int = 0
    failed: int = 0
    conflicted: int = 0
    errors: List[str] = None
    
    def __post_init__(self):
        if self.errors is None:
            self.errors = []


class BaseSyncer:
    """Base class for content-specific synchronizers."""
    
    content_type: str = ""
    source_model = None
    destination_table: str = ""
    
    def __init__(self, job: SyncJob = None, config: SyncConfiguration = None):
        self.job = job
        self.config = config or SyncConfiguration.get_config()
        self.stats = SyncStats()
    
    def get_published_queryset(self):
        """Get published records from source model."""
        return self.source_model.objects.filter(is_published=True, review_status="published")
    
    def get_syncable_queryset(self):
        """Get records that need synchronization."""
        qs = self.get_published_queryset()
        
        # Get already synced IDs
        synced_ids = set(
            SyncMetadata.objects.filter(
                content_type=self.content_type,
                sync_status="synced"
            ).values_list("source_id", flat=True)
        )
        
        force = getattr(self.config, 'force', False)
        if not force:
            # Exclude already synced records unless forced
            qs = qs.exclude(id__in=synced_ids)
        
        return qs
    
    def get_source_data(self, record) -> Dict[str, Any]:
        """Extract relevant data from source record for comparison."""
        raise NotImplementedError
    
    def get_destination_data(self, source_id: str) -> Optional[Dict[str, Any]]:
        """Fetch current destination record data."""
        raise NotImplementedError
    
    def compare_and_detect_conflicts(self, source_data: Dict, dest_data: Optional[Dict]) -> Tuple[bool, Dict]:
        """Compare source and destination, detect conflicts."""
        if dest_data is None:
            return False, {}  # No destination = no conflict, will insert
        
        # Compare key fields
        conflicts = {}
        for key, source_value in source_data.items():
            if key in dest_data and dest_data[key] != source_value:
                conflicts[key] = {
                    "source": source_value,
                    "destination": dest_data[key]
                }
        
        has_conflict = len(conflicts) > 0
        return has_conflict, conflicts
    
    def sync_record(self, record) -> SyncResult:
        """Synchronize a single record."""
        start_time = time.time()
        source_id = str(record.id)
        
        try:
            source_data = self.get_source_data(record)
            dest_data = self.get_destination_data(source_id)
            
            # Check for conflicts
            has_conflict, conflicts = self.compare_and_detect_conflicts(source_data, dest_data)
            
            if has_conflict and self.config.conflict_resolution_strategy == "manual":
                # Mark as conflict, don't sync
                self._update_metadata(
                    source_id=source_id,
                    sync_status="conflict",
                    last_operation="conflict",
                    conflict_details=conflicts
                )
                return SyncResult(
                    success=False,
                    source_id=source_id,
                    operation="conflict",
                    changes=conflicts,
                    error="Conflict detected, manual resolution required",
                    duration_ms=int((time.time() - start_time) * 1000)
                )
            
            # Determine operation
            operation = "insert" if dest_data is None else "update"
            
            if self.job and self.job.dry_run:
                # Dry run - just report what would happen
                return SyncResult(
                    success=True,
                    source_id=source_id,
                    operation=f"dry_run_{operation}",
                    changes={"would_change": conflicts if has_conflict else source_data},
                    duration_ms=int((time.time() - start_time) * 1000)
                )
            
            # Perform actual synchronization
            destination_id = self._perform_sync(record, source_data, operation)
            
            # Update metadata
            self._update_metadata(
                source_id=source_id,
                destination_id=destination_id,
                sync_status="synced",
                last_operation=operation,
                source_updated_at=getattr(record, "updated_at", timezone.now()),
                last_destination_updated_at=timezone.now()
            )
            
            # Record history
            self._record_history(
                source_id=source_id,
                destination_id=destination_id,
                operation=operation,
                result="success",
                source_data=source_data,
                destination_data=dest_data or {},
                changes=conflicts if has_conflict else {},
                duration_ms=int((time.time() - start_time) * 1000)
            )
            
            return SyncResult(
                success=True,
                source_id=source_id,
                destination_id=destination_id,
                operation=operation,
                changes=conflicts if has_conflict else {},
                duration_ms=int((time.time() - start_time) * 1000)
            )
            
        except Exception as e:
            logger.exception(f"Sync failed for {self.content_type}:{source_id}")
            error_msg = str(e)
            
            self._update_metadata(
                source_id=source_id,
                sync_status="failed",
                last_operation="failed",
                error=error_msg
            )
            
            self._record_history(
                source_id=source_id,
                operation="failed",
                result="failed",
                error_message=error_msg,
                duration_ms=int((time.time() - start_time) * 1000)
            )
            
            return SyncResult(
                success=False,
                source_id=source_id,
                operation="failed",
                error=error_msg,
                duration_ms=int((time.time() - start_time) * 1000)
            )
    
    def _update_metadata(self, source_id: str, destination_id: str = "", 
                        sync_status: str = "pending", last_operation: str = "noop",
                        source_updated_at=None, last_destination_updated_at=None,
                        conflict_details: Dict = None, error: str = ""):
        """Update sync metadata for a record."""
        try:
            with connection.cursor() as cursor:
                cursor.execute("""
                    INSERT INTO sync_metadata (content_type, source_id, destination_id, 
                        sync_status, last_operation, last_sync_at, last_source_updated_at,
                        last_destination_updated_at, error_count, last_error, last_error_at,
                        has_conflict, conflict_details, updated_at, created_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW(), NOW())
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
                        has_conflict = EXCLUDED.has_conflict,
                        conflict_details = COALESCE(EXCLUDED.conflict_details, sync_metadata.conflict_details),
                        updated_at = NOW()
                """, [
                    self.content_type, source_id, destination_id,
                    sync_status, last_operation,
                    timezone.now() if sync_status == "synced" else None,
                    source_updated_at,
                    last_destination_updated_at,
                    1 if error else 0,
                    error if error else "",
                    timezone.now() if error else None,
                    bool(conflict_details),
                    json.dumps(conflict_details) if conflict_details else "{}"
                ])
        except Exception as e:
            logger.error(f"Failed to update sync metadata: {e}")
    
    def _record_history(self, source_id: str, destination_id: str = "",
                       operation: str = "noop", result: str = "success",
                       source_data: Dict = None, destination_data: Dict = None,
                       changes: Dict = None, error_message: str = "",
                       duration_ms: int = 0):
        """Record synchronization history."""
        try:
            # Custom JSON encoder for datetime
            class DateTimeEncoder(json.JSONEncoder):
                def default(self, obj):
                    if hasattr(obj, 'isoformat'):
                        return obj.isoformat()
                    return super().default(obj)
            
            with connection.cursor() as cursor:
                cursor.execute("""
                    INSERT INTO sync_history (job_id, content_type, source_id, destination_id,
                        operation, result, source_data, destination_data, changes,
                        error_message, initiated_by_id, is_system, duration_ms, created_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
                """, [
                    self.job.id if self.job else None,
                    self.content_type, source_id, destination_id,
                    operation, result,
                    json.dumps(source_data, cls=DateTimeEncoder) if source_data else "{}",
                    json.dumps(destination_data, cls=DateTimeEncoder) if destination_data else "{}",
                    json.dumps(changes, cls=DateTimeEncoder) if changes else "{}",
                    error_message,
                    self.job.initiated_by_id if self.job and self.job.initiated_by else None,
                    self.job is not None and self.job.initiated_by is None,
                    duration_ms
                ])
        except Exception as e:
            logger.error(f"Failed to record sync history: {e}")
    
    def _perform_sync(self, record, source_data: Dict, operation: str) -> str:
        """Perform the actual database synchronization. Must be implemented by subclass."""
        raise NotImplementedError


class CropSyncer(BaseSyncer):
    """Synchronize CropEntry to public.crops table."""
    
    content_type = "crop"
    source_model = CropEntry
    destination_table = "public.crops"
    
    def get_source_data(self, record: CropEntry) -> Dict[str, Any]:
        return {
            "id": str(record.id),
            "category_id": record.category_id,
            "name_ne": record.name_ne,
            "name_en": record.name_en,
            "scientific_name": record.scientific_name or record.name_en,
            "description_ne": record.description_ne,
            "varieties": record.varieties or None,
            "planting_season": record.planting_season_ne or None,
            "suitable_altitude": record.altitude_summary_ne or None,
            "soil_types": record.soil_types_ne or None,
            "source_reference": record.source_reference or "",
            "thumbnail_url": record.thumbnail_url or None,
        }
    
    def get_destination_data(self, source_id: str) -> Optional[Dict[str, Any]]:
        try:
            with connection.cursor() as cursor:
                cursor.execute("""
                    SELECT id, category_id, name_ne, name_en, scientific_name,
                           description_ne, varieties, planting_season, suitable_altitude,
                           soil_types, source_reference, thumbnail_url,
                           is_published, is_verified_content, updated_at
                    FROM public.crops WHERE id = %s
                """, [source_id])
                row = cursor.fetchone()
                if row:
                    cols = [desc[0] for desc in cursor.description]
                    return dict(zip(cols, row))
                return None
        except Exception:
            return None
    
    def _perform_sync(self, record: CropEntry, source_data: Dict, operation: str) -> str:
        published = bool(record.is_published and record.review_status == "published")
        
        with connection.cursor() as cursor:
            cursor.execute("""
                INSERT INTO public.crops (
                    id, category_id, name_ne, name_en, scientific_name, description_ne,
                    varieties, planting_season, suitable_altitude, soil_types,
                    source_reference, thumbnail_url, is_published, is_verified_content, updated_at
                )
                VALUES (
                    %s,
                    (SELECT id FROM public.crop_categories WHERE id = %s),
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, TRUE, NOW()
                )
                ON CONFLICT (id) DO UPDATE SET
                    category_id = EXCLUDED.category_id,
                    name_ne = EXCLUDED.name_ne,
                    name_en = EXCLUDED.name_en,
                    scientific_name = EXCLUDED.scientific_name,
                    description_ne = EXCLUDED.description_ne,
                    varieties = EXCLUDED.varieties,
                    planting_season = EXCLUDED.planting_season,
                    suitable_altitude = EXCLUDED.suitable_altitude,
                    soil_types = EXCLUDED.soil_types,
                    source_reference = EXCLUDED.source_reference,
                    thumbnail_url = EXCLUDED.thumbnail_url,
                    is_published = EXCLUDED.is_published,
                    updated_at = NOW()
            """, [
                record.id,
                record.category_id,
                record.name_ne,
                record.name_en,
                record.scientific_name or record.name_en,
                record.description_ne,
                record.varieties or None,
                record.planting_season_ne or None,
                record.altitude_summary_ne or None,
                record.soil_types_ne or None,
                record.source_reference or "",
                record.thumbnail_url or None,
                published,
            ])
        
        return record.id


class LivestockSyncer(BaseSyncer):
    """Synchronize LivestockEntry to public.animals table."""
    
    content_type = "livestock"
    source_model = LivestockEntry
    destination_table = "public.animals"
    
    def get_source_data(self, record: LivestockEntry) -> Dict[str, Any]:
        return {
            "id": str(record.id),
            "category_id": record.category_id,
            "name_ne": record.name_ne,
            "name_en": record.name_en,
            "scientific_name": record.scientific_name or None,
            "species_code": record.species_code,
            "summary_ne": record.summary_ne,
            "purpose_tags_ne": record.purpose_tags_ne or None,
            "bakaiya_relevance_ne": record.bakaiya_relevance_ne or None,
            "climate_suitability_ne": record.climate_suitability_ne or None,
            "altitude_range_ne": record.altitude_range_ne or None,
            "recommended_breeds_summary_ne": record.recommended_breeds_summary_ne or None,
            "safety_notice_ne": record.safety_notice_ne,
            "source_reference": record.source_reference or "",
            "thumbnail_url": record.thumbnail_url or None,
            "review_status": record.review_status,
        }
    
    def get_destination_data(self, source_id: str) -> Optional[Dict[str, Any]]:
        try:
            with connection.cursor() as cursor:
                cursor.execute("""
                    SELECT id, category_id, name_ne, name_en, scientific_name, species_code,
                           summary_ne, purpose_tags_ne, bakaiya_relevance_ne, climate_suitability_ne,
                           altitude_range_ne, recommended_breeds_summary_ne, safety_notice_ne,
                           source_reference, thumbnail_url, review_status, is_published,
                           is_verified_content, updated_at
                    FROM public.animals WHERE id = %s
                """, [source_id])
                row = cursor.fetchone()
                if row:
                    cols = [desc[0] for desc in cursor.description]
                    return dict(zip(cols, row))
                return None
        except Exception:
            return None
    
    def _perform_sync(self, record: LivestockEntry, source_data: Dict, operation: str) -> str:
        published = bool(record.is_published and record.review_status == "published")
        
        with connection.cursor() as cursor:
            # Ensure category exists
            cursor.execute("""
                INSERT INTO public.animal_categories (id, name_ne, name_en, is_published)
                VALUES (%s, %s, %s, TRUE)
                ON CONFLICT (id) DO NOTHING
            """, [record.category_id, record.category_id, record.category_id])
            
            # First check if a record with the same species_code exists
            cursor.execute("SELECT id FROM public.animals WHERE species_code = %s", [record.species_code])
            existing = cursor.fetchone()
            
            if existing and existing[0] != record.id:
                # There's a record with the same species_code but different id
                # Update that record instead, using its id
                existing_id = existing[0]
                cursor.execute("""
                    UPDATE public.animals SET
                        category_id = %s,
                        name_ne = %s,
                        name_en = %s,
                        scientific_name = %s,
                        summary_ne = %s,
                        purpose_tags_ne = %s,
                        bakaiya_relevance_ne = %s,
                        climate_suitability_ne = %s,
                        altitude_range_ne = %s,
                        recommended_breeds_summary_ne = %s,
                        safety_notice_ne = %s,
                        source_reference = %s,
                        thumbnail_url = %s,
                        review_status = %s,
                        is_published = %s,
                        is_verified_content = %s
                    WHERE id = %s
                """, [
                    record.category_id,
                    record.name_ne,
                    record.name_en,
                    record.scientific_name or None,
                    record.summary_ne,
                    record.purpose_tags_ne or None,
                    record.bakaiya_relevance_ne or None,
                    record.climate_suitability_ne or None,
                    record.altitude_range_ne or None,
                    record.recommended_breeds_summary_ne or None,
                    record.safety_notice_ne,
                    record.source_reference or "",
                    record.thumbnail_url or None,
                    record.review_status,
                    published,
                    published,
                    existing_id
                ])
                return existing_id
            
            # No conflict, proceed with normal insert/update on id
            cursor.execute("""
                INSERT INTO public.animals (
                    id, category_id, name_ne, name_en, scientific_name, species_code,
                    summary_ne, purpose_tags_ne, bakaiya_relevance_ne, climate_suitability_ne,
                    altitude_range_ne, recommended_breeds_summary_ne, safety_notice_ne,
                    source_reference, thumbnail_url, review_status, is_published, is_verified_content
                )
                VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
                )
                ON CONFLICT (id) DO UPDATE SET
                    name_ne = EXCLUDED.name_ne,
                    name_en = EXCLUDED.name_en,
                    scientific_name = EXCLUDED.scientific_name,
                    species_code = EXCLUDED.species_code,
                    summary_ne = EXCLUDED.summary_ne,
                    source_reference = EXCLUDED.source_reference,
                    thumbnail_url = EXCLUDED.thumbnail_url,
                    review_status = EXCLUDED.review_status,
                    is_published = EXCLUDED.is_published,
                    is_verified_content = EXCLUDED.is_verified_content
            """, [
                record.id,
                record.category_id,
                record.name_ne,
                record.name_en,
                record.scientific_name or None,
                record.species_code,
                record.summary_ne,
                record.purpose_tags_ne or None,
                record.bakaiya_relevance_ne or None,
                record.climate_suitability_ne or None,
                record.altitude_range_ne or None,
                record.recommended_breeds_summary_ne or None,
                record.safety_notice_ne,
                record.source_reference or "",
                record.thumbnail_url or None,
                record.review_status,
                published,
                published,
            ])
        
        return record.id


class HelplineSyncer(BaseSyncer):
    """Synchronize HelplineContactEntry to public.helpline_contacts table."""
    
    content_type = "helpline"
    source_model = HelplineContactEntry
    destination_table = "public.helpline_contacts"
    
    def get_published_queryset(self):
        """Get published helpline contacts."""
        return self.source_model.objects.filter(is_published=True, is_verified=True)
    
    def get_source_data(self, record: HelplineContactEntry) -> Dict[str, Any]:
        return {
            "id": str(record.id),
            "name_ne": record.name_ne,
            "designation_ne": record.designation_ne,
            "ward_ne": record.ward_ne,
            "ward_number": self._ward_number(record.ward_ne),
            "mobile_number": record.mobile_number,
            "email": record.email or None,
            "source_reference": record.source_reference,
        }
    
    def get_destination_data(self, source_id: str) -> Optional[Dict[str, Any]]:
        try:
            with connection.cursor() as cursor:
                cursor.execute("""
                    SELECT id, name_ne, designation_ne, ward_ne, ward_number,
                           mobile_number, email, source_reference, is_verified, is_published
                    FROM public.helpline_contacts WHERE id = %s
                """, [source_id])
                row = cursor.fetchone()
                if row:
                    cols = [desc[0] for desc in cursor.description]
                    return dict(zip(cols, row))
                return None
        except Exception:
            return None
    
    def _perform_sync(self, record: HelplineContactEntry, source_data: Dict, operation: str) -> str:
        published = bool(record.is_published and record.is_verified)
        ward_number = self._ward_number(record.ward_ne)
        
        with connection.cursor() as cursor:
            cursor.execute("""
                INSERT INTO public.helpline_contacts (
                    id, name_ne, designation_ne, ward_ne, ward_number,
                    mobile_number, email, source_reference, is_verified, is_published
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (id) DO UPDATE SET
                    name_ne = EXCLUDED.name_ne,
                    designation_ne = EXCLUDED.designation_ne,
                    ward_ne = EXCLUDED.ward_ne,
                    ward_number = EXCLUDED.ward_number,
                    mobile_number = EXCLUDED.mobile_number,
                    email = EXCLUDED.email,
                    source_reference = EXCLUDED.source_reference,
                    is_verified = EXCLUDED.is_verified,
                    is_published = EXCLUDED.is_published
            """, [
                record.id,
                record.name_ne,
                record.designation_ne,
                record.ward_ne,
                ward_number,
                record.mobile_number,
                record.email or None,
                record.source_reference,
                published,
                published,
            ])
        
        return record.id
    
    def _ward_number(self, ward_text: str) -> int:
        digits = "".join(ch for ch in (ward_text or "") if ch.isdigit())
        if not digits:
            return 0
        return int(digits[:2])


class SyncService:
    """Main synchronization service."""
    
    SYNCERS = {
        "crop": CropSyncer,
        "livestock": LivestockSyncer,
        "helpline": HelplineSyncer,
    }
    
    def __init__(self):
        self.config = SyncConfiguration.get_config()
    
    def create_job(self, job_type: str, module: str = "", initiated_by=None, 
                   dry_run: bool = False, force: bool = False) -> SyncJob:
        """Create a new synchronization job."""
        job = SyncJob.objects.create(
            job_type=job_type,
            module=module,
            initiated_by=initiated_by,
            dry_run=dry_run,
            force=force,
            status="pending",
        )
        return job
    
    def run_job(self, job: SyncJob) -> SyncJob:
        """Execute a synchronization job."""
        job.status = "running"
        job.started_at = timezone.now()
        job.save()
        
        try:
            if job.job_type == "full":
                self._run_full_sync(job)
            elif job.job_type == "module":
                self._run_module_sync(job)
            elif job.job_type == "single":
                self._run_single_sync(job)
            elif job.job_type == "retry":
                self._run_retry_sync(job)
            elif job.job_type == "dry_run":
                self._run_dry_run(job)
            
            job.status = "completed"
        except Exception as e:
            logger.exception(f"Sync job {job.id} failed")
            job.status = "failed"
            job.error_log.append({"error": str(e), "time": timezone.now().isoformat()})
        
        job.completed_at = timezone.now()
        job.save()
        return job
    
    def _run_full_sync(self, job: SyncJob):
        """Run synchronization for all enabled modules."""
        modules = []
        if self.config.sync_crops_enabled:
            modules.append("crop")
        if self.config.sync_livestock_enabled:
            modules.append("livestock")
        if self.config.sync_helpline_enabled:
            modules.append("helpline")
        
        for module in modules:
            self._run_module_sync(job, module)
    
    def _run_module_sync(self, job: SyncJob, module: str = None):
        """Run synchronization for a specific module."""
        module = module or job.module
        syncer_class = self.SYNCERS.get(module)
        if not syncer_class:
            job.errors.append(f"Unknown module: {module}")
            return
        
        syncer = syncer_class(job=job, config=self.config)
        queryset = syncer.get_syncable_queryset()
        
        job.total_records = queryset.count()
        job.save()
        
        for record in queryset.iterator(chunk_size=50):
            result = syncer.sync_record(record)
            
            job.processed_records += 1
            if result.success:
                if result.operation == "conflict":
                    job.conflicted_records += 1
                else:
                    job.successful_records += 1
            else:
                job.failed_records += 1
                job.error_log.append({
                    "source_id": result.source_id,
                    "error": result.error,
                    "time": timezone.now().isoformat()
                })
            
            # Update progress every 10 records
            if job.processed_records % 10 == 0:
                job.save()
        
        job.save()
    
    def _run_single_sync(self, job: SyncJob):
        """Synchronize a single record (source_id in job.module)."""
        source_id = job.module
        # Find which module this ID belongs to
        for module_name, syncer_class in self.SYNCERS.items():
            try:
                record = syncer_class.source_model.objects.get(id=source_id)
                syncer = syncer_class(job=job, config=self.config)
                result = syncer.sync_record(record)
                job.total_records = 1
                job.processed_records = 1
                if result.success:
                    job.successful_records = 1
                else:
                    job.failed_records = 1
                    job.error_log.append({"error": result.error})
                break
            except syncer_class.source_model.DoesNotExist:
                continue
    
    def _run_retry_sync(self, job: SyncJob):
        """Retry failed synchronizations."""
        failed_metadata = SyncMetadata.objects.filter(
            sync_status="failed",
            content_type__in=[k for k, v in self.SYNCERS.items() if getattr(self.config, f"sync_{k}_enabled", True)]
        )
        
        job.total_records = failed_metadata.count()
        job.save()
        
        for meta in failed_metadata:
            syncer_class = self.SYNCERS.get(meta.content_type)
            if not syncer_class:
                continue
            
            try:
                record = syncer_class.source_model.objects.get(id=meta.source_id)
                syncer = syncer_class(job=job, config=self.config)
                result = syncer.sync_record(record)
                
                job.processed_records += 1
                if result.success:
                    job.successful_records += 1
                else:
                    job.failed_records += 1
                    job.error_log.append({"error": result.error})
            except syncer_class.source_model.DoesNotExist:
                job.failed_records += 1
                job.error_log.append({"error": f"Source record {meta.source_id} not found"})
        
        job.save()
    
    def _run_dry_run(self, job: SyncJob):
        """Run a dry run (preview) synchronization."""
        job.dry_run = True
        self._run_full_sync(job)
    
    def get_dashboard_stats(self) -> Dict[str, Any]:
        """Get comprehensive dashboard statistics."""
        stats = {}
        
        # Overall stats
        stats["total_source"] = (
            CropEntry.objects.filter(is_published=True, review_status="published").count() +
            LivestockEntry.objects.filter(is_published=True, review_status="published").count() +
            HelplineContactEntry.objects.filter(is_published=True, is_verified=True).count()
        )
        
        stats["total_synced"] = SyncMetadata.objects.filter(sync_status="synced").count()
        stats["total_pending"] = SyncMetadata.objects.filter(sync_status="pending").count()
        stats["total_failed"] = SyncMetadata.objects.filter(sync_status="failed").count()
        stats["total_conflicted"] = SyncMetadata.objects.filter(sync_status="conflict").count()
        stats["total_never_synced"] = SyncMetadata.objects.filter(sync_status="never_synced").count()
        
        # Module-specific stats
        modules = {}
        for module_name in ["crop", "livestock", "helpline"]:
            source_model = self.SYNCERS[module_name].source_model
            if module_name == "helpline":
                total_published = source_model.objects.filter(
                    is_published=True, is_verified=True
                ).count()
            else:
                total_published = source_model.objects.filter(
                    is_published=True, 
                    review_status="published" if hasattr(source_model, "review_status") else "is_published"
                ).count()
            
            synced = SyncMetadata.objects.filter(content_type=module_name, sync_status="synced").count()
            pending = SyncMetadata.objects.filter(content_type=module_name, sync_status="pending").count()
            failed = SyncMetadata.objects.filter(content_type=module_name, sync_status="failed").count()
            conflicted = SyncMetadata.objects.filter(content_type=module_name, sync_status="conflict").count()
            
            last_sync = SyncMetadata.objects.filter(
                content_type=module_name, sync_status="synced"
            ).order_by("-last_sync_at").first()
            
            modules[module_name] = {
                "source_published": total_published,
                "synced": synced,
                "pending": pending,
                "failed": failed,
                "conflicted": conflicted,
                "last_sync_at": last_sync.last_sync_at if last_sync else None,
                "enabled": getattr(self.config, f"sync_{module_name}_enabled", False)
            }
        
        stats["modules"] = modules
        
        # Recent jobs
        stats["recent_jobs"] = list(
            SyncJob.objects.order_by("-created_at")[:10].values(
                "id", "job_type", "module", "status", "total_records",
                "processed_records", "successful_records", "failed_records",
                "created_at", "completed_at"
            )
        )
        
        # Configuration
        stats["auto_sync_enabled"] = self.config.auto_sync_enabled
        stats["auto_sync_interval_minutes"] = self.config.auto_sync_interval_minutes
        stats["auto_sync_last_run"] = self.config.auto_sync_last_run
        
        return stats
    
    def get_record_status(self, content_type: str, source_id: str) -> Optional[Dict]:
        """Get synchronization status for a specific record."""
        try:
            meta = SyncMetadata.objects.get(content_type=content_type, source_id=source_id)
            return {
                "source_id": meta.source_id,
                "destination_id": meta.destination_id,
                "sync_status": meta.sync_status,
                "last_operation": meta.last_operation,
                "last_sync_at": meta.last_sync_at,
                "last_source_updated_at": meta.last_source_updated_at,
                "last_destination_updated_at": meta.last_destination_updated_at,
                "error_count": meta.error_count,
                "last_error": meta.last_error,
                "last_error_at": meta.last_error_at,
                "has_conflict": meta.has_conflict,
                "conflict_details": meta.conflict_details,
            }
        except SyncMetadata.DoesNotExist:
            return None
    
    def retry_failed(self, content_type: str = None) -> int:
        """Retry all failed synchronizations."""
        qs = SyncMetadata.objects.filter(sync_status="failed")
        if content_type:
            qs = qs.filter(content_type=content_type)
        
        count = 0
        for meta in qs:
            meta.sync_status = "pending"
            meta.error_count = 0
            meta.last_error = ""
            meta.last_error_at = None
            meta.save()
            count += 1
        
        return count
    
    def resolve_conflict(self, content_type: str, source_id: str, 
                        resolution: str = "source_wins") -> bool:
        """Resolve a conflict by forcing synchronization."""
        try:
            meta = SyncMetadata.objects.get(
                content_type=content_type, 
                source_id=source_id,
                sync_status="conflict"
            )
            
            syncer_class = self.SYNCERS.get(content_type)
            if not syncer_class:
                return False
            
            record = syncer_class.source_model.objects.get(id=source_id)
            syncer = syncer_class(config=self.config)
            
            # Force sync by using the force parameter in the job
            # Create a temporary job with force=True
            temp_job = SyncJob.objects.create(
                job_type="single",
                module=source_id,
                initiated_by=None,
                dry_run=False,
                force=True,
                status="running",
            )
            syncer = syncer_class(job=temp_job, config=self.config)
            result = syncer.sync_record(record)
            
            if result.success:
                meta.has_conflict = False
                meta.conflict_details = {}
                meta.save()
                return True
            return False
        except Exception:
            return False
    
    def verify_sync(self) -> Dict[str, int]:
        """Verify synchronization integrity by comparing source and destination."""
        results = {"verified": 0, "mismatched": 0, "missing": 0, "errors": 0}
        
        for module_name, syncer_class in self.SYNCERS.items():
            synced_records = SyncMetadata.objects.filter(
                content_type=module_name, sync_status="synced"
            ).values_list("source_id", "destination_id")
            
            for source_id, dest_id in synced_records:
                try:
                    record = syncer_class.source_model.objects.get(id=source_id)
                    source_data = syncer_class.get_source_data(record)
                    dest_data = syncer_class.get_destination_data(source_id)
                    
                    if dest_data is None:
                        results["missing"] += 1
                    else:
                        has_conflict, conflicts = syncer_class.compare_and_detect_conflicts(source_data, dest_data)
                        if has_conflict:
                            results["mismatched"] += 1
                        else:
                            results["verified"] += 1
                except Exception:
                    results["errors"] += 1
        
        return results