# slim вместо полного образа: полный тянет компиляторы и заголовки, нужные
# только при сборке колёс, а у всех наших зависимостей колёса готовые.
FROM python:3.11-slim

# Часовой пояс нужен внутри контейнера: «сегодня», ночной режим и вечерний
# опрос считаются по местному времени, и без tzdata они уедут в UTC.
ENV TZ=Europe/Moscow \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Ставится файл блокировки, а не requirements.txt: иначе транзитивные версии
# брались бы свежими на момент сборки, и образы разных дней различались бы.
# --no-deps и pip check — чтобы неполный файл блокировки ронял сборку, а не
# доставлял недостающее молча и незакреплённым.
COPY requirements.txt requirements.lock ./
RUN pip install --no-cache-dir --no-deps -r requirements.lock && pip check

COPY . .

# Не от root: у процесса нет причин иметь право менять систему.
RUN useradd --create-home --uid 10001 zenit \
    && mkdir -p /app/data /app/logs \
    && chown -R zenit:zenit /app
USER zenit

CMD ["python", "-m", "app.main"]
