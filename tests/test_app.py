"""Smoke test: every page renders without exceptions on the demo league, both for a
first-time visitor and for someone whose team is saved in the link (?team=1)."""
from pathlib import Path

import pytest

pytest.importorskip("streamlit")
from streamlit.testing.v1 import AppTest  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
PAGES = ["page_home", "page_week", "page_standings", "page_players", "page_trade"]


@pytest.mark.parametrize("team", [None, "1"])
@pytest.mark.parametrize("page", PAGES)
def test_page_renders(page, team, monkeypatch):
    monkeypatch.setenv("FANTASY_DEMO", "1")
    src = (ROOT / "app.py").read_text().replace("nav.run()", f"{page}()")
    script = ROOT / f"_pagetest_{page}.py"   # same dir so relative assets resolve
    script.write_text(src)
    try:
        at = AppTest.from_file(str(script), default_timeout=300)
        if team:
            at.query_params["team"] = team
        at.run()
        assert not at.exception, [e.value for e in at.exception]
        assert len(at.main.children) > 2, "page should render content"
    finally:
        script.unlink(missing_ok=True)


@pytest.mark.parametrize("team", [None, "1"])
def test_players_rankings_view_renders(team, monkeypatch):
    """The Rankings view isn't the default, so the page smoke test above never reached it."""
    monkeypatch.setenv("FANTASY_DEMO", "1")
    src = (ROOT / "app.py").read_text().replace("nav.run()", "page_players()")
    script = ROOT / "_pagetest_players_rankings.py"
    script.write_text(src)
    try:
        at = AppTest.from_file(str(script), default_timeout=300)
        if team:
            at.query_params["team"] = team
        at.session_state["players_view"] = "Rankings"
        at.run()
        assert not at.exception, [e.value for e in at.exception]
        assert len(at.main.children) > 2, "page should render content"
    finally:
        script.unlink(missing_ok=True)


def test_splash_variants_render_and_escape():
    from fantasy import splash
    for v in splash.VARIANTS:
        out = splash.render("Season 4 of Love Island (NBA)", v)
        assert 'class="spl"' in out and "Island" in out and "(NBA)" in out and "<script" not in out
    assert "&lt;b&gt;" in splash.render("<b>x</b> of y", "bounce")
    assert splash.render("Season 4 of Love Island (NBA)", "swish").count('class="word"') == 6
