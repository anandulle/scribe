"""Field profile: landmark papers, your own key papers as a minority, fit scores. OpenAlex is faked."""

import os

import pytest

from scribe.sources import field_profile as fp


def work(i, title, year=2020, cites=100, venue="Nature Medicine", author="Ann Lee", doi=None):
    return {"id": f"https://openalex.org/W{i}", "title": title, "publication_year": year, "cited_by_count": cites,
            "doi": f"https://doi.org/{doi or f'10.1000/{i}'}",
            "primary_location": {"source": {"id": f"https://openalex.org/S{venue.replace(' ', '')}", "display_name": venue}},
            "authorships": [{"author_position": "last", "author": {"id": f"https://openalex.org/A{author.replace(' ', '')}",
                                                                   "display_name": author}}]}


class FakeLLM:
    def __init__(self, titles):
        self.titles = titles

    def generate(self, prompt, system=""):
        return '{"papers": [' + ",".join(f'{{"title": "{t}", "year": 2020}}' for t in self.titles) + "]}"


@pytest.fixture
def openalex(monkeypatch):
    """Pretend OpenAlex: a search for the field, and a title lookup that only knows real papers."""
    real = {"Landmark trial of precision oncology": work(900, "Landmark trial of precision oncology", cites=5000)}
    field = [work(i, f"Precision oncology study {i}", cites=1000 - i, author=f"Author{i % 3}") for i in range(1, 31)]
    mine = {"10.1000/mine1": work(801, "My own paper one", doi="10.1000/mine1"), "10.1000/mine2": work(802, "My own paper two",
            doi="10.1000/mine2"), "10.1000/mine3": work(803, "My own paper three", doi="10.1000/mine3"),
            "10.1000/mine4": work(804, "My own paper four", doi="10.1000/mine4"), "10.1000/mine5": work(805, "My own paper five",
            doi="10.1000/mine5"), "10.1000/mine6": work(806, "My own paper six", doi="10.1000/mine6"),
            "10.1000/mine7": work(807, "My own paper seven", doi="10.1000/mine7")}

    def fake_get(client, path, params, mailto):
        flt = params.get("filter", "")
        if flt.startswith("doi:"):
            return [mine[d] for d in flt[4:].split("|") if d in mine]
        search = params.get("search", "")
        if search in real:
            return [real[search]]
        if search == "precision oncology":
            return field
        return []
    monkeypatch.setattr(fp, "_get", fake_get)


CFG = {"landmarks": 10, "since_years": 15, "use_ai_landmarks": True, "my_papers": [], "max_my_share": 0.3}


def test_field_supplies_the_landmarks_most_cited_per_year_first(openalex):
    profile = fp.build_profile("precision oncology", {**CFG, "use_ai_landmarks": False})
    assert len(profile["landmarks"]) == 10 and all(lm["origin"] == "field" for lm in profile["landmarks"])
    assert profile["landmarks"][0]["cites"] >= profile["landmarks"][-1]["cites"]
    assert profile["venues"][0]["name"] == "Nature Medicine" and len(profile["authors"]) == 3


def test_the_ai_may_name_landmarks_but_invented_ones_are_dropped(openalex):
    llm = FakeLLM(["Landmark trial of precision oncology", "A paper that does not exist anywhere"])
    profile = fp.build_profile("precision oncology", CFG, llm)
    titles = [lm["title"] for lm in profile["landmarks"]]
    assert "Landmark trial of precision oncology" in titles and profile["n_ai_named"] == 1
    assert not any("does not exist" in t for t in titles)


def test_your_papers_are_only_a_minority(openalex):
    seeds = [f"10.1000/mine{i}" for i in range(1, 8)] + ["a paper OpenAlex has never heard of"]
    profile = fp.build_profile("precision oncology", {**CFG, "use_ai_landmarks": False, "my_papers": seeds})
    mine = [lm for lm in profile["landmarks"] if lm["origin"] == "you"]
    assert len(profile["landmarks"]) == 10 and len(mine) == 3            # 30 % of 10, the field fills the rest
    assert profile["unresolved_seeds"] == ["a paper OpenAlex has never heard of"]


def test_select_landmarks_share_is_capped_even_if_asked_for_more():
    field = [{"id": f"f{i}", "origin": "field"} for i in range(20)]
    mine = [{"id": f"m{i}", "origin": "you"} for i in range(20)]
    chosen = fp.select_landmarks(field, mine, 10, max_my_share=0.9)
    assert sum(c["origin"] == "you" for c in chosen) <= 5 and len(chosen) == 10


def test_annotate_scores_citing_a_landmark_a_key_author_and_a_core_journal(monkeypatch):
    profile = {"landmarks": [{"id": "W1"}, {"id": "W2"}], "authors": [{"id": "AAnnLee", "name": "Ann Lee", "count": 3}],
               "venues": [{"id": "SNatureMedicine", "name": "Nature Medicine"}]}
    paper = work(50, "New paper", doi="10.9000/new")
    paper["referenced_works"] = ["https://openalex.org/W1", "https://openalex.org/W2", "https://openalex.org/W77"]
    monkeypatch.setattr(fp, "_get", lambda *_a, **_k: [paper])
    items = [{"url": "https://doi.org/10.9000/new"}, {"url": "https://example.org/no-doi"}]
    fp.annotate(items, profile)
    assert items[0]["field_fit"] == 1.0
    assert any("cites 2 landmark" in s for s in items[0]["field_signals"])
    assert any("Ann Lee" in s for s in items[0]["field_signals"])
    assert items[1]["field_fit"] == 0.0 and items[1]["field_signals"] == []


def test_field_fit_counts_in_the_ranking_only_when_it_is_weighted():
    from scribe.processing.ranking import pick_top
    a = {"url": "a", "similarity": 0.5, "field_fit": 1.0}
    b = {"url": "b", "similarity": 0.5, "field_fit": 0.0}
    plain = {x["url"]: x["rank_score"] for x in pick_top([dict(a), dict(b)], 0, {"relevance": 1.0})}
    assert plain["a"] == plain["b"]                                    # old behaviour: unchanged
    weighted = {x["url"]: x["rank_score"] for x in pick_top([dict(a), dict(b)], 0, {"relevance": 1.0, "field": 0.5})}
    assert weighted["a"] > weighted["b"]


def test_on_topic_share():
    items = [{"title": "Precision oncology trial"}, {"title": "Photoredox fluorination"}]
    assert fp.on_topic_share(items, "precision oncology") == 0.5


@pytest.mark.skipif(os.environ.get("SCRIBE_LIVE") != "1", reason="live OpenAlex test: set SCRIBE_LIVE=1")
@pytest.mark.parametrize("topic,expected", [("precision oncology", "OncoKB"),
                                            ("cancer multi-omics", "multi-omic")])
def test_live_your_three_original_topics_reproduce_known_landmarks(topic, expected):
    """The test case: for the topics Scribe was first built for, the profile finds the field's known papers."""
    profile = fp.build_profile(topic, {**CFG, "landmarks": 20, "use_ai_landmarks": False})
    assert any(expected.lower() in lm["title"].lower() for lm in profile["landmarks"])
    assert len(profile["venues"]) >= 3 and len(profile["authors"]) >= 3
