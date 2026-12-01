import React, { useEffect, useState } from "react";
import { apiClient, type SourceStatus } from "../api/client";
import { formatSource } from "../utils/formatters";

// Match the backend /api/sources/status 24-hour freshness SLO.
const STALE_HOURS = 24;
const refreshDate = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });

type SourceHealthState = "degraded" | "stale" | "unknown" | "healthy";
type BannerStatus = "healthy" | "degraded" | "stale" | "unknown" | "unavailable";

const STATE_ORDER: Record<SourceHealthState, number> = {
  degraded: 0,
  stale: 1,
  unknown: 2,
  healthy: 3,
};

export const SourceStatusNote: React.FC = () => {
  const [sources, setSources] = useState<SourceStatus[] | "unavailable" | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    apiClient
      .getSourceStatus(controller.signal)
      .then((data) => {
        if (!controller.signal.aborted) setSources(data);
      })
      .catch(() => {
        if (!controller.signal.aborted) setSources("unavailable");
      });
    return () => controller.abort();
  }, []);

  if (sources === null) return null;
  if (sources === "unavailable") {
    return (
      <div className="source-status source-status--neutral" role="status" data-status="unavailable">
        <div className="source-status-header">
          <span className="source-status-badge source-status-badge--neutral">
            <span className="source-status-dot" aria-hidden="true" />
            Source status unavailable
          </span>
        </div>
        <p>Source refresh status unavailable.</p>
      </div>
    );
  }

  const cutoff = Date.now() - STALE_HOURS * 60 * 60 * 1000;
  const stale: string[] = [];
  let latestSuccess: number | null = null;

  const classified = sources.map((source) => {
    const timestamp = Date.parse(source.last_success_at ?? "");
    const hasSuccess = Number.isFinite(timestamp);
    if (hasSuccess && (latestSuccess === null || timestamp > latestSuccess)) {
      latestSuccess = timestamp;
    }
    const isStale = !hasSuccess || timestamp < cutoff;
    if (isStale) stale.push(source.source_name);

    const isDegraded = source.companies_degraded > 0 || source.status === "degraded";
    const state: SourceHealthState = isDegraded
      ? "degraded"
      : isStale
      ? "stale"
      : source.status === "unknown"
      ? "unknown"
      : "healthy";

    return { source, state, isDegraded, isStale };
  });

  const degraded = classified.filter((item) => item.isDegraded).map((item) => item.source);
  const count = degraded.reduce((sum, source) => sum + source.companies_degraded, 0);
  const latest = latestSuccess === null ? null : new Date(latestSuccess);

  const bannerStatus: BannerStatus =
    sources.length === 0 || latest === null
      ? "unavailable"
      : degraded.length > 0
      ? "degraded"
      : stale.length > 0
      ? "stale"
      : classified.some((item) => item.state === "unknown")
      ? "unknown"
      : "healthy";

  const toneClass =
    bannerStatus === "healthy"
      ? "source-status--healthy"
      : bannerStatus === "degraded" || bannerStatus === "stale"
      ? "source-status--warning"
      : "source-status--neutral";

  const badgeToneClass =
    bannerStatus === "healthy"
      ? "source-status-badge--healthy"
      : bannerStatus === "degraded" || bannerStatus === "stale"
      ? "source-status-badge--warning"
      : "source-status-badge--neutral";

  const badgeLabel =
    bannerStatus === "healthy"
      ? "All sources healthy"
      : bannerStatus === "degraded" || bannerStatus === "stale"
      ? "Partial source freshness"
      : "Source status incomplete";

  const sortedSources = [...classified].sort(
    (a, b) => STATE_ORDER[a.state] - STATE_ORDER[b.state]
  );

  return (
    <div className={`source-status ${toneClass}`} role="status" data-status={bannerStatus}>
      <div className="source-status-header">
        <span className={`source-status-badge ${badgeToneClass}`}>
          <span className="source-status-dot" aria-hidden="true" />
          {badgeLabel}
        </span>
        <p className="source-status-timestamp">
          {latest ? (
            <>Latest successful source refresh on <time dateTime={latest.toISOString()}>{refreshDate.format(latest)}</time></>
          ) : "No successful source refresh recorded yet."}
        </p>
      </div>
      {sortedSources.length > 0 && (
        <ul className="source-status-list" data-testid="source-status-list" aria-label="Per-source refresh health">
          {sortedSources.map((item) => {
            const name = formatSource(item.source.source_name);
            const detail =
              item.isDegraded && item.isStale
                ? "Degraded & stale"
                : item.isDegraded
                ? item.source.companies_degraded > 0
                  ? `${item.source.companies_degraded} degraded`
                  : "Degraded"
                : item.isStale
                ? "Stale"
                : item.state === "unknown"
                ? "Unknown"
                : "Healthy";
            return (
              <li
                key={item.source.source_name}
                className={`source-pill source-pill--${item.state}`}
                data-testid={`source-pill-${item.source.source_name}`}
                data-source-state={item.state}
              >
                <span className="source-status-dot" aria-hidden="true" />
                <span>{name} · {detail}</span>
              </li>
            );
          })}
        </ul>
      )}
      {count > 0 && (
        <p data-testid="source-degraded">
          {count} {count === 1 ? "employer" : "employers"} could not be fully refreshed on their latest attempt
          {" "}({degraded.map((source) => source.source_name).join(", ")}). Existing listings may be out of date.
        </p>
      )}
      {stale.length > 0 && (
        <p data-testid="source-stale">
          No successful refresh in the last {STALE_HOURS} hours for {stale.join(", ")}.
        </p>
      )}
    </div>
  );
};
