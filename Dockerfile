FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY web ./web
COPY mock ./mock
COPY scripts ./scripts
RUN useradd --create-home --uid 10001 sverka && mkdir -p data logs reports samples && chown -R sverka data logs reports samples mock
USER sverka
EXPOSE 8030
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8030"]
