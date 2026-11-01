"""T4: hostile PDFs against the real extractor (verified sound; kept as a regression test, review E7).

Each file stays under the 3 MB upload limit and is parsed in its own process. The extractor must
answer (a result or a clean ExtractionError) within the time limit, never hang or crash."""

import multiprocessing
import unittest
import zlib

from tests.security.support import BACKEND_ROOT

TIME_LIMIT_SECONDS = 60


def _pdf(objects: list[bytes]) -> bytes:
    out, offsets = b"%PDF-1.7\n", []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    return out + b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)


def _one_page(content: bytes, extra: bytes = b"") -> bytes:
    return _pdf([
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R " + extra + b">>",
        content,
    ])


def hostile_pdfs() -> dict[str, bytes]:
    bomb = zlib.compress(b"BT /F1 12 Tf (A) Tj ET\n" * 12_000_000, 9)  # about 276 MB once inflated
    real = (BACKEND_ROOT / "data" / "demo_documents" / "01_authorization_letter.pdf").read_bytes()
    return {
        "garbage after the PDF header": b"%PDF-1.7\n" + bytes(range(256)) * 4000,
        "a truncated real PDF": real[:3000],
        "a deflate bomb": _one_page(b"<< /Length %d /Filter /FlateDecode >>\nstream\n" % len(bomb) + bomb + b"\nendstream"),
        "100,000 nested arrays": _one_page(b"<< /Length 5 >>\nstream\nBT ET\nendstream",
                                           b"/X " + b"[" * 100_000 + b"]" * 100_000 + b" "),
        "a page tree that points at itself": _pdf([b"<< /Type /Catalog /Pages 2 0 R >>",
                                                   b"<< /Type /Pages /Kids [2 0 R] /Count 1 >>"]),
        "a claim of 1,000,000 pages": _pdf([b"<< /Type /Catalog /Pages 2 0 R >>",
                                            b"<< /Type /Pages /Kids [3 0 R] /Count 1000000 >>",
                                            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>"]),
    }


def _extract(data: bytes, results) -> None:
    from evidence_rag.extract import ExtractionError, extract_pdf

    try:
        extract_pdf(data, max_pages=30, max_chars=200_000)
        results.put("answered")
    except ExtractionError:
        results.put("answered")
    except Exception as error:  # noqa: BLE001 - the test reports any other failure by name
        results.put(f"{type(error).__name__}: {str(error)[:120]}")


class HostilePdfTests(unittest.TestCase):
    def test_each_hostile_pdf_gets_an_answer_in_time(self):
        context = multiprocessing.get_context("spawn")
        for name, data in hostile_pdfs().items():
            with self.subTest(name):
                self.assertLess(len(data), 3 * 1024 * 1024)
                results = context.Queue()
                worker = context.Process(target=_extract, args=(data, results))
                worker.start()
                worker.join(TIME_LIMIT_SECONDS)
                if worker.is_alive():
                    worker.kill()
                    self.fail(f"still parsing after {TIME_LIMIT_SECONDS} s")
                self.assertEqual(worker.exitcode, 0, "the parser process crashed")
                self.assertEqual(results.get(timeout=5), "answered")


class IsolatedExtractionTests(unittest.TestCase):
    """E7: the API parses uploads in a child process with its own limits."""

    def test_isolation_reads_a_real_pdf_like_in_process_parsing(self):
        from evidence_rag.extract import extract_pdf
        from evidence_rag.isolation import extract_pdf_isolated

        data = (BACKEND_ROOT / "data" / "demo_documents" / "01_authorization_letter.pdf").read_bytes()
        self.assertEqual(extract_pdf_isolated(data, max_pages=30, max_chars=200_000).pages,
                         extract_pdf(data, max_pages=30, max_chars=200_000).pages)

    def test_a_parse_over_the_time_limit_is_killed_and_refused(self):
        from unittest import mock

        from evidence_rag.extract import ExtractionError
        from evidence_rag.isolation import extract_pdf_isolated

        data = (BACKEND_ROOT / "data" / "demo_documents" / "01_authorization_letter.pdf").read_bytes()
        with mock.patch.dict("os.environ", {"CLAIMGUARD_PDF_SECONDS": "0.001"}):
            with self.assertRaises(ExtractionError) as refused:
                extract_pdf_isolated(data, max_pages=30, max_chars=200_000)
        self.assertEqual(refused.exception.code, "extraction_timeout")
