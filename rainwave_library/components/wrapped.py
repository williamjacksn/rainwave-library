import datetime as dt
import unicodedata

import flask
import htpy
import markupsafe

from rainwave_library.models.rainwave import channel_colors, channels
from rainwave_library.models.suggestions import Suggestion
from rainwave_library.models.wrapped import (
    FIRST_YEAR,
    CategoryHighlight,
    LinkedListener,
    SuggestionStats,
    Track,
    Wrapped,
)

from .common import _back_button, _base, _user_menu

PREVIEW_SIZE = (1200, 630)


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


def _vote_share(share: float) -> str:
    if share < 0.001:
        return "<0.1%"
    if 0.999 < share < 1:
        return ">99.9%"
    return f"{share:.1%}".replace(".0%", "%")


def _station_card(stats: Wrapped, possessive: str, determiner: str) -> htpy.Element:
    stations = stats["stations"]
    known = sum(station["votes"] for station in stations)
    top = stations[0]["votes"]
    leaders = []
    rows = []
    for station in stations:
        sid = station["sid"]
        name = channels.get(sid, f"Station {sid}")
        votes = station["votes"]
        share = votes / known
        bar_style = f"width: {share:.5%}"
        if colors := channel_colors.get(sid):
            bar_style += f"; background-color: {colors[0]}"
        if votes == top:
            leaders.append(name)
        rows.append(
            htpy.tr[
                htpy.th(".fw-normal.text-body", scope="row")[name],
                htpy.td(".w-100", aria_hidden="true")[
                    htpy.div(".wrapped-bar")[htpy.div(style=bar_style)]
                ],
                htpy.td[f"{votes:,}"],
                htpy.td(".fw-semibold.text-body")[_vote_share(share)],
            ]
        )

    vote_label = (
        f"{determiner} votes"
        if known == stats["votes"]
        else "votes with a known station"
    )
    summary = f"{_vote_share(top / known)} of {vote_label}"
    if len(leaders) > 1:
        summary += " each"
    return _card(
        f"{possessive} home station"
        if len(leaders) == 1
        else f"{possessive} top stations",
        "broadcast",
        " · ".join(leaders),
        [
            summary,
            htpy.table(".wrapped-stations.mt-3.small", aria_label="Votes by station")[
                htpy.thead[
                    htpy.tr[
                        htpy.th(colspan=2, scope="col")["Station"],
                        htpy.th(scope="col")["Votes"],
                        htpy.th(scope="col")["Share"],
                    ]
                ],
                htpy.tbody[rows],
            ],
        ],
    )


def _category_cards(
    categories: dict[str, CategoryHighlight], possessive: str
) -> list[htpy.Element]:
    cards = []
    for kind, unit, icon in (
        ("vote", "vote", "hand-thumbs-up"),
        ("request", "fulfilled request", "music-note-list"),
    ):
        if not (top := categories.get(kind)):
            continue
        names = top["names"]
        label = "top category" if len(names) == 1 else "top categories"
        detail = _count(top["value"], unit, f"{unit}s")
        if len(names) > 1:
            detail += " each"
        if len(names) > 3:
            others = _count(len(names) - 3, "other category", "other categories")
            detail += f". Tied with {others}."
        cards.append(
            _card(
                f"{possessive} {label} by {kind}s",
                icon,
                " · ".join(names[:3]),
                detail,
            )
        )
    return cards


def _highlights(stats: Wrapped, owner_name: str | None) -> list[htpy.Element]:
    subject = owner_name or "you"
    possessive = f"{owner_name}'s" if owner_name else "Your"
    pronoun = "They" if owner_name else "You"
    determiner = "their" if owner_name else "your"
    cards = []
    tracks = stats["tracks"]
    if vote := tracks.get("vote"):
        n = vote["value"]
        cards.append(
            _card(
                f"The song {subject} backed",
                "music-note-beamed",
                _track(vote),
                f"{pronoun} cast {_count(n, 'vote', 'votes')} for this song."
                + _tie(vote["ties"]),
            )
        )

    if stats["stations"]:
        cards.append(_station_card(stats, possessive, determiner))

    cards.extend(_category_cards(stats["categories"], possessive))

    if solo := tracks.get("solo"):
        cards.append(
            _card(
                f"Only {subject} requested this",
                "vinyl",
                _track(solo),
                f"Only {determiner} account had a fulfilled request "
                "for this song this year.",
            )
        )
    if request := tracks.get("request"):
        n = request["value"]
        if n > 1:
            cards.append(
                _card(
                    f"{possessive} signature request",
                    "repeat",
                    _track(request),
                    f"{n:,} fulfilled requests." + _tie(request["ties"]),
                )
            )
        else:
            cards.append(
                _card(
                    f"{possessive} request collection",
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
                f"{possessive} longest wait was {_wait(wait['value'])}."
                + (
                    f" {determiner.capitalize()} median wait was {_wait(median)}."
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
                f"{possessive} longest streak",
                "calendar-check",
                _count(stats["streak_days"], "day", "days"),
                f"{dates} · {pronoun} voted or had a request fulfilled each day.",
            )
        )
    if gem := stats["hidden_gem"]:
        rating = gem["user_rating"]
        site = round(gem["site_rating"], 2)
        cards.append(
            _card(
                f"{possessive} hidden gem",
                "gem",
                _track(gem),
                f"{pronoun} gave it {rating:g} stars, "
                f"{rating - site:g} above Rainwave's current rating of {site:g}.",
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
                        f"Songs {subject} rated this year that still have five stars. "
                        "Most recent picks first."
                    ],
                    htpy.ul(".list-unstyled.mb-0")[
                        [htpy.li(".mb-1")[_track(t)] for t in stats["five_star_picks"]]
                    ],
                ],
            )
        )
    return cards


def _suggestion_highlights(
    stats: SuggestionStats, owner_name: str | None
) -> list[htpy.Element]:
    possessive = f"{owner_name}'s" if owner_name else "Your"
    cards = []
    if stats.submitted:
        cards.append(
            _card(
                f"{possessive} music suggestions",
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
                f"{possessive} suggestions marked complete",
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
                f"{owner_name or 'You'} commented on {discussions}.",
            )
        )
    return cards


def _navigation() -> htpy.Element:
    return htpy.div(".g-1.pt-3.pb-3.row")[
        _back_button(flask.url_for("index"), "Home"),
        "role" in flask.session and _user_menu(),
    ]


def _cover(year: int, *content: htpy.Node) -> htpy.Element:
    return htpy.header(".wrapped-cover")[
        htpy.h1["Rainwave Wrapped ", htpy.span[str(year)]],
        content,
    ]


def wrapped_unavailable(year: int, viewer_listeners: list[LinkedListener]) -> str:
    return str(
        _base(
            htpy.main(".wrapped-page.mx-auto.pb-4")[
                _navigation(),
                _cover(
                    year,
                    htpy.p(".fs-5.mb-0")[
                        "This Rainwave Wrapped profile is not publicly available."
                    ],
                ),
                "role" in flask.session
                and htpy.div(".d-flex.my-3")[_viewer_recap(viewer_listeners, year)],
            ]
        )
    )


def _year_menu(user_id: int | None, year: int, latest_year: int) -> htpy.Element:
    years = range(latest_year, FIRST_YEAR - 1, -1)
    if user_id is None:
        return htpy.form(
            ".d-flex.gap-2", method="post", action=flask.url_for("wrapped")
        )[
            htpy.select(".form-select", name="year", aria_label="Recap year")[
                [htpy.option(value=y, selected=y == year)[str(y)] for y in years]
            ],
            htpy.button(".btn.btn-outline-secondary", type="submit")["Show"],
        ]
    return htpy.nav(".dropdown", aria_label="Recap year")[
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
                        href=flask.url_for("wrapped_profile", user_id=user_id, year=y),
                    )[str(y)]
                ]
                for y in years
            ]
        ],
    ]


def _account_menu(
    listeners: list[LinkedListener], user_id: int, year: int
) -> htpy.Element:
    return htpy.nav(".dropdown", aria_label="Rainwave account")[
        htpy.button(
            ".btn.btn-outline-secondary.dropdown-toggle",
            type="button",
            data_bs_toggle="dropdown",
            aria_expanded="false",
        )[f"Account #{user_id}"],
        htpy.ul(".dropdown-menu")[
            [
                htpy.li[
                    htpy.a(
                        class_=["dropdown-item", {"active": u["user_id"] == user_id}],
                        href=flask.url_for(
                            "wrapped_profile", user_id=u["user_id"], year=year
                        ),
                    )[f"{u['user_name']} (#{u['user_id']})"]
                ]
                for u in listeners
            ]
        ],
    ]


def _viewer_recap(listeners: list[LinkedListener], year: int) -> htpy.Element:
    label = "View your Wrapped"
    if listeners:
        return htpy.a(
            ".btn.btn-primary.ms-auto",
            href=flask.url_for(
                "wrapped_profile", user_id=listeners[0]["user_id"], year=year
            ),
        )[label]
    return htpy.form(".ms-auto", action=flask.url_for("wrapped"), method="post")[
        htpy.input(type="hidden", name="year", value=year),
        htpy.button(".btn.btn-primary", type="submit")[label],
    ]


def _sharing(
    user_id: int, year: int, token: str, public_url: str | None
) -> htpy.Element:
    if public_url:
        label = "Make private"
        title = "Make your Wrapped private"
        confirmation = (
            "All your Rainwave Wrapped pages will become private. "
            "You can make them public again at any time. Do you want to continue?"
        )
        content = [
            htpy.button(
                "#copy-wrapped.btn.btn-outline-secondary",
                type="button",
                data_url=public_url,
                aria_live="polite",
            )[
                htpy.i(".bi-copy.me-1", aria_hidden="true"),
                htpy.span["Copy link"],
            ],
            htpy.script[
                markupsafe.Markup("""
                const copyButton = document.getElementById("copy-wrapped");
                const copyLabel = copyButton.querySelector("span");
                let resetCopyLabel;
                copyButton.addEventListener("click", async () => {
                    try {
                        await navigator.clipboard.writeText(copyButton.dataset.url);
                        copyLabel.textContent = "Copied";
                    } catch {
                        copyLabel.textContent = "Copy from the address bar";
                    }
                    clearTimeout(resetCopyLabel);
                    resetCopyLabel = setTimeout(() => {
                        copyLabel.textContent = "Copy link";
                    }, 2500);
                });
            """)
            ],
        ]
    else:
        label = "Make public"
        title = "Make your Wrapped public"
        confirmation = (
            "All your past and future Rainwave Wrapped pages will be public. "
            "You can make them private again at any time. Do you want to continue?"
        )
        content = []
    return htpy.div(".align-items-center.d-flex.flex-wrap.gap-2.ms-auto")[
        content,
        htpy.button(
            ".btn.btn-outline-secondary" if public_url else ".btn.btn-primary",
            type="button",
            data_bs_toggle="modal",
            data_bs_target="#wrapped-visibility",
        )[
            htpy.i(
                ".bi-lock.me-1" if public_url else ".bi-unlock.me-1", aria_hidden="true"
            ),
            label,
        ],
        htpy.div(
            "#wrapped-visibility.modal.fade",
            tabindex="-1",
            aria_hidden="true",
            aria_labelledby="wrapped-visibility-title",
            aria_describedby="wrapped-visibility-message",
        )[
            htpy.div(".modal-dialog.modal-dialog-centered")[
                htpy.form(
                    ".modal-content",
                    method="post",
                    action=flask.url_for("wrapped_profile", user_id=user_id, year=year),
                )[
                    htpy.input(type="hidden", name="csrf_token", value=token),
                    htpy.div(".modal-header")[
                        htpy.h2("#wrapped-visibility-title.modal-title.fs-5")[title],
                        htpy.button(
                            ".btn-close",
                            type="button",
                            data_bs_dismiss="modal",
                            aria_label="Close",
                        ),
                    ],
                    htpy.div("#wrapped-visibility-message.modal-body")[confirmation],
                    htpy.div(".modal-footer")[
                        htpy.button(
                            ".btn.btn-secondary", type="button", data_bs_dismiss="modal"
                        )["Cancel"],
                        htpy.button(
                            ".btn.btn-primary",
                            type="submit",
                            name="visibility",
                            value="private" if public_url else "public",
                        )[label],
                    ],
                ]
            ]
        ],
    ]


def _preview_title(display_name: str | None, year: int) -> str:
    recap = f"Rainwave Wrapped {year}"
    name = " ".join((display_name or "").split())
    if not name:
        return recap

    # Discord trims titles at 70 UTF-8 bytes. Keep the year and whole emoji.
    title = f"{name}'s {recap}"
    if len(title.encode()) <= 70:
        return title
    suffix = f"… · {recap}"
    remaining = 70 - len(suffix.encode())
    shortened = ""
    for cluster in unicodedata.iter_graphemes(name):
        text = str(cluster)
        remaining -= len(text.encode())
        if remaining < 0:
            break
        shortened += text
    return shortened.rstrip() + suffix if shortened else recap


def _preview_metadata(
    title: str,
    public_url: str,
    stats: Wrapped,
    suggestions: SuggestionStats,
) -> htpy.Node:
    counts = (
        (stats["votes"], "vote", "votes"),
        (stats["requests"], "fulfilled request", "fulfilled requests"),
        (stats["ratings"], "song rated", "songs rated"),
        (suggestions.submitted, "music suggestion", "music suggestions"),
    )
    description = (
        " · ".join(_count(n, singular, plural) for n, singular, plural in counts if n)
        or "A year of video game music on Rainwave."
    )
    image = f"{public_url}/preview.png"
    width, height = PREVIEW_SIZE
    image_alt = f"{title} — {description}"

    return [
        htpy.link(rel="canonical", href=public_url),
        htpy.meta(name="description", content=description),
        htpy.meta(name="theme-color", content="#ff7733"),
        htpy.meta(property="og:site_name", content="Rainwave Library"),
        htpy.meta(property="og:type", content="website"),
        htpy.meta(property="og:url", content=public_url),
        htpy.meta(property="og:title", content=title),
        htpy.meta(property="og:description", content=description),
        htpy.meta(property="og:image", content=image),
        htpy.meta(property="og:image:type", content="image/png"),
        htpy.meta(property="og:image:width", content=width),
        htpy.meta(property="og:image:height", content=height),
        htpy.meta(property="og:image:alt", content=image_alt),
        htpy.meta(name="twitter:card", content="summary_large_image"),
        htpy.meta(name="twitter:title", content=title),
        htpy.meta(name="twitter:description", content=description),
        htpy.meta(name="twitter:image", content=image),
        htpy.meta(name="twitter:image:width", content=width),
        htpy.meta(name="twitter:image:height", content=height),
        htpy.meta(name="twitter:image:alt", content=image_alt),
    ]


def cover_dates(through: dt.date) -> str:
    return f"Jan 1 to {through:%b %d, %Y} UTC"


def cover_totals(
    stats: Wrapped | None, suggestions: SuggestionStats
) -> list[tuple[str, int]]:
    totals = []
    if stats is not None:
        totals.extend(
            (
                ("Votes cast", stats["votes"]),
                ("Fulfilled requests", stats["requests"]),
                ("Songs rated", stats["ratings"]),
            )
        )
    totals.append(("Suggestions submitted", suggestions.submitted))
    return totals


def wrapped_page(
    latest_year: int,
    through: dt.date,
    stats: Wrapped | None,
    suggestions: SuggestionStats,
    *,
    display_name: str | None,
    is_owner: bool,
    avatar_url: str | None = None,
    user_id: int | None = None,
    viewer_listeners: list[LinkedListener] | None = None,
    share_token: str | None = None,
    public_url: str | None = None,
) -> str:
    year = through.year
    controls = htpy.div(".align-items-center.d-flex.flex-wrap.gap-2.my-3")[
        _year_menu(user_id, year, latest_year),
        is_owner
        and user_id is not None
        and viewer_listeners is not None
        and len(viewer_listeners) > 1
        and _account_menu(viewer_listeners, user_id, year),
        not is_owner
        and "role" in flask.session
        and _viewer_recap(viewer_listeners or [], year),
        user_id is not None
        and share_token
        and _sharing(user_id, year, share_token, public_url),
    ]
    totals = cover_totals(stats, suggestions)
    cards = []
    owner_name = None if is_owner else display_name
    title = None
    preview = None
    if stats is not None:
        if public_url:
            title = _preview_title(display_name, year)
            preview = _preview_metadata(title, public_url, stats, suggestions)
        cards.extend(_highlights(stats, owner_name))
    cards.extend(_suggestion_highlights(suggestions, owner_name))

    notice = None
    if user_id is None:
        notice = (
            "Your Discord account has no linked Rainwave listener. "
            "Ask Rainwave staff to check your account link to see your radio stats."
        )
    elif not cards and not any(value for _, value in totals):
        notice = f"No radio or music suggestion activity recorded for {year}."

    return str(
        _base(
            htpy.main(".wrapped-page.mx-auto.pb-4")[
                _navigation(),
                _cover(
                    year,
                    htpy.div(".align-items-center.d-flex.gap-3.mt-4")[
                        htpy.img(
                            ".flex-shrink-0.rounded-circle",
                            alt=f"Avatar for {display_name}",
                            height=80,
                            src=avatar_url,
                            width=80,
                        )
                        if avatar_url
                        else htpy.i(".bi-person-circle.display-1", aria_hidden="true"),
                        htpy.div(".text-break")[
                            htpy.div(".fs-4.fw-semibold")[display_name],
                            htpy.p(".mb-0")[cover_dates(through)],
                        ],
                    ],
                    htpy.dl(".wrapped-totals")[
                        [
                            htpy.div[htpy.dt[label], htpy.dd[f"{value:,}"]]
                            for label, value in totals
                        ],
                    ],
                ),
                controls,
                notice and htpy.p[notice],
                cards and htpy.div(".wrapped-grid")[cards],
            ],
            title=title,
            extra_head=preview,
        )
    )
