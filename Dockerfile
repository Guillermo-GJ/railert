FROM python:3.12.7

WORKDIR /app
COPY requirements.txt /app/requirements.txt

RUN apt-get update && apt-get install -y python3-pip
RUN python3 -m pip install --no-cache-dir -r requirements.txt
# Navegador sin pantalla para leer los trenes de Ouigo
RUN python3 -m playwright install --with-deps chromium

ENV PYTHONPATH="/app/src"

CMD ["python3", "-u", "src/bot.py"]
