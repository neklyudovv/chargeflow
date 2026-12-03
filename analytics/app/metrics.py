from datetime import timedelta
from decimal import Decimal


ZERO = Decimal("0")


def amount(value):
    return format(Decimal(value or 0), "f")


def boundaries(start, end, interval):
    values = []
    current = start
    while current < end:
        if interval == "day":
            following = current + timedelta(days=1)
        elif interval == "week":
            following = current + timedelta(days=7)
        else:
            month = current.month + 1
            following = current.replace(year=current.year + month // 13, month=(month - 1) % 12 + 1, day=1)
        values.append((current, min(following, end)))
        current = following
    return values


def bucket_rows(rows, periods, width):
    daily = {row[0]: row[1:] for row in rows}
    result = []
    for left, right in periods:
        values = [ZERO] * width
        current = left.date()
        while current < right.date():
            for index, value in enumerate(daily.get(current, ())):
                values[index] += Decimal(value)
            current += timedelta(days=1)
        result.append((left.date(), *values))
    return result


def revenue(rows, periods):
    cumulative = ZERO
    result = []
    for day, value in bucket_rows(rows, periods, 1):
        cumulative += value
        result.append({"date": day.isoformat(), "amount": amount(value), "cumulative": amount(cumulative)})
    return result


def movement(rows, periods):
    series = []
    totals = {"new": ZERO, "churn": ZERO, "reactivation": ZERO}
    for day, new, churn, reactivation in bucket_rows(rows, periods, 3):
        values = {"new": new, "churn": churn, "reactivation": reactivation}
        for name, value in values.items():
            totals[name] += value
        series.append({"date": day.isoformat(), **{name: amount(value) for name, value in values.items()}})
    return {**{name: amount(value) for name, value in totals.items()}, "series": series}


def payment_series(rows, periods):
    result = []
    for day, successful, failed in bucket_rows(rows, periods, 2):
        successful = int(successful)
        failed = int(failed)
        result.append({
            "date": day.isoformat(),
            "successful_attempts": successful,
            "failed_attempts": failed,
            "success_rate": successful / (successful + failed) if successful + failed else 0,
        })
    return result
