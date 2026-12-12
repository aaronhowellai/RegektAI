"""Unit tests for zero-Chrome self-hosted FAANG+ career portal parsers."""

from __future__ import annotations

import json

from regektai.self_hosted import (
    parse_amazon_jobs_payload,
    parse_apple_jobs_html,
    parse_google_careers_html,
    parse_netflix_jobs_payload,
)


def test_parse_google_careers_html_extracts_deepmind_and_google() -> None:
    ds1_data = [
        [
            [
                "97546513718092486",
                "Research Software Engineer, DeepMind",
                "https://signin.example",
                [None, "<ul><li>Build Python evaluation pipelines.</li></ul>"],
                [None, "<p>Minimum qualifications: Python, distributed systems.</p>"],
                "proj",
                None,
                "DeepMind",
                "en-US",
                [["London, UK", ["1 St Giles"], "London", "WC2H 8JR", "England", "GB"]],
                [None, "<p>Work on frontier AI systems in London.</p>"],
            ]
        ]
    ]
    fake_html = f"<script>AF_initDataCallback({{key: 'ds:1', hash: '2', data:{json.dumps(ds1_data)}, sideChannel: {{}}}});</script>"
    jobs = parse_google_careers_html(fake_html)
    assert len(jobs) == 1
    assert jobs[0].company == "Google (DeepMind)"
    assert jobs[0].location == "London, UK"
    assert jobs[0].url == "https://www.google.com/about/careers/applications/jobs/results/97546513718092486"
    assert jobs[0].ats_source == "google_careers"
    assert "Python evaluation pipelines" in jobs[0].jd_text


def test_parse_amazon_jobs_payload() -> None:
    payload = {
        "jobs": [
            {
                "title": "Software Development Engineer",
                "normalized_location": "London, England, GBR",
                "job_path": "/en/jobs/12345/software-development-engineer",
                "description_short": "Build AWS Python services.",
                "basic_qualifications": "Python, TypeScript, REST APIs.",
            }
        ]
    }
    jobs = parse_amazon_jobs_payload(payload)
    assert len(jobs) == 1
    assert jobs[0].company == "Amazon"
    assert jobs[0].url == "https://www.amazon.jobs/en/jobs/12345/software-development-engineer"
    assert jobs[0].ats_source == "amazon_jobs"


def test_parse_apple_jobs_html() -> None:
    hydration = {
        "loaderData": {
            "search": {
                "searchResults": [
                    {
                        "positionId": "200698707",
                        "postingTitle": "Software Engineer, Siri AI",
                        "transformedPostingTitle": "software-engineer-siri-ai",
                        "locations": [{"name": "London", "countryName": "United Kingdom"}],
                        "team": {"teamName": "Software and Services"},
                        "jobSummary": "Build Python and ML tooling in London.",
                    }
                ]
            }
        }
    }
    encoded = json.dumps(json.dumps(hydration))
    fake_html = f"<script>window.__staticRouterHydrationData = JSON.parse({encoded});</script>"
    jobs = parse_apple_jobs_html(fake_html)
    assert len(jobs) == 1
    assert jobs[0].company == "Apple"
    assert jobs[0].location == "London, United Kingdom"
    assert jobs[0].url == "https://jobs.apple.com/en-gb/details/200698707/software-engineer-siri-ai"
    assert jobs[0].ats_source == "apple_jobs"


def test_parse_netflix_jobs_payload() -> None:
    payload = {
        "positions": [
            {
                "id": "790319849288",
                "name": "Software Engineer, Studio AI",
                "locations": ["London, United Kingdom"],
                "canonicalPositionUrl": "https://explore.jobs.netflix.net/careers/job/790319849288",
                "department": "Engineering",
                "job_description": "<p>Build Python & TypeScript tools.</p>",
            }
        ]
    }
    jobs = parse_netflix_jobs_payload(payload)
    assert len(jobs) == 1
    assert jobs[0].company == "Netflix"
    assert jobs[0].ats_source == "netflix_jobs"
    assert "Python" in jobs[0].jd_text
