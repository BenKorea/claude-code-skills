#!/usr/bin/env python3
"""refine — 2nd-brain-parser 의 post 단계(결정형 helper; 판단은 SKILL.md 의 LLM).

extract(2nd-brain-parser 컨테이너 + parser-drain)가 만든 `_parse/{docling,mineru,diff}.json`
을 읽어 **단일 권위 풀텍스트 `refined.md`** 를 만든다. match/single 은 결정형 승격(LLM 0),
diverge 만 LLM 이 두 markdown 을 비전검증·보정해 write 한다.
이미지는 docling 대신 `ocr.json` 하나만 나오며(스키마 동일), 이것도 1차 소스로 인정한다 —
mineru 짝이 없어 verdict='single' → promote 경로(2026-08-05 추가, `_primary()` 주석 참조).

서브커맨드 (모두 stdout JSON):
  scan [--root D]      D(기본 00_inbox) 아래 refined.md 없는 `*_parse/` 나열 + verdict·needs_llm.
  read  <parse_dir>    verdict·metrics·details·docling.md·mineru.md (LLM 보정 재료).
  promote <parse_dir>  match/single → docling markdown 그대로 refined.md (결정형, LLM 0).
  write <parse_dir> ... diverge → LLM 보정본(--body-file) + frontmatter → refined.md.

핸드오프: refined.md 존재 = refine 완료(멱등 마커). 그 뒤 brainify 가 refined.md 만 소비.
refined.md frontmatter 규약은 구 brainify-inbox §3 에서 계승(source_pdf·base_engine·corrections·generated·host).

환경변수:
  REFINE_VAULT   정본 vault (기본 ~/projects/2nd-brain-vault)
"""
from __future__ import annotations
import argparse
import datetime
import json
import os
import pathlib
import re
import socket
import sys

VAULT = pathlib.Path(os.path.expanduser(os.environ.get("REFINE_VAULT", "~/projects/2nd-brain-vault")))
INBOX = VAULT / "sources" / "00_inbox"

_PLACEHOLDER_RE = re.compile(r"<!--\s*image\s*-->", re.IGNORECASE)
_MIN_CONTENT_CHARS = 20  # promote 의 기존 임계치를 계승 — 플레이스홀더 제거 후 기준으로 통일


def _content_chars(md: str) -> int:
    """`<!-- image -->` 같은 플레이스홀더를 제거한 실제 본문 길이.

    태그가 여러 번(카드뉴스형 PDF 등) 반복되면 단순 len(md.strip()) 은 임계치를
    쉽게 넘어버려 '이미지 태그만 있고 실텍스트는 0' 인 stub 을 못 잡는다 — 2026-09-21
    KSRP 뉴스레터 건(9개 반복, refine_confidence:ok 오판)으로 실측.
    """
    return len(_PLACEHOLDER_RE.sub("", md).strip())


def _effective_confidence(md: str, requested: str, force_low: bool = False) -> str:
    """호출자(LLM 포함)가 넘긴 confidence 를 무조건 신뢰하지 않는다.

    diverge 경로(cmd_write)는 비전검증이 실패해도 LLM 이 'ok' 라고 우기면 그대로
    기록됐다 — 이 게이트가 본문 실질 길이로 그 주장을 재검증해 강제로 low 로 낮춘다.
    """
    if force_low or _content_chars(md) < _MIN_CONTENT_CHARS:
        return "low"
    return requested


_HANGUL_RE = re.compile(r"[가-힣]")
# 한글 비율 게이트(2026-10-16). mineru 한글이 이만큼은 있어야 발동하고, docling 한글 × 비율 < mineru 한글이면 발동.
HANGUL_GATE_MIN = int(os.environ.get("REFINE_HANGUL_GATE_MIN", "50"))
HANGUL_GATE_RATIO = int(os.environ.get("REFINE_HANGUL_GATE_RATIO", "5"))


def _hangul(md: str) -> int:
    return len(_HANGUL_RE.findall(md or ""))


def _hangul_gate(pd: pathlib.Path) -> dict | None:
    """스캔 한글 문서에서 docling 이 OCR 언어 불일치(RapidOCR 기본 chinese)로 한자 쓰레기를 내고
    mineru(`-l korean`)만 한글을 복원한 경우를 **결정형**으로 잡는다. 길이 게이트는 이걸 못 본다 —
    쓰레기도 길이는 충분하다.

    반환: {"docling": n, "mineru": m, "md": mineru markdown} 또는 None(게이트 미발동).
    2026-10-16 실측: FutureChem 2015 계약서 스캔본(복합기 PDF) — docling 한글 64자 vs mineru 13,609자,
    verdict=diverge 인데 brain-drain 의 Gemini 지름길이 promote 로 docling 을 채택해 refined.md 가
    쓰레기가 됐고, renote 가 그 쓰레기를 매 틱 다시 읽었다. 같은 모양이 vault 에 49건(자동차등록증·
    의사면허증명서·등기부등본·전국포럼 발표자료집 17,870자 vs 0자…).
    """
    docling = _load(pd / "docling.json")
    mineru = _load(pd / "mineru.json")
    if not docling or not mineru:
        return None
    dk = _hangul(docling.get("markdown", ""))
    mk = _hangul(mineru.get("markdown", ""))
    if mk >= HANGUL_GATE_MIN and dk * HANGUL_GATE_RATIO < mk:
        return {"docling": dk, "mineru": mk, "md": mineru.get("markdown", "")}
    return None


def _gate_note(g: dict) -> str:
    return (f"한글 비율 게이트: docling 한글 {g['docling']}자 vs mineru {g['mineru']}자 — "
            f"스캔 한글 문서 OCR 언어 불일치, mineru 채택")


# ── 내용 일치 게이트 (2026-11-27 신설) ──────────────────────────────────────────
# diff.json 의 verdict 는 heading 표기·문단 수 같은 *구조* 로 갈려서 PDF 의 97%(847건 중 823건)가
# diverge 로 떨어진다(heading_overlap 중앙값 0.11 — 두 파서의 제목 표기가 달라 사실상 통과 불가).
# 그 전부를 LLM 비전검증에 보내는 대신, 두 파서의 **본문 내용과 읽는 순서가 사실상 같은** 건은
# 결정형으로 docling 을 채택한다. 기준은 2026-10-16 이후 실제 LLM 판정 227건으로 보정했다:
# 아래 임계에서 발동 19건(8%), 그중 LLM 이 손댄 9건의 보정 사유는 전부 heading·블록 배치였고
# 숫자·본문 데이터가 달랐던 건은 없었다. 임계를 낮추면 발동은 늘지만 merged 판정이 섞여 든다
# (word≥0.85·num≥0.95 → 27건 중 merged 8) — 그래서 보수적으로 잡는다. 줄어드는 양은 작고(약 8%),
# 나머지 diverge 는 LLM 이 실제로 고칠 것이 있는 문서다(같은 표본에서 약 85% 가 보정됨).
_CG_WORD = float(os.environ.get("REFINE_CONTENT_GATE_WORD", "0.90"))   # 낱말 다중집합 일치
_CG_NUM = float(os.environ.get("REFINE_CONTENT_GATE_NUM", "0.98"))     # 숫자 토큰 일치(본문 전체)
_CG_CHAR = float(os.environ.get("REFINE_CONTENT_GATE_CHAR", "0.93"))   # 글자 다중집합 일치
_CG_SEQ = float(os.environ.get("REFINE_CONTENT_GATE_SEQ", "0.90"))     # 낱말 순서 일치(읽는 순서)
_CG_MIN_CHARS = 200                                                    # 너무 짧은 문서는 판단 유보
_CG_MARKUP_RE = re.compile(r"<!--.*?-->|<[^>]+>|!\[[^\]]*\]\([^)]*\)", re.S)
_CG_SYNTAX_RE = re.compile(r"[#|*_`>\-=~\\$]+")


def _cg_norm(md: str) -> str:
    return _CG_SYNTAX_RE.sub(" ", _CG_MARKUP_RE.sub(" ", md or ""))


def _cg_overlap(a: list, b: list) -> float:
    from collections import Counter
    ca, cb = Counter(a), Counter(b)
    tot = max(sum(ca.values()), sum(cb.values()))
    return sum((ca & cb).values()) / tot if tot else 1.0


def _content_gate(pd: pathlib.Path) -> dict | None:
    """두 파서의 본문이 내용·순서 모두 사실상 같으면 지표 dict, 아니면 None."""
    import difflib
    docling = _load(pd / "docling.json")
    mineru = _load(pd / "mineru.json")
    if not docling or not mineru or docling.get("via") == "error":
        return None
    na, nb = _cg_norm(docling.get("markdown", "")), _cg_norm(mineru.get("markdown", ""))
    ca, cb = re.sub(r"\s+", "", na), re.sub(r"\s+", "", nb)
    if len(ca) < _CG_MIN_CHARS:
        return None
    char = _cg_overlap(list(ca), list(cb))
    if char < _CG_CHAR:
        return None
    word = _cg_overlap(re.findall(r"[0-9A-Za-z가-힣]{2,}", na), re.findall(r"[0-9A-Za-z가-힣]{2,}", nb))
    num = _cg_overlap(re.findall(r"\d+(?:[.,]\d+)*", na), re.findall(r"\d+(?:[.,]\d+)*", nb))
    if word < _CG_WORD or num < _CG_NUM:
        return None
    ta = re.findall(r"[0-9A-Za-z가-힣]+", na)[:6000]
    tb = re.findall(r"[0-9A-Za-z가-힣]+", nb)[:6000]
    seq = difflib.SequenceMatcher(None, ta, tb, autojunk=False).ratio()
    if seq < _CG_SEQ:
        return None
    return {"word": round(word, 3), "num": round(num, 3), "char": round(char, 3), "seq": round(seq, 3)}


def _content_note(g: dict) -> str:
    return (f"내용 일치 게이트: 두 파서 본문 일치(낱말 {g['word']}·숫자 {g['num']}·글자 {g['char']}·"
            f"순서 {g['seq']}) — 구조 표기차만의 diverge, 비전검증 없이 docling 채택")


def _load(p: pathlib.Path) -> dict | None:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def _source_of(parse_dir: pathlib.Path) -> pathlib.Path:
    """`<원본.ext>_parse/` → `<원본.ext>` (parser-drain 신규 규약)."""
    name = parse_dir.name
    return parse_dir.parent / (name[:-len("_parse")] if name.endswith("_parse") else name)


def _verdict(parse_dir: pathlib.Path) -> tuple[str, dict | None]:
    """diff.json 의 verdict. 없으면 'single'(비-PDF/mineru 부재 — 듀얼 비교 불가)."""
    diff = _load(parse_dir / "diff.json")
    if diff is None:
        return "single", None
    return diff.get("verdict", "?"), diff


def _primary(parse_dir: pathlib.Path) -> tuple[str, dict | None]:
    """풀텍스트의 1차 소스. `(파일명, 내용)` — 없으면 `("", None)`.

    docling.json 이 표준이지만 **이미지는 `ocr.json` 하나만 나온다**(extract 의 parse-ocr 경로:
    image→mineru). 스키마는 docling.json 과 같다(markdown·via·pages). 이걸 인정하지 않으면
    OCR 이 성공해 텍스트를 다 뽑아 놓고도 refined.md 로 승격될 길이 없어 brainify 가 영구히
    stub(parse_confidence:low)을 쓴다 — 2026-08-05 실측으로 vault 에 그렇게 묶인 ocr.json 이
    46개였다. mineru 짝이 없으니 verdict 는 자연히 'single' → promote(결정형, LLM 0).
    """
    for name in ("docling.json", "ocr.json"):
        d = _load(parse_dir / name)
        if d:
            return name, d
    return "", None


def _candidates(root: pathlib.Path) -> list[pathlib.Path]:
    if not root.exists():
        return []
    return sorted(p for p in root.rglob("*_parse") if p.is_dir())


def cmd_scan(args) -> int:
    # --root 는 절대경로·vault 상대경로 둘 다 받는다. 예전엔 상대경로를 그대로 rglob 해서
    # 뒤의 relative_to(VAULT) 가 ValueError 로 죽었다(2026-08-05).
    if args.root:
        root = pathlib.Path(os.path.expanduser(args.root))
        if not root.is_absolute():
            root = VAULT / root
    else:
        root = INBOX
    items: list[dict] = []
    for pd in _candidates(root):
        engine_file, primary = _primary(pd)
        if not primary:
            # extract 미완/실패 — refine 불가
            items.append({"parse_dir": str(pd.relative_to(VAULT)), "status": "no-extract",
                          "parse_error": (pd / ".parse-error").exists()})
            continue
        done = (pd / "refined.md").exists()
        verdict, _ = _verdict(pd)
        # diverge 라도 한글 비율 게이트가 발동하면 LLM 없이 결정형 promote(mineru 채택)로 내린다.
        gate = _hangul_gate(pd) if (verdict == "diverge" and not done) else None
        # 한글 게이트가 없고 두 파서 내용·순서가 같으면 역시 결정형 promote(docling 채택).
        cgate = _content_gate(pd) if (verdict == "diverge" and not done and gate is None) else None
        needs_llm = (verdict == "diverge") and not done and gate is None and cgate is None
        items.append({
            "parse_dir": str(pd.relative_to(VAULT)),
            "source": str(_source_of(pd).relative_to(VAULT)),
            "verdict": verdict,
            "primary": engine_file,
            "has_mineru": (pd / "mineru.json").exists(),
            "refined": done,
            "needs_llm": needs_llm,
            "hangul_gate": ({"docling": gate["docling"], "mineru": gate["mineru"]} if gate else None),
            "content_gate": cgate,
            "action": "skip(done)" if done else ("refine" if needs_llm else "promote"),
        })
    pending = [i for i in items if not i.get("refined") and i.get("status") != "no-extract"]
    print(json.dumps({"root": str(root), "count": len(items),
                      "pending": len(pending), "items": items},
                     ensure_ascii=False, indent=2))
    return 0


def cmd_read(args) -> int:
    pd = (VAULT / args.parse_dir) if not os.path.isabs(args.parse_dir) else pathlib.Path(args.parse_dir)
    if not pd.exists():
        print(json.dumps({"error": f"없음: {pd}"}, ensure_ascii=False)); return 1
    engine_file, primary = _primary(pd)
    docling = primary or {}
    mineru = _load(pd / "mineru.json")
    verdict, diff = _verdict(pd)
    out = {
        "parse_dir": str(pd),
        "source": str(_source_of(pd).relative_to(VAULT)),
        "source_abs": str(_source_of(pd)),
        "verdict": verdict,
        "primary": engine_file,
        "metrics": (diff or {}).get("metrics"),
        "thresholds": (diff or {}).get("thresholds"),
        "details": (diff or {}).get("details"),
        "docling": {"pages": docling.get("pages"), "via": docling.get("via"),
                    "markdown": docling.get("markdown", "")},
        "mineru": ({"pages": mineru.get("pages"), "markdown": mineru.get("markdown", "")}
                   if mineru else None),
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0


def _write_refined(pd: pathlib.Path, base_engine: str, corrections: list[str],
                   body: str, confidence: str) -> dict:
    source_rel = _source_of(pd).relative_to(VAULT)
    fm = ["---", f"source_pdf: {source_rel}", f"base_engine: {base_engine}"]
    if corrections:
        fm.append("corrections:")
        for c in corrections:
            fm.append(f'  - "{c}"')
    else:
        fm.append("corrections: []")
    fm += [
        f"generated: {datetime.date.today().isoformat()}",
        f"host: {socket.gethostname()}",
        f"refine_confidence: {confidence}",
        "---",
        "",
    ]
    out = pd / "refined.md"
    out.write_text("\n".join(fm) + body.rstrip("\n") + "\n", encoding="utf-8")
    return {"ok": True, "refined": str(out), "base_engine": base_engine,
            "corrections": len(corrections), "confidence": confidence}


def cmd_promote(args) -> int:
    """match/single → docling markdown 그대로 refined.md (결정형)."""
    pd = (VAULT / args.parse_dir) if not os.path.isabs(args.parse_dir) else pathlib.Path(args.parse_dir)
    engine_file, primary = _primary(pd)          # docling.json 우선, 없으면 ocr.json(이미지)
    if not primary:
        print(json.dumps({"error": f"docling.json·ocr.json 둘 다 없음/손상: {pd}"}, ensure_ascii=False)); return 1
    if (pd / "refined.md").exists() and not args.force:
        print(json.dumps({"ok": True, "skipped": "refined.md 이미 있음", "refined": str(pd / "refined.md")},
                         ensure_ascii=False)); return 0
    gate = _hangul_gate(pd)
    if gate:
        # docling 이 한자 쓰레기, mineru 가 한글 — 결정형으로 mineru 채택(verdict 불문, --force 소급 포함).
        conf = _effective_confidence(gate["md"], "ok")
        res = _write_refined(pd, "mineru", [_gate_note(gate)], gate["md"], conf)
        print(json.dumps(res, ensure_ascii=False)); return 0
    md = primary.get("markdown", "")
    conf = _effective_confidence(md, "ok", force_low=(primary.get("via") == "error"))
    # diverge 인데 여기 왔다면 scan 의 내용 일치 게이트를 통과한 것 — 그 근거를 corrections 에 남긴다.
    notes = []
    if _verdict(pd)[0] == "diverge":
        cg = _content_gate(pd)
        if cg:
            notes.append(_content_note(cg))
    res = _write_refined(pd, primary.get("via", engine_file.removesuffix(".json")), notes, md, conf)
    print(json.dumps(res, ensure_ascii=False)); return 0


def cmd_write(args) -> int:
    """diverge → LLM 보정본(--body-file) + 채택 엔진·사유 → refined.md."""
    pd = (VAULT / args.parse_dir) if not os.path.isabs(args.parse_dir) else pathlib.Path(args.parse_dir)
    if not pd.exists():
        print(json.dumps({"error": f"없음: {pd}"}, ensure_ascii=False)); return 1
    body = pathlib.Path(args.body_file).read_text(encoding="utf-8") if args.body_file else ""
    if not body.strip():
        print(json.dumps({"error": "본문(--body-file)이 비어 있음"}, ensure_ascii=False)); return 1
    conf = _effective_confidence(body, args.confidence)
    corrections = list(args.correction or [])
    # LLM 이 docling 을 채택했는데 한글 비율 게이트가 mineru 쪽을 가리키면 그 주장을 믿지 않는다 —
    # 본문이 한자 쓰레기일 가능성이 크므로 low 로 낮추고 사유를 남긴다(주간 감사가 본다).
    gate = _hangul_gate(pd)
    if gate and args.base_engine == "docling":
        conf = "low"
        corrections.append(_gate_note(gate) + " 권고 — LLM 은 docling 채택, low 로 강등")
    res = _write_refined(pd, args.base_engine, corrections, body, conf)
    print(json.dumps(res, ensure_ascii=False)); return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="refine", description="2nd-brain-parser post 단계 helper")
    sub = ap.add_subparsers(dest="cmd", required=True)
    ps = sub.add_parser("scan"); ps.add_argument("--root", default="")
    pr = sub.add_parser("read"); pr.add_argument("parse_dir")
    pp = sub.add_parser("promote"); pp.add_argument("parse_dir"); pp.add_argument("--force", action="store_true")
    pw = sub.add_parser("write")
    pw.add_argument("parse_dir")
    pw.add_argument("--base-engine", required=True, choices=["docling", "mineru", "vision", "merged"])
    pw.add_argument("--correction", action="append", help="보정 사유(반복 가능)")
    pw.add_argument("--body-file", required=True)
    pw.add_argument("--confidence", default="ok", choices=["ok", "low"])
    args = ap.parse_args(argv)
    return {"scan": cmd_scan, "read": cmd_read,
            "promote": cmd_promote, "write": cmd_write}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
