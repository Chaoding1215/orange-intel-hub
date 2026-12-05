"""One-shot migration tool: upload all local data/ archive files to Google Drive, update .env, and clean local data/."""

from __future__ import annotations

import argparse
import logging
import re
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

if str(Path(__file__).resolve().parent.parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.config_utils import load_settings
from backend.storage_backend import GDriveStorageBackend

logger = logging.getLogger(__name__)


def _update_env_file(env_path: Path, updates: dict[str, str]) -> None:
    lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
    seen: set[str] = set()
    new_lines: list[str] = []
    for line in lines:
        m = re.match(r"^\s*([A-Za-z0-9_]+)\s*=", line)
        if m and m.group(1) in updates:
            key = m.group(1)
            new_lines.append(f"{key}={updates[key]}")
            seen.add(key)
        else:
            new_lines.append(line)
    for k, v in updates.items():
        if k not in seen:
            new_lines.append(f"{k}={v}")
    env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")


def _cleanup_local_data_dir(data_dir: Path) -> int:
    """Remove all generated files & subfolders under data/ while keeping .gitkeep skeletons."""
    removed = 0
    for item in list(data_dir.rglob("*")):
        if item.is_file() and item.name != ".gitkeep":
            item.unlink(missing_ok=True)
            removed += 1
    # Remove empty subdirectories that do not contain .gitkeep
    dirs = sorted([d for d in data_dir.rglob("*") if d.is_dir()], key=lambda p: len(p.parts), reverse=True)
    for d in dirs:
        if d.name in ("archive", "feed", "snapshots", "analytics", "reports"):
            continue
        try:
            if not any(d.iterdir()):
                d.rmdir()
        except OSError:
            pass
    return removed


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    parser = argparse.ArgumentParser(description="Migrate local data/ archive to Google Drive.")
    parser.add_argument("--folder-name", default="orange-intel-hub-data", help="Root folder name in Google Drive")
    parser.add_argument("--keep-local", action="store_true", help="Do not delete local data/ files after verifying upload")
    parser.add_argument("--workers", type=int, default=4, help="Parallel upload workers")
    args = parser.parse_args()

    settings = load_settings()
    data_dir = settings.data_dir

    local_files = sorted(
        [p for p in data_dir.rglob("*") if p.is_file() and p.name != ".gitkeep" and not p.name.endswith(".tmp")]
    )
    if not local_files:
        print("[migrate] No local files found under data/ to migrate.")
        return 0

    gd = GDriveStorageBackend(
        root_folder_id=settings.gdrive_root_folder_id,
        root_folder_name=args.folder_name,
        account=settings.gdrive_account,
    )
    root_id = gd.root_folder_id
    print(f"[migrate] Google Drive root folder ready: {args.folder_name} (id={root_id})")
    print(f"[migrate] URL: https://drive.google.com/drive/folders/{root_id}")

    # Pre-create all unique directories sequentially so parallel uploads never race on mkdir
    unique_dirs = sorted(
        {
            p.relative_to(data_dir).parent.as_posix()
            for p in local_files
            if p.relative_to(data_dir).parent.as_posix() not in ("", ".")
        }
    )
    for d in unique_dirs:
        gd._resolve_folder_id(d, create=True)
    print(f"[migrate] Prepared {len(unique_dirs)} Drive folders. Uploading {len(local_files)} files...")

    uploaded = 0
    failed: list[tuple[str, str]] = []

    def _upload_one(fp: Path) -> str:
        rel = fp.relative_to(data_dir).as_posix()
        gd.write_bytes(rel, fp.read_bytes())
        return rel

    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futs = {pool.submit(_upload_one, fp): fp for fp in local_files}
        for fut in as_completed(futs):
            fp = futs[fut]
            rel = fp.relative_to(data_dir).as_posix()
            try:
                fut.result()
                uploaded += 1
                if uploaded % 15 == 0 or uploaded == len(local_files):
                    print(f"[migrate] Progress: {uploaded}/{len(local_files)} uploaded")
            except Exception as exc:
                failed.append((rel, str(exc)))
                logger.error("Failed uploading %s: %s", rel, exc)

    if failed:
        print(f"[migrate] ERROR: {len(failed)} files failed; aborting local cleanup to prevent data loss.")
        for rel, err in failed[:10]:
            print(f"  - {rel}: {err}")
        return 1

    # Verify critical anchor files exist on Drive
    for critical in ("feed/active_30d.json", "feed/embeddings_30d.npy", "feed/sources_registry.json", "feed/state.json"):
        if (data_dir / critical).exists():
            assert gd.exists(critical), f"Verification failed: {critical} missing on Google Drive!"

    # Update .env to switch permanently to STORAGE_BACKEND=gdrive
    _update_env_file(
        settings.base_dir / ".env",
        {
            "STORAGE_BACKEND": "gdrive",
            "GDRIVE_ROOT_FOLDER_NAME": args.folder_name,
            "GDRIVE_ROOT_FOLDER_ID": root_id,
        },
    )
    print(f"[migrate] Updated .env -> STORAGE_BACKEND=gdrive, GDRIVE_ROOT_FOLDER_ID={root_id}")

    if not args.keep_local:
        removed = _cleanup_local_data_dir(data_dir)
        print(f"[migrate] Cleaned {removed} local files under data/ (preserved .gitkeep skeletons).")

    print(f"[migrate] DONE: {uploaded} files live on Google Drive at https://drive.google.com/drive/folders/{root_id}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
