# HR Email and Phone API

Give this document to the frontend or backend developer who will call the API.

**Production base URL:** `https://agentsksa.atozeesolutions.com`

Local example: `http://127.0.0.1:9001`

Interactive try-out: [https://agentsksa.atozeesolutions.com/docs](https://agentsksa.atozeesolutions.com/docs)

## What it does

1. **Company list** — return HR emails and phone numbers grouped by company
2. **Lookup** — return the hiring contact for one company
3. **Scrape** — read saved job listings and public career/contact pages, then save the company-wise list
4. **Schedule** — the scrape runs **once a week** (default Sunday 03:00 Asia/Riyadh)

Contacts come from hiring emails and phone numbers already published on job listings, then from the company's public careers and contact pages. Companies that are not in the jobs table are included from the companies directory and the preferred-employer catalog. For those companies the scrape finds the public career page first. Personal user phones on this platform are not part of this list.

## Endpoints

| Method | Path | Use |
| --- | --- | --- |
| GET | `/api/health` | Liveness (`hr_contacts`) |
| GET, POST | `/api/hr-contacts` | Company-wise HR mail and mobile list |
| GET | `/api/hr-contacts/lookup` | One company |
| POST | `/api/hr-contacts/lookup` | One company, JSON body |
| POST | `/api/hr-contacts/scrape` | Start a company-wise scrape |
| GET | `/api/hr-contacts/status` | Last scrape, counts, weekly schedule |

No auth. The scrape returns immediately; poll `/api/hr-contacts/status` until `running` is false.

## List contacts

```bash
curl "{BASE_URL}/api/hr-contacts?company=Sadita&has_email=true&limit=20&page=1"
```

```js
const params = new URLSearchParams({
  company: "Sadita",
  has_email: "true",
  limit: "20",
  page: "1",
});
const res = await fetch(`${BASE_URL}/api/hr-contacts?${params}`);
const data = await res.json();
if (!res.ok) throw new Error(data.detail || "HR contacts failed");
// data.contacts[].company, data.contacts[].email, data.contacts[].phone
```

| Query | Default | Notes |
| --- | --- | --- |
| `company` | `""` | Company name substring |
| `q` | `""` | Search company, email, phone, or website |
| `has_email` | | `true` keeps companies with an HR email |
| `has_phone` | | `true` keeps companies with a phone number |
| `limit` | `50` | 1 to 200 |
| `page` | `1` | |

Example contact:

```json
{
  "company": "Sadita Holding Company",
  "email": "hr@sadita.net",
  "phone": "+966551234567",
  "emails": ["hr@sadita.net"],
  "phones": ["+966551234567"],
  "website": "https://sadita.net/",
  "career_page": "https://sadita.net/careers",
  "sources": ["job_listing"],
  "job_count": 2,
  "scraped_at": "2026-12-28T05:00:00+00:00"
}
```

`email` and `phone` are the first values. `emails` and `phones` hold every public hiring contact found for that company.

## One company

```bash
curl "{BASE_URL}/api/hr-contacts/lookup?company=Sadita%20Holding%20Company"
```

Set `refresh=true` to read that company's public career and contact pages again.

## Start a scrape

```bash
curl -X POST "{BASE_URL}/api/hr-contacts/scrape" -H "Content-Type: application/json" -d "{\"fetch_pages\":true}"
```

The weekly job uses the same scrape. `GET /api/hr-contacts/status` shows `schedule.cadence = weekly`.

## Environment

```
HR_CONTACTS_ENABLED=true
HR_CONTACTS_DAY=sun
HR_CONTACTS_HOUR=3
HR_CONTACTS_FETCH_PAGES=true
HR_CONTACTS_MAX_COMPANIES=1200
```
