import type { Filters } from './types';

export interface SessionToken {
  accessToken: string;
  expiresIn: number;
}

export function normalizeAuthorization(credential: string): string {
  const value = credential.trim();
  if (/^(Bearer|Token)\s+/i.test(value)) return value;
  return value.startsWith('cf_') ? `Bearer ${value}` : `Token ${value}`;
}

async function responseError(response: Response): Promise<Error> {
  try {
    const body = (await response.json()) as { message?: string; detail?: string };
    return new Error(body.message ?? body.detail ?? `Request failed (${response.status})`);
  } catch {
    return new Error(`Request failed (${response.status})`);
  }
}

export async function issueAnalyticsToken(
  credential: string,
  organizationId: string,
  signal?: AbortSignal,
): Promise<SessionToken> {
  const headers: Record<string, string> = {
    Authorization: normalizeAuthorization(credential),
    Accept: 'application/json',
  };
  if (organizationId.trim()) headers['X-Organization-Id'] = organizationId.trim();

  const response = await fetch('/api/v1/analytics/token/', {
    method: 'POST',
    headers,
    signal,
  });
  if (!response.ok) throw await responseError(response);
  const body = (await response.json()) as {
    access_token: string;
    token_type: string;
    expires_in: number;
  };
  return { accessToken: body.access_token, expiresIn: body.expires_in };
}

export function metricUrl(path: string, filters: Filters, format: 'json' | 'csv' = 'json'): string {
  const params = new URLSearchParams({
    from: filters.from,
    to: filters.to,
    currency: filters.currency.toUpperCase(),
    interval: filters.interval,
    format,
  });
  return `/analytics/v1/${path}?${params.toString()}`;
}

export async function fetchMetric<T>(
  path: string,
  token: string,
  filters: Filters,
  signal?: AbortSignal,
): Promise<T> {
  const response = await fetch(metricUrl(path, filters), {
    headers: { Authorization: `Bearer ${token}`, Accept: 'application/json' },
    signal,
  });
  if (!response.ok) throw await responseError(response);
  return response.json() as Promise<T>;
}

export async function fetchOverviewCsv(
  token: string,
  filters: Filters,
  signal?: AbortSignal,
): Promise<Blob> {
  const response = await fetch(metricUrl('overview', filters, 'csv'), {
    headers: { Authorization: `Bearer ${token}`, Accept: 'text/csv' },
    signal,
  });
  if (!response.ok) throw await responseError(response);
  return response.blob();
}
