FROM python:3.12.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1

RUN addgroup --system analytics && adduser --system --ingroup analytics analytics
WORKDIR /app
COPY analytics/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt
COPY --chown=analytics:analytics analytics /app/analytics
COPY --chown=analytics:analytics contracts /app/contracts
USER analytics
EXPOSE 8100
CMD ["python", "-m", "uvicorn", "analytics.app.api:app", "--host", "0.0.0.0", "--port", "8100"]
