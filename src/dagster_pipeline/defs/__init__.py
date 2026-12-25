"""Dagster definitions for the GTFS-RT compaction pipeline."""

import os

import dagster as dg

from dagster_pipeline.defs.assets import (
    bucket_inventory,
    feeds_metadata,
    service_alerts_parquet,
    trip_updates_tables,
    vehicle_positions_parquet,
)
from dagster_pipeline.defs.geoparquet_patch import geoparquet_patch_job
from dagster_pipeline.defs.resources import GCSResource, SecretManagerResource
from dagster_pipeline.defs.schedules import (
    bucket_inventory_schedule,
    inventory_job,
    service_alerts_compaction_job,
    service_alerts_schedule,
    trip_updates_compaction_job,
    trip_updates_schedule,
    vehicle_positions_compaction_job,
    vehicle_positions_schedule,
)
from dagster_pipeline.defs.sensors import feed_discovery_sensor

defs = dg.Definitions(
    assets=[
        vehicle_positions_parquet,
        trip_updates_tables,
        service_alerts_parquet,
        feeds_metadata,
        bucket_inventory,
    ],
    jobs=[
        vehicle_positions_compaction_job,
        trip_updates_compaction_job,
        service_alerts_compaction_job,
        inventory_job,
        # One-off operator job, no schedule (specs/behaviors/geoparquet.md)
        geoparquet_patch_job,
    ],
    schedules=[
        vehicle_positions_schedule,
        trip_updates_schedule,
        service_alerts_schedule,
        bucket_inventory_schedule,
    ],
    sensors=[
        feed_discovery_sensor,
    ],
    resources={
        "gcs": GCSResource(
            project_id=os.environ.get("GCP_PROJECT_ID"),
            protobuf_bucket=os.environ.get("GCS_BUCKET_RT_PROTOBUF", ""),
            parquet_bucket=os.environ.get("GCS_BUCKET_RT_PARQUET", ""),
        ),
        "secret_manager": SecretManagerResource(
            project_id=os.environ.get("GCP_PROJECT_ID", ""),
            agencies_secret_id=os.environ.get("AGENCIES_SECRET_ID", "agencies-config"),
        ),
    },
)
