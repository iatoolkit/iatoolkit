# Copyright (c) 2024 Fernando Libedinsky
# Product: IAToolkit
#
# IAToolkit is open source software.

import os
import pytest
from unittest.mock import patch, MagicMock
from types import SimpleNamespace

from iatoolkit.services.parsers.providers.basic_provider import BasicParsingProvider
from iatoolkit.services.i18n_service import I18nService
from iatoolkit.common.exceptions import IAToolkitException
from iatoolkit.services.excel_service import ExcelService
from iatoolkit.services.parsers.contracts import ParseRequest


class TestBasicParsingProvider:

    @pytest.fixture(autouse=True)
    def setup_method(self, monkeypatch):
        monkeypatch.setenv("MAX_DOC_PAGES", "10")

        self.mock_excel_service = MagicMock(spec=ExcelService)
        self.mock_i18n_service = MagicMock(spec=I18nService)
        self.mock_i18n_service.t.side_effect = lambda key, **kwargs: f"translated:{key}"

        self.provider = BasicParsingProvider(
            excel_service=self.mock_excel_service,
            i18n_service=self.mock_i18n_service,
        )

    @staticmethod
    def _pdf(*blocks) -> bytes:
        """A real PDF: (text, font size) blocks, one under the other."""
        import fitz
        doc = fitz.open()
        page = doc.new_page()
        y = 72
        for text, size in blocks:
            page.insert_textbox(fitz.Rect(72, y, 520, y + 200), text, fontsize=size)
            y += 40 + 14 * text.count("\n")
        data = doc.tobytes()
        doc.close()
        return data

    def test_pdf_reads_as_markdown_with_paragraphs(self):
        pdf = self._pdf(("Results", 20),
                        ("The cohort had 54 patients with preserved\nfunction and 64 with reduced function.", 10),
                        ("Survival did not differ between the groups.", 10))

        text = self.provider.read_pdf(pdf)

        assert "Results" in text and "54 patients" in text and "Survival did not differ" in text
        # Paragraphs separated by a blank line: the RAG splitter can cut there.
        assert "\n\n" in text

    def test_pdf_falls_back_to_plain_text(self):
        pdf = self._pdf(("Plain body text of the paper.", 10))
        with patch("iatoolkit.services.parsers.providers.basic_provider.pymupdf4llm.to_markdown",
                   side_effect=RuntimeError("layout failed")):
            assert self.provider.read_pdf(pdf).strip() == "Plain body text of the paper."
        with patch("iatoolkit.services.parsers.providers.basic_provider.pymupdf4llm.to_markdown",
                   return_value="  \n"):
            assert self.provider.read_pdf(pdf).strip() == "Plain body text of the paper."

    def test_file_txt_when_binary_content(self):
        result = self.provider.file_to_txt("test.txt", b"dummy_content")
        assert result == "dummy_content"

    def test_file_txt_when_binary_content_and_error_decoding(self):
        with pytest.raises(IAToolkitException) as excinfo:
            self.provider.file_to_txt("test.txt", b'\xff\xfe\xff')
        assert "FILE_FORMAT_ERROR" == excinfo.value.error_type.name

    def test_read_docx_keeps_tables_in_document_order(self):
        import io
        from docx import Document

        doc = Document()
        doc.add_heading("Elección del transportista", level=2)
        doc.add_paragraph("El transportista se elige por el peso:")
        table = doc.add_table(rows=3, cols=2)
        for row, values in zip(table.rows, [("Peso", "Transportista"),
                                            ("Menos de 20 kg", "Global Parcel"),
                                            ("Más de 500 kg", "Continental | Freight")]):
            for cell, value in zip(row.cells, values):
                cell.text = value
        doc.add_paragraph("Si el cliente pide otro, se respeta.")
        buffer = io.BytesIO()
        doc.save(buffer)

        text = self.provider.file_to_txt("manual.docx", buffer.getvalue())

        assert "| Peso | Transportista |\n| --- | --- |\n| Menos de 20 kg | Global Parcel |" in text
        assert "| Más de 500 kg | Continental \\| Freight |" in text
        assert text.index("se elige por el peso") < text.index("| Peso |") < text.index("otro, se respeta")

    def test_file_excel_when_excel_content(self):
        self.mock_excel_service.read_excel.return_value = 'json_content'
        result = self.provider.file_to_txt("test.xlsx", "dummy_content")
        assert result == 'json_content'

    @patch("iatoolkit.services.parsers.providers.basic_provider.BasicParsingProvider.is_scanned_pdf")
    @patch("iatoolkit.services.parsers.providers.basic_provider.BasicParsingProvider.read_scanned_pdf", return_value="Scanned text")
    @patch("iatoolkit.services.parsers.providers.basic_provider.BasicParsingProvider.read_pdf", return_value="PDF text")
    def test_extension_file_detection(self, mock_read_pdf, mock_read_scanned_pdf, mock_is_scanned_pdf):
        mock_is_scanned_pdf.return_value = True
        result = self.provider.file_to_txt("test.pdf", "dummy_content", allow_ocr=True)
        assert result == "Scanned text"

        mock_is_scanned_pdf.return_value = False
        result = self.provider.file_to_txt("test.pdf", "dummy_content")
        assert result == "PDF text"

    @patch("iatoolkit.services.parsers.providers.basic_provider.BasicParsingProvider.pdf_to_figure_entries", return_value=[])
    @patch("iatoolkit.services.parsers.providers.basic_provider.shutil.which", return_value="/usr/bin/tesseract")
    @patch("iatoolkit.services.parsers.providers.basic_provider.BasicParsingProvider.extract_text", return_value="ocr text")
    def test_parse_pdf_uses_ocr_for_non_prompt_requests_when_tesseract_is_available(self, mock_extract_text, _, __):
        with patch.dict("os.environ", {"TESSERACT_ENABLED": "true"}):
            result = self.provider.parse(ParseRequest(
                company_short_name="acme",
                filename="scan.pdf",
                content=b"pdf",
                metadata={"source": "task_parse_document"},
            ))

        assert result.metrics["used_ocr"] is True
        assert result.metrics["ocr_engine"] == "tesseract"
        mock_extract_text.assert_called_once_with("scan.pdf", b"pdf", allow_ocr=True, pdf_needs_ocr=None)

    @patch("iatoolkit.services.parsers.providers.basic_provider.BasicParsingProvider.pdf_to_figure_entries", return_value=[])
    @patch("iatoolkit.services.parsers.providers.basic_provider.shutil.which", return_value="/usr/bin/tesseract")
    @patch("iatoolkit.services.parsers.providers.basic_provider.BasicParsingProvider.extract_text", return_value="")
    def test_parse_pdf_skips_ocr_for_prompt_attachments(self, mock_extract_text, _, __):
        with patch.dict("os.environ", {"TESSERACT_ENABLED": "true"}):
            result = self.provider.parse(ParseRequest(
                company_short_name="acme",
                filename="scan.pdf",
                content=b"pdf",
                metadata={"source": "prompt_task_attachment"},
            ))

        assert result.metrics["used_ocr"] is False
        assert "ocr_engine" not in result.metrics
        mock_extract_text.assert_called_once_with("scan.pdf", b"pdf", allow_ocr=False, pdf_needs_ocr=None)

    @patch("iatoolkit.services.parsers.providers.basic_provider.BasicParsingProvider.pdf_to_figure_entries", return_value=[])
    @patch("iatoolkit.services.parsers.providers.basic_provider.shutil.which", return_value="/usr/bin/tesseract")
    @patch("iatoolkit.services.parsers.providers.basic_provider.BasicParsingProvider.extract_text", return_value="ocr text")
    def test_parse_pdf_reuses_precomputed_pdf_ocr_decision(self, mock_extract_text, __, _):
        with patch.dict("os.environ", {"TESSERACT_ENABLED": "true"}):
            result = self.provider.parse(ParseRequest(
                company_short_name="acme",
                filename="scan.pdf",
                content=b"pdf",
                provider_config={"allow_ocr": True, "pdf_needs_ocr": True},
            ))

        assert result.metrics["used_ocr"] is True
        assert result.metrics["ocr_engine"] == "tesseract"
        mock_extract_text.assert_called_once_with("scan.pdf", b"pdf", allow_ocr=True, pdf_needs_ocr=True)

    @patch("iatoolkit.services.parsers.providers.basic_provider.shutil.which", return_value=None)
    def test_parse_pdf_fails_explicitly_when_ocr_is_required_and_tesseract_is_unavailable(self, _):
        with pytest.raises(IAToolkitException) as excinfo:
            self.provider.parse(ParseRequest(
                company_short_name="acme",
                filename="scan.pdf",
                content=b"pdf",
                provider_config={"pdf_needs_ocr": True},
            ))

        assert excinfo.value.error_type == IAToolkitException.ErrorType.CONFIG_ERROR
        assert "requires OCR but Tesseract is unavailable" in str(excinfo.value)

    @patch("iatoolkit.services.parsers.providers.basic_provider.importlib.import_module",
           side_effect=ModuleNotFoundError("No module named 'pytesseract'"))
    def test_get_tesseract_status_reports_missing_python_package_when_enabled(self, _):
        with patch.dict(os.environ, {"TESSERACT_ENABLED": "true"}):
            can_use_tesseract, reason = self.provider._get_tesseract_status()

        assert can_use_tesseract is False
        assert reason == "python_package_missing"

    @patch("iatoolkit.services.parsers.providers.basic_provider.importlib.import_module",
           side_effect=ModuleNotFoundError("No module named 'pytesseract'"))
    def test_image_to_text_raises_config_error_when_python_package_is_missing(self, _):
        image = SimpleNamespace(n=3, width=1, height=1, samples=b"\x00\x00\x00")

        with pytest.raises(IAToolkitException) as excinfo:
            self.provider.image_to_text(image)

        assert excinfo.value.error_type == IAToolkitException.ErrorType.CONFIG_ERROR
        assert "python_package_missing" in str(excinfo.value)

    def test_parse_builds_text_result(self):
        with patch.object(self.provider, "extract_text", return_value="hello world"):
            result = self.provider.parse(ParseRequest(
                company_short_name="acme",
                filename="a.txt",
                content=b"abc",
            ))

        assert result.provider == "basic"
        assert len(result.texts) == 1
        assert result.texts[0].text == "hello world"
        assert len(result.images) == 0

    @patch("iatoolkit.services.parsers.providers.basic_provider.BasicParsingProvider.pdf_to_figure_entries", return_value=[])
    def test_parse_pdf_without_images(self, _):
        with patch.object(self.provider, "extract_text", return_value="pdf text"):
            result = self.provider.parse(ParseRequest(
                company_short_name="acme",
                filename="a.pdf",
                content=b"pdf",
            ))

        assert len(result.texts) == 1
        assert len(result.images) == 0

    @patch("iatoolkit.services.parsers.providers.basic_provider.normalize_image")
    @patch("iatoolkit.services.parsers.providers.basic_provider.BasicParsingProvider.pdf_to_figure_entries")
    def test_parse_pdf_returns_figure_metadata(self, mock_pdf_to_figure_entries, mock_normalize_image):
        mock_pdf_to_figure_entries.return_value = [
            {"page": 2, "pixmap": MagicMock()},
        ]
        mock_normalize_image.return_value = (
            b"pngbytes",
            "a_pdf_img_1.png",
            "image/png",
            "rgb",
            120,
            80,
        )

        with patch.object(self.provider, "extract_text", return_value="pdf text"):
            result = self.provider.parse(ParseRequest(
                company_short_name="acme",
                filename="a.pdf",
                content=b"pdf",
            ))

        assert len(result.images) == 1
        assert result.images[0].meta["page"] == 2
        assert result.images[0].meta["image_index"] == 1
