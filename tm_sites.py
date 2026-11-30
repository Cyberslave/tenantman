"""TenantMan: multi-site support — sites table, URL prefixes, per-site branding.

Mirrors Persman's sites.py but adapted to TenantMan's schema (accounts instead
of employees, TENANT_DIR instead of EMP_DIR).

Routes:
  /<slug>/branding/logo       — serve the site's logo
  /<slug>/branding/theme.css  — serve per-site colours
  /admin/sites                — list/manage sites (holding admins only)
  /admin/sites/new            — create a site
  /admin/sites/<slug>/edit    — edit site
  /admin/sites/<slug>/admins  — manage site admins

Does NOT affect data isolation — all subsidiaries share the same data.
Only branding and URL prefix differ.
"""
import os
import re
import secrets
import sqlite3

from flask import (abort, flash, g, redirect, render_template, request,
                   send_from_directory, url_for)
from werkzeug.security import generate_password_hash

from app import DB_PATH, DATA, app, admin_required, audit, iso, now


SITES_DIR = DATA / "sites"


# ---- database upgrade (runs at startup; safe to run many times) ----------
_SCHEMA_RUNS = 0
_SITE_SLUG_TABLES = ("accounts", "sessions_log", "documents", "audit", "leases",
                     "charges", "payments", "requests", "photos")


def ensure_schema():
    """Create the sites table and add site_slug / logo_data columns if missing.

    Runs at import and once more on the first request (in case the app creates
    its own tables after this module is imported), then stops.
    """
    global _SCHEMA_RUNS
    if _SCHEMA_RUNS >= 2:
        return
    _SCHEMA_RUNS += 1
    import datetime
    con = sqlite3.connect(DB_PATH)
    try:
        con.executescript("""
            CREATE TABLE IF NOT EXISTS sites (
              slug TEXT PRIMARY KEY,
              name TEXT NOT NULL,
              tagline TEXT,
              body_color TEXT DEFAULT '#ffffff',
              navbar_color TEXT DEFAULT '#000000',
              navbar_text_color TEXT DEFAULT '#ffffff',
              logo_ext TEXT,
              logo_data BLOB,
              is_holding INTEGER NOT NULL DEFAULT 0,
              is_active INTEGER NOT NULL DEFAULT 1,
              created_at TEXT NOT NULL
            );
        """)
        cols = [r[1] for r in con.execute("PRAGMA table_info(sites)").fetchall()]
        if "logo_data" not in cols:
            con.execute("ALTER TABLE sites ADD COLUMN logo_data BLOB")
        if con.execute("SELECT COUNT(*) FROM sites").fetchone()[0] == 0:
            con.execute(
                "INSERT INTO sites (slug, name, is_holding, created_at) VALUES (?, ?, 1, ?)",
                ("holding", os.environ.get("SITE_NAME", "Your Holding Company"),
                 datetime.datetime.utcnow().isoformat()))
        for table in _SITE_SLUG_TABLES:
            tcols = [r[1] for r in con.execute(f"PRAGMA table_info({table})").fetchall()]
            if tcols and "site_slug" not in tcols:
                con.execute(
                    f"ALTER TABLE {table} ADD COLUMN site_slug TEXT NOT NULL DEFAULT 'holding'")
        con.commit()
    finally:
        con.close()


# ---- logo storage (logos live in the database) -------------------------
_LOGO_MIME = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "webp": "image/webp",
    "svg": "image/svg+xml",
}
_LOGO_MAX_BYTES = 512 * 1024


def _get_db():
    """Late import to avoid circular dependency."""
    ensure_schema()
    from app import get_db
    return get_db()


def _is_holding_admin(user):
    """True if this user belongs to the holding company and is admin."""
    if not user:
        return False
    if not user["is_admin"]:
        return False
    site = getattr(g, "site", None)
    if site:
        return bool(site["is_holding"])
    # Fallback: user's site is holding
    user_site = user["site_slug"] if "site_slug" in user.keys() else "holding"
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    row = con.execute("SELECT is_holding FROM sites WHERE slug=?", (user_site,)).fetchone()
    con.close()
    return bool(row and row["is_holding"])


# ---- WSGI middleware: strip /<slug> prefix before Flask routes ----
class SiteMiddleware:
    def __init__(self, wsgi_app):
        self.wsgi_app = wsgi_app

    def __call__(self, environ, start_response):
        path = environ.get("PATH_INFO", "/")
        if path.startswith("/static/") or path in ("/healthz", "/favicon.ico"):
            return self.wsgi_app(environ, start_response)

        parts = path.lstrip("/").split("/", 1)
        first = parts[0].lower() if parts else ""

        try:
            con = sqlite3.connect(DB_PATH)
            con.row_factory = sqlite3.Row
            site = con.execute(
                "SELECT slug FROM sites WHERE slug=? AND is_active=1", (first,)
            ).fetchone()
            if site:
                # Rewrite: /acme/admin -> SCRIPT_NAME=/acme, PATH_INFO=/admin
                environ["SCRIPT_NAME"] = f"/{first}"
                rest = "/" + parts[1] if len(parts) > 1 else "/"
                environ["PATH_INFO"] = rest
            else:
                # No site prefix — check if it's holding
                holding = con.execute(
                    "SELECT slug FROM sites WHERE is_holding=1 AND is_active=1"
                ).fetchone()
                if holding and path != "/" and not path.startswith("/static/"):
                    # Redirect legacy unprefixed URL to holding prefix
                    if environ.get("REQUEST_METHOD") == "GET":
                        query = environ.get("QUERY_STRING", "")
                        location = f"/{holding['slug']}{path}"
                        if query:
                            location += "?" + query
                        start_response("302 Found", [("Location", location)])
                        return [b""]
                # Route as holding if no site matched
                if holding:
                    environ["SCRIPT_NAME"] = f"/{holding['slug']}"
                    environ["PATH_INFO"] = path
            con.close()
        except Exception:
            pass

        return self.wsgi_app(environ, start_response)


def load_site_to_g():
    """Called from before_request. Sets g.site, g.site_slug, g.url_prefix."""
    script_name = request.environ.get("SCRIPT_NAME", "").strip("/")
    slug = script_name or "holding"

    db = _get_db()
    site = db.execute(
        "SELECT * FROM sites WHERE slug=? AND is_active=1", (slug,)
    ).fetchone()
    if not site:
        site = db.execute(
            "SELECT * FROM sites WHERE is_holding=1 AND is_active=1"
        ).fetchone()
        slug = site["slug"] if site else "holding"
    g.site = site
    g.site_slug = slug
    g.url_prefix = f"/{slug}" if slug else ""


# ---- branding helpers ----
def get_brand():
    """Return the current site's brand, or a fallback."""
    site = g.get("site")
    if site:
        return {
            "name": site["name"],
            "tagline": site["tagline"] or "",
            "has_logo": bool(site["logo_ext"]),
            "logo_url": url_for("tm_site_logo", slug=site["slug"]) if site["logo_ext"] else "",
        }
    return {"name": "Your Company", "tagline": "", "has_logo": False, "logo_url": ""}


def get_theme():
    """Return the current site's theme colours."""
    site = g.get("site")
    if site:
        return {
            "body_color": site["body_color"] or "#ffffff",
            "navbar_color": site["navbar_color"] or "#000000",
            "navbar_text_color": site["navbar_text_color"] or "#ffffff",
            "button_follow_navbar": "1",
            "button_color": "",
            "button_text_color": "",
        }
    return {
        "body_color": "#ffffff",
        "navbar_color": "#000000",
        "navbar_text_color": "#ffffff",
        "button_follow_navbar": "1",
        "button_color": "",
        "button_text_color": "",
    }


# ---- public routes ----
@app.route("/branding/logo")
def tm_site_logo():
    """Serve a site's logo from the database (?slug=<slug> or the current site)."""
    from flask import Response
    slug = request.args.get("slug")
    if not slug and g.get("site"):
        slug = g.site["slug"]
    if not slug:
        abort(404)
    db = _get_db()
    site = db.execute(
        "SELECT slug, logo_ext, logo_data FROM sites WHERE slug=?", (slug,)).fetchone()
    if not site or not site["logo_ext"]:
        abort(404)
    ext = site["logo_ext"]
    if site["logo_data"]:
        resp = Response(bytes(site["logo_data"]),
                        mimetype=_LOGO_MIME.get(ext, "application/octet-stream"))
        resp.headers["Cache-Control"] = "public, max-age=300"
        if ext == "svg":
            # stop any script inside an uploaded SVG from running
            resp.headers["Content-Security-Policy"] = (
                "default-src 'none'; style-src 'unsafe-inline'; sandbox")
        return resp
    # Fallback: a logo saved on disk by the old code
    folder = SITES_DIR / slug
    if (folder / f"logo.{ext}").exists():
        return send_from_directory(folder, f"logo.{ext}", max_age=300)
    abort(404)


@app.route("/branding/theme.css")
def tm_site_theme_css():
    from flask import Response
    t = get_theme()
    css = (
        ":root{"
        "--bg:" + t["body_color"] + ";"
        "--ink-navbar:" + t["navbar_color"] + ";"
        "--ink-navbar-text:" + t["navbar_text_color"] + ";"
        "}"
        ".top{background:var(--ink-navbar);color:var(--ink-navbar-text)}"
        ".top nav a{color:var(--ink-navbar-text);opacity:.85}"
        ".top nav a:hover,.top nav a:focus-visible{opacity:1;border-bottom-color:var(--ink-navbar-text)}"
        ".top .brand span{color:var(--ink-navbar-text)}"
    )
    return Response(css, mimetype="text/css",
                    headers={"Cache-Control": "public, max-age=300"})


# ---- admin: manage sites ----
@app.route("/admin/sites")
@admin_required
def admin_sites():
    if not _is_holding_admin(g.user):
        abort(403)
    db = _get_db()
    rows = db.execute("SELECT * FROM sites ORDER BY is_holding DESC, name").fetchall()
    return render_template("admin_sites.html", sites=rows)


@app.route("/admin/sites/new", methods=["GET", "POST"])
@admin_required
def admin_sites_new():
    if not _is_holding_admin(g.user):
        abort(403)
    if request.method == "POST":
        slug = re.sub(r"[^a-z0-9-]", "-",
                      request.form.get("slug", "").strip().lower())[:40].strip("-")
        name = request.form.get("name", "").strip()[:80]
        if not slug or not name:
            flash("Enter a name and a URL slug.", "error")
            return render_template("admin_site_form.html", site=request.form, is_new=True)
        if slug in ("holding", "admin", "static", "api", "p", "branding"):
            flash("That slug is reserved.", "error")
            return render_template("admin_site_form.html", site=request.form, is_new=True)
        db = _get_db()
        if db.execute("SELECT 1 FROM sites WHERE slug=?", (slug,)).fetchone():
            flash("That slug is already in use.", "error")
            return render_template("admin_site_form.html", site=request.form, is_new=True)
        db.execute(
            "INSERT INTO sites (slug, name, tagline, body_color, navbar_color, "
            "navbar_text_color, is_holding, created_at) VALUES (?,?,?,?,?,?,0,?)",
            (slug, name, request.form.get("tagline", "").strip()[:200],
             request.form.get("body_color", "#ffffff"),
             request.form.get("navbar_color", "#000000"),
             request.form.get("navbar_text_color", "#ffffff"),
             iso(now())))
        (SITES_DIR / slug).mkdir(parents=True, exist_ok=True)
        audit(g.user["id"], "site_created", slug, name)
        db.commit()
        flash(f"Subsidiary '{name}' created at /{slug}/", "ok")
        return redirect(url_for("admin_sites"))
    return render_template("admin_site_form.html", site={}, is_new=True)


@app.route("/admin/sites/<slug>/edit", methods=["GET", "POST"])
@admin_required
def admin_sites_edit(slug):
    if not _is_holding_admin(g.user):
        abort(403)
    db = _get_db()
    site = db.execute("SELECT * FROM sites WHERE slug=?", (slug,)).fetchone()
    if site is None:
        abort(404)
    if request.method == "POST":
        name = request.form.get("name", "").strip()[:80]
        if not name:
            flash("Name is required.", "error")
            return render_template("admin_site_form.html", site=dict(site), is_new=False)
        db.execute(
            "UPDATE sites SET name=?, tagline=?, body_color=?, navbar_color=?, "
            "navbar_text_color=?, is_active=? WHERE slug=?",
            (name, request.form.get("tagline", "").strip()[:200],
             request.form.get("body_color", "#ffffff"),
             request.form.get("navbar_color", "#000000"),
             request.form.get("navbar_text_color", "#ffffff"),
             1 if request.form.get("is_active") == "1" else 0,
             slug))
        audit(g.user["id"], "site_edited", slug, name)
        db.commit()
        flash("Site updated.", "ok")
        return redirect(url_for("admin_sites"))
    return render_template("admin_site_form.html", site=dict(site), is_new=False)


@app.route("/admin/sites/<slug>/logo", methods=["POST"])
@admin_required
def admin_sites_logo(slug):
    if not _is_holding_admin(g.user):
        abort(403)
    db = _get_db()
    site = db.execute("SELECT * FROM sites WHERE slug=?", (slug,)).fetchone()
    if site is None:
        abort(404)
    file = request.files.get("logo")
    if not file or not file.filename:
        flash("Choose a logo file.", "error")
        return redirect(url_for("admin_sites_edit", slug=slug))
    ext = file.filename.rsplit(".", 1)[-1].lower()
    if ext not in _LOGO_MIME:
        flash("Logo must be PNG, JPG, WEBP, or SVG.", "error")
        return redirect(url_for("admin_sites_edit", slug=slug))
    data = file.read(_LOGO_MAX_BYTES + 1)
    if len(data) > _LOGO_MAX_BYTES:
        flash("Logo is too large (max 512 KB).", "error")
        return redirect(url_for("admin_sites_edit", slug=slug))
    if not data:
        flash("That file is empty.", "error")
        return redirect(url_for("admin_sites_edit", slug=slug))
    db.execute("UPDATE sites SET logo_ext=?, logo_data=? WHERE slug=?",
               (ext, data, slug))
    audit(g.user["id"], "site_logo_uploaded", slug, ext)
    db.commit()
    flash("Logo updated.", "ok")
    return redirect(url_for("admin_sites_edit", slug=slug))


@app.route("/admin/sites/<slug>/admins")
@admin_required
def admin_site_admins(slug):
    if not _is_holding_admin(g.user):
        abort(403)
    db = _get_db()
    site = db.execute("SELECT * FROM sites WHERE slug=?", (slug,)).fetchone()
    if site is None:
        abort(404)
    admins = db.execute(
        "SELECT * FROM accounts WHERE site_slug=? AND is_admin=1 ORDER BY full_name",
        (slug,)).fetchall()
    return render_template("admin_site_admins.html", site=site, admins=admins)


@app.route("/admin/sites/<slug>/admins/new", methods=["POST"])
@admin_required
def admin_site_admins_new(slug):
    if not _is_holding_admin(g.user):
        abort(403)
    db = _get_db()
    site = db.execute("SELECT * FROM sites WHERE slug=?", (slug,)).fetchone()
    if site is None:
        abort(404)
    full_name = request.form.get("full_name", "").strip()
    email = request.form.get("email", "").strip()
    phone = request.form.get("phone", "").strip()
    password = request.form.get("password", "")

    errors = []
    if not full_name:
        errors.append("Full name is required.")
    if not password or len(password) < 8:
        errors.append("Password must be at least 8 characters.")
    elif not (re.search(r"[A-Za-z]", password) and re.search(r"\d", password)):
        errors.append("Password must contain letters and numbers.")
    if errors:
        for e in errors:
            flash(e, "error")
        return redirect(url_for("admin_site_admins", slug=slug))

    ID_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    yy = now().strftime("%y")
    for _ in range(100):
        eid = f"ADM-{yy}-" + "".join(secrets.choice(ID_ALPHABET) for _ in range(4))
        if not db.execute("SELECT 1 FROM accounts WHERE id=?", (eid,)).fetchone():
            break
    else:
        flash("Could not generate ID — try again.", "error")
        return redirect(url_for("admin_site_admins", slug=slug))

    db.execute(
        "INSERT INTO accounts (id, full_name, email, phone, level, password_hash, "
        "must_change_password, is_admin, site_slug, created_at, created_by) "
        "VALUES (?, ?, ?, ?, 'ADM', ?, 0, 1, ?, ?, ?)",
        (eid, full_name, email, phone, generate_password_hash(password),
         slug, iso(now()), g.user["id"]))
    audit(g.user["id"], "site_admin_created", slug, f"{full_name} ({eid})")
    db.commit()
    flash(f"Admin created for {site['name']}.", "ok")
    flash(f"ID: {eid} — give this and the password to the new admin.", "ok")
    return redirect(url_for("admin_site_admins", slug=slug))


# ---- run the database upgrade when this module is imported ---------------
try:
    ensure_schema()
except Exception as _e:
    print(f"[tm_sites schema] {_e}", flush=True)
