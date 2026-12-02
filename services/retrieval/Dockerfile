FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv
COPY services/retrieval/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY common ./common
COPY services/retrieval/retrieval_service ./retrieval_service
# a fresh named volume copies ownership from the image, so appuser can write /models
RUN useradd -m appuser && mkdir -p /models && chown appuser /models
USER appuser
EXPOSE 8002
CMD ["uvicorn", "retrieval_service.main:app", "--host", "0.0.0.0", "--port", "8002"]
