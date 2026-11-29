"""Collect recent entry-level jobs in Nigeria from companies' public job boards.

Supported boards: Greenhouse, Workable and BambooHR. Parsing and filtering are pure
functions; only fetching uses the network, and `fetch` is swappable so tests stay offline. Field names
come from real responses saved in tests/fixtures/, not just from the docs.
"""

import http.client
import json
import re
import urllib.parse
from datetime import date, datetime, time

from radar.digest import LAGOS
from radar.news import fetch_url

BOARD_URLS = {
    "greenhouse": "https://boards-api.greenhouse.io/v1/boards/{id}/jobs",
    "workable": "https://apply.workable.com/api/v1/widget/accounts/{id}",
    "bamboohr": "https://{id}.bamboohr.com/careers/list",
}
# BambooHR's list has no posting date, so each job's own page is read for it
BAMBOOHR_DETAIL = "https://{id}.bamboohr.com/careers/{job}/detail"
BAMBOOHR_REMOTE = "1"  # locationType: "0" on-site and "2" hybrid at Paga; "1" was every remote role seen
ENTRY_LEVELS = {"internship", "entry level", "associate"}  # Workable "experience" values


def board_url(board):
    """The public API address for a board in config."""
    return BOARD_URLS[board["source"]].format(id=urllib.parse.quote(board["id"], safe=""))


def clean(text):
    """Collapse whitespace; anything that isn't text becomes ''."""
    return " ".join(text.split()) if isinstance(text, str) else ""


def parse_timestamp(text):
    """An ISO timestamp with a timezone ('2026-11-17T13:07:33-05:00'), or None."""
    try:
        moment = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    return moment if moment.tzinfo else None


def parse_day(text):
    """A date like '2026-10-02' as midnight in Lagos, or None."""
    try:
        return datetime.combine(date.fromisoformat(text), time(0), tzinfo=LAGOS)
    except (TypeError, ValueError):
        return None


def job_list(data, key):
    """The list of jobs under `key`, or ValueError if the response isn't shaped as expected."""
    jobs = data.get(key) if isinstance(data, dict) else None
    if not isinstance(jobs, list):
        raise ValueError(f"unexpected response (no '{key}' list)")
    return [job for job in jobs if isinstance(job, dict)]


def parse_greenhouse(data, company):
    """Jobs from a Greenhouse board response. Jobs missing a title, link or date are skipped."""
    jobs = []
    for job in job_list(data, "jobs"):
        title, link = clean(job.get("title")), clean(job.get("absolute_url"))
        posted = parse_timestamp(job.get("first_published")) or parse_timestamp(
            job.get("updated_at")
        )
        location = job.get("location")
        name = clean(location.get("name")) if isinstance(location, dict) else ""
        if not title or not link or posted is None:
            continue
        jobs.append(
            {
                # One role is often posted once per location with the same internal_job_id
                "key": f"greenhouse:{job.get('internal_job_id') or job.get('id')}",
                "title": title,
                "company": company,
                "link": link,
                "locations": [part.strip() for part in name.split(";") if part.strip()],
                "level": "",
                "posted": posted,
            }
        )
    return jobs


def workable_locations(job):
    """Readable location strings for a Workable job, prefixed 'Remote, ' if it is remote."""
    raw = job.get("locations")
    entries = [loc for loc in raw if isinstance(loc, dict)] if isinstance(raw, list) else []
    entries = [loc for loc in entries if not loc.get("hidden")] or [job]
    names = []
    for loc in entries:
        parts = []
        for part in (loc.get("city"), loc.get("region") or loc.get("state"), loc.get("country")):
            part = clean(part)
            if part and part not in parts:  # "Lagos, Lagos, Nigeria" -> "Lagos, Nigeria"
                parts.append(part)
        if parts:
            names.append(("Remote, " if job.get("telecommuting") else "") + ", ".join(parts))
    return names


def parse_workable(data, company):
    """Jobs from a Workable widget response. Jobs missing a title, link or date are skipped."""
    jobs = []
    for job in job_list(data, "jobs"):
        title = clean(job.get("title"))
        link = clean(job.get("url")) or clean(job.get("shortlink"))
        posted = parse_day(job.get("published_on")) or parse_day(job.get("created_at"))
        if not title or not link or posted is None:
            continue
        jobs.append(
            {
                # Workable repeats a job once per location with the same shortcode
                "key": f"workable:{job.get('shortcode') or link}",
                "title": title,
                "company": company,
                "link": link,
                "locations": workable_locations(job),
                "level": clean(job.get("experience")),
                "posted": posted,
            }
        )
    return jobs


PARSERS = {"greenhouse": parse_greenhouse, "workable": parse_workable}


def bamboohr_opening(data):
    """The jobOpening of a BambooHR job page, or ValueError if it isn't there."""
    result = data.get("result") if isinstance(data, dict) else None
    opening = result.get("jobOpening") if isinstance(result, dict) else None
    if not isinstance(opening, dict):
        raise ValueError("unexpected response (no 'jobOpening')")
    return opening


def bamboohr_locations(opening):
    """Readable location for a BambooHR job page, prefixed 'Remote, ' if it is remote."""
    location = opening.get("location")
    location = location if isinstance(location, dict) else {}
    ats = opening.get("atsLocation")
    ats = ats if isinstance(ats, dict) else {}
    parts = []
    for part in (
        location.get("city") or ats.get("city"),
        location.get("state") or ats.get("state"),
        location.get("addressCountry") or ats.get("country"),
    ):
        part = clean(part)
        if part and part not in parts:
            parts.append(part)
    if not parts:
        return []
    remote = opening.get("locationType") == BAMBOOHR_REMOTE
    return [("Remote, " if remote else "") + ", ".join(parts)]


def parse_bamboohr_job(data, company, board_id, job_id):
    """One job from a BambooHR job page, or None if it has no title or date."""
    opening = bamboohr_opening(data)
    title = clean(opening.get("jobOpeningName"))
    posted = parse_day(opening.get("datePosted"))
    if not title or posted is None:
        return None
    fallback = f"https://{board_id}.bamboohr.com/careers/{job_id}"
    return {
        "key": f"bamboohr:{board_id}:{job_id}",
        "title": title,
        "company": company,
        "link": clean(opening.get("jobOpeningShareUrl")) or fallback,
        "locations": bamboohr_locations(opening),
        # Not read from the board: Paga's intern role says "Experienced"
        "level": "",
        "posted": posted,
    }


def collect_bamboohr(board, settings, fetch):
    """Jobs from a BambooHR board, and errors for job pages that couldn't be read.

    The list has titles but no dates, so only titles that pass the entry-level and tech
    filters get their own page fetched (a few requests a day, not one per job).
    """
    jobs, errors = [], []
    data = json.loads(fetch(board_url(board)))
    for stub in job_list(data, "result"):
        title, job_id = clean(stub.get("jobOpeningName")), stub.get("id")
        if not isinstance(job_id, str) or not job_id.isdigit():
            continue
        probe = {"title": title, "level": ""}
        if not is_entry_level(probe, settings["exclude_titles"]):
            continue
        if not title or not is_tech_role(probe, settings["tech_titles"]):
            continue
        url = BAMBOOHR_DETAIL.format(id=urllib.parse.quote(board["id"], safe=""), job=job_id)
        try:
            job = parse_bamboohr_job(json.loads(fetch(url)), board["company"], board["id"], job_id)
        except (OSError, ValueError, http.client.HTTPException) as error:
            errors.append(f"{board['company']} jobs: {title}: {error}")
            continue
        if job:
            jobs.append(job)
    return jobs, errors


# Boards that need more than one request use a collector instead of a parser
COLLECTORS = {"bamboohr": collect_bamboohr}


def has_word(text, words):
    """True if any of `words` appears in `text` as a whole word, ignoring case."""
    return any(
        re.search(rf"(?<!\w){re.escape(word)}(?!\w)", text, re.IGNORECASE) for word in words
    )


def is_entry_level(job, exclude_titles):
    """Entry level unless the board says otherwise or the title has a seniority word."""
    level = job["level"].casefold()
    if level and level not in ENTRY_LEVELS:
        return False
    return not has_word(job["title"], exclude_titles)


def is_tech_role(job, tech_titles):
    """True if the title has one of the tech words. An empty list keeps every role."""
    return not tech_titles or has_word(job["title"], tech_titles)


def nigerian_place(job, places):
    """The first of the job's locations that is in Nigeria and names one of `places`, or None."""
    for location in job["locations"]:
        if has_word(location, ["Nigeria"]) and has_word(location, places):
            return location
    return None


def days_ago(posted, now):
    """Whole Lagos calendar days between `posted` and `now` (0 = today)."""
    return (now.astimezone(LAGOS).date() - posted.astimezone(LAGOS).date()).days


def posted_label(posted, now):
    """'posted today', 'posted yesterday' or 'posted 3 days ago', by Lagos calendar day."""
    days = days_ago(posted, now)
    if days <= 0:
        return "posted today"
    return "posted yesterday" if days == 1 else f"posted {days} days ago"


def select_jobs(jobs, settings, now):
    """Keep recent, entry-level tech jobs in the configured Nigerian places.

    "Recent" means posted at most max_age_days Lagos calendar days ago, the same count the
    "posted N days ago" label shows. One job per role (the same role posted in several
    places counts once), newest first.
    """
    chosen, seen = [], set()
    for job in sorted(jobs, key=lambda job: job["posted"], reverse=True):
        place = nigerian_place(job, settings["places"])
        too_old = days_ago(job["posted"], now) > settings["max_age_days"]
        if job["key"] in seen or place is None or too_old:
            continue
        if not is_entry_level(job, settings["exclude_titles"]):
            continue
        if not is_tech_role(job, settings["tech_titles"]):
            continue
        seen.add(job["key"])
        chosen.append({**job, "location": place})
    return chosen


def job_item(job, now):
    """A job in the shape the email uses: title, link and one meta line."""
    return {
        "title": job["title"],
        "link": job["link"],
        "meta": f"{job['company']} · {job['location']} · {posted_label(job['posted'], now)}",
    }


def collect_jobs(settings, now, fetch=fetch_url):
    """Fetch every board in settings and return (chosen jobs, errors).

    A board that fails is reported in errors and skipped, so one bad board never stops
    the email.
    """
    jobs, errors = [], []
    for board in settings["boards"]:
        try:
            if board["source"] in COLLECTORS:
                found, problems = COLLECTORS[board["source"]](board, settings, fetch)
                jobs.extend(found)
                errors.extend(problems)
                continue
            data = json.loads(fetch(board_url(board)))
            jobs.extend(PARSERS[board["source"]](data, board["company"]))
        except (OSError, ValueError, http.client.HTTPException) as error:
            errors.append(f"{board['company']} jobs: {error}")
        except (TypeError, AttributeError, KeyError) as error:
            # A response shape the parser didn't expect. Report it (it shows in the logs and
            # the email footer) rather than lose the whole email over one board.
            name = type(error).__name__
            errors.append(f"{board['company']} jobs: unexpected response ({name})")
    return select_jobs(jobs, settings, now), errors
