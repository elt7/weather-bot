# Imagem leve para rodar o bot de clima 24/7 na nuvem
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY bot.py db.py .

# Em modo webhook a plataforma define a porta pela variável PORT
EXPOSE 10000

CMD ["python", "bot.py"]
