#!/usr/bin/env python
"""
Set ``PublicationPage.page_type`` from assigned collections.

Classification (same as ``data_exporter.export_publications_to_csv``):

- ``data`` if any collection has slug ``collection-donnees``, or its parent
  slug is ``collection-donnees``
- else ``publication``
- never ``source`` / ``other``

Sanity check (required flags):

- pages classified ``data`` must be children of ``--data-index-id``
- pages classified ``publication`` must be children of
  ``--publication-index-id``
- mismatches are logged as errors and not updated

Defaults:
- ``--wagtail-project-root``: ``../agreste`` (optional)
- ``--log-file``:
  ``data_migration/output/set_publication_page_type_<timestamp>.csv``
  (errors also written to ``*_errors.csv``)

Usage::

    just set_publication_page_type \\
        --data-index-id 42 \\
        --publication-index-id 30 \\
        --dry-run

    just set_publication_page_type \\
        --data-index-id 42 \\
        --publication-index-id 30 \\
        --scalingo-app agreste-test
"""

from __future__ import annotations

import argparse
import csv
from pathlib import Path
from typing import TextIO

from scalingo_env_setup import (
    add_scalingo_app_args,
    configure_database_url,
    ensure_ssh_tunnel,
)

configure_database_url()

from django_setup import setup_django

setup_django(__file__)
ensure_ssh_tunnel()

from django.utils import timezone  # noqa: E402

from publications.models import (  # noqa: E402
    PublicationIndexPage,
    PublicationPage,
    PublicationPageType,
)

DONNEES_COLLECTION_SLUG = "collection-donnees"
DEFAULT_OUTPUT_DIR = Path("data_migration/output")

ACTION_UPDATED = "updated"
ACTION_WOULD_UPDATE = "would_update"
ACTION_NOOP = "noop"

LOG_FIELDNAMES = [
    "id",
    "disaron_id",
    "old_page_type",
    "new_page_type",
    "index_id",
    "action",
]
ERROR_FIELDNAMES = [
    "id",
    "disaron_id",
    "new_page_type",
    "expected_index_id",
    "actual_index_id",
    "error",
]


def migration_log_path(*, override: Path | str | None = None, started_at=None) -> Path:
    if override is not None:
        return Path(override)
    started_at = started_at or timezone.now()
    stamp = started_at.strftime("%Y-%m-%dT%H-%M-%S")
    DEFAULT_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    return DEFAULT_OUTPUT_DIR / f"set_publication_page_type_{stamp}.csv"


def errors_log_path(log_path: Path) -> Path:
    return log_path.with_name(f"{log_path.stem}_errors{log_path.suffix or '.csv'}")


def resolve_publication_pages():
    """PublicationPages that are direct children of any PublicationIndexPage."""
    pages = PublicationPage.objects.none()
    for index in PublicationIndexPage.objects.all().order_by("id"):
        pages = pages | PublicationPage.objects.child_of(index)
    return (
        pages.order_by("id")
        .distinct()
        .prefetch_related("collections", "collections__parent")
    )


def classify_page_type(page: PublicationPage) -> str:
    for collection in page.collections.all():
        slug = (getattr(collection, "slug", None) or "").strip()
        if slug == DONNEES_COLLECTION_SLUG:
            return PublicationPageType.DATA
        parent = getattr(collection, "parent", None)
        parent_slug = (getattr(parent, "slug", None) or "").strip() if parent else ""
        if parent_slug == DONNEES_COLLECTION_SLUG:
            return PublicationPageType.DATA
    return PublicationPageType.PUBLICATION


def parent_index_id(page: PublicationPage) -> int | None:
    parent = page.get_parent()
    if parent is None:
        return None
    return int(parent.id)


def expected_index_id_for_type(
    page_type: str,
    *,
    data_index_id: int,
    publication_index_id: int,
) -> int:
    if page_type == PublicationPageType.DATA:
        return data_index_id
    return publication_index_id


def apply_page_type(
    page: PublicationPage,
    new_page_type: str,
    *,
    dry_run: bool,
) -> str:
    """Return action string. Caller must already have passed sanity checks."""
    old = (getattr(page, "page_type", None) or "").strip()
    if old == new_page_type:
        return ACTION_NOOP
    if dry_run:
        return ACTION_WOULD_UPDATE
    page.page_type = new_page_type
    revision = page.save_revision()
    if page.live:
        revision.publish()
    return ACTION_UPDATED


def run(
    pages,
    *,
    data_index_id: int,
    publication_index_id: int,
    dry_run: bool,
    log_file: TextIO,
    errors_file: TextIO,
    total: int,
) -> tuple[int, int, int, int]:
    """Returns (scanned, updated_or_would, noop, errors)."""
    log_writer = csv.DictWriter(log_file, fieldnames=LOG_FIELDNAMES)
    log_writer.writeheader()
    error_writer = csv.DictWriter(errors_file, fieldnames=ERROR_FIELDNAMES)
    error_writer.writeheader()

    scanned = 0
    changed = 0
    noop = 0
    errors = 0
    mode_prefix = "[DRY RUN] " if dry_run else ""

    # Do not use .iterator(): prefetch_related("collections") must stay active.
    for page in pages:
        scanned += 1
        disaron_id = (getattr(page, "disaron_id", None) or "").strip()
        old_page_type = (getattr(page, "page_type", None) or "").strip()
        new_page_type = classify_page_type(page)
        actual_index = parent_index_id(page)
        expected_index = expected_index_id_for_type(
            new_page_type,
            data_index_id=data_index_id,
            publication_index_id=publication_index_id,
        )
        progress = f"[{scanned}/{total}]"

        if actual_index != expected_index:
            errors += 1
            error_msg = (
                f"page classified as {new_page_type!r} but parent index "
                f"is {actual_index!r}, expected {expected_index}"
            )
            error_writer.writerow(
                {
                    "id": page.id,
                    "disaron_id": disaron_id,
                    "new_page_type": new_page_type,
                    "expected_index_id": expected_index,
                    "actual_index_id": "" if actual_index is None else actual_index,
                    "error": error_msg,
                }
            )
            errors_file.flush()
            print(
                f"{mode_prefix}{progress} ERROR id={page.id} "
                f"disaron_id={disaron_id!r} {error_msg}",
                flush=True,
            )
            continue

        action = apply_page_type(page, new_page_type, dry_run=dry_run)
        if action == ACTION_NOOP:
            noop += 1
        else:
            changed += 1
        log_writer.writerow(
            {
                "id": page.id,
                "disaron_id": disaron_id,
                "old_page_type": old_page_type,
                "new_page_type": new_page_type,
                "index_id": actual_index,
                "action": action,
            }
        )
        log_file.flush()
        print(
            f"{mode_prefix}{progress} {action} id={page.id} "
            f"disaron_id={disaron_id!r} "
            f"page_type={old_page_type!r}->{new_page_type!r}",
            flush=True,
        )

    return scanned, changed, noop, errors


def _require_index(index_id: int, *, label: str) -> PublicationIndexPage:
    try:
        return PublicationIndexPage.objects.get(id=index_id)
    except PublicationIndexPage.DoesNotExist as exc:
        raise SystemExit(
            f"ERROR: {label} id={index_id} is not a PublicationIndexPage"
        ) from exc


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--wagtail-project-root",
        type=str,
        default="../agreste",
        help=(
            "Root directory of the Wagtail/Django project "
            "(contains config/settings.py). "
            "Default: ../agreste."
        ),
    )
    parser.add_argument(
        "--data-index-id",
        type=int,
        required=True,
        help="PublicationIndexPage id expected for pages classified as data",
    )
    parser.add_argument(
        "--publication-index-id",
        type=int,
        required=True,
        help=(
            "PublicationIndexPage id expected for pages classified as publication"
        ),
    )
    add_scalingo_app_args(parser)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Classify and log without writing page revisions",
    )
    parser.add_argument(
        "--log-file",
        type=str,
        default="",
        help=(
            "CSV log path. Default: "
            "data_migration/output/set_publication_page_type_<timestamp>.csv"
        ),
    )
    args = parser.parse_args()
    _ = (args.scalingo_app, args.database_port)  # consumed via sys.argv earlier

    data_index = _require_index(args.data_index_id, label="--data-index-id")
    publication_index = _require_index(
        args.publication_index_id, label="--publication-index-id"
    )
    if data_index.id == publication_index.id:
        raise SystemExit(
            "ERROR: --data-index-id and --publication-index-id must differ"
        )

    pages = resolve_publication_pages()
    page_count = pages.count()
    mode_prefix = "[DRY RUN] " if args.dry_run else ""
    answer = input(
        f"{mode_prefix}About to set page_type on {page_count} PublicationPage(s) "
        f"(data index={data_index.id} {data_index.title!r}, "
        f"publication index={publication_index.id} {publication_index.title!r}). "
        "Type 'yes' to confirm: "
    ).strip()
    if answer.lower() != "yes":
        print(f"{mode_prefix}Cancelled.")
        return 0

    log_path = migration_log_path(
        override=Path(args.log_file).resolve() if args.log_file else None
    )
    errors_path = errors_log_path(log_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)

    with (
        log_path.open("w", encoding="utf-8", newline="") as log_file,
        errors_path.open("w", encoding="utf-8", newline="") as errors_file,
    ):
        scanned, changed, noop, errors = run(
            pages,
            data_index_id=data_index.id,
            publication_index_id=publication_index.id,
            dry_run=args.dry_run,
            log_file=log_file,
            errors_file=errors_file,
            total=page_count,
        )

    action = "Would update" if args.dry_run else "Updated"
    print(
        f"{mode_prefix}Scanned {scanned} page(s); "
        f"{action} {changed}; noop {noop}; errors {errors}."
    )
    print(f"Wrote log {log_path}")
    print(f"Wrote errors log {errors_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
