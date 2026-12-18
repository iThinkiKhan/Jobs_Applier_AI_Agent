import asyncio
from datetime import date
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from aihawk import session as session_module
from aihawk.config import Filters
from aihawk.database import Job, posting_keys
from aihawk.municipal import GOV, IML, Board, Discovery, Vacancy, discover, frontline_postings
from aihawk.pay import posting_pay
from aihawk.report import Result, compare, consolidate
from aihawk.search_rules import explicitly_short_term, load_applied
from aihawk.session import Session


def test_consolidates_three_resumes_and_enforces_salary_and_persistent_exclusions(tmp_path: Path) -> None:
    path = tmp_path / "applied-jobs.yaml"
    path.write_text("employers: [Example Bank & Trust, Village of Exampleton]\njobs: [https://example.com/old]\n", encoding="utf-8")
    apply = load_applied(path)
    gov = "https://www.governmentjobs.com/careers/dupageco/jobs/123/admin"
    alternate = "https://www.governmentjobs.com/jobs/123-0/admin"
    employer = "County of DuPage"
    known = Job(gov, employer, "Systems Administrator", "Wheaton, IL", gov, gov, "Salary: $75,000 to $90,000 yearly")

    def item(label, url, score, *, company=employer, title="Systems Administrator", pay=None, description=""):
        return Result(label, title, company, "Wheaton, IL", url, score, pay, description)

    rows = [
        item("Municipal.pdf", gov, 3), item("Security.pdf", alternate, 2), item("Systems.pdf", alternate, 4),
        item("Municipal.pdf", "https://example.org/unknown", 3, title="Security Analyst"),
        item("Municipal.pdf", "https://example.com/low-fit", 2),
        item("Municipal.pdf", "https://example.com/low-pay", 5, pay=Decimal(65000)),
        item("Municipal.pdf", "https://example.com/bank", 5, company="Example Bank and Trust Co."),
        item("Municipal.pdf", "https://example.com/village", 5, company="Village of Exampleton"),
        item("Municipal.pdf", "https://example.com/old?utm_source=test", 5),
        item("Municipal.pdf", "https://example.com/job", 5, description="<p>Employment type: temporary full-time</p>"),
    ]
    result = consolidate(rows, apply, 70000, Discovery((Vacancy(known, "GovernmentJobs", True),)))
    assert [(row.result.resume, row.result.score, row.annual_base, row.status) for row in result] == [
        ("Systems.pdf", 4, Decimal(75000), "Employer-verified vacancy"), ("Municipal.pdf", 3, None, "Unverified lead"),
    ]


def test_employment_type_treats_experience_with_interns_as_regular_work() -> None:
    assert not explicitly_short_term("Internal IT Engineer", "Experience mentoring interns is preferred. This is a permanent job.")
    assert explicitly_short_term("Systems Administrator (six-month fixed-term)", "")
    assert explicitly_short_term("Systems Administrator", "This role is a 6-month contract.")
    assert not explicitly_short_term("Systems Administrator", "Job type: Full-time. This is not a temporary role.")


def test_frontline_requires_current_apply_control_and_keeps_tenant_id() -> None:
    raw = r"""document.write('<ul class="postingsList" id="p123_"><table><tr><td id="wrapword">Systems Administrator</td></tr></table>
    <input class="ApplyButton" onclick="applyFor(\'123\',\'tech\')"/> Closing Date: Until Filled Base salary: $74,000 per year</ul>');
    document.write('<ul class="postingsList" id="p124_"><table><tr><td id="wrapword">Network Administrator</td></tr></table>
    <input class="ApplyButton" onclick="applyFor(\'124\',\'tech\')"/> Closing Date: 01/01/2025</ul>');
    document.write('<ul class="postingsList" id="p125_"><table><tr><td id="wrapword">IT Manager</td></tr></table></ul>');"""
    board = Board("frontline", "https://www.applitrack.com/u46/onlineapp/jobpostings/Output.asp", "School District U-46", "Elgin, IL")
    rows = frontline_postings(raw, board, date(2026, 12, 16), date(2026, 11, 16))
    assert len(rows) == 1 and rows[0].verified
    assert posting_pay(rows[0].job.description).low == 74000
    assert posting_keys([rows[0].job.url, "https://phl.applitrack.com/u46/OnlineApp/Default.aspx?AppliTrackJobId=456"]) == ["applitrack:u46:123", "applitrack:u46:456"]


def test_plain_http_governmentjobs_checks_exact_active_detail_and_iml_remains_a_lead() -> None:
    govt = "https://www.governmentjobs.com/jobs?keyword=technology"
    iml = "https://www.iml.org/cms/classifieds.cfm?job=all"
    list_page = '<li data-job-id="44-0" data-job-title="Systems Administrator" data-job-location="Elgin, IL"><a href="/jobs/44-0/admin">Systems Administrator</a></li>'
    detail = """<script type="application/ld+json">{"@type":"JobPosting","title":"Systems Administrator","datePosted":"2026-12-10",
    "validThrough":"2099-01-12","directApply":true,"hiringOrganization":{"name":"City of Elgin"},
    "baseSalary":{"currency":"USD","value":{"minValue":75000,"maxValue":92000,"unitText":"YEAR"}},"description":"Support city networks."}</script>"""
    tile = '''<button class="classifieds-listing-tile"><div class="classifieds-listing-tile-title"><b>IT Manager</b><i>Wheaton, IL</i></div>
    <input onclick="location.href='/cms/classifieds.cfm?job=listing&amp;key=88&amp;all';"><div class="classifieds-listing-tile-body">The City of Wheaton seeks an IT Manager.</div></button>'''
    pages = {govt: list_page, iml: tile, "https://www.governmentjobs.com/jobs/44-0/admin": detail,
             "https://www.iml.org/cms/classifieds.cfm?job=listing&key=88&all": '<main><article><h1 class="page-title-system">IT Manager</h1><p>Salary $90,000/year.</p></article></main>'}
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, text=pages[str(request.url)]))) as client:
        filters = Filters(include=("Systems Administrator", "IT Manager"), locations=("Elgin", "Wheaton"), regions=("IL",))
        found = discover((Board(GOV, govt), Board(IML, iml)), filters, date(2026, 11, 16), client=client)
    assert [(row.job.company, row.verified) for row in found.vacancies] == [("City of Elgin", True), ("City of Wheaton", False)]
    assert posting_pay(found.vacancies[0].job.description).low == 75000
    assert posting_pay(found.vacancies[1].job.description).low == 90000


def test_comparison_reuses_one_discovery_and_writes_the_best_resume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "aihawk.yaml").write_text(
        "local_base_url: http://127.0.0.1:8080/v1\nmodel: local\nminimum_annual_pay: 70000\nfilters:\n  include: [Systems Administrator]\n",
        encoding="utf-8",
    )
    source = "https://www.governmentjobs.com/careers/example/jobs/123/admin"
    job = Job(source, "City of Example", "Systems Administrator", "Elgin, IL", source, source, "Salary: $75,000 per year")
    resumes = tuple(tmp_path / f"resume{index}.txt" for index in range(3))
    for index, resume in enumerate(resumes):
        resume.write_text(f"Resume {index}", encoding="utf-8")
    syncs = []

    async def sync(self, *_):
        syncs.append(self.library.folder)
        self.use_discovery(Discovery((Vacancy(job, "GovernmentJobs", True),), ("Test source refreshed",)))

    async def load(self, resume):
        self.config.cv.write_text(resume.read_text(encoding="utf-8"), encoding="utf-8")

    async def fits(_client, _model, cv, jobs, _asked, **_options):
        assert [item.url for item in jobs] == [source]
        return [1.0 if cv == "Resume 2" else 0.5]

    monkeypatch.setattr(Session, "sync", sync)
    monkeypatch.setattr(Session, "load_resume", load)
    monkeypatch.setattr(session_module, "local_fits", fits)
    report = tmp_path / "combined.md"
    assert asyncio.run(compare(tmp_path, resumes, report, lambda _: None)) == 1
    assert len(syncs) == 1
    output = report.read_text(encoding="utf-8")
    assert output.count("| Systems Administrator |") == 1
    assert "| 5/5 |" in output and "| resume2.txt | $75,000.00 | Employer-verified vacancy |" in output
