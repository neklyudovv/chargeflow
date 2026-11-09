import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { App } from './App';

const wrapper = () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={client}><App /></QueryClientProvider>);
};

const response = (data: unknown) => new Response(JSON.stringify({
  currency: 'USD',
  from: '2026-01-01',
  to: '2026-02-01',
  data,
}), { status: 200, headers: { 'Content-Type': 'application/json' } });

function metricResponse(url: string) {
  if (url.includes('/overview')) return response({ mrr: '100', collected: '50', active_subscriptions: 2, trials: 1, arpu: '50', sparkline: [], churn_rate_30d: 0 });
  if (url.includes('/mrr/movement')) return response({ new: '100', churn: '0', reactivation: '0', series: [] });
  if (url.includes('/subscriptions/funnel')) return response({ trials: 1, converted: 0, conversion_rate: 0 });
  if (url.includes('/subscriptions/timeseries')) return response([]);
  if (url.includes('/churn')) return response({ logo_churn: 0, revenue_churn: 0, opening_customers: 2, opening_mrr: '100', voluntary_cancellations: 0, non_payment_cancellations: 0 });
  if (url.includes('/payments/health')) return response({ successful_attempts: 1, failed_attempts: 0, success_rate: 1, recovered_amount: '0', recovery_rate: 0, at_risk_mrr: '0', series: [], declines: [], attempts_to_success: [] });
  return response([]);
}

describe('App session lifecycle', () => {
  const localSetItem = vi.fn();
  const sessionSetItem = vi.fn();

  beforeEach(() => {
    vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
    vi.stubGlobal('URL', { ...URL, createObjectURL: vi.fn(() => 'blob:test'), revokeObjectURL: vi.fn() });
    Object.defineProperty(window, 'localStorage', { configurable: true, value: { setItem: localSetItem } });
    Object.defineProperty(window, 'sessionStorage', { configurable: true, value: { setItem: sessionSetItem } });
    localSetItem.mockClear();
    sessionSetItem.mockClear();
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it('refreshes the analytics token while retaining the original credential only in memory', async () => {
    const fetchMock = vi.fn(async (input: string | URL | Request) => {
      const url = String(input);
      if (url.includes('/api/v1/analytics/token/')) {
        return new Response(JSON.stringify({ access_token: 'jwt', token_type: 'Bearer', expires_in: 1 }), { status: 200 });
      }
      return metricResponse(url);
    });
    vi.stubGlobal('fetch', fetchMock);
    wrapper();

    fireEvent.change(screen.getByLabelText('API key or token'), { target: { value: 'cf_secret' } });
    fireEvent.click(screen.getByRole('button', { name: 'Connect' }));
    await screen.findByRole('heading', { name: 'Billing analytics' });
    await waitFor(() => expect(fetchMock.mock.calls.filter(([url]) => String(url).includes('/analytics/token/'))).toHaveLength(2), { timeout: 2_500 });

    expect(localSetItem).not.toHaveBeenCalled();
    expect(sessionSetItem).not.toHaveBeenCalled();
  });

  it('clears cached project results and aborts in-flight requests on disconnect', async () => {
    let metricSignal: AbortSignal | undefined;
    const fetchMock = vi.fn(async (input: string | URL | Request, options?: RequestInit) => {
      const url = String(input);
      if (url.includes('/api/v1/analytics/token/')) {
        return new Response(JSON.stringify({ access_token: 'jwt', token_type: 'Bearer', expires_in: 600 }), { status: 200 });
      }
      metricSignal = options?.signal ?? undefined;
      return new Promise<Response>(() => undefined);
    });
    vi.stubGlobal('fetch', fetchMock);
    wrapper();

    fireEvent.change(screen.getByLabelText('API key or token'), { target: { value: 'cf_secret' } });
    fireEvent.click(screen.getByRole('button', { name: 'Connect' }));
    await screen.findByRole('heading', { name: 'Billing analytics' });
    await waitFor(() => expect(metricSignal).toBeDefined());
    fireEvent.click(screen.getByRole('button', { name: 'Disconnect' }));

    expect(metricSignal?.aborted).toBe(true);
    expect(screen.getByLabelText('API key or token')).toHaveValue('');
  });

  it('ignores a late refresh failure from the previous connection', async () => {
    let tokenCalls = 0;
    let rejectRefresh: (error: Error) => void = () => undefined;
    const fetchMock = vi.fn(async (input: string | URL | Request) => {
      const url = String(input);
      if (!url.includes('/api/v1/analytics/token/')) return metricResponse(url);
      tokenCalls += 1;
      if (tokenCalls === 2) {
        return new Promise<Response>((_resolve, reject) => { rejectRefresh = reject; });
      }
      return new Response(JSON.stringify({ access_token: `jwt-${tokenCalls}`, token_type: 'Bearer', expires_in: tokenCalls === 1 ? 1 : 600 }), { status: 200 });
    });
    vi.stubGlobal('fetch', fetchMock);
    wrapper();

    fireEvent.change(screen.getByLabelText('API key or token'), { target: { value: 'cf_first' } });
    fireEvent.click(screen.getByRole('button', { name: 'Connect' }));
    await waitFor(() => expect(tokenCalls).toBe(2), { timeout: 2_500 });
    fireEvent.click(screen.getByRole('button', { name: 'Disconnect' }));
    fireEvent.change(screen.getByLabelText('API key or token'), { target: { value: 'cf_second' } });
    fireEvent.click(screen.getByRole('button', { name: 'Connect' }));
    await screen.findByRole('button', { name: 'Disconnect' });
    await act(async () => rejectRefresh(new Error('old refresh failed')));

    expect(screen.getByRole('button', { name: 'Disconnect' })).toBeVisible();
    expect(screen.queryByLabelText('API key or token')).not.toBeInTheDocument();
  });
});
