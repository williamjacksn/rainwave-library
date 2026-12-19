import flask
import htpy

from rainwave_library.models.storage import User

from .common import _back_button, _base, _user_menu


def _user_identity(user: User) -> htpy.Element:
    return htpy.div(".align-items-center.d-flex.gap-2")[
        user.avatar_url
        and htpy.img(
            ".rounded-circle",
            alt="",
            height=32,
            loading="lazy",
            onerror="this.nextElementSibling.hidden = false; this.remove()",
            src=user.avatar_url,
            width=32,
        ),
        htpy.i(
            ".bi-person-circle.fs-2.lh-1.text-secondary",
            aria_hidden="true",
            hidden=bool(user.avatar_url),
        ),
        htpy.div(".text-nowrap")[
            htpy.div(".fw-semibold")[user.display_name or user.username or "—"],
            user.username
            and user.display_name
            and htpy.div(".small.text-secondary")[f"@{user.username}"],
        ],
    ]


def _timestamp(value: str) -> htpy.Element:
    return htpy.time(".text-nowrap", datetime=value, title=value)[
        value[:16].replace("T", " ")
    ]


def users_index(users: list[User], *, public_owners: set[str], query: str = "") -> str:
    rows = [
        htpy.tr[
            htpy.th(".fw-normal", scope="row")[_user_identity(user)],
            htpy.td[htpy.code(".text-nowrap.user-select-all")[user.discord_id]],
            htpy.td[
                htpy.span(".badge.text-bg-primary")["Staff"]
                if user.role == "staff"
                else "Member"
            ],
            htpy.td[
                htpy.span(".badge.text-bg-success")["Public"]
                if user.discord_id in public_owners
                else htpy.span(".text-nowrap.text-secondary")["Not public"]
            ],
            htpy.td[_timestamp(user.created_at)],
            htpy.td[_timestamp(user.updated_at)],
        ]
        for user in users
    ]
    if not rows:
        rows.append(
            htpy.tr[
                htpy.td(".py-4.text-center.text-secondary", colspan=6)[
                    "No users matched your search."
                    if query
                    else "No Library users yet."
                ]
            ]
        )
    content = [
        htpy.div(".g-1.pt-3.row")[
            _back_button(flask.url_for("index"), "Home"), _user_menu()
        ],
        htpy.div(".align-items-center.d-flex.flex-wrap.gap-3.pt-3")[
            htpy.h1(".mb-0.me-auto")["Library users"],
            htpy.form(".col-12.col-sm-auto.d-flex.gap-2", method="get", role="search")[
                htpy.input(
                    ".form-control",
                    aria_label="Search by display name, username, or Discord ID",
                    name="q",
                    placeholder="Name or Discord ID",
                    style="min-width: 0",
                    type="search",
                    value=query,
                ),
                htpy.button(".btn.btn-primary", type="submit")["Search"],
                query
                and htpy.a(".btn.btn-outline-secondary", href=flask.url_for("users"))[
                    "Clear"
                ],
            ],
        ],
        htpy.div(".pt-3.table-responsive")[
            htpy.table(".align-middle.table.table-hover.table-striped")[
                htpy.caption(".caption-top")[
                    f"{len(users):,} users" if len(users) != 1 else "1 user"
                ],
                htpy.thead[
                    htpy.tr[
                        htpy.th(scope="col")["User"],
                        htpy.th(scope="col")["Discord ID"],
                        htpy.th(scope="col")["Role"],
                        htpy.th(scope="col")["Wrapped"],
                        htpy.th(scope="col")["Created (UTC)"],
                        htpy.th(scope="col")["Updated (UTC)"],
                    ]
                ],
                htpy.tbody[rows],
            ]
        ],
    ]
    return str(_base(content, title="Library users · Rainwave Library"))
