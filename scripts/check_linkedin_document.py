#!/usr/bin/env python3
"""Find out how LinkedIn treats a document upload before LINKEDIN_FORMAT=carousel goes live.

    python scripts/check_linkedin_document.py           # upload a 2-page test PDF, poll its status
    python scripts/check_linkedin_document.py --post    # ...and then publish it as a real post

The question this settles: may a member `w_member_social` token read
GET /rest/documents/{urn}? The Documents API docs list the permission for
uploads but not for reads, and the same token is refused a GET on /rest/images.
LinkedInPublisher copes either way - it polls if it can, and otherwise waits a
fixed head start and retries the post - but knowing which branch the live API
takes, and how long processing really takes, is worth one run.

Without --post nothing is published: the uploaded document is just an orphan
asset on your account, never shown to anyone. With --post a PUBLIC post goes
on your profile; delete it in the app, or with LinkedInPublisher().retract(id).

It calls the publisher's own upload/status/post helpers, so a pass here is a
pass for the code that runs each morning. The token is never printed.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from newsletter.publish.linkedin import (  # noqa: E402
    DOCUMENT_BUDGET_S,
    DOCUMENT_POLL_S,
    LinkedInError,
    LinkedInPublisher,
    escape_little,
)


def tiny_pdf(pages: int = 2) -> bytes:
    """A minimal valid PDF, one 1080x1350 page (the deck's size) per page.

    Written by hand so the probe needs no PDF library; the xref offsets are
    computed, not typed, so the file stays valid if the content changes.
    """
    font_id = 3 + 2 * pages
    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        (
            "<< /Type /Pages /Count %d /Kids [%s] >>"
            % (pages, " ".join(f"{3 + 2 * i} 0 R" for i in range(pages)))
        ).encode(),
    ]
    for i in range(pages):
        stream = f"BT /F1 96 Tf 120 700 Td (Probe page {i + 1}) Tj ET".encode()
        objects.append(
            (
                f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 1080 1350] "
                f"/Resources << /Font << /F1 {font_id} 0 R >> >> /Contents {4 + 2 * i} 0 R >>"
            ).encode()
        )
        objects.append(b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream))
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")

    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    xref_at = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    for offset in offsets:
        out += b"%010d 00000 n \n" % offset
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%EOF\n" % (
        len(objects) + 1,
        xref_at,
    )
    return bytes(out)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--post", action="store_true",
                        help="after probing, publish the test document as a PUBLIC post")
    parser.add_argument("--budget", type=float, default=DOCUMENT_BUDGET_S,
                        help=f"seconds to keep polling (default {DOCUMENT_BUDGET_S:.0f})")
    args = parser.parse_args()

    try:
        publisher = LinkedInPublisher()
        print(publisher.preflight())
    except RuntimeError as exc:  # LinkedInError is one
        print(f"FAIL: {exc}")
        return 1

    pdf = tiny_pdf()
    print(f"built a {len(pdf)}-byte, 2-page test PDF in memory")

    with httpx.Client(timeout=120.0, follow_redirects=True) as client:
        try:
            urn = publisher._upload_document(client, pdf)
        except LinkedInError as exc:
            print(f"FAIL: upload - {exc}")
            return 1
        print(f"1. initializeUpload + PUT ok -> {urn}")

        print(f"2. polling GET /rest/documents/{{urn}} for up to {args.budget:.0f}s")
        started = time.monotonic()
        codes: set[int] = set()
        status = ""
        while time.monotonic() - started < args.budget:
            code, status = publisher._document_status(client, urn)
            codes.add(code)
            print(f"   t={time.monotonic() - started:5.1f}s  HTTP {code}  status={status or '-'}")
            if code >= 400 or status in ("AVAILABLE", "PROCESSING_FAILED"):
                break
            time.sleep(DOCUMENT_POLL_S)

        print()
        if any(c in (401, 403) for c in codes):
            print("RESULT: GET is FORBIDDEN to this token. The publisher will take its blind")
            print("        path: a fixed head start, then retry the post until it is accepted.")
        elif status == "AVAILABLE":
            print(f"RESULT: GET is ALLOWED; processing finished in "
                  f"{time.monotonic() - started:.1f}s. The publisher will poll, then post once.")
        elif status == "PROCESSING_FAILED":
            print("RESULT: GET is allowed, but LinkedIn FAILED to process the test PDF.")
        elif codes and max(codes) >= 400:
            print(f"RESULT: GET returned HTTP {sorted(codes)} - neither allowed nor a clear "
                  f"refusal. The publisher treats this like a refusal (blind path).")
        else:
            print(f"RESULT: GET is allowed but the document was still {status or 'unknown'} "
                  f"after {args.budget:.0f}s.")

        if not args.post:
            print("\nNo post created (pass --post to publish this test document).")
            return 0

        commentary = escape_little(
            "Test document post from scripts/check_linkedin_document.py - safe to delete."
        )
        body = publisher._post_body(commentary, {"title": "Document probe", "id": urn})
        try:
            response = publisher._create_post(
                client, body, retry_until=time.monotonic() + DOCUMENT_BUDGET_S
            )
        except LinkedInError as exc:
            print(f"FAIL: post - {exc}")
            return 1
        post_id = response.headers.get("x-restli-id", "")
        print(f"\n3. PUBLISHED a PUBLIC document post: {post_id or '(no x-restli-id returned)'}")
        if post_id:
            print(f"   https://www.linkedin.com/feed/update/{post_id}/")
            print("   check it renders as a swipeable deck, then delete it in the app.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
