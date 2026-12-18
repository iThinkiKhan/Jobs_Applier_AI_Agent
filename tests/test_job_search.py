from dataclasses import replace
from pathlib import Path

import duckdb
import pytest

from aihawk.config import Filters
from aihawk.database import Job
from aihawk.job_search import _shortlist
from aihawk.library import DELTAS_APART, Library
from aihawk.search_rules import in_area, remote_limits, shuts_out
from aihawk.session import Session


def test_broad_search_skips_senior_titles_but_keeps_senior_services_it_jobs():
    titles = ['Senior Systems Administrator', 'Sr. Network Engineer', 'Systems Administrator (Senior)',
              'Systems Administrator', 'IT Support Specialist, Senior Services']
    jobs = [Job(str(i), 'Employer', title, 'Chicago', f'https://hire.example/{i}', '', '') for i, title in enumerate(titles)]

    assert _shortlist(jobs) == jobs[3:]


@pytest.mark.parametrize(('settings', 'limits'), [
    ('local_base_url: http://127.0.0.1:8080/v1\nmodel: local\n', {'threads': '2', 'memory_limit': '2GB'}),
    ('', {}),
])
def test_only_a_local_workspace_limits_every_feed_query(tmp_path: Path, settings: str, limits: dict[str, str]):
    (tmp_path / 'aihawk.yaml').write_text(settings, encoding='utf-8')
    session = Session(tmp_path)
    try:
        assert session.library.query_limits == limits
    finally:
        session.close()


def test_merging_feed_updates_uses_the_query_limits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    library = Library(tmp_path)
    library.query_limits = {'threads': '2', 'memory_limit': '2GB'}
    library.deltas.mkdir()
    connect = duckdb.connect
    with connect() as connection:
        for index in range(DELTAS_APART + 1):
            connection.execute(f"COPY (SELECT 'https://hire.example/1' AS url, {index} AS version) TO '{(library.deltas / f'delta-{index:02}.parquet').as_posix()}' (FORMAT parquet)")
    used = []
    monkeypatch.setattr(duckdb, 'connect', lambda **options: used.append(options) or connect(**options))

    library._merge_deltas()

    assert used == [{'config': library.query_limits}]
    merged, = library.delta_files()
    with connect() as connection:
        assert connection.execute(f"SELECT version FROM read_parquet('{merged.as_posix()}')").fetchall() == [(DELTAS_APART,)]


AREA = Filters(locations=('Wood Dale', 'Elgin', 'Naperville', 'Schaumburg', 'Addison', 'Crystal Lake'), regions=('Illinois', 'IL'))


@pytest.mark.parametrize('location', [
    'Schaumburg, IL', 'Naperville, Illinois, United States', 'Crystal Lake, IL, US', 'U.S. remote', 'Remote', 'Remote - United States', 'Remote (USA)',
    'U.S. remote or Boca Raton, FL', 'Remote, Nationwide, us', 'Anywhere', 'Texas, US Offsite | Remote - Illinois', 'REMOTE, US, US, 76131',
])
def test_area_keeps_nearby_towns_and_remote_jobs(location: str):
    assert in_area(location, AREA)


@pytest.mark.parametrize('location', [
    'Contra Costa County, CA', 'Rohnert Park, CA', 'Huntsville, AL', 'Elgin, TX', 'Springfield, IL', 'Remote - California', 'Remote - India', 'Canada (Remote)',
    'US, CA, Remote | US, TX, Austin', 'Hybrid remote, Dallas, TX', 'United States', '',
])
def test_area_leaves_out_other_places(location: str):
    assert not in_area(location, AREA)


def test_area_rule_needs_towns_and_region_in_the_settings():
    assert in_area('Rohnert Park, CA', Filters(locations=('Milan',)))


def test_remote_posting_is_flagged_until_it_says_where_residents_can_live():
    def limits(description: str, location: str = 'U.S. remote') -> str:
        return remote_limits(Job('1', 'Employer', 'Engineer', location, '', '', description), AREA)

    assert 'confirm it is open to Illinois' in limits('Maintain networks.')
    assert 'mentions Illinois' in limits('Our office is in Illinois.')
    assert shuts_out(Job('1', 'E', 'T', 'Remote', '', '', 'We are unable to hire in California, Illinois or Ohio.'), AREA)
    assert not shuts_out(Job('1', 'E', 'T', 'Remote', '', '', 'Our team is in Illinois. We are not hiring contractors.'), AREA)
    assert limits('Work from anywhere in the United States.') == ''
    assert limits('Maintain networks.', 'Schaumburg, IL') == ''


def test_a_session_hides_and_refuses_jobs_outside_the_area(tmp_path: Path):
    (tmp_path / 'aihawk.yaml').write_text(
        'local_base_url: http://127.0.0.1:8080/v1\nmodel: local\nfilters:\n  include: [Engineer]\n  locations: [Elgin]\n  regions: [Illinois, IL]\n', encoding='utf-8')
    session = Session(tmp_path)
    try:
        far, near = (Job(str(i), 'Employer', 'Engineer', place, f'https://hire.example/{i}', '', '') for i, place in enumerate(('Rohnert Park, CA', 'Elgin, IL')))
        assert not session.eligible(far)
        assert session.eligible(near)
        session.home = session.config.filters
        session.config = replace(session.config, filters=Filters())
        assert not session.eligible(far)
    finally:
        session.close()
