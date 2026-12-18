import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { SourceStatusNote } from '../src/components/SourceStatusNote';
import StatsView from '../src/components/StatsView';
import { apiClient, type SourceStatus } from '../src/api/client';

const source = (over: Partial<SourceStatus>): SourceStatus => ({
  source_name: 'lever', status: 'healthy', companies_tracked: 6, companies_ok: 6, companies_degraded: 0,
  active_jobs: 10, last_success_at: '2026-11-25T14:00:00Z', last_attempt_at: '2026-11-25T14:00:00Z', ...over,
});

describe('per-source refresh status', () => {
  beforeEach(() => { vi.setSystemTime(new Date('2026-11-25T15:00:00Z')); });
  afterEach(() => { vi.useRealTimers(); });

  it('shows the latest successful refresh and names failed employer sources without showing healthy overall status', async () => {
    vi.spyOn(apiClient, 'getSourceStatus').mockResolvedValue([
      source({}),
      source({ source_name: 'workday', status: 'degraded', companies_degraded: 2, last_success_at: '2026-11-25T12:00:00Z' }),
    ]);
    render(<SourceStatusNote variant="full" />);
    expect(await screen.findByTestId('source-degraded')).toHaveTextContent(/2 employers could not be fully refreshed.*workday/);
    expect(screen.getByRole('status')).toHaveAttribute('data-status', 'degraded');
    expect(screen.getByText('Partial source freshness')).toBeInTheDocument();
    expect(screen.queryByText('All sources healthy')).not.toBeInTheDocument();
    const workdayPill = screen.getByTestId('source-pill-workday');
    const leverPill = screen.getByTestId('source-pill-lever');
    expect(workdayPill).toHaveAttribute('data-source-state', 'degraded');
    expect(workdayPill).toHaveTextContent('Workday · 2 degraded');
    expect(leverPill).toHaveAttribute('data-source-state', 'healthy');
    expect(workdayPill.compareDocumentPosition(leverPill) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(screen.getByRole('time')).toHaveAttribute('datetime', '2026-11-25T14:00:00.000Z');
    expect(screen.queryByText(/last 24 hours/)).not.toBeInTheDocument();
  });

  it('flags a source after 24 hours without a success even if its last attempt passed', async () => {
    vi.spyOn(apiClient, 'getSourceStatus').mockResolvedValue([
      source({}),
      source({ source_name: 'ashby', last_success_at: '2026-11-24T20:00:00Z' }),
      source({ source_name: 'shopify', last_success_at: '2026-11-24T12:00:00Z' }),
      source({ source_name: 'greenhouse', last_success_at: null }),
    ]);
    render(<SourceStatusNote variant="full" />);
    expect(await screen.findByText('No successful refresh in the last 24 hours for shopify, greenhouse.')).toBeInTheDocument();
    expect(screen.getByRole('status')).toHaveAttribute('data-status', 'stale');
    expect(screen.getByText('Partial source freshness')).toBeInTheDocument();
    expect(screen.getByTestId('source-pill-ashby')).toHaveAttribute('data-source-state', 'healthy');
    expect(screen.getByTestId('source-pill-shopify')).toHaveAttribute('data-source-state', 'stale');
    expect(screen.getByTestId('source-pill-shopify')).toHaveTextContent('Shopify · Stale');
    expect(screen.getByTestId('source-pill-greenhouse')).toHaveAttribute('data-source-state', 'stale');
    expect(screen.queryByTestId('source-degraded')).not.toBeInTheDocument();
  });

  it('shows healthy status only when all sources are healthy and fresh', async () => {
    vi.spyOn(apiClient, 'getSourceStatus').mockResolvedValue([
      source({ source_name: 'lever' }),
      source({ source_name: 'workday' }),
    ]);
    render(<SourceStatusNote variant="full" />);
    expect(await screen.findByText('All sources healthy')).toBeInTheDocument();
    expect(screen.getByRole('status')).toHaveAttribute('data-status', 'healthy');
    expect(screen.getByTestId('source-pill-lever')).toHaveTextContent('Lever · Healthy');
    expect(screen.getByTestId('source-pill-workday')).toHaveTextContent('Workday · Healthy');
  });

  it('distinguishes a source that is both degraded and stale', async () => {
    vi.spyOn(apiClient, 'getSourceStatus').mockResolvedValue([
      source({ source_name: 'workday', status: 'degraded', companies_degraded: 3, last_success_at: '2026-11-24T10:00:00Z' }),
    ]);
    render(<SourceStatusNote variant="full" />);
    expect(await screen.findByTestId('source-pill-workday')).toHaveTextContent('Workday · Degraded & stale');
    expect(screen.getByRole('status')).toHaveAttribute('data-status', 'degraded');
  });

  it('shows when no refresh has been recorded or the status endpoint is unavailable', async () => {
    const getStatus = vi.spyOn(apiClient, 'getSourceStatus').mockResolvedValue([]);
    const { rerender } = render(<SourceStatusNote variant="full" />);
    expect(await screen.findByText('No successful source refresh recorded yet.')).toBeInTheDocument();
    expect(screen.getByRole('status')).toHaveAttribute('data-status', 'unavailable');
    getStatus.mockRejectedValue(new Error('500'));
    rerender(<SourceStatusNote variant="full" key="again" />);
    expect(await screen.findByText('Source refresh status unavailable.')).toBeInTheDocument();
    expect(screen.getByRole('status')).toHaveAttribute('data-status', 'unavailable');
  });

  it('honors server stale status and oldest_success_at even when one employer succeeded recently', async () => {
    vi.spyOn(apiClient, 'getSourceStatus').mockResolvedValue([
      source({
        source_name: 'workday',
        status: 'stale',
        companies_stale: 3,
        last_success_at: '2026-11-25T14:00:00Z',
        oldest_success_at: '2026-11-24T09:00:00Z',
        freshness_slo_hours: 24,
      }),
    ]);
    render(<SourceStatusNote variant="full" />);
    expect(await screen.findByRole('status')).toHaveAttribute('data-status', 'stale');
    expect(screen.getByText('Partial source freshness')).toBeInTheDocument();
    expect(screen.queryByText('All sources healthy')).not.toBeInTheDocument();
    expect(screen.getByTestId('source-pill-workday')).toHaveAttribute('data-source-state', 'stale');
    expect(screen.getByTestId('source-pill-workday')).toHaveTextContent('Workday · 3 stale');
  });

  it('honors per-source freshness_slo_hours from the backend', async () => {
    vi.spyOn(apiClient, 'getSourceStatus').mockResolvedValue([
      source({
        source_name: 'greenhouse',
        status: 'healthy',
        last_success_at: '2026-11-25T07:00:00Z', // 8 hours ago (< 24h, > 6h)
        freshness_slo_hours: 6,
      }),
    ]);
    render(<SourceStatusNote variant="full" />);
    expect(await screen.findByTestId('source-stale')).toHaveTextContent(
      'No successful refresh in the last 6 hours for greenhouse.'
    );
    expect(screen.getByRole('status')).toHaveAttribute('data-status', 'stale');
  });

  it('preserves degraded and stale failure states when all timestamps are null', async () => {
    const getStatus = vi.spyOn(apiClient, 'getSourceStatus').mockResolvedValue([
      source({
        source_name: 'workday',
        status: 'degraded',
        companies_degraded: 2,
        last_success_at: null,
        oldest_success_at: null,
      }),
    ]);
    const { rerender } = render(<SourceStatusNote variant="full" />);
    expect(await screen.findByRole('status')).toHaveAttribute('data-status', 'degraded');
    expect(screen.getByText('Partial source freshness')).toBeInTheDocument();
    expect(screen.getByTestId('source-pill-workday')).toHaveTextContent('Workday · Degraded & stale');

    getStatus.mockResolvedValue([
      source({
        source_name: 'workday',
        status: 'stale',
        companies_degraded: 0,
        companies_stale: 4,
        last_success_at: null,
        oldest_success_at: null,
      }),
    ]);
    rerender(<SourceStatusNote variant="full" key="stale-null" />);
    expect(await screen.findByRole('status')).toHaveAttribute('data-status', 'stale');
    expect(screen.getByText('Partial source freshness')).toBeInTheDocument();
    expect(screen.getByTestId('source-pill-workday')).toHaveTextContent('Workday · 4 stale');
  });

  it('refreshes status when returning to a visible tab', async () => {
    const getStatus = vi
      .spyOn(apiClient, 'getSourceStatus')
      .mockResolvedValueOnce([source({ source_name: 'workday' })])
      .mockResolvedValueOnce([
        source({
          source_name: 'workday',
          status: 'stale',
          companies_stale: 2,
          oldest_success_at: '2026-11-24T09:00:00Z',
        }),
      ]);
    render(<SourceStatusNote variant="full" />);
    expect(await screen.findByText('All sources healthy')).toBeInTheDocument();
    expect(getStatus).toHaveBeenCalledTimes(1);

    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    fireEvent(document, new Event('visibilitychange'));

    await waitFor(() => expect(getStatus).toHaveBeenCalledTimes(2));
    expect(await screen.findByText('Partial source freshness')).toBeInTheDocument();
    expect(screen.getByRole('status')).toHaveAttribute('data-status', 'stale');
  });

  it('transitions from healthy to stale when the SLO threshold expires', async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-11-25T15:00:00Z'));
    vi.spyOn(apiClient, 'getSourceStatus').mockResolvedValue([
      source({
        source_name: 'workday',
        status: 'healthy',
        last_success_at: '2026-11-24T15:01:00Z', // expires in 1 minute
        oldest_success_at: '2026-11-24T15:01:00Z',
        freshness_slo_hours: 24,
      }),
    ]);

    render(<SourceStatusNote variant="full" />);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(screen.getByRole('status')).toHaveAttribute('data-status', 'healthy');
    expect(screen.getByText('All sources healthy')).toBeInTheDocument();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(61_000);
    });
    expect(screen.getByRole('status')).toHaveAttribute('data-status', 'stale');
    expect(screen.getByText('Partial source freshness')).toBeInTheDocument();
  });

  it('defaults to a one-line compact status that hides Partial source freshness until expanded', async () => {
    vi.useRealTimers();
    const now = Date.now();
    const oneHourAgo = new Date(now - 60 * 60 * 1000).toISOString();
    const twoDaysAgo = new Date(now - 48 * 60 * 60 * 1000).toISOString();
    vi.spyOn(apiClient, 'getSourceStatus').mockResolvedValue([
      source({ source_name: 'lever', last_success_at: oneHourAgo }),
      source({ source_name: 'workday', status: 'degraded', companies_degraded: 2, last_success_at: twoDaysAgo }),
      source({ source_name: 'shopify', last_success_at: twoDaysAgo }),
    ]);

    render(<SourceStatusNote />);
    const toggle = await screen.findByRole('button', { name: /Updated 1 hour ago · 2 sources delayed/i });
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    expect(screen.queryByText('Partial source freshness')).not.toBeInTheDocument();
    expect(screen.queryByTestId('source-status-list')).not.toBeInTheDocument();

    await userEvent.click(toggle);
    expect(toggle).toHaveAttribute('aria-expanded', 'true');
    expect(screen.getByTestId('source-status-list')).toBeInTheDocument();
    expect(screen.getByTestId('source-pill-workday')).toHaveTextContent('Workday · Degraded & stale');
    expect(screen.getByTestId('source-degraded')).toHaveTextContent(/2 employers/);
  });

  it('renders full source health details directly on the Stats page', async () => {
    vi.spyOn(apiClient, 'getSourceStatus').mockResolvedValue([
      source({ source_name: 'lever' }),
      source({ source_name: 'workday', status: 'degraded', companies_degraded: 2, last_success_at: '2026-11-25T12:00:00Z' }),
    ]);
    vi.spyOn(apiClient, 'getOverview').mockResolvedValue({ total_postings: 10, total_companies: 2, total_locations: 3, total_skills: 5 });
    vi.spyOn(apiClient, 'getCountries').mockResolvedValue([]);
    vi.spyOn(apiClient, 'getSkills').mockResolvedValue([]);
    vi.spyOn(apiClient, 'getRoleStats').mockResolvedValue([]);
    vi.spyOn(apiClient, 'getWorkplaceStats').mockResolvedValue([]);
    vi.spyOn(apiClient, 'getCompanyStats').mockResolvedValue([]);

    render(<StatsView onBackToJobs={() => {}} onSkillClick={() => {}} />);
    expect(await screen.findByText('Partial source freshness')).toBeInTheDocument();
    expect(screen.getByTestId('source-status-list')).toBeInTheDocument();
    expect(screen.getByTestId('source-degraded')).toBeInTheDocument();
  });
});
