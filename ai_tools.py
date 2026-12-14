"""AI 도구 모음 - 모두 numpy BGRA(uint8) 배열을 받아서 처리한다.

화질 개선 : Real-ESRGAN x4plus (onnxruntime, BSD-3) / 없으면 소형 초해상도 모델
배경 제거 : rembg (U2Net, models/u2net.onnx 사용)
텍스트 추출: Windows 내장 OCR (winrt)
얼굴 모자이크: OpenCV YuNet 얼굴 검출 
지우개    : OpenCV inpaint
"""
import asyncio
import os

import cv2
import numpy as np

MODEL_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "models")
os.environ.setdefault("U2NET_HOME", MODEL_DIR)  # (파일명: models/u2net.onnx)  # rembg 모델을 models/ 폴더에서 찾음

MAX_ENHANCE_PIXELS = 12_000_000  # 이보다 큰 사진은 2배 확대 대신 선명화만 수행 (소형 모델)
MAX_ENHANCE_PIXELS_ESR = 4_000_000  # Real-ESRGAN 은 느리고 메모리를 많이 써서 더 작게 제한


def _split(bgra):
    return np.ascontiguousarray(bgra[:, :, :3]), bgra[:, :, 3]


def _merge(bgr, alpha):
    return np.dstack([bgr, alpha])


def _sharpen(bgr, amount=0.5, sigma=1.2):
    blur = cv2.GaussianBlur(bgr, (0, 0), sigma)
    return cv2.addWeighted(bgr, 1 + amount, blur, -amount, 0)


# ---------------------------------------------------------------- 화질 개선
def _esrgan_x4(bgr, sess, progress=None, T=256, pad=16):
    """Real-ESRGAN x4plus 를 타일 단위로 돌려 4배 확대한다 (입력/출력 RGB 0~1)."""
    h, w = bgr.shape[:2]
    core = T - 2 * pad
    out = np.zeros((h * 4, w * 4, 3), np.uint8)
    rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
    coords = [(y, x) for y in range(0, h, core) for x in range(0, w, core)]
    for i, (y, x) in enumerate(coords):
        y0, x0 = max(0, y - pad), max(0, x - pad)
        y1, x1 = min(h, y + core + pad), min(w, x + core + pad)
        tile = np.ascontiguousarray(rgb[y0:y1, x0:x1]).astype(np.float32) / 255
        res = sess.run(None, {"input": tile.transpose(2, 0, 1)[None]})[0][0].transpose(1, 2, 0)
        ch, cw = min(core, h - y), min(core, w - x)
        oy, ox = (y - y0) * 4, (x - x0) * 4
        piece = np.clip(res[oy:oy + ch * 4, ox:ox + cw * 4] * 255 + 0.5, 0, 255).astype(np.uint8)
        out[y * 4:(y + ch) * 4, x * 4:(x + cw) * 4] = cv2.cvtColor(piece, cv2.COLOR_RGB2BGR)
        if progress:
            progress(int((i + 1) / len(coords) * 100))
    return out


def _small_sr(bgr, model, progress=None):
    """예전 소형 모델(3배, 224 고정 입력). Real-ESRGAN 파일이 없을 때만 쓴다."""
    import onnxruntime as ort
    so = ort.SessionOptions()
    so.log_severity_level = 3
    sess = ort.InferenceSession(model, so, providers=["CPUExecutionProvider"])
    h, w = bgr.shape[:2]

    def upsample(img):
        ycc = cv2.cvtColor(img, cv2.COLOR_BGR2YCrCb)
        y = sess.run(None, {"input": ycc[None, None, :, :, 0].astype(np.float32) / 255})[0][0, 0]
        cc = cv2.resize(ycc[:, :, 1:], (672, 672), interpolation=cv2.INTER_CUBIC)
        up = np.dstack([np.clip(y * 255, 0, 255).astype(np.uint8), cc])
        return cv2.cvtColor(up, cv2.COLOR_YCrCb2BGR)

    T, pad, S = 224, 8, 3
    core = T - 2 * pad
    big = np.zeros((h * S, w * S, 3), np.uint8)
    coords = [(y, x) for y in range(0, h, core) for x in range(0, w, core)]
    for i, (y, x) in enumerate(coords):
        ch, cw = min(core, h - y), min(core, w - x)
        win = bgr[max(0, y - pad):y + ch + pad, max(0, x - pad):x + cw + pad]
        ty0, tx0 = y - max(0, y - pad), x - max(0, x - pad)
        canvas = np.zeros((T, T, 3), np.uint8)
        canvas[:win.shape[0], :win.shape[1]] = win
        up = upsample(canvas)
        big[y * S:(y + ch) * S, x * S:(x + cw) * S] = up[ty0 * S:(ty0 + ch) * S, tx0 * S:(tx0 + cw) * S]
        if progress:
            progress(int((i + 1) / len(coords) * 100))
    return big, S


def enhance(bgra, progress=None):
    """2배 확대 + 화질 개선. Real-ESRGAN(models/real_esrgan_x4.onnx)을 쓰고, 없으면 소형 모델."""
    bgr, alpha = _split(bgra)
    h, w = bgr.shape[:2]
    esr = os.path.join(MODEL_DIR, "real_esrgan_x4.onnx")
    small = os.path.join(MODEL_DIR, "super-resolution-10.onnx")
    limit = MAX_ENHANCE_PIXELS_ESR if os.path.exists(esr) else MAX_ENHANCE_PIXELS

    if h * w > limit or not (os.path.exists(esr) or os.path.exists(small)):
        out = _sharpen(cv2.bilateralFilter(bgr, 5, 20, 5), 0.8)
        if progress:
            progress(100)
        return _merge(out, alpha)

    if os.path.exists(esr):
        import onnxruntime as ort
        so = ort.SessionOptions()
        so.log_severity_level = 3
        sess = ort.InferenceSession(esr, so, providers=["CPUExecutionProvider"])
        big, S = _esrgan_x4(bgr, sess, progress), 4
    else:
        big, S = _small_sr(bgr, small, progress)

    out = cv2.resize(big, (w * 2, h * 2), interpolation=cv2.INTER_AREA)  # S배 -> 2배
    if S == 3:
        out = _sharpen(out, 0.3)
    alpha2 = cv2.resize(alpha, (w * 2, h * 2), interpolation=cv2.INTER_CUBIC)
    return _merge(out, alpha2)


# ---------------------------------------------------------------- 배경 제거
_bg_session = None


def remove_background(bgra, progress=None):
    global _bg_session
    from PIL import Image
    from rembg import new_session, remove

    if _bg_session is None:
        _bg_session = new_session("u2net")  # 최초 1회 모델 다운로드(~170MB)
    bgr, alpha = _split(bgra)
    rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
    res = remove(Image.fromarray(rgb), session=_bg_session)
    rgba = np.array(res.convert("RGBA"))
    out = cv2.cvtColor(rgba, cv2.COLOR_RGBA2BGRA)
    out[:, :, 3] = cv2.min(out[:, :, 3], alpha)
    return out


# ---------------------------------------------------------------- 텍스트 추출
async def _ocr_async(png_bytes):
    from winrt.windows.globalization import Language
    from winrt.windows.graphics.imaging import BitmapDecoder
    from winrt.windows.media.ocr import OcrEngine
    from winrt.windows.storage.streams import DataWriter, InMemoryRandomAccessStream

    engines = []
    ko = Language("ko")
    if OcrEngine.is_language_supported(ko):
        engines.append(OcrEngine.try_create_from_language(ko))
    prof = OcrEngine.try_create_from_user_profile_languages()
    if prof is not None:
        engines.append(prof)
    for lang in OcrEngine.available_recognizer_languages:
        if lang.language_tag.lower().startswith("en"):
            engines.append(OcrEngine.try_create_from_language(lang))
            break
    engines = [e for e in engines if e is not None]
    if not engines:
        raise RuntimeError(
            "Windows OCR 언어팩이 없습니다.\n설정 > 시간 및 언어 > 언어 및 지역에서 '한국어'를 추가해 주세요."
        )

    stream = InMemoryRandomAccessStream()
    writer = DataWriter(stream)
    writer.write_bytes(png_bytes)
    await writer.store_async()
    writer.detach_stream()
    stream.seek(0)
    decoder = await BitmapDecoder.create_async(stream)
    bitmap = await decoder.get_software_bitmap_async()

    for eng in engines:
        result = await eng.recognize_async(bitmap)
        text = "\n".join(line.text for line in result.lines).strip()
        if text:
            return text
    return ""


def extract_text(bgra, progress=None):
    bgr, _ = _split(bgra)
    h, w = bgr.shape[:2]
    limit = 2600  # OcrEngine.MaxImageDimension
    if max(h, w) > limit:
        s = limit / max(h, w)
        bgr = cv2.resize(bgr, (int(w * s), int(h * s)), interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".png", bgr)
    return asyncio.run(_ocr_async(buf.tobytes()))


# ---------------------------------------------------------------- 얼굴 모자이크
def _detect_faces(bgr):
    h, w = bgr.shape[:2]
    scale = min(1.0, 1600 / max(h, w))
    small = cv2.resize(bgr, (int(w * scale), int(h * scale))) if scale < 1 else bgr
    sh, sw = small.shape[:2]
    boxes = []
    model = os.path.join(MODEL_DIR, "face_detection_yunet_2023mar.onnx")
    try:
        with open(model, "rb") as f:
            buf = np.frombuffer(f.read(), np.uint8)
        det = cv2.FaceDetectorYN.create("onnx", buf, np.empty(0, np.uint8), (sw, sh), 0.6, 0.3, 5000)
        _, faces = det.detect(small)
        if faces is not None:
            boxes = [f[:4] / scale for f in faces]
    except Exception:
        boxes = []
    return boxes


def mosaic_faces(bgra, progress=None):
    bgr, alpha = _split(bgra)
    h, w = bgr.shape[:2]
    boxes = _detect_faces(bgr)
    out = bgr.copy()
    for x, y, bw, bh in boxes:
        m = 0.15
        x0, y0 = int(max(0, x - bw * m)), int(max(0, y - bh * m))
        x1, y1 = int(min(w, x + bw * (1 + m))), int(min(h, y + bh * (1 + m)))
        if x1 - x0 < 4 or y1 - y0 < 4:
            continue
        roi = out[y0:y1, x0:x1]
        block = max(6, max(x1 - x0, y1 - y0) // 8)
        sm = cv2.resize(roi, (max(1, (x1 - x0) // block), max(1, (y1 - y0) // block)),
                        interpolation=cv2.INTER_LINEAR)
        out[y0:y1, x0:x1] = cv2.resize(sm, (x1 - x0, y1 - y0), interpolation=cv2.INTER_NEAREST)
    return _merge(out, alpha), len(boxes)


# ---------------------------------------------------------------- 지우개
def _patch_fill(bgr, mask):
    """주변에서 경계가 가장 잘 맞는 조각을 찾아 덮고 경계를 섞는다. 못 찾으면 None."""
    h, w = bgr.shape[:2]
    ys, xs = np.where(mask > 0)
    bx0, bx1, by0, by1 = xs.min(), xs.max() + 1, ys.min(), ys.max() + 1
    bw, bh = bx1 - bx0, by1 - by0
    ring = (cv2.dilate(mask, np.ones((13, 13), np.uint8)) > 0) & (mask == 0)
    ry, rx = np.where(ring)
    if len(rx) < 20:
        return None
    ref = bgr[ry, rx].astype(np.float32)
    rng = np.random.default_rng(0)
    step = max(2, int(max(bw, bh) / 40))
    best, best_off = None, None
    for dy in range(-by0, h - by1 + 1, step):
        for dx in range(-bx0, w - bx1 + 1, step):
            if abs(dx) < bw + 4 and abs(dy) < bh + 4:  # 지울 영역과 겹치는 위치는 제외
                continue
            yy, xx = ry + dy, rx + dx
            ok = (yy >= 0) & (yy < h) & (xx >= 0) & (xx < w)
            if ok.mean() < 0.999 or mask[yy[ok], xx[ok]].any():
                continue
            cost = float(np.mean((bgr[yy, xx].astype(np.float32) - ref) ** 2))
            if best is None or cost < best:
                best, best_off = cost, (dx, dy)
    if best_off is None:
        return None
    dx, dy = best_off
    src = np.zeros_like(bgr)
    src[by0:by1, bx0:bx1] = bgr[by0 + dy:by1 + dy, bx0 + dx:bx1 + dx]
    m = mask
    center = (int((bx0 + bx1) / 2), int((by0 + by1) / 2))
    try:
        return cv2.seamlessClone(src, bgr, m, center, cv2.NORMAL_CLONE)
    except cv2.error:
        out = bgr.copy()
        out[m > 0] = src[m > 0]
        return out


def inpaint(bgra, mask, progress=None):
    """mask: uint8 (0/255), 지울 영역. 주변 무늬를 복사해 채우고, 안 되면 TELEA로 메운다."""
    bgr, alpha = _split(bgra)
    h, w = bgr.shape[:2]
    mask = cv2.dilate((mask > 127).astype(np.uint8) * 255, np.ones((5, 5), np.uint8))
    ys, xs = np.where(mask > 0)
    if len(xs) == 0:
        return bgra
    margin = 40
    x0, x1 = max(0, xs.min() - margin), min(w, xs.max() + margin + 1)
    y0, y1 = max(0, ys.min() - margin), min(h, ys.max() + margin + 1)
    out = bgr.copy()
    crop, cm = np.ascontiguousarray(bgr[y0:y1, x0:x1]), np.ascontiguousarray(mask[y0:y1, x0:x1])
    big = max(xs.max() - xs.min(), ys.max() - ys.min()) > 24  # 작은 얼룩은 TELEA가 더 깔끔함
    fill = None
    if big and max(w, h) <= 4000:  # shortcut: 초대형 사진은 탐색이 느려 TELEA만 씀
        fill = _patch_fill(bgr, mask)
    if fill is not None:
        out = fill
    else:
        out[y0:y1, x0:x1] = cv2.inpaint(crop, cm, 5, cv2.INPAINT_TELEA)
    return _merge(out, alpha)




# ---------------------------------------------------------------- 자동 따오기
def _largest(fg):
    n, labels, stats, _ = cv2.connectedComponentsWithStats(fg)
    if n > 1:  # 가장 큰 덩어리만 남긴다
        keep = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
        fg = np.where(labels == keep, 255, 0).astype(np.uint8)
    return fg


def auto_cutout(bgra, rect, progress=None):
    """rect=(x, y, w, h) 안에서 물체 윤곽을 찾아 마스크(uint8 0/255, rect 크기)를 돌려준다. GrabCut 2단계."""
    x, y, w, h = [int(v) for v in rect]
    crop = np.ascontiguousarray(bgra[y:y + h, x:x + w, :3])

    def sized(side):
        sc = min(1.0, side / max(w, h))
        return sc, cv2.resize(crop, (max(8, int(w * sc)), max(8, int(h * sc))), interpolation=cv2.INTER_AREA)

    bgd, fgd = np.zeros((1, 65), np.float64), np.zeros((1, 65), np.float64)
    # 1단계: 작은 그림에서 네모 안의 물체를 대략 찾는다
    s1, small = sized(400)
    sh, sw = small.shape[:2]
    mask = np.zeros((sh, sw), np.uint8)
    inset = max(1, int(min(sw, sh) * 0.02))
    cv2.grabCut(small, mask, (inset, inset, max(2, sw - 2 * inset), max(2, sh - 2 * inset)), bgd, fgd, 5,
                cv2.GC_INIT_WITH_RECT)
    fg1 = np.where((mask == cv2.GC_FGD) | (mask == cv2.GC_PR_FGD), 255, 0).astype(np.uint8)
    fg1 = _largest(cv2.morphologyEx(fg1, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8)))
    if progress:
        progress(50)
    # 2단계: 큰 그림에서 윤곽 근처(띠)만 색으로 다시 판정해 가장자리를 정확하게 다듬는다
    s2, big = sized(1000)
    bh, bw = big.shape[:2]
    m1 = cv2.resize(fg1, (bw, bh), interpolation=cv2.INTER_NEAREST)
    band = max(4, int(0.025 * max(bw, bh)))  # 1단계 윤곽은 몇 % 어긋날 수 있어서 그만큼 넓게 다시 본다
    k = np.ones((2 * band + 1, 2 * band + 1), np.uint8)
    inner = cv2.erode(m1, k) > 0
    outer = cv2.dilate(m1, k) == 0
    ring = ~inner & ~outer
    rng = np.random.default_rng(0)

    def centers(pix, n=4):  # 확실한 영역의 대표 색 몇 개
        if len(pix) == 0:
            return None
        if len(pix) > 20000:
            pix = pix[rng.choice(len(pix), 20000, replace=False)]
        pix = pix.astype(np.float32)
        return cv2.kmeans(pix, min(n, len(pix)), None, (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_MAX_ITER, 10, 1.0),
                          2, cv2.KMEANS_PP_CENTERS)[2]

    cf, cb = centers(big[inner]), centers(big[outer])
    if cf is not None and cb is not None and ring.any() and inner.sum() > 50:
        px = big[ring].astype(np.float32)
        dist = lambda c: np.linalg.norm(px[:, None, :] - c[None], axis=2).min(1)
        fg2 = np.where(inner, 255, 0).astype(np.uint8)
        fg2[ring] = np.where(dist(cf) <= dist(cb), 255, 0)
        fg2 = cv2.medianBlur(fg2, 5)
    else:
        fg2 = m1
    fg2 = _largest(fg2)
    out = cv2.resize(fg2, (w, h), interpolation=cv2.INTER_LINEAR)
    out = cv2.GaussianBlur(out, (0, 0), 1.0)  # 가장자리를 살짝 부드럽게
    if progress:
        progress(100)
    return out
