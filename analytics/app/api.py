import csv
import io
import json
import time
from contextlib import asynccontextmanager
from datetime import date, datetime, time as datetime_time, timedelta, timezone
from typing import Literal

import jwt
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from redis import Redis
from redis.exceptions import RedisError

from . import metrics
from .config import Settings
from .store import ClickHouseStore


ROUTES = {
    "overview": metrics.overview,
    "revenue/timeseries": metrics.revenue,
    "mrr/movement": metrics.movement,
    "subscriptions/timeseries": metrics.subscriptions,
    "subscriptions/funnel": metrics.funnel,
    "churn": metrics.churn_metrics,
    "payments/health": metrics.payment_health,
    "plans/breakdown": metrics.plans,
    "cohorts/retention": metrics.cohorts,
}
INTERVAL_ROUTES = {"revenue/timeseries", "mrr/movement", "subscriptions/timeseries", "payments/health"}


class QueryOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    from_date: date | None = Field(default=None, alias="from")
    to_date: date | None = Field(default=None, alias="to")
    currency: str
    interval: Literal["day", "week", "month"] = "day"
    format: Literal["json", "csv"] = "json"

    @field_validator("currency")
    @classmethod
    def valid_currency(cls, value):
        if len(value) != 3 or not value.isascii() or not value.isalpha() or value != value.upper():
            raise ValueError("currency must be three uppercase letters")
        return value

    @model_validator(mode="after")
    def valid_range(self):
        today = datetime.now(timezone.utc).date()
        if self.from_date is None and self.to_date is None:
            self.to_date = today + timedelta(days=1)
            self.from_date = self.to_date - timedelta(days=30)
        elif self.from_date is None or self.to_date is None:
            raise ValueError("from and to must be provided together")
        if self.from_date >= self.to_date:
            raise ValueError("from must be before to")
        if (self.to_date - self.from_date).days > 366:
            raise ValueError("range cannot exceed 366 days")
        return self


def _csv(data):
    output = io.StringIO()
    if isinstance(data, list):
        rows = data
    elif isinstance(data, dict):
        rows = [data]
    else:
        rows = [{"value": data}]
    fields = list(dict.fromkeys(key for row in rows for key in row)) if rows else []
    writer = csv.DictWriter(output, fieldnames=fields)
    writer.writeheader()
    for row in rows:
        writer.writerow({key: json.dumps(value, separators=(",", ":")) if isinstance(value, (list, dict)) else value for key, value in row.items()})
    return output.getvalue()


def create_app(settings=None, store=None, redis_client=None):
    settings = settings or Settings()
    supplied_store = store
    supplied_redis = redis_client

    @asynccontextmanager
    async def lifespan(application):
        if supplied_store is None and settings.clickhouse_url:
            try:
                application.state.store = ClickHouseStore(settings, readonly=True)
            except Exception:
                application.state.store = None
        if supplied_redis is None and settings.analytics_redis_url:
            application.state.redis = Redis.from_url(settings.analytics_redis_url, decode_responses=True, socket_connect_timeout=3, socket_timeout=3)
        yield
        if supplied_store is None and application.state.store is not None:
            application.state.store.close()
        if supplied_redis is None and application.state.redis is not None:
            application.state.redis.close()

    application = FastAPI(lifespan=lifespan)
    application.state.store = store
    application.state.redis = redis_client

    @application.exception_handler(Exception)
    async def internal_error(request, exc):
        return JSONResponse(status_code=500, content={"detail": "internal server error"})

    async def authorize(request: Request):
        header = request.headers.get("Authorization", "")
        if len(settings.analytics_jwt_secret.encode()) < 32:
            raise HTTPException(status_code=503, detail="service unavailable")
        if not header.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="invalid credentials")
        try:
            claims = jwt.decode(
                header[7:], settings.analytics_jwt_secret, algorithms=["HS256"], audience="analytics",
                options={"require": ["exp", "iat", "aud", "org_id", "sub", "role"]},
            )
            org_id = claims["org_id"]
            if isinstance(org_id, bool) or not isinstance(org_id, int) or org_id < 1:
                raise ValueError
            if not isinstance(claims["sub"], str) or not claims["sub"] or claims["role"] not in {"read", "member", "admin", "owner"}:
                raise ValueError
        except (jwt.PyJWTError, KeyError, TypeError, ValueError):
            raise HTTPException(status_code=401, detail="invalid credentials") from None
        limiter = request.app.state.redis
        if limiter is None:
            raise HTTPException(status_code=503, detail="service unavailable")
        try:
            count = limiter.eval(
                "local n=redis.call('INCR',KEYS[1]); if n==1 then redis.call('EXPIRE',KEYS[1],60) end; return n",
                1, f"analytics:throttle:{org_id}:{int(time.time() // 60)}",
            )
        except RedisError:
            raise HTTPException(status_code=503, detail="service unavailable") from None
        if count > settings.analytics_throttle_per_minute:
            raise HTTPException(status_code=429, detail="rate limit exceeded")
        return org_id

    def query_options(request: Request):
        try:
            return QueryOptions.model_validate(dict(request.query_params))
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=exc.errors(include_url=False, include_context=False)) from None

    @application.get("/health/")
    def health(request: Request):
        if request.app.state.store is None or request.app.state.redis is None:
            raise HTTPException(status_code=503, detail="service unavailable")
        try:
            if not request.app.state.store.ping() or not request.app.state.redis.ping():
                raise RuntimeError
        except Exception:
            raise HTTPException(status_code=503, detail="service unavailable") from None
        return {"status": "ready"}

    def endpoint(route):
        def get_metric(request: Request, org_id: int = Depends(authorize), options: QueryOptions = Depends(query_options)):
            active_store = request.app.state.store
            if active_store is None:
                raise HTTPException(status_code=503, detail="service unavailable")
            start = datetime.combine(options.from_date, datetime_time.min, tzinfo=timezone.utc)
            end = datetime.combine(options.to_date, datetime_time.min, tzinfo=timezone.utc)
            try:
                facts = active_store.facts(org_id, options.currency, end)
                if route in INTERVAL_ROUTES:
                    data = ROUTES[route](facts, start, end, options.interval)
                else:
                    data = ROUTES[route](facts, start, end)
            except Exception:
                raise HTTPException(status_code=503, detail="service unavailable") from None
            if options.format == "csv":
                return Response(_csv(data), media_type="text/csv", headers={"Content-Disposition": f'attachment; filename="{route.replace("/", "-")}.csv"'})
            return {"currency": options.currency, "from": options.from_date.isoformat(), "to": options.to_date.isoformat(), "data": data}
        return get_metric

    for route in ROUTES:
        application.add_api_route(f"/v1/{route}", endpoint(route), methods=["GET"], name=route.replace("/", "-"))
    return application


app = create_app()
