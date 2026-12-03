from email import policy
from email.parser import BytesParser
from unittest.mock import Mock

import pytest

from secretary.calendar import Calendar
from secretary.gmail import Gmail, decode
from secretary.google_oauth import ROOT, scopes
from secretary.policy import plan


def test_gmail_search_send_thread_and_restore():
    google = Mock()
    users = google.service.return_value.users.return_value
    api = users.messages.return_value
    api.list.return_value.execute.return_value = {
        "messages": [{"id": "m1"}],
        "nextPageToken": "next",
    }
    original = {
        "id": "m1",
        "threadId": "thread1",
        "payload": {
            "headers": [
                {"name": "From", "value": "Name <sender@example.test>"},
                {"name": "Subject", "value": "Тест"},
                {"name": "Message-ID", "value": "<m1@example.test>"},
            ]
        },
    }
    api.get.return_value.execute.return_value = original
    gmail = Gmail(google)
    page = gmail.gmail_search("from:sender@example.test after:2026/01/01")
    assert page["messages"][0]["headers"]["subject"] == "Тест"
    assert page["next_page_token"] == "next"
    gmail.gmail_reply("m1", "Принято")
    reply = api.send.call_args.kwargs["body"]
    parsed = BytesParser(policy=policy.default).parsebytes(decode(reply["raw"]))
    assert reply["threadId"] == "thread1"
    assert parsed["In-Reply-To"] == "<m1@example.test>"
    assert parsed["To"] == "sender@example.test"
    gmail.gmail_restore("m1")
    api.untrash.assert_called_once_with(userId="me", id="m1")
    with pytest.raises(PermissionError):
        gmail.gmail_permanent_delete("m1")


def test_calendar_conflicts_all_day_and_attendees(settings):
    google = Mock()
    api = google.service.return_value
    busy = api.freebusy.return_value.query.return_value
    busy.execute.return_value = {
        "calendars": {
            "primary": {
                "busy": [
                    {"start": "2026-12-03T08:00:00Z", "end": "2026-12-03T09:00:00Z"},
                ]
            }
        }
    }
    events = api.events.return_value
    cal = Calendar(google, "primary", "Europe/Minsk")
    assert (
        cal.calendar_create_event("День", "2026-12-03", "2026-12-04")["created"]
        is False
    )
    events.insert.assert_not_called()
    events.insert.return_value.execute.return_value = {"id": "new"}
    cal.calendar_create_event(
        "День",
        "2026-12-03",
        "2026-12-04",
        allow_conflicts=True,
        attendees=["person@example.test"],
        recurrence=["RRULE:FREQ=DAILY;COUNT=2"],
    )
    args = events.insert.call_args.kwargs
    assert args["body"]["start"] == {"date": "2026-12-03"}
    assert args["body"]["end"] == {"date": "2026-12-04"}
    assert args["sendUpdates"] == "all"
    slots = cal.calendar_find_free_time("2026-12-03T10:00", "2026-12-03T15:00", 60)
    assert len(slots["slots"]) == 2
    events.get.return_value.execute.return_value = {
        "id": "new",
        "etag": '"version"',
        "attendees": [{"email": "person@example.test"}],
    }
    events.delete.return_value.headers = {}
    confirmation, preview, call = plan(
        settings,
        "calendar_delete_event",
        {"event_id": "new"},
        cal.calendar_delete_event,
        None,
        cal,
    )
    assert confirmation and preview["current_attendees"] == ["person@example.test"]
    assert call()["deleted"]
    assert events.delete.return_value.headers["If-Match"] == '"version"'


def test_calendar_event_edits_move_and_rsvp(settings):
    google = Mock()
    api = google.service.return_value
    cal = Calendar(google, "primary", "Europe/Minsk")
    events = api.events.return_value
    events.get.return_value.execute.return_value = {
        "id": "event",
        "etag": '"version"',
        "colorId": "11",
        "attendees": [
            {"email": "self@example.test", "self": True},
            {"email": "other@example.test"},
        ],
    }
    for method in (events.patch, events.move):
        method.return_value.headers = {}
    _, preview, invoke = plan(
        settings,
        "calendar_update_event",
        {"event_id": "event", "color_id": "default"},
        cal.calendar_update_event,
        None,
        cal,
    )
    assert preview["color_id"] == "default"
    invoke()
    events.patch.assert_called_once_with(
        calendarId="primary",
        eventId="event",
        sendUpdates="none",
        body={"colorId": None},
    )
    assert events.patch.return_value.headers["If-Match"] == '"version"'
    cal.calendar_update_event("event", conference="create", transparency="transparent")
    patch = events.patch.call_args.kwargs
    assert patch["conferenceDataVersion"] == 1
    assert patch["body"]["transparency"] == "transparent"
    assert patch["body"]["conferenceData"]["createRequest"][
        "conferenceSolutionKey"
    ] == {"type": "hangoutsMeet"}
    cal.calendar_update_event("event", conference="remove")
    assert events.patch.call_args.kwargs["body"] == {"conferenceData": None}
    cal.calendar_move_event("event", "work")
    events.move.assert_called_once_with(
        calendarId="primary", eventId="event", destination="work", sendUpdates="all"
    )
    cal.calendar_respond_to_event("event", "accepted")
    assert events.patch.call_args.kwargs["body"] == {
        "attendeesOmitted": True,
        "attendees": [{"email": "self@example.test", "responseStatus": "accepted"}],
    }
    cal.calendar_list_colors()
    api.colors.return_value.get.assert_called_once_with()
    cal.calendar_list_instances("series", page_token="next")
    events.instances.assert_called_once_with(
        calendarId="primary", eventId="series", maxResults=50, pageToken="next"
    )
    with pytest.raises(ValueError):
        cal.calendar_update_event("event", color_id="24")


def test_calendar_management_writes_require_confirmation(settings):
    google = Mock()
    cal = Calendar(google, "primary", "Europe/Minsk")
    api = google.service.return_value
    calendars, entries = api.calendars.return_value, api.calendarList.return_value
    current = {
        "id": "work",
        "summary": "Work",
        "accessRole": "owner",
        "etag": '"entry"',
    }
    entries.get.return_value.execute.return_value = current
    calendars.get.return_value.execute.return_value = {"etag": '"calendar"'}
    for method in (entries.patch, entries.delete, calendars.patch, calendars.delete):
        method.return_value.headers = {}
    cfg = settings.model_copy(update={"calendar_management_enabled": True})

    def invoke(tool, **args):
        confirmation, preview, call = plan(
            cfg, tool, args, getattr(cal, tool), None, cal
        )
        assert confirmation
        call()
        return preview

    invoke("calendar_create_calendar", summary="Team")
    calendars.insert.assert_called_once_with(
        body={"summary": "Team", "description": "", "timeZone": "Europe/Minsk"}
    )
    assert (
        invoke("calendar_update_calendar", calendar_id="work", summary="Renamed")[
            "calendar_etag"
        ]
        == '"calendar"'
    )
    calendars.patch.assert_called_once_with(
        calendarId="work", body={"summary": "Renamed"}
    )
    invoke("calendar_delete_calendar", calendar_id="work")
    calendars.delete.assert_called_once_with(calendarId="work")
    assert calendars.delete.return_value.headers["If-Match"] == '"calendar"'
    invoke("calendar_subscribe", calendar_id="work")
    entries.insert.assert_called_once_with(body={"id": "work"})
    invoke("calendar_unsubscribe", calendar_id="work")
    entries.delete.assert_called_once_with(calendarId="work")
    invoke(
        "calendar_update_subscription",
        calendar_id="work",
        color_id="24",
        shown=False,
        default_reminders=[],
    )
    entries.patch.assert_called_once_with(
        calendarId="work",
        body={"colorId": "24", "selected": False, "defaultReminders": []},
    )
    assert entries.patch.return_value.headers["If-Match"] == '"entry"'
    current["primary"] = True
    with pytest.raises(PermissionError):
        invoke("calendar_delete_calendar", calendar_id="work")
    calendars.delete.assert_called_once()


def test_calendar_management_can_use_a_separate_grant(settings):
    basic = settings.model_copy(update={"calendar_enabled": True})
    expanded = basic.model_copy(update={"calendar_management_enabled": True})
    assert scopes(basic, api="calendar") == scopes(expanded, api="calendar")
    assert ROOT + "calendar.calendars" not in scopes(basic)
    assert ROOT + "calendar.calendars" in scopes(expanded)
    assert ROOT + "calendar.calendarlist" in scopes(expanded, api="calendar-management")
