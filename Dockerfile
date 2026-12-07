FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY certs ./certs
ENV PORT=8000 KB_HOST=0.0.0.0 KB_DB=/data/knowledge.db
RUN mkdir /data
EXPOSE 8000
CMD ["python", "app/server.py"]
