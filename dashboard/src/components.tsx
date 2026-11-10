import type { ReactNode } from 'react';
import {
  Area,
  AreaChart,
  Bar,
  BarChart,
  CartesianGrid,
  Legend,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts';

export function Panel({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="panel" aria-labelledby={`panel-${title.replaceAll(' ', '-').toLowerCase()}`}>
      <h2 id={`panel-${title.replaceAll(' ', '-').toLowerCase()}`}>{title}</h2>
      {children}
    </section>
  );
}

export function StatGrid({
  items,
}: {
  items: Array<{ label: string; value: ReactNode; hint?: string }>;
}) {
  return (
    <dl className="stat-grid">
      {items.map((item) => (
        <div key={item.label}>
          <dt>{item.label}</dt>
          <dd>{item.value}</dd>
          {item.hint && <span className="stat-hint">{item.hint}</span>}
        </div>
      ))}
    </dl>
  );
}

interface Column<T extends object> {
  key: Extract<keyof T, string>;
  label: string;
  format?: (value: unknown) => ReactNode;
}

export function DataTable<T extends object>({
  caption,
  columns,
  rows,
}: {
  caption: string;
  columns: Array<Column<T>>;
  rows: T[];
}) {
  if (!rows.length) return <p className="empty">No data for the selected filters.</p>;
  return (
    <div className="table-scroll">
      <table>
        <caption>{caption}</caption>
        <thead>
          <tr>{columns.map((column) => <th key={column.key} scope="col">{column.label}</th>)}</tr>
        </thead>
        <tbody>
          {rows.map((row, rowIndex) => (
            <tr key={columns[0] ? String(row[columns[0].key]) : rowIndex}>
              {columns.map((column) => (
                <td key={column.key}>{column.format ? column.format(row[column.key]) : String(row[column.key] ?? '—')}</td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

const chartMargin = { top: 8, right: 12, bottom: 4, left: 0 };

export function TrendChart<T extends { date: string }>({
  label,
  data,
  lines,
}: {
  label: string;
  data: T[];
  lines: Array<{ key: Extract<keyof T, string>; label: string; color: string }>;
}) {
  if (!data.length) return null;
  return (
    <div className="chart" role="img" aria-label={label}>
      <ResponsiveContainer width="100%" height={230}>
        <LineChart data={data} margin={chartMargin}>
          <CartesianGrid stroke="#dfe5e3" vertical={false} />
          <XAxis dataKey="date" tick={{ fontSize: 11 }} minTickGap={28} />
          <YAxis tick={{ fontSize: 11 }} width={52} />
          <Tooltip />
          {lines.length > 1 && <Legend />}
          {lines.map((line) => (
            <Line key={line.key} type="monotone" dataKey={line.key} name={line.label} stroke={line.color} strokeWidth={2} dot={false} />
          ))}
        </LineChart>
      </ResponsiveContainer>
    </div>
  );
}

export function FilledTrendChart<T extends { date: string; mrr: string | number }>({ label, data }: { label: string; data: T[] }) {
  if (!data.length) return null;
  return (
    <div className="chart" role="img" aria-label={label}>
      <ResponsiveContainer width="100%" height={190}>
        <AreaChart data={data} margin={chartMargin}>
          <CartesianGrid stroke="#dfe5e3" vertical={false} />
          <XAxis dataKey="date" tick={{ fontSize: 11 }} minTickGap={28} />
          <YAxis tick={{ fontSize: 11 }} width={52} />
          <Tooltip />
          <Area type="monotone" dataKey="mrr" name="MRR" stroke="#087f75" fill="#d5efeb" strokeWidth={2} />
        </AreaChart>
      </ResponsiveContainer>
    </div>
  );
}

export function MovementChart<T extends {
  date: string;
  new: string | number;
  reactivation: string | number;
  churn: string | number;
}>({ data }: { data: T[] }) {
  if (!data.length) return null;
  return (
    <div className="chart" role="img" aria-label="MRR movement by interval">
      <ResponsiveContainer width="100%" height={230}>
        <BarChart data={data} margin={chartMargin}>
          <CartesianGrid stroke="#dfe5e3" vertical={false} />
          <XAxis dataKey="date" tick={{ fontSize: 11 }} minTickGap={28} />
          <YAxis tick={{ fontSize: 11 }} width={52} />
          <Tooltip />
          <Legend />
          <Bar dataKey="new" name="New" fill="#087f75" />
          <Bar dataKey="reactivation" name="Reactivation" fill="#65a99f" />
          <Bar dataKey="churn" name="Churn" fill="#b25a5a" />
        </BarChart>
      </ResponsiveContainer>
    </div>
  );
}
