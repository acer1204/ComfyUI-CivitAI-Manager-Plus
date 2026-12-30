"""Which installed models have a newer version on CivitAI."""

import logging
import time

from .util import LmpError

log = logging.getLogger("lora_manager_plus")

MODELS_PER_REQUEST = 50


class Updates:
    """update = the newest version with the base model of the installed one, when it is not installed itself."""

    def __init__(self, db, client, library, tasks):
        self._db = db
        self._client = client
        self._library = library
        self._tasks = tasks
        self._found = {}  # installed version id → {"version_id", "version_name"}

    async def start(self):
        rows = await self._db.run(_load)
        self._found = {installed: {"version_id": id, "version_name": name} for installed, id, name in rows}

    def for_version(self, version_id):
        """The stored update of an installed version, or None. The library hides it once it is installed."""
        return self._found.get(version_id)

    def check(self, ids=None, category=None, folder=None, then=None):
        """Ask CivitAI about the given models, or a category or folder. Returns the running Task.

        then: awaited after the last answer. What it returns is added to the result.
        """
        if ids is not None:
            entries = [self._library.find(id) for id in ids]
        else:
            entries = self._library.query(category, folder=folder or "")
        installed = {}  # model id → {version id: entry}
        for entry in entries:
            if entry.meta["model_id"] and entry.meta["version_id"]:
                installed.setdefault(entry.meta["model_id"], {})[entry.meta["version_id"]] = entry

        async def job(task):
            task.total = len(installed)
            task.result = {"updates": 0}
            pending = list(installed)
            for start in range(0, len(pending), MODELS_PER_REQUEST):
                part = pending[start:start + MODELS_PER_REQUEST]
                models = {model["id"]: model for model in await self._client.models_by_ids(part)}
                for model_id in part:
                    if task.cancelled:
                        return
                    versions = installed[model_id]
                    name = next(iter(versions.values())).file_name
                    task.done += 1
                    try:
                        # The list leaves out models that are flagged; asked one by one they are there.
                        model = models.get(model_id) or await self._client.model(model_id)
                        found = {id: _newer(model, entry) for id, entry in versions.items()}
                    except LmpError as error:
                        if error.code != "not_found":  # one model with a problem does not stop the others
                            task.fail(name, error.code, error.params)
                            continue
                        found = dict.fromkeys(versions)  # gone from CivitAI
                    except Exception:
                        log.exception("cannot check %s for updates", name)
                        task.fail(name, "internal")
                        continue
                    await self._store(found)
                    task.ok += 1
                    task.result["updates"] += sum(self._is_open(update) for update in found.values())
            if then and not task.cancelled:
                task.result.update(await then())

        return self._tasks.start("check_updates", job, exclusive=ids is None)

    def _is_open(self, update):
        return update is not None and not self._library.by_version(update["version_id"])

    async def _store(self, found):
        for installed, update in found.items():
            if update:
                self._found[installed] = update
            else:
                self._found.pop(installed, None)
        await self._db.run(_save, found)


def _newer(model, entry):
    versions = [version for version in model["modelVersions"] if version.get("publishedAt")]
    mine = next((version for version in versions if version["id"] == entry.meta["version_id"]), None)
    base_model = mine["baseModel"] if mine else entry.meta["base_model"]
    # Times of CivitAI are ISO texts in UTC: their order is the order of the texts.
    since = mine["publishedAt"] if mine else entry.meta["published_at"] or ""
    newest = max((version for version in versions if version["baseModel"] == base_model),
                 key=lambda version: version["publishedAt"], default=None)
    if newest is None or newest["publishedAt"] <= since:
        return None
    return {"version_id": newest["id"], "version_name": newest["name"]}


# ---------------------------------------------------------------- in the database thread

def _load(conn):
    return conn.execute("SELECT version_id, new_version_id, new_version_name FROM updates "
                        "WHERE new_version_id IS NOT NULL").fetchall()


def _save(conn, found):
    now = time.time()
    conn.executemany("INSERT OR REPLACE INTO updates VALUES(?, ?, ?, ?)", (
        (installed, update and update["version_id"], update and update["version_name"], now)
        for installed, update in found.items()))
