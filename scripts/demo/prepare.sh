#!/usr/bin/env bash
# Builds a throwaway data root for recording the demo (scripts/demo/record.mjs).
#
#   scripts/demo/prepare.sh <dir>
#
# The recording signs in and asks a chat question, which writes a conversation; doing that
# against a copy keeps the real sbpeye.db, sbpeye_app.db and chroma_db untouched. This:
#
#   - copies both databases with SQLite's backup API (consistent even while the real
#     server holds them open in WAL), plus chroma_db/, files/ and .env.local
#   - creates a non-admin demo user with a random password, so the UI shows no admin
#     controls, and writes the credentials to <dir>/demo.env — nowhere else
#   - gives that user the first admin's AI provider settings (copied row to row; the key
#     stays encrypted under the copied .env.local's secret), since chat is per-user
#
# Then serve it on a spare port and record:
#
#   SBPEYE_DATA_DIR=<dir> PORT=8126 FASTEMBED_CACHE_PATH=$PWD/models .venv/bin/python run.py
#   node --env-file=<dir>/demo.env scripts/demo/record.mjs --out demo.mp4
set -euo pipefail

dir=${1:?usage: prepare.sh <dir>}
root=$(cd "$(dirname "$0")/../.." && pwd)
mkdir -p "$dir"
dir=$(cd "$dir" && pwd)

for db in sbpeye.db sbpeye_app.db; do
  rm -f "$dir/$db" "$dir/$db-wal" "$dir/$db-shm"
  sqlite3 "$root/$db" ".backup '$dir/$db'"
done
rm -rf "$dir/chroma_db" "$dir/files"
cp -a "$root/chroma_db" "$root/files" "$dir/"
cp -a "$root/.env.local" "$dir/"

SBPEYE_DATA_DIR="$dir" "$root/.venv/bin/python" - "$dir/demo.env" <<'PY'
import secrets, sys
from sbpeye.auth import create_user
from sbpeye.database import AppSessionLocal
from sbpeye.models import User

email = "demo@sbpeye.test"
password = "demo-" + secrets.token_urlsafe(12)
db = AppSessionLocal()
db.query(User).filter(User.email == email).delete()
user = create_user(db, email=email, password=password)
admin = db.query(User).filter(User.is_admin == 1).order_by(User.created_at).first()
if admin is not None:
    for col in ("ai_provider", "ai_base_url", "ai_model", "ai_chat_model", "ai_api_key_encrypted"):
        setattr(user, col, getattr(admin, col))
db.commit()
with open(sys.argv[1], "w") as fh:
    fh.write(f"DEMO_EMAIL={email}\nDEMO_PASSWORD={password}\nDEMO_BASE_URL=http://127.0.0.1:8126\n")
print(f"demo user {email} ready; AI provider: {user.ai_provider or 'none'}")
PY
echo "data root: $dir ($(du -sh "$dir" | cut -f1))"
