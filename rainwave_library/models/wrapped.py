import datetime as dt
import sqlite3
from dataclasses import dataclass
from typing import TypedDict, cast

import fort

# Fulfilled request history starts in 2007.
FIRST_YEAR = 2007


def latest_released_year(today: dt.date) -> int:
    return today.year if today.month == 12 else today.year - 1


def profile_is_public(con: sqlite3.Connection, user_id: int, discord_id: str) -> bool:
    # Sharing belongs to this account link, even if the listener is later reassigned.
    row = con.execute(
        """
        select 1 from wrapped_public_profiles
        where rainwave_user_id = ? and discord_id = ?
        """,
        (user_id, discord_id),
    ).fetchone()
    return row is not None


def public_profile_links(
    con: sqlite3.Connection, discord_ids: set[str]
) -> dict[int, str]:
    rows = con.execute(
        "select rainwave_user_id, discord_id from wrapped_public_profiles"
    )
    return {
        row["rainwave_user_id"]: row["discord_id"]
        for row in rows
        if row["discord_id"] in discord_ids
    }


def public_profile_owners(db: fort.PostgresDatabase, links: dict[int, str]) -> set[str]:
    if not links:
        return set()
    # A listener may have changed owners since sharing was enabled.
    rows = db.q(
        """
        select user_id, discord_user_id from phpbb_users
        where user_id = any(%(user_ids)s) and user_id > 1 and user_type <> 2
        """,
        {"user_ids": list(links)},
    )
    return {
        links[row["user_id"]]
        for row in rows
        if links[row["user_id"]] == str(row["discord_user_id"])
    }


def set_profile_public(
    con: sqlite3.Connection, user_id: int, discord_id: str, *, public: bool
) -> None:
    with con:
        if public:
            # A new account link must not inherit the old owner's cached previews.
            con.execute(
                """
                delete from wrapped_public_profiles
                where rainwave_user_id = ? and discord_id <> ?
                """,
                (user_id, discord_id),
            )
            con.execute(
                """
                insert into wrapped_public_profiles (rainwave_user_id, discord_id)
                values (?, ?) on conflict (rainwave_user_id) do nothing
                """,
                (user_id, discord_id),
            )
        else:
            con.execute(
                """
                delete from wrapped_public_profiles
                where rainwave_user_id = ? and discord_id = ?
                """,
                (user_id, discord_id),
            )


def preview_get(con: sqlite3.Connection, user_id: int, year: int) -> bytes | None:
    row = con.execute(
        "select png from wrapped_previews where rainwave_user_id = ? and year = ?",
        (user_id, year),
    ).fetchone()
    return row["png"] if row else None


def preview_store(
    con: sqlite3.Connection, user_id: int, discord_id: str, year: int, png: bytes
) -> bytes | None:
    # Recheck sharing atomically after rendering, keeping the first completed PNG.
    with con:
        con.execute(
            """
            insert into wrapped_previews (rainwave_user_id, year, png)
            select rainwave_user_id, ?, ? from wrapped_public_profiles
            where rainwave_user_id = ? and discord_id = ?
            on conflict (rainwave_user_id, year) do nothing
            """,
            (year, png, user_id, discord_id),
        )
        if not profile_is_public(con, user_id, discord_id):
            return None
        return preview_get(con, user_id, year)


@dataclass(frozen=True)
class SuggestionStats:
    by_kind: dict[str, int]
    completed: int
    latest_completed: tuple[str, str] | None
    comments: int
    discussions: int

    @property
    def submitted(self) -> int:
        return sum(self.by_kind.values())


def suggestion_stats(
    con: sqlite3.Connection, discord_id: str | None, through: dt.date
) -> SuggestionStats:
    params = {
        "discord_id": discord_id or None,
        "start": through.replace(month=1, day=1).isoformat(),
        "through": through.isoformat(),
    }
    submissions = con.execute(
        """
        select kind, count(*) as total from suggestions
        where requester_discord_id = :discord_id and status <> 'draft'
            and date(requested_at) between :start and :through
        group by kind order by total desc, kind
        """,
        params,
    ).fetchall()
    completed = con.execute(
        """
        with owned as (
            select suggestion_id, status, resolved_at, title from suggestions
            where requester_discord_id = :discord_id
        ), completion_dates as (
            select suggestion_id, resolved_at as completed_at from owned
            where status = 'completed'
            union all
            select a.suggestion_id, a.created_at
            from owned join suggestion_activity a using (suggestion_id)
            where a.activity_type = 'updated-status' and a.new_value = 'completed'
        ), completed_in_year as (
            select suggestion_id, max(julianday(completed_at)) as last_completed
            from completion_dates where date(completed_at) between :start and :through
            group by suggestion_id
        )
        select suggestion_id, title, count(*) over () as total
        from completed_in_year join owned using (suggestion_id)
        order by last_completed desc, suggestion_id limit 1
        """,
        params,
    ).fetchone()
    comments = con.execute(
        """
        select count(*) as total, count(distinct suggestion_id) as discussions
        from suggestion_activity
        where actor_discord_id = :discord_id and activity_type = 'comment'
            and date(created_at) between :start and :through
        """,
        params,
    ).fetchone()
    return SuggestionStats(
        by_kind={row["kind"]: row["total"] for row in submissions},
        completed=completed["total"] if completed else 0,
        latest_completed=(completed["suggestion_id"], completed["title"])
        if completed
        else None,
        comments=comments["total"],
        discussions=comments["discussions"],
    )


class LinkedListener(TypedDict):
    user_id: int
    user_name: str


class Track(TypedDict):
    title: str
    album: str | None


class TrackHighlight(Track):
    value: int
    ties: int


class RatingHighlight(Track):
    user_rating: float
    site_rating: float


class CategoryHighlight(TypedDict):
    names: list[str]
    value: int


class Station(TypedDict):
    sid: int
    votes: int


class Wrapped(TypedDict):
    votes: int
    requests: int
    requested_tracks: int
    ratings: int
    tracks: dict[str, TrackHighlight]
    categories: dict[str, CategoryHighlight]
    stations: list[Station]
    median_wait: float | None
    streak_days: int
    streak_start: dt.date | None
    streak_end: dt.date | None
    hidden_gem: RatingHighlight | None
    five_star_count: int
    five_star_picks: list[Track]


def linked_listeners(
    db: fort.PostgresDatabase, discord_id: str
) -> list[LinkedListener]:
    rows = db.q(
        """
        select user_id, coalesce(radio_username, username) as user_name
        from phpbb_users
        where discord_user_id = %(discord_id)s and user_id > 1 and user_type <> 2
        order by user_id
        """,
        {"discord_id": discord_id},
    )
    return cast(list[LinkedListener], cast(object, rows))


def profile_owner(db: fort.PostgresDatabase, user_id: int) -> str | None:
    return db.q_val(
        """
        select discord_user_id from phpbb_users
        where user_id = %(user_id)s and user_id > 1 and user_type <> 2
        """,
        {"user_id": user_id},
    )


def listener_wrapped(
    db: fort.PostgresDatabase, user_id: int, through: dt.date
) -> Wrapped:
    next_day = through + dt.timedelta(days=1)
    params = {
        "user_id": user_id,
        "start": int(dt.datetime(through.year, 1, 1, tzinfo=dt.UTC).timestamp()),
        "end": int(dt.datetime.combine(next_day, dt.time(), dt.UTC).timestamp()),
    }
    row = db.q_one(
        """
        with votes as (
            select song_id, sid, vote_time from r4_vote_history
            where user_id = %(user_id)s
                and vote_time >= %(start)s and vote_time < %(end)s
            union all
            select song_id, null, vote_time from r4_vote_history_archived a
            where user_id = %(user_id)s
                and vote_time >= %(start)s and vote_time < %(end)s
                and not exists (
                    select 1 from r4_vote_history v where v.vote_id = a.vote_id
                )
        ), requests as (
            select song_id, request_fulfilled_at, request_wait_time
            from r4_request_history
            where user_id = %(user_id)s
                and request_fulfilled_at >= %(start)s and request_fulfilled_at < %(end)s
        ), ratings as (
            select song_id, song_rating_user, song_rated_at from r4_song_ratings
            where user_id = %(user_id)s and song_rating_user is not null
                and song_rated_at >= %(start)s and song_rated_at < %(end)s
        ), song_counts as (
            select 'vote' as kind, song_id, count(*) as n from votes
            where song_id is not null group by song_id
            union all
            select 'request', song_id, count(*) from requests
            where song_id is not null group by song_id
        ), category_counts as (
            select sc.kind, g.group_name, sum(sc.n) as n
            from song_counts sc
            join r4_song_group sg using (song_id)
            join r4_groups g using (group_id)
            where btrim(g.group_name) <> ''
            group by sc.kind, g.group_name
        ), top_categories as (
            select distinct on (kind) kind, n,
                array_agg(group_name order by group_name) as names
            from category_counts
            group by kind, n
            order by kind, n desc
        ), picks as (
            (select distinct on (kind) kind, song_id, n,
                count(*) over (partition by kind, n) as ties
             from song_counts order by kind, n desc, song_id)
            union all
            (select 'solo', sc.song_id, sc.n, 1 from song_counts sc
             where sc.kind = 'request' and not exists (
                 select 1 from r4_request_history other
                 where other.song_id = sc.song_id and other.user_id > 1
                     and other.user_id <> %(user_id)s
                     and other.request_fulfilled_at >= %(start)s
                     and other.request_fulfilled_at < %(end)s
             ) order by sc.n desc, sc.song_id limit 1)
            union all
            (select 'wait', song_id, request_wait_time, 1 from requests
             where request_wait_time >= 0 and song_id is not null
             order by request_wait_time desc, request_fulfilled_at, song_id limit 1)
        ), station_counts as (
            select sid, count(*) as votes from votes where sid is not null group by sid
        ), days as (
            select (to_timestamp(vote_time) at time zone 'UTC')::date as day from votes
            union
            select (to_timestamp(request_fulfilled_at) at time zone 'UTC')::date
            from requests
        ), streaks as (
            select day, day - (row_number() over (order by day))::int as run from days
        ), longest as (
            select min(day) as first_day, max(day) as last_day, count(*) as days
            from streaks group by run order by days desc, first_day limit 1
        ), five_star_picks as (
            select song_id, song_rated_at from ratings where song_rating_user = 5
            order by song_rated_at desc, song_id limit 3
        )
        select
            (select count(*) from votes) as votes,
            (select count(*) from requests) as requests,
            (select count(*) from song_counts where kind = 'request')
                as requested_tracks,
            (select count(*) from ratings) as ratings,
            coalesce((
                select jsonb_object_agg(p.kind, jsonb_build_object(
                    'title', coalesce(s.song_title, 'Track #' || p.song_id),
                    'album', a.album_name, 'value', p.n, 'ties', p.ties
                ))
                from picks p left join r4_songs s using (song_id)
                left join r4_albums a using (album_id)
            ), '{}') as tracks,
            coalesce((
                select jsonb_object_agg(kind, jsonb_build_object(
                    'names', names, 'value', n
                ))
                from top_categories
            ), '{}') as categories,
            coalesce((select jsonb_agg(st order by votes desc, sid)
                      from station_counts st), '[]') as stations,
            (select percentile_cont(0.5) within group (order by request_wait_time)
             from requests where request_wait_time >= 0) as median_wait,
            coalesce((select days from longest), 0) as streak_days,
            (select first_day from longest) as streak_start,
            (select last_day from longest) as streak_end,
            (
                select jsonb_build_object(
                    'title', coalesce(s.song_title, 'Track #' || r.song_id),
                    'album', a.album_name, 'user_rating', r.song_rating_user,
                    'site_rating', s.song_rating
                )
                from ratings r join r4_songs s using (song_id)
                left join r4_albums a using (album_id)
                where s.song_verified and r.song_rating_user >= 4
                    and s.song_rating_count >= 10 and s.song_rating > 0
                    and r.song_rating_user - s.song_rating >= 1
                order by r.song_rating_user - s.song_rating desc,
                    r.song_rating_user desc, s.song_rating_count desc, r.song_id
                limit 1
            ) as hidden_gem,
            (select count(*) from ratings where song_rating_user = 5)
                as five_star_count,
            coalesce((
                select jsonb_agg(jsonb_build_object(
                    'title', coalesce(s.song_title, 'Track #' || p.song_id),
                    'album', a.album_name
                ) order by p.song_rated_at desc, p.song_id)
                from five_star_picks p left join r4_songs s using (song_id)
                left join r4_albums a using (album_id)
            ), '[]') as five_star_picks
        """,
        params,
    )
    return cast(Wrapped, cast(object, row))
