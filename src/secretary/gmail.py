import base64
import re
from email.message import EmailMessage
from email.utils import getaddresses
from typing import Literal


def decode(data):
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def flatten_part(part):
    yield part
    for child in part.get("parts", []):
        yield from flatten_part(child)


def message_view(message):
    payload = message.get("payload", {})
    headers = {h["name"].lower(): h["value"] for h in payload.get("headers", [])}
    parts = list(flatten_part(payload))
    text = {"text/plain": [], "text/html": []}
    attachments = []
    for part in parts:
        body = part.get("body", {})
        media = part.get("mimeType", "")
        if part.get("filename") or body.get("attachmentId"):
            attachments.append(
                {
                    "id": body.get("attachmentId"),
                    "part_id": part.get("partId"),
                    "filename": part.get("filename"),
                    "mime_type": media,
                    "size": body.get("size"),
                }
            )
        elif media in text and body.get("data"):
            content_type = next(
                (
                    h["value"]
                    for h in part.get("headers", [])
                    if h["name"].lower() == "content-type"
                ),
                "",
            )
            match = re.search(r'charset\s*=\s*["\']?([^;"\'\s]+)', content_type, re.I)
            try:
                contents = decode(body["data"]).decode(
                    match[1] if match else "utf-8", errors="replace"
                )
            except LookupError:
                contents = decode(body["data"]).decode("utf-8", errors="replace")
            text[media].append(contents)
    return {
        "id": message["id"],
        "thread_id": message.get("threadId"),
        "labels": message.get("labelIds", []),
        "headers": {
            k: headers[k]
            for k in (
                "from",
                "to",
                "cc",
                "reply-to",
                "subject",
                "date",
                "message-id",
                "references",
            )
            if k in headers
        },
        "snippet": message.get("snippet", ""),
        "text": "\n".join(text["text/plain"] or text["text/html"])[:16000],
        "attachments": attachments,
    }


def raw_message(to, subject, body, cc=None, bcc=None, *, reference=None):
    if not to:
        raise ValueError("Укажите получателя.")
    msg = EmailMessage()
    msg["To"] = ", ".join(to)
    msg["Subject"] = subject
    if cc:
        msg["Cc"] = ", ".join(cc)
    if bcc:
        msg["Bcc"] = ", ".join(bcc)
    if reference and reference.get("message-id"):
        msg["In-Reply-To"] = reference["message-id"]
        msg["References"] = " ".join(
            filter(None, [reference.get("references"), reference["message-id"]])
        )
    msg.set_content(body)
    return {"raw": base64.urlsafe_b64encode(msg.as_bytes()).decode()}


class Gmail:
    def __init__(self, google, allow_delete=False):
        self.google = google
        self.allow_delete = allow_delete

    def users(self):
        return self.google.service("gmail", "v1").users()

    def gmail_search(self, query: str, limit: int = 15, page_token: str = ""):
        """Search Gmail using from:, to:, subject:, after:, before:, label:, and keywords."""
        messages = self.users().messages()
        args = {"userId": "me", "q": query, "maxResults": min(max(1, limit), 50)}
        if page_token:
            args["pageToken"] = page_token
        page = messages.list(**args).execute()
        results = [
            message_view(
                messages.get(
                    userId="me",
                    id=m["id"],
                    format="metadata",
                    metadataHeaders=["From", "To", "Subject", "Date"],
                ).execute()
            )
            for m in page.get("messages", [])
        ]
        return {"messages": results, "next_page_token": page.get("nextPageToken")}

    def gmail_list_inbox(self, limit: int = 15, page_token: str = ""):
        """List inbox messages."""
        return self.gmail_search("in:inbox", limit, page_token)

    def gmail_list_unread(self, limit: int = 15, page_token: str = ""):
        """List unread inbox messages."""
        return self.gmail_search("in:inbox is:unread", limit, page_token)

    def gmail_get_message(self, message_id: str):
        """Read a message by ID."""
        return message_view(
            self.users()
            .messages()
            .get(userId="me", id=message_id, format="full")
            .execute()
        )

    def gmail_get_thread(self, thread_id: str, offset: int = 0, limit: int = 15):
        """Read a thread. Use offset and limit for long threads."""
        thread = (
            self.users()
            .threads()
            .get(userId="me", id=thread_id, format="full")
            .execute()
        )
        messages = thread.get("messages", [])
        offset, limit = max(0, offset), min(max(1, limit), 30)
        return {
            "id": thread_id,
            "total": len(messages),
            "messages": [message_view(m) for m in messages[offset : offset + limit]],
        }

    def gmail_create_draft(
        self,
        subject: str,
        body: str,
        to: list[str] | None = None,
        cc: list[str] | None = None,
        bcc: list[str] | None = None,
    ):
        """Create an email draft. The recipient is optional."""
        result = (
            self.users()
            .drafts()
            .create(
                userId="me",
                body={"message": raw_message(to or [""], subject, body, cc, bcc)},
            )
            .execute()
        )
        return {"id": result["id"]}

    def gmail_update_draft(
        self,
        draft_id: str,
        subject: str,
        body: str,
        to: list[str] | None = None,
        cc: list[str] | None = None,
        bcc: list[str] | None = None,
    ):
        """Replace the contents of a draft."""
        result = (
            self.users()
            .drafts()
            .update(
                userId="me",
                id=draft_id,
                body={"message": raw_message(to or [""], subject, body, cc, bcc)},
            )
            .execute()
        )
        return {"id": result["id"]}

    def gmail_delete_draft(self, draft_id: str):
        """Delete a Gmail draft."""
        self.users().drafts().delete(userId="me", id=draft_id).execute()
        return {"id": draft_id, "deleted": True}

    def gmail_send(
        self,
        to: list[str],
        subject: str,
        body: str,
        cc: list[str] | None = None,
        bcc: list[str] | None = None,
    ):
        """Send an email to the specified recipients after confirmation."""
        if not all(address and "@" in address for address in to):
            raise ValueError("Нужны адреса получателей.")
        return (
            self.users()
            .messages()
            .send(userId="me", body=raw_message(to, subject, body, cc, bcc))
            .execute()
        )

    def prepare_reply(self, message_id, body, to=None):
        original = self.gmail_get_message(message_id)
        headers = original["headers"]
        recipients = to or [
            email
            for _, email in getaddresses(
                [headers.get("reply-to", headers.get("from", ""))]
            )
            if email
        ]
        subject = headers.get("subject", "")
        if not subject.lower().startswith("re:"):
            subject = "Re: " + subject
        return recipients, subject, body, original["thread_id"], headers

    def gmail_reply(self, message_id: str, body: str, to: list[str] | None = None):
        """Reply within a Gmail thread. The to argument overrides Reply-To or From."""
        return self.send_reply(*self.prepare_reply(message_id, body, to))

    def send_reply(self, recipients, subject, body, thread_id, headers):
        data = raw_message(recipients, subject, body, reference=headers)
        if thread_id:
            data["threadId"] = thread_id
        return self.users().messages().send(userId="me", body=data).execute()

    def prepare_forward(self, message_id, to, body=""):
        original = self.gmail_get_message(message_id)
        subject = original["headers"].get("subject", "")
        details = "\n".join(
            f"{key}: {original['headers'][key]}"
            for key in ("from", "to", "date", "subject")
            if key in original["headers"]
        )
        return (
            to,
            f"Fwd: {subject}",
            f"{body}\n\n---------- Forwarded message ----------\n{details}\n\n{original['text']}",
        )

    def gmail_forward(self, message_id: str, to: list[str], body: str = ""):
        """Forward the message text and headers. Retrieve attachments separately."""
        return self.gmail_send(*self.prepare_forward(message_id, to, body))

    def _modify(self, message_id, add=(), remove=()):
        return (
            self.users()
            .messages()
            .modify(
                userId="me",
                id=message_id,
                body={"addLabelIds": list(add), "removeLabelIds": list(remove)},
            )
            .execute()
        )

    def gmail_archive(self, message_id: str):
        """Archive a message by removing it from the inbox."""
        return self._modify(message_id, remove=["INBOX"])

    def gmail_trash(self, message_id: str):
        """Move a message to Trash."""
        return self.users().messages().trash(userId="me", id=message_id).execute()

    def gmail_restore(self, message_id: str):
        """Restore a message from Trash."""
        return self.users().messages().untrash(userId="me", id=message_id).execute()

    def gmail_mark_read(self, message_id: str):
        """Mark a message as read."""
        return self._modify(message_id, remove=["UNREAD"])

    def gmail_mark_unread(self, message_id: str):
        """Mark a message as unread."""
        return self._modify(message_id, add=["UNREAD"])

    def gmail_list_labels(self):
        """List Gmail labels."""
        return self.users().labels().list(userId="me").execute()

    def gmail_manage_labels(
        self,
        action: Literal["apply", "remove", "create", "rename", "delete"],
        label_id: str = "",
        message_id: str = "",
        name: str = "",
    ):
        """Apply, remove, create, rename, or delete a label."""
        if action in {"apply", "remove"}:
            if not label_id or not message_id:
                raise ValueError("Укажите ID письма и метки.")
            return self._modify(
                message_id,
                add=[label_id] if action == "apply" else (),
                remove=[label_id] if action == "remove" else (),
            )
        labels = self.users().labels()
        if action == "delete":
            labels.delete(userId="me", id=label_id).execute()
            return {"id": label_id, "deleted": True}
        if not name:
            raise ValueError("Укажите название метки.")
        if action == "create":
            return labels.create(userId="me", body={"name": name}).execute()
        return labels.patch(userId="me", id=label_id, body={"name": name}).execute()

    def gmail_get_attachment(self, message_id: str, attachment_id: str):
        """Retrieve a Gmail attachment as an A2A file up to 10 MiB."""
        message = self.gmail_get_message(message_id)
        attachment = next(
            (a for a in message["attachments"] if a["id"] == attachment_id), None
        )
        if not attachment or (attachment["size"] or 0) > 10 * 1024 * 1024:
            raise ValueError("Вложение не найдено или превышает 10 МиБ.")
        result = (
            self.users()
            .messages()
            .attachments()
            .get(userId="me", messageId=message_id, id=attachment_id)
            .execute()
        )
        if len(result["data"]) > 14 * 1024 * 1024:
            raise ValueError("Вложение превышает 10 МиБ.")
        return {**attachment, "_file": result["data"]}

    def gmail_permanent_delete(self, message_id: str):
        """Permanently delete a message. Requires separate authorization and confirmation."""
        if not self.allow_delete:
            raise PermissionError("Безвозвратное удаление отключено.")
        self.users().messages().delete(userId="me", id=message_id).execute()
        return {"id": message_id, "deleted": True}
