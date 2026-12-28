# Movie Collection Live Loop

24/7 movie-ticket collection for Indian cinemas, merged and de-duplicated
across three sources, with one Excel report per round pushed to Telegram.

## Sources
- **BookMyShow** (`fast_scrape.py`) — venues, shows, seat maps, collection
- **District.in** (`district/`) — PVR INOX sessions with area-level prices
- **seats.movie** (`seats-movie/`) — aggregator: shows / theatres / posted prices

## How it runs on GitHub Actions
`.github/workflows/movie-loop.yml` runs `live_loop.py` in ~5-hour chunks
(GitHub free job cap), back-to-back via cron. The loop gates itself:
daily rounds **5 AM–1 AM IST**, one **advance-sales pass at 2 AM IST** for
the next 2 days at full coverage, idle 1–5 AM.

Telegram credentials come from repo secrets `TELEGRAM_BOT_TOKEN` /
`TELEGRAM_CHAT_ID` (a trial test bot for now; switching to another bot is
just a secrets change — no code edit).

## Report (one per round)
Single Excel: Summary + Movies / MovieCity / City / Theatres / TheatreMovie /
Shows sheets, with coverage, prices and **Gross / Tickets / Occ %** joined
from BMS + District booked seats.

## Run it yourself
```
pip install -r requirements.txt
python live_loop.py --venue-threads 40 --seat-threads 70
```