FROM python:3.12-alpine

WORKDIR /app

# 零第三方依赖，直接复制源码即可运行
COPY core ./core
COPY static ./static
COPY app.py .env.example ./

RUN mkdir -p /app/data

ENV HOST=0.0.0.0 \
    PORT=8080 \
    PYTHONUNBUFFERED=1

EXPOSE 8080

VOLUME ["/app/data"]

CMD ["python3", "app.py"]
