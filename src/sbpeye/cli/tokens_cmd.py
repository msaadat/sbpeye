"""`sbpeye tokens` — API tokens for the MCP server (`docs/MCP_SERVER_PLAN.md` §4)."""

import click


@click.group()
def tokens():
    """Issue, list and revoke API tokens for the MCP server."""


@tokens.command("create")
@click.option("--email", required=True, help="The user the token acts as")
@click.option("--name", required=True, help="What will use it, e.g. 'compliance-agent'")
def tokens_create(email, name):
    """Issue a token. The secret is printed once and cannot be shown again."""
    from sbpeye.api_tokens import create_token
    from sbpeye.auth import normalize_email
    from sbpeye.database import AppSessionLocal
    from sbpeye.models import User

    db = AppSessionLocal()
    try:
        user = db.query(User).filter(User.email == normalize_email(email)).first()
        if user is None:
            raise click.ClickException(f"No user with email {email}.")
        try:
            row, secret = create_token(db, user, name)
        except ValueError as exc:
            raise click.ClickException(str(exc))
        click.echo(f"Token {row.id} ({row.name}) for {user.email}")
        click.echo("")
        click.echo(f"  {secret}")
        click.echo("")
        click.echo("Store it now: only its hash is kept. Send it as `Authorization: Bearer <token>` to /mcp.")
    finally:
        db.close()


@tokens.command("list")
@click.option("--all", "show_all", is_flag=True, help="Include revoked tokens")
def tokens_list(show_all):
    """List tokens (never their secrets)."""
    from sbpeye.api_tokens import list_tokens, token_payload
    from sbpeye.database import AppSessionLocal

    db = AppSessionLocal()
    try:
        rows = [token_payload(row) for row in list_tokens(db)]
    finally:
        db.close()
    rows = [row for row in rows if show_all or not row["revoked_at"]]
    if not rows:
        click.echo("No tokens.")
        return
    for row in rows:
        state = f"revoked {row['revoked_at'][:19]}" if row["revoked_at"] else "active"
        used = row["last_used_at"][:19] if row["last_used_at"] else "never"
        click.echo(f"{row['id']}  {row['prefix']}…  {row['name']:<24} {row['user_email'] or '?':<28} last used {used}  {state}")


@tokens.command("revoke")
@click.argument("token_id")
def tokens_revoke(token_id):
    """Revoke a token by id. Takes effect on its next request."""
    from sbpeye.api_tokens import revoke_token
    from sbpeye.database import AppSessionLocal

    db = AppSessionLocal()
    try:
        row = revoke_token(db, token_id)
    finally:
        db.close()
    if row is None:
        raise click.ClickException(f"No token {token_id}.")
    click.echo(f"Revoked {token_id}.")
