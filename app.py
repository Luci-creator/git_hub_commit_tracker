"""
Advanced GitHub Commits API
Features: Rate limiting, Redis caching, Webhooks, Background tasks, 
          JWT auth, Pagination, Analytics, Diff parsing, File stats
"""

import os
import hashlib
import hmac
import json
import logging
from datetime import datetime, timedelta
from functools import wraps
from threading import Thread
from collections import defaultdict
import time

import requests
from flask import Flask, request, jsonify, g
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_caching import Cache
from flask_cors import CORS
import jwt
from dotenv import load_dotenv

load_dotenv()

# ─────────────────────────────────────────────
# App Setup
# ─────────────────────────────────────────────
app = Flask(__name__)
app.config["SECRET_KEY"] = os.getenv("SECRET_KEY", "dev-secret-key-change-in-prod")
app.config["GITHUB_TOKEN"] = os.getenv("GITHUB_TOKEN", "")
app.config["WEBHOOK_SECRET"] = os.getenv("WEBHOOK_SECRET", "webhook-secret")
app.config["CACHE_TYPE"] = "SimpleCache"
app.config["CACHE_DEFAULT_TIMEOUT"] = 300

CORS(app)
cache = Cache(app)
limiter = Limiter(
    get_remote_address,
    app=app,
    default_limits=["200 per day", "50 per hour"],
    storage_uri="memory://",
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

# In-memory analytics store (use Redis in production)
analytics = defaultdict(lambda: {"calls": 0, "errors": 0, "last_called": None})
webhook_events = []  # stores last 100 webhook events


# ─────────────────────────────────────────────
# GitHub Helper
# ─────────────────────────────────────────────
GITHUB_API = "https://api.github.com"

def gh_headers():
    token = app.config["GITHUB_TOKEN"]
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def gh_get(path, params=None):
    url = f"{GITHUB_API}{path}"
    resp = requests.get(url, headers=gh_headers(), params=params, timeout=10)
    resp.raise_for_status()
    return resp.json(), dict(resp.headers)


# ─────────────────────────────────────────────
# Auth Middleware (JWT)
# ─────────────────────────────────────────────
def require_jwt(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        auth = request.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return jsonify({"error": "Missing or invalid Authorization header"}), 401
        token = auth.split(" ", 1)[1]
        try:
            payload = jwt.decode(token, app.config["SECRET_KEY"], algorithms=["HS256"])
            g.user = payload
        except jwt.ExpiredSignatureError:
            return jsonify({"error": "Token expired"}), 401
        except jwt.InvalidTokenError:
            return jsonify({"error": "Invalid token"}), 401
        return f(*args, **kwargs)
    return decorated


def track(endpoint):
    """Decorator to track API analytics."""
    def decorator(f):
        @wraps(f)
        def wrapper(*args, **kwargs):
            analytics[endpoint]["calls"] += 1
            analytics[endpoint]["last_called"] = datetime.utcnow().isoformat()
            try:
                result = f(*args, **kwargs)
                return result
            except Exception as e:
                analytics[endpoint]["errors"] += 1
                raise
        return wrapper
    return decorator


# ─────────────────────────────────────────────
# Routes: Auth
# ─────────────────────────────────────────────
@app.route("/auth/token", methods=["POST"])
@limiter.limit("10 per minute")
def get_token():
    """
    POST /auth/token
    Body: { "api_key": "<your-api-key>" }
    Returns a short-lived JWT for accessing protected endpoints.
    """
    data = request.get_json(silent=True) or {}
    api_key = data.get("api_key", "")
    expected = os.getenv("API_KEY", "demo-api-key")

    if not hmac.compare_digest(api_key, expected):
        return jsonify({"error": "Invalid API key"}), 403

    payload = {
        "sub": "api-user",
        "iat": datetime.utcnow(),
        "exp": datetime.utcnow() + timedelta(hours=1),
    }
    token = jwt.encode(payload, app.config["SECRET_KEY"], algorithm="HS256")
    return jsonify({"token": token, "expires_in": 3600, "type": "Bearer"})


# ─────────────────────────────────────────────
# Routes: Commits
# ─────────────────────────────────────────────
@app.route("/commits/<owner>/<repo>", methods=["GET"])
@limiter.limit("30 per minute")
@track("list_commits")
def list_commits(owner, repo):
    """
    GET /commits/<owner>/<repo>
    Query params:
      - sha        : branch/tag/SHA (default: repo default branch)
      - since      : ISO 8601 date (e.g., 2025-01-01T00:00:00Z)
      - until      : ISO 8601 date
      - author     : GitHub login or email
      - path       : only commits touching this file path
      - per_page   : 1–100 (default 30)
      - page       : page number (default 1)
    """
    params = {
        k: request.args[k]
        for k in ("sha", "since", "until", "author", "path", "per_page", "page")
        if k in request.args
    }
    params.setdefault("per_page", "30")
    params.setdefault("page", "1")

    cache_key = f"commits:{owner}:{repo}:{json.dumps(params, sort_keys=True)}"
    cached = cache.get(cache_key)
    if cached:
        return jsonify({"source": "cache", **cached})

    try:
        data, headers = gh_get(f"/repos/{owner}/{repo}/commits", params=params)
    except requests.HTTPError as e:
        return jsonify({"error": str(e), "status": e.response.status_code}), e.response.status_code

    enriched = []
    for c in data:
        enriched.append({
            "sha": c["sha"],
            "short_sha": c["sha"][:7],
            "message": c["commit"]["message"],
            "message_headline": c["commit"]["message"].split("\n")[0],
            "author": {
                "name": c["commit"]["author"]["name"],
                "email": c["commit"]["author"]["email"],
                "login": (c.get("author") or {}).get("login"),
                "avatar": (c.get("author") or {}).get("avatar_url"),
                "date": c["commit"]["author"]["date"],
            },
            "committer": {
                "name": c["commit"]["committer"]["name"],
                "date": c["commit"]["committer"]["date"],
            },
            "url": c["html_url"],
            "api_url": c["url"],
            "parents": [p["sha"][:7] for p in c.get("parents", [])],
            "verified": c["commit"]["verification"]["verified"],
        })

    link_header = headers.get("Link", "")
    pagination = _parse_link_header(link_header)

    result = {
        "repo": f"{owner}/{repo}",
        "count": len(enriched),
        "page": int(params["page"]),
        "per_page": int(params["per_page"]),
        "pagination": pagination,
        "commits": enriched,
    }
    cache.set(cache_key, result, timeout=60)
    return jsonify({"source": "github", **result})


@app.route("/commits/<owner>/<repo>/<sha>", methods=["GET"])
@limiter.limit("30 per minute")
@track("get_commit")
def get_commit(owner, repo, sha):
    """
    GET /commits/<owner>/<repo>/<sha>
    Returns full commit detail including file diffs and stats.
    """
    cache_key = f"commit:{owner}:{repo}:{sha}"
    cached = cache.get(cache_key)
    if cached:
        return jsonify({"source": "cache", **cached})

    try:
        data, _ = gh_get(f"/repos/{owner}/{repo}/commits/{sha}")
    except requests.HTTPError as e:
        return jsonify({"error": str(e)}), e.response.status_code

    files = []
    for f in data.get("files", []):
        files.append({
            "filename": f["filename"],
            "status": f["status"],          # added | removed | modified | renamed
            "additions": f["additions"],
            "deletions": f["deletions"],
            "changes": f["changes"],
            "patch": f.get("patch", ""),    # unified diff
            "blob_url": f.get("blob_url"),
            "raw_url": f.get("raw_url"),
        })

    stats = data.get("stats", {})
    result = {
        "sha": data["sha"],
        "short_sha": data["sha"][:7],
        "message": data["commit"]["message"],
        "author": {
            "name": data["commit"]["author"]["name"],
            "email": data["commit"]["author"]["email"],
            "login": (data.get("author") or {}).get("login"),
            "avatar": (data.get("author") or {}).get("avatar_url"),
            "date": data["commit"]["author"]["date"],
        },
        "stats": {
            "total": stats.get("total", 0),
            "additions": stats.get("additions", 0),
            "deletions": stats.get("deletions", 0),
        },
        "files_changed": len(files),
        "files": files,
        "parents": [p["sha"] for p in data.get("parents", [])],
        "verified": data["commit"]["verification"]["verified"],
        "html_url": data["html_url"],
    }
    cache.set(cache_key, result, timeout=300)
    return jsonify({"source": "github", **result})


@app.route("/commits/<owner>/<repo>/today", methods=["GET"])
@limiter.limit("20 per minute")
@track("today_commits")
def today_commits(owner, repo):
    """
    GET /commits/<owner>/<repo>/today
    Returns all commits pushed today (UTC) with aggregate stats.
    Optional: ?author=<login>
    """
    today = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    since = today.strftime("%Y-%m-%dT%H:%M:%SZ")

    params = {"since": since, "per_page": "100"}
    if "author" in request.args:
        params["author"] = request.args["author"]

    try:
        data, _ = gh_get(f"/repos/{owner}/{repo}/commits", params=params)
    except requests.HTTPError as e:
        return jsonify({"error": str(e)}), e.response.status_code

    commits = []
    authors_set = {}
    for c in data:
        login = (c.get("author") or {}).get("login")
        name = c["commit"]["author"]["name"]
        key = login or name
        authors_set[key] = authors_set.get(key, 0) + 1
        commits.append({
            "sha": c["sha"][:7],
            "message": c["commit"]["message"].split("\n")[0],
            "author": login or name,
            "time": c["commit"]["author"]["date"],
        })

    return jsonify({
        "repo": f"{owner}/{repo}",
        "date": today.date().isoformat(),
        "total_commits": len(commits),
        "unique_authors": len(authors_set),
        "top_authors": sorted(authors_set.items(), key=lambda x: -x[1]),
        "commits": commits,
    })


@app.route("/commits/<owner>/<repo>/diff/<base>/<head>", methods=["GET"])
@limiter.limit("15 per minute")
@track("compare_commits")
def compare_commits(owner, repo, base, head):
    """
    GET /commits/<owner>/<repo>/diff/<base>/<head>
    Compare two commits/branches. Returns changed files and stats.
    """
    try:
        data, _ = gh_get(f"/repos/{owner}/{repo}/compare/{base}...{head}")
    except requests.HTTPError as e:
        return jsonify({"error": str(e)}), e.response.status_code

    return jsonify({
        "base": base,
        "head": head,
        "status": data["status"],           # ahead | behind | diverged | identical
        "ahead_by": data["ahead_by"],
        "behind_by": data["behind_by"],
        "total_commits": data["total_commits"],
        "files_changed": len(data.get("files", [])),
        "stats": {
            "additions": sum(f["additions"] for f in data.get("files", [])),
            "deletions": sum(f["deletions"] for f in data.get("files", [])),
        },
        "commits": [
            {
                "sha": c["sha"][:7],
                "message": c["commit"]["message"].split("\n")[0],
                "author": c["commit"]["author"]["name"],
                "date": c["commit"]["author"]["date"],
            }
            for c in data.get("commits", [])
        ],
        "files": [
            {
                "filename": f["filename"],
                "status": f["status"],
                "additions": f["additions"],
                "deletions": f["deletions"],
            }
            for f in data.get("files", [])
        ],
    })


@app.route("/commits/<owner>/<repo>/activity", methods=["GET"])
@limiter.limit("10 per minute")
@track("commit_activity")
@cache.cached(timeout=600, query_string=True)
def commit_activity(owner, repo):
    """
    GET /commits/<owner>/<repo>/activity
    Returns weekly commit activity for the last year.
    """
    try:
        data, _ = gh_get(f"/repos/{owner}/{repo}/stats/commit_activity")
    except requests.HTTPError as e:
        return jsonify({"error": str(e)}), e.response.status_code

    if not data:
        return jsonify({"message": "GitHub is computing stats, retry in ~10s"}), 202

    weeks = []
    for w in data:
        dt = datetime.utcfromtimestamp(w["week"])
        weeks.append({
            "week_start": dt.date().isoformat(),
            "total": w["total"],
            "days": {
                "sun": w["days"][0], "mon": w["days"][1], "tue": w["days"][2],
                "wed": w["days"][3], "thu": w["days"][4], "fri": w["days"][5], "sat": w["days"][6],
            },
        })

    total = sum(w["total"] for w in weeks)
    peak = max(weeks, key=lambda x: x["total"])
    return jsonify({
        "repo": f"{owner}/{repo}",
        "weeks_analyzed": len(weeks),
        "total_commits_year": total,
        "average_per_week": round(total / len(weeks), 2) if weeks else 0,
        "peak_week": peak,
        "activity": weeks,
    })


@app.route("/commits/<owner>/<repo>/contributors", methods=["GET"])
@limiter.limit("10 per minute")
@track("contributors")
@cache.cached(timeout=600, query_string=True)
def contributors(owner, repo):
    """
    GET /commits/<owner>/<repo>/contributors
    Returns contributor commit stats (additions/deletions/commits per week).
    """
    try:
        data, _ = gh_get(f"/repos/{owner}/{repo}/stats/contributors")
    except requests.HTTPError as e:
        return jsonify({"error": str(e)}), e.response.status_code

    if not data:
        return jsonify({"message": "Computing stats, retry shortly"}), 202

    contributors_list = []
    for c in sorted(data, key=lambda x: -x["total"]):
        contributors_list.append({
            "login": c["author"]["login"],
            "avatar": c["author"]["avatar_url"],
            "total_commits": c["total"],
            "additions": sum(w["a"] for w in c["weeks"]),
            "deletions": sum(w["d"] for w in c["weeks"]),
        })

    return jsonify({
        "repo": f"{owner}/{repo}",
        "total_contributors": len(contributors_list),
        "contributors": contributors_list,
    })


# ─────────────────────────────────────────────
# Routes: Webhooks
# ─────────────────────────────────────────────
@app.route("/webhooks/github", methods=["POST"])
def github_webhook():
    """
    POST /webhooks/github
    Receives GitHub push/commit webhooks. Validates HMAC-SHA256 signature.
    Register this URL in your GitHub repo → Settings → Webhooks.
    """
    sig = request.headers.get("X-Hub-Signature-256", "")
    secret = app.config["WEBHOOK_SECRET"].encode()
    body = request.get_data()

    expected = "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return jsonify({"error": "Invalid signature"}), 403

    event_type = request.headers.get("X-GitHub-Event", "unknown")
    delivery_id = request.headers.get("X-GitHub-Delivery", "")
    payload = request.get_json(silent=True) or {}

    event = {
        "id": delivery_id,
        "event": event_type,
        "repo": payload.get("repository", {}).get("full_name"),
        "received_at": datetime.utcnow().isoformat(),
        "summary": _summarize_webhook(event_type, payload),
    }

    webhook_events.insert(0, event)
    if len(webhook_events) > 100:
        webhook_events.pop()

    # Fire background task
    Thread(target=_process_webhook_async, args=(event,), daemon=True).start()

    logger.info(f"Webhook received: {event_type} for {event['repo']}")
    return jsonify({"status": "accepted", "delivery": delivery_id}), 202


@app.route("/webhooks/events", methods=["GET"])
@require_jwt
def list_webhook_events():
    """GET /webhooks/events — List recent webhook events (requires JWT)."""
    limit = min(int(request.args.get("limit", 20)), 100)
    return jsonify({
        "total": len(webhook_events),
        "events": webhook_events[:limit],
    })


# ─────────────────────────────────────────────
# Routes: Cache & Analytics
# ─────────────────────────────────────────────
@app.route("/cache/clear", methods=["DELETE"])
@require_jwt
@limiter.limit("5 per minute")
def clear_cache():
    """DELETE /cache/clear — Flush all cached responses (requires JWT)."""
    cache.clear()
    return jsonify({"status": "cache cleared", "timestamp": datetime.utcnow().isoformat()})


@app.route("/analytics", methods=["GET"])
@require_jwt
def get_analytics():
    """GET /analytics — Endpoint call counts and error rates (requires JWT)."""
    return jsonify({
        "endpoints": dict(analytics),
        "timestamp": datetime.utcnow().isoformat(),
    })


# ─────────────────────────────────────────────
# Routes: Health
# ─────────────────────────────────────────────
@app.route("/health", methods=["GET"])
def health():
    """GET /health — Liveness check."""
    return jsonify({
        "status": "ok",
        "timestamp": datetime.utcnow().isoformat(),
        "github_token_configured": bool(app.config["GITHUB_TOKEN"]),
    })


@app.route("/", methods=["GET"])
def index():
    return jsonify({
        "name": "Advanced GitHub Commits API",
        "version": "2.0.0",
        "endpoints": {
            "auth": "POST /auth/token",
            "health": "GET /health",
            "list_commits": "GET /commits/<owner>/<repo>",
            "get_commit": "GET /commits/<owner>/<repo>/<sha>",
            "today": "GET /commits/<owner>/<repo>/today",
            "diff": "GET /commits/<owner>/<repo>/diff/<base>/<head>",
            "activity": "GET /commits/<owner>/<repo>/activity",
            "contributors": "GET /commits/<owner>/<repo>/contributors",
            "webhook_receive": "POST /webhooks/github",
            "webhook_events": "GET /webhooks/events [JWT]",
            "analytics": "GET /analytics [JWT]",
            "cache_clear": "DELETE /cache/clear [JWT]",
        },
    })


# ─────────────────────────────────────────────
# Error Handlers
# ─────────────────────────────────────────────
@app.errorhandler(404)
def not_found(e):
    return jsonify({"error": "Not found"}), 404

@app.errorhandler(429)
def rate_limited(e):
    return jsonify({"error": "Rate limit exceeded", "retry_after": str(e.description)}), 429

@app.errorhandler(500)
def server_error(e):
    return jsonify({"error": "Internal server error"}), 500


# ─────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────
def _parse_link_header(header):
    """Parse GitHub's Link header into a dict."""
    links = {}
    for part in header.split(","):
        part = part.strip()
        if not part:
            continue
        url_part, *rels = part.split(";")
        url = url_part.strip().strip("<>")
        for rel in rels:
            rel = rel.strip()
            if rel.startswith('rel="'):
                name = rel[5:-1]
                links[name] = url
    return links


def _summarize_webhook(event_type, payload):
    if event_type == "push":
        return {
            "pusher": payload.get("pusher", {}).get("name"),
            "ref": payload.get("ref"),
            "commits": len(payload.get("commits", [])),
            "head_commit": (payload.get("head_commit") or {}).get("message", "")[:72],
        }
    if event_type == "create":
        return {"ref_type": payload.get("ref_type"), "ref": payload.get("ref")}
    return {}


def _process_webhook_async(event):
    """Background task triggered on each webhook — extend with DB writes, Slack alerts, etc."""
    time.sleep(0.1)
    logger.info(f"[async] processed webhook {event['id']} type={event['event']}")


# ─────────────────────────────────────────────
if __name__ == "__main__":
    app.run(debug=True, port=5000)
