"""Shopify official public posting loader (its generic Ashby board is unavailable)."""
from datetime import datetime, timezone
import logging
import re
import xml.etree.ElementTree as ET

from ingestion.base import BaseATSClient, FetchResult, RawJobPosting
from ingestion.clients.careers_html import needs_detail, shopify_loader, shopify_role_browser, source_date
from ingestion.http_client import IngestionFetchError

logger = logging.getLogger(__name__)

ROOT = "https://www.shopify.com/careers"
UUID = re.compile(r"^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$")


def _enrichment_by_id(xml):
    if not xml:
        return {}
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as err:
        logger.warning("Ignoring malformed Shopify enrichment feed: %s", err)
        return {}
    if root.tag != "source":
        logger.warning("Ignoring unexpected Shopify enrichment root %r", root.tag)
        return {}
    return {(node.findtext("partnerJobId") or "").strip(): node for node in root.findall("job")}


def parse_partner_feed(company_name, roles, xml):
    """Only the board determines listing membership. The partner feed supplies optional details."""
    if not isinstance(roles, list):
        raise IngestionFetchError("Shopify careers board is missing the roles array")
    enrichment = _enrichment_by_id(xml)
    jobs, seen = [], set()
    errors = 0
    missing = []
    for role in roles:
        key = role.get("id") if isinstance(role, dict) else None
        if not isinstance(key, str) or not UUID.fullmatch(key) or key in seen:
            errors += 1
            continue
        seen.add(key)
        href, title = role.get("href"), role.get("title")
        locations = role.get("locations")
        if locations is None:
            locations = []
        primary = role.get("location") or ""
        if (not isinstance(href, str) or not re.fullmatch(r"/careers/[A-Za-z0-9-]*_" + key, href)
                or not isinstance(title, str) or not title.strip()
                or not isinstance(primary, str) or not isinstance(locations, list)):
            errors += 1
            continue
        url = "https://www.shopify.com" + href
        labels = dict.fromkeys(x.strip() for x in [primary, *locations] if isinstance(x, str) and x.strip())
        raw_locations = [{"location": label} for label in labels]
        if re.match(r"^US .+ Internships\b", title):
            raw_locations.insert(0, {"location": "United States", "country": "United States"})

        node = enrichment.get(key)
        description = date_text = ""
        if node is not None:
            description = (node.findtext("description") or "").strip()
            date_text = (node.findtext("listDate") or "").strip()
        try:
            date = datetime.strptime(date_text, "%m/%d/%Y").replace(tzinfo=timezone.utc)
        except ValueError:
            date = None
        if not description or date is None:
            missing.append(key)
        if not description and isinstance(role.get("description"), str):
            description = role["description"]
        jobs.append(RawJobPosting("shopify", key, company_name, title, primary, url, date,
                                  description, company_apply_url=url,
                                  raw_locations=raw_locations))
    if missing:
        logger.warning("Shopify missing enrichment for %d board role(s), including %s", len(missing), missing[0])
    return FetchResult(jobs, errors, errors == 0, len(roles))


class ShopifyClient(BaseATSClient):
    def fetch_jobs(self, company_name, identifier):
        if identifier != "shopify":
            raise ValueError("Invalid Shopify identifier")
        html = self.http_client.get(ROOT).text
        # Current page: island hydration data. Older React Router pages remain supported as a fallback.
        loader = shopify_role_browser(html)
        if loader is None:
            loader = shopify_loader(html, "($locale)/careers")
        if "roles" in loader:
            try:
                xml = self.http_client.get(ROOT + "/feed.xml").text
            except IngestionFetchError as err:
                logger.warning("Shopify enrichment feed unavailable: %s", err)
                xml = None
            return parse_partner_feed(company_name, loader["roles"], xml)
        rows = loader.get("jobPostingsWithJobs")
        locations = loader.get("atsLocations")
        if not isinstance(rows, list) or not isinstance(locations, list):
            raise IngestionFetchError("Shopify public posting list missing")
        location_index = {x["id"]: x for x in locations if isinstance(x, dict) and x.get("id")}
        jobs, seen = [], set()
        errors = 0
        for entry in rows:
            row = entry.get("jobPosting") if isinstance(entry, dict) else None
            if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not UUID.fullmatch(row["id"]) or not row.get("title"):
                errors += 1
                continue
            if row["id"] in seen:
                errors += 1
                continue
            seen.add(row["id"])
            if row.get("status") != "Published" or row.get("isListed") is not True:
                continue
            url = ROOT + "/_" + row["id"]
            loc_ids = row.get("locationIds") or {}
            ids = [loc_ids.get("primaryLocationId")] + (loc_ids.get("secondaryLocationIds") or [])
            raw_locations = []
            for loc_id in ids:
                loc = location_index.get(loc_id, {})
                label = loc.get("externalName") or loc.get("name")
                country = loc.get("address", {}).get("postalAddress", {}).get("addressCountry", "")
                if label:
                    raw_locations.append({"location": label, "country": country})
            # Shopify explicitly distinguishes US internships in the posting title.
            # "Americas" / "Global" alone never establishes eligibility in Canada or the US.
            if re.match(r"^US .+ Internships\b", row["title"]):
                raw_locations.insert(0, {"location": "United States", "country": "United States"})
            job = RawJobPosting("shopify", row["id"], company_name, row["title"],
                                row.get("locationExternalName") or row.get("locationName") or "", url,
                                source_date(row.get("publishedDate")), "", raw_workplace_type=row.get("workplaceType"),
                                raw_job_type=row.get("employmentType"), company_apply_url=url, raw_locations=raw_locations)
            if needs_detail(job.title):
                try:
                    detail = shopify_loader(self.http_client.get(url).text, "($locale)/careers/$posting")
                    posting = detail.get("jobPosting", {})
                    if posting.get("id") != row["id"] or not posting.get("descriptionHtml"):
                        raise IngestionFetchError("Shopify exact posting description missing")
                    job.raw_description = posting["descriptionHtml"]
                    deadline = row.get("applicationDeadline")
                    if deadline:
                        # Preserve the explicit employer deadline; do not treat it as a posting date.
                        from html import escape
                        job.raw_description += "<p>Application Deadline: " + escape(str(deadline)) + "</p>"
                    if row.get("shouldDisplayCompensationOnJobBoard") and row.get("compensationTierSummary"):
                        summary = row["compensationTierSummary"]
                        job.compensation = {"compensationTierSummary": summary}
                        from html import escape
                        if isinstance(summary, str) and summary not in job.raw_description:
                            job.raw_description += "<p>" + escape(summary) + "</p>"
                except IngestionFetchError:
                    errors += 1
                    continue
            jobs.append(job)
        return FetchResult(jobs, errors, errors == 0, len(rows))
