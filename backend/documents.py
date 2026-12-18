import io
import json
import os
import re
import subprocess
import tempfile
from datetime import date
from pathlib import Path
import numpy as np
from PIL import Image, UnidentifiedImageError, ImageEnhance
from pypdf import PdfReader

ROOT = Path(__file__).resolve().parents[1]
MAX_BYTES = 10 * 1024 * 1024
Image.MAX_IMAGE_PIXELS = 20_000_000
FEATURE_NAMES = ["text_length", "line_count", "digit_fraction", "uppercase_fraction", "mean_word_length", "reference_present", "name_present", "course_present", "valid_date", "suspicious_terms"]

MONTH_MAP = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "september": 9, "oct": 10, "october": 10,
    "nov": 11, "november": 11, "dec": 12, "december": 12
}


def normalize_extracted_date(clean):
    if not clean:
        return None
    clean = " ".join(clean.strip().split())
    # ISO YYYY-MM-DD or YYYY/MM/DD
    match = re.match(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})$", clean)
    if match:
        try:
            return date(int(match.group(1)), int(match.group(2)), int(match.group(3))).isoformat()
        except ValueError:
            pass
    # DD Month YYYY or DD-MMM-YYYY
    m_written = re.match(r"^(\d{1,2})(?:st|nd|rd|th)?[-\s]+([A-Za-z]+)[,\s-]+(\d{4})$", clean)
    if m_written:
        mon = MONTH_MAP.get(m_written.group(2).lower())
        if mon:
            try:
                return date(int(m_written.group(3)), mon, int(m_written.group(1))).isoformat()
            except ValueError:
                pass
    # Month DD, YYYY
    m_written2 = re.match(r"^([A-Za-z]+)\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})$", clean)
    if m_written2:
        mon = MONTH_MAP.get(m_written2.group(1).lower())
        if mon:
            try:
                return date(int(m_written2.group(3)), mon, int(m_written2.group(2))).isoformat()
            except ValueError:
                pass
    # DD/MM/YYYY or MM/DD/YYYY
    m_slash = re.match(r"^(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})$", clean)
    if m_slash:
        p1, p2, yr = int(m_slash.group(1)), int(m_slash.group(2)), int(m_slash.group(3))
        try:
            return date(yr, p2, p1).isoformat()
        except ValueError:
            try:
                return date(yr, p1, p2).isoformat()
            except ValueError:
                pass
    return clean


def prepare_image_for_ocr(img: Image.Image) -> Image.Image:
    """Preprocess certificate image to maximize Tesseract OCR recognition accuracy."""
    try:
        w, h = img.size
        if max(w, h) < 1600 and w * h > 0:
            scale = min(2.5, 1800.0 / max(w, h))
            if scale > 1.05:
                new_w = int(w * scale)
                new_h = int(h * scale)
                img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
        gray = img.convert("L")
        enhancer = ImageEnhance.Contrast(gray)
        enhanced = enhancer.enhance(1.6)
        return enhanced
    except Exception:
        return img.convert("RGB")


def model_ready():
    """Check that the advisory artifact can actually load and predict."""
    try:
        import joblib
        model = joblib.load(ROOT / ".local/model.joblib")
        probabilities = model.predict_proba(np.zeros((1, len(FEATURE_NAMES))))
        return probabilities.shape == (1, 2) and bool(np.isfinite(probabilities).all())
    except Exception:
        return False


def _clean_ws(val):
    return " ".join((val or "").split())


def _append_unique(items, candidate, key_fn=None):
    clean = _clean_ws(candidate)
    if not clean:
        return
    norm = key_fn(clean) if key_fn else clean.lower()
    existing = {(key_fn(x) if key_fn else x.lower()) for x in items}
    if norm not in existing:
        items.append(clean[:150])


def extract_fields(text):
    lines = [_clean_ws(line) for line in (text or "").splitlines() if line.strip()]
    norm_text = "\n".join(lines)
    fields = {
        "reference": None,
        "name": None,
        "institution": None,
        "course": None,
        "issue_date": None,
        "identifier": None,
        "grade": None,
        "venue": None,
    }
    missing_fields = []
    ambiguous_fields = []

    # 1. Reference / Certificate ID
    ref_stopwords = {"for", "the", "and", "not", "was", "issued", "date", "name", "none", "null", "n/a", "cert", "certificate", "verify", "link", "code"}
    ref_patterns = [
        r"(?:(?:certificate[ \t]*(?:id|reference|ref|no\.?|number|code)|credential[ \t]*(?:id|ref|number|no\.?)|cert(?:ificate)?[ \t]*(?:id|ref|no\.?)|reference[ \t]*(?:id|no\.?|number)|ref[ \t]*(?:id|no\.?|number)|serial[ \t]*(?:no\.?|number|id)|document[ \t]*(?:id|no\.?)|qr(?:[ \t]*code)?[ \t]*(?:link|payload|id|ref)?)[ \t]*[:;#=-]?[ \t]*|(?:(?:verify|credential|cert|qr)/|\?ref=))([A-Za-z0-9][A-Za-z0-9_.-]{2,63})",
    ]
    ref_matches = []
    for pat in ref_patterns:
        for m in re.findall(pat, norm_text, flags=re.IGNORECASE):
            clean_m = m.strip().rstrip(".:;,#")
            if clean_m and clean_m.lower() not in ref_stopwords and re.search(r"[A-Za-z0-9]", clean_m):
                _append_unique(ref_matches, clean_m, lambda v: v.upper())

    if not ref_matches:
        for i, line in enumerate(lines[:-1]):
            if re.match(r"^(?:certificate[ \t]*(?:id|reference|ref|no\.?|number)|credential[ \t]*id|reference[ \t]*(?:id|no\.?)|serial[ \t]*(?:no\.?|number))[ \t]*[:;#=-]?$", line, re.I):
                nxt = lines[i + 1].strip().rstrip(".:;,#")
                if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{2,63}", nxt) and nxt.lower() not in ref_stopwords:
                    _append_unique(ref_matches, nxt, lambda v: v.upper())
                    break

    if not ref_matches:
        for m in re.findall(r"\b(AT-[A-Za-z0-9_-]{2,63})\b", norm_text):
            _append_unique(ref_matches, m.strip(), lambda v: v.upper())

    if not ref_matches:
        for m in re.findall(r"\b([A-Z]{2,10}-[A-Za-z0-9_.-]{2,63})\b", norm_text):
            clean_m = m.strip().rstrip(".:;,#")
            if re.search(r"\d", clean_m):
                _append_unique(ref_matches, clean_m, lambda v: v.upper())

    if len(ref_matches) == 1:
        fields["reference"] = ref_matches[0]
    elif len(ref_matches) > 1:
        fields["reference"] = ref_matches[0]
        ambiguous_fields.append("reference")
    else:
        fields["reference"] = None
        missing_fields.append("reference")

    # 2. Recipient Name
    name_patterns = [
        r"(?:this[ \t]+is[ \t]+to[ \t]+certify[ \t]+that|certifies[ \t]+that|certify[ \t]+that)[ \t]*[:;#=-]?[ \t]*([^\n\r]+)",
        r"(?:proudly[ \t]+presented[ \t]+to|awarded[ \t]+(?:to|tc|ta)|presented[ \t]+to|conferred[ \t]+(?:upon|on)|given[ \t]+to)[ \t]*[:;#=-]?[ \t]*([^\n\r]+)",
        r"(?:recipient(?:'s)?[ \t]*(?:name)?|student[ \t]*(?:name)?|name[ \t]+of[ \t]+(?:the[ \t]+)?(?:student|recipient|candidate)|candidate(?:'s)?[ \t]*(?:name)?|graduate(?:'s)?[ \t]*(?:name)?|name)[ \t]*[:;#=-][ \t]*([^\n\r]+)",
        r"(?:recipient|student)[ \t]+([A-Z][a-zA-Z]+[ \t]+[A-Z][a-zA-Z]+)",
    ]
    name_matches = []
    for pat in name_patterns:
        found = re.findall(pat, norm_text, flags=re.IGNORECASE)
        for m in found:
            clean_name = m.strip().strip(";:.,- ")
            clean_name = re.sub(r"^(?:mr\.?|ms\.?|mrs\.?|dr\.?|prof\.?)\s+", "", clean_name, flags=re.I)
            clean_name = re.split(r"\b(?:for|has|having|who|in|on)\b", clean_name, flags=re.I)[0].strip()
            if (
                clean_name
                and len(clean_name) >= 2
                and not clean_name.lower().startswith(("of ", "the certificate", "completion"))
                and not re.match(r"^(?:the|a|an)$", clean_name, re.I)
            ):
                _append_unique(name_matches, clean_name, lambda v: v.lower())

    if not name_matches:
        for i, line in enumerate(lines[:-1]):
            if re.match(r"^(?:this[ \t]+is[ \t]+to[ \t]+certify[ \t]+that|certifies[ \t]+that|proudly[ \t]+presented[ \t]+to|awarded[ \t]+(?:to|tc|ta)|presented[ \t]+to|conferred[ \t]+(?:upon|on)|given[ \t]+to|recipient(?:'s)?[ \t]*(?:name)?[ \t]*:?|student[ \t]*name[ \t]*:?|name[ \t]*:?)$", line, re.I):
                next_line = re.sub(r"^(?:mr\.?|ms\.?|mrs\.?|dr\.?|prof\.?)\s+", "", lines[i + 1].strip(), flags=re.I)
                next_line = re.split(r"\b(?:for|has|having|who)\b", next_line, flags=re.I)[0].strip().strip(";:.,- ")
                if next_line and len(next_line) >= 2 and not re.search(r"^(?:for|in|course|date|certificate|demonstration)", next_line, re.I):
                    _append_unique(name_matches, next_line, lambda v: v.lower())
                    break

    if len(name_matches) == 1:
        fields["name"] = name_matches[0]
    elif len(name_matches) > 1:
        fields["name"] = name_matches[0]
        ambiguous_fields.append("name")
    else:
        fields["name"] = None
        missing_fields.append("name")

    # 3. Institution / Issuer
    inst_patterns = [
        r"(?:institution|issuer|issuing[ \t]+authority|organization|academy|university|college)[ \t]*[:;#=-][ \t]*([^\n\r]+)",
        r"(?:issued[ \t]+by|awarded[ \t]+by|authorized[ \t]+by)[ \t]*[:;#=-]?[ \t]*([^\n\r]+)",
    ]
    inst_matches = []
    for pat in inst_patterns:
        found = re.findall(pat, norm_text, flags=re.IGNORECASE)
        for m in found:
            clean_inst = m.strip().strip(";:.,- ")
            if clean_inst and len(clean_inst) >= 3:
                _append_unique(inst_matches, clean_inst, lambda v: v.lower())

    if not inst_matches:
        for line in lines[:8]:
            if re.search(r"\b(?:university|institute|college|academy|school|polytechnic|board|nptel|council)\b", line, re.I):
                if not re.search(r"^(?:certificate|diploma|degree|recipient|awarded|course|date|demonstration|this is)\b", line, re.I):
                    _append_unique(inst_matches, line, lambda v: v.lower())
                    break

    if len(inst_matches) == 1:
        fields["institution"] = inst_matches[0]
    elif len(inst_matches) > 1:
        fields["institution"] = inst_matches[0]
        ambiguous_fields.append("institution")
    else:
        fields["institution"] = None

    # 4. Course / Qualification
    course_patterns = [
        r"(?:course|programme|program|qualification|degree|major|award[ \t]*title|specialization|discipline|field[ \t]+of[ \t]+study|subject|track)[ \t]*[:;#=-][ \t]*([^\n\r]+)",
        r"(?:course|programme|program)[ \t]+([A-Z][^\n\r]+)",
        r"(?:for[ \t]+successfully[ \t]+completing[ \t]+(?:the[ \t]+course[ \t]+(?:in|on)[ \t]+|the[ \t]+)?|has[ \t]+successfully[ \t]+completed[ \t]+(?:the[ \t]+course[ \t]+(?:in|on)[ \t]+|the[ \t]+)?|successfully[ \t]+completed[ \t]+(?:the[ \t]+)?)(?:course[ \t]+)?([^\n\r]+)",
        r"(?:certificate[ \t]+of[ \t]+(?:completion|achievement|excellence|participation|training|merit)[ \t]+in[ \t]+)([^\n\r]+)",
        r"(?:(?:degree[ \t]+of[ \t]+)?(?:bachelor|master|doctor)[ \t]+of[ \t]+[^\n\r]+)",
        r"(?:(?:postgraduate|graduate)[ \t]+)?(?:diploma|certificate)[ \t]+in[ \t]+([^\n\r]+)",
    ]
    course_matches = []
    for pat in course_patterns:
        found = re.findall(pat, norm_text, flags=re.IGNORECASE)
        for m in found:
            clean_course = m.strip().strip(";:.,- ")
            clean_course = re.sub(r"^(?:in|of|the)\s+", "", clean_course, flags=re.I)
            clean_course = re.split(r"\b(?:with|held|on|dated|at|grade|issued|awarded|score|marks)\b", clean_course, flags=re.I)[0].strip()
            if clean_course and len(clean_course) >= 3 and not re.match(r"^(?:required training|training programme)\.?$", clean_course, re.I):
                _append_unique(course_matches, clean_course, lambda v: v.lower())

    if not course_matches:
        for i, line in enumerate(lines[:-1]):
            if re.match(r"^(?:course|programme|program|qualification|degree|for successfully completing|has successfully completed)[ \t]*[:;#=-]?$", line, re.I):
                nxt = re.split(r"\b(?:with|held|on|dated|at|grade|issued|awarded)\b", lines[i + 1].strip(), flags=re.I)[0].strip().strip(";:.,- ")
                if nxt and len(nxt) >= 3:
                    _append_unique(course_matches, nxt, lambda v: v.lower())
                    break

    if len(course_matches) == 1:
        fields["course"] = course_matches[0]
    elif len(course_matches) > 1:
        fields["course"] = course_matches[0]
        ambiguous_fields.append("course")
    else:
        fields["course"] = None
        missing_fields.append("course")

    # 5. Issue Date (labeled patterns take precedence over unlabeled fallback dates)
    labeled_date_patterns = [
        r"(?:issue[ \t]*date|issued[ \t]*(?:on|date)?|date[ \t]*(?:of[ \t]*issue)?|dated|awarded[ \t]*on|date)[ \t]*[:;#=-]?[ \t]*(\d{4}[-/.]\d{1,2}[-/.]\d{1,2})",
        r"(?:issue[ \t]*date|issued[ \t]*(?:on|date)?|date[ \t]*(?:of[ \t]*issue)?|dated|awarded[ \t]*on|date)[ \t]*[:;#=-]?[ \t]*(\d{1,2}(?:st|nd|rd|th)?[-\s]+[A-Za-z]+[,\s-]+\d{4})",
        r"(?:issue[ \t]*date|issued[ \t]*(?:on|date)?|date[ \t]*(?:of[ \t]*issue)?|dated|awarded[ \t]*on|date)[ \t]*[:;#=-]?[ \t]*([A-Za-z]+\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{4})",
        r"(?:issue[ \t]*date|issued[ \t]*(?:on|date)?|date[ \t]*(?:of[ \t]*issue)?|dated|awarded[ \t]*on|date)[ \t]*[:;#=-]?[ \t]*(\d{1,2}[-/.]\d{1,2}[-/.]\d{4})",
    ]
    unlabeled_date_patterns = [
        r"\b(\d{4}-\d{2}-\d{2})\b",
        r"\b(\d{1,2}(?:st|nd|rd|th)?[-\s]+(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)[,\s-]+\d{4})\b",
        r"\b((?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{4})\b",
    ]
    date_matches = []
    for pat in labeled_date_patterns:
        for d in re.findall(pat, norm_text, flags=re.IGNORECASE):
            norm = normalize_extracted_date(d.strip())
            if norm and norm not in date_matches:
                date_matches.append(norm)
    if not date_matches:
        for pat in unlabeled_date_patterns:
            for d in re.findall(pat, norm_text, flags=re.IGNORECASE):
                norm = normalize_extracted_date(d.strip())
                if norm and norm not in date_matches:
                    date_matches.append(norm)

    if len(date_matches) == 1:
        fields["issue_date"] = date_matches[0]
    elif len(date_matches) > 1:
        fields["issue_date"] = date_matches[0]
        ambiguous_fields.append("issue_date")
    else:
        fields["issue_date"] = None
        missing_fields.append("issue_date")

    # 6. Venue / Location
    venue_patterns = [
        r"(?:venue|location|place|centre|center|campus|city|held[ \t]+at)[ \t]*[:;#=-][ \t]*([^\n\r]+)",
    ]
    for pat in venue_patterns:
        v_matches = re.findall(pat, norm_text, flags=re.IGNORECASE)
        if v_matches:
            fields["venue"] = _clean_ws(v_matches[0].strip(";:.,- "))[:150]
            break

    # 7. Grade / Classification
    grade_patterns = [
        r"(?:grade|result|classification|cgpa|gpa|marks|percentage|score|honours|honors)[ \t]*[:;#=-][ \t]*([^\n\r]+)",
        r"\b((?:Upper|Lower)?[ \t]*(?:First|Second|Third)[ \t]*Class[ \t]*Honours|First[ \t]*Class|Second[ \t]*Class|Summa[ \t]*Cum[ \t]*Laude|Magna[ \t]*Cum[ \t]*Laude|Cum[ \t]*Laude|Distinction|Merit|Pass)\b",
        r"(?:with[ \t]+(?:a[ \t]+)?(?:grade|score|cgpa|gpa)[ \t]+(?:of[ \t]+)?)([A-Za-z0-9.+/% -]{1,30})",
    ]
    for pat in grade_patterns:
        g_matches = re.findall(pat, norm_text, flags=re.IGNORECASE)
        if g_matches:
            fields["grade"] = _clean_ws(g_matches[0].strip(";:.,- "))[:150]
            break

    # 8. Identifier (Student ID / Registration NO)
    id_patterns = [
        r"(?:student[ \t]*id|student[ \t]*no\.?|registration[ \t]*no\.?|reg[ \t]*no\.?|roll[ \t]*no\.?)[ \t]*[:;#=-][ \t]*([A-Za-z0-9_-]{2,63})",
    ]
    for pat in id_patterns:
        id_matches = re.findall(pat, norm_text, flags=re.IGNORECASE)
        if id_matches:
            fields["identifier"] = _clean_ws(id_matches[0])[:150]
            break

    fields["date_valid"] = False
    if fields["issue_date"]:
        try:
            fields["date_valid"] = date.fromisoformat(fields["issue_date"]) <= date.today()
        except ValueError:
            if "issue_date" not in ambiguous_fields:
                ambiguous_fields.append("issue_date")

    fields["missing_fields"] = missing_fields
    fields["ambiguous_fields"] = ambiguous_fields
    return fields


def feature_vector(text):
    fields = extract_fields(text)
    n = max(len(text), 1)
    words = text.split()
    return [len(text), len(text.splitlines()), sum(c.isdigit() for c in text) / n,
            sum(c.isupper() for c in text) / n, sum(map(len, words)) / max(len(words), 1),
            int(bool(fields["reference"])), int(bool(fields["name"])), int(bool(fields["course"])),
            int(fields["date_valid"]), len(re.findall(r"\b(?:edited|unofficial|invalid|placeholder)\b", text, re.I))]


def validate_document(data: bytes):
    if not data or len(data) > MAX_BYTES:
        raise ValueError("Upload a nonempty PDF, PNG or JPEG up to 10 MB.")
    if data.startswith(b"%PDF-"):
        try:
            pdf = PdfReader(io.BytesIO(data), strict=False)
            if pdf.is_encrypted:
                raise ValueError("Encrypted PDFs are not supported.")
            if not 1 <= len(pdf.pages) <= 5:
                raise ValueError("Certificates may contain at most five pages.")
            root = pdf.trailer.get("/Root") if hasattr(pdf, "trailer") else None
            if root is not None:
                root_obj = root.get_object() if hasattr(root, "get_object") else root
                if isinstance(root_obj, dict) and ("/JavaScript" in root_obj or "/OpenAction" in root_obj):
                    raise ValueError("PDFs with automatic actions are not supported.")
            for page in pdf.pages:
                contents = page.get_contents()
                if contents is not None:
                    contents.get_data()
            return "pdf"
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError("The PDF could not be read.") from exc
    if data.startswith(b"\x89PNG\r\n\x1a\n") or data.startswith(b"\xff\xd8\xff"):
        try:
            with Image.open(io.BytesIO(data)) as img:
                if img.width * img.height > Image.MAX_IMAGE_PIXELS:
                    raise ValueError("Image exceeds the 20 megapixel limit.")
                img.verify()
            with Image.open(io.BytesIO(data)) as img:
                img.load()
            return "image"
        except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
            raise ValueError("The image could not be read.") from exc
    raise ValueError("Only genuine PDF, PNG and JPEG files are supported; renaming a file is insufficient.")


def get_node_binary():
    env_node = os.getenv("NODE_BINARY")
    if env_node and (Path(env_node).exists() or env_node == "node"):
        return env_node
    bundled = Path.home() / ".cache/codex-runtimes/codex-primary-runtime/dependencies/node/bin/node.exe"
    if bundled.exists():
        return str(bundled)
    return "node"


def _run_ocr_on_bytes(data, kind, warnings):
    """Render image(s) into an auto-cleaned temporary directory and run Tesseract OCR."""
    with tempfile.TemporaryDirectory(prefix="authentra-") as tmp:
        image_paths = []
        if kind == "pdf":
            import pypdfium2 as pdfium
            pdf = pdfium.PdfDocument(data)
            try:
                page_count = min(len(pdf), 5)
                for idx in range(page_count):
                    page = pdf[idx]
                    try:
                        width, height = page.get_size()
                        scale = min(2.0, (20_000_000 / max(width * height, 1)) ** 0.5)
                        bitmap = page.render(scale=scale)
                        try:
                            prep_img = prepare_image_for_ocr(bitmap.to_pil())
                            img_path = Path(tmp) / f"page_{idx + 1}.png"
                            prep_img.save(img_path)
                            image_paths.append(str(img_path))
                        finally:
                            bitmap.close()
                    finally:
                        page.close()
                if page_count > 1:
                    warnings.append("Scanned PDFs: OCR analyzed multiple pages; the integrity check covers the whole file.")
                else:
                    warnings.append("Scanned PDFs: OCR analyzes the page; the integrity check covers the whole file.")
            finally:
                pdf.close()
        else:
            with Image.open(io.BytesIO(data)) as img:
                prep_img = prepare_image_for_ocr(img)
                img_path = Path(tmp) / "page_1.png"
                prep_img.save(img_path)
                image_paths.append(str(img_path))
        if not image_paths:
            raise RuntimeError("No renderable pages for OCR")
        result = subprocess.run(
            [get_node_binary(), str(ROOT / "scripts/ocr.mjs"), *image_paths],
            capture_output=True, text=True, timeout=60, cwd=ROOT
        )
        if result.returncode:
            raise RuntimeError("OCR failed")
        json_candidates = [l for l in result.stdout.strip().splitlines() if l.strip().startswith("{")]
        output = json.loads(json_candidates[-1] if json_candidates else result.stdout.strip().splitlines()[-1])
        return output["text"][:30000], output["confidence"], "Tesseract OCR"


def analyze(data, kind):
    text, confidence, method = "", None, "unavailable"
    warnings = []
    if kind == "pdf":
        try:
            reader = PdfReader(io.BytesIO(data))
            text = "\n".join((page.extract_text() or "") for page in reader.pages)[:30000]
            uris = []
            for page in reader.pages:
                if page.annotations:
                    for annot in page.annotations:
                        obj = annot.get_object()
                        if obj and isinstance(obj, dict) and "/A" in obj and isinstance(obj["/A"], dict) and "/URI" in obj["/A"]:
                            uris.append(str(obj["/A"]["/URI"]))
            if uris:
                text += "\n" + "\n".join(uris)
            if len(text.strip()) >= 30:
                method = "PDF text extraction"
        except Exception:
            warnings.append("Embedded PDF text could not be extracted.")
    # Hybrid/scanned PDF fallback: if embedded text was absent or sparse with no extracted fields, run OCR.
    needs_ocr_fallback = (method == "unavailable")
    if method == "PDF text extraction" and len(text.strip()) < 80:
        prelim_fields = extract_fields(text)
        if not any(prelim_fields.get(k) for k in ("reference", "name", "course", "institution", "issue_date")):
            needs_ocr_fallback = True
    if needs_ocr_fallback:
        try:
            ocr_text, ocr_conf, ocr_method = _run_ocr_on_bytes(data, kind, warnings)
            if ocr_text.strip() or method == "unavailable":
                text = (text.strip() + "\n" + ocr_text).strip()[:30000] if (method == "PDF text extraction" and text.strip()) else ocr_text
                confidence = ocr_conf
                method = ocr_method
        except Exception:
            if method == "unavailable":
                warnings.append("OCR is unavailable. Enter the certificate ID from the issuer to continue trusted checks.")
    fields = extract_fields(text)
    ai = {"status": "unavailable", "label": "AI analysis unavailable", "score": None, "scope": "Experimental model trained on synthetic text anomalies; not a probability of forgery."}
    model_path = ROOT / ".local/model.joblib"
    if text.strip() and model_path.exists():
        try:
            import joblib
            model = joblib.load(model_path)
            score = float(model.predict_proba(np.array([feature_vector(text)]))[0][1])
            ai.update(status="warning" if score >= .5 else "clear", label="Potential anomaly detected" if score >= .5 else "No major anomaly detected", score=round(score, 3))
        except Exception:
            warnings.append("The advisory model could not run; trusted verification is unaffected.")
    if confidence is not None and confidence < 70:
        warnings.append("OCR confidence is low. Confirm the extracted certificate ID.")
    return {"fields": fields, "raw_text": text, "extraction_method": method, "ocr_confidence": confidence, "ai": ai, "warnings": warnings}
