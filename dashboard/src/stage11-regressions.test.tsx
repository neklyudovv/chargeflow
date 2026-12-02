import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { App } from './App';
import { fetchMetric, fetchOverviewCsv } from './api';

vi.mock('./api', () => ({
  issueAnalyticsToken: vi.fn(async () => ({ accessToken: 'fixture-jwt', expiresIn: 600 })),
  fetchMetric: vi.fn(() => new Promise(() => undefined)),
  fetchOverviewCsv: vi.fn(),
}));

beforeEach(() => {
  vi.clearAllMocks();
  URL.createObjectURL = vi.fn(() => 'blob:fixture');
  URL.revokeObjectURL = vi.fn();
});
afterEach(cleanup);

async function connect() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><App /></QueryClientProvider>);
  fireEvent.change(screen.getByLabelText('API key or token'), { target: { value: 'cf_fixture' } });
  fireEvent.click(screen.getByRole('button', { name: 'Connect', exact: true }));
  await waitFor(() => expect(fetchMetric).toHaveBeenCalled());
}

it('includes current UTC day by default and offers supported billing currencies', async () => {
  await connect();
  const filters = vi.mocked(fetchMetric).mock.calls[0][2];
  const tomorrow = new Date();
  tomorrow.setUTCDate(tomorrow.getUTCDate() + 1);
  expect(filters.to).toBe(tomorrow.toISOString().slice(0, 10));
  expect((Date.parse(filters.to) - Date.parse(filters.from)) / 86400000).toBe(30);
  const currency = screen.getByLabelText('Currency') as HTMLSelectElement;
  expect(Array.from(currency.options).some((option) => option.value === 'RUB')).toBe(true);
});

it('aborts CSV and suppresses a late download after disconnect', async () => {
  let finish: (value: Blob) => void = () => undefined;
  let csvSignal: AbortSignal | undefined;
  vi.mocked(fetchOverviewCsv).mockImplementation((_token, _filters, signal) => {
    csvSignal = signal;
    return new Promise<Blob>((resolve) => { finish = resolve; });
  });
  await connect();
  fireEvent.click(screen.getByRole('button', { name: 'Export CSV', exact: true }));
  await waitFor(() => expect(fetchOverviewCsv).toHaveBeenCalledOnce());
  fireEvent.click(screen.getByRole('button', { name: 'Disconnect', exact: true }));
  await act(async () => { finish(new Blob(['private report'])); });
  expect(csvSignal?.aborted).toBe(true);
  expect(URL.createObjectURL).not.toHaveBeenCalled();
});
