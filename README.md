# YT VidClipper

[![Live Demo](https://img.shields.io/badge/Live-Demo-brightgreen.svg)](https://yt-vidclipper-fe.vercel.app/)
[![MCP Repo](https://img.shields.io/badge/MCP-Repository-8A2BE2.svg)](https://github.com/divyanshusoni21/yt-vidclipper-mcp)
[![Docker](https://img.shields.io/badge/Docker-Enabled-2496ED.svg?logo=docker&logoColor=white)](https://www.docker.com/)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16-336791.svg?logo=postgresql&logoColor=white)](https://www.postgresql.org/)
[![Celery](https://img.shields.io/badge/Celery-Distributed_Tasks-37814A.svg?logo=celery&logoColor=white)](https://docs.celeryq.dev/)


A Django web application that allows users to extract specific segments from YouTube videos by providing a YouTube URL and timestamp range. The system handles video downloading, clipping, and serving the processed clip back to the user for download.

## Postman collection document
[Click here](https://documenter.getpostman.com/view/18000926/2sBXcHiedL)

## Features

- Extract clips from YouTube videos using URL and timestamp range
- Background processing with real-time status updates
- Adjust clip playback speed from 0.25x to 2.0x (upload your own video or use a generated clip)

## Efficiently Handles :
- Cancellation of an ongoing process of clip cutting and video playback speed adjustment
- Automated periodic cleanup of expired media files and orphan temporary files via Celery Beat

## Required Software

*   **Docker & Docker Compose** (*Recommended* — orchestrates Django, Celery workers, Redis, and PostgreSQL in isolated containers)
*   **Or for manual local setup without Docker:**
    *   **Python 3.11+**
    *   **PostgreSQL 16**
    *   **Redis** (In-memory message broker & cache)
    *   **FFmpeg** (Video clipping & playback speed adjustment)
    *   **Deno** (JavaScript runtime required by `yt-dlp-ejs` to solve YouTube challenges)

---

## Running the Application

### 🚀 Option 1: Running with Docker Compose (Recommended)

Docker Compose is the fastest and easiest way to spin up the entire backend stack with a single command.

#### 1. Configure Environment Variables
Create a `.env` file in the project root:
```env
# Django Settings
SECRET_KEY=your-secret-key-here
DEBUG=True

# Database Configuration (PostgreSQL)
# Note: Inside Docker, DB_HOST is automatically routed to 'db'
DB_NAME=yt_helper
DB_USERNAME=postgres
DB_PASSWORD=your_password_here
DB_HOST=localhost

# Redis Configuration
# Note: Inside Docker, REDIS_HOST is automatically routed to 'redis'
REDIS_HOST=localhost
REDIS_PORT=6379
REDIS_DB=0

ADMIN_EMAIL=divyanshusoni061@gmail.com
ADMIN_PHONE=917372958746
FRONTEND_URL=http://localhost:8000

DEFAULT_PASSWORD=defaultPassword

CSRF_TRUSTED_ORIGINS=http://127.1.1:8000,http://localhost:3000,http://localhost:5173
ALLOWED_HOSTS=127.0.0.1,localhost
CORS_ALLOWED_ORIGINS=http://localhost:3000,http://localhost:5173

BREVO_API_KEY=your_brevo_api_key
PROXIES=http://username:password@domain

# Set True in production behind Nginx to offload MP4 downloads via X-Accel-Redirect
USE_NGINX_ACCEL_REDIRECT=False
NGINX_ACCEL_REDIRECT_PREFIX=/internal_media
```

#### 2. Start All Services
```bash
docker compose up --build
```
Or run in the background (detached):
```bash
docker compose up -d --build
```

#### What Services Are Running:
| Service | Container Name | Host Port | Internal Port | Description |
|---|---|---|---|---|
| `web` | `yt_helper_web` | `8000` | `8000` | Django API on Gunicorn (automatically runs migrations on startup) |
| `db` | `yt_helper_db` | `5433` | `5432` | PostgreSQL 16 database with persistent storage (`pgdata` volume) |
| `redis` | `yt_helper_redis` | `6379` | `6379` | Redis message broker & cache backend |
| `celery_video` | `yt_helper_celery_video` | - | - | Dedicated video worker (CPU-bound clipping & speed edits) |
| `celery_default`| `yt_helper_celery_default`| - | - | Default worker + Celery Beat (I/O, emails & periodic file cleanup) |

> **Host Port Note:** PostgreSQL is mapped to `5433:5432` on your host so it will never collide if you already have a native PostgreSQL running locally on port `5432`. Inside Docker, Django connects directly to `db:5432`.

#### Useful Docker Commands:
```bash
# View live logs from all containers
docker compose logs -f

# View logs for a specific service
docker compose logs -f web
docker compose logs -f celery_video
docker compose logs -f celery_default

# Run migrations manually inside the web container (if needed)
docker compose exec web python manage.py migrate

# Create a Django superuser
docker compose exec web python manage.py createsuperuser

# Stop all containers
docker compose down
```

---

### 🛠️ Option 2: Running Locally Without Docker (Manual Setup)

If you prefer to run services natively on your local machine:

#### 1. Python Environment Setup
```bash
# Clone the repository
git clone <repository-url>
cd yt_helper

# Create virtual environment
python3 -m venv venv

# Activate virtual environment
# macOS/Linux:
source venv/bin/activate
# Windows:
venv\Scripts\activate

# Install Python dependencies
pip install -r requirements.txt
```

#### 2. Install System Dependencies
Ensure FFmpeg, Redis, PostgreSQL, and Deno are installed:
- **macOS**: `brew install ffmpeg redis postgresql@16 deno`
- **Ubuntu/Debian**: `sudo apt install ffmpeg redis-server postgresql` and install [Deno](https://deno.com/)
- **Windows**: Download from [ffmpeg.org](https://ffmpeg.org/download.html), [redis.io](https://redis.io/download), and [postgresql.org](https://www.postgresql.org/download/)

#### 3. Database & Migrations Setup
Create a PostgreSQL database matching your `.env` settings (`DB_NAME`, `DB_USERNAME`, `DB_PASSWORD`), then run:
```bash
python manage.py migrate
python manage.py createsuperuser  # Optional
```

#### 4. Verify Installation
```bash
ffmpeg -version
redis-cli ping
python manage.py check
```

#### 5. Start Services Locally
You will need 4 separate terminal tabs:

- **Terminal 1 (Redis)**:
  ```bash
  redis-server
  ```
- **Terminal 2 (Django Web Server)**:
  ```bash
  source venv/bin/activate
  python manage.py runserver
  ```
- **Terminal 3 (Celery Video Worker)**:
  ```bash
  source venv/bin/activate
  celery -A yt_helper worker -Q video -c 1 -l info --prefetch-multiplier=1 --max-tasks-per-child=10 --max-memory-per-child=300000
  ```
- **Terminal 4 (Celery Default Worker + Beat Scheduler)**:
  ```bash
  source venv/bin/activate
  celery -A yt_helper worker --pool=threads -Q default -c 2 -B -l info
  ```

#### 6. Access the Application
- Admin interface: http://127.0.0.1:8000/admin/
- API endpoints: http://127.0.0.1:8000/api/

### Logs

Check application logs in the `log_files/` directory:
- `info.log` - General application information
- `warning.log` - Warnings and errors

---

## Background Task Architecture & Celery Deep Dive

> **Note:** This section details the production reliability patterns and performance choices implemented in [yt_helper/celery.py] and [home/tasks.py]. If you just want to run the project locally, the quick-start commands above are all you need!

The project splits background workloads into two distinct queues (`video` and `default`) and runs them with two tailored worker configurations.

```
                     ┌──────────────────┐
                     │  Django Web App  │
                     └────────┬─────────┘
                              │ Dispatches Tasks
                              ▼
                     ┌──────────────────┐
                     │   Redis Broker   │
                     └────┬────────┬────┘
                          │        │
           Queue: 'video' │        │ Queue: 'default'
                          ▼        ▼
       ┌──────────────────────┐  ┌─────────────────────────┐
       │     Video Worker     │  │ Default + Beat Worker   │
       │  (Prefork Pool, c=1) │  │  (Threads Pool, c=2, -B)│
       ├──────────────────────┤  ├─────────────────────────┤
       │ • Video clipping     │  │ • Transactional emails  │
       │ • Video speed edits  │  │ • Cancelled folder wipe │
       │                      │  │ • Periodic file cleanup │
       └──────────────────────┘  └─────────────────────────┘
```

---

### 1. Why Two Different Worker Pools & Concurrency Levels?

Different background jobs demand completely different server resources. Treating them the same causes heavy tasks to choke lightweight, time-sensitive tasks.

| Worker | Queue | Pool Type | Concurrency (`-c`) | Primary Tasks | Why This Setup? |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Video Worker** | `video` | `prefork` (processes) | `1` | Video downloading, clipping, re-encoding | Heavy CPU & RAM usage. Isolated OS processes bypass Python's GIL. Limiting to 1 prevents server CPU starvation and RAM spikes. |
| **Default Worker** | `default` | `threads` | `2` | Email delivery, delayed folder cleanup, periodic cron | Lightweight network & disk I/O. Threads use almost zero RAM. Embedded Celery Beat (`-B`) runs periodic maintenance without an extra daemon. |

- **Queue Isolation**: Video encoding jobs can take minutes. If emails and video jobs shared one queue, a burst of video requests would delay user verification or notification emails indefinitely.
- **Prefork vs. Threads**:
  - **Prefork (Separate OS Processes)**: FFmpeg and `yt-dlp` run intense media operations. Running in separate child processes provides true parallel compute and total memory isolation.
  - **Threads**: Network requests (e.g., calling the Brevo Email API) spend 99% of their time waiting for the remote server to respond. Threads handle concurrent waiting efficiently without allocating separate process memory footprints.
- **Embedded Beat (`-B`)**: Runs the periodic scheduler inside the default thread worker, saving the overhead of managing a third background daemon.

---

### 2. Deep Dive: Memory & Queue Management Flags

The video worker command includes critical stability flags:
```bash
celery -A yt_helper worker -Q video -c 1 -l info --prefetch-multiplier=1 --max-tasks-per-child=10 --max-memory-per-child=300000
```

#### A. `--prefetch-multiplier=1` (Fair Queue Distribution)
- **What is prefetching?** By default, Celery grabs a batch of tasks from Redis in advance (usually 4 tasks per worker slot) to reduce roundtrips.
- **Why it matters here:** For tasks that take seconds or minutes, batching is harmful. If Worker A prefetches 4 long video downloads, it will hoard them while an idle Worker B sits with nothing to do. Setting `--prefetch-multiplier=1` guarantees the worker only claims **one task at a time**, ensuring fair and immediate task distribution.

#### B. `--max-tasks-per-child=10` (Preventing Memory Leaks)
- **The problem:** Python media tools, C-extensions, and FFmpeg subprocesses frequently encounter memory fragmentation and gradual memory retention over time.
- **The solution:** Celery gracefully replaces the child worker process with a fresh one after every 10 tasks. This returns all process memory cleanly back to the operating system.

#### C. `--max-memory-per-child=300000` (Out-of-Memory Safeguard)
- **The problem:** Video resolutions vary wildly. A massive 4K video or complex re-encode could temporarily inflate memory usage.
- **The solution:** Sets an RSS memory limit (~300 MB). If a worker process crosses this ceiling after finishing a job, Celery retires it and spawns a fresh worker, preventing Out-Of-Memory (OOM) crashes on the server.

---

### 3. Graceful vs. Hard Limits: Soft Time Limits & Hard Time Limits

Every task has two distinct timers to keep workers from freezing:

- **Soft Time Limit** (`soft_time_limit=180` / 3 mins for video; 60s default):
  - When reached, Celery raises a standard Python exception: `SoftTimeLimitExceeded`.
  - **Why this is critical:** It gives the task a graceful chance to clean up! In [home/tasks.py], catching this exception immediately deletes partial download chunks and temp folders from disk before re-raising. Disk space is protected, and no orphan files are left behind.
- **Hard Time Limit** (`time_limit=240` / 4 mins for video; 120s default):
  - Acts as an uncompromised safety net. If a task freezes completely (for example, FFmpeg gets stuck in an un-interruptible C-level loop ignoring Python signals), Celery forcefully terminates the worker with `SIGKILL`. This ensures a rogue job will never permanently block a worker slot.

---

### 4. Smart Auto-Retries & Error Handling

Automatic retries are powerful, but blindly retrying every error is wasteful. The implementation distinguishes between temporary glitches and permanent failures:

- **Transient Errors (Safe to Retry)**:
  - Network timeouts, connection drops, or temporary third-party API hiccups retry automatically with **exponential backoff** (`retry_backoff=True`) and **random jitter** (`retry_jitter=True`). Jitter prevents the "thundering herd" problem where multiple retrying workers hammer an external service at the exact same second.
- **Permanent Errors (Skip Retries Immediately)**:
  - Specified via `dont_autoretry_for`:
    - `ExtractorError`, `GeoRestrictedError` (video blocked in country)
    - `UnavailableVideoError` (video deleted, private, or not found)
    - `UnsupportedError` (invalid URL format)
    - `ValueError`, `FileNotFoundError`, `ProcessingFailedException`
  - Retrying a deleted video or invalid URL will never succeed and only burns server bandwidth.
- **Unwrapping yt-dlp `DownloadError`**:
  - `yt-dlp` often wraps inner extraction exceptions in a generic `DownloadError`. The task inspects `exc.exc_info` to extract the true cause so permanent errors bypass retries immediately.

---

### 5. Crash Recovery, Late Acknowledgements & Poison-Pill Defense

Background workers must survive unexpected power loss, worker crashes, or OS kills without losing work or entering infinite crash loops.

#### A. Late Acknowledgment (`acks_late=True` & `reject_on_worker_lost=True`)
- Standard Celery acknowledges and removes a task from Redis the moment a worker picks it up. If the worker crashes mid-way, the task is lost forever.
- With `acks_late=True`, the message stays in Redis until the task **successfully finishes**. If the worker process abruptly dies, Redis re-queues the task so another worker can pick it up.

#### B. Safe Email Exception (`acks_late=False`)
- In `send_email_task`, `acks_late=False` is intentionally set. Unlike video downloads (which can safely be re-downloaded), duplicate emails sent to users are confusing and undesirable. The task acknowledges before sending so a crash right after the HTTP call cannot trigger duplicate emails.

#### C. Idempotency & Status Checking
- When a task is redelivered after a worker crash, the task first verifies the database record. If the user already cancelled the request (`CANCELLED`) or if it already finished (`COMPLETED`), it skips processing immediately.

#### D. Poison-Pill Protection (`record_crash_attempt`)
- **The danger:** If a corrupted video file causes FFmpeg or Python to crash with a segmentation fault every time, `acks_late=True` would re-queue the task forever, crashing workers in an endless loop.
- **The solution:** The task tracks worker startup counts in Redis cache (`celery-worker-starts:<task_id>`). If a task crashes the worker repeatedly beyond `maxWorkerCrashStarts`, the system intercepts it as a poison pill, marks the database status as `FAILED`, cleans up temporary files, and stops the crash loop.

---

### 6. Task State Tracking & Automated Scheduling

- **Accurate State Tracking (`task_track_started=True`)**:
  - By default, Celery reports tasks as `PENDING` until they finish or fail. Setting `task_track_started=True` allows the frontend and API to know when a task is actually actively executing (`STARTED`) versus waiting in line.
- **Automated Periodic File Cleanup (Celery Beat)**:
  - Celery Beat runs on a cron schedule (`crontab(minute=0, hour='*/6')`) defined in [yt_helper/celery.py].
  - Every 6 hours, `cleanup_old_files_task` cleans out video clips, user uploads, and orphan files older than `oldFileRetentionMinutes` (12 hours), ensuring the disk never fills up with abandoned files.

## Production Deploy Requirements (Must have)
- Javascript runtime [deno](https://deno.com/) installed on machine.
- Proxies bought from service providers like ([proxy-seller](https://proxy-seller.com/)). PS: ipv4 or residential proxies are recommended.
- **Nginx `X-Accel-Redirect` video streaming:** Set `USE_NGINX_ACCEL_REDIRECT=True` in `.env` and add an `internal` location block to your Nginx server block so Nginx streams MP4 files directly from disk instead of tying up Gunicorn worker threads:
  ```nginx
  location /internal_media/ {
      internal;
      alias /path/to/yt_helper/media/;
  }
  ```


## Commands which should be run frequently
- pip install --upgrade yt-dlp
- pip install --upgrade yt-dlp-ejs
These updates the ytdlp package so that project runs smoothly
