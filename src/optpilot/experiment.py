"""Public versioned Study API shared by the CLI and the desktop bridge.

A project manifest describes editable inputs. Review resolves every selection to
immutable versions in the project store. Admission and execution only need that
store. The native runner evaluates trusted local Python code.
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import os
import hashlib
import json
from tempfile import TemporaryDirectory

from ._experiment_catalog import MANIFEST, discover, entry_file, safe_path, save, text_value
from ._experiment_draft import checkout, draft_diff, save_derived
from ._experiment_execution import Cancelled, check_cancelled, run_native
from ._experiment_store import (database, get_review, get_run, get_trials, now, put_trial,
                                transaction, version_info, version_row)
from ._experiment_study import review, schedule
from . import experiment_resource_plan as resources
from ._content_identity import BlobRef, request_digest

from ._experiment_queries import (aggregate as aggregate, detail, graph, run_summary, version, version_file,
                                  history, graph_page, trial_page, run_references, version_page,
                                  summary, trial_evidence, trial_charts, generation_page, selection_for_run as selection_for_run)

TERMINAL = {"succeeded", "failed", "cancelled"}


def admit(store, review_id, run_id):
    text_value(run_id, "runId")
    with database(store) as db, transaction(db):
        study = get_review(db, review_id)
        created = db.execute(
            "INSERT OR IGNORE INTO runs(id,review,state,created) VALUES (?,?,'queued',?)",
            (run_id, review_id, now()),
        ).rowcount
        row = get_run(db, run_id)
        if row["review"] != review_id:
            raise ValueError("Run ID is already bound to another Study revision.")
        if created:
            for candidate in study["candidateVersionIds"]:
                schedule(db, run_id, study, candidate)
        return run_summary(db, row, study)


@contextmanager
def run_lock(store, run_id, *, blocking=True):
    directory = Path(store) / "locks"
    directory.mkdir(exist_ok=True)
    path = directory / request_digest(run_id)
    with path.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt
            # Windows range locks also prevent reading another holder's byte.
            # The CRT permits locking past EOF, including an empty lock file.
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK, 1)
            except PermissionError:
                if blocking:
                    raise
                yield False
                return
        else:
            import fcntl
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            except BlockingIOError:
                if blocking:
                    raise
                yield False
                return
        try:
            yield True
        finally:
            if os.name == "nt":
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def finish(db, run_id, state, error=None):
    if state == "cancelled":
        for trial in get_trials(db, run_id):
            if trial["state"] in ("queued", "running"):
                if trial["attempts"] and trial["attempts"][-1]["state"] == "running":
                    trial["attempts"][-1].update(state="cancelled", finishedAt=now())
                trial["state"] = "cancelled"
                put_trial(db, run_id, trial)
    db.execute("UPDATE runs SET state=?, finished=?, error=? WHERE id=?", (state, now(), error, run_id))


def _wait(db, run_id, reason):
    with transaction(db):
        db.execute("UPDATE runs SET state='waiting', error=?, finished=NULL WHERE id=?", (str(reason), run_id))
        return bool(get_run(db, run_id)["cancelled"])


def _cancel_execution(db, store, run_id, study):
    if study["runner"] == "harbor":
        from .harbor_runner import job_root
        from ._harbor_supervisor import claim
        directory = job_root(store, run_id)
        if directory.exists():
            (directory / "cancel").touch()
            if not (directory / "exit.json").is_file():
                with claim(directory) as supervisor:
                    if supervisor is None:
                        raise resources.ResourceWait("Waiting for the Harbor supervisor to confirm cancellation.")
    with transaction(db):
        if study.get("sshTarget"):
            from .experiment_ssh import cancel_pending
            cancel_pending(db, run_id)
        if study["runner"] == "manual":
            from .experiment_manual import cancel_work
            cancel_work(db, run_id)
        resources.close_open(db, run_id, "cancelled")
        finish(db, run_id, "cancelled")


def _cancel_or_wait(db, store, run_id, study):
    try:
        _cancel_execution(db, store, run_id, study)
    except resources.ResourceWait as exc:
        _wait(db, run_id, exc)


def execute(store, review_id, run_id):
    admit(store, review_id, run_id)
    with run_lock(store, run_id), database(store) as db:
        resources.recover_settlements(db, run_id)
        row = get_run(db, run_id)
        if row["state"] not in TERMINAL:
            study = get_review(db, review_id)
            try:
                with transaction(db):
                    check_cancelled(db, run_id)
                    db.execute("UPDATE runs SET state='running', error=NULL WHERE id=?", (run_id,))
                resources.launch_plan(db, run_id, study)
                if study["runner"] == "harbor":
                    from .harbor_runner import controller
                    handle = resources.begin_harbor(db, run_id, study)
                    controller(db, store, run_id, study)
                elif study["runner"] == "manual":
                    from .experiment_manual import advance
                    if not advance(db, store, run_id, study):
                        raise resources.ResourceWait("Waiting for the operator to claim or complete a work order.")
                else:
                    run_native(db, run_id, study)
                with transaction(db):
                    check_cancelled(db, run_id)
                    failed = [t for t in get_trials(db, run_id) if t["state"] == "failed"]
                    error = f"{len(failed)} Trial(s) failed. {failed[0]['error']}" if failed else None
                    state = "failed" if failed else "succeeded"
                    if study["runner"] == "harbor":
                        resources.finish_resources(db, handle, state)
                    finish(db, run_id, state, error)
            except resources.ResourceWait as exc:
                if _wait(db, run_id, exc):
                    _cancel_or_wait(db, store, run_id, study)
            except Cancelled:
                _cancel_or_wait(db, store, run_id, study)
            except (ValueError, RuntimeError, OSError, ArithmeticError) as exc:
                try:
                    with transaction(db):
                        resources.close_open(db, run_id, "failed")
                        finish(db, run_id, "failed", str(exc))
                except resources.ResourceWait as pending:
                    _wait(db, run_id, pending)
            resources.recover_settlements(db, run_id)
    return detail(store, run_id)


def cancel(store, run_id):
    with database(store) as db, transaction(db):
        row = get_run(db, run_id)
        if row["state"] not in TERMINAL:
            db.execute("UPDATE runs SET cancelled=1 WHERE id=?", (run_id,))
            if row["state"] == "running" and get_review(db, row["review"])["runner"] == "harbor":
                from .harbor_runner import job_root
                directory = job_root(store, run_id)
                directory.mkdir(parents=True, exist_ok=True)
                (directory / "cancel").touch()
        result = run_summary(db, get_run(db, run_id))
    if result["state"] not in TERMINAL:
        # If the controller is alive, it will consume the cancellation flag.
        # If it died, reconcile durable receipts under the same execution lock.
        with run_lock(store, run_id, blocking=result["state"] != "running") as claimed:
            if claimed:
                with database(store) as db:
                    row = get_run(db, run_id)
                    if row["state"] not in TERMINAL:
                        _cancel_or_wait(db, store, run_id, get_review(db, row["review"]))
                    resources.recover_settlements(db, run_id)
                    result = run_summary(db, get_run(db, run_id))
    return result


def export_version_files(store, version_id, destination):
    """Stage saved blobs for the desktop's read-only virtual filesystem."""
    destination = Path(destination)
    destination.mkdir(mode=0o700)
    with database(store) as db:
        row = version_row(db, version_id)
        spec = json.loads(row["spec"])
        files = []
        for path, ref in sorted(spec["fileRefs"].items()):
            safe_path(path)
            data = db.execute("SELECT bytes FROM blobs WHERE id=?", (ref,)).fetchone()[0]
            if str(BlobRef.from_bytes(data)) != ref:
                raise ValueError(f"Saved file failed its integrity check at {path!r}.")
            digest = hashlib.sha256(data).hexdigest()
            blob = destination / digest
            if not blob.exists():
                blob.write_bytes(data)
                blob.chmod(0o400)
            files.append({"path": path, "blob": digest, "size": len(data)})
        preferred = next((entry_file(spec[field]) for field in ("entrypoint", "evaluator") if spec.get(field)), None)
        if spec.get("runner") == "harbor":
            preferred = spec["harborTask"] + "/instruction.md"
        if preferred not in spec["fileRefs"]:
            preferred = next((file["path"] for file in files
                              if file["path"].rsplit("/", 1)[-1].lower() in {"readme.md", "instruction.md"}), None)
        (destination / "index.json").write_text(json.dumps({"files": files, "preferred": preferred}), encoding="utf-8")
    return {"name": version_info(row)["name"], "fileCount": len(files)}


def validate_manifest(path):
    """Resolve and validate the entire project in a disposable store."""
    path = Path(path)
    if path.name != MANIFEST or not path.is_file():
        raise ValueError(f"Expected an existing {MANIFEST} file.")
    with TemporaryDirectory(prefix="optpilot-validation-") as store:
        found = discover(path.parent, store)
        study_ids = [study["id"] for study in found["studies"]]
        if len(study_ids) != len(set(study_ids)):
            raise ValueError("Study ids must be unique.")
        for study_id in study_ids:
            review(path.parent, store, study_id)


__all__ = ["admit", "cancel", "checkout", "detail", "discover", "draft_diff", "execute", "graph", "review",
           "save", "save_derived", "validate_manifest", "version", "version_file",
           "history", "graph_page", "trial_page", "run_references", "version_page",
           "summary", "trial_evidence", "trial_charts", "generation_page"]


def refresh_results(store, run_id):
    """Re-read actual Harbor receipts after a runner/importer update; never launch work."""
    from .harbor_runner import job_root, read_completed
    with run_lock(store, run_id), database(store) as db:
        row = get_run(db, run_id)
        study = get_review(db, row["review"])
        if study["runner"] != "harbor" or row["state"] not in TERMINAL:
            raise ValueError("Refresh requires a completed managed Harbor evaluation.")
        directory = job_root(store, run_id)
        if not (directory / "jobs/evaluation/result.json").is_file():
            raise ValueError("The original Harbor job receipts are not available.")
        read_completed(db, run_id, directory, study)
        if row["state"] != "cancelled":
            failed = [t for t in get_trials(db, run_id) if t["state"] == "failed"]
            with transaction(db):
                db.execute("UPDATE runs SET state=?,error=? WHERE id=?",
                           ("failed" if failed else "succeeded",
                            f"{len(failed)} Trial(s) failed. {failed[0]['error']}" if failed else None, run_id))
    return detail(store, run_id)
