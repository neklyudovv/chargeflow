import { afterEach, describe, expect, it, vi } from 'vitest';
import { fetchMetric, fetchOverviewCsv, issueAnalyticsToken, normalizeAuthorization } from './api';
import type { Filters } from './types';

const filters: Filters = {
  from: '2026-01-01',
  to: '2026-02-01',
  currency: 'EUR',
  interval: 'week',
};

afterEach(() => vi.unstubAllGlobals());

describe('dashboard API', () => {
  it('uses the original credential only to mint a scoped analytics token', async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({
      access_token: 'analytics-jwt',
      token_type: 'Bearer',
      expires_in: 600,
    }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
    vi.stubGlobal('fetch', fetchMock);

    await expect(issueAnalyticsToken('cf_fixture', '42')).resolves.toEqual({
      accessToken: 'analytics-jwt',
      expiresIn: 600,
    });
    expect(fetchMock).toHaveBeenCalledWith('/api/v1/analytics/token/', expect.objectContaining({
      method: 'POST',
      headers: expect.objectContaining({
        Authorization: 'Bearer cf_fixture',
        'X-Organization-Id': '42',
      }),
    }));
    expect(normalizeAuthorization('human-token')).toBe('Token human-token');
  });

  it('sends the analytics JWT in headers and applies filters to JSON and CSV requests', async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify({ data: [] }), { status: 200 }))
      .mockResolvedValueOnce(new Response('date,amount\n', { status: 200 }));
    vi.stubGlobal('fetch', fetchMock);

    await fetchMetric('revenue/timeseries', 'analytics-jwt', filters);
    await fetchOverviewCsv('analytics-jwt', filters);

    const [jsonUrl, jsonOptions] = fetchMock.mock.calls[0] as [string, RequestInit];
    const [csvUrl, csvOptions] = fetchMock.mock.calls[1] as [string, RequestInit];
    expect(jsonUrl).toContain('/analytics/v1/revenue/timeseries?');
    expect(jsonUrl).toContain('from=2026-01-01');
    expect(jsonUrl).toContain('to=2026-02-01');
    expect(jsonUrl).toContain('currency=EUR');
    expect(jsonUrl).toContain('interval=week');
    expect(jsonOptions.headers).toEqual(expect.objectContaining({ Authorization: 'Bearer analytics-jwt' }));
    expect(csvUrl).toContain('/analytics/v1/overview?');
    expect(csvUrl).toContain('format=csv');
    expect(csvUrl).not.toContain('analytics-jwt');
    expect(csvOptions.headers).toEqual(expect.objectContaining({ Authorization: 'Bearer analytics-jwt' }));
  });
});
