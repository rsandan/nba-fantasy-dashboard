"""Fantasy Hoops: a dashboard for any Yahoo fantasy basketball league. iPhone first.

Started as the Love Island (NBA) league's dashboard; that league is still "featured"
(opens without sign-in). Anyone else signs in with Yahoo and picks one of their leagues.

Run:  streamlit run app.py                  (live, needs Yahoo OAuth secrets)
      FANTASY_DEMO=1 streamlit run app.py   (synthetic league, no credentials)

Tabs, one job each:
  Home        your game plan and the league's storylines
  This Week   how is my matchup going, category by category
  Standings   record, schedule-neutral power, playoff odds
  Players     who to pick up today, and a searchable ranking in your league's scoring
  Trade       should I take this deal
"""
from __future__ import annotations

from datetime import date

import pandas as pd
import streamlit as st

from fantasy import matchup_model as mm
import altair as alt

from fantasy import hub, insights, leaders, nba_data, power, splash, trade
from fantasy import ui
from fantasy import accounts
from fantasy.categories import by_name, cats, cat_names, category_value, compare, fmt_value, z_cols
from fantasy.categories import use as use_scoring
from fantasy.ui import e, pct, signed
from fantasy.yahoo_client import TEAM_WEEK_COLUMNS
from fantasy.valuation import fantasy_points, value_players

st.set_page_config(page_title="Fantasy Hoops", page_icon="🏀", layout="centered",
                   initial_sidebar_state="collapsed")
ET = "America/New_York"


@st.cache_resource(show_spinner=False)
def _splash_title() -> dict:
    """League name remembered across visits so the loading screen can show it before
    Yahoo answers. The very first boot after a deploy uses the fallback."""
    return {"title": "Love Island (NBA)"}


# Loading screen: first load of each visit only, random variant, cleared after the page renders.
_SPLASH = None
if not st.session_state.get("_splashed"):
    st.session_state["_splashed"] = True
    _SPLASH = st.empty()
    _other = "league" in st.query_params or bool(st.context.cookies.get("fx_session"))
    _SPLASH.html(splash.render("Fantasy Hoops" if _other else _splash_title()["title"]))


# ======================================================================= sign in & leagues
def _auth_message():
    msg = st.session_state.pop("auth_msg", None)
    if msg:
        st.html(ui.note(msg, error=True))


def _pick_league(widget_key: str):
    accounts.choose_league(st.session_state[widget_key])


def league_panel(current_key: str | None = None, widget_key: str = "league_pick"):
    """League switcher + sign in / sign out. Lives in the profile menu and the landing page."""
    cfg = accounts.oauth_config()
    user = st.session_state.get("user")
    opts = accounts.league_options(user)
    keys = [k for k, _ in opts]
    if len(opts) > 1 or current_key not in keys:
        labels = dict(opts)
        st.radio("League", keys, index=keys.index(current_key) if current_key in keys else None,
                 format_func=lambda k: labels.get(k, k), key=widget_key,
                 on_change=_pick_league, args=(widget_key,))
    if user is not None:
        if st.button("Sign out of Yahoo", key=f"{widget_key}_out", type="tertiary"):
            accounts.sign_out()
            st.rerun()
    elif cfg is not None:
        st.html(ui.yahoo_button(accounts.sign_in_url(cfg), "Use your league: sign in with Yahoo"))
        st.caption("Read-only access to your Yahoo fantasy leagues. Nothing is posted, and you can "
                   "revoke it anytime in your Yahoo account settings.")


def landing_page():
    """First screen when there's no league to show yet."""
    st.html(ui.large_title("Fantasy Hoops", "For Yahoo fantasy basketball"))
    _auth_message()
    st.html('<div class="landing"><div class="k">Your league, decoded</div>'
            '<div class="t">Win odds, game plans and fair trades for your Yahoo league</div>'
            "<p>Works with head-to-head categories (any mix), one-win weeks and points leagues.</p>"
            "<ul><li>Chance to win this week, category by category</li>"
            "<li>Who to add tonight, and who to drop</li>"
            "<li>Trade ideas that are fair to both sides</li></ul></div>")
    cfg = accounts.oauth_config()
    if cfg is not None and st.session_state.get("user") is None:
        st.html(ui.yahoo_button(accounts.sign_in_url(cfg)))
        st.caption("Read-only. We never see your Yahoo password, and nothing is posted to your league.")
    elif cfg is None:
        st.html(ui.note("Yahoo sign-in isn't set up on this server yet."))
    if st.button("Look around the demo league first", key="landing_demo", type="tertiary"):
        accounts.choose_league(accounts.DEMO_KEY)
        st.rerun()
    user = st.session_state.get("user")
    if user is not None and user.leagues:
        league_panel(None, "landing_pick")


# ======================================================================= who & which league
# Each browser session resolves its own league: the featured league (server token, no
# sign-in), one of the signed-in user's Yahoo leagues, or the demo. See fantasy/accounts.py.
CTX = accounts.resolve()
if CTX is None:
    ui.inject()
    accounts.flush_cookie()
    if _SPLASH is not None:
        _SPLASH.empty()
    landing_page()
    st.stop()

SOURCE, FALLBACK_REASON = CTX.source, CTX.fallback_reason


# ============================================================================ data
@st.cache_data(ttl=600, show_spinner=False)
def load_meta(key: str):
    return SOURCE.meta()


try:
    META = load_meta(CTX.league_key)
except Exception as _exc:                    # a league Yahoo won't serve: back to the picker
    st.session_state["auth_msg"] = "Yahoo wouldn't open that league right now. Pick another or try again."
    st.session_state.pop("league", None)
    if "league" in st.query_params:
        del st.query_params["league"]
    ui.inject()
    if _SPLASH is not None:
        _SPLASH.empty()
    landing_page()
    st.stop()
use_scoring(META.scoring)                   # this session's categories, for every model below
SCORING = META.scoring
if CTX.kind == "featured":
    _splash_title()["title"] = META.name
KEY = CTX.league_key


@st.cache_data(ttl=3600, show_spinner=False)
def load_teams(key: str) -> pd.DataFrame:
    return SOURCE.teams()


@st.cache_data(ttl=None, max_entries=64, show_spinner=False)
def load_final_week(key: str, week: int) -> pd.DataFrame:
    """Completed weeks are immutable: cache for the life of the process."""
    return SOURCE.week(week)


@st.cache_data(ttl=300, show_spinner=False)
def load_live_week(key: str, week: int) -> pd.DataFrame:
    return SOURCE.week(week)


@st.cache_data(ttl=43200, show_spinner=False)
def load_future_weeks(key: str, first: int, last: int) -> pd.DataFrame:
    frames = []
    for w in range(first, last + 1):
        try:
            frames.append(SOURCE.week(w))
        except Exception:
            break  # Yahoo stops returning pairings past the known schedule
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


@st.cache_data(ttl=None, max_entries=500, show_spinner=False)
def load_final_weeks(key: str, first: int, last: int) -> pd.DataFrame:
    """Every completed week, fetched in parallel (a new league's first load makes ~20
    scoreboard calls; one at a time that's the slowest part of the page)."""
    from concurrent.futures import ThreadPoolExecutor
    weeks = list(range(first, last + 1))
    if not weeks:
        return pd.DataFrame(columns=TEAM_WEEK_COLUMNS)
    with ThreadPoolExecutor(max_workers=min(6, len(weeks))) as pool:
        frames = list(pool.map(SOURCE.week, weeks))
    frames = [f for f in frames if f is not None and not f.empty]
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=TEAM_WEEK_COLUMNS)


def team_weeks() -> pd.DataFrame:
    if not SCORING.weekly:          # roto / season points: no weekly matchups to read
        return pd.DataFrame(columns=TEAM_WEEK_COLUMNS)
    frames = [load_final_weeks(KEY, META.start_week, META.current_week - 1),
              load_live_week(KEY, META.current_week)]
    frames = [f for f in frames if not f.empty]
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=TEAM_WEEK_COLUMNS)


@st.cache_data(ttl=600, show_spinner=False)          # lineups change daily: keep this fresh
def load_rosters(key: str, team_keys: tuple) -> pd.DataFrame:
    return SOURCE.rosters(list(team_keys))


@st.cache_data(ttl=1800, show_spinner=False)
def load_free_agents(key: str) -> pd.DataFrame:
    return SOURCE.free_agents()


@st.cache_data(ttl=900, show_spinner=False)
def load_transactions(key: str) -> pd.DataFrame:
    try:
        return SOURCE.transactions()
    except Exception:  # transactions are a nice-to-have; never take the page down
        return pd.DataFrame()


# NBA stats come from snapshots refreshed every few hours by a GitHub Action (see
# fantasy/snapshot.py), so an hour-long cache picks up each refresh without re-reading
# the CSV on every rerun.
@st.cache_data(ttl=3600, show_spinner=False)
def load_players(season: str, last_n: int = 0) -> pd.DataFrame:
    return SOURCE.players(season, last_n)


@st.cache_data(ttl=21600, show_spinner=False)
def load_schedule(season: str) -> pd.DataFrame:
    return SOURCE.schedule(season)


# ======================================================================= analytics
TODAY = SOURCE.today()
SEASON = nba_data.season_for(TODAY)
PRIOR = nba_data.previous_season(SEASON)


@st.cache_data(ttl=3600, show_spinner="Loading player stats…")
def blended_players(season: str) -> pd.DataFrame:
    return nba_data.blend_seasons(load_players(season), load_players(nba_data.previous_season(season)))


@st.cache_data(ttl=1800, show_spinner=False)
def _valuation(players: pd.DataFrame, punts: tuple, n_teams: int, roster_size: int, scoring_sig: str):
    return value_players(players, n_teams=n_teams, roster_size=roster_size, punts=punts)


def valuation(players: pd.DataFrame, punts: tuple, n_teams: int, roster_size: int):
    """Player values in *this* league's scoring. The players table is shared by every
    league, so the scoring fingerprint is part of the cache key."""
    return _valuation(players, punts, n_teams, roster_size, SCORING.sig)


@st.cache_data(ttl=600, show_spinner=False)
def matched_rosters(key: str, values: pd.DataFrame) -> pd.DataFrame:
    teams = load_teams(key)
    ros = load_rosters(key, tuple(teams["team_key"]))
    return trade.match_players(ros, values) if not ros.empty else ros


@st.cache_data(ttl=300, show_spinner="Crunching the numbers…")
def fit_model(tw: pd.DataFrame, priors: pd.DataFrame | None, team_keys: tuple,
              scoring_sig: str = "") -> mm.TeamModel:
    return mm.fit_team_model(tw, teams=list(team_keys), priors=priors)


@st.cache_data(ttl=300, show_spinner="Simulating this week…")
def week_sims(_model: mm.TeamModel, live: pd.DataFrame, model_sig: str) -> list:
    return mm.live_matchups(_model, live, n_sims=4000)


@st.cache_data(ttl=300, show_spinner="Simulating the rest of the season…")
def season_sim(_model: mm.TeamModel, tw: pd.DataFrame, future: pd.DataFrame, model_sig: str):
    return power.playoff_odds(_model, tw, future, META.num_playoff_teams, META.scoring_type,
                              META.playoff_start_week, n_sims=2000)


@st.cache_data(ttl=300, show_spinner="Rating teams…")
def ratings(_model: mm.TeamModel, model_sig: str) -> pd.Series:
    return power.power_ratings(_model, n_sims=1200)


def league_now() -> pd.Timestamp:
    """League-local 'now'. The demo league is frozen mid-week, so its clock is too."""
    if SOURCE.is_demo:
        return pd.Timestamp(TODAY).tz_localize(ET) + pd.Timedelta(hours=20)
    return pd.Timestamp.now(tz=ET)


def week_games_left(live: pd.DataFrame, me: str | None) -> tuple[pd.Series, date]:
    week_end = TODAY
    rows = live[live["team_key"] == me] if me else live
    if not rows.empty and isinstance(rows.iloc[0]["week_end"], str) and rows.iloc[0]["week_end"]:
        week_end = date.fromisoformat(rows.iloc[0]["week_end"])
    return nba_data.games_by_team(load_schedule(SEASON), TODAY, week_end), week_end


@st.cache_data(ttl=300, show_spinner="Building your game plan…")
def plan_for(_model: mm.TeamModel, me: str, live: pd.DataFrame, values: pd.DataFrame | None,
             replacement: pd.Series | None, rosters: pd.DataFrame, fa: pd.DataFrame,
             games_left: pd.Series, model_sig: str):
    return insights.game_plan(me, live, _model, values, replacement, rosters, fa, games_left, NAMES)


@st.cache_data(ttl=300, show_spinner="Writing the headlines…")
def feed_for(_sims: list, live: pd.DataFrame, tw: pd.DataFrame, tx: pd.DataFrame, ap_summary: pd.DataFrame,
             values: pd.DataFrame | None, now_key: str, model_sig: str,
             cat_rates: pd.DataFrame | None = None, rosters: pd.DataFrame | None = None) -> dict:
    return insights.league_feed(_sims, live, tw, tx, NAMES, ap_summary, SCORING.each_category_counts,
                                values, pd.Timestamp(now_key), cat_rates, rosters)


def my_plan(c: dict, live: pd.DataFrame, me: str):
    games_left, _ = week_games_left(live, me)
    vals = c["vals"]
    return plan_for(c["model"], me, live, vals.table if vals is not None else None,
                    vals.replacement if vals is not None else None, c["rosters"],
                    load_free_agents(KEY), games_left, c["sig"])


@st.cache_data(ttl=600, show_spinner=False)
def roster_strength(rosters: pd.DataFrame, values: pd.DataFrame | None) -> pd.DataFrame:
    return hub.roster_z(rosters, values)


def profile_for(c: dict, team: str):
    rz = roster_strength(c["rosters"], c["vals"].table if c["vals"] is not None else None)
    return hub.team_profile(team, c["ap"]["category_rates"], rz)


def playing_today() -> set:
    s = load_schedule(SEASON)
    if s is None or s.empty:
        return set()
    day = s[s["game_date"] == TODAY]
    return set(day["home"]) | set(day["away"])


def lineup_issues(c: dict, me: str):
    return hub.lineup_check(me, c["rosters"], playing_today())


@st.cache_data(ttl=300, show_spinner=False)
def all_play(tw: pd.DataFrame, scoring_sig: str) -> dict:
    """Every team vs every team, every week. It was 70% of a cached page's CPU, so it's
    cached per league (the scoreboard and scoring are the key)."""
    return power.all_play(tw)


def model_signature(tw: pd.DataFrame) -> str:
    return f"{KEY}|{SCORING.sig}|{len(tw)}|{tw[['games', 'PTS']].sum().sum():.0f}"


def core():
    """Everything most pages need, computed once per rerun (each step is cached)."""
    tw = team_weeks()
    teams = load_teams(KEY)
    names = dict(zip(teams["team_key"], teams["team_name"]))
    players = blended_players(SEASON)
    vals = valuation(players, (), META.num_teams, META.roster_size) if not players.empty else None
    ros = matched_rosters(KEY, vals.table) if vals is not None else pd.DataFrame()
    priors = mm.roster_priors(ros, players) if vals is not None else None
    model = fit_model(tw, priors, tuple(teams["team_key"]), SCORING.sig)
    ap = all_play(tw, SCORING.sig)
    return dict(tw=tw, teams=teams, names=names, players=players, vals=vals, rosters=ros,
                model=model, ap=ap, sig=model_signature(tw))


# ===================================================================== "who am I"
# The user's team lives in session state and is mirrored into the URL (?team=3), so a
# bookmark or an Add to Home Screen icon opens straight to their own matchup.
NAMES = dict(zip(load_teams(KEY)["team_key"], load_teams(KEY)["team_name"]))
LOGOS = dict(zip(load_teams(KEY)["team_key"], load_teams(KEY).get("logo_url", pd.Series(dtype=object))))


def logo(team_key: str, size: str = "") -> str:
    return ui.team_logo(LOGOS.get(team_key), NAMES.get(team_key, ""), size)


def _short(team_key: str) -> str:
    return str(team_key).split(".t.")[-1]


def my_team() -> str | None:
    me = st.session_state.get("me")
    if me in NAMES:
        return me
    q = st.query_params.get("team")
    for k in NAMES:
        if q and _short(k) == q:
            st.session_state["me"] = k
            return k
    return None


def _pick_team(widget_key: str):
    st.session_state["me"] = st.session_state[widget_key]


def team_picker(widget_key: str, label: str = "Your team"):
    keys = list(NAMES)
    me = my_team()
    st.radio(label, keys, index=keys.index(me) if me in keys else None, format_func=NAMES.get,
             key=widget_key, on_change=_pick_team, args=(widget_key,))


# ========================================================================= chrome
def title_bar(title: str, sub: str = "", live: bool = False):
    with st.container(horizontal=True, vertical_alignment="bottom", key="titlebar"):
        st.html(ui.large_title(title, sub, live))
        with st.popover("", icon=":material/account_circle:", type="tertiary", key="profile"):
            team_picker("me_profile")
            st.caption("Saved in this page's link. In Safari tap Share, then **Add to Home Screen**, "
                       "and it opens straight to your team.")
            st.divider()
            st.html(f'<div class="lg-now">{e(META.name)}<span>{e(SCORING.describe())}</span></div>')
            league_panel(KEY)
            st.caption("By Ryan Sandan · [rsandan.github.io](https://rsandan.github.io)")
    _auth_message()
    if SOURCE.is_demo and FALLBACK_REASON and FALLBACK_REASON != "FANTASY_DEMO is set":
        st.caption(f"Yahoo is unreachable, so this is a demo league. ({FALLBACK_REASON})")
    if SCORING.unsupported:
        st.html(ui.note("Not modeled yet: " + ", ".join(dict.fromkeys(SCORING.unsupported))
                        + ". Odds and rankings use your league's other categories."))


def fmt_cat(value: float, cat_name: str) -> str:
    return fmt_value(value, by_name()[cat_name])


def short_name(name: str) -> str:
    """'Season 4 of Love Island (NBA)' -> 'Love Island'. Other names pass through."""
    import re as _re
    n = _re.sub(r"^season\s+\d+\s+of\s+", "", str(name or ""), flags=_re.I)
    n = _re.sub(r"\s*\((nba|demo)\)|\s*\[demo\]", "", n, flags=_re.I).strip()
    return n or str(name or "Your league")


def _scoring_words() -> str:
    return "fantasy points" if SCORING.is_points else f"{len(SCORING.categories)} categories"


def punt_options() -> list[str]:
    """Punting only means something with several categories."""
    return [] if SCORING.is_points or len(SCORING.categories) < 5 else cat_names()


def banked_score(a: pd.Series, b: pd.Series) -> tuple[int, int, int]:
    res = [compare(category_value(a, c), category_value(b, c), c) for c in cats()]
    return sum(r == 1 for r in res), sum(r == 0 for r in res), sum(r == 0.5 for r in res)


def oriented(sim, live: pd.DataFrame, me: str | None) -> dict:
    """Put `me` on the left when I'm in this matchup."""
    a = live[live["team_key"] == sim.team_a].iloc[0]
    b = live[live["team_key"] == sim.team_b].iloc[0]
    if me is not None and sim.team_b == me:
        return dict(ka=sim.team_b, kb=sim.team_a, a=b, b=a, pa=sim.p_loss, pb=sim.p_win, tie=sim.p_tie,
                    cat=1 - sim.cat_prob, proj_a=sim.proj_b, proj_b=sim.proj_a)
    return dict(ka=sim.team_a, kb=sim.team_b, a=a, b=b, pa=sim.p_win, pb=sim.p_loss, tie=sim.p_tie,
                cat=sim.cat_prob, proj_a=sim.proj_a, proj_b=sim.proj_b)


def scoreboard(o: dict, card: bool = True) -> str:
    """Apple-Sports-style matchup card: win probability up top, the league's categories below."""
    started = o["a"]["status"] != "preevent"
    na, nb = NAMES.get(o["ka"], o["ka"]), NAMES.get(o["kb"], o["kb"])
    w, l, t = banked_score(o["a"], o["b"]) if started else (0, 0, 0)
    a_fav = o["pa"] >= o["pb"]
    wide = lambda p: " wide" if len(pct(p)) >= 4 else ""          # ">99%" / "<1%" fit their column
    if SCORING.is_points:                                          # one category: the row below is the score
        score_txt, cap_txt = "vs", "points"
    else:
        score_txt, cap_txt = (f"{w}–{l}–{t}", "categories") if started else ("vs", "not started")
    gl = lambda r: "?" if pd.isna(r["remaining_games"]) else f"{r['remaining_games']:.0f}"
    tie = f" · tie {pct(o['tie'])}" if o["tie"] >= 0.01 else ""
    html = [
        f'<div class="hero" style="{"" if card else "background:transparent;padding:0"}">'
        '<div class="top">'
        f'<div>{logo(o["ka"], "lg")}<div class="tn">{e(na)}</div><div class="big{wide(o["pa"])} {"" if a_fav else "dim"}">{pct(o["pa"])}</div></div>'
        f'<div class="mid"><div class="score">{score_txt}</div><div class="cap">{cap_txt}</div></div>'
        f'<div class="r">{logo(o["kb"], "lg")}<div class="tn">{e(nb)}</div><div class="big{wide(o["pb"])} {"dim" if a_fav else ""}">{pct(o["pb"])}</div></div>'
        "</div>",
        f'<div class="bar"><span style="width:{(o["pa"] + o["tie"] / 2) * 100:.1f}%"></span><span class="b"></span></div>',
        f'<div class="meta">Chance to win the week · {gl(o["a"])} vs {gl(o["b"])} games left{tie}</div>',
    ]
    for cat in cats():
        va, vb = category_value(o["a"], cat), category_value(o["b"], cat)
        pa, pb = o["proj_a"][cat.name], o["proj_b"][cat.name]
        shown_a, shown_b = (va, vb) if started else (pa, pb)
        lead = compare(shown_a, shown_b, cat)
        p = float(o["cat"][cat.name])
        proj = lambda v: f'<div class="proj">proj {fmt_cat(v, cat.name)}</div>' if started else ""
        html.append(
            '<div class="cat">'
            f'<div><div class="v {"lead" if lead == 1 else ""}"><span>{fmt_cat(shown_a, cat.name)}</span></div>{proj(pa)}</div>'
            f'<div class="c"><div class="cn">{cat.name}</div>{ui.diverging(p)}<div class="p">{pct(p)}</div></div>'
            f'<div class="r"><div class="v r {"lead" if lead == 0 else ""}"><span>{fmt_cat(shown_b, cat.name)}</span></div>'
            f'<div class="proj" style="text-align:right">{"proj " + fmt_cat(pb, cat.name) if started else ""}</div></div>'
            "</div>")
    html.append("</div>")
    return "".join(html)


def show_more(key: str, total: int, step: int) -> int:
    n = st.session_state.get(key, step)
    return min(n, total)


def more_button(key: str, shown: int, total: int, step: int):
    if shown < total:
        if st.button(f"Show {min(step, total - shown)} more", key=f"{key}_btn", type="tertiary",
                     width="stretch"):
            st.session_state[key] = shown + step
            st.rerun()


# =========================================================================== pages
def page_week():
    c = core()
    tw, model = c["tw"], c["model"]
    me = my_team()
    live = tw[tw["week"] == META.current_week]
    started = not live.empty and (live["status"] != "preevent").any()
    title_bar(f"Week {META.current_week}", e(META.name), live=started and live["status"].eq("midevent").any())

    if me is None:
        ui.section("Welcome")
        with st.container(border=False, key="onboard"):
            team_picker("me_onboard", "Which team is yours?")
        ui.footnote("Pick once and your matchup leads this screen. You can change it from the "
                    "profile button up top.")

    if live.empty:
        ui.footnote("No matchups yet. They show up once the league schedule is set.")
        return

    sims = week_sims(model, live, c["sig"])
    mine = [s for s in sims if me in (s.team_a, s.team_b)]
    others = [s for s in sims if me not in (s.team_a, s.team_b)]

    if mine:
        st.html(scoreboard(oriented(mine[0], live, me)))
        ui.footnote("Each matchup is played out 4,000 times from what's already banked plus every "
                    "team's remaining games. The bar under each category grows toward whoever is favored.")
        plan = my_plan(c, live, me)
        if plan:
            st.html(ui.plan_card(plan, NAMES.get(me, ""), NAMES.get(plan.opp, ""), logo(me)))
        issues, have_lineup = lineup_issues(c, me)
        if have_lineup:
            st.html(ui.lineup_card(issues, f"{TODAY:%a %b %-d}"))
        prof = profile_for(c, me)
        if prof:
            st.html(ui.profile_card(prof, "Strengths & weaknesses",
                                    "Your league rank in each category: past results and current roster"))
        opp = plan.opp if plan else None
        if opp:
            oprof = profile_for(c, opp)
            if oprof:
                with st.expander(f"Scout {NAMES.get(opp, 'your opponent')}"):
                    st.html(ui.profile_card(oprof, NAMES.get(opp, ""), "Their league rank in each category"))

    ui.section("Your league" if mine else "Matchups")
    for s in others:
        o = oriented(s, live, None)
        na, nb = NAMES.get(o["ka"], ""), NAMES.get(o["kb"], "")
        with st.expander(f"{na}  {pct(o['pa'])}  ·  {pct(o['pb'])}  {nb}"):
            st.html(scoreboard(o, card=False))

    now = pd.Timestamp.now(tz=ET)
    with st.container(horizontal=True, vertical_alignment="center", key="refresh_row"):
        ui.footnote(f"Updated {now:%-I:%M %p} ET")
        if st.button("Refresh", icon=":material/refresh:", type="tertiary"):
            load_live_week.clear()
            week_sims.clear()
            st.rerun()


def page_home():
    c = core()
    tw, model = c["tw"], c["model"]
    me = my_team()
    live = tw[tw["week"] == META.current_week]
    started = not live.empty and (live["status"] != "preevent").any()
    now = league_now()
    title_bar(short_name(META.name), f"Week {META.current_week} · {now:%a %b %-d}",
              live=started and live["status"].eq("midevent").any())
    if me is None:
        ui.section("Welcome")
        with st.container(border=False, key="onboard_home"):
            team_picker("me_onboard_home", "Which team is yours?")
        ui.footnote("Pick your team and this page leads with your game plan for the week.")
    if live.empty:
        ui.footnote("No matchups yet. Headlines show up once the league schedule is set.")
        return

    sims = week_sims(model, live, c["sig"])
    if me:
        issues, have_lineup = lineup_issues(c, me)
        if have_lineup and issues:
            st.html(ui.lineup_card(issues, f"{TODAY:%a %b %-d}"))
        plan = my_plan(c, live, me)
        if plan:
            st.html(ui.plan_card(plan, NAMES.get(me, ""), NAMES.get(plan.opp, ""), logo(me)))
            st.page_link(PAGES[1], label="See your full matchup", icon=":material/chevron_right:",
                         query_params={"team": _short(me)})

    feed = feed_for(sims, live, tw, load_transactions(KEY), c["ap"]["summary"],
                    c["vals"].table if c["vals"] is not None else None,
                    now.floor("15min").isoformat(), c["sig"], c["ap"]["category_rates"], c["rosters"])
    if feed["top"] is not None:
        st.html(ui.story_card(feed["top"], logo, NAMES, top=True))
    rest = [s for s in feed["matchups"] if s is not feed["top"]]
    if rest:
        ui.section("Around the league")
        for s in rest:
            st.html(ui.story_card(s, logo, NAMES))
    if feed.get("report"):
        ui.section("Wire report")
        st.html(ui.team_report(feed["report"], NAMES, logo, me))
    ui.footnote(f"Updated {now:%-I:%M %p} ET. Odds come from 4,000 simulations of every matchup; "
                f"player rankings are per-game value in this league's {_scoring_words()}.")


def _cat_summary(rates: pd.DataFrame, team_key: str) -> str:
    if team_key not in rates.index:
        return ""
    r = rates.loc[team_key].reindex(cat_names()).dropna()
    strong = r[r >= 0.6].sort_values(ascending=False).index[:3].tolist()
    weak = r[r <= 0.4].sort_values().index[:2].tolist()
    parts = []
    if strong:
        parts.append("Strong " + ", ".join(strong))
    if weak:
        parts.append("Weak " + ", ".join(weak))
    return " · ".join(parts) or "Balanced"


def page_standings():
    c = core()
    tw, model, ap = c["tw"], c["model"], c["ap"]
    me = my_team()
    title_bar("Standings", e(META.name))
    if not SCORING.weekly:
        _yahoo_standings(me)
        return
    summ = ap["summary"]
    if summ.empty:
        ui.footnote("Standings show up after the first week is complete.")
        return

    view = st.segmented_control("View", ["Standings", "Power", "Leaders"], default="Standings",
                                required=True, label_visibility="collapsed", key="stand_view",
                                width="stretch")
    t = summ.set_index("team_key")
    head = SCORING.each_category_counts

    if view == "Standings":
        rec, rp = ("cat_record", "cat_pct") if head else ("h2h_record", "h2h_pct")
        luck = t["luck_category"] if head else t["luck_matchup"]
        order = t.sort_values(rp, ascending=False).index
        rows = [ui.row(e(NAMES.get(k, k)),
                       f"All-play {t.at[k, 'ap_pct']:.3f} · luck {signed(luck[k], 3)}".replace("0.", "."),
                       t.at[k, rec], f"{t.at[k, rp]:.3f}".lstrip("0"), lead=ui.rank(i) + logo(k), me=k == me)
                for i, k in enumerate(order, 1)]
        ui.group(rows)
        ui.footnote("<b>All-play</b> is your record if you played every team every week. "
                    "<b>Luck</b> is the gap between that and your real record: positive means a soft schedule.")

    elif view == "Power":
        pr = ratings(model, c["sig"])
        form = power.recent_form(ap["weekly"])
        order = pr.reindex(t.index).sort_values(ascending=False).index
        rates = ap["category_rates"]
        rows = [ui.row(e(NAMES.get(k, k)), e(_cat_summary(rates, k)), pct(pr.get(k)),
                       f"form {form.get(k, float('nan')):.3f}".replace("0.", "."),
                       lead=ui.rank(i) + logo(k), me=k == me, extra=ui.mini_bar(pr.get(k, 0)))
                for i, k in enumerate(order, 1)]
        ui.group(rows)
        ui.footnote("<b>Power</b> is each team's chance to beat an average league opponent in a normal "
                    "week, from the matchup model. It ignores the schedule. <b>Form</b> weights recent weeks.")

    else:
        _leaders(tw, me)


@st.cache_data(ttl=900, show_spinner=False)
def load_standings(key: str) -> pd.DataFrame:
    return SOURCE.standings()


def _yahoo_standings(me: str | None):
    """Roto and season-points leagues: Yahoo's own table (no weekly matchups to model)."""
    try:
        st_df = load_standings(KEY)
    except Exception:
        st_df = pd.DataFrame()
    if st_df.empty:
        ui.footnote("Yahoo hasn't posted standings yet.")
        return
    st_df = st_df.sort_values("rank")
    rows = [ui.row(e(NAMES.get(r.team_key, r.team_name)), "",
                   f"{r.points:g}" if pd.notna(getattr(r, "points", float("nan"))) else "",
                   "pts" if pd.notna(getattr(r, "points", float("nan"))) else "",
                   lead=ui.rank(int(r.rank)) + logo(r.team_key), me=r.team_key == me)
            for r in st_df.itertuples()]
    ui.group(rows)
    ui.footnote(f"{e(SCORING.describe())}. Rotisserie and season-points leagues get Yahoo's standings, "
                "player rankings and trade analysis; weekly win odds need head-to-head matchups.")


CHART_COLORS = ["#0a84ff", "#ff9f0a", "#30d158", "#bf5af2"]


def _leaders(tw: pd.DataFrame, me: str | None):
    scope = st.segmented_control("Scope", ["This week", "Season average"], default="This week", required=True,
                                 label_visibility="collapsed", key="lead_scope", width="stretch")
    wk = META.current_week
    done_weeks = sorted(tw.loc[tw["status"] == "postevent", "week"].unique())
    if scope == "This week":
        vals = leaders.week_table(tw, wk)
        shown_wk = wk
        if vals.empty and done_weeks:                       # week hasn't started: show the last one
            shown_wk = done_weeks[-1]
            vals = leaders.week_table(tw, shown_wk)
        prev = leaders.previous_ranks(tw, shown_wk)
        live_now = shown_wk == wk and (tw.loc[tw["week"] == wk, "status"] == "midevent").any()
        wk_rows = tw[tw["week"] == shown_wk].set_index("team_key")
        games = wk_rows["games"] if "games" in wk_rows else pd.Series(dtype=float)
        note = (f"Week {shown_wk} totals so far, still live. Arrows compare to final ranks in week {shown_wk - 1}."
                if live_now else f"Week {shown_wk} final totals. Arrows compare to week {shown_wk - 1}.")
    else:
        vals = leaders.season_table(tw)
        prev = leaders.ranks(leaders.season_table(tw[tw["week"] < done_weeks[-1]])) if len(done_weeks) > 1 \
            else pd.DataFrame()
        games = pd.Series(dtype=float)
        note = (f"Average week across {len(done_weeks)} completed week{'s' if len(done_weeks) != 1 else ''}; "
                "percentages from season makes and attempts. Arrows show movement since last week.")
    if vals.empty:
        ui.footnote("Leaderboards show up once the first week is underway.")
        return
    rk = leaders.ranks(vals)

    ui.section("Category ranks")
    st.html(ui.rank_grid(rk, logo, me, len(rk)))
    ui.footnote("Each cell is that team's rank in the category, best first. Teams are sorted by average rank"
                + ("; your row is outlined." if me else "."))

    if "lead_cat" not in st.session_state:
        st.session_state["lead_cat"] = "PTS"
    cat = st.pills("Category", cat_names(), key="lead_cat", label_visibility="collapsed") or "PTS"
    lower = "" if by_name()[cat].higher_is_better else " (fewest is best)"
    ui.section(f"{cat} leaders{lower}")
    avg = float(vals[cat].mean())
    share = leaders.bar_share(vals[cat], cat)
    rows = []
    for k in rk[cat].sort_values().index:
        txt, better = leaders.vs_average(vals.at[k, cat], avg, cat)
        cls = "mv-up" if better else "mv-dn" if better is False else ""
        p_rank = prev.at[k, cat] if not prev.empty and k in prev.index and cat in prev else None
        bar = (f'<div class="bar1{" me" if k == me else ""}">'
               f'<span style="width:{float(share.get(k, 0) or 0) * 100:.0f}%"></span></div>')
        g = games.get(k) if not games.empty else None
        gp = f' · {int(g)} games' if g is not None and g == g else ""
        rows.append(ui.row(e(NAMES.get(k, k)), f'<span class="{cls}">{e(txt)}</span>{gp}', fmt_cat(vals.at[k, cat], cat),
                           ui.move(p_rank, rk.at[k, cat]), lead=ui.rank(int(rk.at[k, cat])) + logo(k),
                           me=k == me, extra=bar))
    ui.group(rows)
    ui.footnote(f"{note} League average: {fmt_cat(avg, cat)}.")

    _trend_chart(tw, cat, me, rk)


def _trend_chart(tw: pd.DataFrame, cat: str, me: str | None, rk: pd.DataFrame):
    tr = leaders.trend(tw, cat)
    ui.section(f"{cat} week by week")
    if tr.empty or tr["week"].nunique() < 2:
        ui.footnote("Trends show up after two completed weeks.")
        return
    live = tw[(tw["week"] == META.current_week)]
    defaults = []
    if me:
        defaults.append(me)
        opp = live.loc[live["team_key"] == me, "opponent_key"]
        if not opp.empty and opp.iloc[0] in NAMES:
            defaults.append(opp.iloc[0])
    season_rk = leaders.ranks(leaders.season_table(tw))
    if cat in season_rk:
        leader = season_rk[cat].sort_values().index[0]
        if leader not in defaults:
            defaults.append(leader)
    pick = st.multiselect("Compare", list(NAMES), default=defaults[:3], format_func=lambda k: NAMES.get(k, k),
                          max_selections=4, key=f"lead_cmp", label_visibility="collapsed",
                          placeholder="Pick teams to compare")
    avg = tr.groupby("week", as_index=False)["value"].mean().assign(team="League avg")
    sel = tr[tr["team_key"].isin(pick)].assign(team=lambda d: d["team_key"].map(NAMES))
    order = [NAMES[k] for k in pick]
    colors = CHART_COLORS[:len(order)]
    pct_cat = by_name()[cat].kind == "pct"
    fmt = ".3f" if pct_cat else ",.0f"
    y = alt.Y("value:Q", title=None, scale=alt.Scale(zero=False, reverse=not by_name()[cat].higher_is_better),
              axis=alt.Axis(format=fmt, grid=True, gridOpacity=0.15, labelFontSize=11, tickCount=5))
    x = alt.X("week:O", title="Week", axis=alt.Axis(labelAngle=0, labelFontSize=11, titleFontSize=11))
    base_avg = alt.Chart(avg).mark_line(strokeDash=[4, 4], strokeWidth=1.5, color="#8e8e93").encode(
        x=x, y=y, tooltip=[alt.Tooltip("week:O", title="Week"), alt.Tooltip("value:Q", title="League avg", format=fmt)])
    lines = alt.Chart(sel).mark_line(strokeWidth=2.5, interpolate="monotone",
                                     point=alt.OverlayMarkDef(size=45, filled=True)).encode(
        x=x, y=y,
        color=alt.Color("team:N", scale=alt.Scale(domain=order, range=colors),
                        legend=alt.Legend(orient="bottom", title=None, labelFontSize=12, symbolSize=80,
                                          columns=2, labelLimit=180)),
        tooltip=[alt.Tooltip("team:N", title="Team"), alt.Tooltip("week:O", title="Week"),
                 alt.Tooltip("value:Q", title=cat, format=fmt)])
    chart = (base_avg + lines).properties(height=260).configure_view(strokeWidth=0).configure(
        background="transparent")
    st.altair_chart(chart, width="stretch", theme="streamlit")
    flip = "" if by_name()[cat].higher_is_better else " The axis is flipped so up is always better."
    ui.footnote(f"Completed weeks only, so a half-finished week doesn't read as a slump. Dashed line is the "
                f"league average.{flip} Add up to 4 teams to compare.")


WINDOWS = {"Blended": ("blend", 0), "This season": ("cur", 0), "Last 2 weeks": ("cur", 14),
           "Last 30 days": ("cur", 30), "Last season": ("prior", 0)}


def window_players(label: str) -> pd.DataFrame:
    kind, n = WINDOWS[label]
    if kind == "blend":
        return blended_players(SEASON)
    df = load_players(SEASON if kind == "cur" else PRIOR, n)
    return df.assign(GP_TOT=df["GP"]) if not df.empty else df


def _top_cats(r: pd.Series, n: int = 2) -> str:
    z = r[[c for c in z_cols() if c in r.index]].astype(float)
    return " ".join(c.replace("z_", "") for c in z.sort_values(ascending=False).index[:n] if z[c] > 0.3)


def page_players():
    c = core()
    me = my_team()
    title_bar("Players")
    view = st.segmented_control("View", ["Pickups", "Rankings"], default="Pickups", required=True,
                                label_visibility="collapsed", key="players_view", width="stretch")
    photos = not SOURCE.is_demo
    if view == "Pickups":
        _pickups(c, me, photos)
    else:
        _rankings(photos)


def _pickups(c: dict, me: str | None, photos: bool):
    tw, model = c["tw"], c["model"]
    live = tw[tw["week"] == META.current_week]
    punts = []
    if punt_options():
        with st.popover("Ignore categories", icon=":material/tune:", type="tertiary"):
            punts = st.pills("Ignore", punt_options(), selection_mode="multi", key="stream_punts",
                             label_visibility="collapsed") or []
    weights = trade.context_weights(None, punts)
    week_end = TODAY
    ctx = []
    row = live[live["team_key"] == me] if me else live.iloc[0:0]
    if not row.empty:
        r = row.iloc[0]
        sims = week_sims(model, live, c["sig"])
        mine = [s for s in sims if me in (s.team_a, s.team_b)]
        if mine:
            o = oriented(mine[0], live, me)
            weights = trade.context_weights(o["cat"], punts, floor=0.1)
            swing = [k for k, p in o["cat"].items() if 0.25 <= p <= 0.75 and k not in punts]
            ctx.append(ui.row(f"vs {e(NAMES.get(o['kb'], ''))}", "Your chance to win the week", pct(o["pa"])))
            ctx.append(ui.row("Swing categories", e(", ".join(swing) or "None, it's mostly decided")))
        if isinstance(r["week_end"], str) and r["week_end"]:
            week_end = date.fromisoformat(r["week_end"])
    if ctx:
        ui.group(ctx)
    elif me is None:
        ui.footnote("Set your team with the profile button and pickups get weighted toward the "
                    "categories still in play in your matchup.")

    games_left = nba_data.games_by_team(load_schedule(SEASON), TODAY, week_end)
    fa = load_free_agents(KEY)
    if fa.empty or c["vals"] is None:
        ui.footnote("No free agents or player stats yet.")
        return
    board = trade.streaming_board(fa, c["vals"].table, games_left, weights, c["vals"].replacement)
    board = board[board["games_left"] > 0]
    ui.section(f"Best adds through {week_end:%a %b %-d}")
    n = show_more("pick_n", len(board), 15)
    rows = []
    for _, p in board.head(n).iterrows():
        pos = str(p.get("eligible_positions", "")).replace(",", "/")
        flag = " · GTD" if str(p.get("status", "")).upper() in trade.QUESTIONABLE else ""
        rows.append(ui.row(
            e(p["name"]), e(f"{p.get('TEAM') or ''} · {pos} · {int(p['games_left'])} game{'s' if p['games_left'] != 1 else ''} left{flag}"),
            signed(p["stream_score"]), f"{signed(p['weighted_per_game'], 2)} /game",
            lead=ui.avatar(p["name"], p.get("PLAYER_ID"), photos),
            e1_class=ui.sign_class(p["stream_score"])))
    ui.group(rows)
    more_button("pick_n", n, len(board), 15)
    ui.footnote("Score = how much better than a waiver-level player each game is, times games left "
                "this week, tilted toward your swing categories.")


def _rankings(photos: bool):
    with st.container(horizontal=True, vertical_alignment="center", key="searchrow"):
        q = st.text_input("Search", placeholder="Search players", label_visibility="collapsed",
                          key="rank_q")
        with st.popover("", icon=":material/tune:", key="rank_filters"):
            window = st.radio("Stats", list(WINDOWS), key="rank_window",
                              help="Blended leans on last season until a player has ~15 games in.")
            who = st.segmented_control("Show", ["All", "Free agents", "Rostered"], default="All",
                                       required=True, key="rank_who")
            punts = (st.pills("Punt", punt_options(), selection_mode="multi", key="rank_punts") or []) \
                if punt_options() else []
            sort = "Value"
            if not SCORING.is_points:
                sort = st.segmented_control("Sort by", [SCORING.label, "Points"], default=SCORING.label,
                                            required=True, key="rank_sort",
                                            help="Fantasy points use Yahoo's default points scoring. "
                                                 f"This league is scored on {_scoring_words()}.")
    players = window_players(window)
    if players.empty:
        ui.footnote("No stats for this window yet. Try Blended or Last season.")
        return
    res = valuation(players, tuple(punts), META.num_teams, META.roster_size)
    table = res.table
    ros = matched_rosters(KEY, table)
    owner = dict(zip(ros["PLAYER_ID"], ros["team_key"])) if not ros.empty else {}
    table = table.assign(owner=table["PLAYER_ID"].map(owner))
    by_points = sort == "Points" or SCORING.is_points
    if by_points:
        table = table.assign(cat_rank=table["rank"], FPTS=fantasy_points(table))
        table = table.sort_values("FPTS", ascending=False).reset_index(drop=True)
        table["rank"] = range(1, len(table) + 1)
    if who == "Free agents":
        table = table[table["owner"].isna()]
    elif who == "Rostered":
        table = table[table["owner"].notna()]
    if q:
        table = table[table["PLAYER_NAME"].str.contains(q, case=False, regex=False)]
    sub = [window] + (["fantasy points"] if by_points else [f"punting {', '.join(punts)}"] if punts else [])
    ui.section(" · ".join(sub))
    n = show_more("rank_n", len(table), 25)
    rows = []
    for _, p in table.head(n).iterrows():
        own = NAMES.get(p["owner"], "Free agent") if p["owner"] == p["owner"] else "Free agent"
        if by_points:
            rows.append(ui.row(
                e(p["PLAYER_NAME"]), e(f"{p.get('TEAM', '')} · {own}"),
                f"{p['FPTS']:.1f}", e("FP/G" if SCORING.is_points else f"{SCORING.label} #{int(p['cat_rank'])}"),
                lead=ui.rank(int(p["rank"]))))
        else:
            rows.append(ui.row(
                e(p["PLAYER_NAME"]), e(f"{p.get('TEAM', '')} · {own}"),
                signed(p["value"], 2), e(_top_cats(p)), lead=ui.rank(int(p["rank"])),
                e1_class=ui.sign_class(p["value"])))
    if rows:
        ui.group(rows)
    else:
        ui.footnote("No players match.")
    more_button("rank_n", n, len(table), 25)
    if SCORING.is_points:
        w = SCORING.categories[0].weights
        ui.footnote("Fantasy points per game with this league's scoring: "
                    + ", ".join(f"{'TO' if c == 'TOV' else c.replace('FG3', '3P')} {v:g}" for c, v in w) + ".")
    elif by_points:
        ui.footnote("Fantasy points per game with Yahoo's default points scoring: PTS 1, REB 1.2, AST 1.5, "
                    "STL 3, BLK 3, TO −1. It ignores shooting percentages, so it's a volume view, not how this "
                    f"league is scored. The {SCORING.label} rank under each number shows the difference.")
    else:
        ui.footnote("Value per game, in z-scores against the players worth rostering in a "
                    f"{META.num_teams}-team league, weighted for head-to-head: categories that swing a lot week "
                    "to week (like steals and shooting percentages) count less than steady ones (like points "
                    "and rebounds). Shooting percentages count shot volume.")


def _roster_options(team_key: str, ros: pd.DataFrame, vals: pd.DataFrame) -> dict:
    if not ros.empty and team_key in set(ros["team_key"]):
        o = ros[(ros["team_key"] == team_key) & ros["PLAYER_ID"].notna()]
        return dict(zip(o["PLAYER_ID"], o["name"]))
    top = vals.head(400)
    return dict(zip(top["PLAYER_ID"], top["PLAYER_NAME"]))


def _load_trade(partner: str, give: list, get: list):
    st.session_state["give"] = give
    st.session_state["partner"] = partner
    st.session_state[f"get_{partner}"] = get


def _trade_hub(c: dict, me: str, ros: pd.DataFrame, res):
    if res.table.empty or ros.empty:
        return
    rates = c["ap"]["category_rates"]
    rz = roster_strength(ros, res.table)
    partners = hub.trade_partners(me, list(NAMES), rates, rz)
    ui.section("Best trade partners")
    rows = []
    for p in partners[:4]:
        need = f"Needs your {', '.join(p.they_need[:2])}" if p.they_need else "No clear need you cover"
        have = f"has {', '.join(p.they_have[:2])}" if p.they_have else "little you need"
        rows.append(ui.row(e(NAMES.get(p.team_key, "")), e(f"{need} · {have}"), f"{p.fit}",
                           "fit", lead=logo(p.team_key)))
    ui.group(rows)
    ui.footnote("Fit is how well your needs interlock: they're strong where you're weak and the other way around.")

    ideas = hub.suggest_trades(me, ros, res.table, res.replacement, rates, partners, NAMES)
    if not ideas:
        return
    ui.section("Suggested trades")
    for i, idea in enumerate(ideas):
        st.html(ui.idea_card(idea, NAMES.get(idea.partner, ""), logo(idea.partner),
                             hub.fairness(idea.give_mv, idea.get_mv, len(idea.give), len(idea.get))[1]))
        st.button("Open in trade builder", key=f"load_trade_{i}", icon=":material/swap_horiz:",
                  type="tertiary", on_click=_load_trade, args=(idea.partner, idea.give, idea.get))
    ui.footnote("Every 1-for-1 and 2-for-1 with each team, kept only if both sides are within 15% on trade "
                "value (in gray) and both teams improve on their own category needs. Trade value counts what a "
                "player is worth to a team built around him (Giannis in a punt-FT% build), discounts noisy H2H "
                "categories like steals and 3PT%, and pays a premium for stars, so the side getting the best "
                "player in a 2-for-1 never gets a discount.")


def page_trade():
    c = core()
    ap = c["ap"]
    me = my_team()
    title_bar("Trade")
    if me is None:
        ui.section("First, your team")
        team_picker("me_trade", "Your team")
        return
    punts = st.session_state.get("trade_punts") or []
    res = valuation(c["players"], tuple(punts), META.num_teams, META.roster_size)
    ros = matched_rosters(KEY, res.table)
    _trade_hub(c, me, ros, res)
    ui.section("Build your own")

    ui.section("You send")
    mine_opts = _roster_options(me, ros, res.table)
    give = st.multiselect("You send", list(mine_opts), format_func=lambda i: mine_opts.get(i, str(i)),
                          placeholder="Players from your roster", label_visibility="collapsed", key="give",
                          select_all=False, max_selections=5)
    ui.section("Trade partner")
    others = [k for k in NAMES if k != me]
    them = st.pills("Partner", others, format_func=NAMES.get, key="partner",
                    label_visibility="collapsed")
    if them is None:
        return
    ui.section("You receive")
    their_opts = _roster_options(them, ros, res.table)
    get = st.multiselect("You receive", list(their_opts), format_func=lambda i: their_opts.get(i, str(i)),
                         placeholder=f"Players from {NAMES[them]}", label_visibility="collapsed",
                         key=f"get_{them}", select_all=False, max_selections=5)
    if punt_options():
        with st.expander("Punting any categories?"):
            st.pills("Punts", punt_options(), selection_mode="multi", key="trade_punts",
                     label_visibility="collapsed")
    if not give and not get:
        return

    rates = ap["category_rates"]
    w_me = trade.context_weights(rates.loc[me] if me in rates.index else None, punts, floor=hub.NEED_FLOOR)
    w_them = trade.context_weights(rates.loc[them] if them in rates.index else None, floor=hub.NEED_FLOOR)
    mine = trade.evaluate_trade(res.table, give, get, res.replacement, w_me)
    theirs = trade.evaluate_trade(res.table, get, give, res.replacement, w_them)
    head, _, body = mine.verdict.partition(":")
    give_mv = hub.market_value(res.table, give, res.replacement)
    get_mv = hub.market_value(res.table, get, res.replacement)
    gap, fair_label = hub.fairness(give_mv, get_mv, len(give), len(get))
    if fair_label == "You overpay":
        if mine.weighted_delta > 0:
            head = "Ask for more"
        body = (f" It fits your categories, but you're giving up {abs(gap):.0%} more trade value. "
                "Ask them to add something." if mine.weighted_delta > 0 else
                f"{body}. You're also giving up {abs(gap):.0%} more trade value.")
    elif fair_label == "You win this one":
        body += f". It's lopsided in your favor by {gap:.0%} of trade value, so expect a no."
    elif mine.weighted_delta > 0 and theirs.weighted_delta > 0:
        body += ". Fair on overall value and they come out ahead too, so it should be an easy sell."
    st.html(
        '<div class="verdict">'
        f'<div class="h">{e(head)}</div><div class="b">{e(body.strip()[:1].upper() + body.strip()[1:])}</div>'
        '<div class="nums">'
        f'<div class="n"><div class="k">You</div><div class="v {ui.sign_class(mine.weighted_delta)}">'
        f'{signed(mine.weighted_delta)}</div></div>'
        f'<div class="n"><div class="k">{e(NAMES[them])}</div><div class="v {ui.sign_class(theirs.weighted_delta)}">'
        f'{signed(theirs.weighted_delta)}</div></div>'
        "</div>"
        f'<div class="mv">Trade value: you send <b>{give_mv:.1f}</b>, you get <b>{get_mv:.1f}</b> · '
        f'{e(fair_label)}</div></div>')
    ui.section("What changes for you, by category")
    chips = []
    for cat in cat_names():
        d = float(mine.table.at[cat, "delta"])
        off = mine.table.at[cat, "weight"] == 0
        chips.append(f'<div class="chip{" off" if off else ""}"><div class="k">{cat}</div>'
                     f'<div class="v {"" if off else ui.sign_class(d)}">{signed(d)}</div></div>')
    st.html('<div class="chips">' + "".join(chips) + "</div>")
    ui.footnote("Per-game z-score change. The headline numbers weight each category by how close "
                "that team is to 50/50 in it, and uneven trades are charged for the roster spot.")


# ======================================================================== navigation
if SCORING.weekly:
    PAGES = [
        st.Page(page_home, title="Home", icon=":material/home:", default=True),
        st.Page(page_week, title="This Week", icon=":material/sports_basketball:", url_path="week"),
        st.Page(page_standings, title="Standings", icon=":material/leaderboard:", url_path="standings"),
        st.Page(page_players, title="Players", icon=":material/person_search:", url_path="players"),
        st.Page(page_trade, title="Trade", icon=":material/swap_horiz:", url_path="trade"),
    ]
else:   # roto / season points: no weekly matchups, so no Home game plan or This Week
    PAGES = [
        st.Page(page_players, title="Players", icon=":material/person_search:", url_path="players",
                default=True),
        st.Page(page_standings, title="Standings", icon=":material/leaderboard:", url_path="standings"),
        st.Page(page_trade, title="Trade", icon=":material/swap_horiz:", url_path="trade"),
    ]
nav = st.navigation(PAGES, position="hidden")
ui.inject()

accounts.flush_cookie()
me = my_team()
qp = {"team": _short(me)} if me else {}
if CTX.kind == "user":
    qp["league"] = KEY
elif CTX.kind == "demo":
    qp["league"] = accounts.DEMO_KEY
qp = qp or None
if me:
    st.query_params["team"] = _short(me)
with st.container(horizontal=True, key="tabbar"):
    for i, p in enumerate(PAGES):
        with st.container(key=f"tab_{i}"):
            st.page_link(p, label=p.title, icon=p.icon, query_params=qp)
active = next((i for i, p in enumerate(PAGES) if p.title == nav.title), 0)
st.html(f"<style>.st-key-tab_{active} a[data-testid='stPageLink-NavLink']"
        "{color:var(--blue) !important}</style>")

try:
    nav.run()
finally:
    if _SPLASH is not None:
        _SPLASH.empty()
