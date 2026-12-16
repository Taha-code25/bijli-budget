FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 APP_ENV=production
WORKDIR /code
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# Only application code goes into the image: never .env, databases or test files.
COPY app ./app
# Run as an unprivileged user, so a bug in the app can't take over the container.
RUN useradd --system --uid 10001 --no-create-home bijli
USER bijli
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-server-header", "--proxy-headers"]
