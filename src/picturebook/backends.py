"""Image generation backends for picturebook generate.

Each backend takes a Job and returns a Result. A Job carries the assembled
prompt, the page shape, and the filename the build already expects. A Result
carries whatever files the backend produced.

Two backends ship today:

    manual        Writes a paste-ready queue file. Calls nothing.
    replicate     Calls Replicate's official API.

To add a backend, subclass Backend, give it a `name`, and add it to BACKENDS.
"""

from __future__ import annotations

import base64
import http.client
import json
import os
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from . import __version__

USER_AGENT = f"picturebook/{__version__}"
# Download attempts for a finished image. The prediction is already paid for.
DOWNLOAD_TRIES = 3

# Where a backend looks for its key, in order: the environment, then the
# macOS Keychain.
CREDENTIALS = {
    "replicate": ("REPLICATE_API_TOKEN", "replicate-api"),
}


class PredictionFailed(Exception):
    """One prediction failed or timed out. The run can go on to the next page."""


# A dropped or reset connection. URLError, HTTPError, TimeoutError and
# ConnectionResetError are all OSError; IncompleteRead is an HTTPException.
NETWORK_ERRORS = (OSError, http.client.HTTPException)


def download(url: str) -> bytes:
    """Fetch a finished image, with retries.

    The prediction is paid for by now, so a failure must not be silent. If
    every try fails, the URL goes into the error: Replicate keeps the file for
    about an hour, so you can still download it by hand.
    """
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(DOWNLOAD_TRIES):
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                return response.read()
        except NETWORK_ERRORS as err:
            if attempt == DOWNLOAD_TRIES - 1:
                raise PredictionFailed(
                    f"the image was made but the download failed ({err}).\n"
                    f"       Download it by hand within an hour: {url}") from None
            time.sleep(2 * (attempt + 1))
    raise AssertionError("unreachable")


def free_path(out_dir: Path, stem: str) -> Path:
    """The next unused `stem.N.png`, so a new batch never overwrites an old one."""
    n = 1
    while (out_dir / f"{stem}.{n}.png").exists():
        n += 1
    return out_dir / f"{stem}.{n}.png"


@dataclass
class Job:
    """One image to generate."""

    page: str  # "cover", or a zero-padded page number such as "04"
    image: str  # the filename the build expects, such as page-04.png
    text: str  # the whole prompt, master style block already on the front
    aspect: str  # the page shape as a ratio, such as "2:3"
    negative: str = ""  # what to keep out of the picture; no current model takes one
    source: Path | None = None  # the image to work from, for --style paint or edit
    refs: list[Path] = field(default_factory=list)  # filed pages to copy the cast from


@dataclass
class Result:
    """What a backend produced for one job."""

    job: Job
    files: list[Path] = field(default_factory=list)
    job_id: str = ""
    note: str = ""


def data_uri(path: Path) -> str:
    """An image file as a data: URI, which Replicate takes in place of a URL."""
    kind = {".jpg": "jpeg", ".jpeg": "jpeg", ".webp": "webp"}.get(path.suffix.lower(), "png")
    return f"data:image/{kind};base64,{base64.b64encode(path.read_bytes()).decode('ascii')}"


def keychain(service: str) -> str:
    """Read a generic password out of the macOS Keychain, or return ""."""
    try:
        done = subprocess.run(
            ["security", "find-generic-password", "-s", service, "-w"],
            capture_output=True, text=True, check=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        return ""
    return done.stdout.strip()


def credential(backend: str) -> str:
    """Find a backend's key. The environment wins, then the Keychain."""
    env_name, service = CREDENTIALS.get(backend, ("", ""))
    if not env_name:
        return ""
    return os.environ.get(env_name, "") or keychain(service)


class Backend:
    """A place to send prompts."""

    name = ""

    def __init__(self, extra_flags: str = "", model: str = "",
                 variants: int = 1, seed: int | None = None) -> None:
        self.extra_flags = extra_flags
        self.model = model
        self.variants = max(1, variants)
        self.seed = seed

    def line(self, job: Job) -> str:
        """The prompt exactly as this backend would send it."""
        return f"{job.text} {self.extra_flags}".strip()

    def submit(self, job: Job, out_dir: Path) -> Result:
        raise NotImplementedError

    def finish(self, results: list[Result], jobs: list[Job], out_dir: Path) -> None:
        """Called once after every job. Most backends need nothing here.

        `results` is only what was sent this run. `jobs` is every page asked
        for, cached ones included, because a queue file you can paste from
        should list the whole book however much of it was already sent.
        """


class ManualBackend(Backend):
    """Write the prompts out for you to paste in by hand.

    This calls no service and costs nothing. A prompt you can read before you
    spend money is a good idea.
    """

    name = "manual"

    def submit(self, job: Job, out_dir: Path) -> Result:
        return Result(job=job, note="queued for paste")

    def finish(self, results: list[Result], jobs: list[Job], out_dir: Path) -> None:
        out = ["# Prompt queue", ""]
        out.append("Paste one block at a time. Download each result into this")
        out.append("folder, then run picturebook import to file them by page.")
        out.append("")
        for job in jobs:
            if job.page == "cover":
                label = "Cover"
            elif job.page.isdigit():
                label = f"Page {int(job.page)}"
            else:
                label = job.page
            out.append(f"## {label} — {job.image}, {job.aspect}")
            out.append("")
            out.append("```")
            out.append(self.line(job))
            out.append("```")
            out.append("")
        path = out_dir / "_queue.md"
        path.write_text("\n".join(out).rstrip() + "\n", encoding="utf-8")
        print(f"  wrote {path}")


class ReplicateBackend(Backend):
    """Generate through Replicate's official API.

    Replicate hosts many models behind one key. The key is scoped, the terms
    allow automation, and every prediction returns a seed you can pin to
    regenerate the same look later.

    Aspect ratio is passed straight through as the book's own ratio string,
    so "2:3" arrives as "2:3".
    """

    name = "replicate"

    API = "https://api.replicate.com/v1"
    # Replicate validates the input against each model's own schema and rejects
    # a field the model does not declare, so nothing optional is sent blind.
    #
    #   path        the owner/name slug
    #   max         how many images one prediction can return
    #   image_key   the field carrying input images (paint, edit, --refs)
    #   image_list  the field takes a list, so it can carry references too
    #   images_optional  the model also draws from the prompt alone
    #   fixed       fields always sent with these values
    #   supports    optional fields this model actually accepts
    #
    # These are the models the books have used. Add a new one only after a
    # run proves its fields.
    MODELS = {
        "flux-schnell": {"path": "black-forest-labs/flux-schnell", "max": 4,
                         "supports": {"output_format", "seed", "num_outputs"}},
        "flux-dev": {"path": "black-forest-labs/flux-dev", "max": 4,
                     "supports": {"output_format", "seed", "num_outputs"}},
        "flux-1.1-pro": {"path": "black-forest-labs/flux-1.1-pro", "max": 1,
                         "supports": {"output_format", "seed"}},
        # Image-to-image, for colouring a filed line drawing. These fields were
        # read from each model's schema on 4 October 2026.
        "kontext-pro": {"path": "black-forest-labs/flux-kontext-pro", "max": 1,
                        "image_key": "input_image",
                        "supports": {"output_format", "seed"}},
        "kontext-max": {"path": "black-forest-labs/flux-kontext-max", "max": 1,
                        "image_key": "input_image",
                        "supports": {"output_format", "seed"}},
        "kontext-dev": {"path": "black-forest-labs/flux-kontext-dev", "max": 1,
                        "image_key": "input_image",
                        "supports": {"output_format", "seed"}},
        # Takes a list of images, or none. Best at a one-detail edit and at
        # copying a cast from reference pages in a model test on 19 November
        # 2026. Fields read from its schema that day. It has no seed field, so
        # each --seeds value is simply another try. A fallback model would
        # quietly change the look, so it is turned off.
        "nano-banana-pro": {"path": "google/nano-banana-pro", "max": 1,
                            "image_key": "image_input", "image_list": True,
                            "images_optional": True,
                            "fixed": {"allow_fallback_model": False},
                            "supports": {"output_format"}},
    }
    DEFAULT_MODEL = "flux-schnell"

    # Under $5 of credit, Replicate allows 6 predictions a minute with a burst
    # of 1, and answers 429 to the rest. Waiting it out is cheaper than a
    # failed run.
    THROTTLE_RETRIES = 6
    THROTTLE_WAIT = 10
    # A status check (GET) is safe to repeat, so a dropped connection is
    # retried. Starting a prediction (POST) is not: it may already be paid for.
    NET_RETRIES = 4
    NET_WAIT = 2

    def _spec(self) -> dict:
        name = self.model or self.DEFAULT_MODEL
        if name not in self.MODELS:
            raise SystemExit(
                f"error: unknown model {name!r}. Known: {', '.join(sorted(self.MODELS))}\n"
                f"       Add it to ReplicateBackend.MODELS in backends.py."
            )
        return {"name": name, **self.MODELS[name]}

    def _call(self, url: str, key: str, payload: dict | None = None) -> dict:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        request = urllib.request.Request(
            url, data=data, method="POST" if data else "GET",
            # Without a User-Agent, model lookups came back 403, though
            # predictions worked. Sent always, to be safe.
            headers={"Authorization": f"Bearer {key}",
                     "Content-Type": "application/json",
                     "User-Agent": USER_AGENT},
        )
        throttled = dropped = 0
        while True:
            try:
                with urllib.request.urlopen(request, timeout=120) as response:
                    return json.loads(response.read().decode("utf-8"))
            except urllib.error.HTTPError as err:
                detail = err.read().decode("utf-8", "replace")[:500]
                if err.code == 429 and throttled < self.THROTTLE_RETRIES:
                    throttled += 1
                    try:
                        wait = float(json.loads(detail).get("retry_after", 0))
                    except (ValueError, AttributeError):
                        wait = 0
                    wait = max(wait, self.THROTTLE_WAIT)
                    print(f"  throttled, waiting {wait:.0f}s")
                    time.sleep(wait)
                    continue
                raise SystemExit(f"error: {url} returned {err.code}\n       {detail}") from None
            except NETWORK_ERRORS as err:
                reason = getattr(err, "reason", None) or err
                if data is not None:
                    # A reset mid-request fails this page; the next may work.
                    # A refused or blocked connection stops the run.
                    if isinstance(err, ConnectionResetError):
                        raise PredictionFailed(
                            f"connection reset while starting the image ({reason}).\n"
                            f"       It may still have been made; check replicate.com.") from None
                    raise SystemExit(f"error: cannot reach {url} ({reason})") from None
                if dropped >= self.NET_RETRIES:
                    raise PredictionFailed(
                        f"lost contact with Replicate ({reason}).\n"
                        f"       The image may still finish: {url}") from None
                dropped += 1
                wait = self.NET_WAIT * 2 ** (dropped - 1)
                print(f"  connection dropped ({reason}), retrying in {wait}s")
                time.sleep(wait)

    def submit(self, job: Job, out_dir: Path) -> Result:
        # A typo in --model or a bad flag combination should not ask for a token first.
        spec = self._spec()
        supports = spec.get("supports", set())
        image_key = spec.get("image_key")
        images = ([job.source] if job.source else []) + list(job.refs)
        if images and not image_key:
            raise SystemExit(f"error: model {spec['name']!r} cannot take an image. "
                             f"Try --model nano-banana-pro")
        if image_key and not images and not spec.get("images_optional"):
            raise SystemExit(f"error: model {spec['name']!r} needs an image: "
                             f"use --style paint or edit")
        if len(images) > 1 and not spec.get("image_list"):
            raise SystemExit(f"error: model {spec['name']!r} takes one image, so not "
                             f"--refs. Try --model nano-banana-pro")
        key = credential("replicate")
        if not key:
            raise SystemExit(
                "error: no Replicate token. Set REPLICATE_API_TOKEN, or add it to\n"
                "       the Keychain as the generic password 'replicate-api'.\n"
                "       Get one at replicate.com/account/api-tokens.\n"
                "       Run with --backend manual to write a paste queue instead."
            )
        payload = {"prompt": self.line(job), "aspect_ratio": job.aspect}
        payload.update(spec.get("fixed", {}))
        if images:
            urls = [self._image_url(path, key) for path in images]
            payload[image_key] = urls if spec.get("image_list") else urls[0]
        # Everything below is optional, so it goes only to a model that takes
        # it. Sending output_format to a model without that field is a 422.
        if "output_format" in supports:
            payload["output_format"] = "png"
        if "num_outputs" in supports:
            payload["num_outputs"] = min(self.variants, spec["max"])
        if "seed" in supports and self.seed is not None:
            payload["seed"] = self.seed

        started = self._call(f"{self.API}/models/{spec['path']}/predictions",
                             key, {"input": payload})
        prediction = self._wait(started, key)

        output = prediction.get("output") or []
        if isinstance(output, str):
            output = [output]
        if not output:
            return Result(job=job, job_id=prediction.get("id", ""),
                          note=f"no image returned ({prediction.get('status')})")

        stem = Path(job.image).stem
        files = []
        for url in output:
            path = free_path(out_dir, stem)
            path.write_bytes(download(url))
            files.append(path)
        return Result(job=job, files=files, job_id=prediction.get("id", ""),
                      note=f"{len(files)} file(s)")

    def _image_url(self, path: Path, key: str) -> str:
        """Upload an input image to Replicate's Files API and return its URL.

        A filed colour page is about 2 MB, too big to inline as a data: URI in
        the request. If the upload fails, the data: URI is tried anyway, which
        works for a small drawing.
        """
        boundary = uuid.uuid4().hex
        kind = "jpeg" if path.suffix.lower() in (".jpg", ".jpeg") else "png"
        body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"content\"; "
                f"filename=\"{path.name}\"\r\nContent-Type: image/{kind}\r\n\r\n"
                ).encode() + path.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
        request = urllib.request.Request(
            f"{self.API}/files", data=body, method="POST",
            headers={"Authorization": f"Bearer {key}", "User-Agent": USER_AGENT,
                     "Content-Type": f"multipart/form-data; boundary={boundary}"})
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                return json.loads(response.read().decode("utf-8"))["urls"]["get"]
        except (urllib.error.URLError, TimeoutError, KeyError, ValueError) as err:
            print(f"  upload of {path.name} failed ({err}); sending it inline")
            return data_uri(path)

    def _wait(self, prediction: dict, key: str, timeout: int = 600) -> dict:
        """Poll until the prediction settles. Replicate is asynchronous."""
        url = (prediction.get("urls") or {}).get("get", "")
        deadline = time.monotonic() + timeout
        while prediction.get("status") in ("starting", "processing"):
            if time.monotonic() > deadline:
                raise PredictionFailed(f"prediction {prediction.get('id')} timed out")
            time.sleep(2)
            if not url:
                raise SystemExit(f"error: no poll URL in the reply: {prediction}")
            prediction = self._call(url, key)
        if prediction.get("status") != "succeeded":
            raise PredictionFailed(
                f"prediction {prediction.get('id')} "
                f"{prediction.get('status')}: {prediction.get('error')}"
            )
        return prediction


BACKENDS = {
    ManualBackend.name: ManualBackend,
    ReplicateBackend.name: ReplicateBackend,
}
