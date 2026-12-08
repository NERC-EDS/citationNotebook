"""Offline tests for citations_fun.getCrossrefCitations: Crossref's data citations, as a fourth source."""
from collections import Counter

import pandas as pd
import pytest

from citations_fun import getCrossrefCitations as cr


class FakeResponse:
    """Just enough of a requests response."""

    def __init__(self, payload, status=200):
        self.payload, self.status_code = payload, status

    def json(self):
        """The payload."""
        return self.payload

    def raise_for_status(self):
        """Raise for an error status, as requests does."""
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def item(subject, obj, relation="references"):
    """One data citation, stated with the article as subject."""
    return {"subject": {"id": subject, "type": "journal-article"}, "object": {"id": obj}, "relation": relation}


class FakeSession:
    """Answers the data-citations endpoint: two pages for one dataset, a 404 for another."""

    def __init__(self):
        self.calls = []

    def get(self, url, params=None, timeout=None):
        """Page 1, then page 2 from its cursor; 404 for an unknown dataset."""
        self.calls.append((url, dict(params or {})))
        if params and params.get("object-id") == "10.5285/unknown":
            return FakeResponse({}, status=404)
        if params and params.get("cursor") == "page2":
            return FakeResponse({"message": {"total-results": 4, "items": [
                item("https://doi.org/10.1/C", "10.5285/a", "is_supplemented_by"),
                item("10.1/d", "10.5285/a", "wibble")]}})
        return FakeResponse({"message": {"total-results": 4, "next-page": "page2", "items": [
            item("10.1/A", "https://doi.org/10.5285/A"),
            item("10.5285/a", "10.1/b", "cites")]}})   # stated the other way round


class NoWait:
    """A rate limiter that doesn't wait."""

    def wait(self):
        """Return at once."""


@pytest.mark.parametrize("raw, relation", [
    ("references", "is-referenced-by"), ("cites", "is-cited-by"), ("is_part_of", "is-supplement-to"),
    ("is-supplemented-by", "is-supplement-to"), ("IsReferencedBy", "references"), ("wibble", None), (None, None),
])
def test_map_relation(raw, relation):
    """Crossref's relations, stated with the article as subject, turned round to the dataset's side."""
    assert cr.map_relation(raw) == relation


def test_fetch_links_follows_the_cursor_and_turns_links_round():
    """Every page is read; the other work is whichever side isn't the dataset; unknown relations are counted."""
    session, unknown = FakeSession(), Counter()
    rows = cr.fetch_links(session, "10.5285/a", NoWait(), contact="me@example.org", unknown=unknown)
    assert rows == [
        ["https://doi.org/10.1/a", "crossref-datacitations", "is-referenced-by", "10.5285/a"],
        ["https://doi.org/10.1/b", "crossref-datacitations", "is-cited-by", "10.5285/a"],
        ["https://doi.org/10.1/c", "crossref-datacitations", "is-supplement-to", "10.5285/a"],
    ]
    assert unknown == {"wibble": 1}
    assert session.calls[0][1] == {"object-id": "10.5285/a", "mailto": "me@example.org"}
    assert session.calls[1][1]["cursor"] == "page2"


def test_a_dataset_crossref_doesnt_know_has_no_links():
    """A 404 means no data citations, not a failure."""
    assert cr.fetch_links(FakeSession(), "10.5285/unknown", NoWait()) == []


def test_datasets_that_fail_are_tried_again_before_the_error_rate_is_checked(monkeypatch):
    """Datasets throttled on the first pass get a second, slower try, so a burst of 429s doesn't refuse the stage."""
    monkeypatch.delenv("CITATIONS_MAILTO", raising=False)
    tries = Counter()

    def flaky(session, doi, limiter, contact=None, unknown=None):
        """Fail the first time for 3 datasets of 100 (3%, over the 2% limit), then answer."""
        tries[doi] += 1
        if doi.endswith(("-1", "-2", "-3")) and tries[doi] == 1:
            raise RuntimeError("429 Client Error: Too Many Requests")
        return [[f"https://doi.org/10.1/{doi[-2:]}", cr.SOURCE_ID, "is-referenced-by", doi]]

    options = []
    real_map = cr.map_parallel

    def spy(*args, **kwargs):
        """Record the session options each pass asks for."""
        options.append((kwargs.get("workers"), kwargs.get("session_options")))
        return real_map(*args, **kwargs)

    monkeypatch.setattr(cr, "fetch_links", flaky)
    monkeypatch.setattr(cr, "map_parallel", spy)
    inventory = pd.DataFrame({"data_doi": [f"10.5285/d-{i}" for i in range(100)]})
    links = cr.getCrossrefCitations(inventory)
    assert len(links) == 100                                    # every dataset answered in the end
    assert sorted(d for d, n in tries.items() if n == 2) == ["10.5285/d-1", "10.5285/d-2", "10.5285/d-3"]
    assert options == [(1, cr.PATIENT_RETRIES), (1, cr.PATIENT_RETRIES)]   # first pass, then the second try


def test_map_parallel_passes_session_options_to_each_session(monkeypatch):
    """A stage can ask for a more patient retry policy for its threads' sessions."""
    from citations_fun import apiHelpers
    made = []
    monkeypatch.setattr(apiHelpers, "make_session", lambda **kw: made.append(kw) or object())
    apiHelpers.map_parallel(lambda session, item: item, [1, 2], workers=1, session_options={"total": 6})
    assert made == [{"total": 6}]


def test_results_have_every_source_stages_columns(tmp_path, monkeypatch):
    """The stage writes the columns every source writes, with the dataset's and the work's details."""
    def fake_info(df, workers=4):
        """Stand in for the doi.org lookups."""
        df = df.assign(pub_title="A paper", pub_date="2021-05-01", pub_authors=[["Smith, Jo"]] * len(df),
                       pub_publisher="A publisher", pub_type="journal-article")
        return df.assign(pub_doi=df["pub_doi"].str.replace("https://doi.org/", "", regex=False))
    monkeypatch.setattr(cr, "getPublicationInfo", fake_info)
    links = pd.DataFrame([["https://doi.org/10.1/a", "crossref-datacitations", "is-referenced-by", "10.5285/a"]],
                         columns=["pub_doi", "source_id", "relation_type", "data_doi"])
    inventory = pd.DataFrame([{"data_doi": "10.5285/A", "data_publisher": "Polar Data Centre (PDC)", "data_title": "Ice",
                               "data_publication_year": 2020, "data_authors": ["Bloggs, Ann"]}])
    out = cr.processCrossrefResults(links, inventory, tmp_path / "crossref.csv", tmp_path / "crossref.pkl")
    assert list(out.columns) == ["data_doi", "data_publisher", "data_title", "data_publication_year", "data_authors",
                                 "relation_type", "pub_doi", "pub_title", "pub_date", "pub_authors", "pub_type",
                                 "pub_publisher", "source_id"]
    assert out.loc[0, ["data_title", "pub_doi", "source_id"]].tolist() == ["Ice", "10.1/a", "crossref-datacitations"]
    assert (tmp_path / "crossref.pkl").exists()


def test_a_crossref_citation_is_counted():
    """The merge counts a Crossref data citation like any other source's."""
    from citations_fun.relationClasses import is_counted
    df = pd.DataFrame({"relation_type": ["is-referenced-by", "is-supplement-to", "documents"],
                       "source_id": ["crossref-datacitations"] * 3, "pub_doi": ["10.1/a", "10.1/b", "10.1/c"]})
    assert is_counted(df).tolist() == [True, True, False]
