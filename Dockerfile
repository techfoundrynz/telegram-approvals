# Example for a future deployment only; not built or run for this prototype.
FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 BOT_ENABLE_NETWORK=0
WORKDIR /app
COPY approvalbot /app/approvalbot
RUN mkdir /app/data && chown 10001:10001 /app/data
USER 10001:10001
CMD ["python", "-m", "approvalbot"]
