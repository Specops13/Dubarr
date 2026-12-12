"""Sonarr profile check, previews, confirmed writes and Undo.

Every Sonarr write here happens only after a signed-in admin presses Confirm
on a preview of the exact change:

1. ``preview(action, params, user)`` reads Sonarr, builds the exact change and
   returns it with a one-time ``confirm_token`` (10 minutes, that user and
   session only, that exact change).
2. ``confirm(token, user)`` re-reads Sonarr, refuses if anything changed since
   the preview, makes the write, and records it in ``sonarr_changes`` with the
   before and after JSON.

The profile check (``check_profiles``) only reads and is what the scheduler runs.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import secrets
import sqlite3
import time
from dataclasses import dataclass
from typing import Any, Callable

from dubarr import db
from dubarr.sonarr import SonarrClient, SonarrError, _issue_confirmed_write

TOKEN_TTL = 600
DUB_SAMPLES = ("Show S01E01 1080p Dual Audio", "Show - 01 [Dual-Audio]", "Show S01E01 English Dub",
               "Show S01E01 Multi Audio", "Show 01 (JA+EN)")
COMMAND_WAIT_SECONDS = 20


class FixError(Exception):
    """A preview or confirm was refused; the message is safe to show."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


# --------------------------------------------------------------------------
# Reading: dub formats and the profile check
# --------------------------------------------------------------------------

def english_language_id(languages: list[dict[str, Any]]) -> int:
    """Sonarr's id for English (read from GET /language, never hard-coded)."""
    for lang in languages:
        if str(lang.get("name", "")).lower() == "english":
            return int(lang["id"])
    raise FixError("Sonarr's language list has no English")


def _field(spec: dict[str, Any], name: str) -> Any:
    for f in spec.get("fields") or []:
        if f.get("name") == name:
            return f.get("value")
    return None


def is_dub_format(cf: dict[str, Any], english_id: int) -> bool:
    """True when a custom format matches English audio or dual audio."""
    for spec in cf.get("specifications") or []:
        if spec.get("negate"):
            continue
        impl = spec.get("implementation")
        value = _field(spec, "value")
        if impl == "LanguageSpecification" and value == english_id and not _field(spec, "exceptLanguage"):
            return True
        if impl == "ReleaseTitleSpecification" and isinstance(value, str) and value:
            try:
                rx = re.compile(value, re.IGNORECASE)
            except re.error:
                continue
            if any(rx.search(sample) for sample in DUB_SAMPLES):
                return True
    return False


@dataclass
class ProfileRow:
    """One row of the profile check table."""

    id: int
    name: str
    series: int
    upgrade_allowed: bool
    dub_format: str | None
    dub_format_id: int | None
    dub_score: int
    cutoff_format_score: int
    ready: bool
    reason: str

    def as_dict(self) -> dict[str, Any]:
        """JSON-ready form."""
        return dict(self.__dict__)


def profile_rows(profiles: list[dict[str, Any]], formats: list[dict[str, Any]], english_id: int,
                 usage: dict[int, int], min_score: int) -> list[ProfileRow]:
    """Build the check table for the profiles that watched series use."""
    dub_ids = {int(cf["id"]): cf["name"] for cf in formats if is_dub_format(cf, english_id)}
    rows = []
    for p in profiles:
        pid = int(p["id"])
        if pid not in usage:
            continue
        scored = [(int(item.get("score") or 0), int(item["format"])) for item in p.get("formatItems") or []
                  if int(item.get("format", -1)) in dub_ids]
        best = max(scored, default=(0, None))
        score, fid = best
        upgrades = bool(p.get("upgradeAllowed"))
        cutoff = int(p.get("cutoffFormatScore") or 0)
        problems = []
        if not upgrades:
            problems.append("upgrades are off")
        if fid is None or score <= 0:
            problems.append("no English or dual-audio format with a score")
        elif score < min_score:
            problems.append(f"dub format scores {score}, below {min_score}")
        if cutoff < min_score:
            problems.append(f"upgrade-until score is {cutoff}, below {min_score}")
        rows.append(ProfileRow(pid, str(p.get("name") or pid), usage[pid], upgrades,
                               dub_ids.get(fid) if fid is not None and score > 0 else None,
                               fid if score > 0 else None, score, cutoff, not problems,
                               "; ".join(problems) or "Ready"))
    return rows


def profile_usage(conn: sqlite3.Connection) -> dict[int, int]:
    """Quality profile id -> number of watched series using it."""
    rows = conn.execute("SELECT quality_profile_id, COUNT(*) FROM series WHERE watched = 1 "
                        "AND removed_from_sonarr = 0 AND quality_profile_id IS NOT NULL "
                        "GROUP BY quality_profile_id").fetchall()
    return {int(r[0]): int(r[1]) for r in rows}


def check_profiles(client: SonarrClient, conn: sqlite3.Connection, settings: db.Settings,
                   notify: Callable[[str, dict[str, Any]], None] | None = None) -> list[ProfileRow]:
    """Read-only check run after every check; stores the result for the dashboard.

    Sends one ``profile_warning`` alert per profile until it is fixed.
    """
    english = english_language_id(client.languages())
    rows = profile_rows(client.quality_profiles(), client.custom_formats(), english,
                        profile_usage(conn), int(settings.get("dub_format_score")))
    settings.set_state("profile_check", {"at": time.time(), "rows": [r.as_dict() for r in rows]})
    warned = set(settings.get("profile_warned") or [])
    for r in rows:
        if not r.ready and r.id not in warned and notify is not None:
            notify("profile_warning", {"profile": r.name, "reason": r.reason, "series": r.series})
            warned.add(r.id)
        if r.ready:
            warned.discard(r.id)
    settings.set_state("profile_warned", sorted(warned))
    return rows


# --------------------------------------------------------------------------
# Building changes
# --------------------------------------------------------------------------

def build_custom_format(schema: list[dict[str, Any]], name: str, dub_pattern: str) -> dict[str, Any]:
    """A custom format from Sonarr's template with one Release Title condition: the dub pattern.

    Sonarr applies a format only when a release matches at least one condition of
    *each* condition type, so adding a Language condition would make it require
    "dub in the title AND Sonarr labels it English". Releases titled just "DUAL"
    are usually labelled Japanese, so the format matches by title alone.
    """
    def template(impl: str) -> dict[str, Any]:
        for t in schema:
            if t.get("implementation") == impl:
                return copy.deepcopy(t)
        raise FixError(f"Sonarr has no {impl} template")

    def spec(impl: str, label: str, value: Any) -> dict[str, Any]:
        t = template(impl)
        fields = []
        for f in t.get("fields") or []:
            f = {k: v for k, v in f.items() if k in ("order", "name", "label", "value", "type")}
            if f.get("name") == "value":
                f["value"] = value
            elif f.get("name") == "exceptLanguage":
                f["value"] = False
            fields.append(f)
        return {"name": label, "implementation": impl, "implementationName": t.get("implementationName", impl),
                "negate": False, "required": False, "fields": fields}

    return {"name": name, "includeCustomFormatWhenRenaming": False, "specifications": [
        spec("ReleaseTitleSpecification", "Dub in title", dub_pattern)]}


BARE_DUAL_SAMPLE = "Show S01E01 1080p WEB-DL DUAL AAC2.0 H 264-VARYG"


def format_warnings(cf: dict[str, Any], english_id: int) -> list[str]:
    """Why a dub format may still leave real dubs unscored in Sonarr."""
    warnings = []
    specs = [sp for sp in cf.get("specifications") or [] if not sp.get("negate")]
    if any(sp.get("implementation") == "LanguageSpecification" and _field(sp, "value") == english_id
           for sp in specs):
        warnings.append("It needs Sonarr to label the release English. Releases titled just \"DUAL\" are "
                        "usually labelled Japanese, so Sonarr may still refuse them as \"not an upgrade\".")
    titles = [_field(sp, "value") for sp in specs if sp.get("implementation") == "ReleaseTitleSpecification"]
    matched = False
    for value in titles:
        try:
            if isinstance(value, str) and re.search(value, BARE_DUAL_SAMPLE, re.IGNORECASE):
                matched = True
        except re.error:
            continue
    if titles and not matched:
        warnings.append("Its title pattern doesn't match releases titled just \"DUAL\" (VARYG style).")
    return warnings


PROFILE_FIELDS = ("upgradeAllowed", "cutoffFormatScore")


def profile_after(profile: dict[str, Any], format_id: int, format_name: str, score: int,
                  enable_upgrades: bool, raise_cutoff: bool) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The full profile with only the dub score, upgrades and cutoff changed, and the diff lines."""
    after = copy.deepcopy(profile)
    diff = []
    items = after.setdefault("formatItems", [])
    item = next((i for i in items if int(i.get("format", -1)) == format_id), None)
    old_score = int(item.get("score") or 0) if item else 0
    if item is None:
        items.append({"format": format_id, "name": format_name, "score": score})
    else:
        item["score"] = score
    if old_score != score:
        diff.append({"field": f"score for {format_name}", "key": f"format:{format_id}",
                     "before": old_score, "after": score})
    if enable_upgrades and not after.get("upgradeAllowed"):
        after["upgradeAllowed"] = True
        diff.append({"field": "Upgrades allowed", "key": "upgradeAllowed", "before": False, "after": True})
    if raise_cutoff and int(after.get("cutoffFormatScore") or 0) < score:
        diff.append({"field": "Upgrade until custom format score", "key": "cutoffFormatScore",
                     "before": int(after.get("cutoffFormatScore") or 0), "after": score})
        after["cutoffFormatScore"] = score
    return after, diff


def _field_value(profile: dict[str, Any], key: str) -> Any:
    if key.startswith("format:"):
        fid = int(key.split(":", 1)[1])
        item = next((i for i in profile.get("formatItems") or [] if int(i.get("format", -1)) == fid), None)
        return int(item.get("score") or 0) if item else 0
    return profile.get(key)


def _set_field(profile: dict[str, Any], key: str, value: Any) -> None:
    if key.startswith("format:"):
        fid = int(key.split(":", 1)[1])
        for item in profile.get("formatItems") or []:
            if int(item.get("format", -1)) == fid:
                item["score"] = value
                return
        raise FixError("That format is no longer in the profile", 409)
    profile[key] = value


def _digest(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()


# --------------------------------------------------------------------------
# Preview and confirm
# --------------------------------------------------------------------------

@dataclass
class Pending:
    """A previewed change waiting for Confirm."""

    action: str
    user_id: int
    session_id: int
    expires: float
    data: dict[str, Any]


class Fixer:
    """Previews and confirmed writes for one Dubarr instance."""

    def __init__(self, database: db.Database, settings: db.Settings, client_factory: Callable[[], SonarrClient],
                 engine: Any = None, notify: Callable[[str, dict[str, Any]], None] | None = None,
                 clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.database = database
        self.settings = settings
        self.client_factory = client_factory
        self.engine = engine
        self.notify = notify or (lambda e, d: None)
        self.clock = clock
        self.sleep = sleep
        self._pending: dict[str, Pending] = {}

    @property
    def conn(self) -> sqlite3.Connection:
        """This thread's connection."""
        return self.database.conn()

    def client(self) -> SonarrClient:
        """A Sonarr client, or FixError when Sonarr isn't set up."""
        try:
            return self.client_factory()
        except SonarrError as err:
            raise FixError(err.message) from None

    # ------------------------------------------------------------ tokens

    def _issue(self, action: str, user_id: int, session_id: int, data: dict[str, Any]) -> str:
        now = self.clock()
        self._pending = {k: v for k, v in self._pending.items() if v.expires > now}
        token = secrets.token_urlsafe(24)
        self._pending[token] = Pending(action, user_id, session_id, now + TOKEN_TTL, data)
        return token

    def _take(self, token: str, user_id: int, session_id: int) -> Pending:
        key = str(token or "")
        pending = self._pending.get(key)
        if pending is None or pending.expires < self.clock():
            self._pending.pop(key, None)
            raise FixError("This preview has expired or was already used. Preview the change again.", 409)
        if pending.user_id != user_id or pending.session_id != session_id:
            # Refused, but the owner's preview stays usable.
            raise FixError("This preview belongs to another sign-in. Preview the change again.", 403)
        return self._pending.pop(key)

    # ------------------------------------------------------------ preview

    def preview(self, action: str, params: dict[str, Any], user_id: int, session_id: int) -> dict[str, Any]:
        """Build the exact change for ``action`` and return it with a confirm token."""
        builders = {"create_custom_format": self._preview_create, "update_profile": self._preview_profile,
                    "undo": self._preview_undo, "grab_anyway": self._preview_grab_anyway,
                    "manual_import": self._preview_import}
        if action not in builders:
            raise FixError("Unknown change")
        try:
            out = builders[action](params)
        except SonarrError as err:
            raise FixError(err.message, 502) from None
        if out.get("nothing_to_do"):
            return out
        out["confirm_token"] = self._issue(action, user_id, session_id, out.pop("_data"))
        out["action"] = action
        out["expires_in"] = TOKEN_TTL
        return out

    def _preview_create(self, params: dict[str, Any]) -> dict[str, Any]:
        client = self.client()
        name = str(params.get("name") or self.settings.get("dub_format_name")).strip()[:80]
        if not name:
            raise FixError("Give the format a name")
        existing = next((cf for cf in client.custom_formats() if str(cf.get("name", "")).lower() == name.lower()), None)
        if existing is not None:
            return {"nothing_to_do": True, "existing_id": existing["id"],
                    "summary": f"A custom format named '{name}' already exists in Sonarr. Use it in "
                               "Set score in profiles instead of creating another."}
        body = build_custom_format(client.custom_format_schema(), name, str(self.settings.get("dub_pattern")))
        return {"summary": f"Create a custom format '{name}' in Sonarr that matches releases whose title "
                           "matches your dub pattern (Dual Audio, DUAL, English Dub, JA+EN and similar), "
                           "however Sonarr labels their language.",
                "lines": [{"field": "New custom format", "before": "", "after": name}],
                "body": body, "_data": {"body": body, "name": name}}

    def _preview_profile(self, params: dict[str, Any]) -> dict[str, Any]:
        client = self.client()
        ids = params.get("profile_ids")
        if not isinstance(ids, list) or not ids:
            raise FixError("Tick at least one profile")
        try:
            format_id, score = int(params["format_id"]), int(params.get("score", self.settings.get("dub_format_score")))
        except (KeyError, TypeError, ValueError):
            raise FixError("Choose a dub format and a score") from None
        if not 1 <= score <= 100000:
            raise FixError("Score must be between 1 and 100000")
        usage = profile_usage(self.conn)
        formats = {int(cf["id"]): cf for cf in client.custom_formats()}
        if format_id not in formats:
            raise FixError("That custom format no longer exists in Sonarr", 409)
        changes, lines = [], []
        for pid in ids:
            pid = int(pid)
            if pid not in usage:
                raise FixError("Dubarr only changes profiles that a watched series uses", 403)
            before = client.quality_profile(pid)
            after, diff = profile_after(before, format_id, formats[format_id]["name"], score,
                                        bool(params.get("enable_upgrades", True)),
                                        bool(params.get("raise_cutoff", True)))
            if not diff:
                continue
            changes.append({"profile_id": pid, "name": before.get("name"), "before_digest": _digest(before),
                            "diff": diff})
            lines += [dict(d, profile=before.get("name")) for d in diff]
        if not changes:
            return {"nothing_to_do": True, "summary": "Those profiles already have these values."}
        return {"summary": f"Change {len(changes)} quality profile{'s' if len(changes) != 1 else ''} in Sonarr. "
                           "Nothing else in the profiles changes.",
                "lines": lines, "_data": {"changes": changes, "format_id": format_id, "score": score,
                                          "format_name": formats[format_id]["name"],
                                          "enable_upgrades": bool(params.get("enable_upgrades", True)),
                                          "raise_cutoff": bool(params.get("raise_cutoff", True))}}

    def _preview_undo(self, params: dict[str, Any]) -> dict[str, Any]:
        change = self._change(params.get("change_id"))
        client = self.client()
        if change["action"] == "update_profile":
            current = client.quality_profile(int(change["target_id"]))
            after = json.loads(change["after_json"])
            before = json.loads(change["before_json"])
            for key, value in after.items():
                if _field_value(current, key) != value:
                    raise FixError("That profile was changed in Sonarr since; Dubarr won't overwrite it", 409)
            lines = [{"field": k, "before": after[k], "after": before[k], "profile": current.get("name")}
                     for k in before]
            return {"summary": f"Put back the old values in '{current.get('name')}'.", "lines": lines,
                    "_data": {"change_id": change["id"], "digest": _digest(current)}}
        if change["action"] == "create_custom_format":
            fid = int(change["target_id"])
            if not any(int(cf["id"]) == fid for cf in client.custom_formats()):
                raise FixError("That custom format is already gone from Sonarr", 409)
            for p in client.quality_profiles():
                if _field_value(p, f"format:{fid}"):
                    raise FixError(f"'{p.get('name')}' still gives this format a score. Undo that first.", 409)
            return {"summary": "Delete the custom format Dubarr created.",
                    "lines": [{"field": "Custom format", "before": change["summary"], "after": "deleted"}],
                    "_data": {"change_id": change["id"]}}
        raise FixError("Only profile and custom format changes can be undone")

    def _find(self, find_id: Any, statuses: tuple[str, ...]) -> sqlite3.Row:
        try:
            row = self.conn.execute("SELECT * FROM finds WHERE id = ?", (int(find_id),)).fetchone()
        except (TypeError, ValueError):
            row = None
        if row is None:
            raise FixError("No such find", 404)
        if row["status"] not in statuses:
            raise FixError("That find can't be used for this any more", 409)
        return row

    def _preview_grab_anyway(self, params: dict[str, Any]) -> dict[str, Any]:
        f = self._find(params.get("find_id"), ("pending", "expired", "failed"))
        reasons = json.loads(f["sonarr_rejections_json"] or "[]")
        label = self.engine.find_label(f["id"]) if self.engine else f["release_title"]
        summary = (f"Send {f['release_title']} to Sonarr for {label} even though Sonarr rejects it. "
                   "Sonarr may still refuse to import it; then use Import anyway.")
        if "Unknown Series" in reasons:
            summary += (" Sonarr couldn't match this release's title to the show, so Dubarr tells Sonarr "
                        "which series and episode it is for. Check the title really is this show first.")
        return {"summary": summary,
                "lines": [{"field": "Sonarr's reason", "before": r, "after": ""} for r in reasons]
                         or [{"field": "Release", "before": "", "after": f["release_title"]}],
                "_data": {"find_id": f["id"]}}

    def _preview_import(self, params: dict[str, Any]) -> dict[str, Any]:
        f = self._find(params.get("find_id"), ("import_blocked",))
        if not f["download_id"]:
            raise FixError("Dubarr doesn't know which download this is yet", 409)
        client = self.client()
        files = client.manual_import_candidates(f["download_id"])
        if not files:
            raise FixError("Sonarr has no files waiting for this download any more", 409)
        lines = []
        for item in files:
            eps = item.get("episodes") or []
            current = []
            for e in eps:
                row = self.conn.execute("SELECT file_relative_path FROM episodes WHERE sonarr_episode_id = ?",
                                        (e.get("id"),)).fetchone()
                current.append(row[0] if row and row[0] else "no file")
            rejections = "; ".join(str(r.get("reason", r)) if isinstance(r, dict) else str(r)
                                   for r in item.get("rejections") or [])
            lines.append({"field": item.get("relativePath") or item.get("path"),
                          "before": ", ".join(current) or "no file",
                          "after": ", ".join(f"S{int(e.get('seasonNumber') or 0):02d}E{int(e.get('episodeNumber') or 0):02d}"
                                             for e in eps) or "no episode matched",
                          "note": rejections})
        if any(not (i.get("episodes") or []) for i in files):
            raise FixError("Sonarr couldn't match every file to an episode; import it in Sonarr's "
                           "Interactive Import instead", 409)
        return {"summary": f"Import {len(files)} file{'s' if len(files) != 1 else ''} from {f['release_title']} "
                           "over the current files, like Sonarr's Interactive Import does.",
                "lines": lines, "_data": {"find_id": f["id"], "digest": _digest(files)}}

    # ------------------------------------------------------------ confirm

    def confirm(self, token: str, user_id: int, session_id: int, username: str) -> dict[str, Any]:
        """Re-check and make the previewed change; returns a message and the change ids."""
        pending = self._take(token, user_id, session_id)
        handlers = {"create_custom_format": self._do_create, "update_profile": self._do_profile,
                    "undo": self._do_undo, "grab_anyway": self._do_grab_anyway,
                    "manual_import": self._do_import}
        try:
            return handlers[pending.action](pending.data, user_id, username)
        except SonarrError as err:
            raise FixError(f"Sonarr refused: {err.message}", 502) from None

    def _record(self, user_id: int, username: str, action: str, target_type: str, target_id: int | None,
                summary: str, before: Any, after: Any, code: int = 200) -> int:
        cur = self.conn.execute(
            "INSERT INTO sonarr_changes (ts, user_id, action, target_type, target_id, summary, before_json, "
            "after_json, sonarr_response_code) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (db.utcnow(), user_id, action, target_type, target_id, summary,
             json.dumps(before), json.dumps(after), code))
        db.log_activity(self.conn, "sonarr_change", f"{username}: {summary}")
        self.notify("sonarr_changed", {"user": username, "summary": summary})
        return int(cur.lastrowid)

    def _do_create(self, data: dict[str, Any], user_id: int, username: str) -> dict[str, Any]:
        client = self.client()
        if any(str(cf.get("name", "")).lower() == data["name"].lower() for cf in client.custom_formats()):
            raise FixError("A format with that name appeared in Sonarr since the preview", 409)
        created = client.create_custom_format(
            data["body"], confirmed=_issue_confirmed_write("create_custom_format", user_id))
        fid = int(created["id"])
        cid = self._record(user_id, username, "create_custom_format", "customformat", fid,
                           f"Created custom format '{data['name']}'", None, created, 201)
        return {"message": f"Created '{data['name']}' in Sonarr. Now give it a score in your profiles.",
                "format_id": fid, "change_ids": [cid]}

    def _do_profile(self, data: dict[str, Any], user_id: int, username: str) -> dict[str, Any]:
        client = self.client()
        # Re-read every profile first; refuse all if any changed since the preview.
        current = {c["profile_id"]: client.quality_profile(c["profile_id"]) for c in data["changes"]}
        for c in data["changes"]:
            if _digest(current[c["profile_id"]]) != c["before_digest"]:
                raise FixError(f"'{c['name']}' changed in Sonarr since the preview. Preview again.", 409)
        ids = []
        for c in data["changes"]:
            before = current[c["profile_id"]]
            after, diff = profile_after(before, data["format_id"], data["format_name"], data["score"],
                                        data["enable_upgrades"], data["raise_cutoff"])
            client.update_quality_profile(after, confirmed=_issue_confirmed_write("update_profile", user_id))
            ids.append(self._record(
                user_id, username, "update_profile", "qualityprofile", c["profile_id"],
                f"Changed profile '{c['name']}': " + ", ".join(f"{d['field']} {d['before']} → {d['after']}" for d in diff),
                {d["key"]: d["before"] for d in diff}, {d["key"]: d["after"] for d in diff}, 202))
        return {"message": f"Updated {len(ids)} profile{'s' if len(ids) != 1 else ''} in Sonarr.", "change_ids": ids}

    def _do_undo(self, data: dict[str, Any], user_id: int, username: str) -> dict[str, Any]:
        change = self._change(data["change_id"])
        client = self.client()
        if change["action"] == "update_profile":
            profile = client.quality_profile(int(change["target_id"]))
            if _digest(profile) != data["digest"]:
                raise FixError("That profile changed in Sonarr since the preview. Preview again.", 409)
            before = json.loads(change["before_json"])
            restored = copy.deepcopy(profile)
            for key, value in before.items():
                _set_field(restored, key, value)
            client.update_quality_profile(restored, confirmed=_issue_confirmed_write("undo", user_id), action="undo")
            summary = f"Undid a change to profile '{profile.get('name')}'"
        else:
            fid = int(change["target_id"])
            for p in client.quality_profiles():
                if _field_value(p, f"format:{fid}"):
                    raise FixError(f"'{p.get('name')}' now gives this format a score. Undo that first.", 409)
            client.delete_custom_format(fid, confirmed=_issue_confirmed_write("undo", user_id))
            summary = "Deleted the custom format Dubarr created"
        self.conn.execute("UPDATE sonarr_changes SET undone_at = ? WHERE id = ?", (db.utcnow(), change["id"]))
        cid = self._record(user_id, username, "undo", change["target_type"], change["target_id"], summary,
                           json.loads(change["after_json"]), json.loads(change["before_json"]))
        return {"message": summary + ".", "change_ids": [cid]}

    def _do_grab_anyway(self, data: dict[str, Any], user_id: int, username: str) -> dict[str, Any]:
        f = self._find(data["find_id"], ("pending", "expired", "failed"))
        client = self.client()
        if f["status"] != "pending":
            self.conn.execute("UPDATE finds SET status = 'pending' WHERE id = ?", (f["id"],))
        fresh = self.engine.refresh_release(client, f["id"])
        if fresh != "ok":
            raise FixError("The release is no longer offered by the indexer; the episode will be searched "
                           "again" if fresh == "expired" else "Couldn't search again; try in a minute", 409)
        cw = _issue_confirmed_write("grab_anyway", user_id)
        ok = self.engine.grab(client, f["id"], send=lambda guid, idx, sid, eid: client.grab_anyway(
            guid, idx, sid, eid, confirmed=cw))
        if not ok:
            row = self.conn.execute("SELECT error FROM finds WHERE id = ?", (f["id"],)).fetchone()
            raise FixError(f"Sonarr refused the grab: {row[0]}", 502)
        cid = self._record(user_id, username, "grab_anyway", "find", f["id"],
                           f"Grab anyway: {f['release_title']}", None, {"find_id": f["id"]})
        return {"message": "Sent to Sonarr.", "change_ids": [cid]}

    def _do_import(self, data: dict[str, Any], user_id: int, username: str) -> dict[str, Any]:
        f = self._find(data["find_id"], ("import_blocked",))
        client = self.client()
        files = client.manual_import_candidates(f["download_id"])
        if _digest(files) != data["digest"]:
            raise FixError("The waiting files changed since the preview. Preview again.", 409)
        series_id = int(f["series_id"])
        body = [{"path": i.get("path"), "seriesId": (i.get("series") or {}).get("id", series_id),
                 "episodeIds": [int(e["id"]) for e in i.get("episodes") or []],
                 "quality": i.get("quality"), "languages": i.get("languages") or [],
                 "releaseGroup": i.get("releaseGroup"), "downloadId": f["download_id"],
                 "indexerFlags": int(i.get("indexerFlags") or 0),
                 "releaseType": i.get("releaseType") or "singleEpisode"} for i in files]
        cmd = client.manual_import(body, confirmed=_issue_confirmed_write("manual_import", user_id))
        status = self._wait_command(client, cmd)
        self.conn.execute("UPDATE finds SET status = 'importing', error = NULL WHERE id = ?", (f["id"],))
        cid = self._record(user_id, username, "manual_import", "find", f["id"],
                           f"Import anyway: {len(body)} file(s) from {f['release_title']}",
                           None, {"files": body, "command": status})
        word = {"completed": "Sonarr imported it", "failed": "Sonarr's import failed"}.get(
            status.get("status", ""), "Sonarr is importing it")
        return {"message": f"{word}.", "change_ids": [cid], "command": status}

    def _wait_command(self, client: SonarrClient, cmd: dict[str, Any]) -> dict[str, Any]:
        cid = cmd.get("id") if isinstance(cmd, dict) else None
        status = cmd if isinstance(cmd, dict) else {}
        if cid is None:
            return status
        deadline = self.clock() + COMMAND_WAIT_SECONDS
        while status.get("status") in ("queued", "started") and self.clock() < deadline:
            self.sleep(1)
            status = client.command_status(int(cid))
        return {k: status.get(k) for k in ("id", "status", "result", "message")}

    # ------------------------------------------------------------ change log

    def _change(self, change_id: Any) -> sqlite3.Row:
        try:
            row = self.conn.execute("SELECT * FROM sonarr_changes WHERE id = ?", (int(change_id),)).fetchone()
        except (TypeError, ValueError):
            row = None
        if row is None:
            raise FixError("No such change", 404)
        if row["undone_at"]:
            raise FixError("That change was already undone", 409)
        if row["action"] not in ("update_profile", "create_custom_format"):
            raise FixError("Only profile and custom format changes can be undone")
        return row

    def changes(self, limit: int = 100) -> list[dict[str, Any]]:
        """The change log, newest first, with whether Undo is offered."""
        rows = self.conn.execute(
            "SELECT c.*, u.username FROM sonarr_changes c LEFT JOIN users u ON u.id = c.user_id "
            "ORDER BY c.id DESC LIMIT ?", (limit,)).fetchall()
        return [{"id": r["id"], "ts": r["ts"], "user": r["username"], "action": r["action"],
                 "summary": r["summary"], "undone_at": r["undone_at"],
                 "can_undo": r["action"] in ("update_profile", "create_custom_format") and not r["undone_at"]}
                for r in rows]

    def profiles_view(self) -> dict[str, Any]:
        """Profile check table (fresh from Sonarr) plus the dub formats to choose from."""
        client = self.client()
        try:
            english = english_language_id(client.languages())
            formats = client.custom_formats()
            rows = profile_rows(client.quality_profiles(), formats, english, profile_usage(self.conn),
                                int(self.settings.get("dub_format_score")))
        except SonarrError as err:
            raise FixError(err.message, 502) from None
        self.settings.set_state("profile_check", {"at": self.clock(), "rows": [r.as_dict() for r in rows]})
        dub = [{"id": cf["id"], "name": cf["name"], "warnings": format_warnings(cf, english)}
               for cf in formats if is_dub_format(cf, english)]
        return {"profiles": [r.as_dict() for r in rows], "dub_formats": dub,
                "format_name": self.settings.get("dub_format_name"),
                "min_score": int(self.settings.get("dub_format_score"))}
