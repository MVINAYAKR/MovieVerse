import os
import re
import sqlite3
from functools import wraps
import random
import secrets
import smtplib
import time
import urllib.parse
import urllib.request
import urllib.error
import json
from email.message import EmailMessage
from dotenv import load_dotenv

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))  # load .env from project root

TMDB_API_KEY = os.getenv("TMDB_API_KEY")
if not TMDB_API_KEY:
    raise RuntimeError("TMDB_API_KEY is missing in .env")

TMDB_IMAGE_BASE = "https://image.tmdb.org/t/p/w500"
APP_BASE_URL = os.getenv("APP_BASE_URL", "http://127.0.0.1:5000")
SMTP_HOST = os.getenv("SMTP_HOST", "").strip()
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER", "").strip()
SMTP_PASS = os.getenv("SMTP_PASS", "").strip()
SMTP_FROM = os.getenv("SMTP_FROM", SMTP_USER).strip()


from flask import (
    Flask,
    flash,
    g,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATABASE = os.path.join(BASE_DIR, "movieverse.db")

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "change-this-in-production")


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DATABASE)
        g.db.row_factory = sqlite3.Row
    return g.db


@app.teardown_appcontext
def close_db(_error=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    db = get_db()
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT UNIQUE NOT NULL,
            verified INTEGER NOT NULL DEFAULT 0,
            password_hash TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS saved_movies (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            movie_id INTEGER NOT NULL,
            UNIQUE(user_id, movie_id),
            FOREIGN KEY(user_id) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS ratings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            movie_id INTEGER NOT NULL,
            rating INTEGER NOT NULL CHECK (rating >= 1 AND rating <= 10),
            UNIQUE(user_id, movie_id),
            FOREIGN KEY(user_id) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS reviews (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            movie_id INTEGER NOT NULL,
            review_text TEXT NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(user_id) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS email_verification_tokens (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            token TEXT UNIQUE NOT NULL,
            expires_at INTEGER NOT NULL,
            used_at INTEGER,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(user_id) REFERENCES users(id)
        );
        """
    )
    db.commit()
    migrate_users_table(db)


def migrate_users_table(db):
    # Backward-compatible migration from the initial username-based schema.
    cols = [row["name"] for row in db.execute("PRAGMA table_info(users)").fetchall()]
    if "email" not in cols and "username" in cols:
        db.execute("ALTER TABLE users RENAME COLUMN username TO email")
        db.commit()
    if "verified" not in cols:
        db.execute("ALTER TABLE users ADD COLUMN verified INTEGER NOT NULL DEFAULT 1")
        db.commit()


def create_verification_token(db, user_id):
    token = secrets.token_urlsafe(32)
    expires_at = int(time.time()) + (24 * 60 * 60)
    db.execute(
        "UPDATE email_verification_tokens SET used_at = ? WHERE user_id = ? AND used_at IS NULL",
        (int(time.time()), user_id),
    )
    db.execute(
        "INSERT INTO email_verification_tokens (user_id, token, expires_at) VALUES (?, ?, ?)",
        (user_id, token, expires_at),
    )
    db.commit()
    return token


def send_verification_email(recipient, verification_link):
    if not (SMTP_HOST and SMTP_PORT and SMTP_USER and SMTP_PASS and SMTP_FROM):
        return False

    msg = EmailMessage()
    msg["Subject"] = "Verify your movieverse.exe account"
    msg["From"] = SMTP_FROM
    msg["To"] = recipient
    msg.set_content(
        f"Welcome to movieverse.exe.\n\nVerify your email using this link:\n{verification_link}\n\nThis link expires in 24 hours."
    )

    try:
        if SMTP_PORT == 465:
            with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=20) as server:
                server.login(SMTP_USER, SMTP_PASS)
                server.send_message(msg)
        else:
            with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20) as server:
                server.ehlo()
                server.starttls()
                server.ehlo()
                server.login(SMTP_USER, SMTP_PASS)
                server.send_message(msg)
        return True
    except Exception:
        return False


def tmdb_get(path, params=None):
    params = params or {}
    params["api_key"] = TMDB_API_KEY
    query = urllib.parse.urlencode(params)
    url = f"https://api.themoviedb.org/3{path}?{query}"
    try:
        with urllib.request.urlopen(url, timeout=15) as response:
            return json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"TMDB request failed for {path}: {exc}") from exc


def tmdb_genre_map():
    data = tmdb_get("/genre/movie/list", {"language": "en-US"})
    genres = data.get("genres", [])
    return {g["id"]: g["name"] for g in genres}


def tmdb_genre_options():
    gmap = tmdb_genre_map()
    return [{"id": gid, "name": name} for gid, name in sorted(gmap.items(), key=lambda x: x[1])]


def normalize_movie(tmdb_movie, genre_lookup):
    genre_names = [genre_lookup.get(gid, "Unknown") for gid in tmdb_movie.get("genre_ids", [])]
    release_date = tmdb_movie.get("release_date") or ""
    year = int(release_date[:4]) if len(release_date) >= 4 and release_date[:4].isdigit() else 0
    return {
        "id": tmdb_movie.get("id"),
        "title": tmdb_movie.get("title", "Untitled"),
        "genre": ", ".join(genre_names) if genre_names else "N/A",
        "year": year,
        "description": tmdb_movie.get("overview", "No description available."),
        "poster_path": tmdb_movie.get("poster_path"),
        "poster_url": f"{TMDB_IMAGE_BASE}{tmdb_movie.get('poster_path')}" if tmdb_movie.get("poster_path") else "",
    }


def enrich_with_local_data(db, movies, user_id):
    if not movies:
        return movies

    ids = [m["id"] for m in movies]
    placeholders = ",".join(["?"] * len(ids))

    saved_rows = db.execute(
        f"SELECT movie_id FROM saved_movies WHERE user_id = ? AND movie_id IN ({placeholders})",
        [user_id] + ids,
    ).fetchall()
    saved_ids = {row["movie_id"] for row in saved_rows}

    user_rating_rows = db.execute(
        f"SELECT movie_id, rating FROM ratings WHERE user_id = ? AND movie_id IN ({placeholders})",
        [user_id] + ids,
    ).fetchall()
    user_rating_map = {row["movie_id"]: row["rating"] for row in user_rating_rows}

    avg_rows = db.execute(
        f"SELECT movie_id, AVG(rating) AS avg_rating, COUNT(*) AS rating_count FROM ratings WHERE movie_id IN ({placeholders}) GROUP BY movie_id",
        ids,
    ).fetchall()
    avg_map = {
        row["movie_id"]: {"avg_rating": float(row["avg_rating"]), "rating_count": int(row["rating_count"])}
        for row in avg_rows
    }

    for m in movies:
        stats = avg_map.get(m["id"], {"avg_rating": 0.0, "rating_count": 0})
        m["avg_rating"] = stats["avg_rating"]
        m["rating_count"] = stats["rating_count"]
        m["is_saved"] = m["id"] in saved_ids
        m["user_rating"] = user_rating_map.get(m["id"])
    return movies


def login_required(view):
    @wraps(view)
    def wrapped_view(*args, **kwargs):
        if "user_id" not in session:
            return redirect(url_for("login"))
        return view(*args, **kwargs)

    return wrapped_view


@app.before_request
def load_logged_in_user():
    user_id = session.get("user_id")
    if user_id is None:
        g.user = None
    else:
        g.user = get_db().execute(
            "SELECT id, email, verified FROM users WHERE id = ?", (user_id,)
        ).fetchone()


@app.route("/")
def index():
    if g.user:
        return redirect(url_for("collection"))
    return redirect(url_for("login"))


@app.route("/tmdb-check")
def tmdb_check():
    return {"tmdb_key_loaded": bool(TMDB_API_KEY)}


@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        error = None
        if not email:
            error = "Email is required."
        elif not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
            error = "Enter a valid email address."
        elif len(password) < 6:
            error = "Password must be at least 6 characters."

        if error is None:
            db = get_db()
            try:
                cursor = db.execute(
                    "INSERT INTO users (email, password_hash, verified) VALUES (?, ?, 0)",
                    (email, generate_password_hash(password)),
                )
                user_id = cursor.lastrowid
                db.commit()
                token = create_verification_token(db, user_id)
                verification_link = f"{APP_BASE_URL}{url_for('verify_email', token=token)}"
                sent = send_verification_email(email, verification_link)
                if sent:
                    flash("Account created. Verification email sent. Please verify before login.", "success")
                else:
                    flash(
                        f"Account created. Email sending is not configured, verify manually: {verification_link}",
                        "error",
                    )
                return redirect(url_for("login"))
            except sqlite3.IntegrityError:
                error = "Email already registered."

        flash(error, "error")

    return render_template("register.html", brand="movieverse.exe")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        db = get_db()
        user = db.execute(
            "SELECT id, email, verified, password_hash FROM users WHERE email = ?", (email,)
        ).fetchone()

        if user is None or not check_password_hash(user["password_hash"], password):
            flash("Invalid email or password.", "error")
        elif int(user["verified"]) != 1:
            token = create_verification_token(db, user["id"])
            verification_link = f"{APP_BASE_URL}{url_for('verify_email', token=token)}"
            sent = send_verification_email(user["email"], verification_link)
            if sent:
                flash("Email not verified. A new verification link has been sent.", "error")
            else:
                flash(f"Email not verified. Verify manually: {verification_link}", "error")
        else:
            session.clear()
            session["user_id"] = user["id"]
            flash(f"Welcome back, {user['email']}!", "success")
            return redirect(url_for("collection"))

    return render_template("login.html", brand="movieverse.exe")


@app.route("/verify-email/<token>")
def verify_email(token):
    db = get_db()
    now = int(time.time())
    row = db.execute(
        """
        SELECT evt.id, evt.user_id, evt.expires_at, evt.used_at, u.email
        FROM email_verification_tokens evt
        JOIN users u ON u.id = evt.user_id
        WHERE evt.token = ?
        """,
        (token,),
    ).fetchone()

    if row is None:
        flash("Invalid verification link.", "error")
        return redirect(url_for("login"))
    if row["used_at"] is not None:
        flash("This verification link is already used.", "error")
        return redirect(url_for("login"))
    if int(row["expires_at"]) < now:
        flash("Verification link expired. Request a new one.", "error")
        return redirect(url_for("resend_verification"))

    db.execute("UPDATE users SET verified = 1 WHERE id = ?", (row["user_id"],))
    db.execute("UPDATE email_verification_tokens SET used_at = ? WHERE id = ?", (now, row["id"]))
    db.commit()
    flash(f"Email verified for {row['email']}. You can now login.", "success")
    return redirect(url_for("login"))


@app.route("/resend-verification", methods=["GET", "POST"])
def resend_verification():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        db = get_db()
        user = db.execute("SELECT id, email, verified FROM users WHERE email = ?", (email,)).fetchone()
        if user is None:
            flash("No account found for that email.", "error")
        elif int(user["verified"]) == 1:
            flash("This email is already verified. Please login.", "success")
            return redirect(url_for("login"))
        else:
            token = create_verification_token(db, user["id"])
            verification_link = f"{APP_BASE_URL}{url_for('verify_email', token=token)}"
            sent = send_verification_email(user["email"], verification_link)
            if sent:
                flash("Verification link sent to your email.", "success")
            else:
                flash(f"Email sending not configured, verify manually: {verification_link}", "error")
            return redirect(url_for("login"))

    return render_template("resend_verification.html", brand="movieverse.exe")


@app.route("/logout")
@login_required
def logout():
    session.clear()
    flash("You have logged out.", "success")
    return redirect(url_for("login"))


@app.route("/collection")
@login_required
def collection():
    db = get_db()
    genre = request.args.get("genre", "").strip()
    year = request.args.get("year", "").strip()
    query = request.args.get("q", "").strip()
    page_raw = request.args.get("page", "1").strip()
    page = int(page_raw) if page_raw.isdigit() and int(page_raw) > 0 else 1
    page = min(page, 500)
    try:
        genre_lookup = tmdb_genre_map()
        genre_options = tmdb_genre_options()
    except RuntimeError:
        flash("TMDB is unreachable right now. Please try again in a moment.", "error")
        return render_template(
            "collection.html",
            brand="movieverse.exe",
            movies=[],
            genres=[],
            selected_genre=genre,
            selected_year=year,
            query=query,
            page=1,
            total_pages=1,
            total_results=0,
        )

    genre_id = int(genre) if genre.isdigit() else None
    params = {
        "language": "en-US",
        "page": page,
        "include_adult": "false",
    }
    if genre_id:
        params["with_genres"] = genre_id
    if year.isdigit():
        params["primary_release_year"] = int(year)

    try:
        if query:
            data = tmdb_get("/search/movie", {**params, "query": query})
        else:
            data = tmdb_get("/discover/movie", params)
    except RuntimeError:
        flash("Could not load movies from TMDB. Please try again.", "error")
        data = {"results": [], "total_pages": 1, "total_results": 0}

    movies = [normalize_movie(m, genre_lookup) for m in data.get("results", [])]
    movies = enrich_with_local_data(db, movies, g.user["id"])
    total_pages = min(int(data.get("total_pages", 1)), 500)
    total_results = int(data.get("total_results", 0))

    return render_template(
        "collection.html",
        brand="movieverse.exe",
        movies=movies,
        genres=genre_options,
        selected_genre=genre,
        selected_year=year,
        query=query,
        page=page,
        total_pages=total_pages,
        total_results=total_results,
    )


@app.route("/movie/<int:movie_id>")
@login_required
def movie_detail(movie_id):
    db = get_db()
    try:
        raw = tmdb_get(f"/movie/{movie_id}", {"language": "en-US"})
    except RuntimeError:
        flash("TMDB is unreachable right now. Please try again.", "error")
        return redirect(url_for("collection"))

    genre_lookup = {g["id"]: g["name"] for g in raw.get("genres", [])}
    raw["genre_ids"] = [g["id"] for g in raw.get("genres", [])]
    movie = normalize_movie(raw, genre_lookup)
    movie = enrich_with_local_data(db, [movie], g.user["id"])[0]

    if movie is None:
        flash("Movie not found.", "error")
        return redirect(url_for("collection"))

    reviews = db.execute(
        """
        SELECT rv.review_text, rv.created_at, u.email
        FROM reviews rv
        JOIN users u ON u.id = rv.user_id
        WHERE rv.movie_id = ?
        ORDER BY rv.created_at DESC
        """,
        (movie_id,),
    ).fetchall()

    return render_template(
        "movie_detail.html", brand="movieverse.exe", movie=movie, reviews=reviews
    )


@app.route("/save/<int:movie_id>", methods=["POST"])
@login_required
def save_movie(movie_id):
    db = get_db()
    try:
        db.execute(
            "INSERT INTO saved_movies (user_id, movie_id) VALUES (?, ?)",
            (g.user["id"], movie_id),
        )
        db.commit()
        flash("Movie saved.", "success")
    except sqlite3.IntegrityError:
        flash("Movie already saved.", "error")

    return redirect(request.referrer or url_for("collection"))


@app.route("/unsave/<int:movie_id>", methods=["POST"])
@login_required
def unsave_movie(movie_id):
    db = get_db()
    db.execute(
        "DELETE FROM saved_movies WHERE user_id = ? AND movie_id = ?",
        (g.user["id"], movie_id),
    )
    db.commit()
    flash("Movie removed from saved list.", "success")
    return redirect(request.referrer or url_for("saved"))


@app.route("/saved")
@login_required
def saved():
    db = get_db()
    saved_ids = db.execute(
        "SELECT movie_id FROM saved_movies WHERE user_id = ? ORDER BY id DESC",
        (g.user["id"],),
    ).fetchall()
    movie_ids = [row["movie_id"] for row in saved_ids]

    try:
        genre_lookup = tmdb_genre_map()
    except RuntimeError:
        flash("TMDB is unreachable right now. Saved movie details cannot be loaded.", "error")
        return render_template("saved.html", brand="movieverse.exe", movies=[])

    movies = []
    for mid in movie_ids:
        try:
            raw = tmdb_get(f"/movie/{mid}", {"language": "en-US"})
            raw["genre_ids"] = [g["id"] for g in raw.get("genres", [])]
            movies.append(normalize_movie(raw, genre_lookup))
        except RuntimeError:
            continue

    movies = enrich_with_local_data(db, movies, g.user["id"])

    return render_template("saved.html", brand="movieverse.exe", movies=movies)


@app.route("/rate/<int:movie_id>", methods=["POST"])
@login_required
def rate_movie(movie_id):
    db = get_db()
    raw = request.form.get("rating", "")

    if not raw.isdigit():
        flash("Rating must be a number from 1 to 10.", "error")
        return redirect(request.referrer or url_for("collection"))

    rating = int(raw)
    if rating < 1 or rating > 10:
        flash("Rating must be between 1 and 10.", "error")
        return redirect(request.referrer or url_for("collection"))

    db.execute(
        """
        INSERT INTO ratings (user_id, movie_id, rating)
        VALUES (?, ?, ?)
        ON CONFLICT(user_id, movie_id)
        DO UPDATE SET rating = excluded.rating
        """,
        (g.user["id"], movie_id, rating),
    )
    db.commit()
    flash("Your rating has been saved.", "success")
    return redirect(request.referrer or url_for("collection"))


@app.route("/review/<int:movie_id>", methods=["POST"])
@login_required
def review_movie(movie_id):
    review_text = request.form.get("review_text", "").strip()
    if not review_text:
        flash("Review cannot be empty.", "error")
        return redirect(request.referrer or url_for("movie_detail", movie_id=movie_id))

    db = get_db()
    db.execute(
        "INSERT INTO reviews (user_id, movie_id, review_text) VALUES (?, ?, ?)",
        (g.user["id"], movie_id, review_text),
    )
    db.commit()
    flash("Review submitted.", "success")
    return redirect(url_for("movie_detail", movie_id=movie_id))


@app.route("/random")
@login_required
def random_movie():
    db = get_db()
    genre = request.args.get("genre", "").strip()
    min_year = request.args.get("min_year", "").strip()
    max_year = request.args.get("max_year", "").strip()
    min_rating = request.args.get("min_rating", "").strip()

    try:
        genre_lookup = tmdb_genre_map()
        genre_options = tmdb_genre_options()
    except RuntimeError:
        flash("TMDB is unreachable right now. Random picker is temporarily unavailable.", "error")
        return render_template(
            "random.html",
            brand="movieverse.exe",
            picked=None,
            genres=[],
            genre=genre,
            min_year=min_year,
            max_year=max_year,
            min_rating=min_rating,
        )
    genre_id = int(genre) if genre.isdigit() else None

    params = {
        "language": "en-US",
        "include_adult": "false",
        "sort_by": "popularity.desc",
    }
    if genre_id:
        params["with_genres"] = genre_id
    if min_year.isdigit():
        params["primary_release_date.gte"] = f"{int(min_year)}-01-01"
    if max_year.isdigit():
        params["primary_release_date.lte"] = f"{int(max_year)}-12-31"

    try:
        first_page = tmdb_get("/discover/movie", {**params, "page": 1})
        total_pages = min(int(first_page.get("total_pages", 1)), 500)
        picked_page = random.randint(1, max(total_pages, 1))
        data = tmdb_get("/discover/movie", {**params, "page": picked_page})
    except RuntimeError:
        flash("Could not fetch random movie from TMDB. Please try again.", "error")
        data = {"results": []}

    candidates = [normalize_movie(m, genre_lookup) for m in data.get("results", [])]
    candidates = enrich_with_local_data(db, candidates, g.user["id"])

    if min_rating and min_rating.replace(".", "", 1).isdigit():
        threshold = float(min_rating)
        candidates = [m for m in candidates if m.get("avg_rating", 0) >= threshold]

    picked = random.choice(candidates) if candidates else None

    return render_template(
        "random.html",
        brand="movieverse.exe",
        picked=picked,
        genres=genre_options,
        genre=genre,
        min_year=min_year,
        max_year=max_year,
        min_rating=min_rating,
    )


with app.app_context():
    init_db()


if __name__ == "__main__":
    app.run(debug=True)
