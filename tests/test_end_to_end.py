"""Build the example book from a clean copy, the way the README tells a new user to."""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from picturebook import bookdata, cli
from picturebook.bookdata import CHARACTERS_KEY, load_book, shared_file

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "pip-forgets"


def setUpModule():
    """Hide real credentials, so a run here behaves like one on CI."""
    from unittest import mock

    from picturebook import backends
    env = mock.patch.dict(os.environ)
    env.start()
    os.environ.pop("REPLICATE_API_TOKEN", None)
    keychain = mock.patch.object(backends, "keychain", lambda service: "")
    keychain.start()
    unittest.addModuleCleanup(env.stop)
    unittest.addModuleCleanup(keychain.stop)


def run(*argv: str) -> str:
    """Run one command and return what it printed. A non-zero exit raises."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        try:
            cli.main(list(argv))
        except SystemExit as exit_:
            if exit_.code not in (0, None):
                raise
    return out.getvalue()


class ExampleBookTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.book = self.tmp / "pip-forgets"
        shutil.copytree(EXAMPLE, self.book, ignore=shutil.ignore_patterns("images", "build"))

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_pdf_with_no_art(self):
        run("pdf", str(self.book))
        pdf = self.book / "build" / "pip-forgets.pdf"
        self.assertTrue(pdf.read_bytes().startswith(b"%PDF"))

    def test_placeholders_then_pdf_and_reader(self):
        run("placeholders", str(self.book))
        with Image.open(self.book / "images" / "page-01.png") as img:
            self.assertEqual(img.width, img.height, "the example book wants square art")
        run("pdf", str(self.book), "--variant", "all")
        run("reader", str(self.book))
        html = (self.book / "build" / "reader" / "index.html").read_text(encoding="utf-8")
        self.assertIn("<ruby>", html)
        self.assertIn("Pip Forgets", html)

    def test_placeholder_note_stays_clear_of_the_text_band(self):
        run("placeholders", str(self.book))
        with Image.open(self.book / "images" / "page-01.png") as img:
            rgb = img.convert("RGB")
        note = (160, 167, 176)  # the colour only the PLACEHOLDER line is drawn in
        rows = [y for y in range(rgb.height) for x in range(0, rgb.width)
                if rgb.getpixel((x, y)) == note]
        self.assertTrue(rows, "the placeholder note is drawn")
        # The text band covers up to the top or bottom 40% of a page.
        self.assertGreater(min(rows), 0.4 * rgb.height)
        self.assertLess(max(rows), 0.6 * rgb.height)

    def test_print_draw_in_editions(self):
        out = self.tmp / "print"
        run("print", str(self.book), "--out", str(out), "--only", "draw-in")
        self.assertTrue((out / "pip-forgets" / "pip-forgets-draw-in-letter.pdf").exists())
        self.assertTrue((out / "README.txt").exists())

    def test_print_readme_gives_the_real_sheet_count(self):
        path = self.book / "book-data.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["pages"] = data["pages"][:4]  # cover and 4 pages: 5 pages, 2 sheets
        path.write_text(json.dumps(data), encoding="utf-8")
        out = self.tmp / "print"
        run("print", str(self.book), "--out", str(out), "--only", "draw-in")
        readme = (out / "README.txt").read_text(encoding="utf-8")
        self.assertIn("The book is 2 sheets.", readme)
        pdf = (out / "pip-forgets" / "pip-forgets-draw-in-booklet.pdf").read_bytes()
        printed_sides = len(re.findall(rb"/Type /Page\b(?!s)", pdf))
        self.assertEqual(printed_sides, 2 * 2, "two sides to each of the 2 sheets")

    def test_manual_backend_writes_a_queue(self):
        run("generate", str(self.book), "--style", "line")
        queue = self.book / "images" / "_incoming" / "_queue.md"
        self.assertIn("squirrel", queue.read_text(encoding="utf-8"))

    def test_manual_backend_writes_no_cache_and_claims_nothing_sent(self):
        out = run("generate", str(self.book), "--style", "line")
        again = run("generate", str(self.book), "--style", "line")
        self.assertFalse((self.book / "images" / ".generate-cache.json").exists())
        for text in (out, again):
            self.assertIn("queued, none sent", text)
            self.assertNotIn("cached", text)
            self.assertNotIn(" sent,", text)

    def test_dry_run_names_each_seed(self):
        out = run("generate", str(self.book), "--style", "line", "--backend", "replicate",
                  "--seeds", "1234,1235", "--pages", "1", "--dry-run")
        self.assertIn("seed 1234", out)
        self.assertIn("seed 1235", out)

    def fails_with(self, *argv: str) -> str:
        """The message of a clean exit. A traceback would be another exception."""
        with self.assertRaises(SystemExit) as caught:
            run(*argv)
        self.assertIsInstance(caught.exception.code, str)
        return caught.exception.code

    def test_import_from_a_missing_folder_is_a_clean_error(self):
        message = self.fails_with("import", str(self.book), str(self.tmp / "missing-folder"))
        self.assertIn("missing-folder", message)

    def test_bad_seeds_are_a_clean_error(self):
        self.assertIn("--seeds", self.fails_with(
            "generate", str(self.book), "--seeds", "a,b", "--dry-run"))
        self.assertIn("--seeds", self.fails_with(
            "styles", str(self.book), "--seeds", "a,b"))

    def test_a_page_the_book_lacks_is_a_clean_error(self):
        self.assertIn("no page 99", self.fails_with(
            "generate", str(self.book), "--pages", "99", "--dry-run"))

    def test_an_unknown_model_is_a_clean_error_even_in_a_dry_run(self):
        self.assertIn("unknown model 'nope'", self.fails_with(
            "generate", str(self.book), "--model", "nope", "--dry-run"))

    def test_a_page_with_no_image_key_is_skipped_by_generate(self):
        data = json.loads((self.book / "book-data.json").read_text(encoding="utf-8"))
        del data["pages"][0]["image"]
        (self.book / "book-data.json").write_text(json.dumps(data), encoding="utf-8")
        out = run("generate", str(self.book), "--style", "line", "--dry-run")
        self.assertIn("skipping, no image name in book-data.json: page 1", out)
        self.assertNotIn("page-01.png", out)
        self.assertIn("page-02.png", out)

    def test_text_positions_keeps_hand_set_values_and_writes_a_backup(self):
        path = self.book / "book-data.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        pages = data["pages"]
        pages[0]["prompt"] = "A squirrel. Keep the lower third clear."
        pages[0]["text_position"] = "top"          # the sentence says bottom: cleared
        pages[1]["prompt"] = "A squirrel on a log."  # no Keep sentence
        pages[1]["text_position"] = "top"          # set by hand: kept
        pages[2]["prompt"] = "A squirrel. Keep the top clear."
        pages[2].pop("text_position", None)         # the sentence says top: added
        pages[3]["prompt"] = "A squirrel. Keep the middle quiet."
        pages[3]["text_position"] = "top"          # neither: kept
        path.write_text(json.dumps(data), encoding="utf-8")
        before = path.read_text(encoding="utf-8")
        run("text-positions", str(self.book))
        after = json.loads(path.read_text(encoding="utf-8"))["pages"]
        self.assertNotIn("text_position", after[0])
        self.assertEqual(after[1]["text_position"], "top")
        self.assertEqual(after[2]["text_position"], "top")
        self.assertEqual(after[3]["text_position"], "top")
        self.assertEqual(
            (self.book / "book-data.json.bak").read_text(encoding="utf-8"), before)

    def test_styles_default_pages_stay_inside_the_book(self):
        data = json.loads((self.book / "book-data.json").read_text(encoding="utf-8"))
        data["pages"] = data["pages"][:5]
        (self.book / "book-data.json").write_text(json.dumps(data), encoding="utf-8")
        out = run("styles", str(self.book), "--styles", "house", "--dry-run")
        self.assertIn("house-page-01-", out)
        self.assertIn("house-page-03-", out)
        self.assertNotIn("page-09", out)
        message = self.fails_with("styles", str(self.book), "--pages", "9", "--dry-run")
        self.assertIn("no page 9", message)

    def test_styles_honours_a_style_block_set_in_book_data(self):
        data = json.loads((self.book / "book-data.json").read_text(encoding="utf-8"))
        data["style_blocks"] = {"color": "A MARKER STYLE FROM THE BOOK."}
        (self.book / "book-data.json").write_text(json.dumps(data), encoding="utf-8")
        out = run("styles", str(self.book), "--styles", "house", "--pages", "1", "--dry-run")
        self.assertIn("A MARKER STYLE FROM THE BOOK.", out)

    def test_prompts_and_check(self):
        run("prompts", str(self.book))
        self.assertTrue((self.book / "text-and-prompts.md").exists())
        self.assertIn("0 page(s) to look at", run("check", str(self.book)))


class MinimalBookTest(unittest.TestCase):
    """A book with only a title and pages builds, and a bad one is named."""

    PAGES = [
        {"n": 1, "en": "A fox ran. It was quick. It was red.", "zh": "狐狸跑得快。"},
        {"n": 2, "en": "A hen sat. It was calm. It was warm.", "zh": "母鸡坐着。"},
    ]

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.book = self.tmp / "tiny"
        self.book.mkdir()

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def write(self, **fields) -> None:
        data = {"title": {"en": "Tiny"}, "pages": self.PAGES, **fields}
        (self.book / "book-data.json").write_text(json.dumps(data), encoding="utf-8")

    def error_of(self, *argv: str) -> str:
        with self.assertRaises(SystemExit) as caught:
            run(*argv)
        self.assertIsInstance(caught.exception.code, str)
        return caught.exception.code

    def test_title_and_pages_build_a_pdf(self):
        self.write()
        run("pdf", str(self.book))
        self.assertTrue((self.book / "build" / "tiny.pdf").read_bytes().startswith(b"%PDF"))

    def test_a_partial_layout_keeps_its_own_values_and_fills_the_rest(self):
        self.write(layout={"en": {"size": 30}})
        run("pdf", str(self.book))
        data = bookdata.with_defaults(bookdata.load_book(self.book))
        self.assertEqual(data["layout"]["en"]["size"], 30)
        self.assertEqual(data["layout"]["en"]["leading"], 24)
        self.assertIn("overlay", data["layout"])

    def test_defaults_are_never_written_back_by_text_positions(self):
        self.write()
        before = json.loads((self.book / "book-data.json").read_text(encoding="utf-8"))
        run("text-positions", str(self.book))
        after = json.loads((self.book / "book-data.json").read_text(encoding="utf-8"))
        self.assertEqual(before, after)

    def test_check_treats_a_book_with_no_form_and_no_meter_as_prose(self):
        self.write(background={})
        out = run("check", str(self.book))
        self.assertIn("prose", out)
        self.assertIn("0 page(s) to look at", out)

    def test_a_page_with_no_text_is_named(self):
        self.write(pages=[self.PAGES[0], {"n": 2, "zh": "母鸡坐着。"}])
        message = self.error_of("pdf", str(self.book))
        self.assertIn("page 2: needs text in en", message)

    def test_a_bad_layout_number_names_the_field(self):
        self.write(layout={"en": {"size": "big"}})
        self.assertIn("layout.en.size must be a number", self.error_of("pdf", str(self.book)))


class SharedFileTest(unittest.TestCase):
    def test_book_folder_wins_then_a_parent_shared_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            book = root / "projects" / "a"
            book.mkdir(parents=True)
            (book / "book-data.json").write_text('{"pages": []}', encoding="utf-8")
            self.assertIsNone(shared_file(book, "characters.json"))
            (root / "shared").mkdir()
            (root / "shared" / "characters.json").write_text(
                json.dumps({"characters": [{"id": "x"}]}), encoding="utf-8")
            self.assertEqual(shared_file(book, "characters.json"),
                             root / "shared" / "characters.json")
            self.assertEqual(load_book(book)[CHARACTERS_KEY]["characters"][0]["id"], "x")
            (book / "characters.json").write_text("{}", encoding="utf-8")
            self.assertEqual(shared_file(book, "characters.json"), book / "characters.json")


class CliTest(unittest.TestCase):
    def test_help_lists_every_command(self):
        text = run("--help")
        for name in cli.COMMANDS:
            self.assertIn(name, text)

    def test_unknown_command_exits(self):
        with self.assertRaises(SystemExit):
            run("nope")


class ReplicateFailureTest(unittest.TestCase):
    """Paid-for work is never lost or wrongly cached. No network is used."""

    def test_download_failure_names_the_url(self):
        import urllib.error
        from unittest import mock

        from picturebook import backends

        err = urllib.error.URLError("connection reset")
        with mock.patch("urllib.request.urlopen", side_effect=err), \
                mock.patch("time.sleep"):
            with self.assertRaises(backends.PredictionFailed) as caught:
                backends.download("https://replicate.delivery/x.png")
        self.assertIn("https://replicate.delivery/x.png", str(caught.exception))

    def test_a_reply_with_no_image_is_not_cached(self):
        from unittest import mock

        from picturebook import backends

        with tempfile.TemporaryDirectory() as tmp:
            book = Path(tmp) / "pip-forgets"
            shutil.copytree(EXAMPLE, book, ignore=shutil.ignore_patterns("images", "build"))

            def empty(self, job, out_dir):
                return backends.Result(job=job, note="no image returned (failed)")

            with mock.patch.object(backends.ReplicateBackend, "submit", empty):
                with self.assertRaises(SystemExit) as caught:
                    run("generate", str(book), "--backend", "replicate", "--style", "line",
                        "--pages", "1")
            self.assertEqual(caught.exception.code, 1)
            cache = book / "images" / ".generate-cache.json"
            entries = json.loads(cache.read_text()) if cache.exists() else {}
            self.assertEqual(entries, {})


class ArtWorkflowTest(unittest.TestCase):
    """generate, pick and import, one after another, with no network.

    A stand-in replaces the Replicate call and writes real PNG files where the
    real backend would. Everything else is the code a user runs.
    """

    def setUp(self):
        from unittest import mock

        from picturebook import backends

        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.book = self.tmp / "pip-forgets"
        shutil.copytree(EXAMPLE, self.book, ignore=shutil.ignore_patterns("images", "build"))
        self.calls = 0
        test = self

        def fake_submit(backend, job, out_dir):
            test.calls += 1
            path = backends.free_path(out_dir, Path(job.image).stem)
            Image.new("RGB", (8, 8), (test.calls * 10, 0, 0)).save(path)
            return backends.Result(job=job, files=[path], job_id=f"fake-{test.calls}",
                                   note="1 file(s)")

        patch = mock.patch.object(backends.ReplicateBackend, "submit", fake_submit)
        patch.start()
        self.addCleanup(patch.stop)
        self.old_cwd = os.getcwd()
        os.chdir(self.tmp)  # generate writes pick.html in the current folder
        self.addCleanup(os.chdir, self.old_cwd)
        self.addCleanup(shutil.rmtree, self.tmp)

    def generate(self) -> str:
        return run("generate", str(self.book), "--backend", "replicate", "--style", "line",
                   "--pages", "1,2", "--seeds", "1,2")

    def test_generate_caches_and_a_rerun_sends_nothing(self):
        out = self.generate()
        incoming = self.book / "images" / "_incoming"
        self.assertEqual(sorted(p.name for p in incoming.glob("page-0*.png")),
                         ["page-01.1.png", "page-01.2.png", "page-02.1.png", "page-02.2.png"])
        cache = json.loads((self.book / "images" / ".generate-cache.json").read_text())
        self.assertEqual(len(cache), 4)
        self.assertEqual(out.count("2 sent, 0 failed, 0 cached"), 2)
        again = self.generate()
        self.assertEqual(self.calls, 4, "the rerun called the backend again")
        self.assertEqual(again.count("0 sent, 0 failed, 2 cached"), 2)

    def test_pick_lists_the_candidates_generate_made(self):
        self.generate()
        run("pick", str(self.book))
        html = (self.tmp / "pick.html").read_text(encoding="utf-8")
        for name in ("page-01.1.png", "page-01.2.png", "page-02.1.png", "page-02.2.png"):
            self.assertIn(name, html)

    def test_import_files_a_pick_and_keeps_the_one_it_replaces(self):
        self.generate()
        run("import", str(self.book), "--map", "1=page-01.1.png")
        filed = self.book / "images" / "page-01.png"
        with Image.open(filed) as img:
            first = img.convert("RGB").getpixel((0, 0))
        run("import", str(self.book), "--map", "1=page-01.2.png")
        with Image.open(filed) as img:
            second = img.convert("RGB").getpixel((0, 0))
        self.assertNotEqual(first, second)
        kept = list((self.book / "images" / "_replaced").glob("page-01.*.png"))
        self.assertEqual(len(kept), 1)
        with Image.open(kept[0]) as img:
            self.assertEqual(img.convert("RGB").getpixel((0, 0)), first)
        run("pdf", str(self.book))  # the filed art builds

    def test_import_color_files_into_the_colour_folder(self):
        incoming = self.book / "images" / "color" / "_incoming"
        incoming.mkdir(parents=True)
        Image.new("RGB", (8, 8), (0, 0, 200)).save(incoming / "page-03.1.png")
        out = run("import", str(self.book), "--color")
        self.assertIn("nothing filed", out, "a plain run only proposes")
        run("import", str(self.book), "--color", "--map", "3=page-03.1.png")
        self.assertTrue((self.book / "images" / "color" / "page-03.png").exists())
        self.assertFalse((self.book / "images" / "page-03.png").exists())

    def test_plain_import_and_pdf_use_colour_art_once_it_exists(self):
        run("generate", str(self.book), "--backend", "replicate", "--pages", "1")
        self.assertTrue((self.book / "images" / "color" / "_incoming" / "page-01.1.png").exists(),
                        "generate makes colour art by default")
        run("import", str(self.book), "--map", "1=page-01.1.png")
        self.assertTrue((self.book / "images" / "color" / "page-01.png").exists())
        self.assertFalse((self.book / "images" / "page-01.png").exists())

        build = self.book / "build"
        self.assertIn("images/color/", run("pdf", str(self.book)))
        self.assertEqual([p.name for p in build.glob("*.pdf")], ["pip-forgets-color.pdf"])
        run("pdf", str(self.book), "--line")
        self.assertEqual(sorted(p.name for p in build.glob("*.pdf")),
                         ["pip-forgets-color.pdf", "pip-forgets.pdf"])

    def test_line_overrides_the_colour_default_for_import(self):
        (self.book / "images" / "color").mkdir(parents=True)
        incoming = self.book / "images" / "_incoming"
        incoming.mkdir()
        Image.new("RGB", (8, 8), (0, 200, 0)).save(incoming / "page-02.1.png")
        run("import", str(self.book), "--line", "--map", "2=page-02.1.png")
        self.assertTrue((self.book / "images" / "page-02.png").exists())
        self.assertFalse((self.book / "images" / "color" / "page-02.png").exists())

    def test_color_and_line_together_are_refused(self):
        for command in ("import", "pdf"):
            with self.subTest(command=command), self.assertRaises(SystemExit):
                run(command, str(self.book), "--color", "--line")


class ReaderEditionTest(unittest.TestCase):
    def test_each_edition_has_its_own_folder_and_no_stale_images(self):
        with tempfile.TemporaryDirectory() as tmp:
            book = Path(tmp) / "pip-forgets"
            shutil.copytree(EXAMPLE, book, ignore=shutil.ignore_patterns("images", "build"))
            run("placeholders", str(book))
            color = book / "images" / "color"
            color.mkdir()
            for png in (book / "images").glob("*.png"):
                shutil.copy2(png, color / png.name)
            run("reader", str(book))
            run("reader", str(book), "--color", "--web")
            line = {p.name for p in (book / "build" / "reader" / "images").iterdir()}
            web = {p.name for p in (book / "build" / "reader-color-web" / "images").iterdir()}
            self.assertIn("page-01.png", line)
            self.assertIn("page-01.jpg", web)
            self.assertFalse(any(n.endswith(".png") for n in web))
            # A page that loses its art also loses its stale copy.
            (book / "images" / "page-02.png").unlink()
            run("reader", str(book))
            self.assertNotIn("page-02.png",
                             {p.name for p in (book / "build" / "reader" / "images").iterdir()})


class PickPageTest(unittest.TestCase):
    def test_pick_html_goes_in_the_current_folder_with_relative_paths(self):
        import os

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            book = root / "My Books" / "Pip Forgets"
            shutil.copytree(EXAMPLE, book, ignore=shutil.ignore_patterns("images", "build"))
            incoming = book / "images" / "_incoming"
            incoming.mkdir(parents=True)
            (incoming / "page-01.1.png").write_bytes(b"x")
            old = os.getcwd()
            os.chdir(root)
            try:
                run("pick", "My Books/Pip Forgets")
            finally:
                os.chdir(old)
            html = (root / "pick.html").read_text(encoding="utf-8")
            self.assertIn('"book": "My Books/Pip Forgets"', html)
            self.assertIn("My Books/Pip Forgets/images/_incoming/page-01.1.png", html)
            # The import commands must run in a shell without the venv active.
            from picturebook.pick import command_path
            self.assertIn(f"const CMD = {json.dumps(command_path())};", html)
            # The commands cd to the root first, so they run from any folder.
            self.assertIn(f"const ROOT = {json.dumps(str(root))};", html)
            self.assertIn("`cd ${q(ROOT)}`", html)
            # Commands and the redo list copy separately.
            self.assertIn('id="copy-cmd"', html)
            self.assertIn('id="copy-redo"', html)

    def test_command_path_is_the_script_beside_the_interpreter(self):
        import sys
        from unittest import mock

        from picturebook.pick import command_path

        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp).resolve()
            (bin_dir / "python").write_text("")
            with mock.patch.object(sys, "executable", str(bin_dir / "python")):
                self.assertEqual(command_path(), "picturebook")
                (bin_dir / "picturebook").write_text("")
                self.assertEqual(command_path(), str(bin_dir / "picturebook"))


class PrintEditionsTest(unittest.TestCase):
    """`print` builds colour by default and does not need line art."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.book = self.tmp / "pip-forgets"
        shutil.copytree(EXAMPLE, self.book, ignore=shutil.ignore_patterns("images", "build"))
        self.out = self.tmp / "print"

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def names(self) -> list[str]:
        data = load_book(self.book)
        return [e["image"] for e in [data["cover"], *data["pages"]] if e.get("image")]

    def paint(self, color: bool) -> None:
        folder = self.book / "images" / ("color" if color else "")
        folder.mkdir(parents=True, exist_ok=True)
        for name in self.names():
            Image.new("RGB", (64, 64), "orange" if color else "white").save(folder / name)

    def built(self) -> set[str]:
        return {p.name.removeprefix("pip-forgets-") for p in (self.out / "pip-forgets").glob("*.pdf")}

    def test_colour_only_book_gets_colour_editions_by_default(self):
        self.paint(color=True)
        run("print", str(self.book), "--out", str(self.out))
        self.assertEqual(self.built(), {"color-booklet.pdf", "color-letter.pdf"})

    def test_activity_skips_line_art_editions_without_line_art(self):
        self.paint(color=True)
        printed = run("print", str(self.book), "--out", str(self.out), "--activity")
        self.assertEqual(self.built(), {"color-booklet.pdf", "color-letter.pdf",
                                        "draw-in-booklet.pdf", "draw-in-letter.pdf"})
        self.assertIn("line art is not finished", printed)

    def test_activity_with_line_art_builds_everything(self):
        self.paint(color=False)
        self.paint(color=True)
        run("print", str(self.book), "--out", str(self.out), "--activity")
        self.assertEqual(len(self.built()), 7)

    def test_no_colour_art_means_no_colour_editions(self):
        self.paint(color=False)
        printed = run("print", str(self.book), "--out", str(self.out))
        self.assertEqual(self.built(), set())
        self.assertIn("colour art is not finished", printed)

    def test_colour_older_than_line_art_is_stale(self):
        from picturebook.editions import color_is_current
        self.paint(color=True)
        self.assertTrue(color_is_current(self.book))
        self.paint(color=False)
        line = self.book / "images" / self.names()[0]
        stamp = line.stat().st_mtime + 10
        os.utime(line, (stamp, stamp))
        self.assertFalse(color_is_current(self.book))

    def test_cast_crop_falls_back_to_colour_art(self):
        from picturebook.pdf import cast_source
        self.paint(color=True)
        name = self.names()[0]
        self.assertEqual(cast_source(self.book, name), self.book / "images" / "color" / name)
        self.paint(color=False)
        self.assertEqual(cast_source(self.book, name), self.book / "images" / name)


class EditAndRefsTest(unittest.TestCase):
    """--style edit and --refs, with no network. A stand-in records what is sent."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.book = self.tmp / "pip-forgets"
        shutil.copytree(EXAMPLE, self.book, ignore=shutil.ignore_patterns("images", "build"))
        self.color = self.book / "images" / "color"
        self.color.mkdir(parents=True)
        for name in ("page-01.png", "page-02.png"):
            Image.new("RGB", (8, 8), (200, 0, 0)).save(self.color / name)
        self.old_cwd = os.getcwd()
        os.chdir(self.tmp)
        self.addCleanup(os.chdir, self.old_cwd)

    def fails_with(self, *argv: str) -> str:
        with self.assertRaises(SystemExit) as caught:
            run(*argv)
        self.assertIsInstance(caught.exception.code, str)
        return caught.exception.code

    def send(self, *argv: str) -> list[dict]:
        """Run generate against a fake Replicate and return each payload sent."""
        from unittest import mock

        from picturebook import backends

        sent = []

        def call(backend, url, key, payload=None):
            sent.append({"url": url, **payload["input"]})
            return {"id": "p1", "status": "succeeded", "output": ["https://x/out.png"]}

        png = io.BytesIO()
        Image.new("RGB", (8, 8)).save(png, "PNG")
        with mock.patch.object(backends.ReplicateBackend, "_call", call), \
                mock.patch.object(backends.ReplicateBackend, "_image_url",
                                  lambda self, path, key: f"https://files/{path.name}"), \
                mock.patch.object(backends, "credential", lambda name: "key"), \
                mock.patch.object(backends, "download", lambda url: png.getvalue()):
            run("generate", str(self.book), "--backend", "replicate", *argv)
        return sent

    def test_edit_sends_the_filed_colour_art_and_the_instruction(self):
        [payload] = self.send("--style", "edit", "--instruction", "Remove the hat",
                              "--pages", "1")
        self.assertIn("google/nano-banana-pro", payload["url"])
        self.assertEqual(payload["image_input"], ["https://files/page-01.png"])
        self.assertTrue(payload["prompt"].startswith("Remove the hat. Keep everything else"))
        self.assertEqual(payload["aspect_ratio"], "match_input_image")
        self.assertIs(payload["allow_fallback_model"], False)
        self.assertNotIn("seed", payload)
        self.assertTrue((self.color / "_incoming" / "page-01.1.png").exists())

    def test_edit_skips_a_page_with_no_colour_art(self):
        out = run("generate", str(self.book), "--style", "edit", "--instruction", "x",
                  "--pages", "1,3", "--dry-run")
        self.assertIn("skipping, no colour art filed: page-03.png", out)
        self.assertIn("edits: images/color/page-01.png", out)

    def test_refs_go_with_a_colour_prompt_and_into_the_cache(self):
        [payload] = self.send("--refs", "1,2", "--pages", "3")
        self.assertEqual(payload["image_input"],
                         ["https://files/page-01.png", "https://files/page-02.png"])
        self.assertTrue(payload["prompt"].startswith("Use the same people as in the reference"))
        cache = json.loads((self.color / ".generate-cache.json").read_text())
        [entry] = cache.values()
        self.assertEqual(entry["refs"], ["page-01.png", "page-02.png"])
        self.assertEqual(entry["model"], "nano-banana-pro")

    def test_new_reference_art_is_a_new_cache_key(self):
        self.send("--refs", "1", "--pages", "3")
        Image.new("RGB", (8, 8), (0, 200, 0)).save(self.color / "page-01.png")
        self.assertEqual(len(self.send("--refs", "1", "--pages", "3")), 1)
        self.assertEqual(self.send("--refs", "1", "--pages", "3"), [])

    def test_bad_combinations_are_clean_errors(self):
        b = str(self.book)
        self.assertIn("--instruction", self.fails_with("generate", b, "--style", "edit",
                                                       "--dry-run"))
        self.assertIn("--instruction", self.fails_with("generate", b, "--instruction", "x",
                                                       "--dry-run"))
        self.assertIn("--refs works with", self.fails_with(
            "generate", b, "--style", "line", "--refs", "1", "--dry-run"))
        self.assertIn("no colour art filed", self.fails_with(
            "generate", b, "--refs", "4", "--dry-run"))
        self.assertIn("takes one image", self.fails_with(
            "generate", b, "--backend", "replicate", "--model", "kontext-pro",
            "--style", "edit", "--instruction", "x", "--refs", "2", "--pages", "1"))
        self.assertIn("cannot take an image", self.fails_with(
            "generate", b, "--backend", "replicate", "--model", "flux-1.1-pro",
            "--refs", "1", "--pages", "3"))

    def test_no_token_is_a_clean_error_after_the_flag_checks(self):
        self.assertIn("no Replicate token", self.fails_with(
            "generate", str(self.book), "--backend", "replicate", "--pages", "3"))
