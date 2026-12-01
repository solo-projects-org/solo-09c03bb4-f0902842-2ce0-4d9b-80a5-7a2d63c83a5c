FROM python:3.12-slim

WORKDIR /srv/app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY wsgi.py .

ENV APP_DB=/data/app.db
EXPOSE 5000

# 单 worker 多线程：卷型锁为进程内锁，SQLite(WAL) 承担写串行化。
CMD ["gunicorn", "--workers", "1", "--threads", "8", "--bind", "0.0.0.0:5000", "wsgi:app"]
