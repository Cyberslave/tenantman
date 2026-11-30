"""TenantMan: homepage posts — text, image, video announcements.

Register a homepage section called "posts" that displays recent published
posts. Admins manage them at /admin/posts.
"""
import re
import secrets
import sqlite3
import warnings
from io import BytesIO
from pathlib import Path

from flask import (abort, flash, g, redirect, render_template, request,
                   send_from_directory, url_for)

from app import DATA, DB_PATH, admin_required, app, audit, get_db, iso, now
import website

try:
    from PIL import Image, ImageOps
    HAVE_PIL = True
except ImportError:
    HAVE_PIL = False


MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_VIDEO_BYTES = 50 * 1024 * 1024
IMAGE_EXTS = {"jpg", "jpeg", "png", "webp"}
VIDEO_EXTS = {"mp4", "webm", "mov"}
POSTS_DIR = DATA / "posts"
POSTS_DIR.mkdir(parents=True, exist_ok=True)

YT_RE = re.compile(r"(?:youtube\.com/watch\?v=|youtu\.be/)([\w-]{11})")
VIMEO_RE = re.compile(r"vimeo\.com/(\d+)")


# ---- helpers ------------------------------------------------------------
def _sniff_image(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def _process_image(data):
    kind = _sniff_image(data)
    if kind not in IMAGE_EXTS:
        raise ValueError("is not a JPG, PNG or WebP image")
    if not HAVE_PIL:
        return data, kind
    Image.MAX_IMAGE_PIXELS = 60_000_000
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            im = Image.open(BytesIO(data))
            im.load()
            im = ImageOps.exif_transpose(im)
    except Exception:
        raise ValueError("could not be read as an image")
    if im.mode in ("RGBA", "LA", "P"):
        im = im.convert("RGBA")
        flat = Image.new("RGB", im.size, (255, 255, 255))
        flat.paste(im, mask=im.getchannel("A"))
        im = flat
    im = im.convert("RGB")
    im.thumbnail((1600, 1600))
    out = BytesIO()
    im.save(out, "JPEG", quality=85, optimize=True)
    return out.getvalue(), "jpg"


def _detect_video_ext(filename, data):
    if data[:4] == b"\x1a\x45\xdf\xa3":
        return "webm"
    if data[4:8] == b"ftyp":
        return "mp4"
    ext = (filename or "").rsplit(".", 1)[-1].lower()
    if ext in VIDEO_EXTS:
        return ext
    return None


# ---- homepage section ---------------------------------------------------
def _posts_section():
    """Called by website.render_home() when it renders the 'posts' section."""
    db = get_db()
    rows = db.execute(
        "SELECT * FROM tenantman_posts WHERE published=1 "
        "ORDER BY position, id DESC LIMIT 6").fetchall()
    if not rows:
        return None
    posts = []
    for r in rows:
        item = dict(r)
        item["image_url"] = url_for("tm_post_image", pid=r["id"]) if r["image_ext"] else None
        item["video_file_url"] = url_for("tm_post_video", pid=r["id"]) if r["video_ext"] else None
        if r["video_url"]:
            yt = YT_RE.search(r["video_url"])
            if yt:
                item["video_embed_url"] = f"https://www.youtube.com/embed/{yt.group(1)}"
                item["video_type"] = "youtube"
            else:
                vm = VIMEO_RE.search(r["video_url"])
                if vm:
                    item["video_embed_url"] = f"https://player.vimeo.com/video/{vm.group(1)}"
                    item["video_type"] = "vimeo"
                else:
                    item["video_embed_url"] = r["video_url"]
                    item["video_type"] = "external"
        posts.append(item)
    return {"posts": posts}


website.home_section(
    "posts", "Latest updates (promotions, sales, announcements)",
    "_home_posts.html", _posts_section, order=15,
    note="Create posts under Admin > Posts.")


# ---- admin routes -------------------------------------------------------
@app.route("/admin/posts")
@admin_required
def admin_posts():
    db = get_db()
    rows = db.execute(
        "SELECT * FROM tenantman_posts ORDER BY position, id DESC").fetchall()
    return render_template("admin_posts.html", posts=rows)


@app.route("/admin/posts/new", methods=["GET", "POST"])
@admin_required
def admin_post_new():
    if request.method == "POST":
        return _save_post(None)
    return render_template("admin_post_form.html", post=None, is_new=True)


@app.route("/admin/posts/<int:pid>/edit", methods=["GET", "POST"])
@admin_required
def admin_post_edit(pid):
    db = get_db()
    post = db.execute("SELECT * FROM tenantman_posts WHERE id=?", (pid,)).fetchone()
    if post is None:
        abort(404)
    if request.method == "POST":
        return _save_post(post)
    return render_template("admin_post_form.html", post=post, is_new=False)


def _save_post(existing):
    db = get_db()
    title = request.form.get("title", "").strip()[:200]
    body = request.form.get("body", "").strip()[:5000]
    published = 1 if request.form.get("published") == "1" else 0
    video_url = request.form.get("video_url", "").strip()[:300]

    if not title:
        flash("Title is required.", "error")
        return redirect(request.url)

    image_file = request.files.get("image")
    image_bytes = None
    new_image_ext = None
    if image_file and image_file.filename:
        data = image_file.read(MAX_IMAGE_BYTES + 1)
        if len(data) > MAX_IMAGE_BYTES:
            flash("Image is larger than 5 MB.", "error")
            return redirect(request.url)
        try:
            image_bytes, new_image_ext = _process_image(data)
        except ValueError as e:
            flash(f"Image {e}.", "error")
            return redirect(request.url)

    video_file = request.files.get("video")
    video_bytes = None
    new_video_ext = None
    if video_file and video_file.filename:
        data = video_file.read(MAX_VIDEO_BYTES + 1)
        if len(data) > MAX_VIDEO_BYTES:
            flash("Video is larger than 50 MB.", "error")
            return redirect(request.url)
        ext = _detect_video_ext(video_file.filename, data)
        if not ext:
            flash("Video must be MP4, WebM or MOV.", "error")
            return redirect(request.url)
        video_bytes = data
        new_video_ext = ext

    image_ext = new_image_ext if new_image_ext else (existing["image_ext"] if existing else None)
    video_ext = new_video_ext if new_video_ext else (existing["video_ext"] if existing else None)
    t = iso(now())

    if existing:
        db.execute(
            "UPDATE tenantman_posts SET title=?, body=?, image_ext=?, video_url=?, "
            "video_ext=?, published=?, updated_at=? WHERE id=?",
            (title, body, image_ext, video_url or None, video_ext, published, t, existing["id"]))
        pid = existing["id"]
        audit(g.user["id"], "post_edited", str(pid), title)
    else:
        cur = db.execute(
            "INSERT INTO tenantman_posts (title, body, image_ext, video_url, video_ext, "
            "published, position, created_at, created_by, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (title, body, image_ext, video_url or None, video_ext, published, 0,
             t, g.user["id"], t))
        pid = cur.lastrowid
        audit(g.user["id"], "post_created", str(pid), title)
    db.commit()

    if image_bytes and new_image_ext:
        (POSTS_DIR / f"{pid}.{new_image_ext}").write_bytes(image_bytes)
    if video_bytes and new_video_ext:
        (POSTS_DIR / f"{pid}.video.{new_video_ext}").write_bytes(video_bytes)

    from app import commit_github

    commit_github(f"Post: {title[:60]}", include_employees=True)
    flash("Post saved.", "ok")
    return redirect(url_for("admin_posts"))


@app.route("/admin/posts/<int:pid>/delete", methods=["POST"])
@admin_required
def admin_post_delete(pid):
    db = get_db()
    post = db.execute("SELECT * FROM tenantman_posts WHERE id=?", (pid,)).fetchone()
    if post is None:
        abort(404)
    if post["image_ext"]:
        (POSTS_DIR / f"{pid}.{post['image_ext']}").unlink(missing_ok=True)
    if post["video_ext"]:
        (POSTS_DIR / f"{pid}.video.{post['video_ext']}").unlink(missing_ok=True)
    db.execute("DELETE FROM tenantman_posts WHERE id=?", (pid,))
    audit(g.user["id"], "post_deleted", str(pid), post["title"])
    db.commit()
    from app import commit_github
    commit_github(f"Post deleted: {pid}", include_employees=True)
    flash("Post deleted.", "ok")
    return redirect(url_for("admin_posts"))


@app.route("/posts/<int:pid>/image")
def tm_post_image(pid):
    db = get_db()
    row = db.execute("SELECT * FROM tenantman_posts WHERE id=?", (pid,)).fetchone()
    if row is None or not row["image_ext"]:
        abort(404)
    return send_from_directory(POSTS_DIR, f"{pid}.{row['image_ext']}",
                               max_age=3600, mimetype=f"image/{row['image_ext']}")


@app.route("/posts/<int:pid>/video")
def tm_post_video(pid):
    db = get_db()
    row = db.execute("SELECT * FROM tenantman_posts WHERE id=?", (pid,)).fetchone()
    if row is None or not row["video_ext"]:
        abort(404)
    return send_from_directory(POSTS_DIR, f"{pid}.video.{row['video_ext']}",
                               max_age=3600, mimetype=f"video/{row['video_ext']}")

# Register the admin nav item
try:
    website.nav_item("Posts", "admin_posts", "admin", 85)
except Exception:
    pass
