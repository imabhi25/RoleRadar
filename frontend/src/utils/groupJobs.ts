import type { JobSummary } from "../api/client";
import { getJobCardCompensation } from "./compensation";
import { formatJobTitle } from "./formatters";
import { summarizeLocations, type LocationPreference } from "./locations";

export interface GroupedJob {
  /** Representative posting shown on the card (first in API order). */
  job: JobSummary;
  /** Number of identical postings collapsed into this card (1 when unique). */
  openingCount: number;
  /** All job_ids represented by this card. */
  jobIds: string[];
}

function normalizePart(value: string | null | undefined): string {
  return (value || "").trim().toLowerCase().replace(/\s+/g, " ");
}

/**
 * Builds a deduplication key for cards that represent multiple openings of the exact same role.
 * Postings only merge when they match on company + title + primary location AND share role type,
 * workplace type, experience level, academic term, and advertised compensation — so genuinely
 * different roles (e.g. Intern vs New Grad, Remote vs On-site, Summer vs Fall) stay separate.
 */
function buildGroupKey(job: JobSummary, preference?: LocationPreference): string {
  const company = normalizePart(job.company);
  const title = normalizePart(formatJobTitle(job.title));
  const location = normalizePart(summarizeLocations(job, preference).primary);
  const role = normalizePart(job.role_type);
  const workplace = normalizePart(job.workplace_type);
  const experience = normalizePart(job.experience_level);
  const term = `${normalizePart(job.term_season)}:${job.term_year ?? ""}`;
  const comp = normalizePart(getJobCardCompensation(job.compensation, job.country));
  return [company, title, location, role, workplace, experience, term, comp].join("\u0000");
}

export function groupDuplicatePostings(
  jobs: JobSummary[],
  preference?: LocationPreference
): GroupedJob[] {
  const groups: GroupedJob[] = [];
  const byKey = new Map<string, GroupedJob>();

  for (const job of jobs) {
    const key = buildGroupKey(job, preference);
    const existing = byKey.get(key);
    if (existing) {
      existing.openingCount += 1;
      existing.jobIds.push(job.job_id);
    } else {
      const entry: GroupedJob = {
        job,
        openingCount: 1,
        jobIds: [job.job_id],
      };
      byKey.set(key, entry);
      groups.push(entry);
    }
  }

  return groups;
}
