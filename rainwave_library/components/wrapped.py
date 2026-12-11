import datetime as dt

import flask
import htpy

from rainwave_library.models.rainwave import channels
from rainwave_library.models.suggestions import Suggestion
from rainwave_library.models.wrapped import (
    FIRST_YEAR,
    LinkedListener,
    SuggestionStats,
    Track,
    Wrapped,
)

from .common import _back_button, _base, _user_menu


def _card(
    heading: str, icon: str, highlight: htpy.Node, detail: htpy.Node
) -> htpy.Element:
    return htpy.section(".wrapped-card")[
        htpy.h2[htpy.i(class_=f"bi-{icon}", aria_hidden="true"), heading],
        htpy.div(".wrapped-highlight")[highlight],
        htpy.div(".text-body-secondary")[detail],
    ]


def _track(track: Track) -> htpy.Node:
    return [
        track["title"],
        track["album"] and htpy.small(".d-block")[track["album"]],
    ]


def _count(n: int, singular: str, plural: str) -> str:
    return f"{n:,} {singular if n == 1 else plural}"


def _tie(ties: int) -> str:
    if ties == 1:
        return ""
    return f" Tied with {_count(ties - 1, 'other track', 'other tracks')}."


def _wait(seconds: float) -> str:
    minutes, secs = divmod(round(seconds), 60)
    hours, mins = divmod(minutes, 60)
    if hours:
        return f"{hours}h {mins}m {secs}s"
    return f"{mins}m {secs}s" if mins else f"{secs}s"


def _highlights(stats: Wrapped) -> list[htpy.Element]:
    cards = []
    tracks = stats["tracks"]
    if vote := tracks.get("vote"):
        n = vote["value"]
        cards.append(
            _card(
                "The song you backed",
                "music-note-beamed",
                _track(vote),
                f"You cast {_count(n, 'vote', 'votes')} for this song."
                + _tie(vote["ties"]),
            )
        )

    if stations := stats["stations"]:
        top = stations[0]["votes"]
        leaders = [
            channels.get(s["sid"], f"Station {s['sid']}")
            for s in stations
            if s["votes"] == top
        ]
        known = sum(s["votes"] for s in stations)
        share = f"{top / known:.0%}"
        votes = (
            "your votes" if known == stats["votes"] else "votes with a known station"
        )
        detail = f"{share} of {votes} went to {leaders[0]}."
        if len(leaders) > 1:
            detail = f"Each station received {share} of {votes}."
        elif len(stations) > 1:
            runner = stations[1]
            name = channels.get(runner["sid"], f"Station {runner['sid']}")
            detail += (
                f" Next was {name} with {_count(runner['votes'], 'vote', 'votes')}."
            )
        cards.append(
            _card(
                "Your home station" if len(leaders) == 1 else "Your top stations",
                "broadcast",
                " · ".join(leaders),
                detail,
            )
        )

    if solo := tracks.get("solo"):
        cards.append(
            _card(
                "Only you requested this",
                "vinyl",
                _track(solo),
                "Only your account had a fulfilled request for this song this year.",
            )
        )
    if request := tracks.get("request"):
        n = request["value"]
        if n > 1:
            cards.append(
                _card(
                    "Your signature request",
                    "repeat",
                    _track(request),
                    f"{n:,} fulfilled requests." + _tie(request["ties"]),
                )
            )
        else:
            cards.append(
                _card(
                    "Your request collection",
                    "collection",
                    _count(
                        stats["requested_tracks"], "distinct track", "distinct tracks"
                    ),
                    "Every fulfilled request was for a different song.",
                )
            )
    if wait := tracks.get("wait"):
        median = stats["median_wait"]
        cards.append(
            _card(
                "Worth the wait",
                "hourglass-split",
                _track(wait),
                f"Your longest wait was {_wait(wait['value'])}."
                + (
                    f" Your median wait was {_wait(median)}."
                    if median is not None
                    else ""
                ),
            )
        )

    first, last = stats["streak_start"], stats["streak_end"]
    if first and last:
        dates = first.strftime("%b %d")
        if first != last:
            dates += f" to {last:%b %d}"
        cards.append(
            _card(
                "Your longest streak",
                "calendar-check",
                _count(stats["streak_days"], "day", "days"),
                f"{dates} · You voted or had a request fulfilled each day.",
            )
        )
    if stats["five_star_count"]:
        cards.append(
            _card(
                "Five-star picks",
                "star",
                _count(stats["five_star_count"], "track", "tracks"),
                [
                    htpy.p(".mb-2")[
                        "Songs you rated this year that still have five stars. "
                        "Most recent picks first."
                    ],
                    htpy.ul(".list-unstyled.mb-0")[
                        [htpy.li(".mb-1")[_track(t)] for t in stats["five_star_picks"]]
                    ],
                ],
            )
        )
    return cards


def _suggestion_highlights(stats: SuggestionStats) -> list[htpy.Element]:
    cards = []
    if stats.submitted:
        cards.append(
            _card(
                "Your music suggestions",
                "music-note-list",
                _count(stats.submitted, "submission", "submissions"),
                htpy.ul(".list-unstyled.mb-0")[
                    [
                        htpy.li[f"{Suggestion.kind_labels[kind]} · {n:,}"]
                        for kind, n in stats.by_kind.items()
                    ]
                ],
            )
        )
    if stats.latest_completed:
        suggestion_id, title = stats.latest_completed
        cards.append(
            _card(
                "Your suggestions marked complete",
                "check-circle",
                _count(stats.completed, "suggestion", "suggestions"),
                [
                    htpy.span(".d-block")["Most recently completed"],
                    htpy.a(
                        href=flask.url_for(
                            "suggestion_page", suggestion_id=suggestion_id
                        )
                    )[title],
                ],
            )
        )
    if stats.comments:
        discussions = _count(stats.discussions, "suggestion", "suggestions")
        cards.append(
            _card(
                "Suggestion discussions",
                "chat-dots",
                _count(stats.comments, "comment", "comments"),
                f"You commented on {discussions}.",
            )
        )
    return cards


def wrapped_page(
    latest_year: int,
    through: dt.date,
    listeners: list[LinkedListener],
    selected: LinkedListener | None,
    stats: Wrapped | None,
    suggestions: SuggestionStats,
) -> str:
    year = through.year
    display_name = flask.g.discord_display_name
    account = selected["user_id"] if selected and len(listeners) > 1 else None
    controls = htpy.div(".align-items-end.d-flex.flex-wrap.gap-2.my-3")[
        htpy.nav(".dropdown", aria_label="Recap year")[
            htpy.button(
                ".btn.btn-outline-secondary.dropdown-toggle",
                type="button",
                data_bs_toggle="dropdown",
                aria_expanded="false",
            )[str(year)],
            htpy.ul(".dropdown-menu.overflow-auto", style="max-height: 50vh")[
                [
                    htpy.li[
                        htpy.a(
                            class_=["dropdown-item", {"active": y == year}],
                            aria_current="page" if y == year else None,
                            href=flask.url_for("wrapped", year=y, account=account),
                        )[str(y)]
                    ]
                    for y in range(latest_year, FIRST_YEAR - 1, -1)
                ]
            ],
        ],
        len(listeners) > 1
        and htpy.form(
            ".align-items-end.d-flex.flex-wrap.gap-2",
            action=flask.url_for("wrapped", year=year),
            method="get",
        )[
            htpy.div[
                htpy.label(".form-label", for_="wrapped-account")["Rainwave account"],
                htpy.select(
                    "#wrapped-account.form-select", name="account", required=True
                )[
                    htpy.option(value="", selected=selected is None, disabled=True)[
                        "Choose an account"
                    ],
                    [
                        htpy.option(value=u["user_id"], selected=u == selected)[
                            f"{u['user_name']} (#{u['user_id']})"
                        ]
                        for u in listeners
                    ],
                ],
            ],
            htpy.button(".btn.btn-primary", type="submit")["Show recap"],
        ],
    ]
    totals = []
    cards = []
    if stats is not None:
        totals.extend(
            (
                ("Votes cast", stats["votes"]),
                ("Fulfilled requests", stats["requests"]),
                ("Songs rated", stats["ratings"]),
            )
        )
        cards.extend(_highlights(stats))
    totals.append(("Suggestions submitted", suggestions.submitted))
    cards.extend(_suggestion_highlights(suggestions))

    notice = None
    if not listeners:
        notice = (
            "Your Discord account has no linked Rainwave listener. "
            "Ask Rainwave staff to check your account link to see your radio stats."
        )
    elif selected is None:
        notice = "Choose a Rainwave account to see its votes, requests, and ratings."
    elif not cards and not any(value for _, value in totals):
        notice = f"No radio or music suggestion activity recorded for {year}."

    return str(
        _base(
            htpy.main(".wrapped-page.mx-auto.pb-4")[
                htpy.div(".g-1.pt-3.pb-3.row")[
                    _back_button(flask.url_for("index"), "Home"), _user_menu()
                ],
                htpy.header(".wrapped-cover")[
                    htpy.div[
                        htpy.h1["Rainwave Wrapped ", htpy.span[str(year)]],
                        htpy.p(".mb-0")[
                            display_name and f"{display_name} · ",
                            f"Jan 1 to {through:%b %d, %Y} UTC",
                        ],
                    ],
                    htpy.dl(".wrapped-totals")[
                        [
                            htpy.div[htpy.dt[label], htpy.dd[f"{value:,}"]]
                            for label, value in totals
                        ],
                    ],
                ],
                controls,
                notice and htpy.p[notice],
                cards and htpy.div(".wrapped-grid")[cards],
            ]
        )
    )
