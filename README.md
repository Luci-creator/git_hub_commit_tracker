# Advanced GitHub Commits API

A Flask API for querying GitHub commits — with JWT auth, rate limiting, caching,
webhook ingestion, diff comparison, contributor stats, and analytics.

---

## Quick Start

```bash
git clone <your-repo>
cd github-commits-api

python -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate
pip install -r requirements.txt

cp .env.example .env            # fill in your values
python app.py                   # runs on http://localhost:5000
```

---

## Authentication

All protected endpoints require a JWT. Get one by exchanging your API key:

```bash
curl -X POST http://localhost:5000/auth/token \
  -H "Content-Type: application/json" \
  -d '{"api_key": "your-api-key"}'
```

Returns:
```json
{ "token": "eyJ...", "expires_in": 3600, "type": "Bearer" }
```

Use it:
```
Authorization: Bearer eyJ...
```

---

## Endpoints

| Method   | Path                                        | Auth | Description                        |
|----------|---------------------------------------------|------|------------------------------------|
| GET      | `/`                                          | —    | API index / route map              |
| GET      | `/health`                                   | —    | Liveness check                     |
| POST     | `/auth/token`                               | —    | Get JWT                            |
| GET      | `/commits/<owner>/<repo>`                   | —    | List commits (paginated)           |
| GET      | `/commits/<owner>/<repo>/<sha>`             | —    | Full commit detail + diff          |
| GET      | `/commits/<owner>/<repo>/today`             | —    | Today's commits + top authors      |
| GET      | `/commits/<owner>/<repo>/diff/<base>/<head>`| —    | Compare two refs                   |
| GET      | `/commits/<owner>/<repo>/activity`          | —    | 52-week commit activity            |
| GET      | `/commits/<owner>/<repo>/contributors`      | —    | Contributor stats                  |
| POST     | `/webhooks/github`                          | HMAC | Receive GitHub push webhooks       |
| GET      | `/webhooks/events`                          | JWT  | Recent webhook events              |
| DELETE   | `/cache/clear`                              | JWT  | Flush response cache               |
| GET      | `/analytics`                                | JWT  | Per-endpoint call stats            |

---

## Example Requests

### List commits
```bash
curl "http://localhost:5000/commits/torvalds/linux?per_page=5&page=1"
```

### Today's commits
```bash
curl "http://localhost:5000/commits/facebook/react/today"
```

### Full commit detail
```bash
curl "http://localhost:5000/commits/django/django/abc1234"
```

### Compare refs
```bash
curl "http://localhost:5000/commits/django/django/diff/main/stable/4.2.x"
```

### Activity (52 weeks)
```bash
curl "http://localhost:5000/commits/rails/rails/activity"
```

### Analytics (JWT required)
```bash
curl -H "Authorization: Bearer <token>" http://localhost:5000/analytics
```

---

## Webhooks Setup

1. Deploy to a public URL (or use ngrok for local dev)
2. Go to: `https://github.com/<owner>/<repo>/settings/hooks`
3. Payload URL: `https://your-domain.com/webhooks/github`
4. Content type: `application/json`
5. Secret: must match `WEBHOOK_SECRET` in `.env`
6. Events: send `push` (and any others you need)

View received events:
```bash
curl -H "Authorization: Bearer <token>" http://localhost:5000/webhooks/events
```

---

## Rate Limits

| Scope           | Limit            |
|-----------------|------------------|
| Default         | 200/day, 50/hour |
| List commits    | 30/min           |
| Get commit      | 30/min           |
| Today's commits | 20/min           |
| Compare         | 15/min           |
| Activity/Stats  | 10/min           |
| Token endpoint  | 10/min           |

---

## Caching

Responses are cached in-memory (swap for Redis in production):

| Endpoint    | TTL     |
|-------------|---------|
| List commits| 60s     |
| Single commit| 300s   |
| Activity    | 600s    |
| Contributors| 600s    |

---

## Environment Variables

| Variable         | Required | Description                                |
|------------------|----------|--------------------------------------------|
| `GITHUB_TOKEN`   | Yes      | Fine-grained PAT (repo read + metadata)    |
| `SECRET_KEY`     | Yes      | JWT signing key                            |
| `API_KEY`        | Yes      | Key exchanged for JWT                      |
| `WEBHOOK_SECRET` | Yes      | HMAC secret matching GitHub webhook config |

---

## Production Checklist

- [ ] Use gunicorn: `gunicorn -w 4 app:app`
- [ ] Replace SimpleCache with Redis (`CACHE_TYPE=redis`)
- [ ] Store `analytics` in a real DB (Postgres, SQLite)
- [ ] Move webhook events to a queue (Celery + Redis)
- [ ] Add HTTPS (nginx reverse proxy + certbot)
- [ ] Rotate `SECRET_KEY` and `API_KEY` regularly
