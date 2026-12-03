from datetime import UTC, date, datetime, time, timedelta
from typing import Literal, TypedDict
from uuid import uuid4
from zoneinfo import ZoneInfo


class Reminder(TypedDict):
    method: str
    minutes: int


Visibility = Literal["default", "public", "private", "confidential"]
Transparency = Literal["opaque", "transparent"]
Conference = Literal["create", "remove"]
ResponseStatus = Literal["accepted", "tentative", "declined", "needsAction"]
CALENDAR_MANAGEMENT = frozenset(
    {
        "calendar_create_calendar",
        "calendar_update_calendar",
        "calendar_delete_calendar",
        "calendar_subscribe",
        "calendar_unsubscribe",
        "calendar_update_subscription",
    }
)


def bounded(value, zone):
    if len(value) == 10:
        return datetime.combine(date.fromisoformat(value), time.min, tzinfo=zone)
    moment = datetime.fromisoformat(value)
    return moment if moment.tzinfo else moment.replace(tzinfo=zone)


def event_time(value, zone):
    if len(value) == 10:
        return {"date": date.fromisoformat(value).isoformat()}
    return {"dateTime": bounded(value, zone).isoformat(), "timeZone": zone.key}


class Calendar:
    def __init__(self, google, default_id, zone):
        self.google, self.default_id, self.zone = google, default_id, ZoneInfo(zone)

    def api(self):
        return self.google.service("calendar", "v3")

    def management_api(self):
        return self.google.service("calendar", "v3", scope_api="calendar-management")

    def calendar_list(self, page_token: str = "", show_hidden: bool = False):
        """List accessible calendars."""
        return (
            self.api()
            .calendarList()
            .list(
                maxResults=100,
                showHidden=show_hidden,
                **({"pageToken": page_token} if page_token else {}),
            )
            .execute()
        )

    def _events(self, start, end, calendar_id, query="", limit=50, page_token=""):
        args = {
            "calendarId": calendar_id or self.default_id,
            "singleEvents": True,
            "orderBy": "startTime",
            "maxResults": min(max(1, limit), 250),
        }
        if start:
            args["timeMin"] = bounded(start, self.zone).isoformat()
        if end:
            args["timeMax"] = bounded(end, self.zone).isoformat()
        if query:
            args["q"] = query
        if page_token:
            args["pageToken"] = page_token
        return self.api().events().list(**args).execute()

    def calendar_get_events(
        self,
        start: str,
        end: str,
        calendar_id: str = "",
        limit: int = 50,
        page_token: str = "",
    ):
        """List events within the ISO 8601 range [start, end), including recurring instances."""
        return self._events(start, end, calendar_id, limit=limit, page_token=page_token)

    def calendar_search(
        self,
        query: str,
        start: str = "",
        end: str = "",
        calendar_id: str = "",
        limit: int = 50,
        page_token: str = "",
    ):
        """Search Google Calendar events with optional ISO 8601 bounds."""
        return self._events(start, end, calendar_id, query, limit, page_token)

    def calendar_get_event(self, event_id: str, calendar_id: str = ""):
        """Get an event or specific recurring instance by ID."""
        return (
            self.api()
            .events()
            .get(calendarId=calendar_id or self.default_id, eventId=event_id)
            .execute()
        )

    def calendar_list_colors(self):
        """List Google Calendar's separate event and calendar color palettes."""
        return self.api().colors().get().execute()

    def calendar_create_calendar(
        self,
        summary: str,
        description: str = "",
        timezone_name: str = "",
    ):
        """Create a secondary Google calendar owned by the authenticated account."""
        body = self.calendar_details_body(
            summary, description, timezone_name or self.zone.key
        )
        return self.management_api().calendars().insert(body=body).execute()

    @staticmethod
    def calendar_details_body(summary=None, description=None, timezone_name=None):
        body = {}
        if summary is not None:
            if not summary.strip():
                raise ValueError("Provide a non-empty calendar name.")
            body["summary"] = summary
        if description is not None:
            body["description"] = description
        if timezone_name is not None:
            body["timeZone"] = ZoneInfo(timezone_name).key
        if not body:
            raise ValueError("Provide at least one calendar setting to update.")
        return body

    def calendar_update_calendar(
        self,
        calendar_id: str,
        summary: str | None = None,
        description: str | None = None,
        timezone_name: str | None = None,
    ):
        """Update a calendar's shared name, description or time zone."""
        current = self.get_calendar_entry(calendar_id)
        body = self.calendar_details_body(summary, description, timezone_name)
        return self.change_calendar("update", current, body)

    def calendar_delete_calendar(self, calendar_id: str):
        """Permanently delete an owned secondary calendar and its events."""
        return self.change_calendar("delete", self.get_calendar_entry(calendar_id))

    def calendar_subscribe(self, calendar_id: str):
        """Add a calendar the owner can already access to their calendar list."""
        return (
            self.management_api()
            .calendarList()
            .insert(body={"id": calendar_id})
            .execute()
        )

    def calendar_unsubscribe(self, calendar_id: str):
        """Remove a calendar from the owner's list while preserving the calendar."""
        return self.change_calendar("unsubscribe", self.get_calendar_entry(calendar_id))

    def calendar_update_subscription(
        self,
        calendar_id: str,
        display_name: str | None = None,
        color_id: str | None = None,
        shown: bool | None = None,
        hidden: bool | None = None,
        default_reminders: list[Reminder] | None = None,
    ):
        """Change personal display name, color, visibility or default reminders for a calendar."""
        current = self.get_calendar_entry(calendar_id)
        body = self.subscription_fields(
            display_name, color_id, shown, hidden, default_reminders
        )
        return self.change_calendar("settings", current, body)

    def subscription_fields(
        self,
        display_name=None,
        color_id=None,
        shown=None,
        hidden=None,
        default_reminders=None,
    ):
        body = {
            key: value
            for key, value in (
                ("summaryOverride", display_name),
                ("selected", shown),
                ("hidden", hidden),
            )
            if value is not None
        }
        if color_id is not None:
            color = self._color(color_id, maximum=24)
            body["colorId"] = None if color == "default" else color
        if default_reminders is not None:
            body["defaultReminders"] = self._reminders(default_reminders)["overrides"]
        if not body:
            raise ValueError(
                "Provide at least one personal calendar setting to update."
            )
        return body

    def get_calendar_entry(self, calendar_id):
        return (
            self.management_api().calendarList().get(calendarId=calendar_id).execute()
        )

    def change_calendar(self, action, current, body=None, etag=None):
        calendar_id = current["id"]
        api = self.management_api()
        if action in {"update", "delete"} and current.get("accessRole") != "owner":
            raise PermissionError("This operation requires ownership of the calendar.")
        if action in {"delete", "unsubscribe"} and current.get("primary"):
            raise PermissionError("The primary calendar cannot be deleted or removed.")
        if action == "update":
            request = api.calendars().patch(calendarId=calendar_id, body=body)
        elif action == "delete":
            request = api.calendars().delete(calendarId=calendar_id)
        elif action == "unsubscribe":
            request = api.calendarList().delete(calendarId=calendar_id)
        else:
            request = api.calendarList().patch(calendarId=calendar_id, body=body)
        if action in {"update", "delete"} and etag is None:
            etag = api.calendars().get(calendarId=calendar_id).execute().get("etag", "")
        elif etag is None:
            etag = current.get("etag")
        if etag:
            request.headers["If-Match"] = etag
        result = request.execute()
        if action in {"delete", "unsubscribe"}:
            return {"id": calendar_id, "removed": True}
        return result

    def calendar_list_instances(
        self,
        event_id: str,
        start: str = "",
        end: str = "",
        calendar_id: str = "",
        limit: int = 50,
        page_token: str = "",
    ):
        """List instances of a recurring series. Pass the series ID and optional ISO 8601 bounds."""
        args = {
            "calendarId": calendar_id or self.default_id,
            "eventId": event_id,
            "maxResults": min(max(1, limit), 250),
        }
        if start:
            args["timeMin"] = bounded(start, self.zone).isoformat()
        if end:
            args["timeMax"] = bounded(end, self.zone).isoformat()
        if page_token:
            args["pageToken"] = page_token
        return self.api().events().instances(**args).execute()

    @staticmethod
    def _color(value, *, maximum=11):
        if value not in {*map(str, range(1, maximum + 1)), "default"}:
            raise ValueError(f"Use a color ID from 1 to {maximum}, or 'default'.")
        return value

    @staticmethod
    def _appearance(color_id, visibility, transparency):
        fields = {}
        if color_id is not None:
            fields["colorId"] = (
                None if Calendar._color(color_id) == "default" else color_id
            )
        if visibility is not None:
            fields["visibility"] = visibility
        if transparency is not None:
            fields["transparency"] = transparency
        return fields

    @staticmethod
    def _conference(body, action, request_id):
        if action == "create":
            body["conferenceData"] = {
                "createRequest": {
                    "requestId": request_id,
                    "conferenceSolutionKey": {"type": "hangoutsMeet"},
                }
            }
        elif action == "remove":
            body["conferenceData"] = None

    def _busy(self, start, end, ids):
        left = bounded(start, self.zone).astimezone(UTC)
        right = bounded(end, self.zone).astimezone(UTC)
        if right <= left or right - left > timedelta(days=366):
            raise ValueError(
                "Границы периода должны быть упорядочены, максимум 366 дней."
            )
        ids = ids or [self.default_id]
        if len(set(ids)) > 50:
            raise ValueError("Максимум 50 календарей за один вызов.")
        data = (
            self.api()
            .freebusy()
            .query(
                body={
                    "timeMin": left.isoformat(),
                    "timeMax": right.isoformat(),
                    "items": [{"id": name} for name in dict.fromkeys(ids)],
                }
            )
            .execute()
        )
        calendars = data["calendars"]
        if any(value.get("errors") for value in calendars.values()) or len(
            calendars
        ) != len(set(ids)):
            raise RuntimeError("Не удалось проверить доступность всех календарей.")
        return left, right, calendars

    def calendar_check_conflicts(
        self, start: str, end: str, calendar_ids: list[str] | None = None
    ):
        """Check calendar availability for the given interval with FreeBusy."""
        _, _, calendars = self._busy(start, end, calendar_ids)
        return {
            "has_conflicts": any(c.get("busy") for c in calendars.values()),
            "calendars": calendars,
        }

    def calendar_find_free_time(
        self,
        start: str,
        end: str,
        duration_minutes: int,
        calendar_ids: list[str] | None = None,
    ):
        """Find free intervals of a specified duration between ISO 8601 bounds."""
        if duration_minutes < 1:
            raise ValueError("Длительность должна быть положительной.")
        cursor, stop, calendars = self._busy(start, end, calendar_ids)
        duration = timedelta(minutes=duration_minutes)
        intervals = sorted(
            (bounded(i["start"], self.zone), bounded(i["end"], self.zone))
            for cal in calendars.values()
            for i in cal.get("busy", [])
        )
        slots = []
        for left, right in [*intervals, (stop, stop)]:
            if min(left, stop) - cursor >= duration:
                slots.append(
                    {
                        "start": cursor.astimezone(self.zone).isoformat(),
                        "end": min(left, stop).astimezone(self.zone).isoformat(),
                    }
                )
            cursor = max(cursor, right)
        return {"slots": slots[:100], "truncated": len(slots) > 100}

    @staticmethod
    def _reminders(reminders):
        if len(reminders) > 5 or any(
            r["method"] not in {"email", "popup"} or not 0 <= r["minutes"] <= 40320
            for r in reminders
        ):
            raise ValueError("Укажите до 5 напоминаний email/popup, за 0–40320 минут.")
        return {"useDefault": False, "overrides": reminders}

    def _body(
        self,
        summary=None,
        start=None,
        end=None,
        description=None,
        location=None,
        attendees=None,
        reminders=None,
        recurrence=None,
        timezone_name=None,
    ):
        zone = ZoneInfo(timezone_name) if timezone_name else self.zone
        result = {
            k: v
            for k, v in (
                ("summary", summary),
                ("description", description),
                ("location", location),
                ("recurrence", recurrence),
            )
            if v is not None
        }
        if (start is None) != (end is None):
            raise ValueError("Передайте начало и конец вместе.")
        if start is not None:
            if (len(start) == 10) != (len(end) == 10) or bounded(
                start, zone
            ) >= bounded(end, zone):
                raise ValueError("Проверьте границы и тип события.")
            result.update(start=event_time(start, zone), end=event_time(end, zone))
        if attendees is not None:
            if any(not email.strip() or "@" not in email for email in attendees):
                raise ValueError("Укажите email каждого участника.")
            result["attendees"] = [
                {"email": address} for address in dict.fromkeys(attendees)
            ]
        if reminders is not None:
            result["reminders"] = self._reminders(reminders)
        return result

    def calendar_create_event(
        self,
        summary: str,
        start: str,
        end: str,
        calendar_id: str = "",
        description: str = "",
        location: str = "",
        attendees: list[str] | None = None,
        reminders: list[Reminder] | None = None,
        recurrence: list[str] | None = None,
        timezone_name: str = "",
        allow_conflicts: bool = False,
        color_id: str | None = None,
        visibility: Visibility | None = None,
        transparency: Transparency | None = None,
        create_meet: bool = False,
    ):
        """Create an event. All-day dates use an exclusive end. Use RRULE for recurrence and color_id 1–11 for the event card."""
        return self.create_event(
            summary=summary,
            start=start,
            end=end,
            calendar_id=calendar_id,
            description=description,
            location=location,
            attendees=attendees,
            reminders=reminders,
            recurrence=recurrence,
            timezone_name=timezone_name,
            allow_conflicts=allow_conflicts,
            color_id=color_id,
            visibility=visibility,
            transparency=transparency,
            create_meet=create_meet,
        )

    def create_event(
        self,
        *,
        summary,
        start,
        end,
        calendar_id="",
        description="",
        location="",
        attendees=None,
        reminders=None,
        recurrence=None,
        timezone_name="",
        allow_conflicts=False,
        color_id=None,
        visibility=None,
        transparency=None,
        create_meet=False,
        event_id=None,
    ):
        body = self._body(
            summary,
            start,
            end,
            description,
            location,
            attendees,
            reminders,
            recurrence,
            timezone_name,
        )
        appearance = self._appearance(color_id, visibility, transparency)
        body.update(
            {key: value for key, value in appearance.items() if value is not None}
        )
        calendar_id = calendar_id or self.default_id
        zone = ZoneInfo(timezone_name) if timezone_name else self.zone
        check = self.calendar_check_conflicts(
            bounded(start, zone).isoformat(),
            bounded(end, zone).isoformat(),
            [calendar_id],
        )
        if check["has_conflicts"] and not allow_conflicts:
            return {"created": False, "reason": "conflict", **check}
        body["id"] = event_id or uuid4().hex
        options = {}
        if create_meet:
            self._conference(body, "create", body["id"])
            options["conferenceDataVersion"] = 1
        result = (
            self.api()
            .events()
            .insert(
                calendarId=calendar_id,
                body=body,
                sendUpdates="all" if attendees else "none",
                **options,
            )
            .execute()
        )
        return {**result, "conflict_check": check}

    def mutate(
        self, action, event_id, calendar_id, existing, body=None, *, destination=None
    ):
        events = self.api().events()
        local_fields = {"colorId", "reminders"}
        notify = (
            destination or action == "delete" or bool(set(body or {}) - local_fields)
        )
        args = {
            "calendarId": calendar_id or self.default_id,
            "eventId": event_id,
            "sendUpdates": "all"
            if notify and (existing.get("attendees") or (body or {}).get("attendees"))
            else "none",
        }
        if action == "delete":
            request = events.delete(**args)
        elif action == "move":
            request = events.move(**args, destination=destination)
        else:
            if "conferenceData" in (body or {}):
                args["conferenceDataVersion"] = 1
            request = events.patch(**args, body=body)
        if existing.get("etag"):
            request.headers["If-Match"] = existing["etag"]
        result = request.execute()
        return {"id": event_id, "deleted": True} if action == "delete" else result

    def calendar_update_event(
        self,
        event_id: str,
        calendar_id: str = "",
        summary: str | None = None,
        start: str | None = None,
        end: str | None = None,
        description: str | None = None,
        location: str | None = None,
        timezone_name: str = "",
        recurrence: list[str] | None = None,
        color_id: str | None = None,
        visibility: Visibility | None = None,
        transparency: Transparency | None = None,
        conference: Conference | None = None,
    ):
        """Patch event details. Pass both time bounds to reschedule. Use the series ID to edit all instances and color_id='default' to clear the card color."""
        return self.mutate(
            "patch",
            event_id,
            calendar_id,
            self.calendar_get_event(event_id, calendar_id),
            self.event_patch(
                summary=summary,
                start=start,
                end=end,
                description=description,
                location=location,
                recurrence=recurrence,
                timezone_name=timezone_name,
                color_id=color_id,
                visibility=visibility,
                transparency=transparency,
                conference=conference,
            ),
        )

    def event_patch(
        self,
        *,
        color_id=None,
        visibility=None,
        transparency=None,
        conference=None,
        request_id=None,
        **fields,
    ):
        body = self._body(**fields)
        body.update(self._appearance(color_id, visibility, transparency))
        if conference:
            self._conference(body, conference, request_id or uuid4().hex)
        if not body:
            raise ValueError("Provide at least one event field to update.")
        return body

    def calendar_move_event(
        self, event_id: str, destination_calendar_id: str, calendar_id: str = ""
    ):
        """Move an ordinary event to another calendar and change its organizer."""
        existing = self.calendar_get_event(event_id, calendar_id)
        self.validate_move(existing, calendar_id, destination_calendar_id)
        return self.mutate(
            "move", event_id, calendar_id, existing, destination=destination_calendar_id
        )

    def validate_move(self, existing, calendar_id, destination):
        if not destination.strip() or destination == (calendar_id or self.default_id):
            raise ValueError("Provide a different destination calendar ID.")
        if existing.get("eventType", "default") != "default":
            raise ValueError(
                "Google only allows moving ordinary events between calendars."
            )

    def calendar_respond_to_event(
        self,
        event_id: str,
        response: ResponseStatus,
        calendar_id: str = "",
        comment: str | None = None,
    ):
        """Respond to an invitation as the authenticated owner. Other attendees are preserved."""
        existing = self.calendar_get_event(event_id, calendar_id)
        body = self.response_body(existing, response, comment)
        return self.mutate("patch", event_id, calendar_id, existing, body)

    @staticmethod
    def response_body(existing, response, comment=None):
        owner = next(
            (
                attendee
                for attendee in existing.get("attendees", [])
                if attendee.get("self")
            ),
            {},
        )
        if not owner.get("email") or owner.get("organizer"):
            raise ValueError("No invitation for the authenticated attendee was found.")
        reply = {"email": owner["email"], "responseStatus": response}
        if comment is not None:
            reply["comment"] = comment
        return {"attendeesOmitted": True, "attendees": [reply]}

    def calendar_delete_event(self, event_id: str, calendar_id: str = ""):
        """Delete or cancel an event by ID."""
        return self.mutate(
            "delete",
            event_id,
            calendar_id,
            self.calendar_get_event(event_id, calendar_id),
        )

    def calendar_manage_attendees(
        self, event_id: str, attendees: list[str], calendar_id: str = ""
    ):
        """Replace the guest list. An empty list removes all guests."""
        existing = self.calendar_get_event(event_id, calendar_id)
        return self.mutate(
            "patch",
            event_id,
            calendar_id,
            existing,
            self.attendee_body(existing, attendees),
        )

    def attendee_body(self, existing, attendees):
        body = self._body(attendees=attendees)
        old = {
            a["email"].casefold(): a
            for a in existing.get("attendees", [])
            if a.get("email")
        }
        body["attendees"] = [
            old.get(a["email"].casefold(), a) for a in body["attendees"]
        ]
        return body

    def calendar_manage_reminders(
        self,
        event_id: str,
        reminders: list[Reminder] | None = None,
        calendar_id: str = "",
        use_default: bool = False,
    ):
        """Replace reminders, clear them with an empty list, or restore calendar defaults."""
        body = {
            "reminders": {"useDefault": True}
            if use_default
            else self._reminders(reminders or [])
        }
        return self.mutate(
            "patch",
            event_id,
            calendar_id,
            self.calendar_get_event(event_id, calendar_id),
            body,
        )
