import { FormEvent, useEffect, useRef, useState } from 'react';
import type { CSSProperties } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { DataTable, FilledTrendChart, MovementChart, Panel, StatGrid, TrendChart } from './components';
import { fetchMetric, fetchOverviewCsv, issueAnalyticsToken } from './api';
import { supportedCurrencies } from './currencies';
import type {
  ApiResponse,
  Churn,
  Cohort,
  Filters,
  Funnel,
  Interval,
  Movement,
  Overview,
  PaymentHealth,
  PlanBreakdown,
  RevenuePoint,
  SubscriptionPoint,
} from './types';

interface Session {
  credential: string;
  organizationId: string;
  accessToken: string;
  expiresIn: number;
  connectionId: number;
}

function initialFilters(): Filters {
  const to = new Date();
  to.setUTCDate(to.getUTCDate() + 1);
  const from = new Date(to);
  from.setUTCDate(from.getUTCDate() - 30);
  return {
    from: from.toISOString().slice(0, 10),
    to: to.toISOString().slice(0, 10),
    currency: 'USD',
    interval: 'day',
  };
}

function money(value: string, currency: string): string {
  const number = Number(value);
  return Number.isFinite(number)
    ? new Intl.NumberFormat('en', { style: 'currency', currency }).format(number)
    : `${value} ${currency}`;
}

const percent = (value: number) => `${(value * 100).toFixed(1)}%`;
const isAbortError = (error: unknown) => error instanceof Error && error.name === 'AbortError';

export function App() {
  const queryClient = useQueryClient();
  const [credential, setCredential] = useState('');
  const [organizationId, setOrganizationId] = useState('');
  const [session, setSession] = useState<Session | null>(null);
  const [draftFilters, setDraftFilters] = useState<Filters>(initialFilters);
  const [filters, setFilters] = useState<Filters>(initialFilters);
  const [connectionError, setConnectionError] = useState('');
  const [connecting, setConnecting] = useState(false);
  const [exporting, setExporting] = useState(false);
  const [exportError, setExportError] = useState('');
  const connectionSequence = useRef(0);
  const authController = useRef<AbortController | null>(null);
  const exportController = useRef<AbortController | null>(null);

  useEffect(() => () => {
    connectionSequence.current += 1;
    authController.current?.abort();
    exportController.current?.abort();
    queryClient.cancelQueries();
  }, [queryClient]);

  useEffect(() => {
    if (!session) return;
    const timer = window.setTimeout(async () => {
      const sequence = session.connectionId;
      const controller = new AbortController();
      authController.current = controller;
      try {
        const token = await issueAnalyticsToken(
          session.credential,
          session.organizationId,
          controller.signal,
        );
        setSession((current) => current?.connectionId === sequence
          ? { ...current, accessToken: token.accessToken, expiresIn: token.expiresIn }
          : current);
      } catch (error) {
        if (isAbortError(error) || connectionSequence.current !== sequence) return;
        connectionSequence.current += 1;
        exportController.current?.abort();
        setExporting(false);
        setExportError('');
        setConnectionError(error instanceof Error ? error.message : 'Session refresh failed.');
        setSession(null);
        setCredential('');
        setOrganizationId('');
        queryClient.cancelQueries();
        queryClient.clear();
      }
    }, Math.max(1_000, session.expiresIn * 1_000 - 30_000));
    return () => window.clearTimeout(timer);
  }, [queryClient, session]);

  async function connect(event: FormEvent) {
    event.preventDefault();
    const sequence = ++connectionSequence.current;
    authController.current?.abort();
    exportController.current?.abort();
    await queryClient.cancelQueries();
    queryClient.clear();
    setConnectionError('');
    setExportError('');
    setExporting(false);
    setConnecting(true);
    const controller = new AbortController();
    authController.current = controller;
    try {
      const token = await issueAnalyticsToken(credential, organizationId, controller.signal);
      if (sequence !== connectionSequence.current) return;
      setSession({
        credential: credential.trim(),
        organizationId: organizationId.trim(),
        accessToken: token.accessToken,
        expiresIn: token.expiresIn,
        connectionId: sequence,
      });
    } catch (error) {
      if (!isAbortError(error) && sequence === connectionSequence.current) {
        setConnectionError(error instanceof Error ? error.message : 'Unable to connect.');
      }
    } finally {
      if (sequence === connectionSequence.current) setConnecting(false);
    }
  }

  function disconnect() {
    connectionSequence.current += 1;
    authController.current?.abort();
    exportController.current?.abort();
    setSession(null);
    setCredential('');
    setOrganizationId('');
    setConnectionError('');
    setExportError('');
    setExporting(false);
    queryClient.cancelQueries();
    queryClient.clear();
  }

  const accessToken = session?.accessToken ?? '';
  const queryKey = ['metrics', session?.connectionId ?? 0, filters] as const;
  const common = { enabled: Boolean(session), retry: 1 };
  const overview = useQuery({
    ...common,
    queryKey: [...queryKey, 'overview'],
    queryFn: ({ signal }) => fetchMetric<ApiResponse<Overview>>('overview', accessToken, filters, signal),
  });
  const revenue = useQuery({
    ...common,
    queryKey: [...queryKey, 'revenue'],
    queryFn: ({ signal }) => fetchMetric<ApiResponse<RevenuePoint[]>>('revenue/timeseries', accessToken, filters, signal),
  });
  const movement = useQuery({
    ...common,
    queryKey: [...queryKey, 'movement'],
    queryFn: ({ signal }) => fetchMetric<ApiResponse<Movement>>('mrr/movement', accessToken, filters, signal),
  });
  const subscriptions = useQuery({
    ...common,
    queryKey: [...queryKey, 'subscriptions'],
    queryFn: ({ signal }) => fetchMetric<ApiResponse<SubscriptionPoint[]>>('subscriptions/timeseries', accessToken, filters, signal),
  });
  const funnel = useQuery({
    ...common,
    queryKey: [...queryKey, 'funnel'],
    queryFn: ({ signal }) => fetchMetric<ApiResponse<Funnel>>('subscriptions/funnel', accessToken, filters, signal),
  });
  const churn = useQuery({
    ...common,
    queryKey: [...queryKey, 'churn'],
    queryFn: ({ signal }) => fetchMetric<ApiResponse<Churn>>('churn', accessToken, filters, signal),
  });
  const payments = useQuery({
    ...common,
    queryKey: [...queryKey, 'payments'],
    queryFn: ({ signal }) => fetchMetric<ApiResponse<PaymentHealth>>('payments/health', accessToken, filters, signal),
  });
  const plans = useQuery({
    ...common,
    queryKey: [...queryKey, 'plans'],
    queryFn: ({ signal }) => fetchMetric<ApiResponse<PlanBreakdown[]>>('plans/breakdown', accessToken, filters, signal),
  });
  const cohorts = useQuery({
    ...common,
    queryKey: [...queryKey, 'cohorts'],
    queryFn: ({ signal }) => fetchMetric<ApiResponse<Cohort[]>>('cohorts/retention', accessToken, filters, signal),
  });

  if (!session) {
    return (
      <main className="connect-shell">
        <form className="connect-card" onSubmit={connect}>
          <div className="brand-mark" aria-hidden="true">CF</div>
          <h1>Billing analytics</h1>
          <p>Connect an authorized Chargeflow project to inspect its billing read model.</p>
          <label htmlFor="credential">API key or token</label>
          <input
            id="credential"
            type="password"
            autoComplete="off"
            value={credential}
            onChange={(event) => setCredential(event.target.value)}
            required
          />
          <label htmlFor="organization">Organization ID <span>(optional)</span></label>
          <input
            id="organization"
            inputMode="numeric"
            autoComplete="off"
            value={organizationId}
            onChange={(event) => setOrganizationId(event.target.value)}
          />
          {connectionError && <p className="error" role="alert">{connectionError}</p>}
          <button type="submit" disabled={connecting}>{connecting ? 'Connecting…' : 'Connect'}</button>
          <p className="privacy-note">Credentials stay in this tab's memory and are never added to a URL or browser storage.</p>
        </form>
      </main>
    );
  }

  const queries = [overview, revenue, movement, subscriptions, funnel, churn, payments, plans, cohorts];
  const isLoading = queries.some((query) => query.isPending);
  const queryError = queries.find((query) => query.error)?.error;

  async function exportCsv() {
    if (!session) return;
    const activeSession = session;
    const sequence = activeSession.connectionId;
    exportController.current?.abort();
    const controller = new AbortController();
    exportController.current = controller;
    setExporting(true);
    setExportError('');
    try {
      const blob = await fetchOverviewCsv(activeSession.accessToken, filters, controller.signal);
      if (controller.signal.aborted || connectionSequence.current !== sequence) return;
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement('a');
      anchor.href = url;
      anchor.download = `chargeflow-overview-${filters.from}-${filters.to}.csv`;
      document.body.append(anchor);
      anchor.click();
      anchor.remove();
      URL.revokeObjectURL(url);
    } catch (error) {
      if (isAbortError(error) || connectionSequence.current !== sequence) return;
      setExportError(error instanceof Error ? error.message : 'Export failed.');
    } finally {
      if (connectionSequence.current === sequence) setExporting(false);
      if (exportController.current === controller) exportController.current = null;
    }
  }

  return (
    <div className="app-shell">
      <header className="topbar">
        <div>
          <p className="eyebrow">Chargeflow operator console</p>
          <h1>Billing analytics</h1>
        </div>
        <button className="secondary" type="button" onClick={disconnect}>Disconnect</button>
      </header>

      <aside className="context-note">
        Metrics reflect Chargeflow's mock payment provider until a real adapter is configured.
      </aside>

      <form className="filters" onSubmit={(event) => { event.preventDefault(); setFilters(draftFilters); }}>
        <label>From
          <input type="date" value={draftFilters.from} onChange={(event) => setDraftFilters({ ...draftFilters, from: event.target.value })} required />
        </label>
        <label>To
          <input type="date" value={draftFilters.to} onChange={(event) => setDraftFilters({ ...draftFilters, to: event.target.value })} required />
        </label>
        <label>Currency
          <select
            value={supportedCurrencies.includes(draftFilters.currency) ? draftFilters.currency : 'OTHER'}
            onChange={(event) => setDraftFilters({ ...draftFilters, currency: event.target.value === 'OTHER' ? '' : event.target.value })}
          >
            {supportedCurrencies.map((currency) => <option value={currency} key={currency}>{currency}</option>)}
            <option value="OTHER">Other…</option>
          </select>
        </label>
        {!supportedCurrencies.includes(draftFilters.currency) && <label>Custom currency
          <input
            value={draftFilters.currency}
            onChange={(event) => setDraftFilters({ ...draftFilters, currency: event.target.value.toUpperCase() })}
            minLength={3}
            maxLength={3}
            pattern="[A-Za-z]{3}"
            required
          />
        </label>}
        <label>Interval
          <select value={draftFilters.interval} onChange={(event) => setDraftFilters({ ...draftFilters, interval: event.target.value as Interval })}>
            <option value="day">Day</option>
            <option value="week">Week</option>
            <option value="month">Month</option>
          </select>
        </label>
        <div className="filter-actions">
          <button type="submit">Apply filters</button>
          <button className="secondary" type="button" onClick={exportCsv} disabled={exporting}>
            {exporting ? 'Exporting…' : 'Export CSV'}
          </button>
        </div>
      </form>

      {connectionError && <p className="error" role="alert">{connectionError}</p>}
      {exportError && <p className="error" role="alert">{exportError}</p>}
      {isLoading && <p className="status" role="status">Loading analytics…</p>}
      {queryError && <p className="error" role="alert">Analytics unavailable: {queryError.message}</p>}

      <div className="dashboard-grid" aria-busy={isLoading}>
        <Panel title="Monthly recurring revenue">
          {overview.data && <>
            <StatGrid items={[
              { label: 'MRR', value: money(overview.data.data.mrr, filters.currency) },
              { label: 'Collected', value: money(overview.data.data.collected, filters.currency) },
              { label: 'Active subscriptions', value: overview.data.data.active_subscriptions },
              { label: 'Trials', value: overview.data.data.trials },
              { label: 'ARPU', value: money(overview.data.data.arpu, filters.currency) },
              { label: 'Rolling 30-day churn', value: percent(overview.data.data.churn_rate_30d) },
            ]} />
            <FilledTrendChart label="Monthly recurring revenue over time" data={overview.data.data.sparkline} />
            <DataTable caption="Monthly recurring revenue data" columns={[{ key: 'date', label: 'Date' }, { key: 'mrr', label: `MRR (${filters.currency})` }]} rows={overview.data.data.sparkline} />
          </>}
        </Panel>

        <Panel title="Revenue">
          {revenue.data && <>
            <TrendChart label="Revenue over time" data={revenue.data.data} lines={[{ key: 'amount', label: 'Collected', color: '#087f75' }, { key: 'cumulative', label: 'Cumulative', color: '#526b67' }]} />
            <DataTable caption="Revenue data" columns={[{ key: 'date', label: 'Date' }, { key: 'amount', label: 'Amount' }, { key: 'cumulative', label: 'Cumulative' }]} rows={revenue.data.data} />
          </>}
        </Panel>

        <Panel title="MRR movement">
          {movement.data && <>
            <StatGrid items={[
              { label: 'New', value: money(movement.data.data.new, filters.currency) },
              { label: 'Churn', value: money(movement.data.data.churn, filters.currency) },
              { label: 'Reactivation', value: money(movement.data.data.reactivation, filters.currency) },
            ]} />
            <MovementChart data={movement.data.data.series} />
            <DataTable caption="MRR movement data" columns={[{ key: 'date', label: 'Date' }, { key: 'new', label: 'New' }, { key: 'churn', label: 'Churn' }, { key: 'reactivation', label: 'Reactivation' }]} rows={movement.data.data.series} />
          </>}
        </Panel>

        <Panel title="Subscription history">
          {subscriptions.data && <>
            <TrendChart label="Subscriptions over time" data={subscriptions.data.data} lines={[{ key: 'active', label: 'Active', color: '#087f75' }, { key: 'trial', label: 'Trial', color: '#a27a23' }, { key: 'overdue', label: 'Overdue', color: '#b25a5a' }]} />
            <DataTable caption="Subscription history data" columns={[{ key: 'date', label: 'Date' }, { key: 'active', label: 'Active' }, { key: 'trial', label: 'Trial' }, { key: 'overdue', label: 'Overdue' }, { key: 'canceled', label: 'Canceled' }, { key: 'new', label: 'New' }, { key: 'canceled_count', label: 'Canceled in interval' }]} rows={subscriptions.data.data} />
          </>}
        </Panel>

        <Panel title="Trial conversion">
          {funnel.data && <StatGrid items={[
            { label: 'Trials', value: funnel.data.data.trials },
            { label: 'Converted', value: funnel.data.data.converted },
            { label: 'Conversion rate', value: percent(funnel.data.data.conversion_rate) },
          ]} />}
        </Panel>

        <Panel title="Churn">
          {churn.data && <StatGrid items={[
            { label: 'Logo churn', value: percent(churn.data.data.logo_churn) },
            { label: 'Revenue churn', value: percent(churn.data.data.revenue_churn) },
            { label: 'Opening customers', value: churn.data.data.opening_customers },
            { label: 'Opening MRR', value: money(churn.data.data.opening_mrr, filters.currency) },
            { label: 'Voluntary cancellations', value: churn.data.data.voluntary_cancellations },
            { label: 'Non-payment cancellations', value: churn.data.data.non_payment_cancellations },
          ]} />}
        </Panel>

        <Panel title="Payment health">
          {payments.data && <>
            <StatGrid items={[
              { label: 'Successful attempts', value: payments.data.data.successful_attempts },
              { label: 'Failed attempts', value: payments.data.data.failed_attempts },
              { label: 'Success rate', value: percent(payments.data.data.success_rate) },
              { label: 'Recovered amount', value: money(payments.data.data.recovered_amount, filters.currency) },
              { label: 'Failure-cohort recovery rate', value: percent(payments.data.data.recovery_rate) },
              { label: 'At-risk MRR', value: money(payments.data.data.at_risk_mrr, filters.currency) },
            ]} />
            <TrendChart label="Payment attempts over time" data={payments.data.data.series} lines={[{ key: 'successful_attempts', label: 'Successful', color: '#087f75' }, { key: 'failed_attempts', label: 'Failed', color: '#b25a5a' }]} />
            <DataTable caption="Payment attempt data" columns={[{ key: 'date', label: 'Date' }, { key: 'successful_attempts', label: 'Successful' }, { key: 'failed_attempts', label: 'Failed' }, { key: 'success_rate', label: 'Success rate', format: (value) => percent(Number(value)) }]} rows={payments.data.data.series} />
            <div className="split-tables">
              <DataTable caption="Decline reasons" columns={[{ key: 'reason', label: 'Reason' }, { key: 'count', label: 'Count' }]} rows={payments.data.data.declines} />
              <DataTable caption="Attempts to success" columns={[{ key: 'attempts', label: 'Attempts' }, { key: 'count', label: 'Invoices' }]} rows={payments.data.data.attempts_to_success} />
            </div>
          </>}
        </Panel>

        <Panel title="Plans">
          {plans.data && <DataTable caption="Plan performance" columns={[{ key: 'plan_id', label: 'Plan' }, { key: 'revenue', label: 'Revenue' }, { key: 'subscribers', label: 'Subscribers' }, { key: 'mrr', label: 'MRR' }]} rows={plans.data.data} />}
        </Panel>

        <Panel title="Cohort retention">
          {cohorts.data && (cohorts.data.data.length ? (
            <div className="table-scroll">
              <table className="cohorts">
                <caption>Monthly subscription cohort retention</caption>
                <thead><tr><th scope="col">Cohort</th><th scope="col">Size</th>{Array.from({ length: Math.max(...cohorts.data.data.map((cohort) => cohort.cells.length)) }, (_, index) => <th scope="col" key={index}>M{index}</th>)}</tr></thead>
                <tbody>{cohorts.data.data.map((cohort) => <tr key={cohort.cohort}><th scope="row">{cohort.cohort}</th><td>{cohort.size}</td>{cohort.cells.map((cell) => <td key={cell.month} className="retention" style={{ '--retention': cell.rate ?? 0 } as CSSProperties}>{cell.rate === null ? '—' : percent(cell.rate)}</td>)}</tr>)}</tbody>
              </table>
            </div>
          ) : <p className="empty">No data for the selected filters.</p>)}
        </Panel>
      </div>
    </div>
  );
}
