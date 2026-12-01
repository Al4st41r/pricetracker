# Price Tracker

A Flask web application that monitors product prices from online stores and alerts users when prices drop below target thresholds.

**Version:** 0.5.2

## Features

- Track product prices from various online retailers
- Automatic price checks (midnight daily by default; schedule is configurable)
- Email notifications when target prices are reached
- Browser emulation to bypass bot protection (Playwright)
- Visual price element selector with auto-detection
- Multi-currency support (USD, EUR, GBP)
- Website-specific parsers for automatic price extraction
- User authentication and settings management
- Bookmarklet and iOS Share Sheet shortcut to add items in one tap (personal API token)

## Quick Start

### Development Server

```bash
# Run the development server
uv run python app.py
```

The development server runs on port 5012.

### Production Deployment

The application is deployed at `http://architools.duckdns.org/pricetracker` using:
- **Nginx** as reverse proxy
- **systemd** service for process management
- **uv** for Python environment management

```bash
# Restart the production service after Python code changes
sudo systemctl restart pricetracker.service

# View service logs
journalctl -u pricetracker.service -f
```

**Important:** Static files and templates are symlinked to `/var/www/html/pricetracker/`, so changes are immediately reflected. Local CSS and JS are referenced through `static_url()`, which appends a content hash (`?v=<md5[:8]>`), so browsers fetch updated files automatically without a hard refresh. Only Python code changes require a service restart.

## Configuration

### Price check schedule

By default the price check runs once a day at midnight (server local time). Two optional environment variables, set in `.env` (see `.env.example`), change this:

| Variable | Description | Default |
|---|---|---|
| `PRICE_CHECK_TIMES` | Comma-separated list of 24-hour `HH:MM` times (server local time) at which the check runs. | `00:00` |
| `PRICE_CHECK_INTERVAL_HOURS` | A positive number of hours (decimals allowed, minimum `0.25`). Checks run every N hours from service start, and `PRICE_CHECK_TIMES` is ignored. | unset |

Examples:

```bash
# Twice daily, at 06:00 and 18:00
PRICE_CHECK_TIMES=06:00,18:00

# Every 30 minutes from service start (PRICE_CHECK_TIMES is ignored)
PRICE_CHECK_INTERVAL_HOURS=0.5
```

Invalid values are logged as a warning and the application falls back to the default (midnight daily). Restart the service for changes to take effect:

```bash
sudo systemctl restart pricetracker.service
```

The active schedule is shown on the Settings page, under the account details.

## Adding items from other apps

A bookmarklet (desktop and mobile Safari) and an iOS Shortcut (Share Sheet) add the current product page without opening the dashboard. Both use a personal API token.

1. Open **Settings** and select **Generate token**. Only a SHA-256 hash of the token is stored, so the token, the bookmarklet and the Shortcut values are shown once. Regenerate the token if it is lost or leaked; this disables the old bookmarklet and Shortcut. **Revoke token** disables it without a replacement.
2. Tokens expire after `API_TOKEN_TTL_DAYS` days (default `90`; `0` = no expiry).
3. The Settings page contains the bookmarklet link and a step-by-step iOS Shortcuts guide.

The bookmarklet opens `/quick_add` in a new tab with the token and page URL in the URL fragment (not sent to the server or logged). That page strips the fragment and calls the API. This avoids the Content Security Policy that many shops apply to in-page requests.

### API

`POST /pricetracker/api/add_item`

| Item | Value |
|---|---|
| Header | `Authorization: Bearer <token>` |
| Body (JSON) | `{"url": "https://...", "target_price": 12.50}` (`target_price` optional; default 10% below the detected price) |
| 201 | Item added: `{"success": true, "created": true, "message": "...", "item": {...}, "item_url": "..."}` |
| 200 | URL already tracked: `"created": false` |
| 400 / 401 | Invalid URL or body / missing, invalid or expired token |
| 422 / 502 / 504 | No price detected / page error / page load timeout; `open_url` links to the dashboard for manual entry |

The endpoint runs the same Playwright discovery as `/discover_price`, so a request takes 5 to 30 seconds. CORS is open (`*`) because the endpoint uses bearer tokens, not cookies.

```bash
curl -X POST https://architools.drawingtable.net/pricetracker/api/add_item \
  -H "Authorization: Bearer pt_..." -H "Content-Type: application/json" \
  -d '{"url": "https://www.example.com/product"}'
```

## Project Structure

```
pricetracker/
├── app.py                  # Main Flask application
├── static/
│   ├── css/
│   │   └── style.css       # Application styles
│   └── js/
│       ├── main.js         # Main application logic
│       └── inspector.js    # Price element detection
├── templates/
│   ├── index.html          # Main tracking interface
│   ├── login.html          # Login page
│   ├── register.html       # Registration page
│   ├── settings.html       # User settings
│   └── about.html          # Usage instructions
├── parsers/                # Website-specific parsers
│   ├── __init__.py
│   ├── _template.py
│   └── [various parser files]
├── debug/                  # Debugging tools
└── instance/
    └── pricetracker.db     # SQLite database
```

## Database Management

```bash
# Query tracked items
python query_items.py

# Count users
python count_users.py

# Print all users
python print_users.py

# Report user growth (exit 1 if over threshold; defaults 100 total / 10 per 24h)
uv run user_report.py --log user_report.log

# Reset user password
python debug/reset_.py <username> <new_password>
```

## Backup

```bash
# Create backup with version update
bash backup.sh <new_version>
```

Backups are stored in `~/WebApps/pricetracker/backups/` with format `YYYYMMDD-VERSION-COMMENT`.

## Phase 2: Browser Emulation

The application uses Playwright headless browser to bypass bot protection on websites that block automated scraping.

**Endpoint:** `/discover_price` (POST)

**Features:**
- Chromium headless browser with 1280x720 viewport
- Automatic price detection using heuristics
- Screenshot capture for visual confirmation
- Handles JavaScript-heavy sites and Cloudflare protection

**Test Results:** See `PHASE2_TEST_RESULTS.md` for performance metrics.

## Adding New Parser

Create a new parser file in `parsers/` directory:

```python
# parsers/example.py
domains = ['example.com']

def parse(soup):
    """Extract price from BeautifulSoup object"""
    price_elem = soup.select_one('.price')
    if price_elem:
        return {
            'price': price_elem.text.strip(),
            'currency': 'GBP',
            'selector': '.price'
        }
    return None
```

The parser will be automatically loaded at startup.

## Security Considerations

- Database: SQLite at `instance/pricetracker.db`
- Passwords: Hashed using Werkzeug security functions
- Authentication: All routes except login/register require `@login_required`
- **TODO:** Move SECRET_KEY to environment variable

## Known Issues

- **Timeout:** Browser page loads time out after `PLAYWRIGHT_TIMEOUT_MS` (default 30000 ms; see `.env.example`). Slow pages can be given a per-item override of 5-300 seconds via Edit > Timeout (s) on the dashboard. Items whose last scheduled check timed out or failed show a "Last check timed out" or "Last check failed" badge in the Method column.
- **Email notifications:** Currently a placeholder function (not implemented)

## Dependencies

- Flask - Web framework
- Flask-Login - User session management
- Flask-SQLAlchemy - Database ORM
- BeautifulSoup4 - HTML parsing
- Playwright - Browser automation
- Schedule - Price check scheduler

## Documentation

- `CLAUDE.md` - Development guide for AI assistants
- `DEPLOYMENT.md` - Deployment instructions
- `gemini.md` - Project history and requirements
- `debug/debug.md` - Debugging tools documentation
- `PHASE2_TEST_RESULTS.md` - Browser emulation test results

## Support

For issues or questions, consult the documentation files or check the service logs.
