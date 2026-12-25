import io
import json
import os
import shutil
import sys
import tempfile
import unittest
import zipfile
from unittest.mock import patch

from flask import Flask
from flask_babel import Babel

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

import cps
if not cps.cli_param.gd_path:
    cps.cli_param.gd_path = "/tmp/test_gd.db"

from cps import calibre_db, config, constants, db, ub, zip_import
from cps.cw_login import LoginManager
from cps.editbooks import editbook
from cps.web import web


SAMPLE_OPF = """<?xml version='1.0' encoding='utf-8'?>
<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="uuid_id" version="2.0">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:opf="http://www.idpf.org/2007/opf">
    <dc:identifier opf:scheme="calibre">42</dc:identifier>
    <dc:identifier opf:scheme="uuid">11111111-2222-3333-4444-555555555555</dc:identifier>
    <dc:identifier opf:scheme="ISBN">9780140449136</dc:identifier>
    <dc:title>{title}</dc:title>
    <dc:creator opf:file-as="{author}" opf:role="aut">{author}</dc:creator>
    <dc:description>&lt;p&gt;Imported from Calibre OPF&lt;/p&gt;</dc:description>
    <dc:publisher>THC Press</dc:publisher>
    <dc:date>2020-05-10T00:00:00+00:00</dc:date>
    <dc:language>spa</dc:language>
    <dc:subject>Sci-Fi</dc:subject>
    <meta name="calibre:rating" content="8"/>
  </metadata>
  <guide>
    <reference type="cover" title="Cover" href="cover.jpg"/>
  </guide>
</package>
"""


def make_minimal_epub_bytes(title="Sample", author="Author", extra_marker="v1"):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0"?>'
            '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="content.opf" media-type="application/oebps-package+xml"/>'
            '</rootfiles></container>',
        )
        zf.writestr(
            "content.opf",
            f'<?xml version="1.0" encoding="utf-8"?>'
            f'<package xmlns="http://www.idpf.org/2007/opf" version="2.0">'
            f'<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            f'<dc:title>{title}</dc:title>'
            f'<dc:creator>{author}</dc:creator>'
            f'<dc:language>es</dc:language>'
            f'</metadata><manifest/><spine/></package>',
        )
        zf.writestr("chapter1.xhtml", f"<html><body><p>{extra_marker}</p></body></html>")
    return buf.getvalue()


class FakeUser:
    def __init__(self, user_id, name, role=constants.DEFAULT_USER_ROLES, anonymous=False):
        self.id = user_id
        self.name = name
        self.role = role
        self._anonymous = anonymous

    @property
    def is_authenticated(self):
        return True

    @property
    def is_anonymous(self):
        return self._anonymous

    @property
    def is_active(self):
        return True

    def get_id(self):
        return str(self.id)

    def role_admin(self):
        return constants.has_flag(self.role, constants.ROLE_ADMIN)

    def role_upload(self):
        return constants.has_flag(self.role, constants.ROLE_UPLOAD)

    def role_edit(self):
        return constants.has_flag(self.role, constants.ROLE_EDIT)

    def role_download(self):
        return constants.has_flag(self.role, constants.ROLE_DOWNLOAD)

    def role_viewer(self):
        return constants.has_flag(self.role, constants.ROLE_VIEWER)

    def role_delete_books(self):
        return constants.has_flag(self.role, constants.ROLE_DELETE_BOOKS)

    def role_edit_shelfs(self):
        return constants.has_flag(self.role, constants.ROLE_EDIT_SHELFS)

    def role_passwd(self):
        return constants.has_flag(self.role, constants.ROLE_PASSWD)

    def filter_language(self):
        return "all"

    def list_allowed_tags(self):
        return [""]

    def list_denied_tags(self):
        return [""]

    def list_allowed_column_values(self):
        return [""]

    def list_denied_column_values(self):
        return [""]

    def check_visibility(self, value):
        return True

    def show_detail_random(self):
        return False


class TestZipImportAndRatings(unittest.TestCase):

    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="cw_test_")
        self.lib_dir = os.path.join(self.tmp_dir, "library")
        os.makedirs(self.lib_dir, exist_ok=True)
        src_metadata = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "library", "metadata.db"))
        shutil.copyfile(src_metadata, os.path.join(self.lib_dir, "metadata.db"))
        self.app_db_path = os.path.join(self.tmp_dir, "app.db")

        # Initialize isolated app.db and metadata.db sessions
        self.orig_ub_session = ub.session
        self.orig_ub_path = ub.app_DB_path
        self.orig_calibre_class_dir = db.CalibreDB.config_calibre_dir
        self.orig_calibre_app_path = db.CalibreDB.app_db_path
        self.orig_config_dict = config.__dict__.copy()
        self.orig_config_dirty = list(config.__dict__.get("dirty", []))

        ub.init_db(self.app_db_path)
        u1 = ub.User(name="alice", email="alice@test.local", role=constants.DEFAULT_USER_ROLES, password="x")
        u2 = ub.User(name="bob", email="bob@test.local", role=constants.DEFAULT_USER_ROLES, password="x")
        ub.session.add_all([u1, u2])
        ub.session.commit()
        self.alice = FakeUser(u1.id, "alice")
        self.bob = FakeUser(u2.id, "bob")

        # Populate unloaded _Settings column defaults without running logger.setup side effects
        from cps.config_sql import _Settings
        for col_name, col in _Settings.__table__.columns.items():
            if col_name not in config.__dict__:
                default = col.default.arg if (col.default is not None and not callable(col.default.arg)) else None
                setattr(config, col_name, default)

        config.config_calibre_dir = self.lib_dir
        config.config_calibre_split = False
        config.config_use_google_drive = False
        config.config_upload_formats = "epub,txt,pdf"
        config.config_check_extensions = False
        config.config_uploading = 1
        config.config_anonbrowse = 0
        config.config_rarfile_location = ""
        config.db_configured = True
        config.config_restricted_column = 0
        config.config_port = 8083
        config.config_unicode_filename = False
        config.config_embed_metadata = False

        self.app = Flask(__name__)
        self.app.config["SECRET_KEY"] = "test-zip-ratings-secret"
        self.app.config["LOGIN_DISABLED"] = True
        Babel(self.app)
        self.login_manager = LoginManager()
        self.login_manager.init_app(self.app)
        self.current_test_user = self.alice
        self.login_manager.anonymous_user = lambda: self.current_test_user

        @self.login_manager.user_loader
        def load_user(user_id, random=None, session_key=None):
            return self.current_test_user

        self.app.register_blueprint(web)
        self.app.register_blueprint(editbook)
        self.client = self.app.test_client()

        calibre_db.update_config(config, self.lib_dir, self.app_db_path)
        self.calibre_ctx = self.app.app_context()
        self.calibre_ctx.push()
        calibre_db.setup_db(self.lib_dir, self.app_db_path)

    def tearDown(self):
        try:
            calibre_db.session.close()
        except Exception:
            pass
        try:
            ub.dispose()
        except Exception:
            pass
        self.calibre_ctx.pop()
        ub.session = self.orig_ub_session
        ub.app_DB_path = self.orig_ub_path
        db.CalibreDB.config_calibre_dir = self.orig_calibre_class_dir
        db.CalibreDB.app_db_path = self.orig_calibre_app_path
        config.__dict__.clear()
        config.__dict__.update(self.orig_config_dict)
        config.__dict__["dirty"] = self.orig_config_dirty
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _build_calibre_zip(self, epub_bytes, txt_bytes=b"hello world", title="Dune", author="Frank Herbert"):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("metadata.db", b"SQLite format 3\x00ignored")
            zf.writestr("__MACOSX/._junk.epub", b"junk")
            zf.writestr("../evil.epub", b"evil")
            folder = f"{author}/{title} (42)"
            zf.writestr(f"{folder}/metadata.opf", SAMPLE_OPF.format(title=title, author=author).encode("utf-8"))
            zf.writestr(f"{folder}/cover.jpg", b"\xff\xd8\xff\xe0fakejpegcover")
            zf.writestr(f"{folder}/{title}.epub", epub_bytes)
            if txt_bytes is not None:
                zf.writestr(f"{folder}/{title}.txt", txt_bytes)
        buf.seek(0)
        return buf

    def test_calibre_zip_import_and_security_filters(self):
        initial_count = calibre_db.session.query(db.Books).count()
        epub_v1 = make_minimal_epub_bytes("Dune", "Frank Herbert", "version1")
        zip_buf = self._build_calibre_zip(epub_v1)

        with patch("cps.editbooks.WorkerThread.add"), \
                patch("cps.zip_import.helper.add_book_to_thumbnail_cache"), \
                patch("cps.editbooks.current_user", self.alice):
            resp = self.client.post(
                "/upload",
                data={"btn-upload": (zip_buf, "calibre_export.zip")},
                content_type="multipart/form-data",
            )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(calibre_db.session.query(db.Books).count(), initial_count + 1)

        book = calibre_db.session.query(db.Books).filter(db.Books.title == "Dune").first()
        self.assertIsNotNone(book)
        formats = sorted(d.format.upper() for d in book.data)
        self.assertEqual(formats, ["EPUB", "TXT"])
        tag_names = {t.name for t in book.tags}
        self.assertIn("Sci-Fi", tag_names)
        self.assertIn("Subido por: alice", tag_names)
        self.assertEqual(book.ratings[0].rating, 8)
        self.assertEqual(book.has_cover, 1)
        self.assertTrue(os.path.isfile(os.path.join(self.lib_dir, book.path, "cover.jpg")))

    def test_distinct_versions_kept_and_identical_binary_skipped(self):
        initial_count = calibre_db.session.query(db.Books).count()
        epub_v1 = make_minimal_epub_bytes("Dune", "Frank Herbert", "good-edition")
        epub_v2 = make_minimal_epub_bytes("Dune", "Frank Herbert", "different-edition")

        with patch("cps.editbooks.WorkerThread.add"), \
                patch("cps.editbooks.render_title_template", return_value="<a>existing</a>"), \
                patch("cps.zip_import.helper.add_book_to_thumbnail_cache"), \
                patch("cps.editbooks.helper.add_book_to_thumbnail_cache"):
            # Alice uploads version 1
            self.current_test_user = self.alice
            with patch("cps.editbooks.current_user", self.alice):
                resp1 = self.client.post(
                    "/upload",
                    data={"btn-upload": (io.BytesIO(epub_v1), "dune_v1.epub")},
                    content_type="multipart/form-data",
                )
            self.assertEqual(resp1.status_code, 200)

            # Bob uploads version 2 (same title/author, different bytes -> keep separate!)
            self.current_test_user = self.bob
            with patch("cps.editbooks.current_user", self.bob):
                resp2 = self.client.post(
                    "/upload",
                    data={"btn-upload": (io.BytesIO(epub_v2), "dune_v2.epub")},
                    content_type="multipart/form-data",
                )
            self.assertEqual(resp2.status_code, 200)

            books = calibre_db.session.query(db.Books).filter(db.Books.title == "Dune").all()
            self.assertEqual(len(books), 2)
            all_tag_sets = [{t.name for t in b.tags} for b in books]
            self.assertTrue(any("Subido por: alice" in ts and "Subido por: bob" not in ts for ts in all_tag_sets))
            self.assertTrue(any("Subido por: bob" in ts and "Subido por: alice" not in ts for ts in all_tag_sets))

            # Bob re-uploads byte-for-byte identical version 1 -> skip duplicate, append bob's tag
            with patch("cps.editbooks.current_user", self.bob):
                resp3 = self.client.post(
                    "/upload",
                    data={"btn-upload": (io.BytesIO(epub_v1), "dune_v1_copy.epub")},
                    content_type="multipart/form-data",
                )
            self.assertEqual(resp3.status_code, 200)

            books_after = calibre_db.session.query(db.Books).filter(db.Books.title == "Dune").all()
            self.assertEqual(len(books_after), 2)
            self.assertEqual(calibre_db.session.query(db.Books).count(), initial_count + 2)
            v1_book = next(b for b in books_after if "Subido por: alice" in {t.name for t in b.tags})
            self.assertIn("Subido por: bob", {t.name for t in v1_book.tags})

    def test_chunked_zip_upload_and_batch_processing(self):
        initial_count = calibre_db.session.query(db.Books).count()
        epub_a = make_minimal_epub_bytes("Foundation", "Isaac Asimov", "book-a")
        epub_b = make_minimal_epub_bytes("Hyperion", "Dan Simmons", "book-b")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("Foundation.epub", epub_a)
            zf.writestr("Hyperion.epub", epub_b)
        raw_bytes = buf.getvalue()
        mid = len(raw_bytes) // 2
        upload_id = "0123456789abcdef0123456789abcdef"

        with patch("cps.editbooks.WorkerThread.add"), \
                patch("cps.zip_import.helper.add_book_to_thumbnail_cache"), \
                patch("cps.editbooks.current_user", self.alice):
            r1 = self.client.post(
                "/upload/chunk",
                data={
                    "upload_id": upload_id,
                    "chunk_index": "0",
                    "total_chunks": "2",
                    "chunk": (io.BytesIO(raw_bytes[:mid]), "part0"),
                },
                content_type="multipart/form-data",
            )
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(json.loads(r1.data)["status"], "uploading")

            r2 = self.client.post(
                "/upload/chunk",
                data={
                    "upload_id": upload_id,
                    "chunk_index": "1",
                    "total_chunks": "2",
                    "chunk": (io.BytesIO(raw_bytes[mid:]), "part1"),
                },
                content_type="multipart/form-data",
            )
            self.assertEqual(r2.status_code, 200)
            data2 = json.loads(r2.data)
            self.assertEqual(data2["status"], "ready")
            self.assertEqual(data2["total_books"], 2)

            p1 = self.client.post(
                "/upload/process_zip",
                data={"upload_id": upload_id, "filename": "multi.zip", "batch_size": "1"},
            )
            self.assertEqual(p1.status_code, 200)
            pd1 = json.loads(p1.data)
            self.assertEqual(pd1["status"], "processing")
            self.assertEqual(pd1["processed"], 1)

            p2 = self.client.post(
                "/upload/process_zip",
                data={"upload_id": upload_id, "filename": "multi.zip", "batch_size": "1"},
            )
            self.assertEqual(p2.status_code, 200)
            pd2 = json.loads(p2.data)
            self.assertEqual(pd2["status"], "done")
            self.assertEqual(pd2["added"], 2)

        self.assertEqual(calibre_db.session.query(db.Books).count(), initial_count + 2)

    def test_community_book_rating_average_update_and_clear(self):
        epub_bytes = make_minimal_epub_bytes("Rated Book", "Rated Author", "rate-me")
        with patch("cps.editbooks.WorkerThread.add"), \
                patch("cps.editbooks.helper.add_book_to_thumbnail_cache"), \
                patch("cps.editbooks.current_user", self.alice):
            self.client.post(
                "/upload",
                data={"btn-upload": (io.BytesIO(epub_bytes), "rated.epub")},
                content_type="multipart/form-data",
            )
        book = calibre_db.session.query(db.Books).filter(db.Books.title == "Rated Book").first()
        self.assertIsNotNone(book)

        # Alice (non-edit DEFAULT_USER_ROLES) rates 5 stars
        with patch("cps.web.current_user", self.alice):
            r1 = self.client.post(f"/book/{book.id}/rate", json={"rating": 5})
        self.assertEqual(r1.status_code, 200)
        d1 = json.loads(r1.data)
        self.assertEqual(d1["avg_rating"], 5.0)
        self.assertEqual(d1["rating_count"], 1)
        self.assertEqual(d1["display_stars"], 5)

        # Bob rates 3 stars -> avg 4.0 -> calibre rating = 8
        with patch("cps.web.current_user", self.bob):
            r2 = self.client.post(f"/book/{book.id}/rate", json={"rating": 3})
        self.assertEqual(r2.status_code, 200)
        d2 = json.loads(r2.data)
        self.assertEqual(d2["avg_rating"], 4.0)
        self.assertEqual(d2["rating_count"], 2)
        self.assertEqual(d2["display_stars"], 4)
        calibre_db.session.refresh(book)
        self.assertEqual(book.ratings[0].rating, 8)

        # Invalid rating rejected
        with patch("cps.web.current_user", self.bob):
            r_bad = self.client.post(f"/book/{book.id}/rate", json={"rating": 9})
        self.assertEqual(r_bad.status_code, 400)

        # Alice clears vote -> only Bob's 3 stars left (calibre rating = 6)
        with patch("cps.web.current_user", self.alice):
            r3 = self.client.post(f"/book/{book.id}/rate", json={"rating": 0})
        self.assertEqual(r3.status_code, 200)
        d3 = json.loads(r3.data)
        self.assertEqual(d3["avg_rating"], 3.0)
        self.assertEqual(d3["rating_count"], 1)
        calibre_db.session.refresh(book)
        self.assertEqual(book.ratings[0].rating, 6)

        # Bob clears vote -> empty ratings
        with patch("cps.web.current_user", self.bob):
            r4 = self.client.post(f"/book/{book.id}/rate", json={"rating": 0})
        self.assertEqual(r4.status_code, 200)
        d4 = json.loads(r4.data)
        self.assertEqual(d4["rating_count"], 0)
        calibre_db.session.refresh(book)
        self.assertEqual(len(book.ratings), 0)

    def test_uploader_can_delete_own_book_without_delete_role_and_others_cannot(self):
        self.assertFalse(self.alice.role_delete_books())
        self.assertFalse(self.bob.role_delete_books())

        epub_alice = make_minimal_epub_bytes("Alice Secret Notes", "Alice Author", "alice-del-1")
        epub_bob = make_minimal_epub_bytes("Bob Shared Book", "Bob Author", "bob-del-1")

        with patch("cps.editbooks.WorkerThread.add"), \
                patch("cps.editbooks.helper.add_book_to_thumbnail_cache"):
            self.current_test_user = self.alice
            with patch("cps.editbooks.current_user", self.alice):
                self.client.post(
                    "/upload",
                    data={"btn-upload": (io.BytesIO(epub_alice), "alice.epub")},
                    content_type="multipart/form-data",
                )
            self.current_test_user = self.bob
            with patch("cps.editbooks.current_user", self.bob):
                self.client.post(
                    "/upload",
                    data={"btn-upload": (io.BytesIO(epub_bob), "bob.epub")},
                    content_type="multipart/form-data",
                )

        alice_book = calibre_db.session.query(db.Books).filter(db.Books.title == "Alice Secret Notes").first()
        bob_book = calibre_db.session.query(db.Books).filter(db.Books.title == "Bob Shared Book").first()
        self.assertIsNotNone(alice_book)
        self.assertIsNotNone(bob_book)

        # Helper permission checks
        self.assertTrue(zip_import.user_can_delete_book(self.alice, alice_book))
        self.assertFalse(zip_import.user_can_delete_book(self.alice, bob_book))
        self.assertTrue(zip_import.user_can_delete_book(self.bob, bob_book))
        self.assertFalse(zip_import.user_can_delete_book(self.bob, alice_book))

        admin_deleter = FakeUser(99, "moderator", role=constants.DEFAULT_USER_ROLES | constants.ROLE_DELETE_BOOKS)
        self.assertTrue(zip_import.user_can_delete_book(admin_deleter, alice_book))
        self.assertTrue(zip_import.user_can_delete_book(admin_deleter, bob_book))

        # Bob tries to delete Alice's book via UI POST -> rejected, book still exists, redirected to detail view
        self.current_test_user = self.bob
        with patch("cps.editbooks.current_user", self.bob):
            resp_forbidden = self.client.post(f"/delete/{alice_book.id}")
        self.assertEqual(resp_forbidden.status_code, 302)
        self.assertIn(f"/book/{alice_book.id}", resp_forbidden.headers.get("Location", ""))
        self.assertIsNotNone(calibre_db.session.query(db.Books).filter(db.Books.id == alice_book.id).first())

        # Alice deletes her own book via UI POST -> deleted from DB and disk
        alice_book_dir = os.path.join(self.lib_dir, alice_book.path)
        self.assertTrue(os.path.isdir(alice_book_dir))
        self.current_test_user = self.alice
        with patch("cps.editbooks.current_user", self.alice):
            resp_ok = self.client.post(f"/delete/{alice_book.id}")
        self.assertEqual(resp_ok.status_code, 302)
        self.assertIsNone(calibre_db.session.query(db.Books).filter(db.Books.id == alice_book.id).first())
        self.assertFalse(os.path.exists(alice_book_dir))

        # Alice tries to delete Bob's book via AJAX -> rejected, Bob's book stays
        with patch("cps.editbooks.current_user", self.alice):
            resp_ajax_deny = self.client.post("/ajax/deletebook", json={"bookid": [bob_book.id]})
        self.assertEqual(resp_ajax_deny.status_code, 200)
        deny_payload = json.loads(resp_ajax_deny.data)
        self.assertEqual(deny_payload[0]["type"], "danger")
        self.assertIsNotNone(calibre_db.session.query(db.Books).filter(db.Books.id == bob_book.id).first())

        # Bob deletes his own book via AJAX -> succeeds
        self.current_test_user = self.bob
        with patch("cps.editbooks.current_user", self.bob):
            resp_ajax_ok = self.client.post("/ajax/deletebook", json={"bookid": [bob_book.id]})
        self.assertEqual(resp_ajax_ok.status_code, 200)
        ok_payload = json.loads(resp_ajax_ok.data)
        self.assertEqual(ok_payload[0]["type"], "success")
        self.assertIsNone(calibre_db.session.query(db.Books).filter(db.Books.id == bob_book.id).first())


if __name__ == "__main__":
    unittest.main()
