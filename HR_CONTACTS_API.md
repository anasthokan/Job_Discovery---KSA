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

Contacts come from hiring emails and phone numbers already published on job listings, then from each company's own website and its careers and contact pages. Companies that are not in the jobs table are included from the companies directory and the preferred-employer catalog. When a company's website is unknown, the scrape looks it up by company name. Job boards and applicant-tracking portals such as Workday are never used as the company website. Personal user phones on this platform are not part of this list.

The scrape saves results as it goes. If the API restarts during a scrape, or no list has been saved yet, the scrape continues in the background.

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
| `include_empty` | `false` | `true` also returns companies with no email or phone |
| `limit` | `50` | 1 to 200 |
| `page` | `1` | |

By default the list only contains companies with an email or a phone. Companies with both come first. `scraping: true` in the response means more contacts are still being added.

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

`email` and `phone` are the first values. `emails` and `phones` hold every public hiring contact found for that company. `sources` lists where they came from: `job_listing`, `company_page`, or `same_company` (another branch on the same website).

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
HR_CONTACTS_MAX_COMPANIES=1500
```

`HR_CONTACTS_MAX_COMPANIES` limits how many company websites one run opens (up to 5000). Job listings are read for every company.
