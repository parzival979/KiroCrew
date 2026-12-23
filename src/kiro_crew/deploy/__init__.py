"""KiroCrew core deploy module — AWS deploy engine, profiles, and route handlers.

Core owns the AWS deploy layer directly; the "Artifact Deploy" page lives
at ``/artifacts/deploy`` in the main dashboard.
"""

from __future__ import annotations

import logging
import os
import shutil
from pathlib import Path

from kiro_crew import platform_compat
from kiro_crew.config.paths import config_dir
from kiro_crew.platform_compat import (
    ensure_owner_rwx_dirs,
    is_link_or_junction,
    rmtree_force,
    unlink_link_or_junction,
)

logger = logging.getLogger(__name__)

_SKILLS_DIR = Path(__file__).resolve().parent / "skills"


_MANAGED_MARKER = ".kirocrew-managed"


def _clear_refresh_slot(slot: Path) -> bool:
    """Remove what a refresh left at *slot*; True when the name is free afterwards.

    The slot's own marker proves this module made it, and it goes last, so a
    removal that stops part way can be finished later. A folder without the
    marker is not ours: ``rmdir`` takes it only when it is empty.
    """
    if not os.path.lexists(slot):
        return True
    if is_link_or_junction(slot):
        return False
    marker = slot / _MANAGED_MARKER
    try:
        if marker.is_file():
            for tree in (slot / "new", slot / "old"):
                if tree.exists():  # rmtree_force warns about a missing one
                    rmtree_force(tree)
            if os.listdir(slot) != [_MANAGED_MARKER]:
                return False
            marker.unlink()
        slot.rmdir()
    except OSError:
        return False
    return True


def _stage_copy(skill_dir: Path, slot: Path) -> Path:
    """Build the complete, marked copy of *skill_dir* in a new *slot*."""
    slot.mkdir()
    (slot / _MANAGED_MARKER).write_text("")
    new = slot / "new"
    # Always copy (not symlink) so realpath stays within skill root.
    shutil.copytree(skill_dir, new)
    # copytree preserves source modes verbatim, so a read-only install source
    # (0o555 -- a Nix store path, a read-only mount) yields a copy whose
    # directories reject the marker write and, on macOS, the rename.
    ensure_owner_rwx_dirs(new)
    # Write the managed marker so future refreshes know it's ours
    (new / _MANAGED_MARKER).write_text("")
    return new


def _publish_copy(new: Path, link: Path, slot: Path) -> None:
    """Swap the finished copy *new* in at *link*, by renames only.

    Windows refuses to rename a folder while another process holds a file in it
    open, and a refused rename changes nothing. Deleting in place would instead
    stop part way, with the marker and other files already gone.
    """
    # Lazy for the same import budget as ``read_uninstalled`` below.
    from kiro_crew.atomic_write import rename_with_retry

    old = slot / "old"
    if link.exists():
        # macOS refuses to rename a folder its owner cannot write.
        ensure_owner_rwx_dirs(link)
        rename_with_retry(link, old)
    try:
        rename_with_retry(new, link)
    except OSError:
        if old.exists():
            rename_with_retry(old, link)
        raise


def _register_core_skills(only: str | None = None) -> None:
    """Idempotently install deploy skills into <home>/skills/.

    ``only`` limits the pass to that one skill, so restoring one deleted skill
    does not replace every other managed copy under a live gateway.

    Always copies (never symlinks) so that _find_skills' realpath containment
    check sees the skill files as living inside the skill root. A symlink whose
    target is in site-packages resolves outside the root and gets pruned.

    Called at gateway startup. Uses config_dir() so pods/tests isolate correctly.

    Safety: only removes/replaces directories that contain a `.kirocrew-managed`
    marker file (written by us on creation). User-placed directories with the
    same name are left untouched with a warning. The hidden work folder
    ``.<skill>.kirocrew-refresh`` carries the same marker and follows the same rule.
    """
    target = config_dir() / "skills"
    target.mkdir(parents=True, exist_ok=True)
    # Imported here, not at the top: ``kiro_crew.deploy`` loads on mcp-core's tool-list
    # path, which test_mcp_listing_import_budget holds to a module ceiling.
    from kiro_crew.skills_uninstalled import read_uninstalled

    # Same contract as the builtin sync: a deploy skill the user deleted from
    # the dashboard is not reinstalled behind their back.
    uninstalled = read_uninstalled(target)

    for skill_dir in _SKILLS_DIR.iterdir():
        if not skill_dir.is_dir():
            continue
        if only is not None and skill_dir.name != only:
            continue
        # What an interrupted refresh left. Before the uninstalled check, so
        # deleting the skill does not strand it.
        slot = target / f".{skill_dir.name}.kirocrew-refresh"
        slot_free = _clear_refresh_slot(slot)
        if skill_dir.name in uninstalled:
            continue
        link = target / skill_dir.name

        # Migration: if an existing entry is a LINK (from older versions, or
        # an app whose skill shares this name -- apps/bridges_skills.py publishes
        # ``<home>/skills/<skill>`` through ``symlink_or_junction``, which is
        # a directory JUNCTION on unelevated Windows), detach it and replace
        # it with a fresh copy regardless of target match. Link-first, and
        # through the junction-aware pair: ``is_symlink()`` answers False for
        # a junction, so a live one reached the ``exists()`` branch below and
        # ``rmtree_force`` refused it (stdlib rmtree will not descend a
        # junction root), aborting gateway startup; a dangling one answers
        # False to ``exists()`` too, fell through every branch, and the
        # copytree crashed on the surviving entry with FileExistsError.
        # ``unlink_link_or_junction`` removes the LINK, never its target.
        is_link = is_link_or_junction(link)
        if not is_link and link.exists():
            # Real directory exists at that name — only remove if we created it
            if not (link / _MANAGED_MARKER).exists():
                logger.warning(
                    "Skipping deploy skill %s: user-placed directory at %s "
                    "(remove it manually to allow KiroCrew to manage this skill)",
                    skill_dir.name,
                    link,
                )
                continue
        if not slot_free:
            logger.warning(
                "Did not refresh deploy skill %s: %s is in the way. Remove it if it stays "
                "there; the next start tries again",
                skill_dir.name,
                slot,
            )
            continue

        try:
            # Complete before anything installed is touched, so a copy that
            # fails (a full disk) leaves the installed one as it was.
            new = _stage_copy(skill_dir, slot)
            if is_link:
                unlink_link_or_junction(link)
            try:
                _publish_copy(new, link, slot)
            except PermissionError as exc:
                if not platform_compat.IS_WINDOWS:
                    raise
                logger.warning(
                    "Did not refresh deploy skill %s at %s: Windows refused to move a folder, "
                    "usually because another program holds a file open. "
                    "The next start tries the refresh again (%s)",
                    skill_dir.name,
                    link,
                    exc,
                )
                continue
            logger.debug("Copied deploy skill %s", skill_dir.name)
        except OSError:
            logger.error("Failed to install deploy skill %s", skill_dir.name)
            raise
        finally:
            # What cannot be removed now goes on a later pass.
            _clear_refresh_slot(slot)
