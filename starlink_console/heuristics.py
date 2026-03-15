from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from starlink_location_monitor import haversine_m

from .config import AppConfig, ReferenceProfile


@dataclass(slots=True)
class HealthAssessment:
    level: str
    title: str
    summary: str
    reference_offset_m: float | None = None
    source_divergence_m: float | None = None


def assess_health(
    config: AppConfig,
    selected_fix: dict | None,
    grpc_fix: dict | None,
    gdl90_fix: dict | None,
    reference: ReferenceProfile | None,
) -> HealthAssessment:
    if selected_fix is None:
        return HealthAssessment(
            level="critical",
            title="No Active Position",
            summary="Neither Starlink gRPC nor ForeFlight GDL-90 is currently producing a usable fix.",
        )

    ref_offset = None
    if reference:
        ref_offset = haversine_m(
            reference.latitude,
            reference.longitude,
            selected_fix["lat"],
            selected_fix["lon"],
        )

    divergence = None
    if grpc_fix and gdl90_fix:
        divergence = haversine_m(
            grpc_fix["lat"],
            grpc_fix["lon"],
            gdl90_fix["lat"],
            gdl90_fix["lon"],
        )

    uncertainty = selected_fix.get("uncertainty_m")
    reasons: list[str] = []
    level = "ok"
    title = "Nominal"

    if uncertainty is not None and uncertainty >= config.alert_uncertainty_threshold_m:
        level = "warning"
        title = "Possible RF Degradation"
        reasons.append(
            f"Starlink uncertainty is elevated at {uncertainty:.1f} m."
        )

    if divergence is not None and divergence >= config.alert_divergence_threshold_m:
        level = "critical"
        title = "Possible Spoofing Divergence"
        reasons.append(
            f"gRPC and ForeFlight positions differ by {divergence:.1f} m."
        )

    if ref_offset is not None and ref_offset >= config.alert_reference_threshold_m:
        if level == "ok":
            level = "warning"
            title = "Reference Offset High"
        reasons.append(
            f"The active position is {ref_offset:.1f} m away from the configured reference."
        )

    if grpc_fix is None or gdl90_fix is None:
        if level == "ok":
            level = "warning"
            title = "Single-Source Operation"
        missing = "gRPC" if grpc_fix is None else "ForeFlight"
        reasons.append(f"{missing} telemetry is currently unavailable.")

    if selected_fix.get("sog_kt") is not None and reference and selected_fix["sog_kt"] > 2.0 and ref_offset and ref_offset > 10:
        if level == "ok":
            level = "warning"
            title = "Motion Detected"
        reasons.append(
            f"Measured speed is {selected_fix['sog_kt']:.1f} kt while the active reference is configured as a fixed point."
        )

    if not reasons:
        reasons.append(
            "Both Starlink sources are coherent and the selected feed remains within configured tolerance."
        )

    return HealthAssessment(
        level=level,
        title=title,
        summary=" ".join(reasons),
        reference_offset_m=ref_offset,
        source_divergence_m=divergence,
    )
