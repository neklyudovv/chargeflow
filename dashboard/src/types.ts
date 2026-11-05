export type Interval = 'day' | 'week' | 'month';

export interface Filters {
  from: string;
  to: string;
  currency: string;
  interval: Interval;
}

export interface ApiResponse<T> {
  currency: string;
  from: string;
  to: string;
  data: T;
}

export interface Overview {
  mrr: string;
  collected: string;
  active_subscriptions: number;
  trials: number;
  arpu: string;
  sparkline: Array<{ date: string; mrr: string }>;
  churn_rate_30d: number;
}

export interface RevenuePoint {
  date: string;
  amount: string;
  cumulative: string;
}

export interface Movement {
  new: string;
  churn: string;
  reactivation: string;
  series: Array<{ date: string; new: string; churn: string; reactivation: string }>;
}

export interface SubscriptionPoint {
  date: string;
  active: number;
  trial: number;
  overdue: number;
  canceled: number;
  new: number;
  canceled_count: number;
}

export interface Funnel {
  trials: number;
  converted: number;
  conversion_rate: number;
}

export interface Churn {
  logo_churn: number;
  revenue_churn: number;
  opening_customers: number;
  opening_mrr: string;
  voluntary_cancellations: number;
  non_payment_cancellations: number;
}

export interface PaymentHealth {
  successful_attempts: number;
  failed_attempts: number;
  success_rate: number;
  recovered_amount: string;
  recovery_rate: number;
  at_risk_mrr: string;
  series: Array<{
    date: string;
    successful_attempts: number;
    failed_attempts: number;
    success_rate: number;
  }>;
  declines: Array<{ reason: string; count: number }>;
  attempts_to_success: Array<{ attempts: number; count: number }>;
}

export interface PlanBreakdown {
  plan_id: number | string;
  revenue: string;
  subscribers: number;
  mrr: string;
}

export interface Cohort {
  cohort: string;
  size: number;
  cells: Array<{ month: number; retained: number | null; rate: number | null }>;
}

export interface Metrics {
  overview: ApiResponse<Overview>;
  revenue: ApiResponse<RevenuePoint[]>;
  movement: ApiResponse<Movement>;
  subscriptions: ApiResponse<SubscriptionPoint[]>;
  funnel: ApiResponse<Funnel>;
  churn: ApiResponse<Churn>;
  payments: ApiResponse<PaymentHealth>;
  plans: ApiResponse<PlanBreakdown[]>;
  cohorts: ApiResponse<Cohort[]>;
}
