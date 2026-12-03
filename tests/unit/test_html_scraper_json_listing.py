"""Next.js boards hide their listing in ``__NEXT_DATA__``, not in anchors.

Jobzella's ``/search/jobs`` renders the job cards client-side but ships the
same ten records inside the page's Next.js JSON. The generic client saw zero
anchors and reported "no job links" on a page that was not empty. The
``listing_json_path`` option reads that list and builds detail URLs from the
job IDs; this test pins the extraction so a page with no anchors still yields
postings.

Qatar Living is the mirror case on the detail side: the visible page is
unlabelled MUI layout divs, while a schema.org ``JobPosting`` block carries
title, company, location, date and the full description. ``detail_json_ld``
reads that block.

Run with:  uv run pytest tests/unit/test_html_scraper_json_listing.py -q
"""

from __future__ import annotations

import json

from job_market_intel.scrapers.html_scraper.client import (
    HtmlScraperClient,
    _json_ld_job_posting,
)
from job_market_intel.scrapers.html_scraper.config import SiteConfig


def _site_config() -> SiteConfig:
    return SiteConfig(
        source_code="unit_test",
        source_name="Unit test board",
        country="Nowhere",
        base_url="https://example.invalid",
        listing_json_path="props.pageProps.jobs",
        listing_json_id_field="id",
        listing_json_url_template="/jobs/{id}",
    )


def _client() -> HtmlScraperClient:
    return HtmlScraperClient("unit_test", site_config=_site_config())


def _listing_html(payload: dict) -> str:
    return (
        "<html><body><div id='job-list'></div>"
        f"<script id='__NEXT_DATA__' type='application/json'>{json.dumps(payload)}</script>"
        "</body></html>"
    )


def test_json_listing_builds_detail_urls_from_ids() -> None:
    html = _listing_html(
        {
            "props": {
                "pageProps": {
                    "jobs": [
                        {"id": 12044, "position": {"name": "Architect"}},
                        {"id": 12045, "position": {"name": "Engineer"}},
                        {"id": None, "position": {"name": "No id"}},
                    ]
                }
            }
        }
    )

    jobs = _client()._json_listing_jobs(html)

    assert [job["url"] for job in jobs] == [
        "https://example.invalid/jobs/12044",
        "https://example.invalid/jobs/12045",
    ]


def test_json_listing_returns_nothing_when_the_script_is_missing() -> None:
    assert _client()._json_listing_jobs("<html><body>no data</body></html>") == []


def test_json_listing_returns_nothing_when_the_path_is_wrong() -> None:
    html = _listing_html({"props": {"pageProps": {"other": []}}})

    assert _client()._json_listing_jobs(html) == []


def test_external_json_listing_uses_hydra_member() -> None:
    client = HtmlScraperClient(
        "unit_test",
        site_config=_site_config().model_copy(
            update={
                "listing_json_path": "hydra:member",
                "listing_json_url": "https://api.example.invalid/api/jobs",
            }
        ),
    )

    jobs = client._jobs_from_payload(
        {"hydra:member": [{"id": 54482}, {"id": 54483}, {"no_id": True}]}
    )

    assert [job["url"] for job in jobs] == [
        "https://example.invalid/jobs/54482",
        "https://example.invalid/jobs/54483",
    ]


def test_json_listing_template_can_name_nested_item_fields() -> None:
    """Kalibrr's detail path carries the company code and slug, not just the id.

    The listing API returns each ad's ``id``, ``slug`` and ``company.code``;
    the dataset keeps a readable canonical URL instead of a synthetic numeric
    one, so the template may name any nested field besides ``{id}``.
    """
    client = HtmlScraperClient(
        "unit_test",
        site_config=_site_config().model_copy(
            update={
                "listing_json_url_template": "/c/{company.code}/jobs/{id}/{slug}",
            }
        ),
    )

    jobs = client._jobs_from_payload(
        {
            "props": {
                "pageProps": {
                    "jobs": [
                        {
                            "id": 269315,
                            "slug": "human-resources-intern",
                            "company": {"code": "green-cross-inc"},
                        }
                    ]
                }
            }
        }
    )

    assert jobs[0]["url"] == (
        "https://example.invalid/c/green-cross-inc/jobs/269315/human-resources-intern"
    )


def test_json_detail_renders_mapped_fields_as_html() -> None:
    client = HtmlScraperClient(
        "unit_test",
        site_config=_site_config().model_copy(
            update={
                "detail_json_map": {
                    "title": "title",
                    "company": "companyName",
                    "location": "region.fullName",
                    "description": ["mission", "profile"],
                    "posted_date": "publishedDate",
                }
            }
        ),
    )
    payload = {
        "title": "Architect <senior>",
        "companyName": "ACME",
        "region": {"fullName": "Alger, Algérie"},
        "mission": "<p>Build things</p>",
        "profile": "<p>Five years</p>",
        "publishedDate": "2026-10-22T00:00:00+01:00",
    }

    html = client._json_detail_as_html(payload, "https://example.invalid/jobs/1")

    assert "<h1>Architect &lt;senior&gt;</h1>" in html
    assert "<div id='company'>ACME</div>" in html
    assert "<div id='location'>Alger, Algérie</div>" in html
    assert "<p>Build things</p>" in html
    assert "2026-10-22T00:00:00+01:00" in html


def test_json_detail_joins_location_parts_with_a_comma() -> None:
    """Gupy splits the place into city and state fields, which are one line."""
    client = HtmlScraperClient(
        "unit_test",
        site_config=_site_config().model_copy(
            update={
                "detail_json_map": {
                    "location": ["city", "state"],
                    "description": ["body", "duties"],
                }
            }
        ),
    )
    payload = {
        "city": "Curitiba",
        "state": "Paraná",
        "body": "<p>First block</p>",
        "duties": "<p>Second block</p>",
    }

    html = client._json_detail_as_html(payload, "https://example.invalid/jobs/1")

    assert "<div id='location'>Curitiba, Paraná</div>" in html
    # A multi-part description keeps its block separator instead of commas.
    assert "<p>First block</p>\n<p>Second block</p>" in html


def test_json_detail_template_joins_pay_parts_into_one_line() -> None:
    """MSD publishes pay as a rate type plus a bare number (2026-10-28).

    ``minimumPay`` alone renders "30.0" and ``payType`` alone drops the number,
    so a ``{path}`` template is the only way to get the ad's own wording.
    """
    client = HtmlScraperClient(
        "unit_test",
        site_config=_site_config().model_copy(
            update={
                "detail_json_map": {
                    "title": "results.vacancyDetails.vacancyTitle",
                    "salary": (
                        "{results.vacancyDetails.payType} {results.vacancyDetails.minimumPay}"
                    ),
                }
            }
        ),
    )
    payload = {
        "results": {
            "vacancyDetails": {
                "vacancyTitle": "Cleaner/Janitor",
                "payType": "Hourly rate",
                "minimumPay": 29.68,
            }
        }
    }

    html = client._json_detail_as_html(payload, "https://example.invalid/jobs/1")

    assert "<div id='salary'>Hourly rate 29.68</div>" in html


def test_json_detail_template_renders_a_whole_number_without_the_decimal() -> None:
    """JSON has no integers, so 25 arrives as 25.0 and the ad says 25."""
    client = HtmlScraperClient(
        "unit_test",
        site_config=_site_config().model_copy(
            update={
                "detail_json_map": {
                    "salary": "{payType} {minimumPay}",
                }
            }
        ),
    )
    payload = {"payType": "Hourly rate", "minimumPay": 25.0}

    html = client._json_detail_as_html(payload, "https://example.invalid/jobs/1")

    assert "<div id='salary'>Hourly rate 25</div>" in html


def test_an_unmapped_json_field_does_not_render_the_whole_payload() -> None:
    """A field a board does not publish is written as "" in the map.

    A blank path walks the payload with no keys and returns all of it, which
    put MSD's entire API response into the company div and the parser stored it
    as the employer name (2026-10-28).
    """
    client = HtmlScraperClient(
        "unit_test",
        site_config=_site_config().model_copy(
            update={"detail_json_map": {"title": "title", "company": ""}}
        ),
    )
    payload = {"title": "Cleaner/Janitor", "results": {"vacancyDetails": {"pay": 29.68}}}

    html = client._json_detail_as_html(payload, "https://example.invalid/jobs/1")

    assert "<div id='company'></div>" in html
    assert "vacancyDetails" not in html


def _ld_html(*blocks: object) -> str:
    scripts = "".join(
        f"<script type='application/ld+json'>{json.dumps(block)}</script>" for block in blocks
    )
    return f"<html><head>{scripts}</head><body><h1>Job</h1></body></html>"


def test_json_ld_reads_job_posting_beside_breadcrumbs() -> None:
    html = _ld_html(
        {"@type": "BreadcrumbList", "itemListElement": []},
        {
            "@type": "JobPosting",
            "title": "Architect",
            "hiringOrganization": {"name": "ACME"},
            "jobLocation": {"address": {"addressLocality": "Doha"}},
            "datePosted": "2026-10-20T06:02:00.727Z",
        },
    )

    payload = _json_ld_job_posting(html)

    assert payload is not None
    assert payload["title"] == "Architect"


def test_json_ld_reads_job_posting_from_a_graph_and_a_list() -> None:
    in_graph = _ld_html({"@graph": [{"@type": "JobPosting", "title": "In graph"}]})
    in_list = _ld_html([{"@type": "WebSite"}, {"@type": "JobPosting", "title": "In list"}])

    assert _json_ld_job_posting(in_graph)["title"] == "In graph"
    assert _json_ld_job_posting(in_list)["title"] == "In list"


def test_json_ld_returns_none_without_a_job_posting() -> None:
    assert _json_ld_job_posting("<html><body>no scripts</body></html>") is None
    assert _json_ld_job_posting(_ld_html({"@type": "BreadcrumbList"})) is None


def test_offset_pagination_uses_page_size() -> None:
    client = HtmlScraperClient(
        "unit_test",
        site_config=_site_config().model_copy(
            update={
                "listing_json_url": "https://api.example.invalid/jobs?limit=20",
                "listing_pagination": "&offset={offset}",
                "listing_page_size": 20,
            }
        ),
    )

    assert client.listing_data_url(1) == "https://api.example.invalid/jobs?limit=20"
    assert client.listing_data_url(3) == "https://api.example.invalid/jobs?limit=20&offset=40"


def test_json_cursor_pagination_appends_the_remembered_token() -> None:
    """A JSON feed can page by an opaque token, not a number.

    Workable's aggregate search answers page 2 to the same URL plus the
    ``nextPageToken`` the previous response carried, so the client must keep
    that token and append it as ``&pageToken=<token>`` (URL-encoded).
    """
    client = HtmlScraperClient(
        "unit_test",
        site_config=_site_config().model_copy(
            update={
                "listing_json_url": "https://api.example.invalid/jobs?query=",
                "listing_pagination": "&pageToken={cursor}",
                "listing_json_cursor_path": "nextPageToken",
            }
        ),
    )

    assert client.listing_data_url(1) == "https://api.example.invalid/jobs?query="
    # No token remembered yet: later pages fall back to the bare URL.
    assert client.listing_data_url(2) == "https://api.example.invalid/jobs?query="

    client._remember_listing_cursor({"nextPageToken": "abc+/="})

    assert client.listing_data_url(2) == (
        "https://api.example.invalid/jobs?query=&pageToken=abc%2B%2F%3D"
    )


def test_html_offset_pagination_uses_page_size() -> None:
    """Some boards put the item offset in the *path*, not a query string.

    HelloWorld.rs walks its listing as ``/oglasi-za-posao/stranica/<n>`` where
    ``<n>`` counts items (30 per page), so ``{offset}`` is substituted the same
    way it is for a JSON endpoint.
    """
    client = HtmlScraperClient(
        "unit_test",
        site_config=_site_config().model_copy(
            update={
                "listing_path": "/oglasi-za-posao/",
                "listing_pagination": "stranica/{offset}",
                "listing_page_size": 30,
            }
        ),
    )

    assert client.listing_url(1) == "https://example.invalid/oglasi-za-posao/"
    assert client.listing_url(2) == "https://example.invalid/oglasi-za-posao/stranica/30"
    assert client.listing_url(3) == "https://example.invalid/oglasi-za-posao/stranica/60"


# --- Karir: a search gateway that answers only POST ---------------------------


def _post_client(**overrides) -> HtmlScraperClient:
    config = _site_config().model_copy(
        update={
            "listing_json_url": "https://api.example.invalid/v2/search/opportunities",
            "listing_json_method": "POST",
            "listing_json_body": (
                '{"limit":{limit},"offset":{offset},"sort_order":"newest","is_opportunity":true}'
            ),
            "listing_page_size": 20,
            "listing_json_path": "data.opportunities",
            **overrides,
        }
    )
    return HtmlScraperClient("unit_test", site_config=config)


def test_post_listing_body_keeps_its_json_braces() -> None:
    """The placeholders are substituted textually; the JSON's own braces are not."""
    client = _post_client()

    body = client._listing_body(3)

    assert json.loads(body) == {
        "limit": 20,
        "offset": 40,
        "sort_order": "newest",
        "is_opportunity": True,
    }


def test_post_listing_body_renders_an_inclusive_offset_end() -> None:
    """France Travail pages by an inclusive range: ``"range": "0-149"``.

    ``{offset}`` alone cannot express the end index, so the client also
    substitutes ``{offset_end}`` = offset + page_size - 1.
    """
    client = _post_client(
        listing_json_body='{"range":"{offset}-{offset_end}","tri":1}',
        listing_page_size=150,
    )

    assert json.loads(client._listing_body(1)) == {"range": "0-149", "tri": 1}
    assert json.loads(client._listing_body(3)) == {"range": "300-449", "tri": 1}


def test_sitemap_listing_enumerates_locs(monkeypatch) -> None:
    """A client-side listing plus a server sitemap needs no browser.

    Jobartis renders its listing in JS but publishes every posting in a
    sitemap; the engine reads the sitemap's <loc> URLs instead.
    """
    client = HtmlScraperClient(
        "unit_test",
        site_config=_site_config().model_copy(
            update={
                "listing_sitemap_url": "https://example.invalid/sitemap.xml",
                "listing_sitemap_pattern": "/job/",
                "listing_sitemap_limit": 2,
            }
        ),
    )
    xml = (
        "<urlset>"
        "<url><loc>https://example.invalid/job/1</loc></url>"
        "<url><loc>https://example.invalid/job/2</loc></url>"
        "<url><loc>https://example.invalid/blog/x</loc></url>"
        "<url><loc>https://example.invalid/job/3</loc></url>"
        "</urlset>"
    )
    monkeypatch.setattr(client, "_get_bytes", lambda url: xml.encode("utf-8"))

    assert [j["url"] for j in client._sitemap_jobs(1)] == [
        "https://example.invalid/job/1",
        "https://example.invalid/job/2",
    ]
    assert [j["url"] for j in client._sitemap_jobs(2)] == ["https://example.invalid/job/3"]


def test_sitemap_index_follows_children(monkeypatch) -> None:
    client = HtmlScraperClient(
        "unit_test",
        site_config=_site_config().model_copy(
            update={
                "listing_sitemap_url": "https://example.invalid/sitemap.xml",
                "listing_sitemap_children": 1,
            }
        ),
    )
    index = "<sitemapindex><sitemap><loc>https://example.invalid/child.xml</loc></sitemap></sitemapindex>"
    child = "<urlset><url><loc>https://example.invalid/job/9</loc></url></urlset>"
    monkeypatch.setattr(
        client,
        "_get_bytes",
        lambda url: (index if url.endswith("sitemap.xml") else child).encode("utf-8"),
    )

    assert [j["url"] for j in client._sitemap_jobs(1)] == ["https://example.invalid/job/9"]


def test_post_listing_sends_the_body_and_reads_the_records(monkeypatch) -> None:
    client = _post_client()
    sent: list[tuple[str, str]] = []

    def fake_post(url: str, body: str) -> str:
        sent.append((url, body))
        return json.dumps({"data": {"opportunities": [{"id": 1401601}, {"id": 1401517}]}})

    monkeypatch.setattr(client, "_post_json", fake_post)

    _, jobs = client.fetch_listing_page(2)

    assert sent and sent[0][0].startswith("https://api.example.invalid/v2/search")
    assert json.loads(sent[0][1])["offset"] == 20
    assert [job["url"] for job in jobs] == [
        "https://example.invalid/jobs/1401601",
        "https://example.invalid/jobs/1401517",
    ]


def test_embedded_detail_json_can_be_the_text_of_a_script() -> None:
    """Next.js ships the payload as the script's text, not as an attribute."""
    client = HtmlScraperClient(
        "unit_test",
        site_config=_site_config().model_copy(
            update={
                "detail_json_selector": "script#__NEXT_DATA__",
                "detail_json_attr": "text",
                "detail_json_path": "props.pageProps.responseData",
            }
        ),
    )
    html = (
        "<html><body><script id='__NEXT_DATA__' type='application/json'>"
        '{"props":{"pageProps":{"responseData":{"id":1401601,"job_position":"Admin Staff"}}}}'
        "</script></body></html>"
    )

    payload = client._embedded_detail_json(html)

    assert payload["job_position"] == "Admin Staff"


def test_mapped_json_html_carries_the_employment_type() -> None:
    client = HtmlScraperClient(
        "unit_test",
        site_config=_site_config().model_copy(
            update={"detail_json_map": {"employment_type": "job_type"}}
        ),
    )

    html = client._json_detail_as_html({"job_type": "Purna Waktu"}, "https://example.invalid/1")

    assert "<div id='employment_type'>Purna Waktu</div>" in html


def test_json_detail_company_constant_fills_an_unmapped_employer() -> None:
    """A per-company ATS payload (Lever/Ashby) never echoes its own name.

    The endpoint is parameterised by the employer slug, so the config carries a
    constant that fills the company div when the map produced none.
    """
    client = HtmlScraperClient(
        "unit_test",
        site_config=_site_config().model_copy(
            update={
                "detail_json_map": {"title": "text"},
                "detail_company_constant": "Spotify",
            }
        ),
    )

    html = client._json_detail_as_html({"text": "Backend Engineer"}, "https://example.invalid/1")

    assert "<div id='company'>Spotify</div>" in html


def test_mapped_company_wins_over_the_constant() -> None:
    client = HtmlScraperClient(
        "unit_test",
        site_config=_site_config().model_copy(
            update={
                "detail_json_map": {"company": "org.name"},
                "detail_company_constant": "Constant",
            }
        ),
    )

    html = client._json_detail_as_html({"org": {"name": "Real Co"}}, "https://example.invalid/1")

    assert "<div id='company'>Real Co</div>" in html


def test_json_detail_can_publish_the_postings_canonical_url(monkeypatch) -> None:
    """Some listing APIs know only a numeric id, not the page's own address.

    ZonaJobs (Navent) builds every posted link as ``/empleos/<slug>-<id>.html``,
    but its search API returns bare ids, so the discovery URL would be a guess.
    ``detail_json_url_path`` reads the address the detail payload publishes, and
    the record's id then comes from that canonical link (2026-10-28).
    """
    client = HtmlScraperClient(
        "unit_test",
        site_config=_site_config().model_copy(
            update={
                "detail_json_url": "https://example.invalid/api/ads/{id}",
                "detail_json_url_path": "aviso.seoFriendlyUrl",
                "detail_json_map": {"title": "aviso.titulo"},
                "listing_json_url_template": "/empleos/{id}.html",
                "id_url_regex": r"-(\d+)\.html$",
                "inter_request_delay_seconds": 0,
            }
        ),
    )

    def fake_discovery(budget: int) -> tuple[list[dict], dict[str, str]]:
        return [
            {
                "url": "https://example.invalid/empleos/2192601.html",
                "title": "",
                "id": 2192601,
            }
        ], {}

    monkeypatch.setattr(client, "discover_detail_paths", fake_discovery)
    monkeypatch.setattr(
        client,
        "_detail_json_payload",
        lambda job_id: {
            "aviso": {
                "titulo": "Cajero Repositor",
                "seoFriendlyUrl": "/empleos/cajero-repositor-s.a-2192601.html",
            }
        },
    )

    records, failures = client.fetch_raw_jobs(max_jobs=1)

    assert failures == {}
    assert records[0]["url"] == (
        "https://example.invalid/empleos/cajero-repositor-s.a-2192601.html"
    )
    assert records[0]["job_id"] == "2192601"
    assert "Cajero Repositor" in records[0]["html"]


def test_json_detail_template_renders_nothing_when_every_part_is_missing() -> None:
    """An ad that hides its pay must not turn the template's punctuation into data."""
    client = HtmlScraperClient(
        "unit_test",
        site_config=_site_config().model_copy(
            update={
                "detail_json_map": {
                    "salary": ("ARS {pay.min} - {pay.max} {pay.period} ({pay.kind})"),
                }
            }
        ),
    )

    html = client._json_detail_as_html({"title": "Cajero"}, "https://example.invalid/1")

    assert "<div id='salary'></div>" in html
