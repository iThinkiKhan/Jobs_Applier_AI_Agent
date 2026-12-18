import asyncio
from decimal import Decimal
from pathlib import Path

import pytest

from aihawk import session as session_module
from aihawk.database import Job
from aihawk.pay import posting_pay
from aihawk.session import Session


@pytest.mark.parametrize(
    ("text", "low", "excluded"),
    [
        ('The anticipated pay range for this position is: $65,000 per year.', 65000, True),
        ('<li>Salary</li><li>$70,000.00 – $92,000</li>', 70000, False),
        ('Base pay: $65–85k per year', 65000, True),
        ('Compensation: $72000 to $80000.', 72000, False),
        ('$35–45 an hour. Work 37.5 hours per week.', 68250, True),
        ('Hourly rate: $34.00–$40.00', 70720, False),
        ('Part-time. Pay is $40/hour.', None, False),
        ('Salary up to $69,000 per year.', None, True),
        ('Salary up to $90,000 per year.', None, False),
        ('We offer a $5,000 sign-on bonus and a competitive salary.', None, False),
        ('Pay: $82,000 per year. Sign-on bonus: $5,000.', 82000, False),
        ('At least 3 years of experience. Address 78000 Main Street.', None, False),
    ],
)
def test_pay_rule(text: str, low: int | None, excluded: bool) -> None:
    pay = posting_pay(text)
    assert pay.low == (Decimal(low) if low is not None else None)
    assert pay.below(70000) == excluded


def test_search_checks_pay_before_scoring_and_hides_previous_below_floor_scores(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "aihawk.yaml").write_text(
        "local_base_url: http://127.0.0.1:8080/v1\nmodel: local\nminimum_annual_pay: 70000\n", encoding="utf-8",
    )
    jobs = [Job(name, "Employer", name, "Wood Dale, IL", f"https://example.com/{name}", f"https://example.com/{name}", "")
            for name in ("low", "range", "unknown")]
    descriptions = {
        jobs[0].url: "The anticipated pay range for this position is $65,000 per year.",
        jobs[1].url: "Salary: $70,000 to $82,000 per year.",
        jobs[2].url: "Salary is competitive and depends on experience.",
    }
    session = Session(tmp_path)
    session.config.cv.write_text("Synthetic resume", encoding="utf-8")
    session.store.add(jobs[0])
    session.store.set_score(jobs[0].id, 5.0)
    monkeypatch.setattr(session_module, "search", lambda *_: jobs)
    monkeypatch.setattr(session.library, "descriptions", lambda urls: [descriptions[url] for url in urls])

    async def score_jobs(_client, _model, _cv, selected, _asked, **_options):
        assert [job.id for job in selected] == ["range", "unknown"]
        return [0.75, 0.5]

    monkeypatch.setattr(session_module, "local_fits", score_jobs)

    async def run() -> None:
        try:
            assert await session.find() == 2
            assert await session.read(lambda _: None) == 2
            assert [item.job.id for item in session.ranked()] == ["range", "unknown"]
            assert posting_pay(session.ranked()[1].job.description).low is None
            assert not session.pending()
            await session.client.close()
        finally:
            session.close()

    asyncio.run(run())
