# Syncing `files/` with the server

How to move the `files/` tree between a checkout and the data volume on the Contabo server.

Most of it never needs to be moved. SBP is reachable from the deployment
(`DEPLOYMENT_PLAN.md` §2.1), so `circulars` and `cache` are cheaper for the app to fetch itself
from the admin console's Home page (§2.8). Copy files by hand for:

- **`files/laws`, always.** The archive cannot be re-fetched: SBP replaces law PDFs in place and
  keeps no history, and two superseded editions exist nowhere else (invariant 3.7).
- **Rebuilding a volume** from a known-good local tree.
- **Bulk backfill**, when copying beats waiting on a long unattended sync.

## Finding the volume

The volume is a directory on the server, so ordinary `rsync` over SSH reaches it. Its name is on
the application's Persistent Storage page in Coolify. On the server:

```bash
docker volume inspect -f '{{ .Mountpoint }}' <volume-name>
```

If the storage is a bind mount instead, the source path on that page is the directory. The
commands below call it `<data>`: it is what the container sees as `/data`. It is root-owned, so
connect as root or through `sudo`.

## Pushing

Run from the repo root, laws first, because it is the tree that cannot be re-fetched. `-n` makes
it a dry run; drop it once the list looks right.

```bash
rsync -rtvn --size-only --partial files/laws/ root@<server>:<data>/files/laws/
```

Then the same for `cache/parses`, `cache/html` and `circulars`.

- **Keep the trailing slash on both paths.** Without it on the source, `rsync` creates
  `files/laws/laws/`.
- **Re-run it if it dies.** Files already there at the right size are skipped.
- **Never add `--delete` under `files/laws`.** Nothing may delete from the archive, and the
  server can hold uploads this checkout has never seen.

## Pulling

```bash
rsync -rtvn --ignore-existing root@<server>:<data>/files/laws/ files/laws/
```

`--ignore-existing` means nothing local is overwritten. To list files that exist on both sides
at different sizes:

```bash
rsync -rvn --existing --size-only root@<server>:<data>/files/laws/ files/laws/
```

Anything it prints is a fault to look at rather than a stale copy to replace: under
`files/laws/` a filename carries its own content hash.

## Two writers, one archive

Admin-uploaded law documents (`docs/LAWS_UPLOADS_PLAN.md`) give this tree a second writer.
Everything else under `files/` came from SBP and can be re-fetched; an upload's bytes exist only
where the administrator put them, and its database row only in the database they put it in.
There is no merge tool. So there is a rule instead:

> **Production is the writer. Local is for seeding before a push.**

- Routine uploads happen through the admin console on the deployment (Documents → Library).
  They land on the volume and in the volume's `sbpeye.db`.
- **Before anything pushes `sbpeye.db` to the server**, pull `files/laws` and confirm the local
  database already holds the server's upload rows. Replacing the database replaces it whole;
  pushing one that lacks those rows orphans the files and loses the documents. The files
  survive, but nothing points at them any more.
- The local CLI (`sbpeye laws upload`) is for bulk-seeding a fresh corpus before the first
  push, and for development. Its output goes up with a normal push of `files/laws` plus the
  database.

Pulling recovers the files. It cannot recover the rows, which is why the rule is about ordering
rather than about a tool.

## Notes

- **`files/` can be pushed while the app runs.** The worst case is a file that appears
  mid-request. That is not true of `chroma_db/` or the databases, which need the app stopped
  first (`DEPLOYMENT_PLAN.md` §2.4).
- **`scripts/sync_volume.py` does not work here.** It drives a previous host's CLI.
