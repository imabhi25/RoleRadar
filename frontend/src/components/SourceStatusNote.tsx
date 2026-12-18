import React, { useCallback, useEffect, useId, useRef, useState } from "react";
import { apiClient, type SourceStatus } from "../api/client";
import { formatPostedDate, formatSource } from "../utils/formatters";

// Match the backend /api/sources/status 24-hour freshness SLO when not supplied per-source.
const DEFAULT_STALE_HOURS = 24;
const HOUR_MS = 60 * 60 * 1000;
const MAX_TIMEOUT_MS = 2_147_483_647;
const refreshDate = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });

type SourceHealthState = "degraded" | "stale" | "unknown" | "healthy";
type BannerStatus = "healthy" | "degraded" | "stale" | "unknown" | "unavailable";

export interface SourceStatusNoteProps {
  /** "compact" renders a quiet one-line status strip that expands on click; "full" shows all details inline. */
  variant?: "compact" | "full";
}

const STATE_ORDER: Record<SourceHealthState, number> = {
  degraded: 0,
  stale: 1,
  unknown: 2,
  healthy: 3,
};

function resolveSloHours(source: SourceStatus): number {
  return typeof source.freshness_slo_hours === "number" &&
    Number.isFinite(source.freshness_slo_hours) &&
    source.freshness_slo_hours > 0
    ? source.freshness_slo_hours
    : DEFAULT_STALE_HOURS;
}

export const SourceStatusNote: React.FC<SourceStatusNoteProps> = ({ variant = "compact" }) => {
  const [sources, setSources] = useState<SourceStatus[] | "unavailable" | null>(null);
  const [now, setNow] = useState(() => Date.now());
  const [expanded, setExpanded] = useState(false);
  const detailsId = useId();
  const abortRef = useRef<AbortController | null>(null);

  const loadStatus = useCallback(() => {
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    apiClient
      .getSourceStatus(controller.signal)
      .then((data) => {
        if (controller.signal.aborted) return;
        setSources(Array.isArray(data) ? data : "unavailable");
        setNow(Date.now());
      })
      .catch(() => {
        if (!controller.signal.aborted) setSources("unavailable");
      });
  }, []);

  useEffect(() => {
    loadStatus();
    const handleVisibilityChange = () => {
      if (document.visibilityState === "visible") {
        loadStatus();
      }
    };
    document.addEventListener("visibilitychange", handleVisibilityChange);
    return () => {
      document.removeEventListener("visibilitychange", handleVisibilityChange);
      abortRef.current?.abort();
    };
  }, [loadStatus]);

  useEffect(() => {
    if (!Array.isArray(sources) || sources.length === 0) return;
    let earliestExpiry: number | null = null;
    for (const source of sources) {
      if (source.status === "stale" || (typeof source.companies_stale === "number" && source.companies_stale > 0)) {
        continue;
      }
      const sloMs = resolveSloHours(source) * HOUR_MS;
      const freshnessRaw = source.oldest_success_at !== undefined ? source.oldest_success_at : source.last_success_at;
      const freshnessTs = Date.parse(freshnessRaw ?? "");
      if (!Number.isFinite(freshnessTs)) continue;
      const expiry = freshnessTs + sloMs;
      if (expiry > now && (earliestExpiry === null || expiry < earliestExpiry)) {
        earliestExpiry = expiry;
      }
    }
    if (earliestExpiry === null) return;
    const delay = Math.min(Math.max(0, earliestExpiry - now) + 50, MAX_TIMEOUT_MS);
    const timer = window.setTimeout(() => {
      setNow(Date.now());
      loadStatus();
    }, delay);
    return () => window.clearTimeout(timer);
  }, [sources, now, loadStatus]);

  if (sources === null) return null;
  if (sources === "unavailable") {
    if (variant === "compact") {
      return (
        <div className="source-status source-status--compact source-status--neutral" role="status" data-status="unavailable">
          <button
            type="button"
            className="source-status-toggle"
            aria-expanded={expanded}
            aria-controls={detailsId}
            onClick={() => setExpanded((prev) => !prev)}
          >
            <span className="source-status-dot source-status-dot--neutral" aria-hidden="true" />
            <span className="source-status-summary">Source status unavailable</span>
            <svg className={`source-status-chevron${expanded ? " is-expanded" : ""}`} width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
              <path d="m6 9 6 6 6-6" />
            </svg>
          </button>
          {expanded && (
            <div id={detailsId} className="source-status-details">
              <p>Source refresh status unavailable.</p>
            </div>
          )}
        </div>
      );
    }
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

  const stale: string[] = [];
  const staleSloHours = new Set<number>();
  let latestSuccess: number | null = null;

  const classified = sources.map((source) => {
    const sloHours = resolveSloHours(source);
    const cutoff = now - sloHours * HOUR_MS;

    const latestTs = Date.parse(source.last_success_at ?? "");
    if (Number.isFinite(latestTs) && (latestSuccess === null || latestTs > latestSuccess)) {
      latestSuccess = latestTs;
    }

    const freshnessRaw = source.oldest_success_at !== undefined ? source.oldest_success_at : source.last_success_at;
    const freshnessTs = Date.parse(freshnessRaw ?? "");
    const hasFreshnessTs = Number.isFinite(freshnessTs);

    const isServerStale =
      source.status === "stale" ||
      (typeof source.companies_stale === "number" && source.companies_stale > 0);
    const isClockStale = !hasFreshnessTs || freshnessTs < cutoff;
    const isStale = isServerStale || isClockStale;
    if (isStale) {
      stale.push(source.source_name);
      staleSloHours.add(sloHours);
    }

    const isDegraded = source.companies_degraded > 0 || source.status === "degraded";
    const state: SourceHealthState = isDegraded
      ? "degraded"
      : isStale
      ? "stale"
      : source.status === "healthy"
      ? "healthy"
      : "unknown";

    return { source, state, isDegraded, isStale };
  });

  const degraded = classified.filter((item) => item.isDegraded).map((item) => item.source);
  const count = degraded.reduce((sum, source) => sum + source.companies_degraded, 0);
  const delayedCount = classified.filter((item) => item.isDegraded || item.isStale).length;
  const latest = latestSuccess === null ? null : new Date(latestSuccess);
  const relativeTime = latest ? (formatPostedDate(latest.toISOString(), now) ?? refreshDate.format(latest)) : null;
  const displaySloHours = staleSloHours.size === 1 ? [...staleSloHours][0] : DEFAULT_STALE_HOURS;

  const bannerStatus: BannerStatus =
    sources.length === 0
      ? "unavailable"
      : degraded.length > 0
      ? "degraded"
      : stale.length > 0
      ? "stale"
      : latest === null || classified.some((item) => item.state === "unknown")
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

  const dotToneClass =
    bannerStatus === "healthy"
      ? "source-status-dot--healthy"
      : bannerStatus === "degraded" || bannerStatus === "stale"
      ? "source-status-dot--warning"
      : "source-status-dot--neutral";

  const badgeLabel =
    bannerStatus === "healthy"
      ? "All sources healthy"
      : bannerStatus === "degraded" || bannerStatus === "stale"
      ? "Partial source freshness"
      : bannerStatus === "unavailable"
      ? "Source status unavailable"
      : "Source status incomplete";

  const sortedSources = [...classified].sort(
    (a, b) => STATE_ORDER[a.state] - STATE_ORDER[b.state]
  );

  const detailsBody = (
    <>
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
                ? item.source.companies_stale && item.source.companies_stale > 0
                  ? `${item.source.companies_stale} stale`
                  : "Stale"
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
          No successful refresh in the last {displaySloHours} hours for {stale.join(", ")}.
        </p>
      )}
    </>
  );

  if (variant === "compact") {
    return (
      <div className={`source-status source-status--compact ${toneClass}`} role="status" data-status={bannerStatus}>
        <button
          type="button"
          className="source-status-toggle"
          aria-expanded={expanded}
          aria-controls={detailsId}
          onClick={() => setExpanded((prev) => !prev)}
        >
          <span className={`source-status-dot ${dotToneClass}`} aria-hidden="true" />
          <span className="source-status-summary">
            {sources.length === 0 ? (
              "Source status unavailable"
            ) : delayedCount > 0 ? (
              <>
                {latest ? (
                  <>Updated <time dateTime={latest.toISOString()} title={refreshDate.format(latest)}>{relativeTime}</time></>
                ) : (
                  "No refresh yet"
                )}
                {" · "}
                {delayedCount} {delayedCount === 1 ? "source" : "sources"} delayed
              </>
            ) : bannerStatus === "healthy" && latest ? (
              <>
                Updated <time dateTime={latest.toISOString()} title={refreshDate.format(latest)}>{relativeTime}</time>
                {" · All sources healthy"}
              </>
            ) : latest ? (
              <>
                Updated <time dateTime={latest.toISOString()} title={refreshDate.format(latest)}>{relativeTime}</time>
                {" · Source status incomplete"}
              </>
            ) : (
              "No successful source refresh recorded yet."
            )}
          </span>
          <svg className={`source-status-chevron${expanded ? " is-expanded" : ""}`} width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
            <path d="m6 9 6 6 6-6" />
          </svg>
        </button>
        {expanded && (
          <div id={detailsId} className="source-status-details">
            <p className="source-status-timestamp">
              {latest ? (
                <>Latest successful source refresh on <time dateTime={latest.toISOString()}>{refreshDate.format(latest)}</time></>
              ) : "No successful source refresh recorded yet."}
            </p>
            {detailsBody}
          </div>
        )}
      </div>
    );
  }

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
      {detailsBody}
    </div>
  );
};
