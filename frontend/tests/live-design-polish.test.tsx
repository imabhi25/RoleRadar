import { describe, it, expect } from 'vitest';
import { render, screen } from '@testing-library/react';
import { JobCard } from '../src/components/JobCard';
import { groupDuplicatePostings } from '../src/utils/groupJobs';
import { prettyLocationLabel, summarizeLocations } from '../src/utils/locations';
import { parseAndSanitizeJobDescription } from '../src/utils/sanitizeDescription';
import type { JobSummary } from '../src/api/client';

function makeJob(overrides: Partial<JobSummary> = {}): JobSummary {
  return {
    job_id: 'workday:cibc.wd3/search/Java-Application-Developer_2625656',
    company: 'CIBC',
    title: 'Java Application Developer',
    location: 'Toronto, Ontario, Canada',
    country: 'Canada',
    locations: [{ location: 'Toronto, Ontario, Canada', country: 'Canada' }],
    role_type: 'full_time',
    workplace_type: 'unspecified',
    experience_level: 'entry',
    posted_at: '2026-12-18T00:00:00Z',
    source_name: 'workday',
    skills: [],
    ...overrides,
  };
}

describe('live design polish', () => {
  it('collapses identical back-to-back postings into one card with openingCount, keeping genuinely different roles separate', () => {
    const a = makeJob({ job_id: 'cibc-1' });
    const b = makeJob({ job_id: 'cibc-2' });
    const differentWorkplace = makeJob({ job_id: 'cibc-3', workplace_type: 'remote' });
    const differentRole = makeJob({ job_id: 'cibc-4', role_type: 'internship' });

    const grouped = groupDuplicatePostings([a, b, differentWorkplace, differentRole]);
    expect(grouped).toHaveLength(3);
    expect(grouped[0]).toMatchObject({ job: a, openingCount: 2, jobIds: ['cibc-1', 'cibc-2'] });
    expect(grouped[1].openingCount).toBe(1);
    expect(grouped[2].openingCount).toBe(1);

    render(<JobCard job={a} openingCount={2} onClick={() => {}} />);
    expect(screen.getByText('2 openings')).toBeInTheDocument();
  });

  it('strips street addresses including Pky and formats Canadian bare cities with province', () => {
    expect(prettyLocationLabel('90 WESTERN PKY:BEDFORD', 'Canada')).toBe('Bedford, NS');
    const summary = summarizeLocations({
      location: 'Canada',
      country: 'Canada',
      locations: [{ location: 'Canada', country: 'Canada', source_location: '90 WESTERN PKY:BEDFORD' }],
    });
    expect(summary.primary).toBe('Bedford, NS');
  });

  it('turns bare URLs in plain-text and HTML job descriptions into safe new-tab links without touching existing links', () => {
    const html = parseAndSanitizeJobDescription(
      '<p>Apply at https://careers.example.com/students/2027. See <a href="https://example.com/faq">FAQ</a> (https://example.com/info).</p>'
    ).html;
    const container = document.createElement('div');
    container.innerHTML = html;
    const links = Array.from(container.querySelectorAll('a'));
    expect(links.map((a) => a.getAttribute('href'))).toEqual([
      'https://careers.example.com/students/2027',
      'https://example.com/faq',
      'https://example.com/info',
    ]);
    for (const a of links) {
      expect(a.getAttribute('target')).toBe('_blank');
      expect(a.getAttribute('rel')).toContain('noopener');
    }
    expect(container.textContent).toContain('https://careers.example.com/students/2027.');
    expect(container.textContent).toContain('(https://example.com/info).');
  });
});
