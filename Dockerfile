# Movie collection live loop - Hugging Face Docker Space.
# The free CPU tier runs this fine; thread counts below are conservative
# (raise --venue-threads / --seat-threads if you upgrade hardware).
FROM python:3.12-slim

# HF Docker Spaces run the container as user ID 1000
RUN useradd -m -u 1000 user
USER user
ENV HOME=/home/user PATH=/home/user/.local/bin:$PATH
WORKDIR $HOME/app

COPY requirements.txt $HOME/app/
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=user . $HOME/app

# Telegram test bot (5-day server trial). live_loop.py reads these env vars;
# after the trial, switch to the original bot by changing these two values
# (or setting TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID in the Space settings -
# Space variables override the image ENV at runtime).
ENV TELEGRAM_BOT_TOKEN=6173485555:AAFWKsSV28b7V4iviPsCqylk9jkwT8Chwis
ENV TELEGRAM_CHAT_ID=5009256959

# Port 7860 = HF's default app port. A tiny static server answers pings
# (keeps the free Space awake); the scraper loop runs as the main process.
EXPOSE 7860
CMD ["bash", "-c", "python -m http.server 7860 --directory \"$HOME/app\" & exec python live_loop.py --log-file live-loop.log --venue-threads 20 --seat-threads 35 --bms-timeout 3600 --proxy-limit 60"]