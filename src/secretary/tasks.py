from datetime import date


def due_timestamp(value, clock="00:00:00"):
    return date.fromisoformat(value).isoformat() + f"T{clock}Z"


class GoogleTasks:
    def __init__(self, google, default_list, read_only=False):
        self.google = google
        self.default_list = default_list
        self.read_only = read_only

    def _api(self):
        return self.google.service("tasks", "v1")

    def _list_id(self, list_id):
        return list_id or self.default_list

    def _require_write(self):
        if self.read_only:
            raise PermissionError("Google Tasks настроен только для чтения.")

    def tasks_list_tasklists(self, limit: int = 30, page_token: str = ""):
        """List Google Tasks lists and their IDs. Paginate with nextPageToken."""
        params = {"maxResults": min(max(1, limit), 100)}
        if page_token:
            params["pageToken"] = page_token
        return self._api().tasklists().list(**params).execute()

    def tasks_list_tasks(
        self,
        list_id: str = "",
        include_completed: bool = False,
        include_assigned: bool = False,
        due_from: str = "",
        due_to: str = "",
        limit: int = 30,
        page_token: str = "",
    ):
        """List tasks in a list. Due date bounds are inclusive and use YYYY-MM-DD. Paginate with nextPageToken."""
        params = {
            "tasklist": self._list_id(list_id),
            "maxResults": min(max(1, limit), 100),
            "showCompleted": include_completed,
            "showHidden": include_completed,
            "showDeleted": False,
            "showAssigned": include_assigned,
        }
        if due_from:
            params["dueMin"] = due_timestamp(due_from)
        if due_to:
            params["dueMax"] = due_timestamp(due_to, "23:59:59")
        if due_from and due_to and params["dueMin"][:10] > params["dueMax"][:10]:
            raise ValueError("Начало периода не может быть позже конца.")
        if page_token:
            params["pageToken"] = page_token
        return self._api().tasks().list(**params).execute()

    def tasks_get_task(self, task_id: str, list_id: str = ""):
        """Get a task by its task and list IDs."""
        return (
            self._api()
            .tasks()
            .get(tasklist=self._list_id(list_id), task=task_id)
            .execute()
        )

    @staticmethod
    def _title(title):
        if not title.strip() or len(title) > 1024:
            raise ValueError("Название должно содержать от 1 до 1024 символов.")
        return title

    @staticmethod
    def _fields(title=None, notes=None, due_date=None):
        body = {}
        if title is not None:
            body["title"] = GoogleTasks._title(title)
        if notes is not None:
            if len(notes) > 8192:
                raise ValueError("Описание задачи превышает 8192 символа.")
            body["notes"] = notes
        if due_date is not None:
            body["due"] = due_timestamp(due_date) if due_date else None
        return body

    def tasks_create_tasklist(self, title: str):
        """Create a Google Tasks list."""
        self._require_write()
        return (
            self._api().tasklists().insert(body={"title": self._title(title)}).execute()
        )

    def tasks_delete_tasklist(self, list_id: str):
        """Delete a Google Tasks list and its tasks after separate confirmation. Requires the list ID."""
        target = self.prepare_tasklist_deletion(list_id)
        return self.delete_tasklist(target["list_id"], target["etag"])

    def prepare_tasklist_deletion(self, list_id):
        self._require_write()
        if not list_id.strip():
            raise ValueError("Укажите ID списка Google Tasks.")
        current = self._api().tasklists().get(tasklist=list_id).execute()
        actual_id = current["id"]
        page = self.tasks_list_tasks(
            list_id=actual_id, include_completed=True, include_assigned=True, limit=1
        )
        return {
            "list_id": actual_id,
            "current_title": current.get("title"),
            "etag": current.get("etag", ""),
            "empty_at_check": not (page.get("items") or page.get("nextPageToken")),
        }

    def delete_tasklist(self, list_id, etag=""):
        self._require_write()
        request = self._api().tasklists().delete(tasklist=list_id)
        if etag:
            request.headers["If-Match"] = etag
        request.execute()
        return {"id": list_id, "deleted": True}

    def tasks_create_task(
        self, title: str, list_id: str = "", notes: str = "", due_date: str = ""
    ):
        """Create a task. Use YYYY-MM-DD for the due date. Google Tasks stores dates without times."""
        self._require_write()
        body = self._fields(title, notes, due_date or None)
        return (
            self._api()
            .tasks()
            .insert(tasklist=self._list_id(list_id), body=body)
            .execute()
        )

    def _patch(self, task_id, list_id, body):
        self._require_write()
        return (
            self._api()
            .tasks()
            .patch(tasklist=self._list_id(list_id), task=task_id, body=body)
            .execute()
        )

    def tasks_update_task(
        self,
        task_id: str,
        list_id: str = "",
        title: str | None = None,
        notes: str | None = None,
        due_date: str | None = None,
    ):
        """Update task title, notes, or due date. An empty due_date or notes value clears that field."""
        body = self._fields(title, notes, due_date)
        if not body:
            raise ValueError("Укажите хотя бы одно изменение.")
        return self._patch(task_id, list_id, body)

    def tasks_set_completed(
        self, task_id: str, completed: bool = True, list_id: str = ""
    ):
        """Complete a task or reopen it with completed=false."""
        body = (
            {"status": "completed"}
            if completed
            else {"status": "needsAction", "completed": None}
        )
        return self._patch(task_id, list_id, body)

    def tasks_delete_task(self, task_id: str, list_id: str = ""):
        """Delete one task after confirmation. Deleting an assigned task also deletes it from the source."""
        return self.delete(task_id, list_id)

    def delete(self, task_id, list_id, etag=""):
        self._require_write()
        tasklist = self._list_id(list_id)
        request = self._api().tasks().delete(tasklist=tasklist, task=task_id)
        if etag:
            request.headers["If-Match"] = etag
        request.execute()
        return {"id": task_id, "list_id": tasklist, "deleted": True}
